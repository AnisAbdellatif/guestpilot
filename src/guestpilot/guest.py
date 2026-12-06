"""The in-guest helper (Windows, Linux and macOS) and the guest's keyboard layout.

vm_exec runs as SYSTEM in session 0 on Windows: no desktop, no clipboard, no keyboard layout.
`guestpilot-agent.exe` (Rust, agent/) runs as SYSTEM *inside the logged-in user's session* (a SYSTEM
service, `--supervise`, keeps a `--session` child there) and serves TLS (HTTPS) on PORT; `call` is
the client, pinning the helper's self-signed certificate per VM and rotating on clones/restores.
Being SYSTEM on the input desktop, it also sees elevated windows and the UAC prompt.
The token is generated inside the guest on all three OSes (so it never appears on a command line);
on Windows it is kept in C:\\ProgramData\\guestpilot\\token, readable by SYSTEM and Administrators
only. Without the helper, the layout comes from the user's registry.
On Linux the same helper (static musl binary) runs as root from the systemd unit `guestpilot-agent`
(`--supervise` keeps a `--session` child in the graphical session); files live in /var/lib/guestpilot
(0700 root). On macOS the binary is signed on the host with hardened runtime (macsign.py) before
transfer and runs as a LaunchAgent in the user's GUI session.
"""

import contextlib
import hashlib
import http.client
import importlib.metadata
import json
import os
import socket
import ssl
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import keys, macsign, transfer, utm, vms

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
    "mac": dict(dir="$HOME/Library/Application Support/utm-mcp", label="com.utm-mcp.helper", agent="utm-helper", jobs="/private/tmp/utm-mcp-jobs"),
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

# Runs as SYSTEM: stop any old helper (supervisor first, or it respawns the child), refuse
# reparse points, reset foreign ownership, lock the folder down to SYSTEM and Administrators,
# and generate the token inside the guest (never in argv).
_PREPARE = r"""
$ErrorActionPreference = 'Stop'
$d = '{dir}'
Stop-ScheduledTask -TaskName '{task}' -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "name='guestpilot-agent.exe'" | Where-Object {{ $_.CommandLine -like '*--supervise*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}
Stop-Process -Name guestpilot-agent -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500
if (Test-Path -LiteralPath $d) {{
  $i = Get-Item -LiteralPath $d -Force
  if ($i.Attributes -band [IO.FileAttributes]::ReparsePoint) {{ throw "refusing: $d is a reparse point" }}
  $o = (Get-Acl -LiteralPath $d).GetOwner([Security.Principal.SecurityIdentifier]).Value
  if ($o -ne 'S-1-5-18' -and $o -ne 'S-1-5-32-544') {{
    cmd /c rd /s /q "$d"
    if ($LASTEXITCODE -ne 0) {{ throw 'rd failed' }}
  }}
}}
New-Item -ItemType Directory -Force $d | Out-Null
icacls $d /reset /T /C /Q | Out-Null
icacls $d /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) {{ throw 'icacls failed' }}
icacls $d /setowner '*S-1-5-18' /T /C /L /Q | Out-Null
if ($LASTEXITCODE -ne 0) {{ throw 'icacls failed' }}
Get-ChildItem $d -File | Where-Object Name -ne 'guestpilot-agent.exe' | Remove-Item -Force
$b = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
[IO.File]::WriteAllText("$d\token", (-join ($b | ForEach-Object {{ $_.ToString('x2') }})))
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

# Runs as root: stop any old helper, clear old TLS credentials, lock the folder down, make the token in the guest (never in argv).
_LINUX_PREPARE = r"""
systemctl stop {unit} 2>/dev/null; pkill -x guestpilot-agent; sleep 0.5
rm -f {dir}/cert.pem {dir}/key.pem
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

# Runs as root: admit the host's address when ufw or firewalld is active, dropping any prior host_ip rule, and remember it for uninstall.
_LINUX_FIREWALL = """
old=$(cat {dir}/host_ip 2>/dev/null)
if [ -n "$old" ] && [ "$old" != "{host}" ]; then
  old_rule="rule family=ipv4 source address=$old port port={port} protocol=tcp accept"
  command -v ufw >/dev/null && ufw delete allow from "$old" to any port {port} proto tcp >/dev/null 2>&1
  if command -v firewall-cmd >/dev/null; then
    firewall-cmd --permanent --remove-rich-rule="$old_rule" >/dev/null 2>&1; firewall-cmd --remove-rich-rule="$old_rule" >/dev/null 2>&1
  fi
fi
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

# Runs as the guest user (over SSH): stop any old helper, clear old TLS credentials / legacy guest keychain, make the token in the guest (never in argv).
_MAC_PREPARE = r"""
launchctl bootout gui/$(id -u)/{label} 2>/dev/null; pkill -x guestpilot-agent; sleep 0.5
umask 077; d="{dir}"; mkdir -p "$d" && rm -f "$d/cert.pem" "$d/key.pem" "$d/sign.keychain-db" && head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$d/token" && test -s "$d/token" && echo ok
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

# Per-OS credential rotation: stop helper, wipe token/cert/key, regenerate token in-guest, restart helper.
_ROTATE = r"""
$ErrorActionPreference = 'Stop'
$d = '{dir}'
Stop-ScheduledTask -TaskName '{task}' -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "name='guestpilot-agent.exe'" | Where-Object {{ $_.CommandLine -like '*--supervise*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}
Stop-Process -Name guestpilot-agent -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500
Remove-Item -LiteralPath "$d\token", "$d\cert.pem", "$d\key.pem" -Force -ErrorAction SilentlyContinue
$b = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
[IO.File]::WriteAllText("$d\token", (-join ($b | ForEach-Object {{ $_.ToString('x2') }})))
Start-ScheduledTask -TaskName '{task}'
'ok'
"""

_LINUX_ROTATE = r"""
systemctl stop {unit} 2>/dev/null; pkill -x guestpilot-agent; sleep 0.5
rm -f {dir}/token {dir}/cert.pem {dir}/key.pem
umask 077; head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > {dir}/token && test -s {dir}/token && systemctl start {unit} && echo ok
"""

_MAC_ROTATE = r"""
umask 077; d="{dir}"; rm -f "$d/token" "$d/cert.pem" "$d/key.pem" && head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$d/token" && test -s "$d/token" && launchctl kickstart -k gui/$(id -u)/{label} && echo ok
"""

_MAC_UNINSTALL = """
launchctl bootout gui/$(id -u)/{label} 2>/dev/null; pkill -x {agent}
rm -f "$HOME/Library/LaunchAgents/{label}.plist"; rm -rf "{dir}"
j={jobs}; [ -O "$j" ] && [ ! -L "$j" ] && rm -rf "$j"
echo ok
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
$i = Get-Item -LiteralPath '{dir}' -Force
if ($i -and ($i.Attributes -band [IO.FileAttributes]::ReparsePoint)) {{ [IO.Directory]::Delete('{dir}', $false) }} elseif ($i) {{ cmd /c rd /s /q "{dir}" }}
if (Test-Path '{dir}') {{ 'dir still there' }} elseif (Get-ScheduledTask -TaskName '{task}') {{ 'task still there' }} elseif (Get-NetFirewallRule -DisplayName guestpilot-agent) {{ 'firewall rule still there' }} else {{ 'ok' }}
"""

_cache: dict[str, tuple[float, str, str]] = {}  # VM -> (time, layout, how it was found)
CACHE_SECS = 60  # shortcut: a layout switch in the guest shows up within a minute; vm_layout refreshes
_conn: dict[str, tuple[str, str, str]] = {}  # VM -> (guest IPv4, helper token, cert fingerprint)
_pins_lock = threading.Lock()
_TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
_TLS.check_hostname = False
_TLS.verify_mode = ssl.CERT_NONE  # trust comes from the pinned fingerprint read over the guest agent
_TLS.minimum_version = ssl.TLSVersion.TLSv1_2
MAX_REPLY = 64 << 20  # above the largest legitimate screenshot PNG


_ep: dict[str, tuple[str, str, int]] = {}  # VM -> (guest IPv4, host, port) to connect to; a libvirt VM's tunnel lookup is not repeated per call


def forget(vm_id: str) -> None:
    _conn.pop(vm_id, None)
    _ep.pop(vm_id, None)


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


def _pins_path() -> Path:
    return utm.state_dir() / "helper-pins.json"


def _load_pins() -> dict[str, str]:
    try:
        data = json.loads(_pins_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def _save_pins(pins: dict[str, str]) -> None:
    path = _pins_path()
    tmp = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix="helper-pins.", suffix=".tmp", delete=False, encoding="utf-8")
    try:
        os.chmod(tmp.name, 0o600)
        json.dump(pins, tmp, indent=2)
        tmp.write("\n")
        tmp.close()
        os.replace(tmp.name, path)
    except BaseException:
        tmp.close()
        Path(tmp.name).unlink(missing_ok=True)
        raise


def _lock_file(f, block: bool = True) -> None:
    """Exclusive lock held until f closes: flock on POSIX, one msvcrt byte on Windows. block=False raises
    BlockingIOError when another holder has it. (Windows' blocking mode retries ~10 s, then raises OSError.)"""
    try:
        import fcntl
    except ImportError:  # Windows
        import msvcrt

        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK if block else msvcrt.LK_NBLCK, 1)
        except PermissionError as e:  # EACCES: held elsewhere
            raise BlockingIOError(*e.args) from e
    else:
        fcntl.flock(f, fcntl.LOCK_EX | (0 if block else fcntl.LOCK_NB))


@contextlib.contextmanager
def _pin_writer():
    with _pins_lock:
        # Lock a stable sibling: atomic replacement changes the JSON file's inode.
        fd = os.open(_pins_path().with_suffix(".lock"), os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as lock:
            _lock_file(lock)
            yield


def _set_pin(uuid: str, fp: str) -> None:
    with _pin_writer():
        pins = _load_pins()
        pins[uuid] = fp
        _save_pins(pins)


def _drop_pin(uuid: str) -> None:
    with _pin_writer():
        pins = _load_pins()
        if pins.pop(uuid, None) is not None:
            _save_pins(pins)


def _secret_argv(vm: str) -> tuple[list[str], list[str]]:
    if is_mac(vm):
        return ["sh", "-c", f'cat "{MAC_DIR}/token"'], ["sh", "-c", f'cat "{MAC_DIR}/cert.pem"']
    if is_windows(vm):
        return ["cmd.exe", "/c", "type", DIR + r"\token"], ["cmd.exe", "/c", "type", DIR + r"\cert.pem"]
    return ["cat", f"{LINUX_DIR}/token"], ["cat", f"{LINUX_DIR}/cert.pem"]


def _read_secrets(vm: str) -> tuple[str, str]:
    """Read the helper bearer token and TLS certificate SHA-256 fingerprint via the guest agent / SSH."""
    token_argv, cert_argv = _secret_argv(vm)
    r = vms.execute(vm, token_argv, 15)
    if r.exit_code != 0 or not r.stdout.strip():
        raise HelperError("helper not installed: call vm_helper_install")
    rc = vms.execute(vm, cert_argv, 15)
    if rc.exit_code != 0 or not rc.stdout.strip():
        raise HelperError("helper has no TLS certificate yet (old helper or still starting): call vm_helper_install")
    try:
        der = ssl.PEM_cert_to_DER_cert(rc.stdout.strip())
    except ValueError:
        der = b""
    if not der:
        raise HelperError("helper has no TLS certificate yet (old helper or still starting): call vm_helper_install")
    return r.stdout.strip(), hashlib.sha256(der).hexdigest()


def _await_secrets(vm: str, timeout: float, timeout_msg: str, old_fp: str | None = None) -> tuple[str, str]:
    deadline = time.monotonic() + timeout
    while True:
        try:
            token, fp = _read_secrets(vm)
            if fp != old_fp:
                return token, fp
        except HelperError as e:
            last = str(e)
        else:
            last = "TLS certificate did not change"
        if time.monotonic() >= deadline:
            raise HelperError(timeout_msg.format(err=last))
        time.sleep(0.5)


def _rotate(vm: str) -> None:
    """Rotate helper token + TLS keypair inside the guest and wait for the new certificate."""
    try:
        _, old_fp = _read_secrets(vm)
    except HelperError:
        old_fp = None
    if is_mac(vm):
        _sh(vm, _MAC_ROTATE.format(dir=MAC_DIR, label=MAC_LABEL), "rotating the helper's credentials")
    elif is_windows(vm):
        out = _ps(vm, _ROTATE.format(dir=DIR, task=TASK), 60)
        if out != "ok":
            raise vms.VmError(f"rotating the helper's credentials failed: {out[:200]!r}")
    else:
        _sh(vm, _LINUX_ROTATE.format(dir=LINUX_DIR, unit=UNIT), "rotating the helper's credentials")
    _await_secrets(vm, 20, "rotating the helper's credentials timed out: call vm_helper_install", old_fp)


def _pin_installed(vm: str) -> None:
    _, fp = _await_secrets(vm, 15, "helper installed but did not create a TLS certificate: {err}")
    _set_pin(vms.find(vm).id, fp)


def _connect(vm: str) -> tuple[str, str, str]:
    uuid = vms.find(vm).id
    token, fp = _read_secrets(vm)
    with _pins_lock:
        pins = _load_pins()
        pinned = pins.get(uuid) == fp and not any(k != uuid and v == fp for k, v in pins.items())
    if not pinned:
        _rotate(vm)
        token, fp = _read_secrets(vm)
        _set_pin(uuid, fp)
    return transfer.guest_ipv4(vm), token, fp


def _error(status: int, reason: str, body: bytes) -> HelperError:
    try:
        parsed = json.loads(body)
        extra = {k: v for k, v in parsed.items() if k != "error"}
        detail = f"{parsed.get('error', parsed)}" + (f" {json.dumps(extra)}" if extra else "")
    except (ValueError, AttributeError):
        detail = reason
    return HelperError(f"helper {status}: {detail[:2000]}", status)


def call_with_headers(
    vm: str, method: str, path: str, body: dict | None = None, query: dict | None = None, timeout: float = 60
) -> tuple[dict | bytes, dict[str, str]]:
    """One helper request with total deadline, 64 MiB reply cap, no redirects and no proxy; retries once on 401, pin mismatch or connection error (GET/PUT or before sending)."""
    path_q = path + (f"?{urllib.parse.urlencode(query)}" if query else "")
    data = None if body is None else json.dumps(body).encode()
    for attempt in (0, 1):
        if vm not in _conn:
            _conn[vm] = _connect(vm)
        ip, token, fp = _conn[vm]
        if vm not in _ep or _ep[vm][0] != ip:
            _ep[vm] = (ip, *vms.endpoint(vm, ip, PORT))
        _, host, port = _ep[vm]
        headers = {"Authorization": f"Bearer {token}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        t0 = time.monotonic()
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_TLS)
        expired, done, stop, r = threading.Event(), threading.Event(), None, None
        sent = False
        try:
            conn.connect()
            der = conn.sock.getpeercert(binary_form=True)
            if not der or hashlib.sha256(der).hexdigest() != fp:
                _conn.pop(vm, None)
                if attempt:
                    raise HelperError(
                        f"the service on {ip}:{PORT} is not this VM's helper "
                        "(TLS certificate does not match the one in the guest): "
                        "something else holds the port; vm_helper_install restarts the helper"
                    )
                continue
            sock = conn.sock  # own reference: getresponse() clears conn.sock on Connection: close / HTTP/1.0

            def _expire():
                if done.is_set():
                    return
                expired.set()
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

            stop = threading.Timer(max(0.0, timeout - (time.monotonic() - t0)), _expire)
            stop.start()
            sent = True
            conn.request(method, path_q, data, headers)
            r = conn.getresponse()
            if r.status == 401 and not attempt:
                _conn.pop(vm, None)
                continue
            if r.status >= 300 or r.status < 200:
                err_body = r.read(65536)
                if expired.is_set():
                    _conn.pop(vm, None)
                    raise HelperError(f"helper did not answer within {timeout:.0f}s")
                raise _error(r.status, r.reason, err_body)
            try:
                cl = int(r.getheader("Content-Length") or 0)
            except ValueError:
                cl = 0
            if cl > MAX_REPLY:
                raise HelperError("helper reply too large")
            raw = r.read(MAX_REPLY + 1)
            if len(raw) > MAX_REPLY:
                raise HelperError("helper reply too large")
            if expired.is_set() or (r.length or 0) > 0:  # read(amt) returns a short body silently
                if expired.is_set():
                    _conn.pop(vm, None)
                raise HelperError(f"helper did not answer within {timeout:.0f}s")
            if r.msg.get_content_type() == "application/json":
                try:
                    out = json.loads(raw)
                except ValueError as e:
                    raise HelperError(f"helper returned invalid JSON: {e}") from None
            else:
                out = raw
            return out, dict(r.getheaders())
        except http.client.HTTPException as e:
            if expired.is_set():
                _conn.pop(vm, None)
                raise HelperError(f"helper did not answer within {timeout:.0f}s") from None
            raise HelperError(f"helper reply cut off: {type(e).__name__}") from None
        except OSError as e:
            _conn.pop(vm, None)
            _ep.pop(vm, None)  # a dead ssh forward is reopened by vms.endpoint on the retry
            if expired.is_set() or isinstance(e, TimeoutError):
                raise HelperError(f"helper did not answer within {timeout:.0f}s") from None
            if attempt or (sent and method not in ("GET", "PUT")):
                raise HelperError(NOT_RUNNING if isinstance(e, ConnectionRefusedError) else f"cannot reach the helper at {ip}: {e}") from None
        finally:
            done.set()
            if stop:
                stop.cancel()
            if r is not None:
                r.close()
            conn.close()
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


def _verify_binary(vm: str, exe: Path, guest_path: str, kind: str) -> None:
    """Confirm the transferred helper binary's SHA-256 in the guest before starting it."""
    expected = hashlib.sha256(exe.read_bytes()).hexdigest()
    got = ""
    try:
        if kind == "windows":
            q = guest_path.replace("'", "''")
            got = _ps(vm, f"(Get-FileHash -Algorithm SHA256 -LiteralPath '{q}').Hash", 60).lower()
        elif kind in ("linux", "macos"):
            cmd = ["sha256sum", guest_path] if kind == "linux" else ["shasum", "-a", "256", guest_path]
            r = vms.execute(vm, cmd, 60)
            if r.exit_code == 0 and r.stdout.split():
                got = r.stdout.split()[0].lower()
        else:
            raise ValueError(f"unknown guest kind: {kind!r}")
    except vms.VmError:
        got = ""
    if got == expected:
        return
    try:
        if kind == "windows":
            q = guest_path.replace("'", "''")
            _ps(vm, f"Remove-Item -LiteralPath '{q}' -Force -ErrorAction SilentlyContinue", 30)
        else:
            vms.execute(vm, ["rm", "-f", guest_path], 30)
    except vms.VmError:
        pass
    raise vms.VmError("helper binary changed in transit (SHA-256 mismatch); not starting it")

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
    _uninstall(vm, os_, {"win": dict(dir=DIR, task=TASK, agent=AGENT), "linux": dict(dir=LINUX_DIR, unit=UNIT, agent=AGENT, port=PORT), "mac": dict(dir=MAC_DIR, label=MAC_LABEL, agent=AGENT, jobs="/private/tmp/guestpilot-jobs")}[os_])
    uuid = vms.find(vm).id
    for k in (vm, uuid):  # _conn is keyed by whatever name or id the caller used
        _conn.pop(k, None)
    _drop_pin(uuid)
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
    guest_path = LINUX_DIR + "/guestpilot-agent"
    vms.transfer(vm, exe, guest_path, upload=False)
    _verify_binary(vm, exe, guest_path, "linux")
    _sh(vm, _LINUX_START.format(dir=LINUX_DIR, unit=UNIT), "starting the helper")
    host = vms.peer_ip(vm, transfer.guest_ipv4(vm))
    _sh(vm, _LINUX_FIREWALL.format(dir=LINUX_DIR, host=host, port=PORT), "opening the firewall")
    _pin_installed(vm)
    return _await_helper(vm, "root")


def _install_macos(vm: str) -> str:
    arch = {"arm64": "arm64", "x86_64": "x64"}.get(vms.execute(vm, ["uname", "-m"], 15).stdout.strip())
    if arch is None:
        raise vms.VmError("unsupported guest architecture: arm64 or x86_64 only")
    src = binary(f"guestpilot-agent-macos-{arch}")
    exe = macsign.signed_copy(src)
    try:
        _conn.pop(vm, None)
        _remove_legacy(vm, "mac")
        _sh(vm, _MAC_PREPARE.format(dir=MAC_DIR, label=MAC_LABEL), "preparing the guest")
        home = vms.execute(vm, ["sh", "-c", 'printf %s "$HOME"'], 15).stdout.strip()
        guest_path = home + "/Library/Application Support/guestpilot/guestpilot-agent"
        vms.transfer(vm, exe, guest_path, upload=False)
        _verify_binary(vm, exe, guest_path, "macos")
    finally:
        if exe != src:
            exe.unlink(missing_ok=True)
    _sh(vm, _MAC_START.format(dir=MAC_DIR, label=MAC_LABEL), "starting the helper")
    _pin_installed(vm)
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
    out = _ps(vm, _PREPARE.format(dir=DIR, task=TASK), 60)
    if out != "ok":
        raise vms.VmError(f"preparing the guest failed: {out[:200]!r}")
    vms.transfer(vm, exe, EXE, upload=False)
    _verify_binary(vm, exe, EXE, "windows")
    _ps(vm, _START.format(port=PORT, exe=EXE, task=TASK), 60)
    _pin_installed(vm)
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
