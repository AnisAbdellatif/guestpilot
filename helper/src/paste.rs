//! POST /paste: set the clipboard, verify it was not swapped, and press Ctrl/Cmd+V in one call.

use desktop_kit::clipboard;
use serde::Deserialize;
use serde_json::{json, Value};

use crate::api::{ApiErr, Res};

#[derive(Deserialize)]
pub struct PasteReq {
    text: String,
}

#[cfg(windows)]
fn paste_platform(text: &str) -> Res<bool> {
    use std::time::Duration;

    use windows::Win32::System::DataExchange::GetClipboardSequenceNumber;
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, KEYBDINPUT, KEYBD_EVENT_FLAGS, KEYEVENTF_KEYUP,
        VIRTUAL_KEY, VK_CONTROL, VK_V,
    };

    fn key(vk: VIRTUAL_KEY, flags: KEYBD_EVENT_FLAGS) -> INPUT {
        INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: vk,
                    wScan: 0,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        }
    }

    clipboard::set_text(text)?;
    let seq = unsafe { GetClipboardSequenceNumber() };
    if unsafe { GetClipboardSequenceNumber() } != seq {
        return Err(ApiErr::msg(
            409,
            "clipboard changed before the paste; nothing was pasted",
        ));
    }
    let down = KEYBD_EVENT_FLAGS(0);
    let inputs = [
        key(VK_CONTROL, down),
        key(VK_V, down),
        key(VK_V, KEYEVENTF_KEYUP),
        key(VK_CONTROL, KEYEVENTF_KEYUP),
    ];
    let sent = unsafe { SendInput(&inputs, std::mem::size_of::<INPUT>() as i32) };
    if sent as usize != inputs.len() {
        return Err(crate::api::fail("paste keys were blocked"));
    }
    std::thread::sleep(Duration::from_millis(150));
    Ok(unsafe { GetClipboardSequenceNumber() } != seq)
}

#[cfg(target_os = "linux")]
fn find_keycode(min: u8, per: u8, keysyms: &[u32], sym: u32) -> Option<u8> {
    let stride = per as usize;
    if stride == 0 {
        return None;
    }
    keysyms
        .chunks_exact(stride)
        .enumerate()
        .find(|(_, cols)| cols[0] == sym)
        .or_else(|| {
            keysyms
                .chunks_exact(stride)
                .enumerate()
                .find(|(_, cols)| cols.contains(&sym))
        })
        .and_then(|(i, _)| u8::try_from(i).ok().and_then(|d| min.checked_add(d)))
}

#[cfg(target_os = "linux")]
fn paste_platform(text: &str) -> Res<bool> {
    use x11rb::connection::Connection;
    use x11rb::protocol::xproto::{ConnectionExt, KEY_PRESS_EVENT, KEY_RELEASE_EVENT};
    use x11rb::protocol::xtest;
    use x11rb::wrapper::ConnectionExt as _;

    const XK_CONTROL_L: u32 = 0xffe3;
    const XK_V: u32 = 0x0076;

    if std::env::var("XDG_SESSION_TYPE").is_ok_and(|t| t == "wayland") {
        return Err(ApiErr::msg(
            422,
            "/paste needs X11 (Wayland is not supported)",
        ));
    }
    clipboard::set_text(text)?;
    if clipboard::text()?.unwrap_or_default() != text {
        return Err(ApiErr::msg(
            409,
            "clipboard changed before the paste; nothing was pasted",
        ));
    }
    let (conn, screen) =
        x11rb::connect(None).map_err(|e| crate::api::fail(format!("no X display: {e}")))?;
    let setup = conn.setup();
    let root = setup.roots[screen].root;
    let min = setup.min_keycode;
    let count = setup.max_keycode.saturating_sub(min).saturating_add(1);
    let map = conn
        .get_keyboard_mapping(min, count)
        .map_err(|e| crate::api::fail(format!("keyboard mapping: {e}")))?
        .reply()
        .map_err(|e| crate::api::fail(format!("keyboard mapping: {e}")))?;
    let ctrl = find_keycode(min, map.keysyms_per_keycode, &map.keysyms, XK_CONTROL_L)
        .ok_or_else(|| crate::api::fail("Control_L keycode not found"))?;
    let v = find_keycode(min, map.keysyms_per_keycode, &map.keysyms, XK_V)
        .ok_or_else(|| crate::api::fail("v keycode not found"))?;
    let cookies = [
        xtest::fake_input(&conn, KEY_PRESS_EVENT, ctrl, 0, root, 0, 0, 0),
        xtest::fake_input(&conn, KEY_PRESS_EVENT, v, 0, root, 0, 0, 0),
        xtest::fake_input(&conn, KEY_RELEASE_EVENT, v, 0, root, 0, 0, 0),
        xtest::fake_input(&conn, KEY_RELEASE_EVENT, ctrl, 0, root, 0, 0, 0),
    ];
    conn.flush()
        .map_err(|e| crate::api::fail(format!("X11 flush: {e}")))?;
    for c in cookies {
        c.map_err(|e| crate::api::fail(format!("XTest fake_input: {e}")))?
            .check()
            .map_err(|e| crate::api::fail(format!("XTest fake_input: {e}")))?;
    }
    conn.sync()
        .map_err(|e| crate::api::fail(format!("X11 sync: {e}")))?;
    Ok(false)
}

#[cfg(target_os = "macos")]
fn paste_platform(text: &str) -> Res<bool> {
    clipboard::set_text(text)?;
    if clipboard::text()?.unwrap_or_default() != text {
        return Err(ApiErr::msg(
            409,
            "clipboard changed before the paste; nothing was pasted",
        ));
    }
    desktop_kit::input::key("cmd-v").map_err(|e| match e {
        desktop_kit::Error::Os(m) if m.starts_with("Accessibility permission") => {
            ApiErr::msg(403, m)
        }
        e => e.into(),
    })?;
    Ok(false)
}

#[cfg(not(any(windows, target_os = "linux", target_os = "macos")))]
fn paste_platform(_: &str) -> Res<bool> {
    Err(ApiErr::msg(422, "/paste is unsupported on this OS"))
}

pub fn paste(r: PasteReq) -> Res<Value> {
    let clipboard_changed = paste_platform(&r.text)?;
    Ok(json!({ "ok": true, "clipboard_changed": clipboard_changed }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paste_req_parses_text_and_rejects_missing() {
        let req: PasteReq = serde_json::from_str(r#"{"text":"héllo\n"}"#).unwrap();
        assert_eq!(req.text, "héllo\n");
        let empty: PasteReq = serde_json::from_str(r#"{"text":""}"#).unwrap();
        assert_eq!(empty.text, "");
        assert!(serde_json::from_str::<PasteReq>("{}").is_err());
    }
}
