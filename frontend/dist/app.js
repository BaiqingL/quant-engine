import { escapeHtml } from './html.js';
import { bindChartEvents, fmtUsd, renderChart, setChartContext, setChartRange, setRawEquityHistory, } from './chart.js';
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
function isHftEntry(action) {
    const a = String(action || '').toUpperCase();
    return a.includes('BUY') || a.endsWith('_LONG') || a.endsWith('_SHORT') || a.endsWith('_ENTRY');
}
function fmtDuration(sec) {
    const s = Math.max(0, Math.round(sec));
    if (s < 60)
        return `${s}s`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    if (m < 60)
        return `${m}m ${rem}s`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
}
const KNOWN_TOKEN_TARGETS = {
    COGE: '8UQdy5sHMVWUWSHeA5B3ZuuAVNumjSLPXdf19MXcpump',
    three: 'FeMbDoX7R1Psc4GEcvJdsbNbZA3bfztcyDCatJVJpump',
    GATO: 'HsprHxBRgiVaQdRf3TnKNuZZtaX9JUSPgMFdAkk6pump',
    oCZHH8: 'oCZHH8HnEBCPipEGdEcP3f45pQAaM7nh7P6EkRPpump',
    '3kCHwH': '3kCHwHecYa3AMx6TjwS4f2LdyzezibxHhb9gaPFCpump',
    DESSA: '482b6s8n1P23H3q1p8w8Y9v2k3m4n5p6q7r8s9t0pump',
    NIO: '7SL2VnfYsChvog5oQY9Nmtqu1wceaMiQzWoqoLQpump',
    '4QDPF5': '4QDPF5TtNAKtU5p5pvcq9h9b44nRSikRzNrKzsUfLoat',
    '69LjZU': '69LjZUUzxj3Cb3Fxeo1X4QpYEQTboApkhXTysPpbpump',
    HODL: 'DKtofLM6bhb54GQy5YFSWQjQmGiZqAkjzkQJ1LTopump',
};
function renderTokenLink(symbol, poolAddress, tokenAddress) {
    const sym = (symbol || '').trim();
    if (!sym || sym === '-')
        return '<b>-</b>';
    const target = (poolAddress || tokenAddress || KNOWN_TOKEN_TARGETS[sym] || '').trim();
    const href = target
        ? `https://dexscreener.com/solana/${encodeURIComponent(target)}`
        : `https://dexscreener.com/solana?q=${encodeURIComponent(sym)}`;
    return `<a class="token-link" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer" title="View ${escapeHtml(sym)} market ticker on DexScreener"><b>${escapeHtml(sym)}</b><span class="token-link-arrow">↗</span></a>`;
}
function renderHftPositions(hfts) {
    return hfts.length
        ? hfts
            .map((h) => {
            const up = Number(h.unrealized_pnl_usd || 0);
            const holdSec = Number(h.hold_seconds || 0);
            const imp = Number(h.impulse_score ?? 0);
            const impClass = imp >= 80 ? 'badge-green' : 'badge-blue';
            const gain = Number(h.gain_pct || 0);
            const peak = Number(h.peak_gain_pct || 0);
            const symHtml = renderTokenLink(h.symbol || h.coin, h.pool_address, h.token_address);
            return `<tr>
      <td class="mono">${symHtml}</td>
      <td class="mono">${fmtUsd(h.remaining_cost_usd)}</td>
      <td class="mono">$${escapeHtml(h.entry_px_usd)}</td>
      <td class="mono">$${escapeHtml(h.current_px_usd)}</td>
      <td class="mono pos">$${escapeHtml(h.target_wave_tp_px_usd)}</td>
      <td class="mono neg">$${escapeHtml(h.stop_loss_px_usd)}</td>
      <td class="mono ${gain >= 0 ? 'pos' : 'neg'}">${gain >= 0 ? '+' : ''}${escapeHtml(h.gain_pct)}% <span style="color:var(--muted);">(${peak >= 0 ? '+' : ''}${escapeHtml(h.peak_gain_pct)}%)</span></td>
      <td class="mono">${fmtDuration(holdSec)}</td>
      <td><span class="badge ${impClass} mono">${imp.toFixed(1)}</span></td>
      <td class="mono ${up >= 0 ? 'pos' : 'neg'}\"><b>${fmtUsd(up, true)}</b></td>
    </tr>`;
        })
            .join('')
        : '<tr><td colspan="10" style="color:#a1a1aa;text-align:center;">No open positions — scanning live Solana pools</td></tr>';
}
export function applySnapshot(d) {
    if (!d || typeof d !== 'object' || d.error) {
        throw new Error('Snapshot unavailable');
    }
    const initialCapital = Number(d.initial_capital_usd ?? 10000);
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
    if (sc &&
        Number.isFinite(sc.net_profit_factor) &&
        Number.isFinite(sc.win_rate_pct) &&
        Number.isFinite(sc.payoff_ratio) &&
        Number.isFinite(sc.wave_tp_hit_rate_pct) &&
        Number.isFinite(sc.fee_drag_pct) &&
        Number.isFinite(sc.max_drawdown_pct) &&
        Number.isFinite(sc.ema_tick_latency_us)) {
        setText('sc-pf', `${sc.net_profit_factor.toFixed(2)}x`);
        setText('sc-wr', `${sc.win_rate_pct.toFixed(1)}% · ${sc.winning_exits} / ${sc.losing_exits}`);
        setText('sc-payoff', `+${fmtUsd(sc.avg_win_usd)} / -${fmtUsd(Math.abs(sc.avg_loss_usd))} (${sc.payoff_ratio.toFixed(2)}x)`);
        setText('sc-wavetp', `${sc.wave_tp_hit_rate_pct.toFixed(1)}% · ${sc.wave_tp_hits} / ${sc.completed_round_trips}`);
        setText('sc-feedrag', `${sc.fee_drag_pct.toFixed(0)}%`);
        setText('sc-dd', `-${fmtUsd(Math.abs(sc.max_drawdown_usd))} (${sc.max_drawdown_pct.toFixed(2)}%) · ${sc.ema_tick_latency_us.toFixed(2)} µs`);
    }
    else {
        for (const id of ['pf', 'wr', 'payoff', 'wavetp', 'feedrag', 'dd'])
            setText(`sc-${id}`, '—');
    }
    setText('kpi-equity', fmtUsd(eq));
    const cashUsd = Number(b.hft_cash_usd ?? initialCapital);
    setText('kpi-pnl', `Cash: ${fmtUsd(cashUsd)} · Base: ${fmtUsd(benchmarkEq)}`);
    const alphaEl = document.getElementById('kpi-alpha');
    if (alphaEl) {
        const pct = initialCapital ? (pnl / initialCapital) * 100 : 0;
        alphaEl.textContent = `${fmtUsd(alpha, true)} (${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%)`;
        alphaEl.className = 'kpi-val mono ' + (alpha >= 0 ? 'pos' : 'neg');
    }
    const grossPnl = Number(d.gross_pnl_before_fees_usd ?? (pnl + Number(d.total_fees_paid_usd || 0)));
    setText('kpi-benchmark', `Gross: ${fmtUsd(grossPnl, true)} · Fees: -${fmtUsd(d.total_fees_paid_usd || 0)}`);
    const hfts = d.hft_positions || [];
    const sensor = d.cross_chain_sensor || {};
    const solImp = Number(sensor.sol_perp_3s_impulse_pct || 0);
    const solObi = Number(sensor.sol_perp_l2_obi || 0);
    const solMid = Number(sensor.sol_mid_px_usd || 0);
    const regBadge = document.getElementById('sensor-status-badge');
    if (regBadge) {
        if (solImp <= -0.6 || solObi < -0.45) {
            regBadge.textContent = `SOL Veto (${solImp.toFixed(2)}% · OBI ${solObi.toFixed(2)})`;
            regBadge.className = 'badge badge-red';
        }
        else {
            regBadge.textContent = `SOL $${solMid > 0 ? solMid.toFixed(2) : '—'} · OBI ${solObi >= 0 ? '+' : ''}${solObi.toFixed(2)}`;
            regBadge.className = 'badge badge-green';
        }
    }
    const investedUsd = Number(b.hft_invested_usd || 0);
    setText('kpi-hft-eq', `${hfts.length} Open (${fmtUsd(investedUsd)})`);
    setText('kpi-hft-sub', `Open uPnL: ${fmtUsd(combUpnl, true)} · Cap: 100% (No Reserve)`);
    const eps = Number(d.ws_stream_telemetry?.events_per_second || 0);
    const procUs = (Number(d.ws_stream_telemetry?.last_tick_processing_ns || 0) / 1000).toFixed(2);
    const rttMs = Number(d.ws_stream_telemetry?.http_keepalive_latency_ms ??
        d.ws_stream_telemetry?.network_rtt_ms ??
        lastMeasuredRttMs ??
        0).toFixed(1);
    setText('kpi-sweep-eq', `${eps.toFixed(1)} ticks/s`);
    setText('kpi-spot-sub', `Rust: ${procUs} µs · RTT: ${rttMs} ms`);
    const allTrades = (d.trade_log || []).slice().reverse();
    setText('tab-hft-cnt', String(hfts.length));
    setText('tab-trade-cnt', String(allTrades.length));
    const chartSnapshot = JSON.stringify(d.equity_history || []);
    if (chartSnapshot !== lastChartSnapshot) {
        const hist = d.equity_history || [];
        setRawEquityHistory(hist);
        renderChart(hist);
        lastChartSnapshot = chartSnapshot;
    }
    const posEl = document.getElementById('overview-hft-tbody');
    if (posEl)
        posEl.innerHTML = renderHftPositions(hfts);
    const trades = allTrades.slice(0, 30);
    const tradesTbody = document.getElementById('trades-tbody');
    if (tradesTbody) {
        tradesTbody.innerHTML = trades.length
            ? trades
                .map((t) => {
                const isBuy = isHftEntry(t.action);
                const actBadge = isBuy
                    ? 'badge-blue'
                    : Number(t.realized_pnl_usd || 0) >= 0
                        ? 'badge-green'
                        : 'badge-red';
                const rp = isBuy
                    ? '—'
                    : t.realized_pnl_usd != null
                        ? fmtUsd(t.realized_pnl_usd, true)
                        : '-';
                const rpClass = isBuy || t.realized_pnl_usd == null
                    ? ''
                    : Number(t.realized_pnl_usd) >= 0
                        ? 'pos'
                        : 'neg';
                const fp = t.fee_paid_usd != null ? '-' + fmtUsd(t.fee_paid_usd) : '-';
                const asset = t.symbol || t.coin || '-';
                const assetHtml = renderTokenLink(asset, t.pool_address, t.token_address);
                const holdStr = t.hold_seconds != null ? fmtDuration(Number(t.hold_seconds)) : isBuy ? 'Entry' : '—';
                const detailStr = (t.reason ? escapeHtml(t.reason) : '') ||
                    (isBuy
                        ? `${fmtUsd(t.bullet_usd || 0)} @ $${escapeHtml(t.entry_px_usd || '-')} (Score ${escapeHtml(t.impulse_score ?? '-')})`
                        : t.proceeds_usd != null
                            ? `Proceeds: ${fmtUsd(t.proceeds_usd)}`
                            : '');
                return `<tr>
      <td class="mono">${escapeHtml((t.timestamp || '').replace('T', ' ').replace('Z', ''))}</td>
      <td class="mono">${assetHtml}</td>
      <td><span class="badge ${actBadge} mono">${escapeHtml(t.action || '')}</span></td>
      <td class="mono">${detailStr}</td>
      <td class="mono">${holdStr}</td>
      <td class="mono neg">${fp}</td>
      <td class="mono ${rpClass}"><b>${rp}</b></td>
    </tr>`;
            })
                .join('')
            : '<tr><td colspan="7" style="color:#a1a1aa;text-align:center;">No trades executed yet in this session</td></tr>';
    }
    setText('hft-refresh-status', `Updated ${new Date().toLocaleTimeString()}`);
}
function connectDashboard() {
    if (typeof WebSocket === 'undefined' || !window.location || !window.location.host)
        return;
    const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const status = document.getElementById('ws-status');
    const connectStart = typeof performance !== 'undefined' ? performance.now() : Date.now();
    try {
        dashboardSocket = new WebSocket(`${scheme}//${window.location.host}/ws`);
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
async function refresh() {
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
        const res = await fetch('/api/v5/status', {
            credentials: 'same-origin',
            signal: controller.signal,
        });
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
async function logout() {
    try {
        await fetch('/api/logout', { method: 'POST', credentials: 'same-origin' });
    }
    catch {
        // ignore network error
    }
    window.location.reload();
}
async function doLogin(e) {
    e.preventDefault();
    const uEl = document.getElementById('u');
    const pEl = document.getElementById('p');
    const errEl = document.getElementById('err');
    const u = (uEl?.value || '').trim();
    const p = pEl?.value || '';
    try {
        const r = await fetch('/api/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username: u, password: p }),
            credentials: 'same-origin',
        });
        if (r.ok) {
            window.location.assign('/');
            return;
        }
    }
    catch {
        // ignore network error
    }
    if (errEl) {
        errEl.style.display = 'block';
    }
}
function initDashboard() {
    if (typeof window !== 'undefined') {
        window.setChartRange = setChartRange;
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