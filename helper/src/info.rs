//! GET /info: user, session state, displays (physical pixels), keyboard layout (hkl on Windows, xkb on Linux), foreground window.

#[cfg(windows)]
use desktop_kit::system::{desktop, token, uac};
use desktop_kit::{capture, display, window};
#[cfg(windows)]
use desktop_kit::{keyboard, session};
use serde_json::{json, Value};

#[cfg(target_os = "linux")]
pub fn get() -> Value {
    // a child started before login has no display; it reports none until the supervisor replaces it
    let attached = ["DISPLAY", "WAYLAND_DISPLAY"]
        .iter()
        .any(|k| std::env::var_os(k).is_some());
    let g = desktop_kit::session::graphical().filter(|_| attached);
    let foreground =
        window::foreground().map(|w| json!({ "hwnd": w.hwnd, "title": w.title, "pid": w.pid }));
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
    let mut info = json!({
        "version": env!("CARGO_PKG_VERSION"),
        "os": "linux",
        "user": g.as_ref().map(|g| g.user.as_str()).unwrap_or(""),
        "session": match &g { None => "none", Some(g) if g.locked => "locked", _ => "active" },
        "desktop": g.as_ref().map(|g| g.kind.as_str()),
        "screens": screens,
        "virtual": { "x": v.x, "y": v.y, "width": v.width, "height": v.height },
        "foreground": foreground,
    });
    if let Some((layout, variant)) = desktop_kit::keyboard::xkb() {
        info["xkb"] = json!({ "layout": layout, "variant": variant });
    }
    info
}

#[cfg(target_os = "macos")]
pub fn get() -> Value {
    let foreground =
        window::foreground().map(|w| json!({ "hwnd": w.hwnd, "title": w.title, "pid": w.pid }));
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
    json!({
        "version": env!("CARGO_PKG_VERSION"),
        "os": "macos",
        "user": desktop_kit::system::token::session_user().unwrap_or_default(),
        "session": "active",
        "desktop": "aqua",
        "screens": screens,
        "virtual": { "x": v.x, "y": v.y, "width": v.width, "height": v.height },
        "foreground": foreground,
        // TCC grants a person must give once in the guest; without them input, windows and screenshots fail
        "permissions": {
            "accessibility": desktop_kit::input::trusted(),
            "screen_recording": capture::permitted(),
        },
    })
}

#[cfg(windows)]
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
        "os": "windows",
        "user": user,
        "session": uac::session_state(&desktop, uac::pending().is_some(), lock_app),
        "desktop": desktop,
        "screens": screens,
        "virtual": { "x": v.x, "y": v.y, "width": v.width, "height": v.height },
        "hkl": format!("{:x}", keyboard::foreground_hkl()),
        "foreground": foreground,
    })
}
