"""One-shot HTTP file server bound to a single IP and unguessable token path."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import os
import shutil
import sys
import threading
import time

TIMEOUT_S = 600


def serve(bind_ip: str, port: int, token: str, file_path: str, timeout_s: float = TIMEOUT_S) -> None:
    if not os.path.isfile(file_path):
        sys.exit(f"serve_once: missing file: {file_path}")
    target_path = f"/{token}"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != target_path:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            size = os.path.getsize(file_path)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with open(file_path, "rb") as f:
                shutil.copyfileobj(f, self.wfile)
            self.wfile.flush()
            self.server.served = True

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = HTTPServer((bind_ip, port), Handler)
    srv.served = False
    # Backstop in case a peer connects and stalls mid-request without completing.
    timer = threading.Timer(timeout_s, lambda: os._exit(0))
    timer.daemon = True
    timer.start()
    try:
        print(f"READY {os.getpid()} {srv.server_address[1]}", flush=True)
        deadline = time.monotonic() + timeout_s
        while not srv.served:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            srv.timeout = remaining
            srv.handle_request()
    finally:
        timer.cancel()
        srv.server_close()


def main() -> None:
    if len(sys.argv) != 5:
        sys.exit("usage: serve_once.py <bind-ip> <port> <token> <file>")
    bind_ip, port_s, token, file_path = sys.argv[1:5]
    serve(bind_ip, int(port_s), token, file_path)


if __name__ == "__main__":
    main()
