import { escapeHtml } from './html.js';
import { bindChartEvents, fmtUsd, handleChartPointer, hideChartPointer, renderChart, setChartContext, setChartRange, setRawEquityHistory, } from './chart.js';
let dashboardSocket = null;
let reconnectTimer = null;
let refreshInFlight = false;
let lastChartSnapshot = null;
let lastMeasuredRttMs = null;
function setText(id, text) {
    const el = document.getElementById(id);
    if (el)
        el.textContent = text;
}
export function showTab(name, btn) {
    document.querySelectorAll('.tab-panel').forEach((el) => el.classList.remove('active'));
    document.querySelectorAll('.tab-btn').forEach((el) => el.classList.remove('active'));
    const panel = document.getElementById('tab-' + name);
    if (panel)
        panel.classList.add('active');
    if (btn)
        btn.classList.add('active');
}
export function isHftEntry(action) {
    const a = String(action || '').toUpperCase();
    return a.includes('BUY') || a.endsWith('_LONG') || a.endsWith('_SHORT') || a.endsWith('_ENTRY');
}
export function renderHftPositions(hfts) {
    return hfts.length
        ? hfts
            .map((h) => {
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
      <td class="mono">$${escapeHtml(h.entry_px_usd)}</td>
      <td class="mono">$${escapeHtml(h.current_px_usd)}</td>
      <td class="mono pos">$${escapeHtml(h.target_wave_tp_px_usd)}</td>
      <td class="mono neg">$${escapeHtml(h.stop_loss_px_usd)}</td>
      <td class="mono ${Number(h.gain_pct || 0) >= 0 ? 'pos' : 'neg'}">${escapeHtml(h.gain_pct)}%</td>
      <td class="mono">
        <div class="prog-cell">
          <span>${holdSec}s / ${maxHold}s</span>
          <div class="prog-track"><div class="prog-fill" style="width:${holdPct}%;background:${barCol};"></div></div>
        </div>
      </td>
      <td><span class="badge ${impClass} mono">${imp.toFixed(1)}</span></td>
      <td class="mono ${up >= 0 ? 'pos' : 'neg'}"><b>${fmtUsd(up, true)}</b></td>
    </tr>`;
        })
            .join('')
        : '<tr><td colspan="10" style="color:#a1a1aa;text-align:center;">No open HFT trades — scanning live Solana DEX pools (Processed Vault Oracle + Jito Frankfurt 4.31ms)</td></tr>';
}
export function renderHftHistory(hftTrades) {
    return hftTrades.length
        ? hftTrades
            .map((t) => {
            const isBuy = isHftEntry(t.action);
            const actBadge = isBuy
                ? 'badge-blue'
                : Number(t.realized_pnl_usd || 0) >= 0
                    ? 'badge-green'
                    : 'badge-red';
            const bulletOrEntry = isBuy
                ? `${fmtUsd(t.bullet_usd ?? 0)} @ $${escapeHtml(t.entry_px_usd || '-')} (Score ${escapeHtml(t.impulse_score ?? '-')})`
                : t.proceeds_usd != null
                    ? `Proceeds: ${fmtUsd(t.proceeds_usd)}`
                    : 'Wave / Runner Exit';
            const holdStr = t.hold_seconds != null ? `${Number(t.hold_seconds).toFixed(1)}s` : isBuy ? 'Entry' : '-';
            const fp = t.fee_paid_usd != null ? '-' + fmtUsd(t.fee_paid_usd) : '-';
            const rp = isBuy ? 'Entry' : t.realized_pnl_usd != null ? fmtUsd(t.realized_pnl_usd, true) : '-';
            const rpClass = isBuy || t.realized_pnl_usd == null ? '' : Number(t.realized_pnl_usd) >= 0 ? 'pos' : 'neg';
            return `<tr>
      <td class="mono">${escapeHtml((t.timestamp || '').replace('T', ' ').replace('Z', ''))}</td>
      <td class="mono"><b>${escapeHtml(t.symbol || t.coin || '-')}</b></td>
      <td><span class="badge ${actBadge} mono">${escapeHtml(t.action)}</span></td>
      <td class="mono">${bulletOrEntry}</td>
      <td class="mono">${holdStr}</td>
      <td class="mono neg">${fp}</td>
      <td class="mono ${rpClass}"><b>${rp}</b></td>
    </tr>`;
        })
            .join('')
        : '<tr><td colspan="7" style="color:#a1a1aa;text-align:center;">No HFT scalps executed yet in this session</td></tr>';
}
export function formatLatencyTelemetry(telemetry, rttOverrideMs) {
    const procNs = Number(telemetry?.last_tick_processing_ns ?? 0);
    const procUs = (procNs / 1000).toFixed(2);
    const flushNs = Number(telemetry?.io_uring_flush_ns ?? 0);
    const rttMs = Number(telemetry?.http_keepalive_latency_ms ?? telemetry?.network_rtt_ms ?? rttOverrideMs ?? 0);
    return `Rust: ${procNs}ns (${procUs}µs) · io_uring: ${flushNs}ns vs. RTT: ${rttMs.toFixed(2)}ms`;
}
export function applySnapshot(d) {
    if (!d || typeof d !== 'object' || d.error) {
        throw new Error('Snapshot unavailable');
    }
    const initialCapital = Number(d.initial_capital_usd ?? 15000);
    const eq = Number(d.total_equity_usd ?? initialCapital);
    const pnl = Number(d.net_pnl_usd || 0);
    const alpha = eq - initialCapital;
    const benchmarkEq = initialCapital;
    const combUpnl = Number(d.unrealized_hft_pnl_usd ?? 0);
    const b = d.balances || {};
    const combRpnl = Number(b.realized_pnl_usd ?? (pnl - combUpnl));
    setChartContext({
        initialCapital,
        unrealizedPnl: combUpnl,
        realizedPnl: combRpnl,
    });
    if (d.mode) {
        setText('mode-badge', String(d.mode));
    }
    const sc = d.quant_scorecard;
    if (sc) {
        setText('sc-pf', `${sc.net_profit_factor.toFixed(2)}x`);
        setText('sc-wr', `${sc.win_rate_pct.toFixed(1)}% · ${sc.winning_exits} / ${sc.losing_exits}`);
        setText('sc-payoff', `+${fmtUsd(sc.avg_win_usd)} / -${fmtUsd(Math.abs(sc.avg_loss_usd))} (${sc.payoff_ratio.toFixed(2)}x)`);
        setText('sc-wavetp', `${sc.wave_tp_hit_rate_pct.toFixed(1)}% · ${sc.wave_tp_hits} / ${sc.completed_round_trips}`);
        setText('sc-feedrag', `${sc.fee_drag_pct.toFixed(0)}%`);
        setText('sc-dd', `-${fmtUsd(sc.max_drawdown_usd)} (${sc.max_drawdown_pct.toFixed(2)}%) · ${sc.ema_tick_latency_us.toFixed(2)} µs`);
    }
    else {
        for (const id of ['pf', 'wr', 'payoff', 'wavetp', 'feedrag', 'dd'])
            setText(`sc-${id}`, '—');
    }
    setText('kpi-equity', fmtUsd(eq));
    const pnlEl = document.getElementById('kpi-pnl');
    if (pnlEl) {
        const pct = initialCapital ? (pnl / initialCapital) * 100 : 0;
        pnlEl.textContent = `Net: ${fmtUsd(pnl, true)} (${pct.toFixed(2)}%) · uPnL: ${fmtUsd(combUpnl, true)} · Fees: -${fmtUsd(d.total_fees_paid_usd || 0)}`;
        pnlEl.className = 'kpi-sub mono ' + (pnl >= 0 ? 'pos' : 'neg');
    }
    const alphaEl = document.getElementById('kpi-alpha');
    if (alphaEl) {
        alphaEl.textContent = fmtUsd(alpha, true);
        alphaEl.className = 'kpi-val mono ' + (alpha >= 0 ? 'pos' : 'neg');
    }
    setText('kpi-benchmark', `Hold Benchmark: ${fmtUsd(benchmarkEq)}`);
    setText('kpi-btc', `Hold Benchmark: ${fmtUsd(benchmarkEq)}`);
    const pods = d.strategy_pods || [];
    const hftPod = pods.find((p) => p.pod_id === 'HFT_ENGINE') || {};
    const hfts = d.hft_positions || [];
    const sensor = d.cross_chain_sensor || {};
    const solImp = Number(sensor.sol_perp_3s_impulse_pct || 0);
    const solObi = Number(sensor.sol_perp_l2_obi || 0);
    for (const badgeId of ['sensor-status-badge', 'duality-regime-badge']) {
        const regBadge = document.getElementById(badgeId);
        if (!regBadge)
            continue;
        if (solImp <= -0.6 || solObi < -0.45) {
            regBadge.textContent = `SOL Sensor Veto (3s: ${solImp.toFixed(2)}% · OBI: ${solObi.toFixed(2)})`;
            regBadge.className = 'badge badge-red';
        }
        else {
            regBadge.textContent = `Solana Jito HFT Active (SOL 3s: ${solImp >= 0 ? '+' : ''}${solImp.toFixed(2)}% · OBI: ${solObi >= 0 ? '+' : ''}${solObi.toFixed(2)})`;
            regBadge.className = 'badge badge-green';
        }
    }
    const hftEq = Number(b.hft_cash_usd ?? 0) +
        Number(b.hft_invested_usd || 0) +
        Number(hftPod.unrealized_pnl_usd || 0);
    setText('kpi-hft-eq', fmtUsd(hftEq));
    setText('kpi-perp-eq', fmtUsd(hftEq));
    const hftSubText = `${hfts.length} Open Scalps · ${fmtUsd(b.hft_cash_usd ?? 0)} Cash`;
    setText('kpi-hft-sub', hftSubText);
    setText('kpi-perp-sub', hftSubText);
    const swept = Number(d.yield_sweep_state?.total_idle_cash_swept_usd ?? b.idle_cash_swept_total_usd ?? 0);
    const accruedYield = Number(b.accrued_yield_usd ?? b.accrued_funding_and_carry_usd ?? 0);
    const latencyStr = formatLatencyTelemetry(d.ws_stream_telemetry, lastMeasuredRttMs);
    setText('kpi-sweep-eq', fmtUsd(swept));
    setText('kpi-spot-eq', fmtUsd(swept));
    setText('kpi-sweep-sub', `Modeled sweep (70% Kamino · 30% JitoSOL) · Yield: +${fmtUsd(accruedYield)}`);
    setText('kpi-spot-sub', latencyStr);
    const allTrades = (d.trade_log || []).slice().reverse();
    const hftTrades = allTrades.filter((t) => t.engine === 'HFT_ENGINE');
    setText('tab-hft-cnt', hfts.length > 0 ? `${hfts.length} Open` : hftTrades.length > 0 ? `${hftTrades.length} Fills` : '0');
    setText('tab-trade-cnt', String(allTrades.length));
    const chartSnapshot = JSON.stringify(d.equity_history || []);
    if (chartSnapshot !== lastChartSnapshot) {
        const hist = d.equity_history || [];
        setRawEquityHistory(hist);
        renderChart(hist);
        lastChartSnapshot = chartSnapshot;
    }
    const podsTbody = document.getElementById('pods-tbody');
    if (podsTbody) {
        podsTbody.innerHTML = pods
            .map((p) => {
            const np = Number(p.net_pnl_usd || 0);
            const rp = Number(p.realized_pnl_usd || 0);
            const up = Number(p.unrealized_pnl_usd || 0);
            return `<tr>
      <td><b>${escapeHtml(p.short_name)}</b></td>
      <td>${escapeHtml(p.market)}</td>
      <td class="mono">${fmtUsd(p.allocated_capital_usd)}</td>
      <td class="mono">${fmtUsd(p.current_equity_usd)}</td>
      <td class="mono ${rp >= 0 ? 'pos' : 'neg'}">${fmtUsd(rp, true)}</td>
      <td class="mono ${up >= 0 ? 'pos' : 'neg'}">${fmtUsd(up, true)}</td>
      <td class="mono neg">-${fmtUsd(p.fees_paid_usd)}</td>
      <td class="mono ${np >= 0 ? 'pos' : 'neg'}"><b>${fmtUsd(np, true)}</b></td>
      <td class="mono">${escapeHtml(p.open_positions_count)}</td>
    </tr>`;
        })
            .join('');
    }
    const posHtml = renderHftPositions(hfts);
    for (const id of ['hft-tbody', 'overview-hft-tbody']) {
        const el = document.getElementById(id);
        if (el)
            el.innerHTML = posHtml;
    }
    const histHtml = renderHftHistory(hftTrades);
    for (const id of ['hft-history-tbody', 'overview-hft-history-tbody']) {
        const el = document.getElementById(id);
        if (el)
            el.innerHTML = histHtml;
    }
    const trades = allTrades.slice(0, 25);
    const tradesTbody = document.getElementById('trades-tbody');
    if (tradesTbody) {
        tradesTbody.innerHTML = trades.length
            ? trades
                .map((t) => {
                const rp = t.realized_pnl_usd != null ? fmtUsd(t.realized_pnl_usd, true) : '-';
                const fp = t.fee_paid_usd != null ? '-' + fmtUsd(t.fee_paid_usd) : '-';
                const asset = t.symbol || t.coin || '-';
                const detailStr = (t.reason ? escapeHtml(t.reason) : '') ||
                    (t.hold_seconds != null
                        ? `Hold: ${escapeHtml(t.hold_seconds)}s`
                        : t.impulse_score != null
                            ? `Bullet: ${fmtUsd(t.bullet_usd || 140)} · Score: ${escapeHtml(t.impulse_score)}`
                            : '');
                return `<tr>
      <td class="mono">${escapeHtml((t.timestamp || '').replace('T', ' ').replace('Z', ''))}</td>
      <td><span class="badge">${escapeHtml(t.engine || '')}</span></td>
      <td class="mono">${escapeHtml(t.action || '')}</td>
      <td class="mono"><b>${escapeHtml(asset)}</b></td>
      <td class="mono neg">${fp}</td>
      <td class="mono ${Number(t.realized_pnl_usd || 0) >= 0 ? 'pos' : 'neg'}">${rp}</td>
      <td>${detailStr}</td>
    </tr>`;
            })
                .join('')
            : '<tr><td colspan="7" style="color:#a1a1aa;text-align:center;">Clean slate — waiting for next Solana DEX + Jito Frankfurt HFT execution</td></tr>';
    }
    setText('hft-refresh-status', `Updated ${new Date().toLocaleTimeString()}`);
}
export function connectDashboard() {
    if (typeof WebSocket === 'undefined' || !window.location || !window.location.host)
        return;
    const path = (window.location.pathname || '').startsWith('/sleeves') ? '/sleeves/ws' : '/ws';
    const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const status = document.getElementById('ws-status');
    const connectStart = typeof performance !== 'undefined' ? performance.now() : Date.now();
    try {
        dashboardSocket = new WebSocket(`${scheme}//${window.location.host}${path}`);
    }
    catch {
        if (status)
            status.textContent = 'HTTP fallback';
        reconnectTimer = setTimeout(connectDashboard, 2000);
        reconnectTimer?.unref?.();
        return;
    }
    const socket = dashboardSocket;
    socket.onopen = () => {
        const now = typeof performance !== 'undefined' ? performance.now() : Date.now();
        lastMeasuredRttMs = Math.max(0.1, now - connectStart);
        if (status)
            status.textContent = 'Live WebSocket';
    };
    socket.onmessage = (event) => {
        if (socket !== dashboardSocket)
            return;
        try {
            const payload = JSON.parse(event.data);
            applySnapshot(payload);
        }
        catch {
            setText('hft-refresh-status', 'Snapshot unavailable — showing last snapshot');
            if (socket.readyState === 1)
                socket.close();
        }
    };
    socket.onerror = () => {
        if (socket.readyState === 1)
            socket.close();
    };
    socket.onclose = () => {
        if (socket !== dashboardSocket)
            return;
        if (status)
            status.textContent = 'HTTP fallback · reconnecting';
        if (reconnectTimer !== null)
            clearTimeout(reconnectTimer);
        reconnectTimer = setTimeout(connectDashboard, 2000);
        reconnectTimer?.unref?.();
        void refresh();
    };
}
export async function refresh() {
    if (refreshInFlight ||
        typeof fetch === 'undefined' ||
        !window.location ||
        !window.location.host ||
        (dashboardSocket && dashboardSocket.readyState === 1)) {
        return;
    }
    refreshInFlight = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    timeout?.unref?.();
    const t0 = typeof performance !== 'undefined' ? performance.now() : Date.now();
    try {
        const url = (window.location.pathname || '').startsWith('/sleeves')
            ? '/sleeves/api/status'
            : '/api/v5/status';
        const res = await fetch(url, { credentials: 'same-origin', signal: controller.signal });
        const t1 = typeof performance !== 'undefined' ? performance.now() : Date.now();
        lastMeasuredRttMs = Math.max(0.1, t1 - t0);
        if (res.status === 401) {
            window.location.reload();
            return;
        }
        if (!res.ok)
            throw new Error(`Status HTTP ${res.status}`);
        const d = (await res.json());
        if (!dashboardSocket || dashboardSocket.readyState !== 1) {
            applySnapshot(d);
        }
    }
    catch {
        setText('hft-refresh-status', 'Refresh failed — showing last snapshot');
    }
    finally {
        clearTimeout(timeout);
        refreshInFlight = false;
    }
}
export async function logout() {
    for (const url of ['/sleeves/api/logout', '/api/logout']) {
        try {
            await fetch(url, { method: 'POST', credentials: 'same-origin' });
        }
        catch {
            // ignore network error on fallback endpoint
        }
    }
    window.location.reload();
}
export async function doLogin(e) {
    e.preventDefault();
    const uEl = document.getElementById('u');
    const pEl = document.getElementById('p');
    const errEl = document.getElementById('err');
    const u = (uEl?.value || '').trim();
    const p = pEl?.value || '';
    for (const url of ['/sleeves/api/login', '/api/login']) {
        try {
            const r = await fetch(url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ username: u, password: p }),
                credentials: 'same-origin',
            });
            if (r.ok) {
                window.location.assign(window.location.pathname.startsWith('/sleeves') ? '/sleeves' : '/');
                return;
            }
        }
        catch {
            // try next login endpoint
        }
    }
    if (errEl) {
        errEl.style.display = 'block';
    }
}
export function initDashboard() {
    if (typeof window !== 'undefined') {
        window.showTab = showTab;
        window.setChartRange = setChartRange;
        window.renderChart = renderChart;
        window.handleChartPointer = handleChartPointer;
        window.hideChartPointer = hideChartPointer;
        window.applySnapshot = applySnapshot;
        window.connectDashboard = connectDashboard;
        window.refresh = refresh;
        window.logout = logout;
        window.doLogin = doLogin;
    }
    if (typeof document !== 'undefined' && document.getElementById('chart-box')) {
        bindChartEvents();
        connectDashboard();
        void refresh();
        const timer = setInterval(() => {
            void refresh();
        }, 1000);
        timer?.unref?.();
    }
}
initDashboard();
//# sourceMappingURL=app.js.map