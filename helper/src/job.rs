//! Jobs: commands that outlive an HTTP request. Output goes to `<id>.log`, the exit code to
//! `<id>.exit`, the pid and start time to `<id>.json`, all under `C:\ProgramData\utm-mcp\jobs`
//! (SYSTEM / Administrators only, like the token).
//!
//! Each job has its own runner, `utm-helper --job <id>`, started detached by `/job/start` as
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
    new_log, path, prune, pump, put, put_err, read_err, read_exit, take, write_exit, Log, DIR,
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
    fs::create_dir_all(DIR).map_err(|e| fail(format!("cannot create the jobs folder: {e}")))?;
    prune();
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

#[cfg(target_os = "linux")]
fn session_token(who: Who) -> Res<token::Identity> {
    token::for_session(who).map_err(check::token_err)
}

/// Starts `current_exe --job <id>` detached from this process.
#[cfg(target_os = "linux")]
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
    write_exit(id, code as i32);
    Ok(())
}

fn load(id: &str) -> Res<Meta> {
    if !joblog::valid_id(id) {
        return Err(bad("bad job id"));
    }
    let raw = fs::read(path(id, "json")).map_err(|_| ApiErr::msg(404, "no such job"))?;
    serde_json::from_slice(&raw).map_err(|e| fail(format!("bad job record: {e}")))
}

fn alive_map() -> HashMap<u32, Option<u64>> {
    let all: Vec<ProcessInfo> = process::list().unwrap_or_default();
    all.into_iter().map(|p| (p.pid, p.started)).collect()
}

fn state(m: &Meta, alive: &HashMap<u32, Option<u64>>) -> (bool, Option<i32>) {
    let up = alive
        .get(&m.pid)
        .is_some_and(|s| joblog::same_process(m.started, *s));
    joblog::status(read_exit(&m.id), up)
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
    let m = load(q.get("id").map_or("", String::as_str))?;
    let offset = number(q, "offset", 0)?;
    let max = number(q, "max_bytes", 65_536)?;
    if max == 0 {
        return Err(bad("max_bytes must be at least 1"));
    }
    let (running, exit) = state(&m, &alive_map());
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
    let alive = alive_map();
    let (running, _) = state(&m, &alive);
    // the exit file goes first, so the runner's real exit code (from our kill) loses
    if running && write_exit(&m.id, -1) {
        match process::kill(m.pid, r.tree) {
            Ok(()) | Err(Error::NotFound(_)) => {}
            Err(e) => {
                let _ = fs::remove_file(path(&m.id, "exit"));
                return Err(e.into());
            }
        }
    }
    let (running, exit) = state(&m, &alive_map());
    Ok(json!({ "ok": true, "id": m.id, "running": running, "exit_code": exit }))
}

pub fn list() -> Res<Value> {
    let alive = alive_map();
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
