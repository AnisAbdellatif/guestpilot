//! GET/PUT /clipboard: the logged-in user's text clipboard (Unicode).

use desktop_kit::clipboard;
use serde::Deserialize;
use serde_json::{json, Value};

use crate::api::{fail, Res};

#[derive(Deserialize)]
pub struct SetReq {
    text: String,
}

pub fn get() -> Res<Value> {
    if clipboard::concealed() {
        return Ok(json!({ "text": "", "concealed": true }));
    }
    let text = clipboard::text()
        .map_err(|e| fail(format!("cannot read the clipboard: {e}")))?
        .unwrap_or_default();
    Ok(json!({ "text": text, "concealed": false }))
}

pub fn set(r: SetReq) -> Res<Value> {
    clipboard::set_text(&r.text).map_err(|e| fail(format!("cannot set the clipboard: {e}")))?;
    Ok(json!({ "ok": true }))
}
