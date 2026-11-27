//! utm-helper: in-guest helper for Windows and Linux. See README.md.
//! `--supervise` (SYSTEM service / root systemd unit) keeps a `--session` child (SYSTEM in the
//! user's session / root with the session's display env) alive; the child serves HTTP. On other
//! hosts the crate builds just so the pure modules can be tested.

#![cfg_attr(windows, windows_subsystem = "windows")]
#![cfg_attr(not(any(windows, target_os = "linux")), allow(dead_code))]

mod api;
mod auth;
mod check;
mod closebtn;
mod joblog;
mod ps;

#[cfg(any(windows, target_os = "linux"))]
mod clip;
#[cfg(any(windows, target_os = "linux"))]
mod close;
#[cfg(any(windows, target_os = "linux"))]
mod info;
#[cfg(any(windows, target_os = "linux"))]
mod job;
#[cfg(any(windows, target_os = "linux", test))]
mod jobfiles;
#[cfg(any(windows, target_os = "linux"))]
mod router;
#[cfg(any(windows, target_os = "linux"))]
mod run;
#[cfg(any(windows, target_os = "linux"))]
mod server;
#[cfg(any(windows, target_os = "linux"))]
mod shot;
#[cfg(any(windows, target_os = "linux"))]
mod supervise;
#[cfg(windows)]
mod uac;
#[cfg(any(windows, target_os = "linux"))]
mod ui;
#[cfg(any(windows, target_os = "linux"))]
mod wait;
#[cfg(any(windows, target_os = "linux"))]
mod wins;

#[cfg(not(any(windows, target_os = "linux")))]
fn main() {
    println!("Windows and Linux only");
}

#[cfg(any(windows, target_os = "linux"))]
fn main() {
    match std::env::args().nth(1).as_deref() {
        Some("--supervise") => supervise::run(),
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
