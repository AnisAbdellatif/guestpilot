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
| `vm_paste`, `vm_clipboard` | put any text on the user's clipboard (and Ctrl/Cmd+V in the same helper call), or read it | helper (Windows, Linux X11, macOS) |
| `vm_run_user` | start a program as the user, an elevated admin (`as_="admin"`, no prompt) or SYSTEM (GUI apps too), optionally wait for its output | Windows helper |
| `vm_uac` | inspect / allow / deny a UAC prompt on the secure desktop; without helper, screenshot-only inspect | Windows helper (QMP screenshot for inspect only) |
| `vm_windows`, `vm_window` | list top-level windows; focus / minimize / maximize / restore / close one | Windows helper |
| `vm_ui_tree`, `vm_ui_act` | read a window's UI Automation (Linux: AT-SPI) tree; invoke / set value / toggle / select a control by name | Windows or Linux helper |
| `vm_wait` | wait for a window, its absence, foreground, a process exit, a UAC prompt or the screen to settle | Windows helper |
| `vm_ready` | wait until the agent answers and, on Windows, the helper reports an unlocked, logged-in desktop; `ready:false` + `missing` on timeout | guest agent (+ Windows helper) |
| `vm_reboot` | reboot as clean shutdown + fresh start from the host, then wait like `vm_ready` (in-guest reboots often hang in UTM, utmapp/UTM#3344) | guest agent |
| `vm_job_start`, `vm_job_log`, `vm_job_stop`, `vm_jobs` | long commands that outlive a call: output kept in a log you stream with `next_offset` (`wait=N` blocks for new text), stop kills the tree | Windows helper |
| `vm_ps`, `vm_kill` | process list (name / user filter, memory order, optional CPU sampling), kill one or its tree | Windows helper |
| `vm_events` | Windows event log as JSON (log, provider, level, time window, text filter) | guest agent |
| `vm_tail` | last lines of a guest text file (Windows or Linux), capped at 256 KB | guest agent |
| `vm_close` | close windows by hwnd / pid / process; answer verified in-target save prompts, leave ambiguous dialogs open, kill only safely scoped processes | helper |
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
- **QMP over a Unix socket** handles screenshots and input. UTM keeps its own QMP connection
  inside SPICE, so each VM gets an extra `-qmp unix:<socket>,server,nowait`.
  - The socket lives in QEMUHelper's own container
    (`~/Library/Containers/com.utmapp.QEMUHelper/Data/tmp/q<hash of the VM UUID>.sock`): QEMU's
    sandbox refuses sockets elsewhere, and other local users can't reach it (QMP has no authentication).
  - Every session first asks `query-uuid` and refuses to send input when the answer isn't the VM's UUID.
  - VMs set up with the old loopback-TCP argument: stop them and call `vm_enable_qmp` again.
- **Screenshots** use `screendump`. QEMU can only write inside the QEMUHelper container
  (`~/Library/Containers/com.utmapp.QEMUHelper/Data/Documents/guestpilot`), and macOS protects
  that folder from other apps. The app hosting this server (terminal, Claude, T3 Code…) therefore
  needs **Full Disk Access**.
  - UTM's QEMU has no libpng, so `screendump` is asked for PPM and re-encoded to PNG on the host.
  - With a GPU-accelerated display (`virtio-ramfb-gl`, what the Windows 11 VM here uses) QEMU can't
    read the scanout and the dump is **solid black**. Use the helper's screenshots there; the QMP
    path (and so the `vm_uac` fallback's screenshot) only works with a non-GL display device
    (untested here).
- **File transfer** for UTM QEMU guests runs a one-shot HTTP server on the host's VM-facing address with a random
  path; the guest runs `curl` through `vm_exec`, which reads the URL from stdin (`curl -K -`), so it
  never shows on the guest's command line. A pull is written to a temporary file and kept only when
  the transfer completed for our own request; if someone else on the VM network claimed the URL first,
  the transfer fails and the data is discarded. The guest-agent file channel manages only
  a few hundred KB/s.

- **The Windows helper** (`agent/`, Rust, `guestpilot-agent.exe`) runs as SYSTEM *inside the logged-in
  user's session* (the SYSTEM guest agent sits in session 0 and can't see the desktop) and serves
  JSON over HTTPS on port 47123 of the VM network. `vm_helper_install` pushes it, writes a random
  token, starts it from a boot-time SYSTEM scheduled task and opens the firewall for the local
  subnet. The host calls it with `Authorization: Bearer <token>`, over TLS pinned to the helper's
  self-signed certificate (see [Security](#security)). Endpoints, process model and
  security notes: [`agent/README.md`](agent/README.md). The OS work is the public crate
  [desktop-kit](https://github.com/AnisAbdellatif/desktop-kit) (git tag `v0.6.0-beta.2`), which `agent/`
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
  then run over SSH (key only, no password; the guest's host key is pinned per VM on first use in
  `~/.local/state/guestpilot/known_hosts`, and a changed key fails the call), and `vm_helper_install` makes a LaunchAgent
  `com.guestpilot.agent` in the user's GUI session (token in `~/Library/Application Support/guestpilot/`).
  File bytes stream through that authenticated SSH connection, never HTTP. Pulls replace the host file
  only after SSH succeeds; pushes stage beside the guest destination and verify the expected byte count
  before renaming. Transfers time out after one hour. Normal failures remove staging files; a lost SSH
  connection or guest crash can leave a guest-side `*.guestpilot.*` temp file for manual cleanup.
  Updating the helper preserves current job history; explicit uninstall removes it.
  - Works: `vm_run_user` (`as_=user` only), jobs, `vm_ps`/`vm_kill`, `vm_clipboard`/`vm_paste`, `vm_info`,
    `vm_screenshot`, `vm_windows`/`vm_window`/`vm_wait`/`vm_close`, `vm_ui_tree`/`vm_ui_act` (Accessibility API),
    and input without QMP: `vm_click`, `vm_type` (Unicode, any layout), `vm_key` (`cmd-space`; meta = Command,
    alt = Option), `vm_scroll`, `vm_paste` (Cmd+V). Coordinates are physical pixels of the main display.
  - Grant **Accessibility** and **Screen & System Audio Recording** to `guestpilot-agent` once in System Settings
    (`vm_info` shows `permissions`). `vm_helper_install` signs the binary on the host, with hardened runtime,
    using a stable self-signed identity kept in a host keychain in `~/.local/state/guestpilot` (random password,
    0600), so the grants survive updates; an ad-hoc signature would lose them on every build. A release binary
    already signed with a Developer ID is pushed as is. No signing key is kept in the guest.
  - Limits: `as_` admin/system and UAC are 422; main display only; maximize resizes (not full screen); no
    input at the login window or a locked screen (the helper is a per-user LaunchAgent: use auto-login).
  - `vm_reboot` asks UTM for a clean shutdown. Jobs live in `/private/tmp/guestpilot-jobs` (cleared on reboot).
- **The Linux helper** is the same binary and HTTP API, built static (musl) as
  `guestpilot-agent-linux-{arm64,x64}`. `vm_helper_install` pushes it to `/var/lib/guestpilot/` (0700 root),
  generates the token inside the guest (it never appears on a command line) and enables the systemd
  unit `guestpilot-agent` (root, `Restart=always`), whose `--supervise` process keeps a `--session`
  child with the graphical session's `DISPLAY`/`XAUTHORITY`. Those variables are checked before root uses them
  (local display only, the user's own bus and runtime dir); the Xauthority cookie is copied to a root-only file
  in `/run/desktop-kit`. Targets X11 (tested on Xubuntu/XFCE).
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

Verified live on a libvirt host (asus-tuf, local `qemu:///system`) against a Debian 13 desktop guest: list/exec/snapshots,
helper install, X11 windows, screenshots, `/paste`, jobs, AT-SPI (`vm_ui_tree`/`vm_ui_act`) and push/pull. The remote path (`GUESTPILOT_LIBVIRT=qemu+ssh://asus-tuf/system`, `virsh` and the helper's `ssh -L` forward from the Mac) is verified
the same way, helper install included. `scripts/devbox-linux.sh create` (run on the libvirt host) builds that guest: the deskbox image's toolchain plus
a desktop and the guest agent, snapshotted as `provisioned`. Guests need the full Debian kernel, not the cloud one: it has no DRM, so there is no X.

Provisioning reserves a new private `~/vm/$DEVBOX_LINUX_NAME` directory (default `devbox-linux`),
with a fresh SSH key inside it; `~/.ssh/` is never read or removed. Names must start with an
ASCII letter/digit and contain only letters, digits, `_` or `-`. Existing domains, either volume,
or an existing work directory block creation; failed libvirt checks also block it. `destroy`
requires the ownership markers and matching domain UUID / volume key and file identity, and
keeps the directory and key until all teardown steps succeed. Failed checks leave resources
untouched for manual inspection; a partially created resource without a verified identity
must be removed manually before retrying. Do not replace resources under a recorded name.

**Old setups are not auto-adopted.** Inspect the old domain (`virsh domuuid` / `dumpxml`), its
disks (`virsh vol-key` / `vol-path --pool default`) and `~/vm/<name>` yourself, back up anything
needed, and remove only the resources you independently verified. Move the old directory
aside before a fresh `create`; never manufacture ownership markers. Old `~/.ssh/<name>` keys
remain yours to retain or remove manually. The new script deliberately refuses legacy `destroy`.

Set `GUESTPILOT_LIBVIRT` to one or more comma-separated libvirt URIs; their VMs then appear in `vm_list`
next to UTM's (UTM is only used on a Mac with UTM installed). `virsh` (and `ssh` for remote hosts) must be on `PATH`.

```sh
GUESTPILOT_LIBVIRT=qemu+ssh://asus-tuf/system
```

- The guest needs `qemu-guest-agent` and an `org.qemu.guest_agent.0` channel; exec, IPs, push and pull go through it.
- QMP needs no setup (`vm_enable_qmp` says so): screenshots and input use libvirt's monitor passthrough.
  Screenshots need a display libvirt can capture (PPM from VNC/QEMU; PNG from SPICE is passed through).
- A VM is `name` or UUID. If two backends have the same name, use `name@host` (`web@asus-tuf`, `web@utm`;
  a URI without a host is `local`).
- `vm_list` never opens UTM: while UTM is closed, a row without id and name says its VMs are not listed. A bare name is
  looked up on the libvirt hosts first and opens UTM only if none has it (so a clash with a UTM VM goes unnoticed while
  UTM is closed); `name@utm` always uses UTM.
- `vm_push` / `vm_pull` move bytes through the agent: megabytes per second, so use scp for big files.
- The guest helper is reached through an SSH forward (`ssh -L`) from this Mac to the guest's address as the
  libvirt host sees it; forwards live for the life of the server. `vm_helper_install` opens the Linux firewall
  to the libvirt host's own address toward the guest (`ip route get` over ssh), since forwarded connections come from there.

### Windows guest (`scripts/devbox-win.sh`)

An unattended Tiny11/Windows 11 x64 guest on a libvirt host: put the ISO in the libvirt pool `boot-scratch`
(`DEVBOX_WIN_ISO`), then run, on the host or from the Mac with `LIBVIRT_DEFAULT_URI=qemu+ssh://<host>/system`:

```sh
scripts/devbox-win.sh create     # unattended install (answer file on a USB disk), QEMU guest agent, ~15 min
scripts/devbox-win.sh helper     # guestpilot helper (needs src/guestpilot/bin/guestpilot-agent-x64.exe: scripts/build_agent.sh)
scripts/devbox-win.sh tools      # optimize.ps1 (services, registry, telemetry) + devtools.ps1 (winget toolchain, newest PowerShell)
scripts/devbox-win.sh snapshot   # "provisioned" restore point (disk clone); `revert` restores it
```

- Tiny11 ships its own `autounattend.xml`; ours goes on a USB disk because setup reads that before any CD.
- Smart App Control's evaluation mode makes every MSI wait 120 s (VS Build Tools has ~69); `firstlogon.ps1` turns it off.
- Tiny11 strips `VCRUNTIME140.dll` (the helper needs it) and Defender; `firstlogon.ps1` restores the DLL from `HealthAttestationClient`.
- winget does not run as SYSTEM; the scripts run as the logged-in admin through `vm_job_start(as_="admin")`.
- libvirt cannot take internal snapshots of this UEFI + TPM guest (raw NVRAM), hence the disk clone.

## Gotchas

- `vm_exec` runs as the guest agent's user: SYSTEM on Windows (session 0, no desktop), root
  on Linux. To start a GUI app as the logged-in Windows user, use `vm_run_user` (after
  `vm_helper_install`).
- `vm_window focus` can fail while a shell flyout (Start, Search) is open; it reports `ok: false`.
- Admin apps: `vm_run_user(as_="admin")` runs them elevated with no UAC prompt. To test the real
  prompt, start `Start-Process <exe> -Verb RunAs` as the user, `vm_wait(for_="uac")`, then
  `vm_uac` (inspect, then allow / deny). Credential prompts (a non-admin user) cannot be allowed.
  Without the helper, inspect returns only a QMP screenshot (no verified prompt identity); allow
  and deny fail explicitly without sending keys.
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
  64 MB each. Completed groups are cleaned up on job start once their exit marker is over 7 days old
  and their process is verified gone; live, starting and uncertain jobs stay. Stop refuses live PIDs
  with missing/mismatched start times or failed process listing (409). The pinned process API still
  has a check-to-kill PID-reuse race and one-second start-time precision. Log chunks require at least 4 bytes.
- `vm_close` answers verified save prompts drawn inside selected windows (WinUI `ContentDialog`,
  Win11 Notepad) through UI Automation. It never searches pre-existing non-target windows. The
  current desktop-kit API cannot verify ownership of separate dialogs (Win32 MessageBox /
  TaskDialog included): newly appearing windows are returned in `left`, without clicking or
  killing through the ambiguity, even with `kill=True`. With `hwnd`, a process with remaining
  non-target windows is never killed; `pid` / `process` explicitly selects process-wide scope.
  "Don't save" is chosen by AutomationId (`SecondaryButton`, `CommandButton_7`), then name
  (`Don't save`, `Nicht speichern`, `No`, `Close without Saving`, `Discard`, `Discard Changes`,
  `Without Saving`). Windows 11 Notepad by default restores unsaved tabs and
  closes with no prompt; to get the prompt, switch Settings → "When Notepad starts" to "Start new
  session and discard unsaved changes". A killed Notepad restores its tabs on the next start.
- `vm_events` / `vm_tail` pass every value to PowerShell as a single-quoted literal inside
  `-EncodedCommand`, and `log` / `provider` only accept letters, digits, space and `_ . - /`.
- The helper's folder `C:\ProgramData\guestpilot` is readable and writable only by SYSTEM and
  Administrators. The helper itself is SYSTEM: anyone on the VM subnet who has the token can run
  programs as SYSTEM, or as the user's elevated token, with no prompt. Meant for test VMs only.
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

Build all six helpers locally on a capable Mac with `scripts/build_agent.sh` (Rust, Xcode
command line tools, brew `llvm`/`lld` and [cargo-xwin](https://github.com/rust-cross/cargo-xwin);
fetches [desktop-kit](https://github.com/AnisAbdellatif/desktop-kit)), then call `vm_helper_install`.
The script installs the explicit rustup targets. Use `scripts/build_agent.sh linux-windows`
on Linux or macOS for just Windows/MSVC and Linux/musl (requires clang, llvm-ar, rust-lld and
cargo-xwin), or `scripts/build_agent.sh macos` on a Mac for both Darwin targets. Optional
Developer ID signing/notarization happens on the Mac before artifacts leave the build.
Without a local build, `vm_helper_install` downloads the binary for this package version from
the GitHub release (`v<version>`, verified against `SHA256SUMS`) into `src/guestpilot/bin/`.

Pushing a `v*` tag runs `.github/workflows/release.yml`: Ubuntu builds Windows/Linux and macOS
builds both Darwin targets. Only after both jobs succeed does the publish job require exactly
six nonempty binaries and compute `SHA256SUMS` over the final signed bytes; it uploads those
six named binaries plus the manifest, never a directory glob. Only that job has write access.
Run the workflow manually (`workflow_dispatch`) for the same builds/validation without
publishing; the validated artifact is retained for inspection. Hosted builds remain unverified
until such a non-publishing run succeeds.

## Security

The helper runs as **SYSTEM** in the guest: it can start elevated programs and answer UAC
prompts, and so can anyone holding its token. The token is random per install, readable only by
SYSTEM and Administrators (`C:\ProgramData\guestpilot`), and the firewall rule admits only the local
subnet (UTM's VM network). Use it on test VMs you control. Credential prompts (UAC asking for a
password) can only be denied; a password is never typed.
On Linux the helper runs as **root** with the token in `/var/lib/guestpilot/token` (0600, root only);
the installer opens port 47123 for the host's address when ufw or firewalld is active (any other guest
firewall must admit it); `vm_helper_uninstall` removes the rule, the unit and `/var/lib/guestpilot`.

How the host trusts what it talks to:
- **Helper:** TLS with a self-signed certificate the helper generates in the guest next to its token.
  The host reads the certificate over the guest agent (or SSH on macOS), pins its SHA-256 per VM UUID in
  `~/.local/state/guestpilot/helper-pins.json`, and checks it before sending the token. When a VM shows an
  unknown certificate or one already pinned to another VM (a clone, a restored snapshot), the host
  regenerates the token and the certificate in that guest first. A mismatch on the network means
  something else holds port 47123: the call fails and `vm_helper_install` restarts the helper.
- The helper only accepts connections from outside the guest: loopback and the guest's own addresses
  are refused, so local guest processes can't reach it even with the token.
- **SSH (macOS guests):** host key pinned per VM on first use (see above); command and file bytes
  use the same encrypted channel and key policy, with no HTTP fallback.
- Helper pin updates use a sibling advisory lock across host processes and atomically replace the JSON
  snapshot. This protects distinct-VM updates; concurrent credential rotation of the same VM is not serialized.
- **QMP:** a Unix socket in QEMUHelper's container plus a `query-uuid` check (see How it works).
- GUI programs started with `as_="admin"` (Linux, root) or `as_="system"` (Windows) run on the user's
  desktop, where the user's other programs can send them input. Keep them short-lived and close them
  with `vm_close` / `vm_kill` when done.

## Develop

```sh
uv run pytest               # VM tests skip unless UTM_TEST_VM (Windows) / UTM_TEST_LINUX_VM (+ UTM_TEST_APP) is set
(cd helper && cargo test)   # pure parts run on the Mac
scripts/build_agent.sh     # on a capable Mac: builds all six Windows/Linux/macOS binaries in src/guestpilot/bin/
```


## License

MIT, see [LICENSE](LICENSE). Keyboard layout data in `src/guestpilot/layouts.json` is generated from
[Unicode CLDR](https://cldr.unicode.org/) (see `src/guestpilot/CLDR-LICENSE`).
