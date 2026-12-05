//! The job folder: file names, the shared log writer, exit files, pruning.

use std::collections::HashSet;
use std::fs::{self, File, OpenOptions};
use std::hash::{BuildHasher, RandomState};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::api::{fail, ApiErr, Res};
use crate::joblog::{self, LOG_CAP};

#[cfg(windows)]
pub const DIR: &str = r"C:\ProgramData\guestpilot\jobs";
#[cfg(target_os = "linux")]
pub const DIR: &str = "/var/lib/guestpilot/jobs";
/// Only so the unit tests build on the host; the helper runs on Windows and Linux.
// shortcut: /tmp is world-listable (job files are 0600) and cleared on reboot; move under the user's Library if that matters
#[cfg(target_os = "macos")]
pub const DIR: &str = "/private/tmp/guestpilot-jobs";
#[cfg(not(any(windows, target_os = "linux", target_os = "macos")))]
pub const DIR: &str = "/nonexistent";

#[cfg(any(target_os = "macos", all(unix, test)))]
fn check_dir(dir: &Path, expected_uid: u32) -> Res<()> {
    use std::os::unix::fs::{DirBuilderExt, MetadataExt};
    let mut b = fs::DirBuilder::new();
    b.mode(0o700);
    match b.create(dir) {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {}
        Err(e) => return Err(fail(format!("cannot create the jobs folder: {e}"))),
    }
    let meta = fs::symlink_metadata(dir)
        .map_err(|e| fail(format!("cannot inspect the jobs folder: {e}")))?;
    if !meta.file_type().is_dir() || meta.uid() != expected_uid || (meta.mode() & 0o022) != 0 {
        return Err(fail(format!(
            "jobs folder {} is not a private folder owned by the helper user; remove it",
            dir.display()
        )));
    }
    // Older installs made it 0755: nobody else could write into it, so tightening is safe.
    if meta.mode() & 0o077 != 0 {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(dir, fs::Permissions::from_mode(0o700))
            .map_err(|e| fail(format!("cannot make the jobs folder private: {e}")))?;
    }
    Ok(())
}

/// Ensures the jobs directory exists and (on macOS) is private to the helper user.
pub fn ensure_dir() -> Res<()> {
    #[cfg(target_os = "macos")]
    {
        use std::os::unix::fs::MetadataExt;
        let tok_meta = fs::metadata(crate::server::token_path())
            .map_err(|e| fail(format!("cannot read helper token metadata: {e}")))?;
        check_dir(Path::new(DIR), tok_meta.uid())
    }
    #[cfg(not(target_os = "macos"))]
    {
        fs::create_dir_all(DIR).map_err(|e| fail(format!("cannot create the jobs folder: {e}")))
    }
}

/// Job files are private to the helper's user (root on Linux).
fn private(o: &mut OpenOptions) -> &mut OpenOptions {
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(o, 0o600);
    o
}
const KEEP: Duration = Duration::from_secs(7 * 86_400);
fn path_in(dir: &Path, id: &str, ext: &str) -> PathBuf {
    dir.join(format!("{id}.{ext}"))
}

pub fn path(id: &str, ext: &str) -> PathBuf {
    path_in(Path::new(DIR), id, ext)
}

/// Writes a private `<id>.<ext>`; fails if it exists.
pub fn put(dir: &Path, id: &str, ext: &str, bytes: &[u8]) -> std::io::Result<()> {
    private(OpenOptions::new().write(true).create_new(true))
        .open(path_in(dir, id, ext))
        .and_then(|mut f| f.write_all(bytes))
}

/// Reads `<id>.<ext>` and deletes it.
pub fn take(dir: &Path, id: &str, ext: &str) -> Option<Vec<u8>> {
    let p = path_in(dir, id, ext);
    let b = fs::read(&p).ok()?;
    let _ = fs::remove_file(p);
    Some(b)
}

/// The runner's way to say the program never started: `{"code": 400, "error": "..."}`.
pub fn put_err(dir: &Path, id: &str, e: &ApiErr) -> std::io::Result<()> {
    let msg = e.1["error"].as_str().unwrap_or("job failed");
    put(
        dir,
        id,
        "err",
        serde_json::json!({ "code": e.0, "error": msg })
            .to_string()
            .as_bytes(),
    )
}

pub fn read_err(dir: &Path, id: &str) -> Option<ApiErr> {
    let v: serde_json::Value =
        serde_json::from_slice(&fs::read(path_in(dir, id, "err")).ok()?).ok()?;
    let code = v["code"]
        .as_u64()
        .filter(|c| (400..=599).contains(c))
        .map_or(500, |c| c as u16);
    Some(ApiErr::msg(code, v["error"].as_str()?))
}

pub fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_secs())
}

/// The log file shared by both pipe readers.
pub struct Log {
    pub file: Mutex<File>,
    pub size: AtomicU64,
}

impl Log {
    pub fn append(&self, bytes: &[u8]) {
        let Ok(mut f) = self.file.lock() else { return };
        let room = LOG_CAP.saturating_sub(self.size.load(Ordering::SeqCst)) as usize;
        let n = room.min(bytes.len());
        if n > 0 && f.write_all(&bytes[..n]).is_ok() {
            self.size.fetch_add(n as u64, Ordering::SeqCst);
        }
    }
}

pub fn pump(mut pipe: File, log: Arc<Log>, done: Arc<AtomicBool>) {
    let mut chunk = [0u8; 8192];
    while let Ok(n) = pipe.read(&mut chunk) {
        if n == 0 {
            break;
        }
        log.append(&chunk[..n]);
    }
    done.store(true, Ordering::SeqCst);
}

/// First writer wins; false means an exit code is already recorded, not an I/O failure.
pub fn write_exit(dir: &Path, id: &str, code: i32) -> std::io::Result<bool> {
    let p = path_in(dir, id, "exit");
    let mut f = match private(OpenOptions::new().write(true).create_new(true)).open(&p) {
        Ok(f) => f,
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists && read_exit(dir, id).is_some() => {
            return Ok(false);
        }
        Err(e) => return Err(e),
    };
    if let Err(e) = write!(f, "{code}") {
        drop(f);
        let _ = fs::remove_file(p);
        return Err(e);
    }
    Ok(true)
}

pub fn read_exit(dir: &Path, id: &str) -> Option<i32> {
    fs::read_to_string(path_in(dir, id, "exit"))
        .ok()?
        .trim()
        .parse()
        .ok()
}

const EXTENSIONS: [&str; 5] = ["req", "err", "log", "json", "exit"];

/// Best effort: only terminal groups older than a week with no live/uncertain record.
pub fn prune(gone: impl Fn(&str) -> bool) {
    prune_in(Path::new(DIR), KEEP, SystemTime::now(), gone);
}

fn prune_in(dir: &Path, keep: Duration, now: SystemTime, gone: impl Fn(&str) -> bool) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    let ids: HashSet<_> = entries
        .flatten()
        .filter_map(|e| {
            let name = e.file_name().to_str()?.to_owned();
            let (id, ext) = name.split_once('.')?;
            (joblog::valid_id(id) && EXTENSIONS.contains(&ext)).then(|| id.to_owned())
        })
        .collect();
    for id in ids {
        let regular = |ext| {
            fs::symlink_metadata(path_in(dir, &id, ext)).is_ok_and(|m| m.file_type().is_file())
        };
        let old = |ext| {
            fs::symlink_metadata(path_in(dir, &id, ext))
                .ok()
                .filter(|m| m.file_type().is_file())
                .and_then(|m| m.modified().ok())
                .and_then(|t| now.duration_since(t).ok())
                .is_some_and(|age| age > keep)
        };
        // A pending request is not proof of completion, even with an old marker.
        if !matches!(path_in(dir, &id, "req").try_exists(), Ok(false)) {
            continue;
        }
        let completed = old("exit") && read_exit(dir, &id).is_some() && gone(&id);
        let failed = old("err")
            && read_err(dir, &id).is_some()
            && matches!(path_in(dir, &id, "json").try_exists(), Ok(false));
        if completed || failed {
            for ext in EXTENSIONS {
                if regular(ext) {
                    let _ = fs::remove_file(path_in(dir, &id, ext));
                }
            }
        }
    }
}

pub fn new_log() -> Res<(String, File)> {
    for _ in 0..8 {
        let rnd = (RandomState::new().hash_one(now_secs()) & 0xffff) as u16;
        let id = joblog::make_id(now_secs(), rnd);
        match private(OpenOptions::new().write(true).create_new(true)).open(path(&id, "log")) {
            Ok(f) => return Ok((id, f)),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(fail(format!("cannot create the job log: {e}"))),
        }
    }
    Err(fail("cannot find a free job id"))
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    pub(crate) fn scratch(tag: &str) -> PathBuf {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let d = std::env::temp_dir().join(format!(
            "guestpilot-jobfiles-{tag}-{}-{nonce}",
            std::process::id()
        ));
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        std::os::unix::fs::DirBuilderExt::mode(&mut builder, 0o700);
        builder.create(&d).unwrap();
        d
    }

    const ID: &str = "20231114-221320-00ab";

    #[test]
    fn req_and_err_round_trip() {
        let d = scratch("rt");
        put(&d, ID, "req", b"{\"argv\":[\"x\"]}").unwrap();
        assert!(put(&d, ID, "req", b"again").is_err(), "create_new");
        assert_eq!(take(&d, ID, "req").unwrap(), b"{\"argv\":[\"x\"]}");
        assert!(take(&d, ID, "req").is_none(), "taken means deleted");
        put_err(&d, ID, &ApiErr::msg(400, "cannot start x")).unwrap();
        let e = read_err(&d, ID).unwrap();
        assert_eq!((e.0, e.1["error"].as_str()), (400, Some("cannot start x")));
        assert!(read_err(&d, "20231114-221320-00ac").is_none());
        let _ = fs::remove_dir_all(d);
    }

    #[test]
    fn read_err_clamps_invalid_status_codes() {
        let d = scratch("err-code");
        for (i, (raw, expected)) in [
            ("{\"code\":400,\"error\":\"bad\"}", 400),
            ("{\"code\":599,\"error\":\"edge\"}", 599),
            ("{\"code\":0,\"error\":\"zero\"}", 500),
            ("{\"code\":200,\"error\":\"ok\"}", 500),
            ("{\"code\":399,\"error\":\"low\"}", 500),
            ("{\"code\":600,\"error\":\"high\"}", 500),
            ("{\"code\":70000,\"error\":\"huge\"}", 500),
            ("{\"code\":-1,\"error\":\"neg\"}", 500),
            ("{\"error\":\"missing\"}", 500),
        ]
        .into_iter()
        .enumerate()
        {
            let id = format!("20231114-221320-{i:04x}");
            put(&d, &id, "err", raw.as_bytes()).unwrap();
            let e = read_err(&d, &id).unwrap();
            assert_eq!(e.0, expected, "raw={raw}");
        }
        put(&d, "20231114-221320-ffff", "err", b"{\"code\":400}").unwrap();
        assert!(read_err(&d, "20231114-221320-ffff").is_none());
        let _ = fs::remove_dir_all(d);
    }

    #[test]
    fn prune_uses_terminal_group_age_and_preserves_live_or_uncertain_jobs() {
        let d = scratch("prune");
        let now = SystemTime::now();
        let old = now - KEEP - Duration::from_secs(1);
        let make = |suffix: u16, ext, bytes: &[u8], age| {
            let id = format!("20231114-221320-{suffix:04x}");
            put(&d, &id, ext, bytes).unwrap();
            File::options()
                .write(true)
                .open(path_in(&d, &id, ext))
                .unwrap()
                .set_times(fs::FileTimes::new().set_modified(age))
                .unwrap();
        };
        // Old live record, new output; even a stale stop marker is not proof of death.
        for ext in ["json", "exit"] {
            make(1, ext, b"0", old);
        }
        make(1, "log", b"new output", now);
        // Completed group, including recent output, is collected together.
        for ext in ["json", "exit", "log"] {
            make(2, ext, b"0", if ext == "log" { now } else { old });
        }
        make(2, "custom", b"foreign", old);
        make(2, "exit.bak", b"foreign", old);
        make(3, "json", b"0", old);
        make(3, "exit", b"0", now); // Old metadata is not the retention clock.
        make(4, "json", b"0", old); // No completion marker.
        make(5, "req", b"request", old); // Never prune a starting job.
        make(5, "exit", b"0", old);
        make(6, "exit", b"broken", old);
        make(7, "err", br#"{"code":400,"error":"startup failed"}"#, old);
        make(7, "log", b"", old);
        make(8, "err", br#"{"code":400,"error":"uncertain"}"#, old);
        make(8, "json", b"0", old); // A startup error cannot override a record.
        make(9, "exit", b"0", old); // Failed process listing / unknown identity.
        put(&d, "notes", "txt", b"foreign").unwrap();
        put(&d, "20231114-221320-00AB", "exit", b"0").unwrap();
        prune_in(&d, KEEP, now, |id| {
            id != "20231114-221320-0001" && id != "20231114-221320-0009"
        });
        for suffix in [1, 3, 4, 5, 6, 8, 9] {
            let id = format!("20231114-221320-{suffix:04x}");
            assert!(
                EXTENSIONS.iter().any(|ext| path_in(&d, &id, ext).exists()),
                "{id}"
            );
        }
        assert!(path_in(&d, "20231114-221320-0001", "json").exists());
        assert!(path_in(&d, "20231114-221320-0001", "log").exists());
        for suffix in [2, 7] {
            let id = format!("20231114-221320-{suffix:04x}");
            assert!(
                !EXTENSIONS.iter().any(|ext| path_in(&d, &id, ext).exists()),
                "{id}"
            );
        }
        for name in [
            "20231114-221320-0002.custom",
            "20231114-221320-0002.exit.bak",
            "notes.txt",
            "20231114-221320-00AB.exit",
        ] {
            assert!(d.join(name).exists(), "{name}");
        }
        fs::remove_dir_all(d).unwrap();
    }

    #[test]
    fn exit_creation_distinguishes_existing_result_and_io_errors() {
        let d = scratch("exits");
        assert!(write_exit(&d, ID, -1).unwrap());
        assert!(!write_exit(&d, ID, 0).unwrap());
        assert_eq!(read_exit(&d, ID), Some(-1));
        fs::remove_file(path_in(&d, ID, "exit")).unwrap();
        put(&d, ID, "exit", b"invalid").unwrap();
        assert!(write_exit(&d, ID, -1).is_err());
        fs::remove_dir_all(&d).unwrap();
        assert!(write_exit(&d, ID, -1).is_err());
    }

    #[cfg(unix)]
    #[test]
    fn check_dir_verifies_type_owner_and_mode() {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        let base = scratch("checkdir");
        let my_uid = fs::metadata(&base).unwrap().uid();

        let fresh = base.join("fresh");
        check_dir(&fresh, my_uid).unwrap();
        let meta = fs::symlink_metadata(&fresh).unwrap();
        assert!(meta.file_type().is_dir());
        assert_eq!(meta.mode() & 0o777, 0o700);
        // Idempotent when already valid.
        check_dir(&fresh, my_uid).unwrap();

        // Wrong owner fails.
        let err = check_dir(&fresh, my_uid.wrapping_add(1)).unwrap_err();
        assert_eq!(err.0, 500);
        assert!(err.1["error"]
            .as_str()
            .unwrap()
            .contains("not a private folder owned by the helper user"));

        // A readable-only folder of ours is tightened; a writable-by-others one fails.
        fs::set_permissions(&fresh, fs::Permissions::from_mode(0o755)).unwrap();
        check_dir(&fresh, my_uid).unwrap();
        assert_eq!(fs::symlink_metadata(&fresh).unwrap().mode() & 0o777, 0o700);
        fs::set_permissions(&fresh, fs::Permissions::from_mode(0o777)).unwrap();
        assert!(check_dir(&fresh, my_uid).is_err());

        // Symlink to a valid private dir fails.
        let target = base.join("target");
        check_dir(&target, my_uid).unwrap();
        let link = base.join("link");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert!(check_dir(&link, my_uid).is_err());

        // Dangling symlink fails.
        let dangling = base.join("dangling");
        std::os::unix::fs::symlink(base.join("missing"), &dangling).unwrap();
        assert!(check_dir(&dangling, my_uid).is_err());

        // Regular file fails.
        let file = base.join("file");
        fs::write(&file, b"x").unwrap();
        fs::set_permissions(&file, fs::Permissions::from_mode(0o600)).unwrap();
        assert!(check_dir(&file, my_uid).is_err());

        let _ = fs::remove_dir_all(base);
    }
}
