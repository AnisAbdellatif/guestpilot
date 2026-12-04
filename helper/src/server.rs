//! `--session`: the HTTP server, running as SYSTEM in the user's session.

use std::sync::atomic::{AtomicUsize, Ordering};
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
const TOKEN_PATH: &str = r"C:\ProgramData\utm-mcp\token";
#[cfg(target_os = "linux")]
const TOKEN_PATH: &str = "/var/lib/utm-mcp/token";

const MAX_INFLIGHT: usize = 64;

#[cfg(target_os = "macos")]
pub(crate) fn token_path() -> String {
    format!(
        "{}/Library/Application Support/utm-mcp/token",
        std::env::var("HOME").unwrap_or_default()
    )
}
#[cfg(not(target_os = "macos"))]
pub(crate) fn token_path() -> String {
    TOKEN_PATH.into()
}

struct InflightGuard(Arc<AtomicUsize>);

impl Drop for InflightGuard {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::AcqRel);
    }
}

fn try_acquire(counter: &Arc<AtomicUsize>, max: usize) -> Option<InflightGuard> {
    let mut cur = counter.load(Ordering::Acquire);
    while cur < max {
        match counter.compare_exchange_weak(cur, cur + 1, Ordering::AcqRel, Ordering::Acquire) {
            Ok(_) => return Some(InflightGuard(counter.clone())),
            Err(next) => cur = next,
        }
    }
    None
}

fn dispatch(req: tiny_http::Request, token: &Arc<str>, inflight: &Arc<AtomicUsize>, max: usize) {
    let Some(guard) = try_acquire(inflight, max) else {
        let _ = req.respond(tiny_http::Response::empty(503));
        return;
    };
    let token = token.clone();
    // On spawn Err the closure drops immediately, releasing `guard` and dropping `req`.
    let _ = std::thread::Builder::new().spawn(move || {
        let _guard = guard;
        serve(req, &token);
    });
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
    let _instance = match unsafe { CreateMutexW(None, true, w!("Global\\utm-helper")) } {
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
    let inflight = Arc::new(AtomicUsize::new(0));
    for req in server.incoming_requests() {
        dispatch(req, &token, &inflight, MAX_INFLIGHT);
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

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpStream;

    #[test]
    fn inflight_cap_and_drop_guard() {
        let counter = Arc::new(AtomicUsize::new(0));
        let g1 = try_acquire(&counter, 2).unwrap();
        let g2 = try_acquire(&counter, 2).unwrap();
        assert_eq!(counter.load(Ordering::Acquire), 2);
        assert!(try_acquire(&counter, 2).is_none());
        drop(g1);
        assert_eq!(counter.load(Ordering::Acquire), 1);
        let g3 = try_acquire(&counter, 2).unwrap();
        assert_eq!(counter.load(Ordering::Acquire), 2);
        drop(g2);
        drop(g3);
        assert_eq!(counter.load(Ordering::Acquire), 0);
    }

    fn round_trip(addr: std::net::SocketAddr) -> String {
        let mut s = TcpStream::connect(addr).unwrap();
        s.write_all(b"GET /info HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            .unwrap();
        let mut resp = String::new();
        s.read_to_string(&mut resp).unwrap();
        resp
    }

    #[test]
    fn dispatch_returns_503_at_cap_and_releases_after_serve() {
        let server = tiny_http::Server::http("127.0.0.1:0").unwrap();
        let addr = server.server_addr().to_ip().unwrap();
        let token: Arc<str> = "secret".into();
        let inflight = Arc::new(AtomicUsize::new(1));

        let c1 = std::thread::spawn(move || round_trip(addr));
        let req1 = server.recv().unwrap();
        dispatch(req1, &token, &inflight, 1);
        let r1 = c1.join().unwrap();
        assert!(r1.starts_with("HTTP/1.1 503"), "got {r1:?}");
        assert_eq!(inflight.load(Ordering::Acquire), 1);

        inflight.store(0, Ordering::Release);
        let c2 = std::thread::spawn(move || round_trip(addr));
        let req2 = server.recv().unwrap();
        dispatch(req2, &token, &inflight, 1);
        let r2 = c2.join().unwrap();
        assert!(r2.starts_with("HTTP/1.1 401"), "got {r2:?}");
        let deadline = Instant::now() + Duration::from_secs(2);
        while inflight.load(Ordering::Acquire) != 0 && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(inflight.load(Ordering::Acquire), 0);
    }
}
