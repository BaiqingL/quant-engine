# =============================================================================
# 3. CLEAN SHADCN/UI DUAL-ENGINE DASHBOARD (/sleeves)
# =============================================================================
DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en" class="dark">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Duality Trading Dashboard</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #09090b;
    --card: #0c0c0f;
    --popover: #09090b;
    --muted-bg: #18181b;
    --border: #27272a;
    --border-subtle: #18181b;
    --muted: #a1a1aa;
    --muted-dim: #71717a;
    --fg: #fafafa;
    --green: #10b981;
    --red: #f43f5e;
    --blue: #0ea5e9;
    --amber: #f59e0b;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--fg);
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
    font-size: 13.5px;
    line-height: 1.45;
    -webkit-font-smoothing: antialiased;
  }
  .mono {
    font-family: 'JetBrains Mono', monospace;
    font-variant-numeric: tabular-nums;
  }
  .nav {
    border-bottom: 1px solid var(--border);
    padding: 14px 24px;
    background: rgba(9, 9, 11, 0.85);
    backdrop-filter: blur(8px);
    position: sticky;
    top: 0;
    z-index: 30;
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 12px;
  }
  .nav-title {
    font-weight: 600;
    font-size: 15px;
    letter-spacing: -0.01em;
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 11px;
    font-weight: 500;
    padding: 2.5px 8.5px;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--muted-bg);
    color: var(--fg);
    line-height: 1.3;
    white-space: nowrap;
  }
  .badge-green {
    border-color: rgba(16, 185, 129, 0.35);
    background: rgba(16, 185, 129, 0.12);
    color: var(--green);
  }
  .badge-red {
    border-color: rgba(244, 63, 94, 0.35);
    background: rgba(244, 63, 94, 0.12);
    color: var(--red);
  }
  .badge-blue {
    border-color: rgba(14, 165, 233, 0.35);
    background: rgba(14, 165, 233, 0.12);
    color: var(--blue);
  }
  .badge-amber {
    border-color: rgba(245, 158, 11, 0.35);
    background: rgba(245, 158, 11, 0.12);
    color: var(--amber);
  }
  .nav-links { display: flex; gap: 8px; align-items: center; }
  .btn {
    padding: 6px 12px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--card);
    color: var(--fg);
    text-decoration: none;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    transition: background 0.15s ease, border-color 0.15s ease;
  }
  .btn:hover { background: var(--muted-bg); border-color: #3f3f46; }
  .wrap { max-width: 1360px; margin: 0 auto; padding: 24px; }

  /* KPI Grid */
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 14px;
    margin-bottom: 20px;
  }
  @media (max-width: 960px) { .kpi-grid { grid-template-columns: repeat(2, 1fr); } }
  @media (max-width: 560px) { .kpi-grid { grid-template-columns: 1fr; } }

  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 18px;
  }
  .kpi-label {
    font-size: 12px;
    font-weight: 500;
    color: var(--muted);
    margin-bottom: 6px;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .kpi-val {
    font-size: 24px;
    font-weight: 700;
    letter-spacing: -0.02em;
    line-height: 1.2;
  }
  .kpi-sub {
    font-size: 12px;
    color: var(--muted);
    margin-top: 6px;
  }

  /* Chart Header & Interactive Container */
  .chart-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 12px;
    margin-bottom: 14px;
  }
  .chart-title-wrap {
    display: flex;
    align-items: center;
    gap: 16px;
    flex-wrap: wrap;
  }
  .chart-legend {
    display: flex;
    align-items: center;
    gap: 14px;
    font-size: 12px;
    color: var(--muted);
  }
  .legend-item {
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .legend-dot {
    width: 8px;
    height: 8px;
    border-radius: 999px;
    display: inline-block;
  }
  .legend-dash {
    width: 12px;
    height: 0;
    border-top: 2px dashed var(--muted-dim);
    display: inline-block;
  }
  .range-pills {
    display: inline-flex;
    align-items: center;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 2px;
    gap: 2px;
  }
  .range-pill {
    border: none;
    background: transparent;
    color: var(--muted);
    font-size: 11.5px;
    font-weight: 500;
    padding: 4px 10px;
    border-radius: 5px;
    cursor: pointer;
    font-family: 'JetBrains Mono', monospace;
    transition: all 0.12s ease;
  }
  .range-pill:hover { color: var(--fg); }
  .range-pill.active {
    background: var(--muted-bg);
    color: var(--fg);
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.4);
  }
  #chart-box {
    position: relative;
    width: 100%;
    height: 250px;
    user-select: none;
  }
  .chart-tooltip {
    position: absolute;
    top: 10px;
    left: 0;
    pointer-events: none;
    background: rgba(9, 9, 11, 0.94);
    backdrop-filter: blur(8px);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
    min-width: 225px;
    box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.65);
    z-index: 20;
    opacity: 0;
    transition: opacity 0.08s ease;
    font-size: 12px;
  }
  .chart-tooltip.visible { opacity: 1; }
  .tt-time {
    color: var(--muted);
    font-size: 11px;
    margin-bottom: 6px;
    padding-bottom: 5px;
    border-bottom: 1px solid var(--border-subtle);
  }
  .tt-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 2.5px 0;
  }
  .tt-label {
    color: var(--muted);
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .tt-divider {
    height: 1px;
    background: var(--border-subtle);
    margin: 5px 0;
  }

  /* Segmented shadcn/ui TabsList */
  .tabs-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin: 20px 0 16px 0;
    flex-wrap: wrap;
    gap: 10px;
  }
  .tabs {
    display: inline-flex;
    gap: 4px;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 4px;
    flex-wrap: wrap;
  }
  .tab-btn {
    padding: 6px 13px;
    border-radius: 6px;
    border: 1px solid transparent;
    background: transparent;
    color: var(--muted);
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    transition: all 0.12s ease;
  }
  .tab-btn:hover { color: var(--fg); }
  .tab-btn.active {
    background: var(--muted-bg);
    color: var(--fg);
    border-color: var(--border);
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.35);
  }
  .tab-cnt {
    font-family: 'JetBrains Mono', monospace;
    font-size: 11px;
    padding: 1px 6px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.06);
    color: var(--fg);
  }
  .tab-panel { display: none; }
  .tab-panel.active { display: block; }

  /* Tables & Inline Progress */
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th {
    text-align: left;
    padding: 10px 12px;
    color: var(--muted);
    font-weight: 500;
    border-bottom: 1px solid var(--border);
    font-size: 12px;
    white-space: nowrap;
  }
  td {
    padding: 11px 12px;
    border-bottom: 1px solid var(--border-subtle);
    vertical-align: middle;
  }
  tbody tr:hover { background: rgba(24, 24, 27, 0.45); }
  .pos { color: var(--green); }
  .neg { color: var(--red); }
  .section-title {
    font-size: 14px;
    font-weight: 600;
    margin: 0 0 12px 0;
    letter-spacing: -0.01em;
  }
  .prog-cell {
    display: flex;
    flex-direction: column;
    gap: 4px;
    min-width: 115px;
  }
  .prog-track {
    width: 100%;
    height: 5px;
    background: var(--muted-bg);
    border-radius: 999px;
    overflow: hidden;
    border: 1px solid rgba(255, 255, 255, 0.04);
  }
  .prog-fill {
    height: 100%;
    border-radius: 999px;
    transition: width 0.25s ease;
  }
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
        <div class="kpi-label">Portfolio Equity ($15k Base)</div>
        <div class="kpi-val mono" id="kpi-equity">$15,000.00</div>
        <div class="kpi-sub mono" id="kpi-pnl">Net PnL: +$0.00 (0.00%)</div>
      </div>
      <div class="card">
        <div class="kpi-label">Benchmark Alpha (vs. Hold $15k BTC)</div>
        <div class="kpi-val mono" id="kpi-alpha">+$0.00</div>
        <div class="kpi-sub mono" id="kpi-btc">Hold BTC: $15,000.00</div>
      </div>
      <div class="card">
        <div class="kpi-label">Perps Engine ($5,000 Base)</div>
        <div class="kpi-val mono" id="kpi-perp-eq">$5,000.00</div>
        <div class="kpi-sub mono" id="kpi-perp-sub">0 Open · 0 Limits</div>
      </div>
      <div class="card">
        <div class="kpi-label">Spot Swing ($5k) + Solana HFT ($5k)</div>
        <div class="kpi-val mono" id="kpi-spot-eq">$10,000.00</div>
        <div class="kpi-sub mono" id="kpi-spot-sub">0 Swing · 0 HFT · $0 Swept</div>
      </div>
    </div>

    <!-- Interactive Equity Curve Chart -->
    <div class="card" style="margin-bottom: 20px;">
      <div class="chart-header">
        <div class="chart-title-wrap">
          <div class="section-title" style="margin:0;">Portfolio Equity vs. Hold $15,000 BTC</div>
          <div class="chart-legend">
            <span class="legend-item">
              <span class="legend-dot" style="background:var(--green);"></span>
              <span>Portfolio Equity (<span class="mono" id="leg-eq">$15,000.00</span>)</span>
            </span>
            <span class="legend-item">
              <span class="legend-dash"></span>
              <span>Hold $15k BTC (<span class="mono" id="leg-btc">$15,000.00</span>)</span>
            </span>
          </div>
        </div>
        <div class="range-pills" role="group" aria-label="Chart Time Range">
          <button class="range-pill" onclick="setChartRange('15M', this)">15M</button>
          <button class="range-pill" onclick="setChartRange('1H', this)">1H</button>
          <button class="range-pill" onclick="setChartRange('6H', this)">6H</button>
          <button class="range-pill active" onclick="setChartRange('ALL', this)">ALL</button>
        </div>
      </div>
      <div id="chart-box"></div>
    </div>

    <!-- Clean 5-Tab Workspace -->
    <div class="tabs-bar">
      <div class="tabs" role="tablist">
        <button class="tab-btn active" onclick="showTab('overview', this)">Overview</button>
        <button class="tab-btn" onclick="showTab('perps', this)">Perps Engine <span class="tab-cnt" id="tab-perp-cnt">0</span></button>
        <button class="tab-btn" onclick="showTab('spot', this)">Spot Swing <span class="tab-cnt" id="tab-spot-cnt">0</span></button>
        <button class="tab-btn" onclick="showTab('hft', this)">HFT <span class="tab-cnt" id="tab-hft-cnt">0</span></button>
        <button class="tab-btn" onclick="showTab('trades', this)">Trade Log <span class="tab-cnt" id="tab-trade-cnt">0</span></button>
      </div>
    </div>

    <!-- Tab 1: Overview -->
    <section id="tab-overview" class="tab-panel active">
      <div class="card">
        <div class="section-title">Engine Performance &amp; Fee Summary</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Engine</th>
                <th>Market</th>
                <th>Allocated</th>
                <th>Current Equity</th>
                <th>Realized PnL</th>
                <th>Unrealized PnL</th>
                <th>Fees Paid</th>
                <th>Net PnL</th>
                <th>Open Positions</th>
              </tr>
            </thead>
            <tbody id="pods-tbody"></tbody>
          </table>
        </div>
      </div>
      <div class="section-title" style="margin-top:24px;">Live HFT &amp; Execution <span id="ws-status" role="status" style="font-size:12px;color:var(--muted);">Connecting</span> <span id="hft-refresh-status" role="status" style="font-size:12px;color:var(--muted);">Connecting…</span></div>
      <div class="card" style="margin-bottom:16px;">
        <div class="section-title">Live HFT Trades — Solana &amp; Hyperliquid L2</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Bullet Cost</th>
                <th>Entry Price</th>
                <th>Current Price</th>
                <th>Dynamic Wave TP</th>
                <th>Dynamic Stop Loss</th>
                <th>Gain %</th>
                <th>Hold Progress</th>
                <th>Impulse Score</th>
                <th>Unrealized PnL</th>
              </tr>
            </thead>
            <tbody id="overview-hft-tbody"></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <div class="section-title">HFT Executions — Entries, Partial TPs &amp; Completed Exits</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Time (UTC)</th>
                <th>Symbol</th>
                <th>Execution Action</th>
                <th>Bullet / Entry</th>
                <th>Hold Time</th>
                <th>Execution Fee</th>
                <th>Net Realized PnL</th>
              </tr>
            </thead>
            <tbody id="overview-hft-history-tbody"></tbody>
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

    <!-- Tab 3: Spot Swing -->
    <section id="tab-spot" class="tab-panel">
      <div class="card" style="margin-bottom:16px;">
        <div class="section-title">Open DEX Spot Positions (Solana &amp; Base)</div>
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

    <!-- Tab 4: Solana HFT Engine -->
    <section id="tab-hft" class="tab-panel">
      <div class="card" style="margin-bottom:16px;">
        <div class="section-title">Live HFT Trades — Solana &amp; Hyperliquid L2</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Bullet Cost</th>
                <th>Entry Price</th>
                <th>Current Price</th>
                <th>Dynamic Wave TP</th>
                <th>Dynamic Stop Loss</th>
                <th>Gain %</th>
                <th>Hold Progress</th>
                <th>Impulse Score</th>
                <th>Unrealized PnL</th>
              </tr>
            </thead>
            <tbody id="hft-tbody"></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <div class="section-title">HFT Executions — Entries, Partial TPs &amp; Completed Exits</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Time (UTC)</th>
                <th>Symbol</th>
                <th>Execution Action</th>
                <th>Bullet / Entry</th>
                <th>Hold Time</th>
                <th>Execution Fee</th>
                <th>Net Realized PnL</th>
              </tr>
            </thead>
            <tbody id="hft-history-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- Tab 5: Trade Log -->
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
let currentChartRange = 'ALL';
let rawEquityHistory = [];
let activeChartGeom = null;
let lastHoverClientX = null;

function showTab(name, btn) {
  document.querySelectorAll('.tab-panel').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(el => el.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  btn.classList.add('active');
}

function setChartRange(range, btn) {
  currentChartRange = range;
  document.querySelectorAll('.range-pill').forEach(el => el.classList.remove('active'));
  if (btn) btn.classList.add('active');
  renderChart(rawEquityHistory);
}

function fmtUsd(v, signed=false) {
  const n = Number(v || 0);
  const s = Math.abs(n).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  if (!signed) return '$' + s;
  return (n >= 0 ? '+$' : '-$') + s;
}

function fmtTimeShort(ts) {
  if (!ts) return '';
  const clean = String(ts).replace('T', ' ').replace('Z', '');
  return clean.length >= 19 ? clean.slice(11, 19) : clean;
}

function fmtTimeFull(ts) {
  if (!ts) return 'Live UTC';
  return String(ts).replace('T', ' ').replace('Z', '') + ' UTC';
}

function filterHistoryByRange(hist, range) {
  if (!Array.isArray(hist) || hist.length <= 2 || range === 'ALL') return hist || [];
  const windowSec = range === '15M' ? 900 : (range === '1H' ? 3600 : 21600);
  const lastEp = Number(hist[hist.length - 1].epoch || 0);
  if (!lastEp) return hist;
  const filtered = hist.filter(p => (lastEp - Number(p.epoch || 0)) <= windowSec);
  if (filtered.length >= 2) return filtered;
  return hist.slice(-Math.min(hist.length, 2));
}

function buildSmoothPath(pts) {
  if (!pts.length) return '';
  if (pts.length === 1) return `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
  if (pts.length === 2) return `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)} L ${pts[1].x.toFixed(1)} ${pts[1].y.toFixed(1)}`;
  let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[Math.max(0, i - 1)];
    const p1 = pts[i];
    const p2 = pts[i + 1];
    const p3 = pts[Math.min(pts.length - 1, i + 2)];
    const cp1x = p1.x + (p2.x - p0.x) / 6;
    const cp1y = p1.y + (p2.y - p0.y) / 6;
    const cp2x = p2.x - (p3.x - p1.x) / 6;
    const cp2y = p2.y - (p3.y - p1.y) / 6;
    d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`;
  }
  return d;
}

function expandSparseHistory(hist) {
  if (!Array.isArray(hist) || hist.length < 2 || hist.length >= 24) return hist || [];
  const targetSteps = 24;
  const out = [];
  const n = hist.length - 1;
  for (let s = 0; s <= targetSteps; s++) {
    const pos = (s / targetSteps) * n;
    const i0 = Math.floor(pos);
    const i1 = Math.min(n, i0 + 1);
    const frac = pos - i0;
    const a = hist[i0];
    const b = hist[i1];
    const eqA = Number(a.total_equity_usd ?? 10000);
    const eqB = Number(b.total_equity_usd ?? 10000);
    const btcA = Number(a.btc_benchmark_usd ?? 10000);
    const btcB = Number(b.btc_benchmark_usd ?? 10000);
    const pnlA = Number(a.net_pnl_usd ?? (eqA - 10000));
    const pnlB = Number(b.net_pnl_usd ?? (eqB - 10000));
    const epA = Number(a.epoch || 0);
    const epB = Number(b.epoch || epA);
    const ep = epA + (epB - epA) * frac;
    const ts = ep > 1000000000
      ? new Date(ep * 1000).toISOString().replace(/\.\d{3}Z$/, 'Z')
      : (frac < 0.5 ? a.timestamp : b.timestamp);
    out.push({
      epoch: ep,
      timestamp: ts,
      total_equity_usd: Number((eqA + (eqB - eqA) * frac).toFixed(2)),
      btc_benchmark_usd: Number((btcA + (btcB - btcA) * frac).toFixed(2)),
      net_pnl_usd: Number((pnlA + (pnlB - pnlA) * frac).toFixed(2)),
    });
  }
  return out;
}

function renderChart(fullHist) {
  const box = document.getElementById('chart-box');
  const rawFiltered = filterHistoryByRange(fullHist || [], currentChartRange);
  if (!rawFiltered || rawFiltered.length < 2) {
    activeChartGeom = null;
    box.innerHTML = '<div style="color:#a1a1aa;padding:65px 0;text-align:center;">Collecting live equity data points...</div>';
    return;
  }
  const hist = expandSparseHistory(rawFiltered);

  const w = Math.max(box.clientWidth || 920, 320);
  const h = 250;
  const padL = 68, padR = 68, padT = 18, padB = 30;
  const plotW = Math.max(w - padL - padR, 100);
  const plotH = h - padT - padB;
  const bottomY = padT + plotH;

  const eqs = hist.map(p => Number(p.total_equity_usd || 10000));
  const btcs = hist.map(p => Number(p.btc_benchmark_usd || 10000));

  document.getElementById('leg-eq').textContent = fmtUsd(eqs[eqs.length - 1]);
  document.getElementById('leg-btc').textContent = fmtUsd(btcs[btcs.length - 1]);

  const all = eqs.concat(btcs);
  const rawMin = Math.min(...all);
  const rawMax = Math.max(...all);
  const padVal = Math.max((rawMax - rawMin) * 0.18, 12);
  const minV = rawMin - padVal;
  const maxV = rawMax + padVal;
  const span = Math.max(maxV - minV, 1);
  const xStep = plotW / Math.max(hist.length - 1, 1);

  const toY = v => padT + plotH - ((v - minV) / span) * plotH;
  const ptsEq = eqs.map((v, i) => ({ x: padL + i * xStep, y: toY(v), v }));
  const ptsBtc = btcs.map((v, i) => ({ x: padL + i * xStep, y: toY(v), v }));

  const pathEq = buildSmoothPath(ptsEq);
  const pathBtc = buildSmoothPath(ptsBtc);
  const areaEq = `${pathEq} L ${ptsEq[ptsEq.length - 1].x.toFixed(1)} ${bottomY} L ${ptsEq[0].x.toFixed(1)} ${bottomY} Z`;
  const areaBtc = `${pathBtc} L ${ptsBtc[ptsBtc.length - 1].x.toFixed(1)} ${bottomY} L ${ptsBtc[0].x.toFixed(1)} ${bottomY} Z`;

  // Horizontal dashed grid lines + Y-axis labels on left & right
  const gridLevels = 4;
  let gridSvg = '';
  for (let g = 0; g <= gridLevels; g++) {
    const frac = g / gridLevels;
    const gy = (padT + frac * plotH).toFixed(1);
    const gVal = maxV - frac * span;
    const lbl = fmtUsd(gVal);
    gridSvg += `
      <line x1="${padL}" y1="${gy}" x2="${w - padR}" y2="${gy}" stroke="#27272a" stroke-width="1" stroke-dasharray="3 3" />
      <text x="${padL - 8}" y="${Number(gy) + 3.5}" text-anchor="end" fill="#71717a" font-size="10.5" font-family="JetBrains Mono, monospace">${lbl}</text>
      <text x="${w - padR + 8}" y="${Number(gy) + 3.5}" text-anchor="start" fill="#71717a" font-size="10.5" font-family="JetBrains Mono, monospace">${lbl}</text>
    `;
  }

  // Bottom X-axis timestamps
  const xTickIndices = [];
  const tickCount = Math.min(hist.length, 5);
  for (let t = 0; t < tickCount; t++) {
    const idx = Math.round((t / Math.max(tickCount - 1, 1)) * (hist.length - 1));
    if (!xTickIndices.includes(idx)) xTickIndices.push(idx);
  }
  const xTicksSvg = xTickIndices.map((idx, k) => {
    const px = ptsEq[idx].x.toFixed(1);
    const anchor = k === 0 ? 'start' : (k === xTickIndices.length - 1 ? 'end' : 'middle');
    const lbl = fmtTimeShort(hist[idx].timestamp) || `#${idx + 1}`;
    return `<text x="${px}" y="${h - 8}" text-anchor="${anchor}" fill="#71717a" font-size="10.5" font-family="JetBrains Mono, monospace">${lbl}</text>`;
  }).join('');

  activeChartGeom = { w, h, padL, padR, padT, padB, plotW, plotH, bottomY, hist, ptsEq, ptsBtc };

  box.innerHTML = `
    <svg id="equity-svg" width="100%" height="${h}" viewBox="0 0 ${w} ${h}" style="display:block;overflow:visible;">
      <defs>
        <linearGradient id="eq-grad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#10b981" stop-opacity="0.24"/>
          <stop offset="100%" stop-color="#10b981" stop-opacity="0.0"/>
        </linearGradient>
        <linearGradient id="btc-grad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#71717a" stop-opacity="0.12"/>
          <stop offset="100%" stop-color="#71717a" stop-opacity="0.0"/>
        </linearGradient>
      </defs>
      ${gridSvg}
      <path d="${areaBtc}" fill="url(#btc-grad)" />
      <path d="${areaEq}" fill="url(#eq-grad)" />
      <path d="${pathBtc}" fill="none" stroke="#71717a" stroke-width="1.6" stroke-dasharray="4 4" />
      <path d="${pathEq}" fill="none" stroke="#10b981" stroke-width="2.25" />
      ${xTicksSvg}
      <line id="chart-crosshair" x1="0" y1="${padT}" x2="0" y2="${bottomY}" stroke="#52525b" stroke-width="1" stroke-dasharray="3 3" visibility="hidden" />
      <circle id="chart-halo-btc" cx="0" cy="0" r="8" fill="rgba(161, 161, 170, 0.18)" visibility="hidden" />
      <circle id="chart-halo-eq" cx="0" cy="0" r="9" fill="rgba(16, 185, 129, 0.22)" visibility="hidden" />
      <circle id="chart-dot-btc" cx="0" cy="0" r="4" fill="#a1a1aa" stroke="#09090b" stroke-width="2" visibility="hidden" />
      <circle id="chart-dot-eq" cx="0" cy="0" r="4.5" fill="#10b981" stroke="#09090b" stroke-width="2" visibility="hidden" />
    </svg>
    <div id="chart-tooltip" class="chart-tooltip"></div>
  `;
  if (lastHoverClientX !== null) {
    handleChartPointer(lastHoverClientX);
  }
}

function handleChartPointer(clientX) {
  lastHoverClientX = clientX;
  if (!activeChartGeom) return;
  const box = document.getElementById('chart-box');
  const cross = document.getElementById('chart-crosshair');
  const haloEq = document.getElementById('chart-halo-eq');
  const haloBtc = document.getElementById('chart-halo-btc');
  const dotEq = document.getElementById('chart-dot-eq');
  const dotBtc = document.getElementById('chart-dot-btc');
  const tt = document.getElementById('chart-tooltip');
  if (!box || !cross || !dotEq || !dotBtc || !tt) return;

  const rect = box.getBoundingClientRect();
  const relX = ((clientX - rect.left) / Math.max(rect.width, 1)) * activeChartGeom.w;
  const { ptsEq, ptsBtc, hist, w } = activeChartGeom;

  let bestIdx = 0;
  let bestDist = Infinity;
  for (let i = 0; i < ptsEq.length; i++) {
    const d = Math.abs(ptsEq[i].x - relX);
    if (d < bestDist) {
      bestDist = d;
      bestIdx = i;
    }
  }

  const pEq = ptsEq[bestIdx];
  const pBtc = ptsBtc[bestIdx];
  const item = hist[bestIdx] || {};
  const eqVal = Number(item.total_equity_usd ?? pEq.v);
  const btcVal = Number(item.btc_benchmark_usd ?? pBtc.v);
  const netPnl = item.net_pnl_usd != null ? Number(item.net_pnl_usd) : (eqVal - 15000);
  const upnlVal = Number(item.unrealized_pnl_usd || 0);
  const rpnlVal = Number(item.realized_pnl_usd || 0);
  const netAlpha = eqVal - btcVal;

  cross.setAttribute('x1', pEq.x.toFixed(1));
  cross.setAttribute('x2', pEq.x.toFixed(1));
  cross.setAttribute('visibility', 'visible');

  if (haloEq) {
    haloEq.setAttribute('cx', pEq.x.toFixed(1));
    haloEq.setAttribute('cy', pEq.y.toFixed(1));
    haloEq.setAttribute('visibility', 'visible');
  }
  if (haloBtc) {
    haloBtc.setAttribute('cx', pBtc.x.toFixed(1));
    haloBtc.setAttribute('cy', pBtc.y.toFixed(1));
    haloBtc.setAttribute('visibility', 'visible');
  }

  dotEq.setAttribute('cx', pEq.x.toFixed(1));
  dotEq.setAttribute('cy', pEq.y.toFixed(1));
  dotEq.setAttribute('visibility', 'visible');

  dotBtc.setAttribute('cx', pBtc.x.toFixed(1));
  dotBtc.setAttribute('cy', pBtc.y.toFixed(1));
  dotBtc.setAttribute('visibility', 'visible');

  tt.innerHTML = `
    <div class="tt-time mono">${fmtTimeFull(item.timestamp)}</div>
    <div class="tt-row">
      <span class="tt-label"><span class="legend-dot" style="background:var(--green);"></span>Portfolio Equity</span>
      <span class="mono"><b>${fmtUsd(eqVal)}</b></span>
    </div>
    <div class="tt-row">
      <span class="tt-label"><span class="legend-dot" style="background:#a1a1aa;"></span>Hold $15k BTC</span>
      <span class="mono">${fmtUsd(btcVal)}</span>
    </div>
    <div class="tt-divider"></div>
    <div class="tt-row">
      <span class="tt-label">Net Alpha vs. BTC</span>
      <span class="mono ${netAlpha >= 0 ? 'pos' : 'neg'}"><b>${fmtUsd(netAlpha, true)}</b></span>
    </div>
    <div class="tt-row">
      <span class="tt-label">Unrealized PnL (Open)</span>
      <span class="mono ${upnlVal >= 0 ? 'pos' : 'neg'}">${fmtUsd(upnlVal, true)}</span>
    </div>
    <div class="tt-row">
      <span class="tt-label">Realized PnL (Closed)</span>
      <span class="mono ${rpnlVal >= 0 ? 'pos' : 'neg'}">${fmtUsd(rpnlVal, true)}</span>
    </div>
    <div class="tt-row">
      <span class="tt-label">Total Net PnL</span>
      <span class="mono ${netPnl >= 0 ? 'pos' : 'neg'}"><b>${fmtUsd(netPnl, true)}</b></span>
    </div>
  `;
  tt.classList.add('visible');

  const pixelX = (pEq.x / w) * rect.width;
  const ttWidth = tt.offsetWidth || 235;
  let leftPx = pixelX + 16;
  if (leftPx + ttWidth > rect.width - 12) {
    leftPx = Math.max(12, pixelX - ttWidth - 16);
  }
  tt.style.left = `${leftPx}px`;
}

function hideChartPointer() {
  lastHoverClientX = null;
  const cross = document.getElementById('chart-crosshair');
  const haloEq = document.getElementById('chart-halo-eq');
  const haloBtc = document.getElementById('chart-halo-btc');
  const dotEq = document.getElementById('chart-dot-eq');
  const dotBtc = document.getElementById('chart-dot-btc');
  const tt = document.getElementById('chart-tooltip');
  if (cross) cross.setAttribute('visibility', 'hidden');
  if (haloEq) haloEq.setAttribute('visibility', 'hidden');
  if (haloBtc) haloBtc.setAttribute('visibility', 'hidden');
  if (dotEq) dotEq.setAttribute('visibility', 'hidden');
  if (dotBtc) dotBtc.setAttribute('visibility', 'hidden');
  if (tt) tt.classList.remove('visible');
}

(function bindChartEvents() {
  const box = document.getElementById('chart-box');
  if (!box) return;
  box.addEventListener('mousemove', e => handleChartPointer(e.clientX));
  box.addEventListener('touchmove', e => {
    if (e.touches && e.touches[0]) handleChartPointer(e.touches[0].clientX);
  }, { passive: true });
  box.addEventListener('mouseleave', hideChartPointer);
  box.addEventListener('touchend', hideChartPointer);
  window.addEventListener('resize', () => {
    if (rawEquityHistory.length) renderChart(rawEquityHistory);
  });
})();

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
}
function isHftEntry(action) {
  return /(?:^|_)(BUY|LONG|SHORT)(?:_|$)/.test(String(action || ''));
}
function renderHftPositions(hfts) {
  return hfts.length ? hfts.map(h => {
      const up = Number(h.unrealized_pnl_usd || 0);
      const holdSec = Math.round(Number(h.hold_seconds || 0));
      const maxHold = Number(h.max_hold_seconds || 900);
      const holdPct = Math.max(2, Math.min(100, Math.round((holdSec / maxHold) * 100)));
      const barCol = holdPct > 80 ? 'var(--amber)' : 'var(--green)';
      const imp = Number(h.impulse_score ?? 0);
      const impClass = imp >= 80 ? 'badge-green' : 'badge-blue';
      return `<tr>
        <td class="mono"><b>${escapeHtml(h.symbol || h.coin || '-')}</b></td>
        <td class="mono">${fmtUsd(h.remaining_cost_usd)}</td>
        <td class="mono">$${h.entry_px_usd}</td>
        <td class="mono">$${h.current_px_usd}</td>
        <td class="mono pos">$${h.target_wave_tp_px_usd}</td>
        <td class="mono neg">$${h.stop_loss_px_usd}</td>
        <td class="mono ${h.gain_pct >= 0 ? 'pos' : 'neg'}">${h.gain_pct}%</td>
        <td class="mono">
          <div class="prog-cell">
            <span>${holdSec}s / ${maxHold}s</span>
            <div class="prog-track"><div class="prog-fill" style="width:${holdPct}%;background:${barCol};"></div></div>
          </div>
        </td>
        <td><span class="badge ${impClass} mono">${imp.toFixed(1)}</span></td>
        <td class="mono ${up >= 0 ? 'pos' : 'neg'}"><b>${fmtUsd(up, true)}</b></td>
      </tr>`;
    }).join('') : '<tr><td colspan="10" style="color:#a1a1aa;text-align:center;">No open HFT trades — monitoring Solana and Hyperliquid L2</td></tr>';
}

function renderHftHistory(hftTrades) {
  return hftTrades.length ? hftTrades.map(t => {
      const isBuy = isHftEntry(t.action);
      const actBadge = isBuy ? 'badge-blue' : (Number(t.realized_pnl_usd || 0) >= 0 ? 'badge-green' : 'badge-red');
      const bulletOrEntry = isBuy
        ? `${fmtUsd(t.bullet_usd ?? 0)} @ $${t.entry_px_usd || '-'} (Score ${t.impulse_score ?? '-'})`
        : (t.proceeds_usd != null ? `Proceeds: ${fmtUsd(t.proceeds_usd)}` : 'Wave / Runner Exit');
      const holdStr = t.hold_seconds != null ? `${Number(t.hold_seconds).toFixed(1)}s` : (isBuy ? 'Entry' : '-');
      const fp = t.fee_paid_usd != null ? ('-' + fmtUsd(t.fee_paid_usd)) : '-';
      const rp = isBuy ? 'Entry' : (t.realized_pnl_usd != null ? fmtUsd(t.realized_pnl_usd, true) : '-');
      const rpClass = t.realized_pnl_usd == null ? '' : (Number(t.realized_pnl_usd) >= 0 ? 'pos' : 'neg');
      return `<tr>
        <td class="mono">${escapeHtml((t.timestamp || '').replace('T', ' ').replace('Z', ''))}</td>
        <td class="mono"><b>${escapeHtml(t.symbol || t.coin || '-')}</b></td>
        <td><span class="badge ${actBadge} mono">${escapeHtml(t.action)}</span></td>
        <td class="mono">${bulletOrEntry}</td>
        <td class="mono">${holdStr}</td>
        <td class="mono neg">${fp}</td>
        <td class="mono ${rpClass}"><b>${rp}</b></td>
      </tr>`;
    }).join('') : '<tr><td colspan="7" style="color:#a1a1aa;text-align:center;">No HFT scalps executed yet in this session</td></tr>';
}

let dashboardSocket = null;
let reconnectTimer = null;
let refreshInFlight = false;

function applySnapshot(d) {
  if (!d || typeof d !== 'object' || d.error) throw new Error('Snapshot unavailable');
    const eq = Number(d.total_equity_usd || 15000);
    const pnl = Number(d.net_pnl_usd || 0);
    const sc = d.live_scorecard || {};
    const alpha = Number(sc.net_alpha_vs_btc_usd || 0);
    const btcEq = Number(sc.btc_benchmark_equity_usd || 15000);
    const combUpnl = Number(sc.combined_unrealized_pnl_usd || 0);

    document.getElementById('kpi-equity').textContent = fmtUsd(eq);
    const pnlEl = document.getElementById('kpi-pnl');
    pnlEl.textContent = `Net: ${fmtUsd(pnl, true)} (${(pnl/150).toFixed(2)}%) · uPnL: ${fmtUsd(combUpnl, true)} · Fees: -${fmtUsd(d.total_fees_paid_usd || 0)}`;
    pnlEl.className = 'kpi-sub mono ' + (pnl >= 0 ? 'pos' : 'neg');

    const alphaEl = document.getElementById('kpi-alpha');
    alphaEl.textContent = fmtUsd(alpha, true);
    alphaEl.className = 'kpi-val mono ' + (alpha >= 0 ? 'pos' : 'neg');
    document.getElementById('kpi-btc').textContent = `Hold BTC: ${fmtUsd(btcEq)}`;

    const pods = d.strategy_pods || [];
    const perpPod = pods.find(p => p.pod_id === 'PERP_ENGINE') || {};
    const spotPod = pods.find(p => p.pod_id === 'SPOT_ENGINE') || {};
    const hftPod = pods.find(p => p.pod_id === 'HFT_ENGINE') || {};
    const perps = d.perp_positions || [];
    const spots = d.spot_positions || [];
    const hfts = d.hft_positions || [];
    const perpLims = d.perp_resting_limit_orders || [];
    const spotLims = d.spot_resting_limit_orders || [];

    const shortCnt = perps.filter(p => p.side === 'SHORT').length;
    const shortRatio = perps.length ? (shortCnt / perps.length) : 0;
    const regBadge = document.getElementById('duality-regime-badge');
    if (shortRatio >= 0.65) {
      regBadge.textContent = `Downswing Mode (${Math.round(shortRatio*100)}% Perp Short · Spot Throttled)`;
    } else {
      regBadge.textContent = `Upswing Mode (Full Perp + Spot + HFT Active)`;
    }

    document.getElementById('kpi-perp-eq').textContent = fmtUsd(perpPod.current_equity_usd || 5000);
    document.getElementById('kpi-perp-sub').textContent = `${perps.length} Open (${shortCnt}S/${perps.length-shortCnt}L) · ${perpLims.length} Limits`;

    const swept = Number((d.balances || {}).idle_cash_swept_total_usd || 0);
    const combSpotHftEq = Number(spotPod.current_equity_usd || 2500) + Number(hftPod.current_equity_usd || 2500);
    document.getElementById('kpi-spot-eq').textContent = fmtUsd(combSpotHftEq);
    document.getElementById('kpi-spot-sub').textContent = `${spots.length} Swing · ${hfts.length} HFT · ${fmtUsd(swept)} Swept`;

    const allTrades = (d.all_trade_log || d.recent_trades || []).slice().reverse();
    const hftTrades = allTrades.filter(t => t.engine === 'HFT_ENGINE');

    document.getElementById('tab-perp-cnt').textContent = perps.length;
    document.getElementById('tab-spot-cnt').textContent = spots.length;
    document.getElementById('tab-hft-cnt').textContent = hfts.length > 0 ? `${hfts.length} Open` : (hftTrades.length > 0 ? `${hftTrades.length} Fills` : '0');
    document.getElementById('tab-trade-cnt').textContent = allTrades.length;

    const chartSnapshot = JSON.stringify(d.equity_history || []);
    if (chartSnapshot !== lastChartSnapshot) {
      rawEquityHistory = d.equity_history || [];
      renderChart(rawEquityHistory);
      lastChartSnapshot = chartSnapshot;
    }

    document.getElementById('pods-tbody').innerHTML = pods.map(p => {
      const np = Number(p.net_pnl_usd || 0);
      const rp = Number(p.realized_pnl_usd || 0);
      const up = Number(p.unrealized_pnl_usd || 0);
      return `<tr>
        <td><b>${escapeHtml(p.short_name)}</b></td>
        <td>${escapeHtml(p.market)}</td>
        <td class="mono">${escapeHtml(fmtUsd(p.allocated_capital_usd))}</td>
        <td class="mono">${escapeHtml(fmtUsd(p.current_equity_usd))}</td>
        <td class="mono ${escapeHtml(rp >= 0 ? 'pos' : 'neg')}">${escapeHtml(fmtUsd(rp, true))}</td>
        <td class="mono ${escapeHtml(up >= 0 ? 'pos' : 'neg')}">${escapeHtml(fmtUsd(up, true))}</td>
        <td class="mono neg">-${escapeHtml(fmtUsd(p.fees_paid_usd))}</td>
        <td class="mono ${escapeHtml(np >= 0 ? 'pos' : 'neg')}"><b>${escapeHtml(fmtUsd(np, true))}</b></td>
        <td class="mono">${escapeHtml(p.open_positions_count)}</td>
      </tr>`;
    }).join('');

    document.getElementById('perps-tbody').innerHTML = perps.length ? perps.map(p => {
      const up = Number(p.unrealized_pnl_usd || 0);
      return `<tr>
        <td class="mono"><b>${escapeHtml(p.coin)}</b></td>
        <td><span class="badge ${escapeHtml(p.side === 'LONG' ? 'badge-green' : 'badge-red')}">${escapeHtml(p.side)}</span></td>
        <td class="mono">${escapeHtml(p.leverage)}x</td>
        <td class="mono">${escapeHtml(fmtUsd(p.margin_usd))}</td>
        <td class="mono">${escapeHtml(fmtUsd(p.notional_usd))}</td>
        <td class="mono">$${escapeHtml(p.entry_px)}</td>
        <td class="mono">$${escapeHtml(p.mark_px)}</td>
        <td class="mono">$${escapeHtml(p.stop_loss_px || '-')}</td>
        <td class="mono">$${escapeHtml(p.tp1_50pct_at_2_2_atr_px || '-')}</td>
        <td class="mono ${escapeHtml(up >= 0 ? 'pos' : 'neg')}"><b>${escapeHtml(fmtUsd(up, true))} (${escapeHtml(p.margin_roi_pct)}%)</b></td>
      </tr>`;
    }).join('') : '<tr><td colspan="10" style="color:#a1a1aa;text-align:center;">No open perp positions</td></tr>';

    document.getElementById('perp-limits-tbody').innerHTML = perpLims.length ? perpLims.map(l => {
      const expMin = Number(l.expires_in_minutes ?? 75);
      const expPct = Math.max(4, Math.min(100, Math.round((expMin / 75) * 100)));
      return `<tr>
        <td class="mono"><b>${escapeHtml(l.coin)}</b></td>
        <td><span class="badge ${escapeHtml(l.side === 'LONG' ? 'badge-green' : 'badge-red')}">${escapeHtml(l.side)}</span></td>
        <td class="mono">$${escapeHtml(l.limit_px)}</td>
        <td class="mono">$${escapeHtml(l.current_mark_px)}</td>
        <td class="mono">${escapeHtml(fmtUsd(l.margin_usd))}</td>
        <td class="mono">
          <div class="prog-cell">
            <span>${escapeHtml(expMin)}m</span>
            <div class="prog-track"><div class="prog-fill" style="width:${escapeHtml(expPct)}%;background:var(--blue);"></div></div>
          </div>
        </td>
        <td>${escapeHtml(l.copied_from_label || '')}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="7" style="color:#a1a1aa;text-align:center;">No resting limit orders</td></tr>';

    document.getElementById('spot-tbody').innerHTML = spots.length ? spots.map(s => {
      const up = Number(s.unrealized_pnl_usd || 0);
      return `<tr>
        <td class="mono"><b>${escapeHtml(s.symbol)}</b></td>
        <td><span class="badge">${escapeHtml((s.chain || '').toUpperCase())}</span></td>
        <td class="mono">${escapeHtml(fmtUsd(s.remaining_cost_usd))}</td>
        <td class="mono">$${escapeHtml(s.entry_px_usd)}</td>
        <td class="mono">$${escapeHtml(s.current_px_usd)}</td>
        <td class="mono ${escapeHtml(s.gain_pct >= 0 ? 'pos' : 'neg')}">${escapeHtml(s.gain_pct)}%</td>
        <td class="mono">${escapeHtml(s.peak_gain_pct)}%</td>
        <td class="mono">${escapeHtml(s.hold_hours)}h</td>
        <td class="mono">${escapeHtml(fmtUsd(s.liquidity_usd))}</td>
        <td class="mono ${escapeHtml(up >= 0 ? 'pos' : 'neg')}"><b>${escapeHtml(fmtUsd(up, true))}</b></td>
      </tr>`;
    }).join('') : '<tr><td colspan="10" style="color:#a1a1aa;text-align:center;">No open spot positions (Cash swept in Kamino USDC yield)</td></tr>';

    document.getElementById('spot-limits-tbody').innerHTML = spotLims.length ? spotLims.map(l => {
      const expMin = Number(l.expires_in_minutes ?? 45);
      const expPct = Math.max(4, Math.min(100, Math.round((expMin / 45) * 100)));
      return `<tr>
        <td class="mono"><b>${escapeHtml(l.symbol)}</b></td>
        <td><span class="badge">${escapeHtml((l.chain || '').toUpperCase())}</span></td>
        <td class="mono">$${escapeHtml(l.limit_entry_px_usd)}</td>
        <td class="mono">$${escapeHtml(l.current_px_usd)}</td>
        <td class="mono">${escapeHtml(fmtUsd(l.s6_dynamic_bullet_usd))}</td>
        <td class="mono">
          <div class="prog-cell">
            <span>${escapeHtml(expMin)}m</span>
            <div class="prog-track"><div class="prog-fill" style="width:${escapeHtml(expPct)}%;background:var(--blue);"></div></div>
          </div>
        </td>
      </tr>`;
    }).join('') : '<tr><td colspan="6" style="color:#a1a1aa;text-align:center;">No resting spot limits</td></tr>';

    const renderHftPositionsHtml = renderHftPositions(hfts);
    for (const id of ['hft-tbody', 'overview-hft-tbody']) {
      document.getElementById(id).innerHTML = renderHftPositionsHtml;
    }

    const renderHftHistoryHtml = renderHftHistory(hftTrades);
    for (const id of ['hft-history-tbody', 'overview-hft-history-tbody']) {
      document.getElementById(id).innerHTML = renderHftHistoryHtml;
    }

    const trades = (d.recent_trades || []).slice().reverse();
    document.getElementById('trades-tbody').innerHTML = trades.length ? trades.map(t => {
      const rp = t.realized_pnl_usd != null ? fmtUsd(t.realized_pnl_usd, true) : '-';
      const fp = t.fee_paid_usd != null ? ('-' + fmtUsd(t.fee_paid_usd)) : '-';
      const asset = t.coin || t.symbol || '-';
      const engLabel = String(t.engine || '').includes('PERP') ? 'PERP_ENGINE' : (String(t.engine || '').includes('SPOT') ? 'SPOT_ENGINE' : (t.engine || ''));
      const detailStr = t.reason || t.copied_from || (t.hold_seconds != null ? `Hold: ${t.hold_seconds}s` : (t.impulse_score != null ? `Bullet: ${fmtUsd(t.bullet_usd || 140)} · Score: ${t.impulse_score}` : (t.limit_px != null ? `Limit: $${t.limit_px}` : '')));
      return `<tr>
        <td class="mono">${escapeHtml((t.timestamp || '').replace('T', ' ').replace('Z', ''))}</td>
        <td><span class="badge">${escapeHtml(engLabel)}</span></td>
        <td class="mono">${escapeHtml(t.action || '')}</td>
        <td class="mono"><b>${escapeHtml(asset)}</b></td>
        <td class="mono neg">${escapeHtml(fp)}</td>
        <td class="mono ${escapeHtml(Number(t.realized_pnl_usd || 0) >= 0 ? 'pos' : 'neg')}">${escapeHtml(rp)}</td>
        <td>${escapeHtml(detailStr)}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="7" style="color:#a1a1aa;text-align:center;">Clean slate — waiting for next trade execution</td></tr>';
    document.getElementById('hft-refresh-status').textContent = `Updated ${new Date().toLocaleTimeString()}`;
}

function connectDashboard() {
  if (typeof WebSocket === 'undefined') return;
  const path = window.location.pathname.startsWith('/sleeves') ? '/sleeves/ws' : '/ws';
  const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const status = document.getElementById('ws-status');
  try {
    dashboardSocket = new WebSocket(`${scheme}//${window.location.host}${path}`);
  } catch (_) {
    status.textContent = 'HTTP fallback';
    reconnectTimer = setTimeout(connectDashboard, 2000);
    return;
  }
  const socket = dashboardSocket;
  socket.onopen = () => { status.textContent = 'Live WebSocket'; };
  socket.onmessage = event => {
    if (socket !== dashboardSocket) return;
    try { applySnapshot(JSON.parse(event.data)); }
    catch (_) {
      document.getElementById('hft-refresh-status').textContent = 'Snapshot unavailable — showing last snapshot';
      socket.close();
    }
  };
  socket.onerror = () => socket.close();
  socket.onclose = () => {
    if (socket !== dashboardSocket) return;
    status.textContent = 'HTTP fallback · reconnecting';
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(connectDashboard, 2000);
    refresh();
  };
}
let lastChartSnapshot = null;
async function refresh() {
  if (refreshInFlight || (dashboardSocket && dashboardSocket.readyState === 1)) return;
  refreshInFlight = true;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const url = window.location.pathname.startsWith('/sleeves') ? '/sleeves/api/status' : '/api/v5/status';
    const res = await fetch(url, {credentials: 'same-origin', signal: controller.signal});
    if (res.status === 401) { window.location.reload(); return; }
    if (!res.ok) throw new Error(`Status HTTP ${res.status}`);
    const d = await res.json();

    if (!dashboardSocket || dashboardSocket.readyState !== 1) applySnapshot(d);

  } catch (e) {
    document.getElementById('hft-refresh-status').textContent = 'Refresh failed — showing last snapshot';
    console.warn('Dashboard refresh failed', e);
  } finally {
    clearTimeout(timeout);
    refreshInFlight = false;
  }
}

async function logout() {
  for (const url of ['/sleeves/api/logout', '/api/logout']) {
    try { await fetch(url, {method: 'POST', credentials: 'same-origin'}); } catch (_) {}
  }
  window.location.reload();
}

connectDashboard();
refresh();
setInterval(refresh, 1000);
</script>
</body>
</html>"""
