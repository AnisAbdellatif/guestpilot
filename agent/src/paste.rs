//! POST /paste: set the clipboard, verify it was not swapped, and press Ctrl/Cmd+V in one call.

use desktop_kit::{clipboard, input};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::api::{ApiErr, Res};

#[derive(Deserialize)]
pub struct PasteReq {
    text: String,
}

pub fn paste(r: PasteReq) -> Res<Value> {
    // before touching the clipboard: the keys could not be sent afterwards
    #[cfg(target_os = "linux")]
    if std::env::var("XDG_SESSION_TYPE").is_ok_and(|t| t == "wayland") {
        return Err(ApiErr::msg(
            422,
            "/paste needs X11 (Wayland is not supported)",
        ));
    }
    clipboard::set_text(&r.text)?;
    #[cfg(windows)]
    let seq = clipboard::sequence();
    if clipboard::text()?.unwrap_or_default() != r.text {
        return Err(ApiErr::msg(
            409,
            "clipboard changed before the paste; nothing was pasted",
        ));
    }
    input::paste().map_err(|e| match e {
        desktop_kit::Error::Os(m) if m.starts_with("Accessibility permission") => {
            ApiErr::msg(403, m)
        }
        e => e.into(),
    })?;
    // only Windows can tell whether someone wrote the clipboard right after (sequence number)
    #[cfg(windows)]
    let clipboard_changed = {
        std::thread::sleep(std::time::Duration::from_millis(150));
        clipboard::sequence() != seq
    };
    #[cfg(not(windows))]
    let clipboard_changed = false;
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
