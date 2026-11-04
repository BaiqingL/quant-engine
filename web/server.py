import json
import base64
import hashlib
import os
import select
import time
import struct
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from config import AppConfig
from engines.copy_engine import CopyTradingEngine
from web.auth import LOGIN_HTML, default_auth_manager
from web.metrics import generate_prometheus_metrics
from web.ui_template import DASHBOARD_HTML
from web.websocket import GUID, frame, pop_control, ProtocolError

class DashboardHandler(BaseHTTPRequestHandler):
    MAX_LOGIN_BYTES = 8192
    protocol_version = "HTTP/1.1"
    rbufsize = 0
    STATE_PATH = "data/portfolio_state.json"
    LIVE_PATH = "/dev/shm/q5_live_l2_books.json"
    POLL_SECONDS = 0.25
    TICK_SECONDS = 1.0

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, status: int, body: bytes, content_type: str, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _get_summary(self) -> Dict[str, Any]:
        return CopyTradingEngine.read_portfolio_summary(state_path=self.STATE_PATH, config=AppConfig(), live_path=self.LIVE_PATH)

    def _stream_websocket(self):
        key = self.headers.get("Sec-WebSocket-Key", "")
        try:
            valid_key = len(base64.b64decode(key, validate=True)) == 16
        except ValueError:
            valid_key = False
        if self.headers.get("Sec-WebSocket-Version") != "13":
            self._send(426, b"WebSocket version 13 required", "text/plain", {"Sec-WebSocket-Version": "13"})
            return
        if (not valid_key or self.headers.get("Upgrade", "").lower() != "websocket"
                or "upgrade" not in [x.strip().lower() for x in self.headers.get("Connection", "").split(",")]):
            self._send(400, b"Invalid WebSocket handshake", "text/plain")
            return
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            self._send(403, b"Origin mismatch", "text/plain")
            return
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True
        buffer, previous, signature, last_tick = bytearray(), None, None, 0.0
        def stamp(path):
            try:
                stat = os.stat(path)
                return stat.st_mtime_ns, stat.st_size, stat.st_ino
            except OSError:
                return None
        try:
            while True:
                if not default_auth_manager.is_authenticated(self):
                    self.connection.sendall(frame(struct.pack("!H", 1008), 8))
                    return
                now = time.monotonic()
                current = (stamp(self.STATE_PATH), stamp(self.LIVE_PATH))
                if current != signature or now - last_tick >= self.TICK_SECONDS:
                    signature, last_tick = current, now
                    try:
                        payload = json.dumps(self._get_summary(), allow_nan=False, separators=(",", ":")).encode("utf-8")
                    except (OSError, ValueError, KeyError, TypeError):
                        payload = b'{"error":"Portfolio snapshot unavailable"}'
                    if payload != previous:
                        self.connection.sendall(frame(payload))
                        previous = payload
                ready, _, _ = select.select([self.connection], [], [], self.POLL_SECONDS)
                if not ready:
                    continue
                chunk = self.connection.recv(4096)
                if not chunk:
                    return
                buffer.extend(chunk)
                while True:
                    control = pop_control(buffer)
                    if control is None:
                        break
                    opcode, payload = control
                    if opcode == 8:
                        self.connection.sendall(frame(payload, 8))
                        return
                    if opcode == 9:
                        self.connection.sendall(frame(payload, 10))
        except ProtocolError:
            try:
                self.connection.sendall(frame(struct.pack("!H", 1002), 8))
            except OSError:
                pass
        except (OSError, TimeoutError):
            return

    def do_POST(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path in ("/sleeves/api/login", "/api/login"):
            try:
                if self.headers.get("Transfer-Encoding"):
                    raise ValueError("unsupported transfer encoding")
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0:
                    raise ValueError("negative length")
            except ValueError:
                self.close_connection = True
                self._send(400, b'{"error":"Invalid body length"}', "application/json")
                return
            if length > self.MAX_LOGIN_BYTES:
                self.close_connection = True
                self._send(413, b'{"error":"Body too large"}', "application/json")
                return
            raw_bytes = self.rfile.read(length)
            if len(raw_bytes) != length:
                self.close_connection = True
                return
            raw = raw_bytes.decode("utf-8", errors="replace") if length else "{}"
            try:
                data = json.loads(raw)
            except Exception:
                data = {k: v[0] for k, v in parse_qs(raw).items()}
            if not isinstance(data, dict):
                self._send(400, b'{"error":"Expected object"}', "application/json")
                return
            u = str(data.get("username") or "").strip()
            p = str(data.get("password") or "")
            if default_auth_manager.verify_credentials(u, p):
                tok = default_auth_manager.create_session_token(u)
                self._send(200, b'{"ok":true}', "application/json", {"Set-Cookie": default_auth_manager.build_session_cookie(tok)})
            else:
                self._send(401, b'{"ok":false}', "application/json")
            return
        if path in ("/sleeves/api/logout", "/api/logout"):
            self._send(200, b'{"ok":true}', "application/json", {"Set-Cookie": default_auth_manager.build_clear_cookie()})
            return
        self._send(404, b'{"error":"not found"}', "application/json")

    def do_GET(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path in ("/sleeves/login", "/login"):
            self._send(200, LOGIN_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return

        if not default_auth_manager.is_authenticated(self):
            if "api" in path or "metrics" in path or path in ("/ws", "/sleeves/ws"):
                self._send(401, b'{"error":"unauthorized"}', "application/json")
            else:
                self._send(200, LOGIN_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path in ("/ws", "/sleeves/ws"):
            self._stream_websocket()
            return

        if path in ("/sleeves/api/metrics", "/api/metrics", "/metrics"):
            body = generate_prometheus_metrics(self._get_summary()).encode("utf-8")
            self._send(200, body, "text/plain; version=0.0.4; charset=utf-8")
            return

        if path in ("/sleeves/api/status", "/sleeves/api/v5/status", "/api/v5/status", "/api/status"):
            try:
                body = json.dumps(self._get_summary(), allow_nan=False).encode("utf-8")
            except (OSError, ValueError, KeyError, TypeError):
                self._send(503, b'{"error":"Portfolio snapshot unavailable"}', "application/json")
                return
            self._send(200, body, "application/json; charset=utf-8")
            return

        self._send(200, DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")


def run_dashboard(host: str = "127.0.0.1", port: int = 8080) -> None:
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    print(f"[Dashboard] Listening on http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    run_dashboard()
