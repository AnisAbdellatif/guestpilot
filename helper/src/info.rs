//! GET /info: user, session state, displays (physical pixels), keyboard layout, foreground window.

use desktop_kit::system::{desktop, token, uac};
use desktop_kit::{capture, display, keyboard, session, window};
use serde_json::{json, Value};

pub fn get() -> Value {
    let fg = window::foreground();
    let foreground = fg
        .as_ref()
        .map(|w| json!({ "hwnd": w.hwnd, "title": w.title, "pid": w.pid }));
    let lock_app = fg
        .as_ref()
        .is_some_and(|w| w.process.eq_ignore_ascii_case("LockApp.exe"));
    let screens: Vec<Value> = display::list(100)
        .iter()
        .map(|d| {
            json!({
                "x": d.x, "y": d.y, "width": d.width, "height": d.height,
                "primary": d.primary, "scale_percent": d.scale,
            })
        })
        .collect();
    let v = capture::virtual_screen();
    let desktop = desktop::current();
    let user = token::session_user(session::current_session_id()).unwrap_or_default();
    json!({
        "version": env!("CARGO_PKG_VERSION"),
        "user": user,
        "session": uac::session_state(&desktop, uac::pending().is_some(), lock_app),
        "desktop": desktop,
        "screens": screens,
        "virtual": { "x": v.x, "y": v.y, "width": v.width, "height": v.height },
        "hkl": format!("{:x}", keyboard::foreground_hkl()),
        "foreground": foreground,
    })
}
