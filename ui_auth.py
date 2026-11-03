import base64
import hashlib
import hmac
import json
import os
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, Union
from urllib.parse import parse_qs, urlparse

COOKIE_NAME = "q5_session"
DEFAULT_CREDENTIALS_PATH = "/opt/defi-copy-trader/.dashboard_credentials"
FALLBACK_CREDENTIALS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".dashboard_credentials"
)
DEFAULT_USERNAME = os.getenv("DASHBOARD_USERNAME", "admin")
DEFAULT_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
DEFAULT_SESSION_TTL_SECONDS = 86400 * 7  # 7 days


LOGIN_HTML = """<!DOCTYPE html>
<html lang="en" class="dark">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Sign In</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<style>
  :root {
    --background: #09090b;
    --foreground: #fafafa;
    --card: #09090b;
    --card-foreground: #fafafa;
    --muted: #18181b;
    --muted-foreground: #a1a1aa;
    --border: #27272a;
    --input: #27272a;
    --ring: #a1a1aa;
    --primary: #fafafa;
    --primary-foreground: #09090b;
    --destructive: #7f1d1d;
    --destructive-border: rgba(244, 63, 94, 0.45);
    --destructive-bg: rgba(127, 29, 29, 0.25);
    --destructive-fg: #fda4af;
    --emerald: #10b981;
    --emerald-bg: rgba(16, 185, 129, 0.10);
    --emerald-border: rgba(16, 185, 129, 0.28);
    --radius: 0.75rem;
  }

  * {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
  }

  html, body {
    height: 100%;
    background-color: #09090b;
    color: var(--foreground);
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
  }

  .mono {
    font-family: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace;
    font-feature-settings: "tnum" on, "lnum" on;
  }

  /* Subtle dot/grid backdrop with radial gradient mask */
  .auth-viewport {
    position: relative;
    min-height: 100vh;
    width: 100%;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    padding: 24px 16px;
    background-color: #09090b;
    overflow: hidden;
  }

  .auth-backdrop-grid {
    position: absolute;
    inset: 0;
    pointer-events: none;
    background-image:
      radial-gradient(rgba(255, 255, 255, 0.10) 1px, transparent 1px),
      linear-gradient(to right, rgba(39, 39, 42, 0.32) 1px, transparent 1px),
      linear-gradient(to bottom, rgba(39, 39, 42, 0.32) 1px, transparent 1px);
    background-size: 24px 24px, 48px 48px, 48px 48px;
    mask-image: radial-gradient(ellipse 70% 65% at 50% 45%, #000 25%, transparent 100%);
    -webkit-mask-image: radial-gradient(ellipse 70% 65% at 50% 45%, #000 25%, transparent 100%);
  }

  .auth-backdrop-glow {
    position: absolute;
    width: 560px;
    height: 320px;
    top: 50%;
    left: 50%;
    transform: translate(-50%, -58%);
    background: radial-gradient(circle, rgba(250, 250, 250, 0.045) 0%, rgba(16, 185, 129, 0.03) 40%, transparent 72%);
    filter: blur(24px);
    pointer-events: none;
  }

  /* Authentic shadcn/ui Zinc-950 Card */
  .auth-card {
    position: relative;
    z-index: 10;
    width: 100%;
    max-width: 430px;
    background-color: #09090b;
    border: 1px solid #27272a;
    border-radius: var(--radius);
    box-shadow: 0 10px 30px -10px rgba(0,0,0,0.7);
    padding: 28px;
  }

  /* System status pill at top of card */
  .status-pill-wrap {
    display: flex;
    justify-content: center;
    margin-bottom: 22px;
  }

  .status-pill {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 5px 12px;
    border-radius: 9999px;
    background: rgba(24, 24, 27, 0.85);
    border: 1px solid #27272a;
    font-size: 11px;
    font-weight: 500;
    color: #d4d4d8;
    letter-spacing: -0.01em;
    white-space: nowrap;
  }

  .pulse-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--emerald);
    box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.7);
    animation: pulse 2s infinite;
    flex-shrink: 0;
  }

  @keyframes pulse {
    0% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.65); }
    70% { box-shadow: 0 0 0 6px rgba(16, 185, 129, 0); }
    100% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }
  }

  /* Emblem & Header */
  .emblem-row {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 10px;
    margin-bottom: 16px;
  }

  .emblem-box {
    width: 36px;
    height: 36px;
    border-radius: 8px;
    background: #fafafa;
    color: #09090b;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-weight: 700;
    font-size: 15px;
    letter-spacing: -0.04em;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.5);
  }

  .emblem-text {
    font-size: 15px;
    font-weight: 600;
    color: #fafafa;
    letter-spacing: -0.02em;
  }

  .emblem-badge {
    font-size: 11px;
    font-weight: 500;
    padding: 2px 7px;
    border-radius: 5px;
    background: var(--emerald-bg);
    color: #34d399;
    border: 1px solid var(--emerald-border);
  }

  .card-header {
    text-align: center;
    margin-bottom: 22px;
  }

  .card-title {
    font-size: 22px;
    font-weight: 600;
    color: #fafafa;
    letter-spacing: -0.025em;
    line-height: 1.25;
    margin-bottom: 6px;
  }

  .card-subtitle {
    font-size: 13.5px;
    color: #a1a1aa;
    line-height: 1.45;
  }

  /* shadcn Destructive Alert Banner */
  .alert-destructive {
    display: none;
    align-items: flex-start;
    gap: 10px;
    width: 100%;
    border-radius: calc(var(--radius) - 4px);
    border: 1px solid var(--destructive-border);
    background: var(--destructive-bg);
    color: var(--destructive-fg);
    padding: 11px 13px;
    font-size: 13px;
    line-height: 1.4;
    margin-bottom: 18px;
  }

  .alert-destructive.visible {
    display: flex;
  }

  .alert-destructive svg {
    flex-shrink: 0;
    margin-top: 1px;
    color: #fb7185;
  }

  .alert-title {
    font-weight: 600;
    color: #fecdd3;
    margin-bottom: 2px;
  }

  /* shadcn Form Controls */
  .form-group {
    margin-bottom: 16px;
  }

  .shadcn-label {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 13px;
    font-weight: 500;
    color: #fafafa;
    margin-bottom: 7px;
    line-height: 1;
  }

  .input-wrapper {
    position: relative;
    display: flex;
    align-items: center;
  }

  .shadcn-input {
    width: 100%;
    height: 38px;
    padding: 0 12px;
    border-radius: calc(var(--radius) - 4px);
    border: 1px solid #27272a;
    background-color: #09090b;
    color: #fafafa;
    font-size: 13.5px;
    font-family: inherit;
    transition: border-color 0.15s ease, box-shadow 0.15s ease;
    outline: none;
  }

  .shadcn-input.has-toggle {
    padding-right: 40px;
  }

  .shadcn-input::placeholder {
    color: #71717a;
  }

  .shadcn-input:focus,
  .shadcn-input:focus-visible,
  .focus-visible\\:ring-2:focus-visible {
    border-color: #a1a1aa;
    box-shadow: 0 0 0 2px rgba(161, 161, 170, 0.35);
  }

  .ring-zinc-400:focus-visible {
    --tw-ring-color: #a1a1aa;
  }

  .pw-toggle-btn {
    position: absolute;
    right: 6px;
    top: 50%;
    transform: translateY(-50%);
    width: 28px;
    height: 28px;
    border-radius: 5px;
    border: none;
    background: transparent;
    color: #a1a1aa;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    transition: color 0.15s ease, background-color 0.15s ease;
  }

  .pw-toggle-btn:hover {
    color: #fafafa;
    background-color: #18181b;
  }

  .pw-toggle-btn:focus-visible {
    outline: none;
    box-shadow: 0 0 0 2px rgba(161, 161, 170, 0.4);
  }

  /* shadcn Primary Button (bg-zinc-50 text-zinc-950 hover:bg-zinc-200) */
  .bg-zinc-50 { background-color: #fafafa; }
  .text-zinc-950 { color: #09090b; }
  .hover\\:bg-zinc-200:hover { background-color: #e4e4e7; }

  .shadcn-btn-primary {
    width: 100%;
    height: 39px;
    margin-top: 6px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    border-radius: calc(var(--radius) - 4px);
    border: 1px solid transparent;
    background-color: #fafafa;
    color: #09090b;
    font-size: 13.5px;
    font-weight: 500;
    font-family: inherit;
    cursor: pointer;
    transition: background-color 0.15s ease, opacity 0.15s ease;
  }

  .shadcn-btn-primary:hover:not(:disabled) {
    background-color: #e4e4e7;
  }

  .shadcn-btn-primary:focus-visible {
    outline: none;
    box-shadow: 0 0 0 2px #09090b, 0 0 0 4px #a1a1aa;
  }

  .shadcn-btn-primary:disabled {
    opacity: 0.65;
    cursor: not-allowed;
  }

  .spinner {
    display: none;
    width: 15px;
    height: 15px;
    border: 2px solid rgba(9, 9, 11, 0.25);
    border-top-color: #09090b;
    border-radius: 50%;
    animation: spin 0.65s linear infinite;
  }

  .shadcn-btn-primary.loading .spinner {
    display: inline-block;
  }

  @keyframes spin {
    to { transform: rotate(360deg); }
  }

  .card-footer-meta {
    margin-top: 20px;
    padding-top: 16px;
    border-top: 1px solid #1f1f23;
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 11.5px;
    color: #71717a;
  }

  .footer-lock {
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }
</style>
</head>
<body>
  <div class="auth-viewport">
    <div class="auth-backdrop-grid"></div>
    <div class="auth-backdrop-glow"></div>

    <main class="auth-card" role="main">
      <!-- Card Title & Subtitle -->
      <div class="card-header">
        <h1 class="card-title">Sign In</h1>
        <p class="card-subtitle">Enter your credentials to continue</p>
      </div>

      <!-- shadcn Destructive Alert Banner -->
      <div id="login-alert" class="alert-destructive" role="alert" aria-live="assertive">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="12" cy="12" r="10"></circle>
          <line x1="12" y1="8" x2="12" y2="12"></line>
          <line x1="12" y1="16" x2="12.01" y2="16"></line>
        </svg>
        <div>
          <div class="alert-title">Authentication Failed</div>
          <div id="login-alert-msg">Invalid credentials</div>
        </div>
      </div>

      <!-- Login Form -->
      <form id="login-form" novalidate>
        <div class="form-group">
          <label for="username" class="shadcn-label">Username</label>
          <div class="input-wrapper">
            <input
              id="username"
              name="username"
              type="text"
              autocomplete="username"
              required
              autofocus
              class="shadcn-input focus-visible:ring-2 ring-zinc-400"
              placeholder="Username"
            />
          </div>
        </div>

        <div class="form-group">
          <label for="password" class="shadcn-label">
            <span>Password</span>
          </label>
          <div class="input-wrapper">
            <input
              id="password"
              name="password"
              type="password"
              autocomplete="current-password"
              required
              class="shadcn-input has-toggle focus-visible:ring-2 ring-zinc-400"
              placeholder="Password"
            />
            <button
              type="button"
              id="toggle-password"
              class="pw-toggle-btn"
              aria-label="Toggle password visibility"
              title="Show / Hide Password"
            >
              <!-- Eye Icon -->
              <svg id="eye-open-icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"></path>
                <circle cx="12" cy="12" r="3"></circle>
              </svg>
              <!-- Eye Off Icon -->
              <svg id="eye-closed-icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="display:none;">
                <path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"></path>
                <path d="M10.73 5.08A10.43 10.43 0 0 1 12 5c7 0 10 7 10 7a13.16 13.16 0 0 1-1.67 2.68"></path>
                <path d="M6.61 6.61A13.526 13.526 0 0 0 2 12s3 7 10 7a9.74 9.74 0 0 0 5.39-1.61"></path>
                <line x1="2" y1="2" x2="22" y2="22"></line>
              </svg>
            </button>
          </div>
        </div>

        <button
          type="submit"
          id="submit-btn"
          class="shadcn-btn-primary bg-zinc-50 text-zinc-950 hover:bg-zinc-200"
        >
          <span class="spinner" id="submit-spinner" aria-hidden="true"></span>
          <span id="submit-text">Sign In</span>
        </button>
      </form>
    </main>
  </div>

<script>
(function() {
  const form = document.getElementById('login-form');
  const usernameInput = document.getElementById('username');
  const passwordInput = document.getElementById('password');
  const toggleBtn = document.getElementById('toggle-password');
  const eyeOpen = document.getElementById('eye-open-icon');
  const eyeClosed = document.getElementById('eye-closed-icon');
  const alertBox = document.getElementById('login-alert');
  const alertMsg = document.getElementById('login-alert-msg');
  const submitBtn = document.getElementById('submit-btn');
  const submitText = document.getElementById('submit-text');

  toggleBtn.addEventListener('click', function() {
    const isPassword = passwordInput.getAttribute('type') === 'password';
    passwordInput.setAttribute('type', isPassword ? 'text' : 'password');
    eyeOpen.style.display = isPassword ? 'none' : 'block';
    eyeClosed.style.display = isPassword ? 'block' : 'none';
    passwordInput.focus();
  });

  function showError(msg) {
    alertMsg.textContent = msg || 'Invalid username or password';
    alertBox.classList.add('visible');
  }

  function hideError() {
    alertBox.classList.remove('visible');
  }

  function setLoading(isLoading) {
    submitBtn.disabled = isLoading;
    if (isLoading) {
      submitBtn.classList.add('loading');
      submitText.textContent = 'Authenticating...';
    } else {
      submitBtn.classList.remove('loading');
      submitText.textContent = 'Sign In';
    }
  }

  async function postLogin(payload) {
    const path = window.location.pathname || '/';
    const endpoints = path.startsWith('/sleeves')
      ? ['/sleeves/api/login', '/api/login']
      : ['/sleeves/api/login', '/api/login'];

    let lastRes = null;
    for (const url of endpoints) {
      try {
        const res = await fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
          credentials: 'same-origin',
          body: JSON.stringify(payload)
        });
        if (res.status !== 404) {
          return res;
        }
        lastRes = res;
      } catch (err) {
        // try next endpoint
      }
    }
    return lastRes;
  }

  form.addEventListener('submit', async function(e) {
    e.preventDefault();
    hideError();
    setLoading(true);

    const username = (usernameInput.value || '').trim();
    const password = passwordInput.value || '';

    try {
      const res = await postLogin({ username, password });
      if (!res) {
        showError('Unable to reach authentication endpoint');
        setLoading(false);
        return;
      }

      let data = {};
      try {
        data = await res.json();
      } catch (_) {}

      if (res.ok && (data.ok || data.authenticated)) {
        const p = window.location.pathname || '/';
        if (p.endsWith('/login')) {
          window.location.href = p.startsWith('/sleeves') ? '/sleeves' : '/';
        } else {
          window.location.reload();
        }
        return;
      }

      showError(data.error || 'Invalid username or password');
    } catch (err) {
      showError('Invalid username or password');
    } finally {
      setLoading(false);
    }
  });
})();
</script>
</body>
</html>
"""


class AuthManager:
    """
    Server-side authentication & stateless HMAC-SHA256 session manager for the
    Quantum V5.0 5-Sleeve Command Center.

    Supports:
      1. Credentials loaded from `/opt/defi-copy-trader/.dashboard_credentials`
         (or `DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD` environment variables).
      2. Stateless HMAC-SHA256 signed session tokens in `HttpOnly; SameSite=Lax; Path=/`
         cookie (`q5_session`).
      3. `Authorization: Basic ...` and `Authorization: Bearer ...` headers for
         seamless CLI / `curl` access.
      4. Route handlers for `POST /sleeves/api/login`, `POST /sleeves/api/logout`,
         and `GET /sleeves/api/status` (as well as `/api/v5/status` and `/api/status`).
    """

    COOKIE_NAME = COOKIE_NAME

    def __init__(
        self,
        credentials_path: str = DEFAULT_CREDENTIALS_PATH,
        secret_key: Optional[str] = None,
        session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
    ) -> None:
        self.credentials_path = credentials_path
        self.session_ttl_seconds = session_ttl_seconds
        self.username, self.password = self.load_credentials()
        self._explicit_secret = secret_key or os.getenv("DASHBOARD_SECRET_KEY")

    @property
    def secret_key_bytes(self) -> bytes:
        if self._explicit_secret:
            return hashlib.sha256(self._explicit_secret.encode("utf-8")).digest()
        material = f"quantum-v5-hmac-secret:{self.username}:{self.password}"
        return hashlib.sha256(material.encode("utf-8")).digest()

    def load_credentials(self) -> Tuple[str, str]:
        """
        Loads `USERNAME` and `PASSWORD` from `/opt/defi-copy-trader/.dashboard_credentials`
        (or local `.dashboard_credentials` / environment variables).
        """
        username = os.getenv("DASHBOARD_USERNAME", DEFAULT_USERNAME)
        password = os.getenv("DASHBOARD_PASSWORD", DEFAULT_PASSWORD)

        candidate_paths = [self.credentials_path]
        if FALLBACK_CREDENTIALS_PATH not in candidate_paths:
            candidate_paths.append(FALLBACK_CREDENTIALS_PATH)

        for path in candidate_paths:
            if path and os.path.isfile(path):
                try:
                    parsed: Dict[str, str] = {}
                    with open(path, "r", encoding="utf-8") as f:
                        for raw_line in f:
                            line = raw_line.strip()
                            if not line or line.startswith("#") or "=" not in line:
                                continue
                            if line.startswith("export "):
                                line = line[len("export ") :].strip()
                            k, v = line.split("=", 1)
                            key = k.strip().upper()
                            val = v.strip()
                            if (
                                len(val) >= 2
                                and val[0] == val[-1]
                                and val[0] in ("'", '"')
                            ):
                                val = val[1:-1]
                            parsed[key] = val

                    username = (
                        parsed.get("USERNAME")
                        or parsed.get("DASHBOARD_USERNAME")
                        or parsed.get("USER")
                        or username
                    )
                    password = (
                        parsed.get("PASSWORD")
                        or parsed.get("DASHBOARD_PASSWORD")
                        or parsed.get("PASS")
                        or password
                    )
                    break
                except OSError:
                    continue

        self.username = username
        self.password = password
        return username, password

    def verify_credentials(self, username: str, password: str) -> bool:
        """Constant-time verification of username and password."""
        self.load_credentials()
        if not isinstance(username, str) or not isinstance(password, str):
            return False
        user_ok = hmac.compare_digest(
            username.encode("utf-8"), self.username.encode("utf-8")
        )
        pass_ok = hmac.compare_digest(
            password.encode("utf-8"), self.password.encode("utf-8")
        )
        return bool(user_ok and pass_ok)

    # Convenient aliases
    validate_credentials = verify_credentials
    check_credentials = verify_credentials

    def create_session_token(
        self,
        username: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
        now_ts: Optional[int] = None,
    ) -> str:
        """
        Generates a stateless, tamper-proof HMAC-SHA256 signed session token:
        `<base64url_payload>.<hmac_sha256_hex>`
        """
        user = username or self.username
        ttl = int(
            ttl_seconds if ttl_seconds is not None else self.session_ttl_seconds
        )
        iat = int(now_ts if now_ts is not None else time.time())
        payload = {
            "sub": user,
            "iat": iat,
            "exp": iat + ttl,
            "v": "5.0",
        }
        payload_bytes = json.dumps(
            payload, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        payload_b64 = (
            base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
        )
        sig_hex = hmac.new(
            self.secret_key_bytes, payload_b64.encode("ascii"), hashlib.sha256
        ).hexdigest()
        return f"{payload_b64}.{sig_hex}"

    # Convenient aliases
    generate_token = create_session_token
    issue_token = create_session_token
    sign_token = create_session_token

    def verify_session_token(
        self, token: Optional[str], now_ts: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Verifies an HMAC-SHA256 signed session token and returns its decoded payload
        dict if valid and unexpired, or `None` otherwise.
        """
        if not token or not isinstance(token, str) or "." not in token:
            return None
        try:
            payload_b64, sig_provided = token.strip().split(".", 1)
            if not payload_b64 or not sig_provided:
                return None

            expected_hex = hmac.new(
                self.secret_key_bytes,
                payload_b64.encode("ascii"),
                hashlib.sha256,
            ).hexdigest()

            if not hmac.compare_digest(
                sig_provided.lower(), expected_hex.lower()
            ):
                return None

            padding = "=" * ((4 - len(payload_b64) % 4) % 4)
            payload_raw = base64.urlsafe_b64decode(
                (payload_b64 + padding).encode("ascii")
            )
            payload = json.loads(payload_raw.decode("utf-8"))
            if not isinstance(payload, dict):
                return None

            now = int(now_ts if now_ts is not None else time.time())
            exp = int(payload.get("exp", 0))
            if exp <= now:
                return None

            sub = str(payload.get("sub", ""))
            if not hmac.compare_digest(
                sub.encode("utf-8"), self.username.encode("utf-8")
            ):
                return None

            return payload
        except Exception:
            return None

    def is_valid_token(self, token: Optional[str]) -> bool:
        return self.verify_session_token(token) is not None

    verify_token = verify_session_token

    def build_session_cookie(
        self, token: str, max_age: Optional[int] = None
    ) -> str:
        ttl = int(max_age if max_age is not None else self.session_ttl_seconds)
        return (
            f"{COOKIE_NAME}={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={ttl}"
        )

    def build_logout_cookie(self) -> str:
        return (
            f"{COOKIE_NAME}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0; "
            "Expires=Thu, 01 Jan 1970 00:00:00 GMT"
        )

    @staticmethod
    def extract_cookie_token(cookie_header: Optional[str]) -> Optional[str]:
        if not cookie_header:
            return None
        try:
            cookie = SimpleCookie()
            cookie.load(cookie_header)
            if COOKIE_NAME in cookie:
                val = cookie[COOKIE_NAME].value
                return val if val else None
        except Exception:
            pass

        for part in cookie_header.split(";"):
            item = part.strip()
            if item.startswith(f"{COOKIE_NAME}="):
                val = item[len(COOKIE_NAME) + 1 :].strip().strip('"')
                return val if val else None
        return None

    def verify_authorization_header(
        self, auth_header: Optional[str]
    ) -> bool:
        """
        Validates `Authorization: Basic ...` and `Authorization: Bearer ...`
        headers so CLI tools / `curl` continue working seamlessly.
        """
        if not auth_header or not isinstance(auth_header, str):
            return False

        parts = auth_header.strip().split(None, 1)
        if len(parts) != 2:
            return False

        scheme, credential = parts[0].lower(), parts[1].strip()
        if not credential:
            return False

        if scheme == "basic":
            try:
                decoded = base64.b64decode(credential).decode("utf-8")
                if ":" not in decoded:
                    return False
                user, pw = decoded.split(":", 1)
                return self.verify_credentials(user, pw)
            except Exception:
                return False

        if scheme == "bearer":
            if self.verify_session_token(credential) is not None:
                return True
            self.load_credentials()
            if hmac.compare_digest(
                credential.encode("utf-8"), self.password.encode("utf-8")
            ):
                return True
            combo = f"{self.username}:{self.password}"
            if hmac.compare_digest(
                credential.encode("utf-8"), combo.encode("utf-8")
            ):
                return True
            return False

        return False

    @staticmethod
    def _get_header(
        headers: Union[Mapping[str, str], BaseHTTPRequestHandler, Any],
        name: str,
    ) -> Optional[str]:
        if hasattr(headers, "headers"):
            headers = headers.headers
        if headers is None:
            return None
        if hasattr(headers, "get"):
            val = headers.get(name)
            if val is not None:
                return val
            for k, v in headers.items():
                if k.lower() == name.lower():
                    return v
        return None

    def is_authenticated(
        self,
        request_or_headers: Union[
            Mapping[str, str], BaseHTTPRequestHandler, Any
        ],
    ) -> bool:
        """
        Checks if a request or headers mapping carries a valid `q5_session` cookie,
        `Authorization: Basic ...`, or `Authorization: Bearer ...` header.
        """
        cookie_hdr = self._get_header(request_or_headers, "Cookie")
        token = self.extract_cookie_token(cookie_hdr)
        if token and self.verify_session_token(token) is not None:
            return True

        auth_hdr = self._get_header(request_or_headers, "Authorization")
        if auth_hdr and self.verify_authorization_header(auth_hdr):
            return True

        return False

    check_request_auth = is_authenticated

    @staticmethod
    def _read_request_credentials(
        handler: BaseHTTPRequestHandler,
    ) -> Tuple[str, str]:
        length = int(handler.headers.get("Content-Length", "0") or 0)
        raw_body = handler.rfile.read(length) if length > 0 else b""
        if not raw_body:
            return "", ""

        content_type = (handler.headers.get("Content-Type") or "").lower()
        text = raw_body.decode("utf-8", errors="replace").strip()

        if "application/json" in content_type or text.startswith("{"):
            try:
                data = json.loads(text)
                if isinstance(data, dict):
                    return (
                        str(data.get("username", "")),
                        str(data.get("password", "")),
                    )
            except Exception:
                pass

        try:
            parsed = parse_qs(text, keep_blank_values=True)
            username = (parsed.get("username") or [""])[0]
            password = (parsed.get("password") or [""])[0]
            return str(username), str(password)
        except Exception:
            return "", ""

    @staticmethod
    def _send_json(
        handler: BaseHTTPRequestHandler,
        status_code: int,
        payload: Dict[str, Any],
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        handler.send_response(status_code)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                handler.send_header(k, v)
        handler.end_headers()
        handler.wfile.write(body)

    @staticmethod
    def _send_html(
        handler: BaseHTTPRequestHandler,
        status_code: int,
        html: str,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        body = html.encode("utf-8")
        handler.send_response(status_code)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                handler.send_header(k, v)
        handler.end_headers()
        handler.wfile.write(body)

    def handle_login(self, handler: BaseHTTPRequestHandler) -> bool:
        """Handles `POST /sleeves/api/login` (and `POST /api/login`)."""
        username, password = self._read_request_credentials(handler)

        if not username and not password and self.verify_authorization_header(
            handler.headers.get("Authorization")
        ):
            username = self.username
            valid = True
        else:
            valid = self.verify_credentials(username, password)

        if not valid:
            self._send_json(
                handler,
                401,
                {
                    "ok": False,
                    "authenticated": False,
                    "error": "Invalid username or password",
                },
            )
            return False

        token = self.create_session_token(username=self.username)
        cookie_hdr = self.build_session_cookie(token)
        self._send_json(
            handler,
            200,
            {
                "ok": True,
                "authenticated": True,
                "username": self.username,
                "token": token,
            },
            extra_headers={"Set-Cookie": cookie_hdr},
        )
        return True

    def handle_logout(self, handler: BaseHTTPRequestHandler) -> bool:
        """Handles `POST /sleeves/api/logout` (and `POST /api/logout`)."""
        cookie_hdr = self.build_logout_cookie()
        self._send_json(
            handler,
            200,
            {
                "ok": True,
                "authenticated": False,
                "message": "Signed out of Quantum V5.0 Command Center",
            },
            extra_headers={"Set-Cookie": cookie_hdr},
        )
        return True

    @staticmethod
    def default_status_payload() -> Dict[str, Any]:
        from config import AppConfig
        from copy_engine import CopyTradingEngine

        cfg = AppConfig()
        state_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "data",
            "portfolio_state.json",
        )
        if not os.path.exists(state_path):
            state_path = "data/portfolio_state.json"
        engine = CopyTradingEngine(state_path=state_path, config=cfg)
        return engine.get_portfolio_summary()

    def handle_status(
        self,
        handler: BaseHTTPRequestHandler,
        status_payload_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> bool:
        """
        Handles `GET /sleeves/api/status`, `GET /api/v5/status`, and `GET /api/status`.
        Requires valid session cookie or Basic/Bearer Authorization header.
        """
        if not self.is_authenticated(handler):
            self._send_json(
                handler,
                401,
                {
                    "ok": False,
                    "authenticated": False,
                    "error": "Unauthorized: valid q5_session cookie or Authorization header required",
                },
            )
            return False

        builder = status_payload_fn or self.default_status_payload
        payload = builder()
        self._send_json(handler, 200, payload)
        return True

    def handle_post(self, handler: BaseHTTPRequestHandler) -> bool:
        """Routes POST requests for `/sleeves/api/login` and `/sleeves/api/logout`."""
        path = urlparse(handler.path).path.rstrip("/") or "/"
        if path in ("/sleeves/api/login", "/api/login"):
            self.handle_login(handler)
            return True
        if path in ("/sleeves/api/logout", "/api/logout"):
            self.handle_logout(handler)
            return True
        self._send_json(handler, 404, {"ok": False, "error": "Not found"})
        return False

    def handle_get(
        self,
        handler: BaseHTTPRequestHandler,
        dashboard_html: Optional[str] = None,
        status_payload_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> bool:
        """
        Routes GET requests:
          - `/sleeves/api/status`, `/sleeves/api/v5/status`, `/api/v5/status`, `/api/status`
          - `/sleeves/api/logout`, `/api/logout`
          - `/sleeves/login`, `/login`
          - `/sleeves` and `/` (serves `LOGIN_HTML` when unauthenticated, or `dashboard_html` when authenticated)
        """
        path = urlparse(handler.path).path.rstrip("/") or "/"

        if path in (
            "/sleeves/api/status",
            "/sleeves/api/v5/status",
            "/api/v5/status",
            "/api/status",
        ):
            self.handle_status(handler, status_payload_fn=status_payload_fn)
            return True

        if path in ("/sleeves/api/logout", "/api/logout"):
            self.handle_logout(handler)
            return True

        if path in ("/sleeves/login", "/login"):
            self._send_html(handler, 200, LOGIN_HTML)
            return True

        if not self.is_authenticated(handler):
            self._send_html(handler, 200, LOGIN_HTML)
            return True

        if dashboard_html is None:
            try:
                from dashboard_server import DASHBOARD_HTML as _DASH_HTML

                dashboard_html = _DASH_HTML
            except Exception:
                dashboard_html = LOGIN_HTML

        self._send_html(
            handler, 200, inject_dashboard_auth_controls(dashboard_html)
        )
        return True


def inject_dashboard_auth_controls(dashboard_html: str) -> str:
    """
    Enhances `DASHBOARD_HTML` so that:
      1. It includes a sleek `shadcn/ui` Sign Out button in `.nav-actions` (if not already present).
      2. Status polling works seamlessly at both `/sleeves` and `/` and reloads into `LOGIN_HTML` on 401.
    """
    if not dashboard_html or "q5-logout-btn" in dashboard_html:
        return dashboard_html

    logout_button_html = """<button type="button" id="q5-logout-btn" class="btn btn-outline" onclick="q5Logout()" title="Sign out of Command Center">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>
          Sign Out (<span class="mono">admin</span>)
        </button>"""

    logout_script = """
async function q5Logout() {
  const path = window.location.pathname || '/';
  const endpoints = path.startsWith('/sleeves')
    ? ['/sleeves/api/logout', '/api/logout']
    : ['/sleeves/api/logout', '/api/logout'];
  for (const url of endpoints) {
    try {
      const r = await fetch(url, { method: 'POST', credentials: 'same-origin' });
      if (r.status !== 404) break;
    } catch (_) {}
  }
  window.location.reload();
}
"""

    updated = dashboard_html
    target_nav = '<div class="nav-actions">'
    if target_nav in updated:
        updated = updated.replace(
            target_nav, f"{target_nav}\n        {logout_button_html}", 1
        )

    old_fetch = "const res = await fetch('/api/v5/status');"
    new_fetch = (
        "const statusUrl = (window.location.pathname || '/').startsWith('/sleeves') "
        "? '/sleeves/api/status' : '/api/v5/status';\n"
        "    const res = await fetch(statusUrl, { credentials: 'same-origin' });\n"
        "    if (res.status === 401) { window.location.reload(); return; }"
    )
    if old_fetch in updated:
        updated = updated.replace(old_fetch, new_fetch, 1)

    if "</script>" in updated:
        updated = updated.replace("</script>", f"{logout_script}\n</script>", 1)

    return updated


default_auth_manager = AuthManager()


class AuthenticatedDashboardHandler(BaseHTTPRequestHandler):
    """
    Drop-in `BaseHTTPRequestHandler` with `AuthManager` protection and
    `LOGIN_HTML` rendering.
    """

    auth_manager: AuthManager = default_auth_manager

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        self.auth_manager.handle_get(self)

    def do_POST(self) -> None:
        self.auth_manager.handle_post(self)


__all__ = [
    "COOKIE_NAME",
    "DEFAULT_CREDENTIALS_PATH",
    "DEFAULT_USERNAME",
    "DEFAULT_PASSWORD",
    "LOGIN_HTML",
    "AuthManager",
    "AuthenticatedDashboardHandler",
    "default_auth_manager",
    "inject_dashboard_auth_controls",
]
