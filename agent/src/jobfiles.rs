//! The job folder: file names, the shared log writer, exit files, pruning.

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

/// Writes the exit file unless one exists (the first writer wins); true if this call wrote it.
pub fn write_exit(id: &str, code: i32) -> bool {
    private(OpenOptions::new().write(true).create_new(true))
        .open(path(id, "exit"))
        .and_then(|mut f| write!(f, "{code}"))
        .is_ok()
}

pub fn read_exit(id: &str) -> Option<i32> {
    fs::read_to_string(path(id, "exit"))
        .ok()?
        .trim()
        .parse()
        .ok()
}

/// Deletes job files older than a week.
pub fn prune() {
    prune_in(Path::new(DIR), KEEP);
}

fn prune_in(dir: &Path, keep: Duration) {
    let Ok(dir) = fs::read_dir(dir) else { return };
    for e in dir.flatten() {
        let name = e.file_name().to_string_lossy().into_owned();
        let old = e
            .metadata()
            .and_then(|m| m.modified())
            .ok()
            .and_then(|t| t.elapsed().ok())
            .is_some_and(|age| age > keep);
        if old
            && name
                .split_once('.')
                .is_some_and(|(id, _)| joblog::valid_id(id))
        {
            let _ = fs::remove_file(e.path());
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
mod tests {
    use super::*;

    fn scratch(tag: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("utm-jobfiles-{tag}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&d);
        fs::create_dir_all(&d).unwrap();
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
    fn prune_removes_stale_req_and_err_only() {
        let d = scratch("prune");
        for ext in ["req", "err", "log"] {
            put(&d, ID, ext, b"x").unwrap();
        }
        put(&d, "notes", "txt", b"x").unwrap();
        prune_in(&d, Duration::from_secs(3600));
        assert!(path_in(&d, ID, "req").exists(), "fresh files stay");
        prune_in(&d, Duration::ZERO);
        std::thread::sleep(Duration::from_millis(20));
        prune_in(&d, Duration::ZERO);
        for ext in ["req", "err", "log"] {
            assert!(!path_in(&d, ID, ext).exists(), "{ext}");
        }
        assert!(d.join("notes.txt").exists(), "foreign files stay");
        let _ = fs::remove_dir_all(d);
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
