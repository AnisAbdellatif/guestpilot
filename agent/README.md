# guestpilot-agent

Formerly utm-mcp: re-run `vm_helper_install` on each VM; it removes the old agent.

In-guest agent (the "helper" of `vm_helper_install`) for Windows, Linux and macOS guests of [guestpilot](../README.md). Rust, `guestpilot-agent.exe`, one binary per
architecture (arm64, x64). The OS work (capture, UI Automation, tokens, UAC, desktops) lives in the
public crate [desktop-kit](https://github.com/AnisAbdellatif/desktop-kit) (git tag `v0.6.0-beta.2`, features
`uac`); this crate is only the HTTPS shell around it: auth, routing, JSON, status codes.

## Process model

One exe, two modes picked by the first argument (no argument: usage, exit 2):

- `--supervise`: started at boot by the SYSTEM scheduled task `guestpilot-agent`. Runs in session 0,
  has no listener. Every 2 s it reads the active console session; with no live child, or a changed
  session, it starts a `--session` child (own token, session id swapped, desktop `winsta0\default`)
  and respawns it when it dies (5 s back-off after quick deaths). Mutex `Global\guestpilot-agent-supervisor`
  (owner and only ACE SYSTEM; a mutex pre-created by anyone else is ignored).
- `--session`: SYSTEM *inside the user's session*, the HTTPS server on `0.0.0.0:47123` (hyper + rustls). Mutex
  `Global\guestpilot-agent` (same ACL); retries the bind for 10 s while an old child still holds the port.

Why SYSTEM in the user's session: the guest agent sits in session 0 and sees no desktop; a normal
user process can't touch elevated windows (UIPI) or the UAC prompt. SYSTEM in the session can, by
attaching each request thread to the current input desktop (`Default`, or `Winlogon` for the lock
screen and UAC). `/clipboard` always uses `Default`.

Coordinates are physical pixels (per-monitor DPI aware), the same space as QEMU's framebuffer.

## HTTP API

JSON in and out, except `/screenshot`, over TLS 1.2/1.3 (HTTP/1.1). Every request needs
`Authorization: Bearer <token>` (constant-time compare, else 401). Errors are `{"error": "..."}`; bodies
over 16 MB get 413, bad JSON 400. Headers are capped at 16 KB and must arrive within 10 s, the TLS
handshake within 10 s, the body within 30 s; at most 128 connections and 64 requests in flight (else 503).

| Method, path | Body / query | Returns |
|---|---|---|
| `GET /info` | – | `version, user, session` (`active`/`locked`/`uac`)`, desktop, screens[{x,y,width,height,primary,scale_percent}], virtual, hkl, foreground` |
| `POST /run` | `argv[], cwd?, wait=true, timeout_ms=60000, show=true, as=user\|admin\|system` | wait: `pid, exit_code, stdout, stderr, timed_out` (1 MB cap per stream, a timed-out program keeps running); else `pid`. No shell. |
| `GET /windows` | – | visible top-level windows, front first: `hwnd, title, class, pid, process, x, y, width, height, focused, minimized, maximized` |
| `POST /window` | `hwnd, action=focus\|minimize\|maximize\|restore\|close` | `{ok}` (focus: `ok:false` if Windows refuses; close is a polite `WM_CLOSE`) |
| `POST /ui/tree` | `hwnd?, max_depth=8, max_nodes=400` | UIA tree: `role, name, id, class, x, y, width, height, enabled, focused, offscreen, value, children`; empty fields omitted, `truncated` at the root |
| `POST /ui/act` | `action=invoke\|focus\|set_value\|toggle\|select\|expand\|collapse, name?, role?, id?, nth=0, value?, hwnd?` | `{ok, element}` |
| `GET /screenshot` | `?hwnd=&max_width=` | `image/png` (GDI); headers `X-Origin-X`, `X-Origin-Y`, `X-Scale` (output px per screen px) |
| `POST /paste` | `text` | sets the clipboard, checks it still holds `text` (else 409, nothing pasted), presses Ctrl+V (macOS Cmd+V); `{ok, clipboard_changed}` (Windows: the clipboard changed right after). Linux: X11 only (422 on Wayland). |
| `POST /wait` | `for=window\|window_gone\|foreground\|process_exit\|screen_change\|uac, title?, process?, pid?, timeout_ms=30000, settle_ms=500` | `{ok, waited_ms, window?}`; `ok:false` on timeout (HTTP 200). Polls every 200 ms. |
| `POST /uac` | `action=inspect\|allow\|deny, timeout_ms=10000` | inspect: `program, publisher, file, prompt_kind, buttons, texts, screenshot` (base64 PNG, 800 px wide); allow/deny: `{ok, desktop}` |
| `GET /ps` | `?name=&user=&sample_ms=0` | `[{pid, ppid, name, cmdline, session, user, cpu_s, cpu_percent?, memory_mb, started}]`, biggest memory first, unreadable fields omitted; `name` / `user` are case-insensitive substrings; `sample_ms` (0–5000) lists twice that far apart and adds `cpu_percent` (share of all CPUs) |
| `POST /ps/kill` | `pid, tree=false` | `{ok}`; tree kills children first (a child must not predate its parent, against pid reuse) |
| `POST /job/start` | `argv[], as=user\|admin\|system, cwd?, show=false` | `{id, pid}`; `id` = `YYYYMMDD-HHMMSS-<4 hex>` (UTC) |
| `GET /job` | `?id=&offset=0&max_bytes=65536` | `{id, pid, running, exit_code?, size, offset, next_offset, text, truncated}`: bytes `[offset, offset+max_bytes)` of the log, cut back to a UTF-8 boundary (`max_bytes` minimum 4, else 400; max 1 MB per call); `truncated` = the log hit its cap |
| `POST /job/stop` | `id, tree=true` | `{ok, id, running, exit_code}`; a stopped job's `exit_code` is -1 |
| `GET /jobs` | – | newest first `[{id, pid, running, exit_code?, size, argv0}]` |
| `POST /close` | exactly one of `hwnd`, `pid`, `process`; `discard=true, timeout_ms=5000, kill=true` | `{closed:[hwnd], dialogs:[{hwnd, title, clicked}], killed:[pid], left:[hwnd]}` |
| `GET /clipboard`, `PUT /clipboard` | `{text}` | `{text, concealed}` / `{ok}` |

When the clipboard holds password-manager content (`concealed: true`), `GET /clipboard` returns an empty `text` and `vm_clipboard` reports that it was not read.

### Status codes

Kit errors map in `src/api.rs` (`From<desktop_kit::Error>`) and, where the endpoint knows better,
in `src/check.rs` (unit-tested on any host):

| Where | Condition | Status |
|---|---|---|
| any | session locked (`Error::Locked`) | 409 |
| any | not found / unsupported / OS failure | 404 / 422 / 500 |
| `/run` | unknown `as`, empty `argv`, program can't be started | 400 |
| `/run` | `as=admin` and the user is not an administrator (`Unsupported`) | 403 |
| `/run` | no user session to take a token from (`NotFound`) | 409 |
| `/ui/act` | unknown action or `set_value` without `value` (checked before any element lookup) | 400 |
| `/ui/act` | nothing matches | 404 with up to 20 `candidates` |
| `/ui/act` | element lacks the pattern | 422 |
| `/ps` | `sample_ms` not a number in 0–5000 | 400 |
| `/ps/kill` | pid 0 or 4, the helper, its supervisor (or, with `tree`, any ancestor of the helper) | 403 |
| `/ps/kill` | process is gone | 404 |
| `/job/stop` | live PID has missing/mismatched start times, or process listing fails | 409; no kill or exit marker |
| `/job/start` | as `/run`: empty `argv`, unknown `as`, program can't be started (400); not an admin (403); no user session (409) | 400 / 403 / 409 |
| `/job`, `/job/stop` | id not of the form `YYYYMMDD-HHMMSS-<4 hex>` (400, checked before any file is touched); unknown job (404) | 400 / 404 |
| `/close` | none or more than one of `hwnd` / `pid` / `process`, `timeout_ms` over 120000 | 400 |
| `/close` | no matching visible window | 404 |
| `/uac` | unknown action | 400 |
| `/uac` | no prompt within `timeout_ms` | 404 |
| `/uac` | `allow` on a credentials prompt (non-admin user); the helper never types passwords (`deny` still dismisses it) | 409 |

### Jobs

Files under `C:\ProgramData\guestpilot\jobs` (same ACL as the token): `<id>.log` (stdout and stderr
interleaved as they arrive, lossy UTF-8, capped at 64 MB: the pipe is still drained), `<id>.json`
(pid, process start time, `argv[0]` only: arguments may hold secrets), `<id>.exit` (exit code,
written once, first writer wins). `running` = no `.exit` file and the pid alive with the recorded
start time (unreadable start times are tolerated for status only). On each job start, completed
job groups are deleted only when their parseable exit marker is older than 7 days and their process
is verified gone; live, starting and uncertain jobs stay. Old startup errors without a job record
may also be collected. Unknown files/extensions stay untouched; cleanup failure never blocks startup.
Jobs run as the requested identity in the user's session; the helper (SYSTEM) writes the log,
the program never touches it. Each detached `--job` runner owns the pipes and survives helper restarts.

`/job/stop` is idempotent for a recorded exit code; an already-gone process is not killed. A live PID
is killed only with two known, equal start times, otherwise 409 with no exit marker. Kill errors
remove the synthetic -1 marker. A stop marker is written before termination and is not by itself
proof the process is gone. The pinned desktop-kit API kills by PID, not an identity-bound handle:
PID reuse between checking and killing remains possible, and start times have one-second precision.
Log reads require `max_bytes >= 4` so a complete Unicode scalar fits; the default is 65536, capped at 1 MB.

### Close

`POST /close` snapshots all visible top-level windows before sending close requests to selected
windows, then polls every 200 ms until `timeout_ms`. Only on-screen `Window` elements with buttons
inside selected windows' UIA trees (WinUI `ContentDialog`) are treated as verified prompts.
Pre-existing non-target windows are never searched. desktop-kit exposes no external window owner
relation, so neither the same PID nor new appearance establishes dialog ownership. Newly appearing
windows (including separate Win32 MessageBox / TaskDialog prompts) are returned in `left` without
clicking or killing, even with `kill=true`.

With `discard` the "don't save" button is invoked, chosen by AutomationId first (`SecondaryButton`,
`CommandButton_7`, `7`), then by name (`Don't save`, `Nicht speichern`, `No`); without `discard`
the prompt is reported and left open (nothing is killed). After timeout, `kill` may end remaining
target processes subject to the existing process guards. An `hwnd` selector never kills a process
that still owns non-target windows; `pid` / `process` selection is explicitly process-wide.
The picker is pure and tested against `tests/fixtures/notepad_save_dialog.json`, a real Win11
Notepad tree. The tree is cut at 600 nodes, so a prompt deep in a huge UI can be missed.

### UAC details

The consent dialog is found by process (`consent.exe`) on the `Winlogon` desktop. Buttons are
clicked by AutomationId, so it works in any display language: `OkButton` (Yes), `CancelButton` (No),
`CloseButton`. Text comes from `ProgramName`, `PublisherNameLine`, `ExpandedTextLine`. A prompt with
a password field is `prompt_kind: "credentials"`. After allow/deny it waits up to 5 s for the desktop
to return to `Default`. The MCP client requires a reachable helper for both allow and deny;
without it, only screenshot inspection through QMP is available, never fallback keystrokes.

### Lock screen

`/info` reports `session: "locked"`, `desktop: "Winlogon"`, and screenshots show the lock screen.
To unlock with `/ui/act`: invoke the `Lock Screen` pane (`id=InvokableLockContentControl`),
`set_value` the `Password` edit (`id=PasswordField_2`), invoke `SubmitButton`.

## macOS guests
`guestpilot-agent-macos-{arm64,x64}`, run by a LaunchAgent in the user's GUI session as that user (no supervisor, `as=user` only).
Everything goes through desktop-kit's macOS backends (libproc, CoreGraphics capture/CGEvent input, Accessibility API for
windows and the UI tree). `POST /input` (`type`, `key`, `click`, `scroll`; macOS only, 422 elsewhere) is the keyboard/mouse
endpoint; `/info` has `permissions` (accessibility, screen_recording); a missing grant gives 403/500 naming it. Only
`/uac` and `as=admin|system` are 422. `scripts/build_agent.sh` builds both darwin targets natively.

## Linux guests

Same binary layout and API, one static musl binary per arch (`guestpilot-agent-linux-{arm64,x64}`).

- `--supervise`: root, systemd unit `guestpilot-agent` (`Restart=always`), no listener, no mutex. Every 2 s it
  reads `session::graphical()` (active local x11/wayland login); a changed session id restarts the
  `--session` child, which runs as root with an `env_clear()`ed environment holding only the session's
  `DISPLAY XAUTHORITY XDG_SESSION_TYPE WAYLAND_DISPLAY XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS` plus `PATH`,
  each validated first (desktop-kit `Graphical::display_env`): `DISPLAY` local `:N[.M]` only, the bus exactly `/run/user/<uid>/bus`,
  `XDG_RUNTIME_DIR` the real `/run/user/<uid>` owned by the user, and the Xauthority file (no symlink, owned
  by the user, ≤ 64 KB) copied to `/run/desktop-kit/xauth-<uid>` (0600 root). `as=admin` (the kit's `for_session(Admin)`) gets the same checks plus plain locale names and root's `PATH`.
  With no graphical login a child still runs. Same quick-death back-off as Windows.
- Files under `/var/lib/guestpilot` (0700 root): `guestpilot-agent`, `token`, `cert.pem`, `key.pem`, `jobs/`.
- `/ui/tree` and `/ui/act` use AT-SPI; `/uac` answers 422 `/uac needs Windows`.
- `/info` adds `os` (`windows`/`linux`); on Linux `session` is `active`/`locked`/`none`, `desktop` is `x11`/`wayland`/null, no `hkl`.
- `/close` uses the same conservative targeting rules above; separate save dialogs are left open.
- Windows list and screenshots work on X11 only.

## Security

- Token: 32 random bytes as hex, written at install to `C:\ProgramData\guestpilot\token`. The helper
  exits if it's missing.
- The folder is readable and writable only by SYSTEM and Administrators (inheritance off).
- TLS: on first start the helper generates a self-signed ECDSA P-256 certificate (`cert.pem`, SAN
  `guestpilot-agent`) and key (`key.pem`) next to the token. The host reads `cert.pem` over the guest agent and
  pins its SHA-256 per VM, so it never sends the token to anything else; deleting both files (as the
  host's rotation does) makes a new pair.
- Peers: connections from loopback or from any of the guest's own addresses are dropped before TLS, so
  only the host (over the VM network) reaches the API.
- Firewall rule `guestpilot-agent` allows TCP 47123 from `LocalSubnet` only.
- Request bodies are never logged.
- Whoever holds the token can run programs as SYSTEM or as the user's elevated token with no
  prompt. For test VMs only.

## Build and test

- `scripts/build_agent.sh` (repo root) cross-builds both architectures from macOS (`cargo-xwin`, the
  two `*-pc-windows-msvc` rustup targets, brew `llvm` and `lld`) into `src/guestpilot/bin/`.
- `scripts/build_agent.sh` also builds `aarch64-` and `x86_64-unknown-linux-musl` (linker `rust-lld`).
  Check: `cargo clippy --target aarch64-unknown-linux-musl -- -D warnings`.
- Off Windows, Linux and macOS `main` prints a stub; only `api`, `auth`, `check`, `closebtn`, `joblog` and `ps` compile there, so
  `cargo test` runs their unit tests on the Mac.
- `cargo fmt --check && cargo clippy --all-targets -- -D warnings && cargo test`, and
  `cargo xwin clippy --target aarch64-pc-windows-msvc -- -D warnings` (also `x86_64-…`).
- Real-VM check: `UTM_TEST_VM="<vm>" uv run pytest tests/vm_smoke.py`.
