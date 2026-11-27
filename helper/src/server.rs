//! `--session`: the HTTP server, running as SYSTEM in the user's session.

use std::sync::Arc;
use std::time::{Duration, Instant};

use windows::core::w;
use windows::Win32::Foundation::{GetLastError, ERROR_ALREADY_EXISTS};
use windows::Win32::System::Threading::CreateMutexW;

use crate::api::{self, ApiErr};
use crate::{auth, router};
use desktop_kit::system::desktop;

const ADDR: &str = "0.0.0.0:47123";
const TOKEN_PATH: &str = r"C:\ProgramData\utm-mcp\token";

/// The previous child may still hold the port for a moment after a restart.
fn bind() -> Option<tiny_http::Server> {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        match tiny_http::Server::http(ADDR) {
            Ok(s) => return Some(s),
            Err(_) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(250)),
            Err(_) => return None,
        }
    }
}

pub fn run() {
    // Without this Windows hands us scaled-down coordinates; physical pixels match the VM's framebuffer.
    desktop_kit::display::set_dpi_aware();
    let _instance = match unsafe { CreateMutexW(None, true, w!("Global\\utm-helper")) } {
        Ok(h) if unsafe { GetLastError() } != ERROR_ALREADY_EXISTS => h,
        Ok(_) => return,
        Err(_) => std::process::exit(1),
    };
    let token: Arc<str> = match std::fs::read_to_string(TOKEN_PATH) {
        Ok(t) if !t.trim().is_empty() => t.trim().into(),
        _ => std::process::exit(1),
    };
    let Some(server) = bind() else {
        std::process::exit(1)
    };
    for req in server.incoming_requests() {
        let token = token.clone();
        std::thread::spawn(move || serve(req, &token));
    }
}

fn serve(mut req: tiny_http::Request, token: &str) {
    let auth = req
        .headers()
        .iter()
        .find(|h| h.field.equiv("Authorization"))
        .map(|h| h.value.to_string());
    let reply = if !auth::bearer_ok(auth.as_deref(), token) {
        Err(ApiErr::msg(401, "unauthorized"))
    } else {
        let attached = if api::split_url(req.url()).0 == "/clipboard" {
            desktop::attach_default()
        } else {
            desktop::attach_input()
        };
        match attached {
            Ok(_) => {
                let _com = router::Com::init();
                router::route(&mut req)
            }
            Err(e) => Err(api::fail(e)),
        }
    };
    api::respond(req, reply);
}
