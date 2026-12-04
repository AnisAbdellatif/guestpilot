//! `--supervise`: keeps one `--session` child alive in the active graphical session.
//! Windows: runs as SYSTEM in session 0 (the SYSTEM-in-session design RustDesk and TeamViewer use).
//! Linux: runs as root under systemd.

use std::time::{Duration, Instant};

#[cfg(windows)]
use windows::core::w;

#[cfg(windows)]
use crate::single;

const TICK: Duration = Duration::from_secs(2);
const QUICK: Duration = Duration::from_secs(10);
const BACKOFF: Duration = Duration::from_secs(5);

#[cfg(windows)]
type Key = Option<u32>;
#[cfg(target_os = "linux")]
type Key = Option<String>;

#[cfg(windows)]
type Proc = desktop_kit::system::spawn::Child;
#[cfg(target_os = "linux")]
type Proc = std::process::Child;

struct Child {
    key: Key,
    process: Proc,
    started: Instant,
}

#[cfg(windows)]
fn current() -> (Key, bool) {
    let s = desktop_kit::session::console_session_id();
    // session 0 is the services session: it has no desktop to serve
    (s, s.is_some_and(|s| s != 0))
}

#[cfg(target_os = "linux")]
fn current() -> (Key, bool) {
    (desktop_kit::session::graphical().map(|g| g.id), true)
}

#[cfg(windows)]
fn spawn_child(key: &Key) -> Option<Proc> {
    let exe = std::env::current_exe().ok()?;
    let argv = [exe.to_string_lossy().into_owned(), "--session".into()];
    desktop_kit::system::spawn::into_session((*key)?, &argv).ok()
}

#[cfg(target_os = "linux")]
fn spawn_child(_: &Key) -> Option<Proc> {
    // re-read: the env belongs to the session, a child must see the current one
    let g = desktop_kit::session::graphical();
    let mut cmd = std::process::Command::new(std::env::current_exe().ok()?);
    cmd.arg("--session").env_clear();
    cmd.env(
        "PATH",
        "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    );
    if let Some(g) = g {
        for (k, v) in crate::sessenv::sanitize(g.uid, &g.env, std::path::Path::new("/run/utm-mcp"))
        {
            cmd.env(k, v);
        }
    }
    cmd.spawn().ok()
}

#[cfg(windows)]
fn alive(p: &mut Proc) -> bool {
    p.alive()
}

#[cfg(target_os = "linux")]
fn alive(p: &mut Proc) -> bool {
    matches!(p.try_wait(), Ok(None))
}

#[cfg(windows)]
fn stop(p: &mut Proc) {
    p.kill();
}

#[cfg(target_os = "linux")]
fn stop(p: &mut Proc) {
    let _ = p.kill();
    let _ = p.wait();
}

pub fn run() {
    #[cfg(windows)]
    let _instance = match single::acquire(w!("Global\\utm-helper-supervisor")) {
        single::Instance::First(h) => h,
        single::Instance::Running => return,
    };
    let (mut child, mut quick, mut hold) = (None::<Child>, 0, Instant::now());
    loop {
        let (key, serve) = current();
        if let Some(c) = &mut child {
            let dead = !alive(&mut c.process);
            if dead || c.key != key {
                if !dead {
                    stop(&mut c.process);
                }
                quick = if c.started.elapsed() < QUICK {
                    quick + 1
                } else {
                    0
                };
                if quick >= 3 {
                    (quick, hold) = (0, Instant::now() + BACKOFF);
                }
                child = None;
            }
        }
        if serve && child.is_none() && Instant::now() >= hold {
            child = spawn_child(&key).map(|process| Child {
                key,
                process,
                started: Instant::now(),
            });
        }
        std::thread::sleep(TICK);
    }
}
