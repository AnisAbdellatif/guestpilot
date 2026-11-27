"""File transfer over HTTP on the VM network, driven by curl inside the guest.

The guest agent's file channel moves a few hundred KB/s; a one-shot HTTP server on the host's
address facing the VM moves hundreds of MB/s. It serves (or accepts) exactly one random path.
"""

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


def curl_argv(guest_path: str, url: str, upload: bool) -> list[str]:
    exe = "curl.exe" if is_windows_path(guest_path) else "curl"
    return [exe, "-sSf", "-T" if upload else "-o", guest_path, url]


def serve_once(bind_ip: str, local: Path, upload: bool, run_guest: Callable[[str], None]) -> None:
    """Serves `local` for download (or receives it when `upload`) at a secret URL while
    `run_guest(url)` runs the guest side; returns once that finishes."""
    token = "/" + secrets.token_urlsafe(16)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if upload or self.path != token:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Length", str(local.stat().st_size))
            self.end_headers()
            with local.open("rb") as f:
                shutil.copyfileobj(f, self.wfile)

        def do_PUT(self):
            if not upload or self.path != token:
                return self.send_error(404)
            remaining = int(self.headers.get("Content-Length", 0))
            with local.open("wb") as f:
                while remaining:
                    chunk = self.rfile.read(min(remaining, 1 << 20))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            self.send_response(201)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer((bind_ip, 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run_guest(f"http://{bind_ip}:{server.server_port}{token}")
    finally:
        server.shutdown()
        server.server_close()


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
