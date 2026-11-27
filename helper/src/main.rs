//! utm-helper: in-guest helper for Windows. See README.md.
//! `--supervise` (SYSTEM service, session 0) keeps a `--session` child (SYSTEM, user's session)
//! alive; the child serves HTTP. Windows only; elsewhere the crate builds just so the pure
//! modules can be tested.

#![cfg_attr(windows, windows_subsystem = "windows")]
#![cfg_attr(not(windows), allow(dead_code))]

mod api;
mod auth;
mod check;
mod closebtn;
mod joblog;
mod ps;

#[cfg(windows)]
mod clip;
#[cfg(windows)]
mod close;
#[cfg(windows)]
mod info;
#[cfg(windows)]
mod job;
#[cfg(windows)]
mod jobfiles;
#[cfg(windows)]
mod router;
#[cfg(windows)]
mod run;
#[cfg(windows)]
mod server;
#[cfg(windows)]
mod shot;
#[cfg(windows)]
mod supervise;
#[cfg(windows)]
mod uac;
#[cfg(windows)]
mod ui;
#[cfg(windows)]
mod wait;
#[cfg(windows)]
mod wins;

#[cfg(not(windows))]
fn main() {
    println!("Windows only");
}

#[cfg(windows)]
fn main() {
    match std::env::args().nth(1).as_deref() {
        Some("--supervise") => supervise::run(),
        Some("--session") => server::run(),
        _ => {
            eprintln!("usage: utm-helper.exe --supervise | --session");
            std::process::exit(2);
        }
    }
}
