//! Request validation and kit-error → status mapping for the endpoints, kept free of Windows
//! types so it is unit-tested on any host.

use desktop_kit::Error;

use crate::api::{bad, ApiErr, Res};

pub enum UiAct {
    Invoke,
    SetValue(String),
    Toggle,
    Select,
    Expand,
    Collapse,
    Focus,
}

/// Validates `/ui/act`'s action before any element is looked up.
pub fn ui_act(action: &str, value: Option<&str>) -> Res<UiAct> {
    Ok(match action {
        "invoke" => UiAct::Invoke,
        "set_value" => UiAct::SetValue(value.ok_or_else(|| bad("set_value needs value"))?.to_string()),
        "toggle" => UiAct::Toggle,
        "select" => UiAct::Select,
        "expand" => UiAct::Expand,
        "collapse" => UiAct::Collapse,
        "focus" => UiAct::Focus,
        other => {
            return Err(bad(format!(
                "unknown action {other:?}: invoke, focus, set_value, toggle, select, expand or collapse"
            )))
        }
    })
}

/// `/uac`'s action: None = inspect, Some(true) = allow, Some(false) = deny.
#[cfg_attr(not(windows), allow(dead_code))] // Windows-only: /uac
pub fn uac_action(action: &str) -> Res<Option<bool>> {
    match action {
        "inspect" => Ok(None),
        "allow" => Ok(Some(true)),
        "deny" => Ok(Some(false)),
        other => Err(bad(format!(
            "unknown action {other:?}: inspect, allow or deny"
        ))),
    }
}

/// `/run`: the token for the identity can't be had (not an admin → 403, no user session → 409).
pub fn token_err(e: Error) -> ApiErr {
    match e {
        Error::Unsupported(m) => ApiErr::msg(403, m),
        Error::NotFound(m) => ApiErr::msg(409, m),
        e => e.into(),
    }
}

/// `/run`: a program that can't be started is the caller's mistake.
pub fn spawn_err(e: Error) -> ApiErr {
    match e {
        Error::Os(m) if m.starts_with("cannot start") => bad(m),
        e => e.into(),
    }
}

/// `/uac` allow/deny: a credentials prompt (non-admin user) can't be answered.
#[cfg_attr(not(windows), allow(dead_code))] // Windows-only: /uac
pub fn uac_answer_err(e: Error) -> ApiErr {
    match e {
        Error::Unsupported(m) => ApiErr::msg(409, m),
        e => e.into(),
    }
}

/// `/ps` `sample_ms`: absent = 0, at most 5000.
pub fn sample_ms(v: Option<&str>) -> Res<u64> {
    let n: u64 = v
        .map_or(Ok(0), str::parse)
        .map_err(|_| bad("sample_ms must be a number from 0 to 5000"))?;
    if n > 5000 {
        return Err(bad("sample_ms must be at most 5000"));
    }
    Ok(n)
}

/// `/ps/kill` refuses pids `<= 1`, pid `4`, pids `> i32::MAX` (which wrap negative in `kill`),
/// this process and its supervisor (`chain[1]`); a tree kill also refuses any ancestor of ours,
/// since the walk would take us down with it.
pub fn kill_guard(pid: u32, tree: bool, chain: &[u32]) -> Res<()> {
    let ours = chain.first() == Some(&pid) || chain.get(1) == Some(&pid);
    if pid <= 1 || pid == 4 || pid > i32::MAX as u32 || ours || (tree && chain.contains(&pid)) {
        return Err(ApiErr::msg(
            403,
            "refusing to kill the helper, its supervisor or a system process",
        ));
    }
    Ok(())
}

/// Which windows `/close` acts on.
pub enum Sel {
    Hwnd(i64),
    Pid(u32),
    Process(String),
}

impl Sel {
    pub fn matches(&self, hwnd: i64, pid: u32, process: &str) -> bool {
        match self {
            Sel::Hwnd(h) => *h == hwnd,
            Sel::Pid(p) => *p == pid,
            Sel::Process(n) => n.eq_ignore_ascii_case(process),
        }
    }
}

/// `/close`: exactly one of hwnd, pid, process.
pub fn close_selector(hwnd: Option<i64>, pid: Option<u32>, process: Option<&str>) -> Res<Sel> {
    match (hwnd, pid, process) {
        (Some(h), None, None) => Ok(Sel::Hwnd(h)),
        (None, Some(p), None) => Ok(Sel::Pid(p)),
        (None, None, Some(n)) if !n.trim().is_empty() => Ok(Sel::Process(n.trim().to_string())),
        _ => Err(bad("give exactly one of hwnd, pid or process")),
    }
}

/// `/close` `timeout_ms`: at most two minutes.
pub fn close_timeout(ms: u64) -> Res<u64> {
    timeout_ms(ms, 120_000)
}

/// Validates a millisecond timeout against an upper cap.
pub fn timeout_ms(ms: u64, max: u64) -> Res<u64> {
    if ms > max {
        return Err(bad(format!("timeout_ms must be at most {max}")));
    }
    Ok(ms)
}

/// `/ui/tree` bounds: depth at most 64 (UIA/AT-SPI recursion), nodes in `1..=10_000`.
pub fn ui_tree(max_depth: u32, max_nodes: usize) -> Res<(u32, usize)> {
    if max_depth > 64 {
        return Err(bad("max_depth must be at most 64"));
    }
    if !(1..=10_000).contains(&max_nodes) {
        return Err(bad("max_nodes must be between 1 and 10000"));
    }
    Ok((max_depth, max_nodes))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn code(e: ApiErr) -> u16 {
        e.0
    }

    #[test]
    fn ui_act_rejects_bad_requests_with_400() {
        assert_eq!(code(ui_act("smash", None).err().unwrap()), 400);
        assert_eq!(code(ui_act("set_value", None).err().unwrap()), 400);
        assert!(matches!(ui_act("set_value", Some("x")), Ok(UiAct::SetValue(v)) if v == "x"));
        for a in ["invoke", "toggle", "select", "expand", "collapse", "focus"] {
            assert!(ui_act(a, None).is_ok(), "{a}");
        }
    }

    #[test]
    fn uac_action_maps_to_decision() {
        assert_eq!(uac_action("inspect").unwrap(), None);
        assert_eq!(uac_action("allow").unwrap(), Some(true));
        assert_eq!(uac_action("deny").unwrap(), Some(false));
        assert_eq!(code(uac_action("maybe").err().unwrap()), 400);
    }

    #[test]
    fn run_errors_map_to_statuses() {
        assert_eq!(code(token_err(Error::Unsupported("not an admin"))), 403);
        assert_eq!(code(token_err(Error::NotFound("no session".into()))), 409);
        assert_eq!(code(token_err(Error::Locked)), 409);
        assert_eq!(code(token_err(Error::Os("x".into()))), 500);
        assert_eq!(
            code(spawn_err(Error::Os("cannot start x.exe: gone".into()))),
            400
        );
        assert_eq!(code(spawn_err(Error::Os("other".into()))), 500);
        assert_eq!(code(spawn_err(Error::NotFound("x".into()))), 404);
    }

    #[test]
    fn uac_credentials_prompt_is_409() {
        assert_eq!(
            code(uac_answer_err(Error::Unsupported("credentials prompt"))),
            409
        );
        assert_eq!(code(uac_answer_err(Error::Locked)), 409);
        assert_eq!(code(uac_answer_err(Error::Os("x".into()))), 500);
    }

    #[test]
    fn sample_ms_is_bounded() {
        assert_eq!(sample_ms(None).unwrap(), 0);
        assert_eq!(sample_ms(Some("500")).unwrap(), 500);
        assert_eq!(sample_ms(Some("5000")).unwrap(), 5000);
        for v in ["5001", "-1", "x", ""] {
            assert_eq!(code(sample_ms(Some(v)).err().unwrap()), 400, "{v}");
        }
    }

    #[test]
    fn kill_guard_protects_the_helper_and_system() {
        let chain = [100, 50, 10];
        for (pid, tree) in [
            (0, false),
            (1, false),
            (4, false),
            (i32::MAX as u32 + 1, false),
            (u32::MAX, false),
            (100, false),
            (50, false),
            (10, true),
            (50, true),
        ] {
            assert_eq!(
                code(kill_guard(pid, tree, &chain).err().unwrap()),
                403,
                "{pid} {tree}"
            );
        }
        assert!(kill_guard(10, false, &chain).is_ok());
        assert!(kill_guard(777, true, &chain).is_ok());
        assert!(kill_guard(i32::MAX as u32, false, &chain).is_ok());
    }

    #[test]
    fn close_needs_exactly_one_selector() {
        assert!(matches!(
            close_selector(Some(5), None, None),
            Ok(Sel::Hwnd(5))
        ));
        assert!(matches!(
            close_selector(None, Some(7), None),
            Ok(Sel::Pid(7))
        ));
        assert!(
            matches!(close_selector(None, None, Some(" notepad.exe ")), Ok(Sel::Process(n)) if n == "notepad.exe")
        );
        for (h, p, n) in [
            (None, None, None),
            (Some(1), Some(2), None),
            (Some(1), None, Some("x")),
            (None, None, Some("  ")),
        ] {
            assert_eq!(code(close_selector(h, p, n).err().unwrap()), 400);
        }
    }

    #[test]
    fn selectors_match_the_right_window_field() {
        assert!(Sel::Hwnd(5).matches(5, 1, "a.exe"));
        assert!(!Sel::Hwnd(5).matches(6, 1, "a.exe"));
        assert!(Sel::Pid(1).matches(9, 1, "a.exe"));
        assert!(Sel::Process("NOTEPAD.exe".into()).matches(9, 1, "Notepad.exe"));
        assert!(!Sel::Process("note".into()).matches(9, 1, "Notepad.exe"));
        assert_eq!(code(close_timeout(120_001).err().unwrap()), 400);
        assert_eq!(close_timeout(5000).unwrap(), 5000);
    }

    #[test]
    fn timeout_ms_enforces_upper_bound() {
        assert_eq!(timeout_ms(0, 3_600_000).unwrap(), 0);
        assert_eq!(timeout_ms(3_600_000, 3_600_000).unwrap(), 3_600_000);
        assert_eq!(timeout_ms(600_000, 600_000).unwrap(), 600_000);
        assert_eq!(code(timeout_ms(3_600_001, 3_600_000).err().unwrap()), 400);
        assert_eq!(code(timeout_ms(600_001, 600_000).err().unwrap()), 400);
        assert_eq!(code(timeout_ms(u64::MAX, 120_000).err().unwrap()), 400);
    }

    #[test]
    fn ui_tree_bounds_depth_and_nodes() {
        assert_eq!(ui_tree(0, 1).unwrap(), (0, 1));
        assert_eq!(ui_tree(8, 400).unwrap(), (8, 400));
        assert_eq!(ui_tree(64, 10_000).unwrap(), (64, 10_000));
        for (d, n) in [
            (65, 400),
            (u32::MAX, 400),
            (8, 0),
            (8, 10_001),
            (8, usize::MAX),
        ] {
            assert_eq!(code(ui_tree(d, n).err().unwrap()), 400, "{d} {n}");
        }
    }
}
