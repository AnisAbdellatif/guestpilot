//! Jobs: commands that outlive an HTTP request. Output goes to `<id>.log`, the exit code to
//! `<id>.exit`, the pid and start time to `<id>.json`, all under `C:\ProgramData\guestpilot\jobs`
//! (SYSTEM / Administrators only, like the token).
//!
//! Each job has its own runner, `guestpilot-agent --job <id>`, started detached by `/job/start` as
//! SYSTEM / root, so a job survives the session child and helper restarts. `start` hands the
//! request over as `<id>.req`; the runner answers with `<id>.json` (started) or `<id>.err` (not).

use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use desktop_kit::process::{self, ProcessInfo};
#[cfg(windows)]
use desktop_kit::session;
use desktop_kit::system::spawn::{self, Spawn};
use desktop_kit::system::token;
use desktop_kit::system::Who;
use desktop_kit::Error;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::api::{bad, fail, ApiErr, Res};
use crate::jobfiles::{
    ensure_dir, new_log, path, prune, pump, put, put_err, read_err, read_exit, take, write_exit,
    Log, DIR,
};
use crate::joblog::{self, LOG_CAP};
use crate::{check, run};

const MAX_REPLY: usize = 1 << 20;

#[derive(Serialize, Deserialize)]
pub struct StartReq {
    argv: Vec<String>,
    cwd: Option<String>,
    #[serde(rename = "as", default = "user")]
    who: String,
    #[serde(default)]
    show: bool,
}

fn user() -> String {
    "user".into()
}

#[derive(Deserialize)]
pub struct StopReq {
    id: String,
    #[serde(default = "yes")]
    tree: bool,
}

fn yes() -> bool {
    true
}

#[derive(Serialize, Deserialize)]
struct Meta {
    id: String,
    pid: u32,
    started: Option<u64>,
    argv0: String,
}

const WAIT_STARTED: Duration = Duration::from_secs(5);

pub fn start(r: StartReq) -> Res<Value> {
    if r.argv.is_empty() {
        return Err(bad("argv must name an executable"));
    }
    let who = run::who(&r.who)?;
    // fail fast with 403 / 409 before a runner is started
    let tok = session_token(who)?;
    drop(tok);
    ensure_dir()?;
    let alive = alive_map();
    prune(|id| {
        let (Ok(m), Ok(alive)) = (load(id), &alive) else {
            return false;
        };
        match alive.get(&m.pid) {
            None => true,
            Some(Some(now)) => m.started.is_some_and(|started| started != *now),
            Some(None) => false,
        }
    });
    // the id is reserved by the empty log file; the runner appends to it
    let (id, _) = new_log()?;
    let dir = Path::new(DIR);
    let req = serde_json::to_vec(&r).map_err(fail)?;
    if let Err(e) = put(dir, &id, "req", &req).and_then(|()| spawn_runner(&id)) {
        let _ = fs::remove_file(path(&id, "req"));
        let _ = fs::remove_file(path(&id, "log"));
        return Err(fail(format!("cannot start the job runner: {e}")));
    }
    let until = Instant::now() + WAIT_STARTED;
    while Instant::now() < until {
        if let Some(e) = read_err(dir, &id) {
            return Err(e);
        }
        if let Ok(m) = load(&id) {
            return Ok(json!({ "id": id, "pid": m.pid }));
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    Err(fail("the job did not start in time"))
}

#[cfg(windows)]
fn session_token(who: Who) -> Res<token::OwnedHandle> {
    token::for_session(who, session::current_session_id()).map_err(check::token_err)
}

#[cfg(unix)]
fn session_token(who: Who) -> Res<token::Identity> {
    run::identity(who)
}

/// Starts `current_exe --job <id>` detached from this process.
#[cfg(unix)]
fn spawn_runner(id: &str) -> std::io::Result<()> {
    use std::os::unix::process::CommandExt;
    use std::process::{Command, Stdio};
    extern "C" {
        fn setsid() -> i32;
    }
    let mut cmd = Command::new(std::env::current_exe()?);
    cmd.args(["--job", id])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    // SAFETY: setsid is async-signal-safe and touches no Rust state
    unsafe {
        cmd.pre_exec(|| match setsid() {
            -1 => Err(std::io::Error::last_os_error()),
            _ => Ok(()),
        });
    }
    // reaped on a thread so a runner that ends while the helper lives is no zombie
    let mut child = cmd.spawn()?;
    std::thread::spawn(move || {
        let _ = child.wait();
    });
    Ok(())
}

/// Windows: SYSTEM in the current session, no window, no pipes.
#[cfg(windows)]
fn spawn_runner(id: &str) -> std::io::Result<()> {
    let exe = std::env::current_exe()?.to_string_lossy().into_owned();
    let tok = session_token(Who::System).map_err(|e| std::io::Error::other(e.1.to_string()))?;
    spawn::spawn(Spawn {
        token: &tok,
        argv: &[exe, "--job".into(), id.into()],
        cwd: None,
        show: false,
        capture: false,
    })
    .map(drop)
    .map_err(std::io::Error::other)
}

/// `--job <id>`: runs one job to its end. Outlives the HTTP server and the session child.
pub fn runner(id: &str) {
    if !joblog::valid_id(id) {
        std::process::exit(2);
    }
    let dir = Path::new(DIR);
    let req = take(dir, id, "req").and_then(|b| serde_json::from_slice::<StartReq>(&b).ok());
    let started = match req {
        Some(r) => launch(id, r),
        None => Err(fail("cannot read the job request")),
    };
    if let Err(e) = started {
        let _ = put_err(dir, id, &e);
        let _ = fs::remove_file(path(id, "log"));
    }
}

/// Starts the program, records it, and returns only after it ended. `Err` means it never started.
fn launch(id: &str, r: StartReq) -> Res<()> {
    let tok = session_token(run::who(&r.who)?)?;
    let file = fs::OpenOptions::new()
        .append(true)
        .open(path(id, "log"))
        .map_err(|e| fail(format!("cannot open the job log: {e}")))?;
    let mut child = spawn::spawn(Spawn {
        token: &tok,
        argv: &r.argv,
        cwd: r.cwd.as_deref(),
        show: r.show,
        capture: true,
    })
    .map_err(check::spawn_err)?;
    let pid = child.pid;
    let started = process::list()
        .ok()
        .and_then(|l| l.into_iter().find(|p| p.pid == pid))
        .and_then(|p| p.started);
    let meta = Meta {
        id: id.to_owned(),
        pid,
        started,
        argv0: r.argv[0].clone(),
    };
    let saved = serde_json::to_vec(&meta).map(|b| fs::write(path(id, "json"), b));
    if !matches!(saved, Ok(Ok(()))) {
        child.kill();
        return Err(fail("cannot write the job record"));
    }
    let log = Arc::new(Log {
        file: Mutex::new(file),
        size: AtomicU64::new(0),
    });
    let done: Vec<_> = [child.stdout.take(), child.stderr.take()]
        .into_iter()
        .flatten()
        .map(|pipe| {
            let flag = Arc::new(AtomicBool::new(false));
            let (l, f) = (log.clone(), flag.clone());
            std::thread::spawn(move || pump(pipe, l, f));
            flag
        })
        .collect();
    let code = loop {
        if let Some(c) = child.wait(Duration::from_secs(1)) {
            break c;
        }
    };
    // a grandchild holding a pipe open must not delay the exit file for long
    let grace = Instant::now() + Duration::from_millis(500);
    while Instant::now() < grace && !done.iter().all(|d| d.load(Ordering::SeqCst)) {
        std::thread::sleep(Duration::from_millis(10));
    }
    // first writer wins: a /job/stop that already wrote -1 keeps it
    let _ = write_exit(Path::new(DIR), id, code as i32);
    Ok(())
}

fn load(id: &str) -> Res<Meta> {
    if !joblog::valid_id(id) {
        return Err(bad("bad job id"));
    }
    let raw = fs::read(path(id, "json")).map_err(|_| ApiErr::msg(404, "no such job"))?;
    serde_json::from_slice(&raw).map_err(|e| fail(format!("bad job record: {e}")))
}

fn alive_map() -> Res<HashMap<u32, Option<u64>>> {
    let all: Vec<ProcessInfo> = process::list()
        .map_err(|e| ApiErr::msg(409, format!("cannot verify job process identity: {e}")))?;
    Ok(all.into_iter().map(|p| (p.pid, p.started)).collect())
}

fn state(m: &Meta, alive: &HashMap<u32, Option<u64>>) -> (bool, Option<i32>) {
    let up = alive
        .get(&m.pid)
        .is_some_and(|s| joblog::same_process(m.started, *s));
    joblog::status(read_exit(Path::new(DIR), &m.id), up)
}

fn log_size(id: &str) -> u64 {
    fs::metadata(path(id, "log")).map_or(0, |m| m.len())
}

fn number(q: &HashMap<String, String>, key: &str, default: u64) -> Res<u64> {
    q.get(key).map_or(Ok(default), |v| {
        v.parse()
            .map_err(|_| bad(format!("{key} must be a non-negative integer")))
    })
}

pub fn get(q: &HashMap<String, String>) -> Res<Value> {
    let max = number(q, "max_bytes", 65_536)?;
    if max < 4 {
        return Err(bad("max_bytes must be at least 4"));
    }
    let m = load(q.get("id").map_or("", String::as_str))?;
    let offset = number(q, "offset", 0)?;
    let (running, exit) = state(&m, &alive_map()?);
    let size = log_size(&m.id);
    let offset = offset.min(size);
    let mut buf = Vec::new();
    let mut f =
        File::open(path(&m.id, "log")).map_err(|e| fail(format!("cannot read the log: {e}")))?;
    f.seek(SeekFrom::Start(offset)).map_err(fail)?;
    f.take(max.min(MAX_REPLY as u64))
        .read_to_end(&mut buf)
        .map_err(fail)?;
    let last = !running && offset + buf.len() as u64 >= size;
    let take = joblog::consume(&buf, last);
    let mut out = json!({
        "id": m.id, "pid": m.pid, "running": running, "size": size, "offset": offset,
        "next_offset": offset + take as u64, "text": String::from_utf8_lossy(&buf[..take]),
        // shortcut: a log that ends exactly at the cap reads as truncated
        "truncated": size >= LOG_CAP,
    });
    if let Some(code) = exit {
        out["exit_code"] = json!(code);
    }
    Ok(out)
}

pub fn stop(r: StopReq) -> Res<Value> {
    let m = load(&r.id)?;
    stop_in(Path::new(DIR), &m, r.tree, alive_map, process::kill)
}

fn stop_in(
    dir: &Path,
    m: &Meta,
    tree: bool,
    list: impl FnOnce() -> Res<HashMap<u32, Option<u64>>>,
    kill: impl FnOnce(u32, bool) -> desktop_kit::Result<()>,
) -> Res<Value> {
    let mut exit = read_exit(dir, &m.id);
    if exit.is_none() {
        let alive = list()?;
        if let Some(started) = alive.get(&m.pid) {
            if !joblog::verified_process(m.started, *started) {
                return Err(ApiErr::msg(
                    409,
                    "cannot verify job process identity: missing or mismatched start time",
                ));
            }
            // shortcut: the pinned kit only kills by PID; use an identity-bound handle when available.
            // Start times have one-second precision; PID reuse can also race this check and kill.
            if write_exit(dir, &m.id, -1)
                .map_err(|e| fail(format!("cannot write the job exit file: {e}")))?
            {
                match kill(m.pid, tree) {
                    Ok(()) | Err(Error::NotFound(_)) => {}
                    Err(e) => {
                        let _ = fs::remove_file(dir.join(format!("{}.exit", m.id)));
                        return Err(e.into());
                    }
                }
            }
            exit = read_exit(dir, &m.id);
        }
    }
    Ok(json!({ "ok": true, "id": m.id, "running": false, "exit_code": exit }))
}

pub fn list() -> Res<Value> {
    let alive = alive_map()?;
    let mut ids: Vec<String> = fs::read_dir(DIR)
        .into_iter()
        .flatten()
        .flatten()
        .filter_map(|e| {
            let name = e.file_name().to_string_lossy().into_owned();
            name.strip_suffix(".json")
                .filter(|id| joblog::valid_id(id))
                .map(str::to_owned)
        })
        .collect();
    ids.sort_unstable_by(|a, b| b.cmp(a));
    let jobs = ids.iter().filter_map(|id| load(id).ok()).map(|m| {
        let (running, exit) = state(&m, &alive);
        let mut j = json!({
            "id": m.id, "pid": m.pid, "running": running, "size": log_size(&m.id), "argv0": m.argv0,
        });
        if let Some(code) = exit {
            j["exit_code"] = json!(code);
        }
        j
    });
    Ok(Value::Array(jobs.collect()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::jobfiles::{put, tests::scratch};

    fn meta(started: Option<u64>) -> Meta {
        Meta {
            id: "20231114-221320-00ab".into(),
            pid: 123,
            started,
            argv0: "test".into(),
        }
    }

    #[test]
    fn uncertain_identity_never_kills_or_records_exit() {
        let d = scratch("stop-uncertain");
        for (recorded, observed) in [
            (None, None),
            (None, Some(5)),
            (Some(5), None),
            (Some(5), Some(9)),
        ] {
            let m = meta(recorded);
            let e = stop_in(
                &d,
                &m,
                true,
                || Ok(HashMap::from([(m.pid, observed)])),
                |_, _| panic!("must not kill"),
            )
            .unwrap_err();
            assert_eq!(e.0, 409);
            assert!(e.1["error"].as_str().unwrap().contains("identity"));
            assert!(!d.join(format!("{}.exit", m.id)).exists());
        }
        let m = meta(Some(5));
        let e = stop_in(
            &d,
            &m,
            true,
            || Err(ApiErr::msg(409, "cannot enumerate processes")),
            |_, _| panic!("must not kill"),
        )
        .unwrap_err();
        assert_eq!(e.0, 409);
        assert!(!d.join(format!("{}.exit", m.id)).exists());
        fs::remove_dir_all(d).unwrap();
    }

    #[test]
    fn verified_stop_and_recorded_result_are_idempotent() {
        let d = scratch("stop-verified");
        let m = meta(Some(5));
        let result = stop_in(
            &d,
            &m,
            true,
            || Ok(HashMap::from([(m.pid, Some(5))])),
            |pid, tree| {
                assert_eq!(pid, m.pid);
                assert!(tree);
                assert_eq!(read_exit(&d, &m.id), Some(-1));
                Ok(())
            },
        )
        .unwrap();
        assert_eq!(
            result,
            json!({"ok":true, "id":m.id, "running":false, "exit_code":-1})
        );
        let again = stop_in(
            &d,
            &m,
            true,
            || panic!("finished job needs no process listing"),
            |_, _| panic!("must not kill"),
        )
        .unwrap();
        assert_eq!(again, result);
        fs::remove_file(d.join(format!("{}.exit", m.id))).unwrap();
        write_exit(&d, &m.id, 0).unwrap();
        let finished = stop_in(
            &d,
            &m,
            true,
            || panic!("finished"),
            |_, _| panic!("must not kill"),
        )
        .unwrap();
        assert_eq!(finished["exit_code"], 0);
        fs::remove_dir_all(d).unwrap();
    }

    #[test]
    fn absent_process_is_not_killed_or_given_a_synthetic_result() {
        let d = scratch("stop-gone");
        let m = meta(Some(5));
        let result = stop_in(
            &d,
            &m,
            false,
            || Ok(HashMap::new()),
            |_, _| panic!("must not kill"),
        )
        .unwrap();
        assert_eq!(result["running"], false);
        assert_eq!(result["exit_code"], Value::Null);
        assert!(read_exit(&d, &m.id).is_none());
        fs::remove_dir_all(d).unwrap();
    }

    #[test]
    fn stop_preserves_kill_error_cleanup_and_reports_marker_errors() {
        let d = scratch("stop-errors");
        let m = meta(Some(5));
        let list = || Ok(HashMap::from([(m.pid, Some(5))]));
        let e = stop_in(&d, &m, false, list, |_, _| {
            Err(Error::Os("kill denied".into()))
        })
        .unwrap_err();
        assert_eq!(e.0, 500);
        assert!(!d.join(format!("{}.exit", m.id)).exists());
        put(&d, &m.id, "exit", b"invalid").unwrap();
        let e = stop_in(&d, &m, false, list, |_, _| {
            panic!("cannot record exit; must not kill")
        })
        .unwrap_err();
        assert_eq!(e.0, 500);
        assert!(e.1["error"].as_str().unwrap().contains("exit file"));
        fs::remove_dir_all(d).unwrap();
    }

    #[test]
    fn log_rejects_chunks_smaller_than_one_unicode_scalar() {
        for max in 0..4 {
            let q = HashMap::from([("max_bytes".into(), max.to_string())]);
            let e = get(&q).unwrap_err();
            assert_eq!(e.0, 400);
            assert_eq!(e.1["error"], "max_bytes must be at least 4");
        }
    }
}
