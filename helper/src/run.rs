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

/// Keeps only validated session display vars and safe locale/identity vars, resetting `PATH` for Linux `as=admin`.
#[cfg(any(target_os = "linux", all(unix, test)))]
fn admin_env(
    uid: u32,
    mut env: Vec<(String, String)>,
    run_dir: &std::path::Path,
) -> Vec<(String, String)> {
    const KEEP: &[&str] = &[
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "LC_MESSAGES",
        "TERM",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
    ];
    const SYSTEM_PATH: &str = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin";
    let display = crate::sessenv::sanitize(uid, &env, run_dir);
    env.retain(|(k, _)| KEEP.contains(&k.as_str()));
    env.extend(display);
    env.push(("PATH".to_owned(), SYSTEM_PATH.to_owned()));
    env
}

#[cfg(unix)]
pub(crate) fn identity(who: Who) -> Res<token::Identity> {
    let id = token::for_session(who).map_err(check::token_err)?;
    #[cfg(target_os = "linux")]
    if who == Who::Admin {
        let g = desktop_kit::session::graphical().ok_or_else(|| {
            check::token_err(desktop_kit::Error::NotFound("no graphical session".into()))
        })?;
        let mut id = id;
        id.env = admin_env(g.uid, id.env, std::path::Path::new("/run/utm-mcp"));
        return Ok(id);
    }
    Ok(id)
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

#[cfg(all(unix, test))]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU64, Ordering};

    struct TmpDir(PathBuf);

    impl TmpDir {
        fn new() -> Self {
            static N: AtomicU64 = AtomicU64::new(0);
            let p = std::env::temp_dir().join(format!(
                "utm-run-admin-env-{}-{}",
                std::process::id(),
                N.fetch_add(1, Ordering::Relaxed)
            ));
            let _ = std::fs::remove_dir_all(&p);
            std::fs::create_dir_all(&p).unwrap();
            Self(p)
        }
    }

    impl Drop for TmpDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn admin_env_keeps_allowlist_and_resets_path() {
        let tmp = TmpDir::new();
        let uid = unsafe { libc::geteuid() };
        let xauth = tmp.0.join("xauth");
        std::fs::write(&xauth, b"cookie").unwrap();
        let run = tmp.0.join("run");
        let dbus = format!("unix:path=/run/user/{uid}/bus");

        let pairs = |v: &[(&str, &str)]| -> Vec<(String, String)> {
            v.iter()
                .map(|(k, val)| ((*k).to_owned(), (*val).to_owned()))
                .collect()
        };
        let input = pairs(&[
            ("LD_PRELOAD", "/tmp/pwn.so"),
            ("LD_LIBRARY_PATH", "/tmp/lib"),
            ("PYTHONPATH", "/tmp/py"),
            ("PATH", "/tmp/evil:/usr/bin"),
            ("FOO", "bar"),
            ("DISPLAY", ":0"),
            ("XAUTHORITY", xauth.to_str().unwrap()),
            ("WAYLAND_DISPLAY", "wayland-0"),
            ("XDG_RUNTIME_DIR", "/tmp/evil-runtime"),
            ("XDG_SESSION_TYPE", "x11"),
            ("DBUS_SESSION_BUS_ADDRESS", &dbus),
            ("LANG", "en_US.UTF-8"),
            ("LANGUAGE", "en_US"),
            ("LC_ALL", "C.UTF-8"),
            ("LC_CTYPE", "C.UTF-8"),
            ("LC_MESSAGES", "en_US.UTF-8"),
            ("TERM", "xterm-256color"),
            ("HOME", "/root"),
            ("USER", "root"),
            ("LOGNAME", "root"),
            ("SHELL", "/bin/bash"),
        ]);
        let out = admin_env(uid, input, &run);
        let expected_path = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin";
        assert!(out.contains(&("PATH".into(), expected_path.into())));
        assert_eq!(out.iter().filter(|(k, _)| k == "PATH").count(), 1);
        for dropped in ["LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONPATH", "FOO"] {
            assert!(!out.iter().any(|(k, _)| k == dropped), "{dropped}");
        }
        assert!(!out.contains(&("XDG_RUNTIME_DIR".into(), "/tmp/evil-runtime".into())));
        assert!(out.contains(&(
            "XAUTHORITY".into(),
            run.join(format!("xauth-{uid}"))
                .to_string_lossy()
                .into_owned()
        )));
        for kept in [
            "DISPLAY",
            "XAUTHORITY",
            "WAYLAND_DISPLAY",
            "XDG_SESSION_TYPE",
            "DBUS_SESSION_BUS_ADDRESS",
            "LANG",
            "LANGUAGE",
            "LC_ALL",
            "LC_CTYPE",
            "LC_MESSAGES",
            "TERM",
            "HOME",
            "USER",
            "LOGNAME",
            "SHELL",
        ] {
            assert!(out.iter().any(|(k, _)| k == kept), "{kept}");
        }

        let evil = admin_env(
            uid,
            pairs(&[
                ("DISPLAY", "evil.com:0"),
                ("DBUS_SESSION_BUS_ADDRESS", "unixexec:path=/bin/sh"),
                ("WAYLAND_DISPLAY", "/tmp/sock"),
                ("XDG_SESSION_TYPE", "bogus"),
                ("XAUTHORITY", "/nonexistent"),
            ]),
            &run,
        );
        for k in [
            "DISPLAY",
            "DBUS_SESSION_BUS_ADDRESS",
            "WAYLAND_DISPLAY",
            "XDG_SESSION_TYPE",
            "XAUTHORITY",
        ] {
            assert!(!evil.iter().any(|(ek, _)| ek == k), "{k}");
        }
        assert!(evil.contains(&("PATH".into(), expected_path.into())));
    }
}
