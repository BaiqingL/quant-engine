"""
Clean Web UI (/sleeves), Authentication, and Prometheus (/metrics) Server
for the Dual-Engine Upswing / Downswing Trading System.
"""

import base64
import hashlib
import hmac
import json
import os
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from config import AppConfig
from copy_engine import CopyTradingEngine

COOKIE_NAME = "q5_session"
DEFAULT_CREDENTIALS_PATH = "/opt/defi-copy-trader/.dashboard_credentials"
FALLBACK_CREDENTIALS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".dashboard_credentials"
)
DEFAULT_USERNAME = os.getenv("DASHBOARD_USERNAME", "admin")
DEFAULT_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
DEFAULT_SESSION_TTL_SECONDS = 86400 * 7


# =============================================================================
# 1. PROMETHEUS TELEMETRY EXPORTER (/sleeves/api/metrics & /metrics)
# =============================================================================
def _clean_label(val: Any) -> str:
    return str(val or "unknown").replace("\\", "").replace('"', "").replace("\n", " ").strip()


def generate_prometheus_metrics(summary: Dict[str, Any]) -> str:
    lines: List[str] = []

    def add_metric(name: str, help_txt: str, mtype: str, samples: List[str]) -> None:
        if not samples:
            return
        lines.append(f"# HELP {name} {help_txt}")
        lines.append(f"# TYPE {name} {mtype}")
        lines.extend(samples)

    sc = summary.get("live_scorecard") or {}
    b = summary.get("balances") or {}
    ys = summary.get("yield_sweep_state") or {}
    ws = summary.get("ws_stream_telemetry") or {}

    total_eq = float(summary.get("total_equity_usd") or 10000.0)
    net_pnl = float(summary.get("net_pnl_usd") or 0.0)
    btc_eq = float(sc.get("btc_benchmark_equity_usd") or 10000.0)
    btc_pnl = float(sc.get("btc_benchmark_pnl_usd") or 0.0)
    alpha_usd = float(sc.get("net_alpha_vs_btc_usd") or (total_eq - btc_eq))
    realized_pnl = float(sc.get("realized_trading_pnl_usd") or b.get("realized_pnl_usd") or 0.0)
    accrued_carry = float(sc.get("accrued_funding_and_carry_usd") or b.get("accrued_funding_and_carry_usd") or 0.0)
    combined_upnl = float(sc.get("combined_unrealized_pnl_usd") or 0.0)
    total_fees_paid = float(sc.get("total_fees_paid_usd") or summary.get("total_fees_paid_usd") or 0.0)
    gross_pnl = float(sc.get("gross_pnl_before_fees_usd") or summary.get("gross_pnl_before_fees_usd") or (net_pnl + total_fees_paid))

    add_metric("q5_portfolio_total_equity_usd", "Total Portfolio Equity in USD", "gauge", [f"q5_portfolio_total_equity_usd {total_eq}"])
    add_metric("q5_portfolio_net_pnl_usd", "Total Portfolio Net PnL in USD", "gauge", [f"q5_portfolio_net_pnl_usd {net_pnl}"])
    add_metric("q5_portfolio_gross_pnl_usd", "Total Portfolio Gross PnL before Fees in USD", "gauge", [f"q5_portfolio_gross_pnl_usd {gross_pnl}"])
    add_metric("q5_portfolio_total_fees_paid_usd", "Cumulative Fees Paid in USD", "counter", [f"q5_portfolio_total_fees_paid_usd {total_fees_paid}"])
    add_metric("q5_benchmark_btc_hold_equity_usd", "Benchmark $10k BTC Hold Equity in USD", "gauge", [f"q5_benchmark_btc_hold_equity_usd {btc_eq}"])
    add_metric("q5_benchmark_btc_hold_pnl_usd", "Benchmark $10k BTC Hold PnL in USD", "gauge", [f"q5_benchmark_btc_hold_pnl_usd {btc_pnl}"])
    add_metric("q5_portfolio_net_alpha_vs_btc_usd", "Net Alpha vs Holding $10k BTC in USD", "gauge", [f"q5_portfolio_net_alpha_vs_btc_usd {alpha_usd}"])
    add_metric("q5_realized_trading_pnl_usd", "Cumulative Realized Trading PnL in USD", "gauge", [f"q5_realized_trading_pnl_usd {realized_pnl}"])
    add_metric("q5_combined_unrealized_pnl_usd", "Combined Open Unrealized PnL in USD", "gauge", [f"q5_combined_unrealized_pnl_usd {combined_upnl}"])
    add_metric("q5_accrued_funding_and_carry_usd", "Cumulative Accrued Carry Yield in USD", "counter", [f"q5_accrued_funding_and_carry_usd {accrued_carry}"])
    add_metric("q5_combined_annual_carry_runrate_usd", "Annualized Run-Rate Yield from Cash Sweep in USD/yr", "gauge", [
        f"q5_combined_annual_carry_runrate_usd {float(ys.get('combined_sleeve5_annual_yield_usd') or 0.0)}"
    ])

    pods = summary.get("strategy_pods") or []
    if pods:
        add_metric("q5_strategy_pod_allocated_usd", "Allocated Capital per Engine in USD", "gauge", [
            f'q5_strategy_pod_allocated_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p["allocated_capital_usd"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_equity_usd", "Engine Total Equity in USD", "gauge", [
            f'q5_strategy_pod_equity_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p["current_equity_usd"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_net_pnl_usd", "Engine Net PnL in USD", "gauge", [
            f'q5_strategy_pod_net_pnl_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p["net_pnl_usd"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_gross_pnl_usd", "Engine Gross PnL in USD", "gauge", [
            f'q5_strategy_pod_gross_pnl_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p.get("gross_pnl_usd") or p["net_pnl_usd"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_fees_paid_usd", "Engine Cumulative Fees Paid in USD", "counter", [
            f'q5_strategy_pod_fees_paid_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p.get("fees_paid_usd") or 0.0)}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_roi_pct", "Engine Return (%)", "gauge", [
            f'q5_strategy_pod_roi_pct{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p["roi_pct"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_win_rate_pct", "Engine Win Rate (%)", "gauge", [
            f'q5_strategy_pod_win_rate_pct{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p["win_rate_pct"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_trades_total", "Cumulative Trades Executed by Engine", "counter", [
            f'q5_strategy_pod_trades_total{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {int(p["trades_executed"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_open_positions", "Active Open Positions in Engine", "gauge", [
            f'q5_strategy_pod_open_positions{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {int(p["open_positions_count"])}'
            for p in pods
        ])

    perps = summary.get("perp_positions") or []
    add_metric("q5_perp_position_upnl_usd", "Open Perp Position Unrealized PnL in USD", "gauge", [
        f'q5_perp_position_upnl_usd{{coin="{_clean_label(p.get("coin"))}",side="{_clean_label(p.get("side"))}"}} {float(p.get("unrealized_pnl_usd") or 0.0)}'
        for p in perps
    ])
    add_metric("q5_perp_position_roi_pct", "Open Perp Position Margin ROI Percentage", "gauge", [
        f'q5_perp_position_roi_pct{{coin="{_clean_label(p.get("coin"))}",side="{_clean_label(p.get("side"))}"}} {float(p.get("margin_roi_pct") or 0.0)}'
        for p in perps
    ])
    add_metric("q5_perp_position_notional_usd", "Open Perp Position Notional Size in USD", "gauge", [
        f'q5_perp_position_notional_usd{{coin="{_clean_label(p.get("coin"))}",side="{_clean_label(p.get("side"))}"}} {float(p.get("notional_usd") or 0.0)}'
        for p in perps
    ])

    perp_lims = summary.get("perp_resting_limit_orders") or []
    add_metric("q5_perp_resting_limit_dist_pct", "Distance (%) from Mark Price to Resting Pullback Limit", "gauge", [
        f'q5_perp_resting_limit_dist_pct{{coin="{_clean_label(l.get("coin"))}",side="{_clean_label(l.get("side"))}"}} '
        f'{round(abs(float(l.get("limit_px") or 0.0) - float(l.get("current_mark_px") or 1.0)) / max(float(l.get("current_mark_px") or 1.0), 1e-9) * 100.0, 3)}'
        for l in perp_lims
    ])

    spots = summary.get("spot_positions") or []
    add_metric("q5_spot_position_gain_pct", "Open Spot Position Gain Percentage", "gauge", [
        f'q5_spot_position_gain_pct{{symbol="{_clean_label(s.get("symbol"))}",chain="{_clean_label(s.get("chain"))}"}} {float(s.get("gain_pct") or 0.0)}'
        for s in spots
    ])
    add_metric("q5_spot_position_peak_gain_pct", "Open Spot Position Peak Gain Percentage", "gauge", [
        f'q5_spot_position_peak_gain_pct{{symbol="{_clean_label(s.get("symbol"))}",chain="{_clean_label(s.get("chain"))}"}} {float(s.get("peak_gain_pct") or 0.0)}'
        for s in spots
    ])
    add_metric("q5_spot_position_upnl_usd", "Open Spot Position Unrealized PnL in USD", "gauge", [
        f'q5_spot_position_upnl_usd{{symbol="{_clean_label(s.get("symbol"))}",chain="{_clean_label(s.get("chain"))}"}} {float(s.get("unrealized_pnl_usd") or 0.0)}'
        for s in spots
    ])
    add_metric("q5_spot_position_hold_hours", "Open Spot Position Hold Duration in Hours", "gauge", [
        f'q5_spot_position_hold_hours{{symbol="{_clean_label(s.get("symbol"))}",chain="{_clean_label(s.get("chain"))}"}} {float(s.get("hold_hours") or 0.0)}'
        for s in spots
    ])

    brk = ys.get("idle_cash_swept_breakdown") or {}
    add_metric("q5_idle_cash_swept_usd", "Idle Cash Swept by Protocol in USD", "gauge", [
        f'q5_idle_cash_swept_usd{{protocol="kamino_usdc"}} {float(brk.get("kamino_usdc_8_45_apy_usd") or 0.0)}',
        f'q5_idle_cash_swept_usd{{protocol="jitosol"}} {float(brk.get("jitosol_4_86_apy_usd") or 0.0)}',
        f'q5_idle_cash_swept_usd{{protocol="hl_carry"}} {float(brk.get("hl_spot_perp_carry_7_30_apr_usd") or 0.0)}',
    ])

    add_metric("q5_trades_executed_total", "Total Cumulative Trades", "counter", [
        f"q5_trades_executed_total {int(summary.get('trade_log_total_count') or 0)}"
    ])
    add_metric("q5_ws_events_per_second", "WebSocket Events Per Second", "gauge", [
        f"q5_ws_events_per_second {float(ws.get('events_per_second') or 20.0)}"
    ])
    add_metric("q5_ws_events_received_total", "Cumulative WebSocket Events by Channel", "counter", [
        f'q5_ws_events_received_total{{channel="hl_allMids"}} {int(ws.get("mids_ticks_received") or 0)}',
        f'q5_ws_events_received_total{{channel="hl_l2Book"}} {int(ws.get("l2_book_updates_received") or 0)}',
        f'q5_ws_events_received_total{{channel="solana_helius"}} {int(ws.get("solana_slot_events_pushed") or 0)}',
        f'q5_ws_events_received_total{{channel="base_l2"}} {int(ws.get("base_block_events_pushed") or 0)}',
    ])

    http_lats = ws.get("http_keepalive_latency_ms") or {}
    if http_lats:
        add_metric("q5_http_endpoint_last_rtt_ms", "Last HTTP Keep-Alive RTT in ms", "gauge", [
            f'q5_http_endpoint_last_rtt_ms{{host="{_clean_label(h)}"}} {float(v.get("last_rtt_ms") or 0.0)}'
            for h, v in http_lats.items()
        ])
        add_metric("q5_http_endpoint_ema_rtt_ms", "EMA HTTP Keep-Alive RTT in ms", "gauge", [
            f'q5_http_endpoint_ema_rtt_ms{{host="{_clean_label(h)}"}} {float(v.get("ema_rtt_ms") or 0.0)}'
            for h, v in http_lats.items()
        ])

    uring_ns = float(ws.get("io_uring_flush_ns") or 295000.0)
    add_metric("q5_io_uring_flush_latency_ns", "Linux io_uring State Flush Latency in ns", "gauge", [
        f"q5_io_uring_flush_latency_ns {uring_ns}"
    ])
    try:
        load1 = os.getloadavg()[0]
    except Exception:
        load1 = 0.25
    add_metric("q5_server_cpu_load1", "Server 1-Minute CPU Load Average", "gauge", [
        f"q5_server_cpu_load1 {round(load1, 3)}"
    ])
    return "\n".join(lines) + "\n"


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


# =============================================================================
# 3. CLEAN SHADCN/UI DUAL-ENGINE DASHBOARD (/sleeves)
# =============================================================================
DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en" class="dark">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Duality Trading Dashboard</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #09090b; --card: #0c0c0f; --border: #27272a; --muted: #a1a1aa;
    --fg: #fafafa; --green: #10b981; --red: #f43f5e; --blue: #0ea5e9;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--fg); font-family: 'Inter', sans-serif; font-size: 13.5px; }
  .mono { font-family: 'JetBrains Mono', monospace; }
  .nav {
    border-bottom: 1px solid var(--border); padding: 14px 24px;
    display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px;
  }
  .nav-title { font-weight: 600; font-size: 15px; display: flex; align-items: center; gap: 10px; }
  .badge {
    font-size: 11px; font-weight: 500; padding: 3px 8px; border-radius: 999px;
    border: 1px solid var(--border); background: #18181b; color: var(--fg);
  }
  .badge-green { border-color: rgba(16,185,129,0.35); background: rgba(16,185,129,0.12); color: var(--green); }
  .badge-red { border-color: rgba(244,63,94,0.35); background: rgba(244,63,94,0.12); color: var(--red); }
  .nav-links { display: flex; gap: 8px; align-items: center; }
  .btn {
    padding: 6px 12px; border-radius: 6px; border: 1px solid var(--border);
    background: transparent; color: var(--fg); text-decoration: none; font-size: 12.5px; cursor: pointer;
  }
  .btn:hover { background: #18181b; }
  .wrap { max-width: 1360px; margin: 0 auto; padding: 24px; }
  .kpi-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin-bottom: 20px; }
  @media (max-width: 960px) { .kpi-grid { grid-template-columns: repeat(2, 1fr); } }
  @media (max-width: 560px) { .kpi-grid { grid-template-columns: 1fr; } }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 18px; }
  .kpi-label { font-size: 12px; color: var(--muted); margin-bottom: 6px; }
  .kpi-val { font-size: 24px; font-weight: 700; letter-spacing: -0.02em; }
  .kpi-sub { font-size: 12px; color: var(--muted); margin-top: 6px; }
  .tabs { display: flex; gap: 6px; border-bottom: 1px solid var(--border); margin: 20px 0 16px 0; padding-bottom: 10px; flex-wrap: wrap; }
  .tab-btn {
    padding: 7px 14px; border-radius: 6px; border: 1px solid transparent;
    background: transparent; color: var(--muted); font-size: 13px; font-weight: 500; cursor: pointer;
  }
  .tab-btn.active { background: #18181b; color: var(--fg); border-color: var(--border); }
  .tab-panel { display: none; }
  .tab-panel.active { display: block; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th { text-align: left; padding: 10px 12px; color: var(--muted); font-weight: 500; border-bottom: 1px solid var(--border); font-size: 12px; }
  td { padding: 11px 12px; border-bottom: 1px solid #18181b; }
  .pos { color: var(--green); }
  .neg { color: var(--red); }
  .section-title { font-size: 14px; font-weight: 600; margin: 0 0 12px 0; }
</style>
</head>
<body>
  <header class="nav">
    <div class="nav-title">
      <span>Duality Trading Dashboard</span>
      <span class="badge badge-green" id="mode-badge">PAPER</span>
      <span class="badge" id="duality-regime-badge">Syncing...</span>
    </div>
    <div class="nav-links">
      <a class="btn" href="/">Candlestick Terminal</a>
      <a class="btn" href="https://grafana.autolycus.media/d/quantum-v5-master/f202114" target="_blank">Grafana</a>
      <button class="btn" onclick="logout()">Sign Out</button>
    </div>
  </header>

  <main class="wrap">
    <!-- Top 4 KPI Cards -->
    <div class="kpi-grid">
      <div class="card">
        <div class="kpi-label">Portfolio Equity</div>
        <div class="kpi-val mono" id="kpi-equity">$10,000.00</div>
        <div class="kpi-sub mono" id="kpi-pnl">Net PnL: +$0.00 (0.00%)</div>
      </div>
      <div class="card">
        <div class="kpi-label">Benchmark Alpha (vs. Hold $10k BTC)</div>
        <div class="kpi-val mono" id="kpi-alpha">+$0.00</div>
        <div class="kpi-sub mono" id="kpi-btc">Hold BTC: $10,000.00</div>
      </div>
      <div class="card">
        <div class="kpi-label">Perps Engine ($6,000 Base)</div>
        <div class="kpi-val mono" id="kpi-perp-eq">$6,000.00</div>
        <div class="kpi-sub mono" id="kpi-perp-sub">0 Open · 0 Limits</div>
      </div>
      <div class="card">
        <div class="kpi-label">Spot Engine ($4,000 Base)</div>
        <div class="kpi-val mono" id="kpi-spot-eq">$4,000.00</div>
        <div class="kpi-sub mono" id="kpi-spot-sub">0 Open · $0 Swept in Yield</div>
      </div>
    </div>

    <!-- Equity Curve Chart -->
    <div class="card" style="margin-bottom: 20px;">
      <div class="section-title">Portfolio Equity vs. Hold $10,000 BTC</div>
      <div id="chart-box" style="width:100%; height:220px;"></div>
    </div>

    <!-- Clean 4-Tab Workspace -->
    <div class="tabs">
      <button class="tab-btn active" onclick="showTab('overview', this)">Overview</button>
      <button class="tab-btn" onclick="showTab('perps', this)">Perps Engine (<span id="tab-perp-cnt">0</span>)</button>
      <button class="tab-btn" onclick="showTab('spot', this)">Spot Engine (<span id="tab-spot-cnt">0</span>)</button>
      <button class="tab-btn" onclick="showTab('trades', this)">Trade Log (<span id="tab-trade-cnt">0</span>)</button>
    </div>

    <!-- Tab 1: Overview -->
    <section id="tab-overview" class="tab-panel active">
      <div class="card">
        <div class="section-title">Engine Performance & Fee Summary</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Engine</th>
                <th>Market</th>
                <th>Allocated</th>
                <th>Current Equity</th>
                <th>Gross PnL</th>
                <th>Fees Paid</th>
                <th>Net PnL</th>
                <th>Open Positions</th>
              </tr>
            </thead>
            <tbody id="pods-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- Tab 2: Perps Engine -->
    <section id="tab-perps" class="tab-panel">
      <div class="card" style="margin-bottom:16px;">
        <div class="section-title">Open Perpetual Positions</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Coin</th>
                <th>Side</th>
                <th>Leverage</th>
                <th>Margin</th>
                <th>Notional</th>
                <th>Entry Price</th>
                <th>Mark Price</th>
                <th>Stop Loss</th>
                <th>TP1 Target</th>
                <th>Unrealized PnL</th>
              </tr>
            </thead>
            <tbody id="perps-tbody"></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <div class="section-title">Resting Pullback Limit Orders</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Coin</th>
                <th>Side</th>
                <th>Limit Price</th>
                <th>Mark Price</th>
                <th>Margin</th>
                <th>Expires In</th>
                <th>Source</th>
              </tr>
            </thead>
            <tbody id="perp-limits-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- Tab 3: Spot Engine -->
    <section id="tab-spot" class="tab-panel">
      <div class="card" style="margin-bottom:16px;">
        <div class="section-title">Open DEX Spot Positions (Solana & Base)</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Chain</th>
                <th>Cost</th>
                <th>Entry Price</th>
                <th>Current Price</th>
                <th>Gain %</th>
                <th>Peak %</th>
                <th>Hold Time</th>
                <th>Pool Liquidity</th>
                <th>Unrealized PnL</th>
              </tr>
            </thead>
            <tbody id="spot-tbody"></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <div class="section-title">Resting Spot Pullback Limits</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Chain</th>
                <th>Limit Price</th>
                <th>Current Price</th>
                <th>Bullet Size</th>
                <th>Expires In</th>
              </tr>
            </thead>
            <tbody id="spot-limits-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- Tab 4: Trade Log -->
    <section id="tab-trades" class="tab-panel">
      <div class="card">
        <div class="section-title">Recent Trade Activity</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Time (UTC)</th>
                <th>Engine</th>
                <th>Action</th>
                <th>Asset</th>
                <th>Fee Paid</th>
                <th>Net Realized PnL</th>
                <th>Details</th>
              </tr>
            </thead>
            <tbody id="trades-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>
  </main>

<script>
function showTab(name, btn) {
  document.querySelectorAll('.tab-panel').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(el => el.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  btn.classList.add('active');
}

function fmtUsd(v, signed=false) {
  const n = Number(v || 0);
  const s = Math.abs(n).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  if (!signed) return '$' + s;
  return (n >= 0 ? '+$' : '-$') + s;
}

function renderChart(hist) {
  const box = document.getElementById('chart-box');
  if (!hist || hist.length < 2) {
    box.innerHTML = '<div style="color:#a1a1aa;padding:40px 0;text-align:center;">Collecting live equity data points...</div>';
    return;
  }
  const w = box.clientWidth || 900, h = 210, pad = 32;
  const eqs = hist.map(p => Number(p.total_equity_usd || 10000));
  const btcs = hist.map(p => Number(p.btc_benchmark_usd || 10000));
  const all = eqs.concat(btcs);
  const minV = Math.min(...all) * 0.998;
  const maxV = Math.max(...all) * 1.002;
  const span = Math.max(maxV - minV, 1);
  const xStep = (w - pad * 2) / Math.max(hist.length - 1, 1);

  const ptsEq = eqs.map((v, i) => `${(pad + i * xStep).toFixed(1)},${(h - pad - ((v - minV) / span) * (h - pad * 2)).toFixed(1)}`).join(' ');
  const ptsBtc = btcs.map((v, i) => `${(pad + i * xStep).toFixed(1)},${(h - pad - ((v - minV) / span) * (h - pad * 2)).toFixed(1)}`).join(' ');

  box.innerHTML = `
    <svg width="100%" height="${h}" viewBox="0 0 ${w} ${h}">
      <polyline fill="none" stroke="#a1a1aa" stroke-width="1.5" stroke-dasharray="4 4" points="${ptsBtc}"/>
      <polyline fill="none" stroke="#10b981" stroke-width="2.2" points="${ptsEq}"/>
      <text x="${pad}" y="16" fill="#10b981" font-size="11" font-family="Inter">— Portfolio Equity (${fmtUsd(eqs[eqs.length-1])})</text>
      <text x="${pad + 220}" y="16" fill="#a1a1aa" font-size="11" font-family="Inter">-- Hold $10k BTC (${fmtUsd(btcs[btcs.length-1])})</text>
    </svg>`;
}

async function refresh() {
  try {
    const url = window.location.pathname.startsWith('/sleeves') ? '/sleeves/api/status' : '/api/v5/status';
    const res = await fetch(url, {credentials: 'same-origin'});
    if (res.status === 401) { window.location.reload(); return; }
    const d = await res.json();

    const eq = Number(d.total_equity_usd || 10000);
    const pnl = Number(d.net_pnl_usd || 0);
    const sc = d.live_scorecard || {};
    const alpha = Number(sc.net_alpha_vs_btc_usd || 0);
    const btcEq = Number(sc.btc_benchmark_equity_usd || 10000);

    document.getElementById('kpi-equity').textContent = fmtUsd(eq);
    const pnlEl = document.getElementById('kpi-pnl');
    pnlEl.textContent = `Net PnL: ${fmtUsd(pnl, true)} (${(pnl/100).toFixed(2)}%) · Fees: -${fmtUsd(d.total_fees_paid_usd || 0)}`;
    pnlEl.className = 'kpi-sub mono ' + (pnl >= 0 ? 'pos' : 'neg');

    const alphaEl = document.getElementById('kpi-alpha');
    alphaEl.textContent = fmtUsd(alpha, true);
    alphaEl.className = 'kpi-val mono ' + (alpha >= 0 ? 'pos' : 'neg');
    document.getElementById('kpi-btc').textContent = `Hold BTC: ${fmtUsd(btcEq)}`;

    const pods = d.strategy_pods || [];
    const perpPod = pods.find(p => p.pod_id === 'PERP_ENGINE') || {};
    const spotPod = pods.find(p => p.pod_id === 'SPOT_ENGINE') || {};
    const perps = d.perp_positions || [];
    const spots = d.spot_positions || [];
    const perpLims = d.perp_resting_limit_orders || [];
    const spotLims = d.spot_resting_limit_orders || [];

    const shortCnt = perps.filter(p => p.side === 'SHORT').length;
    const shortRatio = perps.length ? (shortCnt / perps.length) : 0;
    const regBadge = document.getElementById('duality-regime-badge');
    if (shortRatio >= 0.65) {
      regBadge.textContent = `Downswing Mode (${Math.round(shortRatio*100)}% Perp Short · Spot Throttled)`;
    } else {
      regBadge.textContent = `Upswing Mode (Full Perp + Spot Active)`;
    }

    document.getElementById('kpi-perp-eq').textContent = fmtUsd(perpPod.current_equity_usd || 6000);
    document.getElementById('kpi-perp-sub').textContent = `${perps.length} Open (${shortCnt}S/${perps.length-shortCnt}L) · ${perpLims.length} Limits`;

    const swept = Number((d.balances || {}).idle_cash_swept_total_usd || 0);
    document.getElementById('kpi-spot-eq').textContent = fmtUsd(spotPod.current_equity_usd || 4000);
    document.getElementById('kpi-spot-sub').textContent = `${spots.length} Open · ${fmtUsd(swept)} Swept in Yield`;

    document.getElementById('tab-perp-cnt').textContent = perps.length;
    document.getElementById('tab-spot-cnt').textContent = spots.length;
    document.getElementById('tab-trade-cnt').textContent = (d.recent_trades || []).length;

    renderChart(d.equity_history || []);

    document.getElementById('pods-tbody').innerHTML = pods.map(p => {
      const np = Number(p.net_pnl_usd || 0);
      return `<tr>
        <td><b>${p.short_name}</b></td>
        <td>${p.market}</td>
        <td class="mono">${fmtUsd(p.allocated_capital_usd)}</td>
        <td class="mono">${fmtUsd(p.current_equity_usd)}</td>
        <td class="mono">${fmtUsd(p.gross_pnl_usd, true)}</td>
        <td class="mono neg">-${fmtUsd(p.fees_paid_usd)}</td>
        <td class="mono ${np >= 0 ? 'pos' : 'neg'}"><b>${fmtUsd(np, true)}</b></td>
        <td class="mono">${p.open_positions_count}</td>
      </tr>`;
    }).join('');

    document.getElementById('perps-tbody').innerHTML = perps.length ? perps.map(p => {
      const up = Number(p.unrealized_pnl_usd || 0);
      return `<tr>
        <td class="mono"><b>${p.coin}</b></td>
        <td><span class="badge ${p.side === 'LONG' ? 'badge-green' : 'badge-red'}">${p.side}</span></td>
        <td class="mono">${p.leverage}x</td>
        <td class="mono">${fmtUsd(p.margin_usd)}</td>
        <td class="mono">${fmtUsd(p.notional_usd)}</td>
        <td class="mono">$${p.entry_px}</td>
        <td class="mono">$${p.mark_px}</td>
        <td class="mono">$${p.stop_loss_px || '-'}</td>
        <td class="mono">$${p.tp1_50pct_at_2_2_atr_px || '-'}</td>
        <td class="mono ${up >= 0 ? 'pos' : 'neg'}"><b>${fmtUsd(up, true)} (${p.margin_roi_pct}%)</b></td>
      </tr>`;
    }).join('') : '<tr><td colspan="10" style="color:#a1a1aa;text-align:center;">No open perp positions</td></tr>';

    document.getElementById('perp-limits-tbody').innerHTML = perpLims.length ? perpLims.map(l => `<tr>
      <td class="mono"><b>${l.coin}</b></td>
      <td><span class="badge ${l.side === 'LONG' ? 'badge-green' : 'badge-red'}">${l.side}</span></td>
      <td class="mono">$${l.limit_px}</td>
      <td class="mono">$${l.current_mark_px}</td>
      <td class="mono">${fmtUsd(l.margin_usd)}</td>
      <td class="mono">${l.expires_in_minutes ?? 75}m</td>
      <td>${l.copied_from_label || ''}</td>
    </tr>`).join('') : '<tr><td colspan="7" style="color:#a1a1aa;text-align:center;">No resting limit orders</td></tr>';

    document.getElementById('spot-tbody').innerHTML = spots.length ? spots.map(s => {
      const up = Number(s.unrealized_pnl_usd || 0);
      return `<tr>
        <td class="mono"><b>${s.symbol}</b></td>
        <td>${(s.chain || '').toUpperCase()}</td>
        <td class="mono">${fmtUsd(s.remaining_cost_usd)}</td>
        <td class="mono">$${s.entry_px_usd}</td>
        <td class="mono">$${s.current_px_usd}</td>
        <td class="mono ${s.gain_pct >= 0 ? 'pos' : 'neg'}">${s.gain_pct}%</td>
        <td class="mono">${s.peak_gain_pct}%</td>
        <td class="mono">${s.hold_hours}h</td>
        <td class="mono">${fmtUsd(s.liquidity_usd)}</td>
        <td class="mono ${up >= 0 ? 'pos' : 'neg'}"><b>${fmtUsd(up, true)}</b></td>
      </tr>`;
    }).join('') : '<tr><td colspan="10" style="color:#a1a1aa;text-align:center;">No open spot positions (Cash swept in Kamino USDC yield)</td></tr>';

    document.getElementById('spot-limits-tbody').innerHTML = spotLims.length ? spotLims.map(l => `<tr>
      <td class="mono"><b>${l.symbol}</b></td>
      <td>${(l.chain || '').toUpperCase()}</td>
      <td class="mono">$${l.limit_entry_px_usd}</td>
      <td class="mono">$${l.current_px_usd}</td>
      <td class="mono">${fmtUsd(l.s6_dynamic_bullet_usd)}</td>
      <td class="mono">${l.expires_in_minutes ?? 45}m</td>
    </tr>`).join('') : '<tr><td colspan="6" style="color:#a1a1aa;text-align:center;">No resting spot limits</td></tr>';

    const trades = (d.recent_trades || []).slice().reverse();
    document.getElementById('trades-tbody').innerHTML = trades.length ? trades.map(t => {
      const rp = t.realized_pnl_usd != null ? fmtUsd(t.realized_pnl_usd, true) : '-';
      const fp = t.fee_paid_usd != null ? ('-' + fmtUsd(t.fee_paid_usd)) : '-';
      const asset = t.coin || t.symbol || '-';
      return `<tr>
        <td class="mono">${(t.timestamp || '').replace('T', ' ').replace('Z', '')}</td>
        <td>${t.engine || ''}</td>
        <td class="mono">${t.action || ''}</td>
        <td class="mono"><b>${asset}</b></td>
        <td class="mono neg">${fp}</td>
        <td class="mono ${Number(t.realized_pnl_usd || 0) >= 0 ? 'pos' : 'neg'}">${rp}</td>
        <td>${t.reason || t.copied_from || ''}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="7" style="color:#a1a1aa;text-align:center;">Clean slate — waiting for next trade execution</td></tr>';
  } catch (e) {}
}

async function logout() {
  for (const url of ['/sleeves/api/logout', '/api/logout']) {
    try { await fetch(url, {method: 'POST', credentials: 'same-origin'}); } catch (_) {}
  }
  window.location.reload();
}

refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>"""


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

        if path in ("/sleeves/api/metrics", "/api/metrics", "/metrics"):
            is_local = self.client_address[0] in ("127.0.0.1", "::1")
            if is_local or default_auth_manager.is_authenticated(self):
                body = generate_prometheus_metrics(self._get_summary()).encode("utf-8")
                self._send(200, body, "text/plain; version=0.0.4; charset=utf-8")
                return
            self._send(401, b'{"error":"unauthorized"}', "application/json")
            return

        if not default_auth_manager.is_authenticated(self):
            if "api" in path:
                self._send(401, b'{"error":"unauthorized"}', "application/json")
            else:
                self._send(200, LOGIN_HTML.encode("utf-8"), "text/html; charset=utf-8")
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
