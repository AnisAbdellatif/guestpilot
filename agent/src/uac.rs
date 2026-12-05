//! POST /uac: inspect, allow or deny the UAC consent prompt on the secure desktop.

use std::time::Duration;

use desktop_kit::system::uac;
use desktop_kit::uia::Ui;
use desktop_kit::{capture, image};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::api::{ApiErr, Res};
use crate::check;

fn default_timeout() -> u64 {
    10_000
}

#[derive(Deserialize)]
pub struct UacReq {
    action: String,
    #[serde(default = "default_timeout")]
    timeout_ms: u64,
}

fn screenshot() -> Res<String> {
    let frame = capture::grab(capture::virtual_screen())?;
    let png = image::encode_png(&image::downscale_box(&frame, 800))?;
    Ok(image::base64(&png))
}

pub fn uac(r: UacReq) -> Res<Value> {
    let allow = check::uac_action(&r.action)?;
    let timeout = check::timeout_ms(r.timeout_ms, 120_000)?;
    let dialog = uac::wait_for_prompt(Duration::from_millis(timeout))
        .ok_or_else(|| ApiErr::msg(404, "no UAC prompt"))?;
    let ui = Ui::new()?;
    let Some(allow) = allow else {
        let mut out = json!(uac::inspect(&ui, dialog)?);
        out["screenshot"] = json!(screenshot()?);
        return Ok(out);
    };
    // `answer` loads the dialog, refuses to allow credentials prompts, then clicks.
    let desktop = uac::answer(&ui, dialog, allow).map_err(check::uac_answer_err)?;
    Ok(json!({ "ok": desktop == "Default", "desktop": desktop }))
}
