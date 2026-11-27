//! Jobs: commands that outlive an HTTP request. Output goes to `<id>.log`, the exit code to
//! `<id>.exit`, the pid and start time to `<id>.json`, all under `C:\ProgramData\utm-mcp\jobs`
//! (SYSTEM / Administrators only, like the token).
//!
//! shortcut: the pipes belong to the `--session` child; if the supervisor restarts it, running
//! jobs lose their reader (the program may die on its next write) and no `.exit` is written for
//! them; they report `running: false` without an exit code. Fine for test VMs.

use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use desktop_kit::process::{self, ProcessInfo};
#[cfg(windows)]
use desktop_kit::session;
use desktop_kit::system::spawn::{self, Spawn};
use desktop_kit::system::token;
use desktop_kit::Error;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::api::{bad, fail, ApiErr, Res};
use crate::jobfiles::{new_log, path, prune, pump, read_exit, write_exit, Log, DIR};
use crate::joblog::{self, LOG_CAP};
use crate::{check, run};

const MAX_REPLY: usize = 1 << 20;

#[derive(Deserialize)]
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

pub fn start(r: StartReq) -> Res<Value> {
    if r.argv.is_empty() {
        return Err(bad("argv must name an executable"));
    }
    #[cfg(windows)]
    let tok = token::for_session(run::who(&r.who)?, session::current_session_id())
        .map_err(check::token_err)?;
    #[cfg(target_os = "linux")]
    let tok = token::for_session(run::who(&r.who)?).map_err(check::token_err)?;
    fs::create_dir_all(DIR).map_err(|e| fail(format!("cannot create the jobs folder: {e}")))?;
    prune();
    let (id, file) = new_log()?;
    let spawned = spawn::spawn(Spawn {
        token: &tok,
        argv: &r.argv,
        cwd: r.cwd.as_deref(),
        show: r.show,
        capture: true,
    });
    let mut child = match spawned {
        Ok(c) => c,
        Err(e) => {
            let _ = fs::remove_file(path(&id, "log"));
            return Err(check::spawn_err(e));
        }
    };
    let pid = child.pid;
    let started = process::list()
        .ok()
        .and_then(|l| l.into_iter().find(|p| p.pid == pid))
        .and_then(|p| p.started);
    let meta = Meta {
        id: id.clone(),
        pid,
        started,
        argv0: r.argv[0].clone(),
    };
    let saved = serde_json::to_vec(&meta).map(|b| fs::write(path(&id, "json"), b));
    if !matches!(saved, Ok(Ok(()))) {
        child.kill();
        let _ = fs::remove_file(path(&id, "log"));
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
    let job = id.clone();
    std::thread::spawn(move || {
        let code = loop {
            if let Some(c) = child.wait(Duration::from_secs(1)) {
                break c;
            }
        };
        // a grandchild holding a pipe open must not delay the exit file for long
        let grace = std::time::Instant::now() + Duration::from_millis(500);
        while std::time::Instant::now() < grace && !done.iter().all(|d| d.load(Ordering::SeqCst)) {
            std::thread::sleep(Duration::from_millis(10));
        }
        write_exit(&job, code as i32);
    });
    Ok(json!({ "id": id, "pid": pid }))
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
    // the exit file goes first, so the waiter thread's real exit code (from our kill) loses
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
