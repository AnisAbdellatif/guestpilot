# Linux guest support for guestpilot-agent: spec

Formerly utm-mcp: re-run `vm_helper_install` on each VM; it removes the old agent.

Goal: the same helper (same HTTP API, same token auth, same Python tools) on Linux guests.
Target: X11 desktops (Xubuntu/XFCE is the test VM). Wayland: everything except screenshots and
window listing/acting (those return 422 Unsupported and Python falls back to QMP where it already does).

## Scope

| Endpoint | Linux | How |
|---|---|---|
| `/info` | yes | adds `"os": "linux"\|"windows"` (also on Windows); Linux: `user`, `session` = `active`/`locked`/`none`, `desktop` = `x11`/`wayland`/null, `screens`, `virtual`, `foreground`; no `hkl` (omit) |
| `/run`, `/job/*`, `/jobs` | yes | `as=user`: the session user with their session env; `admin`: root with the user's session env (HOME/USER/LOGNAME = root); `system`: root, no desktop env |
| `/ps`, `/ps/kill` | yes | `/proc` |
| `/screenshot` | X11 | desktop-kit capture (already X11); `hwnd` = X window id |
| `/windows`, `/window` | X11 | EWMH via x11rb |
| `/wait` | yes except `for=uac` | `uac` → 422 on Linux |
| `/clipboard` | yes | arboard (X11; XWayland on Wayland) |
| `/close` | reduced | close request to windows, poll, kill after timeout; no save-prompt answering: `dialogs` always `[]`, leftover windows of the pids go to `left` (or get killed with `kill`) |
| `/ui/tree`, `/ui/act`, `/uac` | no | 422 `"... needs Windows"` (AT-SPI is out of scope) |

Out of scope (name only): AT-SPI UI tree, polkit prompts, Wayland capture (portal), firewall config (ufw).

## Process model (Linux)

Mirrors Windows. One static binary `guestpilot-agent` (musl), modes `--supervise` / `--session`.

- `--supervise`: run by systemd unit `guestpilot-agent.service` as root (`Restart=always`). No listener.
  Every 2 s: `key = session::graphical()` (see below; `None` = no graphical login). With no live
  child, or a changed key (session id), it starts `--session` child: root, `env_clear()` then the
  session's env vars `DISPLAY XAUTHORITY XDG_SESSION_TYPE WAYLAND_DISPLAY XDG_RUNTIME_DIR
  DBUS_SESSION_BUS_ADDRESS` (only those present) plus `PATH`. Same 10 s quick-death / 5 s back-off as Windows.
  No mutex (systemd keeps one supervisor; the port is the child's lock).
- `--session`: root, HTTP on `0.0.0.0:47123`, same bind retry. Because its env carries DISPLAY and
  XAUTHORITY, every X11 call (`x11rb::connect(None)`, arboard) just works.
- Files: `/var/lib/guestpilot/` (0700 root): `guestpilot-agent`, `token` (0600), `jobs/`.

## Part A: desktop-kit (repo `~/dev/desktop-kit`, bump to 0.3.0)

All new OS code under `#[cfg(target_os = "linux")]`; pure parsers compiled under `any(linux, test)`
and unit-tested on any host (like `display/linux.rs`). New Linux-only dependency: `libc = "0.2"`.
Keep the existing Windows API untouched. Update README module table.

1. `process` (`src/process/linux.rs`): `list()` from `/proc/<pid>/{stat,status,cmdline,comm}`:
   `name` = comm; `ppid` from stat (parse after the last `)`); `cmdline` NUL→space, None if empty;
   `session` = stat field 6 (session id) as Some; `user` = name for status `Uid:` real uid from
   `/etc/passwd` (fallback the number); `cpu_ms` = (utime+stime)*1000/100
   (`// shortcut: assumes CLK_TCK=100, true on every mainstream distro`); `memory` = `VmRSS` kB*1024;
   `started` = `btime` (/proc/stat) + starttime/100. Unreadable → None, vanished pid → skipped.
   `kill(pid, tree)`: `NotFound` if `/proc/<pid>` is gone; tree = descendants first via existing
   `tree.rs`; `libc::kill(pid, SIGKILL)`. Pure fns: `parse_stat(&str)`, `parse_status_uid/rss(&str)`, `parse_passwd(&str, uid)` with tests.
2. `session` (`src/session/linux.rs`):
   ```rust
   pub struct Graphical { pub id: String, pub uid: u32, pub user: String, pub kind: String /* x11|wayland */,
                          pub locked: bool, pub env: Vec<(String, String)> /* full environ of a session process */ }
   pub fn graphical() -> Option<Graphical>;   // Linux only
   pub fn state() -> SessionState;            // Linux: Active / Locked from graphical(); Unknown if none
   ```
   `loginctl list-sessions --no-legend` → for each id `loginctl show-session <id> -p Id -p Name -p User
   -p Type -p State -p Active -p Remote -p LockedHint -p Seat`; pick `Active=yes`, `Remote=no`, `Type` x11
   or wayland, not class greeter (`Name` not `lightdm`/`gdm`: also check `-p Class`, require `user`).
   `env`: scan `/proc/*/environ` of processes with that uid; pick the first that has `DISPLAY` or
   `WAYLAND_DISPLAY`, preferring one that also has `XAUTHORITY`. If none found, return None.
   Pure `parse_show(&str) -> HashMap` and `pick_env(...)` tested.
3. `window` (`src/window/x11.rs`), enable the module on Linux in `lib.rs`. Same `WindowInfo`,
   `Action`, and functions `list() -> Vec<WindowInfo>`, `info(i64) -> Result<WindowInfo>`,
   `foreground() -> Option<WindowInfo>`, `focus(i64) -> Result<bool>`, `act(i64, Action) -> Result<()>`,
   `process_name(u32) -> Option<String>` (comm). Check the exact Windows signatures in
   `src/window/{mod,list,focus}.rs` and match them. EWMH: `_NET_CLIENT_LIST_STACKING` (reverse: front
   first), `_NET_WM_NAME` (UTF8) fallback `WM_NAME`, `WM_CLASS` (class part), `_NET_WM_PID`,
   `_NET_ACTIVE_WINDOW`, `_NET_WM_STATE` (`_HIDDEN` → minimized, both `_MAXIMIZED_*` → maximized),
   geometry = `get_geometry` + `translate_coordinates` to root. Skip windows with `_NET_WM_WINDOW_TYPE`
   DOCK/DESKTOP. focus: un-minimize, `_NET_ACTIVE_WINDOW` client message (source 2), poll ≤ 500 ms,
   return whether it became active. act: Minimize = `WM_CHANGE_STATE` IconicState; Maximize / Restore =
   `_NET_WM_STATE` add/remove both maximized atoms (Restore also maps/activates if hidden);
   Close = `_NET_CLOSE_WINDOW`. Bad id → `NotFound`. Wayland session (`XDG_SESSION_TYPE=wayland`)
   → list empty, others `Unsupported("windows on Wayland are not supported")`.
4. `system` on Linux (feature `system`): `system::token` and `system::spawn` gain Linux impls
   (`token_linux.rs`, `spawn_linux.rs` or `#[cfg]` sub-modules), keeping the names the helper uses:
   ```rust
   pub enum Who { User, Admin, System }                     // same enum as Windows (move to shared spot)
   pub struct Identity { pub uid: u32, pub gid: u32, pub user: String, pub home: String, pub env: Vec<(String,String)> }
   pub fn token::for_session(who: Who) -> Result<Identity>; // Linux: no session arg
   pub fn token::session_user() -> Option<String>;          // Linux: graphical().user
   pub struct Spawn<'a> { pub token: &'a Identity, pub argv: &'a [String], pub cwd: Option<&'a str>, pub show: bool, pub capture: bool }
   pub fn spawn::spawn(s: Spawn) -> Result<Child>;
   pub struct Child { pub pid: u32, pub stdout: Option<File>, pub stderr: Option<File>, /* private */ }
   impl Child { pub fn wait(&self, Duration) -> Option<u32>; pub fn alive(&self) -> bool; pub fn kill(&self); }
   ```
   for_session: User → session user (passwd uid/gid/home) + session env; `NotFound("no graphical
   session")` if none. Admin → uid 0, session env with HOME=/root USER=LOGNAME=root; also NotFound
   without a session. System → uid 0, env `PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root USER=root LOGNAME=root`.
   spawn: `std::process::Command`, `env_clear().envs(env)`, cwd (default home), stdin null,
   stdout/stderr piped when `capture` else null (`show` ignored on Linux), `pre_exec`: `setsid()`, then
   for non-root `initgroups(user, gid)`, `setgid`, `setuid` (all checked, error → errno). Program not
   found → `Error::NotFound` / start failure → `Os` (check what the helper's `check::spawn_err`
   maps to 400 and match). `Child` wraps `std::process::Child` in a `Mutex`; `wait` polls `try_wait`
   every 20 ms; exit code = code or 128+signal; pipes converted to `File` via `OwnedFd`.
   Also `into_session`-equivalent is NOT needed (supervisor uses std `Command` directly).
5. `cargo fmt --check`, `cargo clippy --all-targets --all-features -- -D warnings`, `cargo test --all-features`,
   `cargo clippy --target aarch64-unknown-linux-musl --all-features -- -D warnings`, and the Windows
   `cargo xwin clippy` lines from the README must stay green. Commit locally. Do not push or tag.

## Part B: helper (repo `guestpilot/helper`, bump to 0.4.0)

Dev dependency switch: in `agent/Cargo.toml` add
`[patch."https://github.com/AnisAbdellatif/desktop-kit"] desktop-kit = { path = "../../desktop-kit" }`
and bump the tag to `v0.3.0` (the user pushes the tag later; then the patch is removed).
`[target.'cfg(target_os = "linux")'.dependencies] arboard = { version = "3", default-features = false }`.

- `main.rs`: modules compile on `any(windows, target_os = "linux")` instead of `windows`, except
  `uac`, `ui` (Windows only; on Linux the router answers 422). macOS keeps the "Windows only"-style stub.
- `router.rs`: `Com` is Windows only (no-op on Linux). Linux routes `/ui/tree`, `/ui/act`, `/uac` →
  `ApiErr::msg(422, "<x> needs Windows")`.
- `server.rs`: mutex Windows only; `desktop::attach_*` Windows only.
- `supervise.rs`: shared loop; per-OS `current_key()` (Windows: console session id; Linux:
  `graphical().map(|g| g.id)`) and `start_child()` (Linux: `Command` on `std::env::current_exe()`
  `--session` with the env described above).
- `run.rs` / `job.rs`: only the token line differs (`for_session(who)` on Linux).
- `jobfiles.rs`: `DIR` = `/var/lib/guestpilot/jobs` on Linux; file mode 0600.
- `info.rs`: per-OS body, both add `"os"`.
- `wait.rs`: `process_gone` on Linux = `/proc/<pid>` missing or state `Z`; `for=uac` → 422 on Linux.
- `close.rs`: Linux variant as in the scope table (reuse `check::close_selector`, `close_timeout`).
- `clip.rs`: Linux keeps one `static CLIP: Mutex<Option<Clipboard>>` alive (X11 selection is lost when
  the owner drops it).
- `scripts/build_agent.sh`: also build `aarch64-unknown-linux-musl` and `x86_64-unknown-linux-musl` with
  `CARGO_TARGET_<T>_LINKER=rust-lld` (verified to work on this Mac) and copy to
  `src/guestpilot/bin/guestpilot-agent-linux-{arm64,x64}`.
- README: Linux process model, endpoint table notes, status codes (422s), build line.
- Checks: `cargo fmt --check && cargo clippy --all-targets -- -D warnings && cargo test`, the two
  `cargo xwin clippy` targets, and `cargo clippy --target aarch64-unknown-linux-musl -- -D warnings`.

## Part C: Python (`src/guestpilot`)

- `guest.py`: `LINUX_DIR = "/var/lib/guestpilot"`, `UNIT = "guestpilot-agent"`.
  - `_connect`: Windows path as today; else `cat /var/lib/guestpilot/token`.
  - `install_helper`: if not Windows → `_install_linux`: arch from `uname -m` (`aarch64`→arm64,
    `x86_64`→x64, else error); binary `bin/guestpilot-agent-linux-<arch>`. Prepare via `/bin/sh -c`:
    `systemctl stop guestpilot-agent 2>/dev/null; pkill -x guestpilot-agent; umask 077; mkdir -p DIR/jobs; chmod 700 DIR;`
    token generated *in the guest* (`head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > DIR/token`)
    so it never sits on a command line; push the binary with `transfer.transfer`, `chmod 700`; write the
    unit file (`ExecStart=DIR/guestpilot-agent --supervise`, `Restart=always`, `RestartSec=2`,
    `WantedBy=multi-user.target`, `After=systemd-logind.service`), `systemctl daemon-reload && systemctl enable --now`.
    Same 15 s `/info` poll and message as Windows.
- `desktop.py`: docstrings say which tools work on Linux (see scope); `vm_run_user` explains Linux
  `as_` meanings; `vm_ui_tree`, `vm_ui_act`, `vm_uac` say "Windows only".
- `ops.py` `vm_ready`: Linux with `need_helper`: try `/info`; if the helper is not installed
  (`HelperError` "not installed") behave as today (agent only); if installed require
  `user` and `session == "active"` (no desktop check). Update docstrings of jobs/ps/kill/close.
- `server.py`: instructions text and `vm_helper_install` / `vm_clipboard` / `vm_paste` /
  `vm_screenshot` docstrings: Windows and Linux (X11).
- Tests (`tests/`, no VM): `_connect` picks the Linux token path; `install_helper` Linux picks the
  arch binary and never puts the token in argv; `vm_ready` Linux with/without helper. `uv run pytest` green.
- README: Linux section.

## Part D: verify on the Xubuntu VM

Build (`scripts/build_agent.sh`), start `Xubuntu`, `guest.install_helper`, then exercise from
`uv run python` (osascript needs the sandbox off): `/info`, `vm_run_user` (user/admin/system, `id`
output), `vm_windows`, `vm_window` focus/maximize/minimize/restore, helper screenshot full + `hwnd`,
clipboard set/get, `vm_ps`, `vm_kill`, job start/log/stop, `vm_wait` window + process_exit, `vm_close`
on `mousepad`, `/ui/tree` → 422, reboot survival (`vm_ready`). The Windows VM must keep passing
`tests/vm_smoke.py` basics (`info`, `run`).
