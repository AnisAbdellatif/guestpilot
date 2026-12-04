//! `--session`: the HTTP server, running as SYSTEM in the user's session.

use std::sync::Arc;
use std::time::{Duration, Instant};

#[cfg(windows)]
use windows::core::w;
#[cfg(windows)]
use windows::Win32::Foundation::{GetLastError, ERROR_ALREADY_EXISTS};
#[cfg(windows)]
use windows::Win32::System::Threading::CreateMutexW;

use crate::api::{self, ApiErr};
use crate::{auth, router};
#[cfg(windows)]
use desktop_kit::system::desktop;

const ADDR: &str = "0.0.0.0:47123";
#[cfg(windows)]
const TOKEN_PATH: &str = r"C:\ProgramData\guestpilot\token";
#[cfg(target_os = "linux")]
const TOKEN_PATH: &str = "/var/lib/guestpilot/token";

#[cfg(target_os = "macos")]
fn token_path() -> String {
    format!(
        "{}/Library/Application Support/guestpilot/token",
        std::env::var("HOME").unwrap_or_default()
    )
}
#[cfg(not(target_os = "macos"))]
fn token_path() -> String {
    TOKEN_PATH.into()
}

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
    // Missing grants make macOS show its permission prompts here, in the user's session, for the user to confirm.
    #[cfg(target_os = "macos")]
    {
        desktop_kit::input::request_trust();
        desktop_kit::capture::request();
    }
    // Without this Windows hands us scaled-down coordinates; physical pixels match the VM's framebuffer.
    #[cfg(windows)]
    desktop_kit::display::set_dpi_aware();
    #[cfg(windows)]
    let _instance = match unsafe { CreateMutexW(None, true, w!("Global\\guestpilot-agent")) } {
        Ok(h) if unsafe { GetLastError() } != ERROR_ALREADY_EXISTS => h,
        Ok(_) => return,
        Err(_) => std::process::exit(1),
    };
    let token: Arc<str> = match std::fs::read_to_string(token_path()) {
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
        #[cfg(windows)]
        let attached = if api::split_url(req.url()).0 == "/clipboard" {
            desktop::attach_default()
        } else {
            desktop::attach_input()
        };
        #[cfg(windows)]
        let _com = match attached {
            Ok(_) => router::Com::init(),
            Err(e) => return api::respond(req, Err(api::fail(e))),
        };
        router::route(&mut req)
    };
    api::respond(req, reply);
}
