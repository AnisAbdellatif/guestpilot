//! POST /wait: block until a window appears / goes away / takes the foreground, a process exits,
//! or the screen changes and settles.

use std::time::{Duration, Instant};

#[cfg(windows)]
use desktop_kit::system::{desktop, uac};
use desktop_kit::window::{self, WindowInfo};
use desktop_kit::{capture, image, Result};
use serde::Deserialize;
use serde_json::{json, Value};
#[cfg(windows)]
use windows::Win32::Foundation::{CloseHandle, WAIT_OBJECT_0};
#[cfg(windows)]
use windows::Win32::System::Threading::{OpenProcess, WaitForSingleObject, PROCESS_SYNCHRONIZE};

#[cfg(unix)]
use crate::api::ApiErr;
use crate::api::{bad, Res};
use crate::check;
use crate::wins::window_json;

const POLL: Duration = Duration::from_millis(200);
const CHANGED: f64 = 0.005;

fn default_timeout() -> u64 {
    30_000
}
fn default_settle() -> u64 {
    500
}

#[derive(Deserialize)]
pub struct WaitReq {
    #[serde(rename = "for")]
    what: String,
    title: Option<String>,
    process: Option<String>,
    pid: Option<u32>,
    #[serde(default = "default_timeout")]
    timeout_ms: u64,
    #[serde(default = "default_settle")]
    settle_ms: u64,
}

impl WaitReq {
    fn matches(&self, w: &WindowInfo) -> bool {
        self.title
            .as_ref()
            .is_none_or(|t| w.title.to_lowercase().contains(&t.to_lowercase()))
            && self
                .process
                .as_ref()
                .is_none_or(|p| w.process.eq_ignore_ascii_case(p))
    }
}

/// Grayscale thumbnail (1/8 scale) of the whole screen.
fn thumb() -> Result<Vec<u8>> {
    let frame = capture::grab(capture::virtual_screen())?;
    let small = image::downscale_box(&frame, (frame.width / 8).max(1));
    Ok(image::to_gray(&small))
}

#[cfg(target_os = "linux")]
fn process_gone(pid: u32) -> bool {
    // gone, or a zombie (state `Z`: after the `)` ending the command name)
    std::fs::read_to_string(format!("/proc/{pid}/stat"))
        .ok()
        .and_then(|s| {
            s.rsplit_once(')')
                .map(|(_, r)| r.trim_start().starts_with('Z'))
        })
        .unwrap_or(true)
}

#[cfg(target_os = "macos")]
fn process_gone(pid: u32) -> bool {
    desktop_kit::process::list().is_ok_and(|l| !l.iter().any(|p| p.pid == pid))
}

#[cfg(windows)]
fn process_gone(pid: u32) -> bool {
    unsafe {
        match OpenProcess(PROCESS_SYNCHRONIZE, false, pid) {
            Ok(h) => {
                let exited = WaitForSingleObject(h, 0) == WAIT_OBJECT_0;
                let _ = CloseHandle(h);
                exited
            }
            Err(_) => true,
        }
    }
}

pub fn wait(r: WaitReq) -> Res<Value> {
    let timeout = check::timeout_ms(r.timeout_ms, 3_600_000)?;
    let settle = check::timeout_ms(r.settle_ms, 600_000)?;
    if matches!(r.what.as_str(), "window" | "window_gone" | "foreground")
        && r.title.is_none()
        && r.process.is_none()
    {
        return Err(bad("give title and/or process"));
    }
    if r.what == "process_exit" && r.pid.is_none() {
        return Err(bad("process_exit needs pid"));
    }
    let known = [
        "window",
        "window_gone",
        "process_exit",
        "screen_change",
        "foreground",
        "uac",
    ];
    if !known.contains(&r.what.as_str()) {
        return Err(bad(format!(
            "unknown wait kind {:?}: {}",
            r.what,
            known.join(", ")
        )));
    }
    #[cfg(unix)]
    if r.what == "uac" {
        return Err(ApiErr::msg(422, "waiting for UAC needs Windows"));
    }
    let start = Instant::now();
    let deadline = start + Duration::from_millis(timeout);
    let first = if r.what == "screen_change" {
        thumb()?
    } else {
        Vec::new()
    };
    let (mut prev, mut changed, mut stable_since) = (first.clone(), false, Instant::now());
    loop {
        // the input desktop flips to Winlogon for UAC and the lock screen; follow it
        #[cfg(windows)]
        let _ = desktop::attach_input();
        let found = match r.what.as_str() {
            #[cfg(windows)]
            "uac" => uac::pending().map(|_| None),
            "window" => window::list().into_iter().find(|w| r.matches(w)).map(Some),
            "foreground" => window::list()
                .into_iter()
                .find(|w| w.focused && r.matches(w))
                .map(Some),
            "window_gone" => window::list().iter().all(|w| !r.matches(w)).then_some(None),
            "process_exit" => process_gone(r.pid.unwrap_or(0)).then_some(None),
            _ => {
                let now = thumb()?;
                if !changed && image::change_ratio(&first, &now) > CHANGED {
                    (changed, stable_since) = (true, Instant::now());
                } else if changed && image::change_ratio(&prev, &now) > CHANGED {
                    stable_since = Instant::now();
                }
                prev = now;
                (changed && stable_since.elapsed() >= Duration::from_millis(settle)).then_some(None)
            }
        };
        if let Some(window) = found {
            let mut out = json!({ "ok": true, "waited_ms": start.elapsed().as_millis() as u64 });
            if let Some(w) = window {
                out["window"] = window_json(&w);
            }
            return Ok(out);
        }
        if Instant::now() >= deadline {
            return Ok(json!({ "ok": false, "waited_ms": start.elapsed().as_millis() as u64 }));
        }
        std::thread::sleep(POLL);
    }
}
