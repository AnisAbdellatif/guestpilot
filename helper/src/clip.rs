//! GET/PUT /clipboard: the logged-in user's text clipboard (Unicode).

#[cfg(windows)]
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
#[cfg(windows)]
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

#[cfg(any(target_os = "linux", target_os = "macos"))]
static CLIP: std::sync::Mutex<Option<Clipboard>> = std::sync::Mutex::new(None);

/// One long-lived clipboard: an X11 selection dies with its owner. On an error, recreate it once.
#[cfg(any(target_os = "linux", target_os = "macos"))]
fn with<T>(f: impl Fn(&mut Clipboard) -> Result<T, Error>) -> Result<T, Error> {
    let mut g = CLIP.lock().unwrap_or_else(|e| e.into_inner());
    let mut last = Err(Error::ContentNotAvailable);
    for _ in 0..2 {
        if g.is_none() {
            *g = Some(Clipboard::new()?);
        }
        last = f(g.as_mut().unwrap());
        match last {
            Err(Error::ContentNotAvailable) | Ok(_) => break,
            Err(_) => *g = None,
        }
    }
    last
}

#[cfg(windows)]
fn text() -> Result<String, Error> {
    retry(|| Clipboard::new()?.get_text())
}
#[cfg(any(target_os = "linux", target_os = "macos"))]
fn text() -> Result<String, Error> {
    with(|c| c.get_text())
}

pub fn get() -> Res<Value> {
    let text = text();
    match text {
        Ok(t) => Ok(json!({ "text": t })),
        Err(Error::ContentNotAvailable) => Ok(json!({ "text": "" })),
        Err(e) => Err(fail(format!("cannot read the clipboard: {e}"))),
    }
}

pub fn set(r: SetReq) -> Res<Value> {
    #[cfg(windows)]
    let res = retry(|| Clipboard::new()?.set_text(r.text.clone()));
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    let res = with(|c| c.set_text(r.text.clone()));
    res.map_err(|e| fail(format!("cannot set the clipboard: {e}")))?;
    Ok(json!({ "ok": true }))
}
