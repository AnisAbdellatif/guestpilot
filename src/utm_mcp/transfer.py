"""File transfer over HTTP on the VM network, driven by curl inside the guest.

The guest agent's file channel moves a few hundred KB/s; a one-shot HTTP server on the host's
address facing the VM moves hundreds of MB/s. It serves (or accepts) exactly one random path.
"""

import contextlib
import http.server
import ipaddress
import secrets
import shutil
import socket
import threading
from collections.abc import Callable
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
[ "$(id -u)" = 0 ] || exec curl -sSf "$2" "$p" "$3"
case $p in /*) ;; *) echo "guest_path must be absolute" >&2; exit 64;; esac
o=0:0 c=; IFS=/; for s in ${p#/}; do c=$c/$s
  if [ -L "$c" ] && [ "$(stat -c %u "$c")" != 0 ]; then echo "refusing link: $c" >&2; exit 65; fi
  if [ -e "$c" ]; then x=$(stat -L -c %u:%g "$c"); [ "${x%%:*}" = 0 ] || o=$x; fi
done; unset IFS
[ "$o" = 0:0 ] && exec curl -sSf "$2" "$p" "$3"
exec setpriv --reuid="${o%%:*}" --regid="${o#*:}" --clear-groups curl -sSf "$2" "$p" "$3"'''


def curl_argv(guest_path: str, url: str, upload: bool) -> list[str]:
    flag = "-T" if upload else "-o"
    if is_windows_path(guest_path):
        # shortcut: SYSTEM curl.exe still follows junctions; route user-profile paths through the helper as the user
        return ["curl.exe", "-sSf", flag, guest_path, url]
    return ["/bin/sh", "-c", _POSIX, "sh", guest_path, flag, url]


def serve_once(bind_ip: str, local: Path, upload: bool, run_guest: Callable[[str], None]) -> None:
    """Serves `local` for download (or receives it when `upload`) at a secret URL while
    `run_guest(url)` runs the guest side; returns once that finishes."""
    token = "/" + secrets.token_urlsafe(16)
    lock = threading.Lock()
    claimed = False
    closing = False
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
            with lock:
                conns.add(request)
            super().process_request(request, client_address)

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
            if upload or self.path != token:
                return self.send_error(404)
            if not claim():
                return self.send_error(410)
            self.send_response(200)
            self.send_header("Content-Length", str(local.stat().st_size))
            self.end_headers()
            with local.open("rb") as f:
                shutil.copyfileobj(f, self.wfile)

        def do_PUT(self):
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
            with local.open("wb") as f:
                while remaining:
                    chunk = self.rfile.read(min(remaining, 1 << 20))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            if remaining:
                return self.send_error(400, "short body")
            self.send_response(201)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = Server((bind_ip, 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run_guest(f"http://{bind_ip}:{server.server_port}{token}")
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


def transfer(vm: str, local: Path, guest_path: str, upload: bool) -> int:
    """Copies `local` to `guest_path` (or the reverse when `upload`) through a one-shot server
    and the guest's curl; returns the file size."""
    result: list[utm.ExecResult] = []

    def guest_side(url: str) -> None:
        result.append(utm.execute(vm, curl_argv(guest_path, url, upload), 3600))

    serve_once(host_ip_facing(guest_ipv4(vm)), local, upload, guest_side)
    r = result[0]
    if r.exit_code != 0:
        raise utm.UtmError(f"guest curl failed (exit {r.exit_code}): {r.stderr.strip() or r.stdout.strip()}")
    return local.stat().st_size
