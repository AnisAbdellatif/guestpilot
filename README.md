# guestpilot

Formerly utm-mcp: re-run `vm_helper_install` on each VM; it removes the old agent.

MCP server that lets an LLM drive virtual machines (UTM on this Mac, libvirt local or over ssh):
lifecycle, guest commands with real output, fast file transfer, screenshots, keyboard and mouse.

| Tool | What it does | Needs |
|---|---|---|
| `vm_list`, `vm_start`, `vm_stop`, `vm_ip` | lifecycle, wait for the guest agent | — |
| `vm_exec` | run a program in the guest, get `exit_code`, `stdout`, `stderr` | guest agent |
| `vm_push`, `vm_pull` | copy files over HTTP on the VM network (~30 MB/s+) | guest agent, `curl` in guest |
| `vm_snapshot` | list / create / restore / delete | — |
| `vm_screenshot` | guest screen as PNG; with the helper also one window (`hwnd`) and `max_width` | Windows helper, or QMP + Full Disk Access + a non-GL display |
| `vm_key`, `vm_type`, `vm_click`, `vm_scroll` | keyboard and absolute mouse; `vm_type` follows the guest's layout | QMP |
| `vm_layout` | detect the guest's keyboard layout | guest agent |
| `vm_paste`, `vm_clipboard` | put any text on the user's clipboard (and Ctrl+V), or read it | Windows helper; QMP for paste |
| `vm_run_user` | start a program as the user, an elevated admin (`as_="admin"`, no prompt) or SYSTEM (GUI apps too), optionally wait for its output | Windows helper |
| `vm_uac` | inspect / allow / deny a UAC prompt on the secure desktop; QMP keys as fallback | Windows helper (QMP fallback) |
| `vm_windows`, `vm_window` | list top-level windows; focus / minimize / maximize / restore / close one | Windows helper |
| `vm_ui_tree`, `vm_ui_act` | read a window's UI Automation (Linux: AT-SPI) tree; invoke / set value / toggle / select a control by name | Windows or Linux helper |
| `vm_wait` | wait for a window, its absence, foreground, a process exit, a UAC prompt or the screen to settle | Windows helper |
| `vm_ready` | wait until the agent answers and, on Windows, the helper reports an unlocked, logged-in desktop; `ready:false` + `missing` on timeout | guest agent (+ Windows helper) |
| `vm_reboot` | reboot as clean shutdown + fresh start from the host, then wait like `vm_ready` (in-guest reboots often hang in UTM, utmapp/UTM#3344) | guest agent |
| `vm_job_start`, `vm_job_log`, `vm_job_stop`, `vm_jobs` | long commands that outlive a call: output kept in a log you stream with `next_offset` (`wait=N` blocks for new text), stop kills the tree | Windows helper |
| `vm_ps`, `vm_kill` | process list (name / user filter, memory order, optional CPU sampling), kill one or its tree | Windows helper |
| `vm_events` | Windows event log as JSON (log, provider, level, time window, text filter) | guest agent |
| `vm_tail` | last lines of a guest text file (Windows or Linux), capped at 256 KB | guest agent |
| `vm_close` | close windows by hwnd / pid / process, answering "save changes?" prompts ("Don't save" by default), killing what stays open | Windows helper |
| `vm_info` | user, session (active/locked/uac), desktop, screens and scale, keyboard layout, foreground window | Windows helper |
| `vm_helper_install` | install (or update) of the in-session helper; downloads the release binary if `bin/` lacks it | guest agent |
| `vm_helper_uninstall` | stop the helper, remove its task/unit, firewall rule and files | guest agent |
| `vm_enable_qmp` | add the QMP argument to a stopped VM | — |

Everything past lifecycle and snapshots needs a QEMU-backend VM. Apple Virtualization VMs have no
guest agent or QEMU monitor.

## How it works

- **UTM's AppleScript API** handles lifecycle, snapshots and configuration, and runs guest
  commands with `execute … with output capturing` plus `get result`. `utmctl exec` throws the
  output and exit code away.
- **QMP over loopback TCP** handles screenshots and input. UTM keeps its own QMP connection
  inside SPICE, so each VM gets an extra `-qmp tcp:127.0.0.1:<port>,server,nowait`.
  - The port is derived from the VM's UUID.
  - QEMU's sandbox refuses Unix sockets outside its container, which is why it's TCP.
  - QMP has no authentication, so it never listens on anything but 127.0.0.1.
- **Screenshots** use `screendump`. QEMU can only write inside the QEMUHelper container
  (`~/Library/Containers/com.utmapp.QEMUHelper/Data/Documents/guestpilot`), and macOS protects
  that folder from other apps. The app hosting this server (terminal, Claude, T3 Code…) therefore
  needs **Full Disk Access**.
  - UTM's QEMU has no libpng, so `screendump` is asked for PPM and re-encoded to PNG on the host.
  - With a GPU-accelerated display (`virtio-ramfb-gl`, what the Windows 11 VM here uses) QEMU can't
    read the scanout and the dump is **solid black**. Use the helper's screenshots there; the QMP
    path (and so the `vm_uac` fallback's screenshot) only works with a non-GL display device
    (untested here).
- **File transfer** runs a one-shot HTTP server on the host's VM-facing address with a random
  path; the guest runs `curl` through `vm_exec`. The guest-agent file channel manages only
  a few hundred KB/s.

- **The Windows helper** (`agent/`, Rust, `guestpilot-agent.exe`) runs as SYSTEM *inside the logged-in
  user's session* (the SYSTEM guest agent sits in session 0 and can't see the desktop) and serves
  JSON over HTTP on port 47123 of the VM network. `vm_helper_install` pushes it, writes a random
  token, starts it from a boot-time SYSTEM scheduled task and opens the firewall for the local
  subnet. The host calls it with `Authorization: Bearer <token>`. Endpoints, process model and
  security notes: [`agent/README.md`](agent/README.md). The OS work is the public crate
  [desktop-kit](https://github.com/AnisAbdellatif/desktop-kit) (git tag `v0.2.0`), which `agent/`
  fetches from GitHub at build time.
  - The task runs `guestpilot-agent.exe --supervise` (session 0), which keeps a `--session` child alive
    in the console user's session and respawns it when it dies or the session changes.
  - Each request thread attaches to the current input desktop, so the helper also sees the lock
    screen and the UAC prompt (both on the secure "Winlogon" desktop), and elevated windows.
  - Coordinates are physical pixels, the same space as QEMU's framebuffer.
  - Screenshots use GDI, so they need no QMP and no Full Disk Access.
  - Build both architectures from macOS with `scripts/build_agent.sh` (needs `cargo-xwin`, the
    two `*-pc-windows-msvc` rustup targets, brew `llvm` and `lld`).
- **The macOS helper** (Apple Virtualization VMs, `guestpilot-agent-macos-{arm64,x64}`) works without a guest
  agent, QMP or the other tools' channel: enable Remote Login in the guest, authorize a key
  and set `GUESTPILOT_SSH_USER` (and `GUESTPILOT_SSH_KEY`) for the MCP server. `vm_exec`, `vm_push` and `vm_pull`
  then run over SSH (key only, no password), and `vm_helper_install` makes a LaunchAgent
  `com.guestpilot.agent` in the user's GUI session (token in `~/Library/Application Support/guestpilot/`).
  - Works: `vm_run_user` (`as_=user` only), jobs, `vm_ps`/`vm_kill`, `vm_clipboard`/`vm_paste`, `vm_info`,
    `vm_screenshot`, `vm_windows`/`vm_window`/`vm_wait`/`vm_close`, `vm_ui_tree`/`vm_ui_act` (Accessibility API),
    and input without QMP: `vm_click`, `vm_type` (Unicode, any layout), `vm_key` (`cmd-space`; meta = Command,
    alt = Option), `vm_scroll`, `vm_paste` (Cmd+V). Coordinates are physical pixels of the main display.
  - Grant **Accessibility** and **Screen & System Audio Recording** to `guestpilot-agent` once in System Settings
    (`vm_info` shows `permissions`). `vm_helper_install` signs the binary with a stable self-signed identity
    (own keychain, empty password) so the grants survive updates; an ad-hoc signature would lose them on every build.
  - Limits: `as_` admin/system and UAC are 422; main display only; maximize resizes (not full screen); no
    input at the login window or a locked screen (the helper is a per-user LaunchAgent: use auto-login).
  - `vm_reboot` asks UTM for a clean shutdown. Jobs live in `/private/tmp/guestpilot-jobs` (cleared on reboot).
- **The Linux helper** is the same binary and HTTP API, built static (musl) as
  `guestpilot-agent-linux-{arm64,x64}`. `vm_helper_install` pushes it to `/var/lib/guestpilot/` (0700 root),
  generates the token inside the guest (it never appears on a command line) and enables the systemd
  unit `guestpilot-agent` (root, `Restart=always`), whose `--supervise` process keeps a `--session`
  child with the graphical session's `DISPLAY`/`XAUTHORITY`. Targets X11 (tested on Xubuntu/XFCE).
  - Works: `vm_run_user` (`as_`: `user` = the session user with their desktop env, `admin` = root
    with that env, `system` = root without a desktop), jobs, `vm_ps`/`vm_kill`, `vm_clipboard`/`vm_paste`,
    `vm_info`, `vm_wait` (except `for_="uac"`), and on X11 `vm_screenshot` (incl. `hwnd`),
    `vm_windows`, `vm_window`.
  - Firewall: when ufw or firewalld is active, install admits port 47123 from the host's address only
    (uninstall removes the rule); with another firewall, admit it yourself.
  - `vm_ui_tree` / `vm_ui_act` use AT-SPI (roles are mapped to the UI Automation names: `Button`, `Window`,
    `Edit`, `Document`); apps must expose accessibility (GTK/Qt do; set `GTK_MODULES`/`QT_ACCESSIBILITY=1` if
    a tree is empty). `vm_close` answers save prompts (a separate dialog window of the same process) like on
    Windows. `vm_uac` and `vm_wait for=uac` are Windows only (HTTP 422). `/info` carries `xkb`
    (`layout`, `variant`) on X11. On Wayland screenshots
    and windows are unsupported (screenshots fall back to QMP): capture needs the desktop portal (a
    human click per session) and window control has no cross-desktop API.
  - `vm_ready` on Linux: agent only until the helper is installed, then it also needs a logged-in,
    active (unlocked) session.

The QMP and QEMUHelper-container findings come from
[vintage-guestpilot](https://github.com/cesarse/vintage-guestpilot).

## libvirt (local or remote)

Unverified against a real libvirt host: the code is tested with a fake `virsh` only.

Set `GUESTPILOT_LIBVIRT` to one or more comma-separated libvirt URIs; their VMs then appear in `vm_list`
next to UTM's (UTM is only used on a Mac with UTM installed). `virsh` (and `ssh` for remote hosts) must be on `PATH`.

```sh
GUESTPILOT_LIBVIRT=qemu+ssh://ts-homeserver/system
```

- The guest needs `qemu-guest-agent` and an `org.qemu.guest_agent.0` channel; exec, IPs, push and pull go through it.
- QMP needs no setup (`vm_enable_qmp` says so): screenshots and input use libvirt's monitor passthrough.
  Screenshots need a display libvirt can capture (PPM from VNC/QEMU; PNG from SPICE is passed through).
- A VM is `name` or UUID. If two backends have the same name, use `name@host` (`web@ts-homeserver`, `web@utm`;
  a URI without a host is `local`).
- `vm_push` / `vm_pull` move bytes through the agent: megabytes per second, so use scp for big files.
- The guest helper is reached through an SSH forward (`ssh -L`) from this Mac to the guest's address as the
  libvirt host sees it; forwards live for the life of the server. `vm_helper_install` opens the Linux firewall
  to the libvirt host's own address toward the guest (`ip route get` over ssh), since forwarded connections come from there.

## Gotchas

- `vm_exec` runs as the guest agent's user: SYSTEM on Windows (session 0, no desktop), root
  on Linux. To start a GUI app as the logged-in Windows user, use `vm_run_user` (after
  `vm_helper_install`).
- `vm_window focus` can fail while a shell flyout (Start, Search) is open; it reports `ok: false`.
- Admin apps: `vm_run_user(as_="admin")` runs them elevated with no UAC prompt. To test the real
  prompt, start `Start-Process <exe> -Verb RunAs` as the user, `vm_wait(for_="uac")`, then
  `vm_uac` (inspect, then allow / deny). Credential prompts (a non-admin user) are refused.
- Lock screen: `vm_info` reports session `locked` and screenshots show it. To unlock, invoke the
  `Lock Screen` pane (`id=InvokableLockContentControl`), then `set_value` the `Password` edit
  (`id=PasswordField_2`) and invoke `SubmitButton` with `vm_ui_act`.
- `vm_ui_act` / `vm_ui_tree` only see what the app exposes through UI Automation; some apps
  (games, custom-drawn UIs) expose nothing, then use `vm_screenshot` + `vm_click`.
- A screenshot with `hwnd` or `max_width` is not in screen pixels: the tool's text note gives
  origin and scale, `screen = origin + image / scale`. `vm_click` takes screen pixels.
- `vm_key` / `vm_type` return once the keys are queued in QEMU, then wait a fixed ~60 ms per key
  press for the guest to take them (it lags behind otherwise), so a slower guest may still trail.
- `vm_type` detects the guest layout (cached for a minute) and presses the keys that produce each
  character there, dead keys included. Tables cover 27 standard layouts, generated from Unicode
  CLDR by `scripts/gen_layouts.py` (adapted from cometdesk). Variants like Dvorak fall back to
  en-us, and the result says so.
  - Windows: the focused window's layout via the helper, else the user's default from the registry.
  - Linux: `localectl` / `/etc/default/keyboard`.
- Jobs (`vm_job_start`) each run under their own runner process (`guestpilot-agent --job <id>`, SYSTEM / root,
  detached), so they survive helper and session-child restarts (session change, crash). Stopping or
  reinstalling the helper service kills them (Linux: the unit's cgroup; Windows: the reinstall kills the
  helper's processes). Logs live in `C:\ProgramData\guestpilot\jobs` (Linux `/var/lib/guestpilot/jobs`), capped at
  64 MB each, and are deleted after 7 days
- `vm_close` finds a save prompt through UI Automation: a prompt drawn inside the window (WinUI
  `ContentDialog`, Win11 Notepad) or a window of its own (Win32 MessageBox / TaskDialog), and
  clicks "Don't save" by AutomationId (`SecondaryButton`, `CommandButton_7`), then by name
  (`Don't save`, `Nicht speichern`, `No`, and on Linux `Close without Saving`, `Discard`, `Discard Changes`,
  `Without Saving`). Windows 11 Notepad by default restores unsaved tabs and
  closes with no prompt; to get the prompt, switch Settings → "When Notepad starts" to "Start new
  session and discard unsaved changes". A killed Notepad restores its tabs on the next start.
- `vm_events` / `vm_tail` pass every value to PowerShell as a single-quoted literal inside
  `-EncodedCommand`, and `log` / `provider` only accept letters, digits, space and `_ . - /`.
- The helper's folder `C:\ProgramData\guestpilot` is readable and writable only by SYSTEM and
  Administrators. The helper itself is SYSTEM: anyone on the VM subnet who has the token can run
  programs as SYSTEM, or as the user's elevated token, with no prompt. Meant for test VMs only.
  Clipboard on Linux guests isn't supported.
- On Windows, use `curl.exe` rather than `Invoke-WebRequest`. In Windows PowerShell 5.1 the
  latter is around 10× slower and can hang.

## Setup

Needs macOS with [UTM](https://mac.getutm.app/), [uv](https://docs.astral.sh/uv/), and the QEMU
guest agent in each guest (UTM guest tools on Windows, `qemu-guest-agent` on Linux).

```sh
git clone https://github.com/AnisAbdellatif/guestpilot.git ~/dev/guestpilot
cd ~/dev/guestpilot && uv sync
claude mcp add --scope user guestpilot -- uv --directory ~/dev/guestpilot run guestpilot
```

Then, once per VM: stop it, call `vm_enable_qmp`, and start it again.

For Windows and Linux guests, build the helper once (needs Rust and
[cargo-xwin](https://github.com/rust-cross/cargo-xwin); it depends on
[desktop-kit](https://github.com/AnisAbdellatif/desktop-kit)): `scripts/build_agent.sh`, then
call `vm_helper_install`. Without a local build, `vm_helper_install` downloads the binary for this
package version from the GitHub release (`v<version>`, verified against `SHA256SUMS`) into
`src/guestpilot/bin/`. Pushing a `v*` tag runs `.github/workflows/release.yml`, which builds the four
binaries and publishes them with `SHA256SUMS`.

## Security

The helper runs as **SYSTEM** in the guest: it can start elevated programs and answer UAC
prompts, and so can anyone holding its token. The token is random per install, readable only by
SYSTEM and Administrators (`C:\ProgramData\guestpilot`), and the firewall rule admits only the local
subnet (UTM's VM network). Use it on test VMs you control. Credential prompts (UAC asking for a
password) can only be denied; a password is never typed.
On Linux the helper runs as **root** with the token in `/var/lib/guestpilot/token` (0600, root only);
the installer opens port 47123 for the host's address when ufw or firewalld is active (any other guest
firewall must admit it); `vm_helper_uninstall` removes the rule, the unit and `/var/lib/guestpilot`.

## Develop

```sh
uv run pytest               # VM tests skip unless UTM_TEST_VM (Windows) / UTM_TEST_LINUX_VM (+ UTM_TEST_APP) is set
(cd helper && cargo test)   # pure parts run on the Mac
scripts/build_agent.sh     # cross-builds src/guestpilot/bin/guestpilot-agent-{arm64,x64}.exe and guestpilot-agent-linux-{arm64,x64}
```


## License

MIT, see [LICENSE](LICENSE). Keyboard layout data in `src/guestpilot/layouts.json` is generated from
[Unicode CLDR](https://cldr.unicode.org/) (see `src/guestpilot/CLDR-LICENSE`).
