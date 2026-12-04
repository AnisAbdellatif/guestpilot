//! Maps method + path to the endpoint modules.

use std::collections::HashMap;

use serde_json::Value;
use tiny_http::{Method, Request};
#[cfg(windows)]
use windows::Win32::System::Com::{CoInitializeEx, CoUninitialize, COINIT_MULTITHREADED};

use crate::api::{self, ApiErr, Reply, Res};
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

pub fn route(req: &mut Request) -> Res<Reply> {
    let method = req.method().clone();
    let url = req.url().to_string();
    let (path, query): (&str, HashMap<String, String>) = api::split_url(&url);
    match (&method, path) {
        (Method::Get, "/info") => json(Ok(info::get())),
        (Method::Get, "/windows") => json(Ok(wins::list())),
        (Method::Get, "/screenshot") => shot::screenshot(&query),
        (Method::Get, "/clipboard") => json(clip::get()),
        (Method::Put, "/clipboard") => json(clip::set(api::body(req)?)),
        (Method::Post, "/input") => json(input::input(api::body(req)?)),
        (Method::Post, "/paste") => json(paste::paste(api::body(req)?)),
        (Method::Post, "/run") => json(run::run(api::body(req)?)),
        (Method::Post, "/window") => json(wins::act(api::body(req)?)),
        (Method::Post, "/ui/tree") => json(ui::tree(api::body(req)?)),
        (Method::Post, "/ui/act") => json(ui::act(api::body(req)?)),
        #[cfg(not(windows))]
        (Method::Post, "/uac") => Err(ApiErr::msg(422, "/uac needs Windows")),
        #[cfg(windows)]
        (Method::Post, "/uac") => json(uac::uac(api::body(req)?)),
        (Method::Post, "/wait") => json(wait::wait(api::body(req)?)),
        (Method::Get, "/ps") => json(ps::get(&query)),
        (Method::Post, "/ps/kill") => json(ps::kill(api::body(req)?)),
        (Method::Post, "/job/start") => json(job::start(api::body(req)?)),
        (Method::Get, "/job") => json(job::get(&query)),
        (Method::Post, "/job/stop") => json(job::stop(api::body(req)?)),
        (Method::Get, "/jobs") => json(job::list()),
        (Method::Post, "/close") => json(close::close(api::body(req)?)),
        _ => Err(ApiErr::msg(404, "unknown endpoint")),
    }
}
