//! GET/PUT /clipboard: the logged-in user's text clipboard (Unicode).

use std::time::Duration;

use arboard::{Clipboard, Error};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::api::{fail, Res};

#[derive(Deserialize)]
pub struct SetReq {
    text: String,
}

/// Another program may hold the clipboard open for a moment, so retry a few times.
fn retry<T>(mut f: impl FnMut() -> Result<T, Error>) -> Result<T, Error> {
    let mut last = f();
    for _ in 0..5 {
        match last {
            Err(Error::ClipboardOccupied) => {
                std::thread::sleep(Duration::from_millis(40));
                last = f();
            }
            _ => break,
        }
    }
    last
}

pub fn get() -> Res<Value> {
    let text = retry(|| Clipboard::new()?.get_text());
    match text {
        Ok(t) => Ok(json!({ "text": t })),
        Err(Error::ContentNotAvailable) => Ok(json!({ "text": "" })),
        Err(e) => Err(fail(format!("cannot read the clipboard: {e}"))),
    }
}

pub fn set(r: SetReq) -> Res<Value> {
    retry(|| Clipboard::new()?.set_text(r.text.clone()))
        .map_err(|e| fail(format!("cannot set the clipboard: {e}")))?;
    Ok(json!({ "ok": true }))
}
