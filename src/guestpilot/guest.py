"""The in-guest agent, installed by vm_helper_install (Windows, Linux, macOS) and the guest's keyboard layout.

vm_exec runs as SYSTEM in session 0 on Windows: no desktop, no clipboard, no keyboard layout.
`guestpilot-agent.exe` (the guest agent, Rust, agent/) runs as SYSTEM *inside the logged-in user's session* (a SYSTEM
service, `--supervise`, keeps a `--session` child there) and serves HTTP on PORT; `call` is the
client. Being SYSTEM on the input desktop, it also sees elevated windows and the UAC prompt.
The token is generated at install and kept in C:\\ProgramData\\guestpilot\\token, readable by
SYSTEM and Administrators only. Without the helper, the layout comes from the user's registry.
On Linux the same helper (static musl binary) runs as root from the systemd unit `guestpilot-agent`
(`--supervise` keeps a `--session` child in the graphical session); files live in /var/lib/guestpilot
(0700 root) and the token is generated inside the guest, so it never appears on a command line.
"""

import hashlib
import importlib.metadata
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import keys, transfer, vms

PORT = 47123
DIR = r"C:\ProgramData\guestpilot"
EXE = DIR + r"\guestpilot-agent.exe"
TASK = "guestpilot-agent"
LINUX_DIR = "/var/lib/guestpilot"
UNIT = "guestpilot-agent"
MAC_DIR = "$HOME/Library/Application Support/guestpilot"
MAC_LABEL = "com.guestpilot.agent"
AGENT = "guestpilot-agent"
# Names from before the rename to guestpilot; installs and uninstalls remove them so a guest never runs two agents on PORT.
_LEGACY = {
    "win": dict(dir=r"C:\ProgramData\utm-mcp", task="utm-mcp-helper", agent="utm-helper"),
    "linux": dict(dir="/var/lib/utm-mcp", unit="utm-mcp-helper", agent="utm-helper", port=PORT),
    "mac": dict(dir="$HOME/Library/Application Support/utm-mcp", label="com.utm-mcp.helper", agent="utm-helper"),
}
BIN = Path(__file__).parent / "bin"
RELEASES = "https://github.com/AnisAbdellatif/guestpilot/releases/download"
NOT_RUNNING = "helper not running: call vm_helper_install"

# Runs as SYSTEM: the logged-in user's default layout from their registry hive.
_REGISTRY_LAYOUT = r"""
$p = Get-CimInstance Win32_Process -Filter "name='explorer.exe'" | Select-Object -First 1
if (-not $p) { 'nouser'; exit }
$k = "Registry::HKEY_USERS\$((Invoke-CimMethod -InputObject $p -MethodName GetOwnerSid).Sid)\Keyboard Layout"
$id = (Get-ItemProperty "$k\Preload").'1'
$s = (Get-ItemProperty "$k\Substitutes" -ErrorAction SilentlyContinue).$id
if ($s) { $id = $s }
"klid:$id"
"""

# Runs as SYSTEM: stop any old helper (supervisor first, or it respawns the child), lock the folder
# down to SYSTEM and Administrators, write the token.
_PREPARE = r"""
$ErrorActionPreference = 'Stop'
$d = '{dir}'
Stop-ScheduledTask -TaskName '{task}' -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "name='guestpilot-agent.exe'" | Where-Object {{ $_.CommandLine -like '*--supervise*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}
Stop-Process -Name guestpilot-agent -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500
New-Item -ItemType Directory -Force $d | Out-Null
icacls $d /reset /T /C /Q | Out-Null
icacls $d /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) {{ throw 'icacls failed' }}
Get-ChildItem $d -File | Where-Object Name -ne 'guestpilot-agent.exe' | Remove-Item -Force
[IO.File]::WriteAllText("$d\token", '{token}')
'ok'
"""

# Runs as SYSTEM: firewall rule for the VM subnet, then a boot-time SYSTEM task that runs the supervisor, started now.
_START = r"""
$ErrorActionPreference = 'Stop'
Get-NetFirewallRule -DisplayName guestpilot-agent -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName guestpilot-agent -Direction Inbound -Protocol TCP -LocalPort {port} -RemoteAddress LocalSubnet -Action Allow | Out-Null
$act = New-ScheduledTaskAction -Execute '{exe}' -Argument '--supervise'
$set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$pr = New-ScheduledTaskPrincipal -UserId SYSTEM -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -Force -TaskName '{task}' -Action $act -Trigger (New-ScheduledTaskTrigger -AtStartup) -Settings $set -Principal $pr | Out-Null
Start-ScheduledTask -TaskName '{task}'
"""

# Runs as root: stop any old helper, lock the folder down, make the token in the guest (never in argv).
_LINUX_PREPARE = r"""
systemctl stop {unit} 2>/dev/null; pkill -x guestpilot-agent; sleep 0.5
umask 077; mkdir -p {dir}/jobs && chmod 700 {dir} && head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > {dir}/token && test -s {dir}/token && echo ok
"""

# Runs as root: the supervisor as a boot-time unit, started now.
_LINUX_START = """
chmod 700 {dir}/guestpilot-agent && cat > /etc/systemd/system/{unit}.service <<'EOF' && systemctl daemon-reload && systemctl enable --now {unit} && echo ok
[Unit]
Description=guestpilot agent
After=systemd-logind.service

[Service]
ExecStart={dir}/guestpilot-agent --supervise
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
"""

# Runs as root: admit the host's address when ufw or firewalld is active, and remember it for uninstall.
_LINUX_FIREWALL = """
rule='rule family=ipv4 source address={host} port port={port} protocol=tcp accept'
if command -v ufw >/dev/null && ufw status | grep -q '^Status: active'; then
  ufw allow from {host} to any port {port} proto tcp >/dev/null && echo {host} > {dir}/host_ip && echo ok
elif command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
  firewall-cmd --permanent --add-rich-rule="$rule" >/dev/null && firewall-cmd --add-rich-rule="$rule" >/dev/null && echo {host} > {dir}/host_ip && echo ok
else echo ok; fi
"""

# Runs as root: drop the firewall rule made at install, the unit, the process and the folder.
_LINUX_UNINSTALL = """
host=$(cat {dir}/host_ip 2>/dev/null)
if [ -n "$host" ]; then
  rule="rule family=ipv4 source address=$host port port={port} protocol=tcp accept"
  command -v ufw >/dev/null && ufw delete allow from "$host" to any port {port} proto tcp >/dev/null 2>&1
  if command -v firewall-cmd >/dev/null; then
    firewall-cmd --permanent --remove-rich-rule="$rule" >/dev/null 2>&1; firewall-cmd --remove-rich-rule="$rule" >/dev/null 2>&1
  fi
fi
systemctl disable --now {unit} 2>/dev/null
rm -f /etc/systemd/system/{unit}.service; systemctl daemon-reload
pkill -x {agent}; rm -rf {dir}; echo ok
"""

# Runs as the guest user (over SSH): stop any old helper, make the token in the guest (never in argv).
_MAC_PREPARE = r"""
launchctl bootout gui/$(id -u)/{label} 2>/dev/null; pkill -x guestpilot-agent; sleep 0.5
umask 077; d="{dir}"; mkdir -p "$d" && head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$d/token" && test -s "$d/token" && echo ok
"""

# Runs as the guest user: a LaunchAgent in their GUI session (so it has their pasteboard and, once granted, Screen Recording).
_MAC_START = """
d="{dir}"; chmod 755 "$d/guestpilot-agent"; p="$HOME/Library/LaunchAgents/{label}.plist"; mkdir -p "$HOME/Library/LaunchAgents"
cat > "$p" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>Label</key><string>{label}</string>
<key>ProgramArguments</key><array><string>$d/guestpilot-agent</string><string>--session</string></array>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
</dict></plist>
EOF
launchctl bootstrap gui/$(id -u) "$p" && echo ok
"""

# Runs as the guest user: sign the helper with a stable self-signed identity (kept in its own keychain with an
# empty password, so no GUI prompt). macOS grants Accessibility / Screen Recording to a code signature; an
# ad-hoc one changes with every build and loses the grant on each update.
_MAC_SIGN = r"""
d="{dir}"; kc="$d/sign.keychain-db"
codesign -dvv "$d/guestpilot-agent" 2>&1 | grep -q "Authority=Developer ID" && echo ok && exit 0
if ! security find-identity -p codesigning "$kc" 2>/dev/null | grep -q guestpilot-agent; then
  t=$(mktemp -d) && cd "$t" || exit 1
  printf '[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=guestpilot-agent\n[ext]\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=critical,codeSigning\nbasicConstraints=critical,CA:false\n' > o.cnf
  openssl req -x509 -newkey rsa:2048 -nodes -keyout k.pem -out c.pem -days 3650 -config o.cnf 2>/dev/null &&
  openssl pkcs12 -export -inkey k.pem -in c.pem -out c.p12 -passout pass:x 2>/dev/null || exit 1
  rm -f "$kc"; security create-keychain -p "" "$kc" && security set-keychain-settings "$kc" &&
  security import c.p12 -k "$kc" -P x -T /usr/bin/codesign >/dev/null &&
  security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "" "$kc" >/dev/null || exit 1
  rm -rf "$t"
fi
security unlock-keychain -p "" "$kc" && codesign --force --keychain "$kc" -s guestpilot-agent "$d/guestpilot-agent" && echo ok
"""

_MAC_UNINSTALL = """
launchctl bootout gui/$(id -u)/{label} 2>/dev/null; pkill -x {agent}
rm -f "$HOME/Library/LaunchAgents/{label}.plist"; rm -rf "{dir}"; echo ok
"""

# Runs as SYSTEM: the reverse of _PREPARE + _START.
_UNINSTALL = r"""
$ErrorActionPreference = 'SilentlyContinue'
Stop-ScheduledTask -TaskName '{task}'
Unregister-ScheduledTask -TaskName '{task}' -Confirm:$false
Get-CimInstance Win32_Process -Filter "name='{agent}.exe'" | Where-Object {{ $_.CommandLine -like '*--supervise*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}
Stop-Process -Name {agent} -Force
Get-NetFirewallRule -DisplayName {agent} | Remove-NetFirewallRule
Start-Sleep -Milliseconds 500
Remove-Item -Recurse -Force '{dir}'
if (Test-Path '{dir}') {{ 'dir still there' }} else {{ 'ok' }}
"""

_cache: dict[str, tuple[float, str, str]] = {}  # VM -> (time, layout, how it was found)
CACHE_SECS = 60  # shortcut: a layout switch in the guest shows up within a minute; vm_layout refreshes
_conn: dict[str, tuple[str, str]] = {}  # VM -> (guest IPv4, helper token)
_ep: dict[str, tuple[str, str, int]] = {}  # VM -> (guest IPv4, host, port) to connect to; kept so a libvirt VM's tunnel lookup is not repeated per call


def _ps(vm: str, script: str, timeout: float = 30) -> str:
    r = vms.execute(vm, ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], timeout)
    if r.exit_code != 0:
        raise vms.VmError(f"guest powershell failed (exit {r.exit_code}): {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def is_windows(vm: str) -> bool:
    try:
        r = vms.execute(vm, ["cmd.exe", "/c", "ver"], 15)
        return r.exit_code == 0 and "Windows" in r.stdout
    except vms.VmError:
        return False


def is_mac(vm: str) -> bool:
    return vms.find(vm).backend == "apple"  # shortcut: Apple Virtualization guests are macOS here (Linux on it would need a uname check)


class HelperError(vms.VmError):
    """A failed helper request; `code` is the HTTP status, None when the helper couldn't be reached."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def _connect(vm: str) -> tuple[str, str]:
    if is_mac(vm):
        argv = ["sh", "-c", f'cat "{MAC_DIR}/token"']
    else:
        argv = ["cmd.exe", "/c", "type", DIR + r"\token"] if is_windows(vm) else ["cat", LINUX_DIR + "/token"]
    r = vms.execute(vm, argv, 15)
    if r.exit_code != 0 or not r.stdout.strip():
        raise HelperError("helper not installed: call vm_helper_install")
    return transfer.guest_ipv4(vm), r.stdout.strip()


def _error(e: urllib.error.HTTPError) -> HelperError:
    try:
        body = json.loads(e.read())
        extra = {k: v for k, v in body.items() if k != "error"}
        detail = f"{body.get('error', body)}" + (f" {json.dumps(extra)}" if extra else "")
    except (ValueError, AttributeError):
        detail = e.reason
    return HelperError(f"helper {e.code}: {detail}", e.code)


def call_with_headers(
    vm: str, method: str, path: str, body: dict | None = None, query: dict | None = None, timeout: float = 60
) -> tuple[dict | bytes, dict[str, str]]:
    """One helper request; the JSON reply as a dict, anything else (a PNG) as bytes, plus headers.
    A 401 or a connection failure drops the cached address and token and retries once."""
    for attempt in (0, 1):
        if vm not in _conn:
            _conn[vm] = _connect(vm)
        ip, token = _conn[vm]
        if vm not in _ep or _ep[vm][0] != ip:
            _ep[vm] = (ip, *vms.endpoint(vm, ip, PORT))
        _, host, port = _ep[vm]
        url = f"http://{host}:{port}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data, {"Authorization": f"Bearer {token}"}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw, kind, headers = r.read(), r.headers.get_content_type(), dict(r.headers.items())
            return (json.loads(raw) if kind == "application/json" else raw), headers
        except urllib.error.HTTPError as e:
            if e.code != 401 or attempt:
                raise _error(e) from None
            _conn.pop(vm, None)
        except urllib.error.URLError as e:
            _conn.pop(vm, None)
            _ep.pop(vm, None)
            if isinstance(e.reason, TimeoutError):
                raise HelperError(f"helper did not answer within {timeout:.0f}s") from None
            if attempt:
                raise HelperError(NOT_RUNNING if isinstance(e.reason, ConnectionRefusedError) else f"cannot reach the helper at {ip}: {e.reason}") from None
        except TimeoutError:
            raise HelperError(f"helper did not answer within {timeout:.0f}s") from None
    raise HelperError(NOT_RUNNING)  # unreachable: the second attempt returns or raises


def call(vm: str, method: str, path: str, body: dict | None = None, query: dict | None = None, timeout: float = 60):
    return call_with_headers(vm, method, path, body, query, timeout)[0]


def _await_helper(vm: str, who: str) -> str:
    deadline = time.monotonic() + 15
    while True:
        try:
            info = call(vm, "GET", "/info", timeout=3)
            return f"installed: helper {info['version']} as {who}, user {info['user'] or '(none)'}, session {info['session']}"
        except vms.VmError as e:
            if time.monotonic() > deadline:
                raise vms.VmError(f"helper installed but did not answer on port {PORT}: {e}") from None
            time.sleep(1)


def _sh(vm: str, script: str, what: str) -> None:
    r = vms.execute(vm, ["/bin/sh", "-c", script], 60)
    if r.exit_code != 0 or r.stdout.strip() != "ok":
        raise vms.VmError(f"{what} failed (exit {r.exit_code}): {(r.stderr or r.stdout).strip()[:200]!r}")


def _download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as r:
        return r.read()


def binary(name: str) -> Path:
    """bin/<name>, downloaded from this version's GitHub release (SHA256SUMS-verified) when absent."""
    exe = BIN / name
    if exe.is_file():
        return exe
    try:
        base = f"{RELEASES}/v{importlib.metadata.version('guestpilot')}"
        sums = {l.split()[-1].lstrip("*"): l.split()[0] for l in _download(f"{base}/SHA256SUMS").decode().splitlines() if l.strip()}
        data = _download(f"{base}/{name}")
    except (OSError, ValueError, importlib.metadata.PackageNotFoundError) as e:
        raise vms.VmError(f"{name} is missing and the release download failed ({e}): run scripts/build_agent.sh") from None
    if hashlib.sha256(data).hexdigest() != sums.get(name):
        raise vms.VmError(f"{name}: SHA256 does not match SHA256SUMS in the release; run scripts/build_agent.sh")
    BIN.mkdir(parents=True, exist_ok=True)
    part = exe.with_name(name + ".part")
    part.write_bytes(data)
    part.replace(exe)
    return exe


def _uninstall_win(vm: str, names: dict) -> None:
    out = _ps(vm, _UNINSTALL.format(**names), 60)
    if out != "ok":
        raise vms.VmError(f"uninstall failed: {out[:200]!r}")


def _uninstall(vm: str, os_: str, names: dict) -> None:
    if os_ == "win":
        _uninstall_win(vm, names)
    else:
        _sh(vm, {"mac": _MAC_UNINSTALL, "linux": _LINUX_UNINSTALL}[os_].format(**names), "uninstall")


def _remove_legacy(vm: str, os_: str) -> None:
    try:
        _uninstall(vm, os_, _LEGACY[os_])
    except (vms.VmError, OSError):  # nothing old to remove, or it was already gone
        pass


def _os(vm: str) -> str:
    return "mac" if is_mac(vm) else "win" if is_windows(vm) else "linux"


def uninstall_helper(vm: str) -> str:
    _conn.pop(vm, None)
    os_ = _os(vm)
    _remove_legacy(vm, os_)
    _uninstall(vm, os_, {"win": dict(dir=DIR, task=TASK, agent=AGENT), "linux": dict(dir=LINUX_DIR, unit=UNIT, agent=AGENT, port=PORT), "mac": dict(dir=MAC_DIR, label=MAC_LABEL, agent=AGENT)}[os_])
    return "uninstalled: helper stopped, task/unit/agent, firewall rule and files removed"


def _install_linux(vm: str) -> str:
    machine = vms.execute(vm, ["uname", "-m"], 15).stdout.strip()
    arch = {"aarch64": "arm64", "x86_64": "x64"}.get(machine)
    if arch is None:
        raise vms.VmError(f"unsupported guest architecture {machine!r}: aarch64 or x86_64 only")
    exe = binary(f"guestpilot-agent-linux-{arch}")
    _conn.pop(vm, None)
    _remove_legacy(vm, "linux")
    _sh(vm, _LINUX_PREPARE.format(dir=LINUX_DIR, unit=UNIT), "preparing the guest")
    vms.transfer(vm, exe, LINUX_DIR + "/guestpilot-agent", upload=False)
    _sh(vm, _LINUX_START.format(dir=LINUX_DIR, unit=UNIT), "starting the helper")
    host = vms.peer_ip(vm, transfer.guest_ipv4(vm))
    _sh(vm, _LINUX_FIREWALL.format(dir=LINUX_DIR, host=host, port=PORT), "opening the firewall")
    return _await_helper(vm, "root")


def _install_macos(vm: str) -> str:
    arch = {"arm64": "arm64", "x86_64": "x64"}.get(vms.execute(vm, ["uname", "-m"], 15).stdout.strip())
    if arch is None:
        raise vms.VmError("unsupported guest architecture: arm64 or x86_64 only")
    exe = binary(f"guestpilot-agent-macos-{arch}")
    _conn.pop(vm, None)
    _remove_legacy(vm, "mac")
    _sh(vm, _MAC_PREPARE.format(dir=MAC_DIR, label=MAC_LABEL), "preparing the guest")
    home = vms.execute(vm, ["sh", "-c", 'printf %s "$HOME"'], 15).stdout.strip()
    vms.transfer(vm, exe, home + "/Library/Application Support/guestpilot/guestpilot-agent", upload=False)
    _sh(vm, _MAC_SIGN.format(dir=MAC_DIR), "signing the helper")
    _sh(vm, _MAC_START.format(dir=MAC_DIR, label=MAC_LABEL), "starting the helper")
    return _await_helper(vm, "the user")


def install_helper(vm: str) -> str:
    if is_mac(vm):
        return _install_macos(vm)
    if not is_windows(vm):
        return _install_linux(vm)
    # the guest agent may be an emulated x64 process, so the environment says AMD64 on ARM64: ask the CPU
    arch = "arm64" if _ps(vm, "(Get-CimInstance Win32_Processor).Architecture", 15) == "12" else "x64"
    exe = binary(f"guestpilot-agent-{arch}.exe")
    _conn.pop(vm, None)
    _remove_legacy(vm, "win")
    out = _ps(vm, _PREPARE.format(dir=DIR, task=TASK, token=secrets.token_hex(32)), 60)
    if out != "ok":
        raise vms.VmError(f"preparing the guest failed: {out[:200]!r}")
    vms.transfer(vm, exe, EXE, upload=False)
    _ps(vm, _START.format(port=PORT, exe=EXE, task=TASK), 60)
    return _await_helper(vm, "SYSTEM")


def set_clipboard(vm: str, text: str) -> None:
    call(vm, "PUT", "/clipboard", {"text": text})


def get_clipboard(vm: str) -> str:
    r = call(vm, "GET", "/clipboard")
    return "clipboard holds password-manager content; not read" if r.get("concealed") else r["text"]


def screenshot(vm: str, hwnd: int | None = None, max_width: int | None = None) -> tuple[bytes, dict[str, str]]:
    """PNG of the whole screen or one window, plus the X-Origin-X / X-Origin-Y / X-Scale headers."""
    query = {k: v for k, v in (("hwnd", hwnd), ("max_width", max_width)) if v is not None}
    png, headers = call_with_headers(vm, "GET", "/screenshot", query=query)
    return png, {k.lower(): v for k, v in headers.items()}


def parse_native(out: str) -> str | None:
    """Layout name from the guest's 'hkl:<hex>' / 'klid:<id>' / localectl-style output."""
    if out.startswith("hkl:"):
        high = int(out[4:], 16) >> 16
        return None if high >> 12 == 0xF else keys.from_klid(f"{high:08x}")  # 0xF...: a layout variant
    if out.startswith("klid:"):
        return keys.from_klid(out[5:])
    fields = {}
    for line in out.splitlines():
        k, _, v = line.partition(":") if ":" in line else line.partition("=")
        fields[k.strip()] = v.strip().strip('"')
    layout = fields.get("X11 Layout") or fields.get("XKBLAYOUT")
    variant = fields.get("X11 Variant") or fields.get("XKBVARIANT") or ""
    return keys.from_xkb(layout.split(",")[0], variant.split(",")[0]) if layout else None


def detect(vm: str) -> tuple[str | None, str]:
    """(layout name or None if unsupported, what was read) for the guest's active layout."""
    if is_windows(vm):
        try:
            raw = "hkl:" + call(vm, "GET", "/info")["hkl"]
        except vms.VmError:
            raw = _ps(vm, _REGISTRY_LAYOUT)
    else:
        try:
            x = call(vm, "GET", "/info").get("xkb") or {}
        except vms.VmError:
            x = {}
        if x.get("layout"):  # the live X11 layout, as the helper reads it
            raw = f"XKBLAYOUT={x['layout']}\nXKBVARIANT={x.get('variant') or ''}"
        else:
            r = vms.execute(vm, ["/bin/sh", "-c", "localectl status 2>/dev/null; cat /etc/default/keyboard 2>/dev/null"], 15)
            raw = r.stdout.strip()
    return parse_native(raw), raw


def layout(vm: str, refresh: bool = False) -> tuple[str, str]:
    """(layout to type with, note on how it was chosen), cached for CACHE_SECS."""
    hit = _cache.get(vm)
    if hit and not refresh and time.monotonic() - hit[0] < CACHE_SECS:
        return hit[1], hit[2]
    name, raw = detect(vm)
    note = f"detected from {raw.splitlines()[0] if raw else 'nothing'}"
    if name is None:
        name, note = keys.DEFAULT, f"unsupported or unknown guest layout ({raw[:80]!r}), assumed {keys.DEFAULT}"
    _cache[vm] = (time.monotonic(), name, note)
    return name, note
