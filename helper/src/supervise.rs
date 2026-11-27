//! `--supervise`: runs as SYSTEM in session 0 and keeps one `--session` child alive in the
//! console user's session (the SYSTEM-in-session design RustDesk and TeamViewer use).

use std::time::{Duration, Instant};

use desktop_kit::session;
use desktop_kit::system::spawn;
use windows::core::w;
use windows::Win32::Foundation::{GetLastError, ERROR_ALREADY_EXISTS};
use windows::Win32::System::Threading::CreateMutexW;

const TICK: Duration = Duration::from_secs(2);
const QUICK: Duration = Duration::from_secs(10);
const BACKOFF: Duration = Duration::from_secs(5);

struct Child {
    session: u32,
    process: spawn::Child,
    started: Instant,
}

fn start(session: u32) -> Option<Child> {
    let exe = std::env::current_exe().ok()?;
    let argv = [exe.to_string_lossy().into_owned(), "--session".into()];
    Some(Child {
        session,
        process: spawn::into_session(session, &argv).ok()?,
        started: Instant::now(),
    })
}

pub fn run() {
    let _instance = match unsafe { CreateMutexW(None, true, w!("Global\\utm-helper-supervisor")) } {
        Ok(h) if unsafe { GetLastError() } != ERROR_ALREADY_EXISTS => h,
        Ok(_) => return,
        Err(_) => std::process::exit(1),
    };
    let (mut child, mut quick, mut hold) = (None::<Child>, 0, Instant::now());
    loop {
        let session = session::console_session_id();
        if let Some(c) = &child {
            let dead = !c.process.alive();
            if dead || Some(c.session) != session {
                if !dead {
                    c.process.kill();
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
        // session 0 is the services session: it has no desktop to serve
        if let Some(s) = session.filter(|&s| s != 0) {
            if child.is_none() && Instant::now() >= hold {
                child = start(s);
            }
        }
        std::thread::sleep(TICK);
    }
}
