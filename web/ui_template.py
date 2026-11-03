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
        <div class="kpi-label">Perps Engine ($5,000 Base)</div>
        <div class="kpi-val mono" id="kpi-perp-eq">$5,000.00</div>
        <div class="kpi-sub mono" id="kpi-perp-sub">0 Open · 0 Limits</div>
      </div>
      <div class="card">
        <div class="kpi-label">Spot Swing ($2.5k) + Solana HFT ($2.5k)</div>
        <div class="kpi-val mono" id="kpi-spot-eq">$5,000.00</div>
        <div class="kpi-sub mono" id="kpi-spot-sub">0 Swing · 0 HFT · $0 Swept</div>
      </div>
    </div>

    <!-- Equity Curve Chart -->
    <div class="card" style="margin-bottom: 20px;">
      <div class="section-title">Portfolio Equity vs. Hold $10,000 BTC</div>
      <div id="chart-box" style="width:100%; height:220px;"></div>
    </div>

    <!-- Clean 5-Tab Workspace -->
    <div class="tabs">
      <button class="tab-btn active" onclick="showTab('overview', this)">Overview</button>
      <button class="tab-btn" onclick="showTab('perps', this)">Perps Engine (<span id="tab-perp-cnt">0</span>)</button>
      <button class="tab-btn" onclick="showTab('spot', this)">Spot Swing (<span id="tab-spot-cnt">0</span>)</button>
      <button class="tab-btn" onclick="showTab('hft', this)">Solana HFT (<span id="tab-hft-cnt">0</span>)</button>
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

    <!-- Tab 4: Solana HFT Engine -->
    <section id="tab-hft" class="tab-panel">
      <div class="card">
        <div class="section-title">Open Solana Sub-Slot HFT Scalps (Jito Frankfurt 4.45ms · +8.5% Wave TP · 5m Max Hold)</div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Bullet Cost</th>
                <th>Entry Price</th>
                <th>Current Price</th>
                <th>Wave TP (+8.5%)</th>
                <th>Stop Loss (-3.8%)</th>
                <th>Gain %</th>
                <th>Hold (Sec)</th>
                <th>Impulse Score</th>
                <th>Unrealized PnL</th>
              </tr>
            </thead>
            <tbody id="hft-tbody"></tbody>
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

    document.getElementById('tab-perp-cnt').textContent = perps.length;
    document.getElementById('tab-spot-cnt').textContent = spots.length;
    document.getElementById('tab-hft-cnt').textContent = hfts.length;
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

    document.getElementById('hft-tbody').innerHTML = hfts.length ? hfts.map(h => {
      const up = Number(h.unrealized_pnl_usd || 0);
      return `<tr>
        <td class="mono"><b>${h.symbol}</b></td>
        <td class="mono">${fmtUsd(h.remaining_cost_usd)}</td>
        <td class="mono">$${h.entry_px_usd}</td>
        <td class="mono">$${h.current_px_usd}</td>
        <td class="mono">$${h.target_wave_tp_px_usd}</td>
        <td class="mono">$${h.stop_loss_px_usd}</td>
        <td class="mono ${h.gain_pct >= 0 ? 'pos' : 'neg'}">${h.gain_pct}%</td>
        <td class="mono">${Math.round(h.hold_seconds || 0)}s / 300s</td>
        <td class="mono">${h.impulse_score || 85}</td>
        <td class="mono ${up >= 0 ? 'pos' : 'neg'}"><b>${fmtUsd(up, true)}</b></td>
      </tr>`;
    }).join('') : '<tr><td colspan="10" style="color:#a1a1aa;text-align:center;">Scanning Solana Slot-0 Cabal & Jito Frankfurt HFT impulses...</td></tr>';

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
