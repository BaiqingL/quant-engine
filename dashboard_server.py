import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict

from config import AppConfig
from copy_engine import CopyTradingEngine
from metrics_exporter import generate_prometheus_metrics
from ui_auth import (
    COOKIE_NAME,
    LOGIN_HTML,
    AuthManager,
    default_auth_manager,
    inject_dashboard_auth_controls,
)
from ui_charts import CHARTS_JS
from ui_tabs_layout import (
    TAB_PANELS_HTML,
    TABS_BAR_HTML,
    TABS_LAYOUT_CSS,
    TABS_LAYOUT_JS,
    render_sleeve_tabs_section,
)


def build_dashboard_html() -> str:
    tabs_section_html = render_sleeve_tabs_section()
    return f"""<!DOCTYPE html>
<html lang="en" class="dark">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Quantum V5.0 — 5-Sleeve Command Center</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<style>
  :root {{
    --background: #09090b;
    --foreground: #fafafa;
    --card: #09090b;
    --card-hover: #121215;
    --popover: #09090b;
    --primary: #fafafa;
    --primary-foreground: #18181b;
    --secondary: #27272a;
    --secondary-foreground: #fafafa;
    --muted: #18181b;
    --muted-foreground: #a1a1aa;
    --accent: #27272a;
    --accent-foreground: #fafafa;
    --border: #27272a;
    --border-subtle: #1f1f23;
    --emerald: #10b981;
    --emerald-bg: rgba(16, 185, 129, 0.12);
    --emerald-border: rgba(16, 185, 129, 0.28);
    --amber: #f59e0b;
    --amber-bg: rgba(245, 158, 11, 0.12);
    --amber-border: rgba(245, 158, 11, 0.28);
    --rose: #f43f5e;
    --rose-bg: rgba(244, 63, 94, 0.12);
    --rose-border: rgba(244, 63, 94, 0.28);
    --sky: #0ea5e9;
    --sky-bg: rgba(14, 165, 233, 0.12);
    --sky-border: rgba(14, 165, 233, 0.28);
    --violet: #8b5cf6;
    --violet-bg: rgba(139, 92, 246, 0.12);
    --violet-border: rgba(139, 92, 246, 0.28);
    --radius: 0.5rem;
  }}

  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    background-color: var(--background);
    color: var(--foreground);
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
    -webkit-font-smoothing: antialiased;
    line-height: 1.5;
    overflow-x: hidden;
  }}
  .mono {{ font-family: 'JetBrains Mono', monospace; font-feature-settings: "tnum" on, "lnum" on; }}

  /* Top Navbar (shadcn header) */
  .navbar {{
    position: sticky; top: 0; z-index: 40;
    border-bottom: 1px solid var(--border);
    background: rgba(9, 9, 11, 0.88);
    backdrop-filter: blur(10px);
  }}
  .navbar-inner {{
    max-width: 1400px; margin: 0 auto; padding: 0 20px;
    min-height: 60px; display: flex; align-items: center; justify-content: space-between;
    gap: 12px; flex-wrap: wrap;
  }}
  .brand {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }}
  .brand-logo {{
    width: 30px; height: 30px; border-radius: 6px;
    background: var(--foreground); color: var(--background);
    display: flex; align-items: center; justify-content: center;
    font-weight: 700; font-size: 14px; letter-spacing: -0.03em;
  }}
  .brand-title {{ font-weight: 600; font-size: 15px; letter-spacing: -0.02em; }}
  .brand-sep {{ color: var(--border); font-size: 18px; }}
  .nav-actions {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}

  /* shadcn Button */
  .btn {{
    display: inline-flex; align-items: center; justify-content: center; gap: 6px;
    height: 34px; padding: 0 12px; border-radius: calc(var(--radius) - 2px);
    font-size: 12.5px; font-weight: 500; text-decoration: none; cursor: pointer;
    transition: all 0.15s ease; border: 1px solid transparent;
    font-family: inherit;
  }}
  .btn-outline {{
    background: transparent; border-color: var(--border); color: var(--foreground);
  }}
  .btn-outline:hover {{ background: var(--accent); }}
  .btn-primary {{
    background: var(--foreground); color: var(--primary-foreground);
  }}
  .btn-primary:hover {{ opacity: 0.9; }}

  /* shadcn Badge */
  .badge {{
    display: inline-flex; align-items: center; gap: 6px;
    border-radius: 9999px; padding: 2px 10px; font-size: 11.5px; font-weight: 500;
    border: 1px solid var(--border); background: var(--muted); color: var(--foreground);
    white-space: nowrap;
  }}
  .badge-emerald {{ background: var(--emerald-bg); color: #34d399; border-color: var(--emerald-border); }}
  .badge-amber {{ background: var(--amber-bg); color: #fbbf24; border-color: var(--amber-border); }}
  .badge-rose {{ background: var(--rose-bg); color: #fb7185; border-color: var(--rose-border); }}
  .badge-sky {{ background: var(--sky-bg); color: #38bdf8; border-color: var(--sky-border); }}
  .badge-violet {{ background: var(--violet-bg); color: #a78bfa; border-color: var(--violet-border); }}

  .pulse-dot {{
    width: 7px; height: 7px; border-radius: 50%; background: var(--emerald);
    box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.7);
    animation: pulse 2s infinite;
  }}
  @keyframes pulse {{
    0% {{ box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.6); }}
    70% {{ box-shadow: 0 0 0 6px rgba(16, 185, 129, 0); }}
    100% {{ box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }}
  }}

  /* Main Container */
  .container {{ max-width: 1400px; margin: 0 auto; padding: 20px; overflow-x: hidden; }}

  /* Page Header */
  .page-header {{
    display: flex; align-items: flex-end; justify-content: space-between;
    margin-bottom: 16px; flex-wrap: wrap; gap: 12px;
  }}
  .page-title {{ font-size: 22px; font-weight: 700; letter-spacing: -0.03em; margin: 0 0 4px 0; }}
  .page-desc {{ font-size: 13px; color: var(--muted-foreground); margin: 0; }}

  /* shadcn KPI Grid */
  .kpi-grid {{
    display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 12px; margin-bottom: 14px;
  }}
  @media (max-width: 1200px) {{ .kpi-grid {{ grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); }} }}

  /* shadcn Card */
  .card {{
    background: var(--card); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 16px;
    box-shadow: 0 1px 2px 0 rgba(0, 0, 0, 0.4);
  }}
  .card-header {{
    display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px; gap: 6px;
  }}
  .card-title {{ font-size: 12.5px; font-weight: 500; color: var(--muted-foreground); margin: 0; }}
  .card-value {{ font-size: 23px; font-weight: 700; letter-spacing: -0.03em; margin: 0 0 4px 0; }}
  .card-footer {{ font-size: 11.5px; color: var(--muted-foreground); display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}

  /* shadcn Progress Bar */
  .progress-track {{
    width: 100%; height: 6px; background: var(--secondary);
    border-radius: 9999px; overflow: hidden; margin-top: 8px;
  }}
  .progress-fill {{ height: 100%; border-radius: 9999px; transition: width 0.3s ease; }}

  .text-emerald {{ color: #34d399; }}
  .text-rose {{ color: #fb7185; }}
  .text-amber {{ color: #fbbf24; }}
  .text-sky {{ color: #38bdf8; }}
  .text-muted {{ color: var(--muted-foreground); }}
  .font-medium {{ font-weight: 500; }}
  .font-semibold {{ font-weight: 600; }}

  {TABS_LAYOUT_CSS}
</style>
</head>
<body>

  <!-- Top shadcn Navbar -->
  <header class="navbar">
    <div class="navbar-inner">
      <div class="brand">
        <div class="brand-logo">Q5</div>
        <span class="brand-title">Quantum V5.0</span>
        <span class="brand-sep">/</span>
        <span style="font-size:13px;color:var(--muted-foreground);">5-Sleeve Omni-Regime Command Center</span>
        <span class="badge badge-emerald" id="ws-badge">
          <span class="pulse-dot"></span>
          <span id="ws-text">WS Push: Connecting...</span>
        </span>
      </div>
      <div class="nav-actions">
        <span class="badge mono" id="rust-badge">Rust FFI: 190ns</span>
        <span class="badge badge-sky mono" id="mode-badge">PAPER MODE</span>
        <a href="https://grafana.autolycus.media/d/quantum-v5-master/3145c4b" target="_blank" rel="noopener" class="btn btn-outline">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>
          Grafana Trends
        </a>
        <a href="/" class="btn btn-primary">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 3v18h18"/><path d="m19 9-5 5-4-4-3 3"/></svg>
          FreqUI Terminal
        </a>
        <button type="button" id="q5-logout-btn" class="btn btn-outline" onclick="q5Logout()" title="Sign out of Command Center">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>
          Sign Out (<span class="mono">admin</span>)
        </button>
      </div>
    </div>
  </header>

  <main class="container">
    <!-- Page Header -->
    <div class="page-header">
      <div>
        <h1 class="page-title">Portfolio &amp; 5-Sleeve Institutional Telemetry</h1>
        <p class="page-desc">
          Nuremberg CPX22 (`2.31.150.0`) &middot; Real-time L2 Orderbook &amp; AMM Reserve Verification &middot;
          Last Tick: <span class="mono" id="last-sync-ts">Loading...</span>
        </p>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <span class="badge mono" id="regime-pill">Regime: RANGE_DISPERSION</span>
        <span class="badge badge-violet mono" id="swept-pill">Idle Swept: $2,643</span>
      </div>
    </div>

    <!-- Top 5 KPI Cards -->
    <div class="kpi-grid" id="kpi-grid"></div>

    <!-- Stacked 5-Sleeve Allocation Bar & Idle Cash Yield Sweep Strip -->
    <div class="card" style="margin-bottom:16px;padding:14px 16px;" id="alpha-strip"></div>

    <!-- 6-Tab Dedicated shadcn/ui Sleeve Architecture -->
    {tabs_section_html}
  </main>

<script>
{CHARTS_JS}

{TABS_LAYOUT_JS}

async function q5Logout() {{
  const endpoints = ['/sleeves/api/logout', '/api/logout'];
  for (const url of endpoints) {{
    try {{
      const r = await fetch(url, {{ method: 'POST', credentials: 'same-origin' }});
      if (r.status !== 404) break;
    }} catch (_) {{}}
  }}
  window.location.reload();
}}

async function refreshData() {{
  try {{
    const path = window.location.pathname || '/';
    const statusUrls = path.startsWith('/sleeves')
      ? ['/sleeves/api/status', '/api/v5/status', '/api/status']
      : ['/api/v5/status', '/sleeves/api/status', '/api/status'];

    let res = null;
    for (const url of statusUrls) {{
      try {{
        const candidate = await fetch(url, {{ credentials: 'same-origin' }});
        if (candidate.status === 401) {{
          window.location.reload();
          return;
        }}
        if (candidate.ok) {{
          res = candidate;
          break;
        }}
      }} catch (_) {{}}
    }}
    if (!res || !res.ok) return;

    const d = await res.json();

    const ws = d.ws_stream_telemetry || {{}};
    const wsTextEl = document.getElementById('ws-text');
    if (wsTextEl) {{
      if (ws.status === 'CONNECTED_SUBSECOND_PUSH') {{
        wsTextEl.textContent = `WS Push: ${{ws.events_per_second || 12.4}} ticks/s (${{(ws.l2_book_updates_received || 0).toLocaleString()}} L2 updates)`;
      }} else {{
        wsTextEl.textContent = 'WS Push: Active (<100ms)';
      }}
    }}

    const modeBadgeEl = document.getElementById('mode-badge');
    if (modeBadgeEl) {{
      modeBadgeEl.textContent = `${{d.mode || 'PAPER'}} MODE (v${{d.version || '5.0'}})`;
    }}

    const syncTsEl = document.getElementById('last-sync-ts');
    if (syncTsEl) {{
      syncTsEl.textContent = (ws.last_tick_utc || new Date().toISOString()).replace('T', ' ').slice(0, 19) + ' UTC';
    }}

    const g = d.production_hardening_guards || {{}};
    const zr = g.upgrade_4_zero_bridge_routing || {{}};
    const regimePillEl = document.getElementById('regime-pill');
    if (regimePillEl) {{
      regimePillEl.textContent = `Regime: ${{zr.active_regime || 'RANGE_DISPERSION'}}`;
    }}

    const ys = d.yield_sweep_state || {{}};
    const sweptPillEl = document.getElementById('swept-pill');
    if (sweptPillEl) {{
      sweptPillEl.textContent = `Idle Swept: $${{Number(ys.total_idle_cash_swept_usd || 0).toLocaleString()}} (+$${{Number(ys.combined_sleeve5_annual_yield_usd || 0).toFixed(0)}}/yr)`;
    }}

    refreshAllTabs(d);
  }} catch (err) {{
    console.error('Telemetry refresh error:', err);
  }}
}}

refreshData();
setInterval(refreshData, 2500);
</script>
</body>
</html>
"""


DASHBOARD_HTML = build_dashboard_html()


def get_live_portfolio_status() -> Dict[str, Any]:
    cfg = AppConfig()
    base_dir = os.path.dirname(os.path.abspath(__file__))
    state_path = os.path.join(base_dir, "data", "portfolio_state.json")
    if not os.path.exists(state_path):
        state_path = "data/portfolio_state.json"
    engine = CopyTradingEngine(state_path=state_path, config=cfg)
    return engine.get_portfolio_summary()


class DashboardHandler(BaseHTTPRequestHandler):
    auth_manager: AuthManager = default_auth_manager

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path.startswith("/metrics") or self.path.startswith("/sleeves/api/metrics"):
            if self.client_address[0] == "127.0.0.1" or self.auth_manager.is_authenticated(self):
                body = generate_prometheus_metrics(get_live_portfolio_status()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(401)
            self.end_headers()
            return

        self.auth_manager.handle_get(
            self,
            dashboard_html=DASHBOARD_HTML,
            status_payload_fn=get_live_portfolio_status,
        )

    def do_POST(self) -> None:
        self.auth_manager.handle_post(self)


def run_dashboard(host: str = "127.0.0.1", port: int = 8080) -> None:
    server = HTTPServer((host, port), DashboardHandler)
    print(f"V5.0 shadcn/ui 6-Tab Command Center listening on http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    host_addr = os.getenv("DASHBOARD_HOST", "127.0.0.1")
    port_num = int(os.getenv("DASHBOARD_PORT", "8080"))
    run_dashboard(host=host_addr, port=port_num)
