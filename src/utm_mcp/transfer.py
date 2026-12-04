"""File transfer over HTTP on the VM network, driven by curl inside the guest.

The guest agent's file channel moves a few hundred KB/s; a one-shot HTTP server on the host's
address facing the VM moves hundreds of MB/s. It serves (or accepts) exactly one random path.
"""

import contextlib
import http.server
import ipaddress
import os
import secrets
import shutil
import socket
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import utm


def host_ip_facing(guest_ip: str) -> str:
    """The host's own address on the route to the guest (e.g. 192.168.64.1 for UTM shared networking)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((guest_ip, 9))  # UDP connect sends nothing; it only picks the route
        return s.getsockname()[0]


def guest_ipv4(vm: str) -> str:
    """The guest's first IPv4 address (asks the guest agent)."""
    ip = next((ip for ip in utm.ips(vm) if ipaddress.ip_address(ip).version == 4), None)
    if ip is None:
        raise utm.UtmError("the guest reports no IPv4 address")
    return ip


def is_windows_path(path: str) -> bool:
    return len(path) > 2 and path[1] == ":" and path[2] in "\\/"


# Root-run curl must carry no more authority than whoever controls the path: refuse links a
# non-root user planted and write as the owner of the last non-root component (GNU stat, setpriv).
_POSIX = r'''set -f; p=$1
[ "$(id -u)" = 0 ] || exec curl -sSf -K - "$2" "$p"
case $p in /*) ;; *) echo "guest_path must be absolute" >&2; exit 64;; esac
o=0:0 c=; IFS=/; for s in ${p#/}; do c=$c/$s
  if [ -L "$c" ] && [ "$(stat -c %u "$c")" != 0 ]; then echo "refusing link: $c" >&2; exit 65; fi
  if [ -e "$c" ]; then x=$(stat -L -c %u:%g "$c"); [ "${x%%:*}" = 0 ] || o=$x; fi
done; unset IFS
[ "$o" = 0:0 ] && exec curl -sSf -K - "$2" "$p"
exec setpriv --reuid="${o%%:*}" --regid="${o#*:}" --clear-groups curl -sSf -K - "$2" "$p"'''


def curl_argv(guest_path: str, upload: bool) -> list[str]:
    flag = "-T" if upload else "-o"
    if is_windows_path(guest_path):
        # shortcut: SYSTEM curl.exe still follows junctions; route user-profile paths through the helper as the user
        return ["curl.exe", "-sSf", "-K", "-", flag, guest_path]
    return ["/bin/sh", "-c", _POSIX, "sh", guest_path, flag]


@dataclass
class ServeResult:
    claimed: bool
    complete: bool
    part: Path | None = None

    def __bool__(self) -> bool:
        return self.claimed and self.complete


_INTERCEPTED = "transfer intercepted: something else in the guest used the one-shot URL first; nothing was kept"


def serve_once(bind_ip: str, local: Path, upload: bool, run_guest: Callable[[str], None]) -> ServeResult:
    """Serves `local` for download (or receives it into a sibling temp file when `upload`) at a
    secret URL while `run_guest(url)` runs the guest side; returns once that finishes."""
    token = "/" + secrets.token_urlsafe(16)
    lock = threading.Lock()
    cond = threading.Condition(lock)
    claimed = False
    complete = False
    part: Path | None = None
    closing = False
    active = 0
    conns: set[socket.socket] = set()

    def claim() -> bool:
        nonlocal claimed
        with lock:
            if claimed:
                return False
            claimed = True
            return True

    class Server(http.server.ThreadingHTTPServer):
        def process_request(self, request, client_address):
            nonlocal active
            with lock:
                conns.add(request)
                active += 1
            try:
                super().process_request(request, client_address)
            except Exception:
                with cond:
                    conns.discard(request)
                    active -= 1
                    if active == 0:
                        cond.notify_all()
                raise

        def process_request_thread(self, request, client_address):
            nonlocal active
            try:
                super().process_request_thread(request, client_address)
            finally:
                with cond:
                    active -= 1
                    if active == 0:
                        cond.notify_all()

        def shutdown_request(self, request):
            with lock:
                conns.discard(request)
            super().shutdown_request(request)

        def handle_error(self, request, client_address):
            if not closing:
                super().handle_error(request, client_address)

    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = 30  # drop idle peers

        def do_GET(self):
            nonlocal complete
            if upload or self.path != token:
                return self.send_error(404)
            if not claim():
                return self.send_error(410)
            self.send_response(200)
            self.send_header("Content-Length", str(local.stat().st_size))
            self.end_headers()
            with local.open("rb") as f:
                shutil.copyfileobj(f, self.wfile)
            with lock:
                complete = True

        def do_PUT(self):
            nonlocal complete, part
            if not upload or self.path != token:
                return self.send_error(404)
            if not claim():
                return self.send_error(410)
            vals = self.headers.get_all("Content-Length") or []
            if not vals:
                return self.send_error(411)
            if len(vals) > 1 or not (vals[0].isascii() and vals[0].isdigit()):
                return self.send_error(400)
            remaining = int(vals[0])
            fd, tmp_name = tempfile.mkstemp(dir=local.parent, prefix=f".{local.name}.", suffix=".part")
            part_path = Path(tmp_name)
            ok = False
            try:
                with os.fdopen(fd, "wb") as f:
                    while remaining:
                        chunk = self.rfile.read(min(remaining, 1 << 20))
                        if not chunk:
                            break
                        f.write(chunk)
                        remaining -= len(chunk)
                if remaining:
                    return self.send_error(400, "short body")
                with lock:
                    complete = True
                    part = part_path
                ok = True
            finally:
                if not ok:
                    part_path.unlink(missing_ok=True)
            self.send_response(201)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = Server((bind_ip, 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    raised = False
    try:
        run_guest(f"http://{bind_ip}:{server.server_port}{token}")
    except BaseException:
        raised = True
        raise
    finally:
        closing = True
        server.shutdown()
        server.server_close()
        with lock:
            open_conns = list(conns)
        for c in open_conns:  # no handler outlives the tool call
            with contextlib.suppress(OSError):
                c.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                c.close()
        with cond:
            cond.wait_for(lambda: active == 0, timeout=2.0)
        if raised and part is not None:
            part.unlink(missing_ok=True)
            part = None
    return ServeResult(claimed, complete, part)


def transfer(vm: str, local: Path, guest_path: str, upload: bool) -> int:
    """Copies `local` to `guest_path` (or the reverse when `upload`) through a one-shot server
    and the guest's curl; returns the file size."""
    result: list[utm.ExecResult] = []

    def guest_side(url: str) -> None:
        result.append(utm.execute(vm, curl_argv(guest_path, upload), 3600, input=f'url = "{url}"\n'))

    res = serve_once(host_ip_facing(guest_ipv4(vm)), local, upload, guest_side)
    try:
        r = result[0]
        if r.exit_code != 0:
            if res.claimed and "410" in r.stderr:  # our claim went to someone else: curl got 410 Gone
                raise utm.UtmError(_INTERCEPTED)
            raise utm.UtmError(f"guest curl failed (exit {r.exit_code}): {r.stderr.strip() or r.stdout.strip()}")
        if upload:
            if not (res.complete and res.part is not None):
                raise utm.UtmError("upload did not complete")
            os.replace(res.part, local)
        return local.stat().st_size
    finally:
        if res.part is not None:
            res.part.unlink(missing_ok=True)
