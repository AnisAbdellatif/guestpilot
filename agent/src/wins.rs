//! GET /windows and POST /window: list top-level windows and focus / minimize / maximize / restore / close one.

use desktop_kit::window::{self, Action, WindowInfo};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::api::{bad, ApiErr, Res};

#[derive(Deserialize)]
pub struct WindowReq {
    hwnd: i64,
    action: String,
}

pub fn window_json(w: &WindowInfo) -> Value {
    json!({
        "hwnd": w.hwnd, "title": w.title, "class": w.class, "pid": w.pid, "process": w.process,
        "x": w.x, "y": w.y, "width": w.width, "height": w.height,
        "focused": w.focused, "minimized": w.minimized, "maximized": w.maximized,
    })
}

pub fn list() -> Value {
    Value::Array(window::list().iter().map(window_json).collect())
}

pub fn act(r: WindowReq) -> Res<Value> {
    window::info(r.hwnd).map_err(|_| ApiErr::msg(404, "no such window"))?;
    let action = match r.action.as_str() {
        "focus" => {
            return Ok(match window::focus(r.hwnd) {
                Ok(()) => json!({ "ok": true }),
                Err(e) => json!({ "ok": false, "error": e.to_string() }),
            })
        }
        "minimize" => Action::Minimize,
        "maximize" => Action::Maximize,
        "restore" => Action::Restore,
        "close" => Action::Close,
        other => {
            return Err(bad(format!(
                "unknown action {other:?}: focus, minimize, maximize, restore or close"
            )))
        }
    };
    window::act(r.hwnd, action)?;
    Ok(json!({ "ok": true }))
}
