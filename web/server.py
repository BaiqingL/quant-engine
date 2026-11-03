import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from config import AppConfig
from engines.copy_engine import CopyTradingEngine
from web.auth import LOGIN_HTML, default_auth_manager
from web.metrics import generate_prometheus_metrics
from web.ui_template import DASHBOARD_HTML

class DashboardHandler(BaseHTTPRequestHandler):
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
        self.wfile.write(body)

    def _get_summary(self) -> Dict[str, Any]:
        engine = CopyTradingEngine(state_path="data/portfolio_state.json", config=AppConfig())
        return engine.get_portfolio_summary()

    def do_POST(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path in ("/sleeves/api/login", "/api/login"):
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
            try:
                data = json.loads(raw)
            except Exception:
                data = {k: v[0] for k, v in parse_qs(raw).items()}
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
            if "api" in path or "metrics" in path:
                self._send(401, b'{"error":"unauthorized"}', "application/json")
            else:
                self._send(200, LOGIN_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path in ("/sleeves/api/metrics", "/api/metrics", "/metrics"):
            body = generate_prometheus_metrics(self._get_summary()).encode("utf-8")
            self._send(200, body, "text/plain; version=0.0.4; charset=utf-8")
            return

        if path in ("/sleeves/api/status", "/sleeves/api/v5/status", "/api/v5/status", "/api/status"):
            body = json.dumps(self._get_summary()).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
            return

        self._send(200, DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")


def run_dashboard(host: str = "127.0.0.1", port: int = 8080) -> None:
    server = HTTPServer((host, port), DashboardHandler)
    print(f"[Dashboard] Listening on http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    run_dashboard()
