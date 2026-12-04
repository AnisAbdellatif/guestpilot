//! POST /input: synthetic keyboard and mouse input (macOS; Windows and Linux use QMP from the host).

use serde::Deserialize;
#[cfg(target_os = "macos")]
use serde_json::json;
use serde_json::Value;

#[cfg(target_os = "macos")]
use crate::api::bad;
use crate::api::{ApiErr, Res};

#[derive(Deserialize)]
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
#[serde(tag = "action", rename_all = "snake_case")]
pub enum InputReq {
    Type {
        text: String,
    },
    Key {
        combos: Vec<String>,
    },
    Click {
        x: i32,
        y: i32,
        #[serde(default = "left")]
        button: String,
        #[serde(default = "one")]
        count: u32,
    },
    Scroll {
        x: i32,
        y: i32,
        clicks: i32,
    },
}

fn left() -> String {
    "left".into()
}
fn one() -> u32 {
    1
}

#[cfg(target_os = "macos")]
pub fn input(r: InputReq) -> Res<Value> {
    use desktop_kit::{input, Error};
    let res = match r {
        InputReq::Type { text } => input::type_text(&text),
        InputReq::Key { combos } => {
            if combos.is_empty() {
                return Err(bad("combos must not be empty"));
            }
            combos.iter().try_for_each(|c| input::key(c))
        }
        InputReq::Click {
            x,
            y,
            button,
            count,
        } => {
            if !(1..=3).contains(&count) {
                return Err(bad("count must be 1 to 3"));
            }
            input::click(x, y, &button, count)
        }
        InputReq::Scroll { x, y, clicks } => input::scroll(x, y, clicks),
    };
    res.map(|()| json!({ "ok": true })).map_err(|e| match e {
        Error::Os(m) if m.starts_with("Accessibility permission") => ApiErr::msg(403, m),
        Error::Os(m) => bad(m),
        e => e.into(),
    })
}

#[cfg(not(target_os = "macos"))]
pub fn input(_: InputReq) -> Res<Value> {
    Err(ApiErr::msg(
        422,
        "/input needs macOS (Windows and Linux guests take input through QMP)",
    ))
}
