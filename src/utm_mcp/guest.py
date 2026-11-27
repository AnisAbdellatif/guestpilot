"""The in-guest helper (Windows) and the guest's keyboard layout.

vm_exec runs as SYSTEM in session 0 on Windows: no desktop, no clipboard, no keyboard layout.
`utm-helper.exe` (Rust, helper/) runs as SYSTEM *inside the logged-in user's session* (a SYSTEM
service, `--supervise`, keeps a `--session` child there) and serves HTTP on PORT; `call` is the
client. Being SYSTEM on the input desktop, it also sees elevated windows and the UAC prompt.
The token is generated at install and kept in C:\\ProgramData\\utm-mcp\\token, readable by
SYSTEM and Administrators only. Without the helper, the layout comes from the user's registry.
"""

import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import keys, transfer, utm

PORT = 47123
DIR = r"C:\ProgramData\utm-mcp"
EXE = DIR + r"\utm-helper.exe"
TASK = "utm-mcp-helper"
BIN = Path(__file__).parent / "bin"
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
Get-CimInstance Win32_Process -Filter "name='utm-helper.exe'" | Where-Object {{ $_.CommandLine -like '*--supervise*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}
Stop-Process -Name utm-helper -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500
New-Item -ItemType Directory -Force $d | Out-Null
icacls $d /reset /T /C /Q | Out-Null
icacls $d /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) {{ throw 'icacls failed' }}
Get-ChildItem $d -File | Where-Object Name -ne 'utm-helper.exe' | Remove-Item -Force
[IO.File]::WriteAllText("$d\token", '{token}')
'ok'
"""

# Runs as SYSTEM: firewall rule for the VM subnet, then a boot-time SYSTEM task that runs the supervisor, started now.
_START = r"""
$ErrorActionPreference = 'Stop'
Get-NetFirewallRule -DisplayName utm-helper -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName utm-helper -Direction Inbound -Protocol TCP -LocalPort {port} -RemoteAddress LocalSubnet -Action Allow | Out-Null
$act = New-ScheduledTaskAction -Execute '{exe}' -Argument '--supervise'
$set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$pr = New-ScheduledTaskPrincipal -UserId SYSTEM -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -Force -TaskName '{task}' -Action $act -Trigger (New-ScheduledTaskTrigger -AtStartup) -Settings $set -Principal $pr | Out-Null
Start-ScheduledTask -TaskName '{task}'
"""

_cache: dict[str, tuple[float, str, str]] = {}  # VM -> (time, layout, how it was found)
CACHE_SECS = 60  # shortcut: a layout switch in the guest shows up within a minute; vm_layout refreshes
_conn: dict[str, tuple[str, str]] = {}  # VM -> (guest IPv4, helper token)


def _ps(vm: str, script: str, timeout: float = 30) -> str:
    r = utm.execute(vm, ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], timeout)
    if r.exit_code != 0:
        raise utm.UtmError(f"guest powershell failed (exit {r.exit_code}): {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def is_windows(vm: str) -> bool:
    try:
        r = utm.execute(vm, ["cmd.exe", "/c", "ver"], 15)
        return r.exit_code == 0 and "Windows" in r.stdout
    except utm.UtmError:
        return False


class HelperError(utm.UtmError):
    """A failed helper request; `code` is the HTTP status, None when the helper couldn't be reached."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def _connect(vm: str) -> tuple[str, str]:
    r = utm.execute(vm, ["cmd.exe", "/c", "type", DIR + r"\token"], 15)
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
        url = f"http://{ip}:{PORT}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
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
            if isinstance(e.reason, TimeoutError):
                raise HelperError(f"helper did not answer within {timeout:.0f}s") from None
            if attempt:
                raise HelperError(NOT_RUNNING if isinstance(e.reason, ConnectionRefusedError) else f"cannot reach the helper at {ip}: {e.reason}") from None
        except TimeoutError:
            raise HelperError(f"helper did not answer within {timeout:.0f}s") from None
    raise HelperError(NOT_RUNNING)  # unreachable: the second attempt returns or raises


def call(vm: str, method: str, path: str, body: dict | None = None, query: dict | None = None, timeout: float = 60):
    return call_with_headers(vm, method, path, body, query, timeout)[0]


def install_helper(vm: str) -> str:
    # the guest agent may be an emulated x64 process, so the environment says AMD64 on ARM64: ask the CPU
    arch = "arm64" if _ps(vm, "(Get-CimInstance Win32_Processor).Architecture", 15) == "12" else "x64"
    exe = BIN / f"utm-helper-{arch}.exe"
    if not exe.is_file():
        raise utm.UtmError(f"{exe.name} is missing: run scripts/build_helper.sh")
    _conn.pop(vm, None)
    out = _ps(vm, _PREPARE.format(dir=DIR, task=TASK, token=secrets.token_hex(32)), 60)
    if out != "ok":
        raise utm.UtmError(f"preparing the guest failed: {out[:200]!r}")
    transfer.transfer(vm, exe, EXE, upload=False)
    _ps(vm, _START.format(port=PORT, exe=EXE, task=TASK), 60)
    deadline = time.monotonic() + 15
    while True:
        try:
            info = call(vm, "GET", "/info", timeout=3)
            return f"installed: helper {info['version']} as SYSTEM, user {info['user'] or '(none)'}, session {info['session']}"
        except utm.UtmError as e:
            if time.monotonic() > deadline:
                raise utm.UtmError(f"helper installed but did not answer on port {PORT}: {e}") from None
            time.sleep(1)


def set_clipboard(vm: str, text: str) -> None:
    call(vm, "PUT", "/clipboard", {"text": text})


def get_clipboard(vm: str) -> str:
    return call(vm, "GET", "/clipboard")["text"]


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
        except utm.UtmError:
            raw = _ps(vm, _REGISTRY_LAYOUT)
    else:
        r = utm.execute(vm, ["/bin/sh", "-c", "localectl status 2>/dev/null; cat /etc/default/keyboard 2>/dev/null"], 15)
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
