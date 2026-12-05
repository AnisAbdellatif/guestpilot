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

/// Only a selected window's own tree establishes a prompt's target.
fn prompts(
    now: &[WindowInfo],
    selected: &[i64],
    mut tree: impl FnMut(i64) -> Option<Value>,
) -> Vec<(i64, Dialog)> {
    let mut out = Vec::new();
    for w in now.iter().filter(|w| selected.contains(&w.hwnd)) {
        if let Some(tree) = tree(w.hwnd) {
            out.extend(closebtn::inside(&tree).into_iter().map(|d| (w.hwnd, d)));
        }
    }
    out
}

fn ambiguous(now: &[WindowInfo], snapshot: &[WindowInfo]) -> Vec<i64> {
    // desktop-kit exposes no owner/transient-parent relation: neither PID nor novelty proves ownership.
    now.iter()
        .filter(|w| !snapshot.iter().any(|old| old.hwnd == w.hwnd))
        .map(|w| w.hwnd)
        .collect()
}

fn kill_targets(
    now: &[WindowInfo],
    selected: &[i64],
    handle_only: bool,
    kill: bool,
    left_open: bool,
) -> BTreeSet<u32> {
    now.iter()
        .filter(|w| kill && !left_open && selected.contains(&w.hwnd))
        .filter(|w| {
            !handle_only
                || !now
                    .iter()
                    .any(|other| other.pid == w.pid && !selected.contains(&other.hwnd))
        })
        .map(|w| w.pid)
        .collect()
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
    let snapshot = window::list();
    let targets: Vec<&WindowInfo> = snapshot
        .iter()
        .filter(|w| sel.matches(w.hwnd, w.pid, &w.process))
        .collect();
    if targets.is_empty() {
        return Err(ApiErr::msg(404, "no matching window"));
    }
    let initial: Vec<i64> = targets.iter().map(|w| w.hwnd).collect();
    let mut unverified = BTreeSet::new();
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
        unverified.extend(ambiguous(&now, &snapshot));
        if !unverified.is_empty() {
            left_open = true;
            break;
        }
        if !now.iter().any(|w| initial.contains(&w.hwnd)) {
            break;
        }
        let found = prompts(&now, &initial, |hwnd| {
            // shortcut: prompts beyond 600 nodes can be missed; raise the cap for larger UIs.
            uia::tree(&ui, Some(hwnd), 12, 600)
                .ok()
                .and_then(|n| serde_json::to_value(n).ok())
        });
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
    let now = window::list();
    unverified.extend(ambiguous(&now, &snapshot));
    left_open |= !unverified.is_empty();
    let hwnds: Vec<i64> = {
        let mut v = initial.clone();
        v.extend(seen.iter().map(|s| s.hwnd));
        v.extend(unverified);
        v
    };
    let mut killed = Vec::new();
    let mut still: Vec<WindowInfo> = now
        .iter()
        .filter(|w| hwnds.contains(&w.hwnd))
        .cloned()
        .collect();
    if r.kill && !left_open {
        let victims = kill_targets(
            &now,
            &initial,
            matches!(sel, check::Sel::Hwnd(_)),
            r.kill,
            left_open,
        );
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

    fn window(hwnd: i64, pid: u32) -> WindowInfo {
        WindowInfo {
            hwnd,
            pid,
            title: format!("window {hwnd}"),
            class: String::new(),
            process: "editor".into(),
            x: 0,
            y: 0,
            width: 100,
            height: 100,
            focused: false,
            minimized: false,
            maximized: false,
        }
    }

    #[test]
    fn close_never_searches_same_pid_sibling_or_its_preexisting_dialog() {
        let snapshot = vec![window(1, 777), window(2, 777), window(3, 777)];
        let mut searched = Vec::new();
        let found = prompts(&snapshot, &[1], |hwnd| {
            searched.push(hwnd);
            Some(json!({"role": "Window", "children": []}))
        });
        assert_eq!(searched, [1]);
        assert!(found.is_empty());
        assert!(ambiguous(&snapshot, &snapshot).is_empty());
        assert!(kill_targets(&snapshot, &[1], true, true, false).is_empty());
        assert_eq!(
            kill_targets(&snapshot, &[1, 2, 3], false, true, false),
            BTreeSet::from([777])
        );
    }

    #[test]
    fn close_keeps_verified_in_target_save_dialog() {
        let now = [window(1, 777)];
        let found = prompts(&now, &[1], |_| {
            Some(
                serde_json::from_str(include_str!("../tests/fixtures/notepad_save_dialog.json"))
                    .unwrap(),
            )
        });
        assert_eq!(found.len(), 1);
        assert_eq!(found[0].0, 1);
        assert_eq!(closebtn::pick_discard(&found[0].1.buttons), Some(1));
    }

    #[test]
    fn close_new_prompt_is_ambiguous_regardless_of_pid_and_blocks_kill() {
        let snapshot = [window(1, 777), window(2, 777)];
        for pid in [777, 999] {
            let now = [window(1, 777), window(2, 777), window(3, pid)];
            let unknown = ambiguous(&now, &snapshot);
            assert_eq!(unknown, [3]);
            let mut searched = Vec::new();
            prompts(&now, &[1], |hwnd| {
                searched.push(hwnd);
                None
            });
            assert_eq!(searched, [1]);
            assert!(kill_targets(&now, &[1], true, true, !unknown.is_empty()).is_empty());
            assert!(kill_targets(&now, &[1, 2], false, true, !unknown.is_empty()).is_empty());
        }
    }

    #[test]
    fn close_kill_preserves_handle_scope_but_allows_explicit_process_scope() {
        let now = [window(1, 777), window(2, 888)];
        assert_eq!(
            kill_targets(&now, &[1], true, true, false),
            BTreeSet::from([777])
        );
        assert!(kill_targets(&now, &[1], true, false, false).is_empty());
        assert!(kill_targets(&now, &[1], true, true, true).is_empty());
        let siblings = [window(1, 777), window(2, 777)];
        assert!(kill_targets(&siblings, &[1], true, true, false).is_empty());
        assert_eq!(
            kill_targets(&siblings, &[1, 2], false, true, false),
            BTreeSet::from([777])
        );
    }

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
