# Follow-up plan: close the gaps left by the Linux port

Owners: DK = desktop-kit (`~/dev/desktop-kit`, becomes 0.4.0), H = agent (`guestpilot/agent`, 0.5.0),
PY = Python package + repo tooling (`guestpilot`). During development the helper depends on desktop-kit by
path (`../../desktop-kit`); the orchestrator switches it to the `v0.4.0` git tag at the end.

## Decisions

| Gap | Decision |
|---|---|
| Linux UI tree / act / save prompts | Implement an AT-SPI backend for `uia` (DK1), then use it in `/ui/*` and `/close` on Linux (H2) |
| Wayland windows / capture | **Not fixed.** Capture needs the desktop portal (a human click per session); window control has no cross-desktop API. Stays 422 / QMP fallback, documented |
| `primary` false on one screen | First monitor counts as primary when xrandr marks none (DK2) |
| Linux keyboard layout in `/info` | `_XKB_RULES_NAMES` root property (DK2) → `/info.xkb` (H2) → `guest.detect` (PY) |
| Jobs die with the session child | Each job gets its own runner process, `guestpilot-agent --job <id>`, that outlives helper restarts, on both OSes (H1) |
| Firewall | Installer opens 47123 for the host's IP when ufw or firewalld is active (PY) |
| No uninstall | `vm_helper_uninstall` for both OSes (PY) |
| Linux smoke not pytest | Convert, app configurable (PY) |
| Binaries only from a local build | GitHub Actions: CI on push, release workflow on `v*` tags uploads the 4 binaries + `SHA256SUMS`; `install_helper` downloads them when `bin/` lacks them (PY) |
| Reboot, x64, MCP restart, Windows regression | Orchestrator verifies at the end |

## DK1: AT-SPI backend for `uia` (Linux, feature `uia`)

Files: `src/uia/atspi.rs` (new), `src/uia/mod.rs`, `src/uia/shape.rs`, `src/uia/act.rs` (only to move
the shared types), `Cargo.toml`. Do not touch other modules.

- Same public API on Linux as on Windows: `Ui::new() -> Result<Ui>`, `tree(&Ui, Option<i64>, u32, usize) -> Result<Node>`,
  `act(&Ui, Option<i64>, &Query, usize, Act) -> Result<Props, ActError>`. Move `Act`, `ActError`
  (with `From<Error>`) out of the Windows-only `act.rs` into `shape.rs` (or `uia/types.rs`) so both backends share them.
- Dependency: `zbus` (blocking API, default features off where possible), Linux + `uia` only. It must link
  statically for `*-unknown-linux-musl` with `rust-lld`.
- Bus: the accessibility bus address is the X root window property `AT_SPI_BUS` (STRING, read with x11rb);
  fall back to `unix:path=$XDG_RUNTIME_DIR/at-spi/bus_0` (the helper's env has `XDG_RUNTIME_DIR`; else
  `/run/user/<uid of the session>/at-spi/bus_0`). Verified on the test guest: root can call
  `org.a11y.atspi.Registry /org/a11y/atspi/accessible/root org.a11y.atspi.Accessible.GetChildren` on that bus.
- Window → accessible: the X window's `_NET_WM_PID` (use `window::info(hwnd)`) → the desktop child whose bus
  name's `org.freedesktop.DBus.GetConnectionUnixProcessID` is that pid → among its children (roles frame,
  dialog, alert, window) the one whose name equals the X window title; else the one with state `ACTIVE`; else
  the first. `hwnd = None` → the foreground window (`window::foreground()`).
- Props per element (`org.a11y.atspi.Accessible`: `Name` property, `GetRole`/`GetRoleName`, `GetState`,
  `GetAttributes`; `org.a11y.atspi.Component.GetExtents(0)` for screen coordinates): `role` = mapped role (below),
  `name`, `id` = attribute `id` (or `accessible-id`), `class` = the raw AT-SPI role name, `rect`,
  `enabled` = state ENABLED or SENSITIVE, `focused` = FOCUSED, `offscreen` = not SHOWING, `value` (only for roles
  where `shape::has_value`) = `Text.GetText(0, -1)` or `Value.CurrentValue`.
- Role mapping, pure fn `shape::atspi_role(name: &str) -> String` with tests: push button / toggle button → Button,
  text / entry / password text / terminal → Edit, document text / document frame → Document, frame / dialog / alert / window
  → Window, menu item / check menu item / radio menu item → MenuItem, menu → Menu, menu bar → MenuBar, check box →
  CheckBox, radio button → RadioButton, combo box → ComboBox, list → List, list item → ListItem, page tab → TabItem,
  page tab list → Tab, label / static → Text, tree → Tree, tree item / table cell under a tree → TreeItem,
  scroll bar → ScrollBar, slider → Slider, spin button → Spinner, tool bar → ToolBar; else CamelCase of the name.
- Acts: Invoke = `Action.DoAction` of the action named `click`/`press`/`activate` (else index 0; no Action → `Unsupported("Invoke")`);
  Toggle = action `toggle` else `click`; Expand/Collapse = action `expand or contract`/`expand`/`collapse`, checking
  the EXPANDED state to not flip it the wrong way; Select = `Selection.SelectChild` on the parent with the child's
  `GetIndexInParent`; SetValue = `EditableText.SetTextContents` else `Value.CurrentValue` (set) else `Unsupported("Value")`;
  Focus = `Component.GrabFocus`.
- Walk with `shape::build_tree`; cap children per node at 2000 like Windows; never fail the whole tree on one bad child.
- Pure parts tested on the host; D-Bus parts compile-checked for `aarch64-unknown-linux-musl`. All README check
  commands green (macOS, both Linux musl targets, both Windows targets). README module table: `uia` Linux = AT-SPI.

## DK2: small Linux fixes

Files: `src/display/linux.rs`, `src/keyboard/` (new `x11.rs`, `mod.rs` gating), `src/lib.rs` (only the `keyboard` gate), README rows.

- `display::list` on Linux: when no output is `primary`, mark the first one (in `parse`, tested).
- `keyboard::xkb() -> Option<(String, String)>` on Linux: the root window's `_XKB_RULES_NAMES` property (STRING,
  NUL-separated: rules, model, layout, variant, options) → (layout, variant), raw strings as X gives them (may be
  comma lists). Pure parser `parse_rules_names(&[u8])` tested. `None` on Wayland / no X. Windows keyboard API unchanged.

## H1: job runner (both OSes)

Files: `src/job.rs`, `src/jobfiles.rs`, `src/main.rs` (new mode), README jobs section.

- `POST /job/start` keeps its validation and status codes: argv empty / unknown `as` → 400; it still calls
  `token::for_session` first so 403/409 come back immediately. Then it writes `<id>.req` (0600: argv, as, cwd, show)
  and starts `current_exe() --job <id>` as SYSTEM/root, detached (Linux: `setsid`, no stdio; Windows: `spawn` with
  `Who::System`, `show=false`, `capture=false`).
- The runner (`--job <id>`): reads and deletes `<id>.req`, does what `start` did before (token, `spawn` with
  capture, pump stdout/stderr into `<id>.log` with the 64 MB cap, write `<id>.json` meta with the program's pid and
  start time, wait, `write_exit`). On a spawn failure it writes `<id>.err` (`{"code": 400, "error": "..."}`, using
  `check::spawn_err`'s mapping) and exits.
- `start` polls up to 5 s for `<id>.json` (→ `{id, pid}`) or `<id>.err` (→ that status and message); on timeout 500.
- `/job`, `/job/stop`, `/jobs` unchanged (they already read files). Stop still kills the program tree and writes
  exit -1 (first writer wins, so the runner's later write is ignored).
- `jobfiles::prune` also removes stale `.req`/`.err`. README: drop the "known limit" paragraph; say reinstalling the helper
  kills running jobs.

## H2 (after DK1, DK2): UI on Linux

Files: `src/router.rs`, `src/ui.rs`, `src/close.rs`, `src/closebtn.rs`, `src/info.rs`, `src/main.rs` (un-gate `ui`), README.

- `ui` module compiles on Linux; `/ui/tree` and `/ui/act` routed on Linux. `/uac` and `wait for=uac` stay 422.
- `/close`: one implementation for both OSes (the current Windows one, which finds prompts with `uia::tree` +
  `closebtn`); drop the Linux-only variant. On Linux a save prompt is a separate top-level window of the same pid,
  i.e. the `closebtn::whole` case. `closebtn::pick_discard`: also match by name (case-insensitive) `Don't Save`,
  `Close without Saving`, `Close Without Saving`, `Discard`, `Discard Changes`, `Without Saving`. Extend tests.
- `/info` on Linux adds `"xkb": {"layout": "...", "variant": "..."}` from `keyboard::xkb()` (omit when None).

## PY

Files: `src/guestpilot/{guest,server,transfer,ops,desktop}.py`, `tests/`, `scripts/build_agent.sh`, `.github/workflows/`, README.

- Firewall (Linux install): after the unit starts, if `ufw status` says active: `ufw allow from <host ip> to any port 47123 proto tcp`;
  elif `firewall-cmd --state` is running: a permanent + runtime rich rule for the host IP and port. Host IP =
  `transfer.host_ip_facing(<guest ip>)` (check the real helper name in transfer.py). Uninstall removes it.
- `vm_helper_uninstall(vm)`: Windows: stop + unregister the task, kill `guestpilot-agent.exe`, remove the `guestpilot-agent`
  firewall rule, delete `C:\ProgramData\guestpilot`. Linux: `systemctl disable --now guestpilot-agent`, remove the unit,
  `daemon-reload`, `pkill -x guestpilot-agent`, drop the firewall rule, `rm -rf /var/lib/guestpilot`. Clear `_conn`. Register in
  server.py; unit tests with a fake `utm.execute`.
- Layout: `guest.detect` on Linux tries helper `/info` `xkb` first (`keys.from_xkb(layout.split(",")[0], variant.split(",")[0])`),
  then the current localectl path.
- `tests/vm_smoke_linux.py` → pytest like `tests/vm_smoke.py`: skipped unless `UTM_TEST_LINUX_VM` is set; app from
  `UTM_TEST_APP` (default `mousepad`). Add: ui tree has a `Document`/`Edit`, `ui_act set_value`, `vm_close` answers the
  save prompt (`dialogs[0].clicked` set), layout from `xkb`.
- Releases:
  - `scripts/build_agent.sh` portable (macOS and ubuntu: use `llvm`/`lld` from brew only when present; `rust-lld` for musl).
  - `.github/workflows/ci.yml` (push/PR): `uv run pytest` (without VM tests), helper `cargo fmt --check`, `cargo clippy`
    for host, `aarch64-unknown-linux-musl`, and Windows via `cargo xwin`, `cargo test`.
  - `.github/workflows/release.yml` (tags `v*`): build the 4 binaries, `SHA256SUMS`, create a GitHub release with them.
  - `install_helper`: when `bin/<name>` is missing, download `https://github.com/AnisAbdellatif/guestpilot/releases/download/v<package version>/<name>`
    and `SHA256SUMS` into `bin/`, verify the hash, else error with the build hint. Version from `importlib.metadata`
    (`pyproject.toml` is the source; bump it to 0.5.0). Tests with a fake urlopen.
- README: uninstall, firewall, release download, Wayland limits.

## Order

1. In parallel: DK1, DK2, H1, PY.
2. H2.
3. Orchestrator: all checks; tag desktop-kit v0.4.0 and point the helper at it; build; Xubuntu run (install mousepad),
   reboot test, Windows smoke; commit; push after confirmation.
