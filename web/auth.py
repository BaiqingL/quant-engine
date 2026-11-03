import base64
import hashlib
import hmac
import json
import os
import time
from http.cookies import SimpleCookie
from typing import Any, Dict, Optional, Tuple

COOKIE_NAME = "q5_session"
DEFAULT_CREDENTIALS_PATH = "/opt/defi-copy-trader/.dashboard_credentials"
FALLBACK_CREDENTIALS_PATH = "/opt/defi-copy-trader/.dashboard_credentials"
DEFAULT_USERNAME = os.getenv("DASHBOARD_USERNAME", "admin")
DEFAULT_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
DEFAULT_SESSION_TTL_SECONDS = 86400 * 7

# =============================================================================
# 2. MINIMAL PUBLIC LOGIN PAGE & AUTHENTICATION MANAGER
# =============================================================================
LOGIN_HTML = """<!DOCTYPE html>
<html lang="en" class="dark">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Sign In</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&display=swap" rel="stylesheet">
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    background: #09090b; color: #fafafa; font-family: 'Inter', sans-serif; padding: 20px;
  }
  .login-card {
    width: 100%; max-width: 380px; background: #0c0c0f; border: 1px solid #27272a;
    border-radius: 10px; padding: 28px;
  }
  h1 { margin: 0 0 6px 0; font-size: 18px; font-weight: 600; }
  p { margin: 0 0 20px 0; font-size: 13px; color: #a1a1aa; }
  label { display: block; font-size: 12px; font-weight: 500; margin-bottom: 6px; color: #d4d4d8; }
  input {
    width: 100%; height: 38px; padding: 0 12px; margin-bottom: 14px; border-radius: 6px;
    border: 1px solid #27272a; background: #121215; color: #fafafa; font-size: 13px;
  }
  button {
    width: 100%; height: 38px; border-radius: 6px; border: none; background: #fafafa;
    color: #09090b; font-weight: 600; font-size: 13px; cursor: pointer;
  }
  .err { display: none; color: #f43f5e; font-size: 12px; margin-bottom: 12px; }
</style>
</head>
<body>
  <form class="login-card" onsubmit="doLogin(event)">
    <h1>Sign In</h1>
    <p>Enter your credentials to access the dashboard.</p>
    <div id="err" class="err">Invalid username or password.</div>
    <label>Username</label>
    <input id="u" type="text" value="admin" required autocomplete="username"/>
    <label>Password</label>
    <input id="p" type="password" required autocomplete="current-password" autofocus/>
    <button type="submit">Continue</button>
  </form>
<script>
async function doLogin(e) {
  e.preventDefault();
  const u = document.getElementById('u').value.trim();
  const p = document.getElementById('p').value;
  for (const url of ['/sleeves/api/login', '/api/login']) {
    try {
      const r = await fetch(url, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({username: u, password: p}),
        credentials: 'same-origin'
      });
      if (r.ok) { window.location.reload(); return; }
    } catch (_) {}
  }
  document.getElementById('err').style.display = 'block';
}
</script>
</body>
</html>"""


class AuthManager:
    def __init__(self, credentials_path: str = DEFAULT_CREDENTIALS_PATH) -> None:
        self.credentials_path = credentials_path
        self.session_ttl_seconds = DEFAULT_SESSION_TTL_SECONDS
        self.username, self.password = self.load_credentials()

    @property
    def secret_key_bytes(self) -> bytes:
        material = f"duality-hmac-secret:{self.username}:{self.password}"
        return hashlib.sha256(material.encode("utf-8")).digest()

    def load_credentials(self) -> Tuple[str, str]:
        username = os.getenv("DASHBOARD_USERNAME", DEFAULT_USERNAME)
        password = os.getenv("DASHBOARD_PASSWORD", DEFAULT_PASSWORD)
        for path in (self.credentials_path, FALLBACK_CREDENTIALS_PATH):
            if path and os.path.isfile(path):
                try:
                    parsed: Dict[str, str] = {}
                    with open(path, "r", encoding="utf-8") as f:
                        for raw_line in f:
                            line = raw_line.strip()
                            if not line or line.startswith("#") or "=" not in line:
                                continue
                            k, v = line.split("=", 1)
                            parsed[k.strip().upper()] = v.strip().strip("'").strip('"')
                    username = parsed.get("USERNAME") or parsed.get("DASHBOARD_USERNAME") or username
                    password = parsed.get("PASSWORD") or parsed.get("DASHBOARD_PASSWORD") or password
                    break
                except OSError:
                    continue
        self.username, self.password = username, password
        return username, password

    def verify_credentials(self, username: str, password: str) -> bool:
        self.load_credentials()
        return hmac.compare_digest(username, self.username) and hmac.compare_digest(password, self.password)

    def create_session_token(self, username: Optional[str] = None) -> str:
        iat = int(time.time())
        payload = {"sub": username or self.username, "iat": iat, "exp": iat + self.session_ttl_seconds}
        payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
        sig_hex = hmac.new(self.secret_key_bytes, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{payload_b64}.{sig_hex}"

    def verify_session_token(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token or "." not in token:
            return None
        try:
            payload_b64, sig = token.strip().split(".", 1)
            expected = hmac.new(self.secret_key_bytes, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig.lower(), expected.lower()):
                return None
            pad = "=" * ((4 - len(payload_b64) % 4) % 4)
            payload = json.loads(base64.urlsafe_b64decode(payload_b64 + pad).decode("utf-8"))
            if int(payload.get("exp", 0)) <= int(time.time()):
                return None
            return payload
        except Exception:
            return None

    def is_authenticated(self, headers: Any) -> bool:
        if hasattr(headers, "headers"):
            headers = headers.headers
        cookie_hdr = headers.get("Cookie") or headers.get("cookie") or ""
        if cookie_hdr:
            c = SimpleCookie()
            try:
                c.load(cookie_hdr)
                if COOKIE_NAME in c and self.verify_session_token(c[COOKIE_NAME].value):
                    return True
            except Exception:
                pass
        auth_hdr = headers.get("Authorization") or headers.get("authorization") or ""
        if auth_hdr.lower().startswith("basic "):
            try:
                raw = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8")
                if ":" in raw:
                    u, p = raw.split(":", 1)
                    return self.verify_credentials(u, p)
            except Exception:
                pass
        return False

    def build_session_cookie(self, token: str) -> str:
        return f"{COOKIE_NAME}={token}; Path=/; Max-Age={self.session_ttl_seconds}; HttpOnly; SameSite=Lax"

    def build_clear_cookie(self) -> str:
        return f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"


default_auth_manager = AuthManager()
