//! POST /close: close windows politely, answer their save prompts, kill what is left.

use std::collections::BTreeSet;
use std::time::{Duration, Instant};

use desktop_kit::uia::{self, Act, Query, Ui};
use desktop_kit::window::{self, Action, WindowInfo};
use desktop_kit::{process, Error};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::api::{ApiErr, Res};
use crate::closebtn::{self, Dialog};
use crate::{check, ps};

const POLL: Duration = Duration::from_millis(200);
const CLICK_AGAIN: Duration = Duration::from_millis(1500);
const MAX_CLICKS: u32 = 3;

fn yes() -> bool {
    true
}
fn default_timeout() -> u64 {
    5000
}

#[derive(Deserialize)]
pub struct CloseReq {
    hwnd: Option<i64>,
    pid: Option<u32>,
    process: Option<String>,
    #[serde(default = "yes")]
    discard: bool,
    #[serde(default = "default_timeout")]
    timeout_ms: u64,
    #[serde(default = "yes")]
    kill: bool,
}

/// A prompt seen so far, keyed by the window that shows it and its title.
struct Seen {
    hwnd: i64,
    title: String,
    clicked: Option<String>,
    at: Option<Instant>,
    clicks: u32,
}

fn alive(hwnds: &[i64]) -> Vec<WindowInfo> {
    window::list()
        .into_iter()
        .filter(|w| hwnds.contains(&w.hwnd))
        .collect()
}

/// Every prompt now showing: inside the original windows, or as new windows of the same programs.
fn prompts(
    ui: &Ui,
    now: &[WindowInfo],
    initial: &[i64],
    pids: &BTreeSet<u32>,
) -> Vec<(i64, Dialog)> {
    let mut out = Vec::new();
    for w in now.iter().filter(|w| pids.contains(&w.pid)) {
        // shortcut: the tree is cut at 600 nodes, so a prompt deep in a huge UI can be missed
        let Some(tree) = uia::tree(ui, Some(w.hwnd), 12, 600)
            .ok()
            .and_then(|n| serde_json::to_value(n).ok())
        else {
            continue;
        };
        if initial.contains(&w.hwnd) {
            out.extend(closebtn::inside(&tree).into_iter().map(|d| (w.hwnd, d)));
        } else {
            out.extend(closebtn::whole(&tree).map(|d| (w.hwnd, d)));
        }
    }
    out
}

fn click(ui: &Ui, hwnd: i64, d: &Dialog) -> Option<String> {
    let b = &d.buttons[closebtn::pick_discard(&d.buttons)?];
    let q = Query {
        name: Some(b.name.clone()).filter(|n| !n.is_empty()),
        role: Some("Button".into()),
        id: Some(b.id.clone()).filter(|i| !i.is_empty()),
    };
    uia::act(ui, Some(hwnd), &q, 0, Act::Invoke)
        .ok()
        .map(|_| b.name.clone())
}

fn dialog_json(s: &Seen) -> Value {
    json!({ "hwnd": s.hwnd, "title": s.title, "clicked": s.clicked })
}

#[cfg(target_os = "linux")]
fn proc_uid(pid: u32) -> Option<u32> {
    use std::os::unix::fs::MetadataExt;
    std::fs::metadata(format!("/proc/{pid}"))
        .ok()
        .map(|m| m.uid())
}

fn allow_kill(pid: u32, chain: &[u32], owner_check: Option<(Option<u32>, Option<u32>)>) -> bool {
    if check::kill_guard(pid, false, chain).is_err() {
        return false;
    }
    match owner_check {
        None => true,
        Some((Some(proc_uid), Some(session_uid))) => proc_uid == session_uid,
        Some(_) => false,
    }
}

pub fn close(r: CloseReq) -> Res<Value> {
    let sel = check::close_selector(r.hwnd, r.pid, r.process.as_deref())?;
    let timeout = check::close_timeout(r.timeout_ms)?;
    let targets: Vec<WindowInfo> = window::list()
        .into_iter()
        .filter(|w| sel.matches(w.hwnd, w.pid, &w.process))
        .collect();
    if targets.is_empty() {
        return Err(ApiErr::msg(404, "no matching window"));
    }
    let initial: Vec<i64> = targets.iter().map(|w| w.hwnd).collect();
    let pids: BTreeSet<u32> = targets.iter().map(|w| w.pid).collect();
    for w in &targets {
        let _ = window::act(w.hwnd, Action::Close);
    }
    let ui = Ui::new()?;
    let deadline = Instant::now() + Duration::from_millis(timeout);
    let mut seen: Vec<Seen> = Vec::new();
    let mut left_open = false;
    loop {
        std::thread::sleep(POLL);
        let now = window::list();
        let open = now.iter().any(|w| initial.contains(&w.hwnd));
        let ours = now
            .iter()
            .any(|w| pids.contains(&w.pid) && !initial.contains(&w.hwnd));
        if !open && !ours {
            break;
        }
        let found = prompts(&ui, &now, &initial, &pids);
        if !open && found.is_empty() {
            break;
        }
        for (hwnd, d) in found {
            let i = match seen
                .iter()
                .position(|s| s.hwnd == hwnd && s.title == d.title)
            {
                Some(i) => i,
                None => {
                    seen.push(Seen {
                        hwnd,
                        title: d.title.clone(),
                        clicked: None,
                        at: None,
                        clicks: 0,
                    });
                    seen.len() - 1
                }
            };
            let s = &mut seen[i];
            let due = s.at.is_none_or(|t| t.elapsed() >= CLICK_AGAIN) && s.clicks < MAX_CLICKS;
            if r.discard && due {
                s.at = Some(Instant::now());
                s.clicks += 1;
                s.clicked = click(&ui, hwnd, &d).or(s.clicked.take());
            }
        }
        if !r.discard && !seen.is_empty() {
            left_open = true;
            break;
        }
        if Instant::now() >= deadline {
            break;
        }
    }
    let hwnds: Vec<i64> = {
        let mut v = initial.clone();
        v.extend(seen.iter().map(|s| s.hwnd));
        v
    };
    let mut killed = Vec::new();
    let mut still = alive(&hwnds);
    if r.kill && !left_open {
        let victims: BTreeSet<u32> = still
            .iter()
            .filter(|w| initial.contains(&w.hwnd))
            .map(|w| w.pid)
            .collect();
        if !victims.is_empty() {
            let rows: Vec<(u32, u32)> = process::list()?.iter().map(|p| (p.pid, p.ppid)).collect();
            let chain = ps::ancestry(&rows, std::process::id());
            #[cfg(target_os = "linux")]
            let session_uid = desktop_kit::session::graphical().map(|g| g.uid);
            for pid in victims {
                #[cfg(target_os = "linux")]
                let owner = Some((proc_uid(pid), session_uid));
                #[cfg(not(target_os = "linux"))]
                let owner = None;
                if !allow_kill(pid, &chain, owner) {
                    continue;
                }
                match process::kill(pid, false) {
                    Ok(()) => killed.push(pid),
                    Err(Error::NotFound(_)) => {}
                    Err(e) => return Err(e.into()),
                }
            }
        }
        std::thread::sleep(POLL);
        still = alive(&hwnds);
    }
    let closed: Vec<i64> = initial
        .iter()
        .copied()
        .filter(|h| !still.iter().any(|w| w.hwnd == *h))
        .collect();
    let left: Vec<i64> = still.iter().map(|w| w.hwnd).collect();
    let dialogs: Vec<Value> = seen.iter().map(dialog_json).collect();
    Ok(json!({ "closed": closed, "dialogs": dialogs, "killed": killed, "left": left }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn allow_kill_enforces_guard_and_optional_owner() {
        let chain = [100, 50, 10];
        for bad in [0, 4, 100, 50] {
            assert!(!allow_kill(bad, &chain, None), "pid {bad}");
            assert!(
                !allow_kill(bad, &chain, Some((Some(1000), Some(1000)))),
                "pid {bad} with matching owner"
            );
        }
        // Ancestor above supervisor is allowed when tree=false (matches ps/kill).
        assert!(allow_kill(10, &chain, None));
        assert!(allow_kill(777, &chain, None));
        assert!(allow_kill(777, &chain, Some((Some(1000), Some(1000)))));
        assert!(!allow_kill(777, &chain, Some((Some(0), Some(1000)))));
        assert!(!allow_kill(777, &chain, Some((Some(1000), None))));
        assert!(!allow_kill(777, &chain, Some((None, Some(1000)))));
    }
}
