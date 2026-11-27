//! POST /ui/tree and POST /ui/act: UI Automation over the kit.

use desktop_kit::uia::{self, Act, ActError, Query, Ui};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::api::{bad, fail, ApiErr, Res};
use crate::check::{self, UiAct};

fn default_depth() -> u32 {
    8
}
fn default_nodes() -> usize {
    400
}

#[derive(Deserialize)]
pub struct TreeReq {
    hwnd: Option<i64>,
    #[serde(default = "default_depth")]
    max_depth: u32,
    #[serde(default = "default_nodes")]
    max_nodes: usize,
}

pub fn tree(r: TreeReq) -> Res<Value> {
    if r.max_nodes == 0 {
        return Err(bad("max_nodes must be at least 1"));
    }
    let ui = Ui::new()?;
    let node = uia::tree(&ui, r.hwnd, r.max_depth, r.max_nodes)?;
    serde_json::to_value(node).map_err(fail)
}

#[derive(Deserialize)]
pub struct ActReq {
    hwnd: Option<i64>,
    name: Option<String>,
    role: Option<String>,
    id: Option<String>,
    #[serde(default)]
    nth: usize,
    action: String,
    value: Option<String>,
}

fn action(r: &ActReq) -> Res<Act> {
    Ok(match check::ui_act(&r.action, r.value.as_deref())? {
        UiAct::Invoke => Act::Invoke,
        UiAct::SetValue(v) => Act::SetValue(v),
        UiAct::Toggle => Act::Toggle,
        UiAct::Select => Act::Select,
        UiAct::Expand => Act::Expand,
        UiAct::Collapse => Act::Collapse,
        UiAct::Focus => Act::Focus,
    })
}

pub fn act(r: ActReq) -> Res<Value> {
    let act = action(&r)?;
    let q = Query {
        name: r.name,
        role: r.role,
        id: r.id,
    };
    let ui = Ui::new()?;
    let p = uia::act(&ui, r.hwnd, &q, r.nth, act).map_err(|e| match e {
        ActError::NoMatch { candidates } => ApiErr(
            404,
            json!({ "error": "no element matches", "candidates": candidates }),
        ),
        ActError::Unsupported(pattern) => ApiErr::msg(
            422,
            format!("the element does not support the {pattern} pattern"),
        ),
        ActError::Kit(e) => e.into(),
    })?;
    Ok(json!({ "ok": true, "element": {
        "role": p.role, "name": p.name, "id": p.id,
        "x": p.rect.0, "y": p.rect.1, "width": p.rect.2, "height": p.rect.3,
    } }))
}
