//! POST /run: start a program (no shell) as the user, an admin or SYSTEM, optionally waiting for its output.

use std::io::Read;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

#[cfg(windows)]
use desktop_kit::session;
use desktop_kit::system::spawn::{self, Spawn};
use desktop_kit::system::token::{self, Who};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::api::{bad, Res};
use crate::check;

const CAP: usize = 1 << 20;

fn yes() -> bool {
    true
}
fn default_timeout() -> u64 {
    60_000
}
fn user() -> String {
    "user".into()
}

#[derive(Deserialize)]
pub struct RunReq {
    argv: Vec<String>,
    cwd: Option<String>,
    #[serde(default = "yes")]
    wait: bool,
    #[serde(default = "default_timeout")]
    timeout_ms: u64,
    #[serde(default = "yes")]
    show: bool,
    #[serde(rename = "as", default = "user")]
    who: String,
}

/// Output read on a thread, so a snapshot is available even if the process is still running.
struct Capture {
    buf: Arc<Mutex<Vec<u8>>>,
    done: Arc<AtomicBool>,
}

impl Capture {
    fn start(mut pipe: impl Read + Send + 'static) -> Capture {
        let buf = Arc::new(Mutex::new(Vec::new()));
        let done = Arc::new(AtomicBool::new(false));
        let (b, d) = (buf.clone(), done.clone());
        std::thread::spawn(move || {
            let mut chunk = [0u8; 8192];
            while let Ok(n) = pipe.read(&mut chunk) {
                if n == 0 {
                    break;
                }
                if let Ok(mut v) = b.lock() {
                    let room = CAP.saturating_sub(v.len()).min(n);
                    v.extend_from_slice(&chunk[..room]);
                }
            }
            d.store(true, Ordering::SeqCst);
        });
        Capture { buf, done }
    }

    fn text(&self) -> String {
        let bytes = self.buf.lock().map(|v| v.clone()).unwrap_or_default();
        String::from_utf8_lossy(&bytes).into_owned()
    }
}

/// The identity a request's `as` names.
pub fn who(name: &str) -> Res<Who> {
    match name {
        "user" => Ok(Who::User),
        "admin" => Ok(Who::Admin),
        "system" => Ok(Who::System),
        other => Err(bad(format!("unknown as {other:?}: user, admin or system"))),
    }
}

#[cfg(unix)]
pub(crate) fn identity(who: Who) -> Res<token::Identity> {
    // the kit keeps root's env for `Admin` to the session's checked display vars
    token::for_session(who).map_err(check::token_err)
}

pub fn run(r: RunReq) -> Res<Value> {
    if r.argv.is_empty() {
        return Err(bad("argv must name an executable"));
    }
    let timeout = check::timeout_ms(r.timeout_ms, 3_600_000)?;
    #[cfg(windows)]
    let tok = token::for_session(who(&r.who)?, session::current_session_id())
        .map_err(check::token_err)?;
    #[cfg(unix)]
    let tok = identity(who(&r.who)?)?;
    let mut child = spawn::spawn(Spawn {
        token: &tok,
        argv: &r.argv,
        cwd: r.cwd.as_deref(),
        show: r.show,
        capture: r.wait,
    })
    .map_err(check::spawn_err)?;
    let (Some(out_r), Some(err_r)) = (child.stdout.take(), child.stderr.take()) else {
        return Ok(json!({ "pid": child.pid }));
    };
    let (out, err) = (Capture::start(out_r), Capture::start(err_r));
    let code = child.wait(Duration::from_millis(timeout));
    let timed_out = code.is_none();
    if !timed_out {
        // a grandchild holding the pipe open must not hang the reply
        let grace = Instant::now() + Duration::from_millis(500);
        while Instant::now() < grace
            && !(out.done.load(Ordering::SeqCst) && err.done.load(Ordering::SeqCst))
        {
            std::thread::sleep(Duration::from_millis(10));
        }
    }
    Ok(json!({
        "pid": child.pid, "exit_code": code.map(|c| c as i32),
        "stdout": out.text(), "stderr": err.text(), "timed_out": timed_out,
    }))
}
