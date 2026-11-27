//! The job folder: file names, the shared log writer, exit files, pruning.

use std::fs::{self, File, OpenOptions};
use std::hash::{BuildHasher, RandomState};
use std::io::{Read, Write};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::api::{fail, Res};
use crate::joblog::{self, LOG_CAP};

#[cfg(windows)]
pub const DIR: &str = r"C:\ProgramData\utm-mcp\jobs";
#[cfg(target_os = "linux")]
pub const DIR: &str = "/var/lib/utm-mcp/jobs";

/// Job files are private to the helper's user (root on Linux).
fn private(o: &mut OpenOptions) -> &mut OpenOptions {
    #[cfg(target_os = "linux")]
    std::os::unix::fs::OpenOptionsExt::mode(o, 0o600);
    o
}
const KEEP: Duration = Duration::from_secs(7 * 86_400);
pub fn path(id: &str, ext: &str) -> PathBuf {
    PathBuf::from(DIR).join(format!("{id}.{ext}"))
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
    let Ok(dir) = fs::read_dir(DIR) else { return };
    for e in dir.flatten() {
        let name = e.file_name().to_string_lossy().into_owned();
        let old = e
            .metadata()
            .and_then(|m| m.modified())
            .ok()
            .and_then(|t| t.elapsed().ok())
            .is_some_and(|age| age > KEEP);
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
