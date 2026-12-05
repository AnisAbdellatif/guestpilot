//! Maps method + path to the endpoint modules.

use std::collections::HashMap;

use hyper::Method;
use serde_json::Value;
#[cfg(windows)]
use windows::Win32::System::Com::{CoInitializeEx, CoUninitialize, COINIT_MULTITHREADED};

use crate::api::{self, ApiErr, Reply, Req, Res};
#[cfg(windows)]
use crate::uac;
use crate::{clip, close, info, input, job, paste, ps, run, shot, ui, wait, wins};

/// COM stays initialized for the lifetime of a request thread (UI Automation needs it).
#[cfg(windows)]
pub struct Com;

#[cfg(windows)]
impl Com {
    pub fn init() -> Com {
        unsafe {
            let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
        }
        Com
    }
}

#[cfg(windows)]
impl Drop for Com {
    fn drop(&mut self) {
        unsafe { CoUninitialize() }
    }
}

fn json(v: Res<Value>) -> Res<Reply> {
    v.map(Reply::Json)
}

pub fn route(req: &Req) -> Res<Reply> {
    let (path, query): (&str, HashMap<String, String>) = api::split_url(&req.url);
    match (req.method.clone(), path) {
        (Method::GET, "/info") => json(Ok(info::get())),
        (Method::GET, "/windows") => json(Ok(wins::list())),
        (Method::GET, "/screenshot") => shot::screenshot(&query),
        (Method::GET, "/clipboard") => json(clip::get()),
        (Method::PUT, "/clipboard") => json(clip::set(api::body(req)?)),
        (Method::POST, "/input") => json(input::input(api::body(req)?)),
        (Method::POST, "/paste") => json(paste::paste(api::body(req)?)),
        (Method::POST, "/run") => json(run::run(api::body(req)?)),
        (Method::POST, "/window") => json(wins::act(api::body(req)?)),
        (Method::POST, "/ui/tree") => json(ui::tree(api::body(req)?)),
        (Method::POST, "/ui/act") => json(ui::act(api::body(req)?)),
        #[cfg(not(windows))]
        (Method::POST, "/uac") => Err(ApiErr::msg(422, "/uac needs Windows")),
        #[cfg(windows)]
        (Method::POST, "/uac") => json(uac::uac(api::body(req)?)),
        (Method::POST, "/wait") => json(wait::wait(api::body(req)?)),
        (Method::GET, "/ps") => json(ps::get(&query)),
        (Method::POST, "/ps/kill") => json(ps::kill(api::body(req)?)),
        (Method::POST, "/job/start") => json(job::start(api::body(req)?)),
        (Method::GET, "/job") => json(job::get(&query)),
        (Method::POST, "/job/stop") => json(job::stop(api::body(req)?)),
        (Method::GET, "/jobs") => json(job::list()),
        (Method::POST, "/close") => json(close::close(api::body(req)?)),
        _ => Err(ApiErr::msg(404, "unknown endpoint")),
    }
}
