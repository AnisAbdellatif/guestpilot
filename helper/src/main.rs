//! utm-helper: in-guest helper for Windows, Linux and macOS (launchd LaunchAgent, no supervisor). See README.md.
//! `--supervise` (SYSTEM service / root systemd unit) keeps a `--session` child (SYSTEM in the
//! user's session / root with the session's display env) alive; the child serves HTTP. On other
//! hosts the crate builds just so the pure modules can be tested.

#![cfg_attr(windows, windows_subsystem = "windows")]
#![cfg_attr(not(any(windows, target_os = "linux")), allow(dead_code))]

mod api;
mod auth;
mod check;
#[cfg(any(windows, unix))]
mod clip;
#[cfg(any(windows, unix))]
mod close;
mod closebtn;
#[cfg(any(windows, unix))]
mod info;
#[cfg(any(windows, unix))]
mod input;
#[cfg(any(windows, unix))]
mod job;
#[cfg(any(windows, unix, test))]
mod jobfiles;
mod joblog;
#[cfg(any(windows, unix))]
mod paste;
mod ps;
#[cfg(any(windows, unix))]
mod router;
#[cfg(any(windows, unix))]
mod run;
#[cfg(any(windows, unix))]
mod server;
#[cfg(any(target_os = "linux", all(unix, test)))]
mod sessenv;
#[cfg(any(windows, unix))]
mod shot;
#[cfg(any(windows, test))]
mod single;
#[cfg(any(windows, target_os = "linux"))]
mod supervise;
#[cfg(any(windows, unix))]
mod tls;
#[cfg(windows)]
mod uac;
#[cfg(any(windows, unix))]
mod ui;
#[cfg(any(windows, unix))]
mod wait;
#[cfg(any(windows, unix))]
mod wins;

#[cfg(not(any(windows, unix)))]
fn main() {
    println!("Windows, Linux and macOS only");
}

fn main() {
    match std::env::args().nth(1).as_deref() {
        #[cfg(any(windows, target_os = "linux"))]
        Some("--supervise") => supervise::run(),
        // launchd already runs the helper in the user's session and restarts it
        #[cfg(target_os = "macos")]
        Some("--supervise") => server::run(),
        Some("--session") => server::run(),
        Some("--job") => match std::env::args().nth(2) {
            Some(id) => job::runner(&id),
            None => std::process::exit(2),
        },
        _ => {
            eprintln!("usage: utm-helper --supervise | --session | --job <id>");
            std::process::exit(2);
        }
    }
}
