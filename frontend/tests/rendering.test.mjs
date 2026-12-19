import assert from 'node:assert/strict';
import { test } from 'node:test';
import { escapeHtml } from '../dist/html.js';
import { renderChart, handleChartPointer, setChartContext } from '../dist/chart.js';
import { applySnapshot, setScannerFilter, setTradeFilter } from '../dist/app.js';
import { computeDeskNumbers } from '../dist/positions.js';

test('trading headlines retain losses while modeled accrual and reported totals are separate', () => {
  const ids = ['kpi-equity', 'kpi-alpha', 'kpi-pnl', 'kpi-benchmark', 'kpi-trading-fees',
    'kpi-reported-total', 'kpi-modeled-accrual'];
  const elements = new Map(ids.map(id => [id, { textContent: '', className: '' }]));
  globalThis.document = {
    getElementById(id) { return elements.get(id) ?? null; },
    querySelectorAll() { return []; },
  };
  try {
    const snapshot = {
      initial_capital_usd: 10000, total_equity_usd: 10040, net_pnl_usd: 40,
      trading_equity_usd: 9890, trading_net_pnl_usd: -110,
      total_fees_paid_usd: 12, unrealized_hft_pnl_usd: -10,
      balances: { hft_cash_usd: 9650, hft_invested_usd: 200, profit_reserve_usd: 50,
        realized_pnl_usd: -100, sweep_cash_usd: 150, accrued_yield_usd: 5 },
    };
    applySnapshot(snapshot);
    assert.equal(elements.get('kpi-equity').textContent, '$9,890.00');
    assert.equal(elements.get('kpi-alpha').textContent, '-$110.00 (-1.10%)');
    assert.equal(elements.get('kpi-alpha').className, 'kpi-val mono neg');
    assert.equal(elements.get('kpi-benchmark').textContent, 'Realized -$100.00 · Open -$10.00');
    assert.equal(elements.get('kpi-trading-fees').textContent, 'Retained fees $12.00');
    assert.equal(elements.get('kpi-modeled-accrual').textContent, 'Modeled carry accrual +$5.00');
    assert.equal(elements.get('kpi-reported-total').textContent, 'Reported total $10,040.00 · includes modeled sweep');
    applySnapshot({ ...snapshot, total_equity_usd: 10041,
      balances: { ...snapshot.balances, accrued_yield_usd: 6, sweep_cash_usd: 151 } });
    assert.equal(elements.get('kpi-alpha').textContent, '-$110.00 (-1.10%)');
    assert.equal(elements.get('kpi-equity').textContent, '$9,890.00');

    // Old summaries derive trading values from finite ledger evidence.
    delete snapshot.trading_equity_usd;
    delete snapshot.trading_net_pnl_usd;
    applySnapshot(snapshot);
    assert.equal(elements.get('kpi-equity').textContent, '$9,890.00');
    assert.equal(elements.get('kpi-alpha').textContent, '-$110.00 (-1.10%)');
    applySnapshot({ initial_capital_usd: 10000, balances: { profit_reserve_usd: 50 },
      strategy_pods: [{ pod_id: 'HFT_ENGINE', current_equity_usd: 9840, net_pnl_usd: -110,
        realized_pnl_usd: -100, unrealized_pnl_usd: -10 }] });
    assert.equal(elements.get('kpi-equity').textContent, '$9,890.00');
    assert.equal(elements.get('kpi-alpha').textContent, '-$110.00 (-1.10%)');

    for (const missing of [{}, { trading_net_pnl_usd: null, trading_equity_usd: null },
      { trading_net_pnl_usd: NaN, trading_equity_usd: Infinity },
      { net_pnl_usd: 50, total_equity_usd: 10050 },
      { balances: { realized_pnl_usd: -10, hft_cash_usd: 9990 } }]) {
      applySnapshot(missing);
      assert.equal(elements.get('kpi-equity').textContent, '—');
      assert.equal(elements.get('kpi-alpha').textContent, '—');
      assert.equal(elements.get('kpi-alpha').className, 'kpi-val mono');
    }
    applySnapshot({ initial_capital_usd: 10000, trading_net_pnl_usd: 0, trading_equity_usd: 10000 });
    assert.equal(elements.get('kpi-alpha').textContent, '+$0.00 (+0.00%)');
  } finally { delete globalThis.document; }
});

test('recorded chart components require point evidence and preserve recorded total values', () => {
  const elements = new Map();
  for (const id of ['chart-box', 'chart-tooltip', 'chart-crosshair', 'chart-dot-eq', 'chart-dot-benchmark']) {
    elements.set(id, { innerHTML: '', textContent: '', clientWidth: 920, offsetWidth: 235, style: {},
      classList: { add() {}, remove() {} }, setAttribute() {},
      getBoundingClientRect() { return { left: 0, width: 920 }; } });
  }
  globalThis.document = { getElementById(id) { return elements.get(id) ?? null; } };
  try {
    setChartContext({ initialCapital: 10000, realizedPnl: 0, unrealizedPnl: 0 });
    const history = [0, 1].map(epoch => ({ epoch, total_equity_usd: 10050, net_pnl_usd: 50 }));
    renderChart(history);
    handleChartPointer(920);
    let tooltip = elements.get('chart-tooltip').innerHTML;
    assert(tooltip.includes('Recorded Portfolio Equity'));
    assert(tooltip.includes('$10,050.00'));
    assert(tooltip.includes('Recorded Total Net PnL'));
    assert(!tooltip.includes('Recorded Realized PnL'));
    assert(!tooltip.includes('Recorded Open PnL'));
    assert(!tooltip.includes('Net Alpha'));
    const recorded = history.map(point => ({ ...point, realized_pnl_usd: 0, unrealized_pnl_usd: -10 }));
    renderChart(recorded);
    handleChartPointer(920);
    tooltip = elements.get('chart-tooltip').innerHTML;
    assert(tooltip.includes('Recorded Realized PnL'));
    assert(tooltip.includes('+$0.00'));
    assert(tooltip.includes('-$10.00'));
    assert.deepEqual(history, [0, 1].map(epoch => ({ epoch, total_equity_usd: 10050, net_pnl_usd: 50 })));
  } finally { delete globalThis.document; }
});

test('untrusted trade reasons and timestamps remain text in HTML and SVG', () => {
  const malicious = '<svg/>';
  assert.equal(escapeHtml(malicious), '&lt;svg/&gt;');
  const elements = new Map();
  for (const id of ['chart-box', 'chart-tooltip', 'chart-crosshair', 'chart-dot-eq',
    'chart-dot-benchmark', 'trades-tbody']) {
    elements.set(id, {
      innerHTML: '', textContent: '', clientWidth: 920, offsetWidth: 235, style: {},
      classList: { add() {}, remove() {} }, setAttribute() {},
      getBoundingClientRect() { return { left: 0, width: 920 }; },
    });
  }
  globalThis.document = {
    getElementById(id) { return elements.get(id) ?? null; },
    querySelectorAll() { return []; },
  };
  try {
    const history = [0, 1].map(epoch => ({
      epoch, total_equity_usd: 10000, net_pnl_usd: 0, timestamp: malicious,
    }));
    renderChart(history);
    handleChartPointer(100);
    assert(elements.get('chart-box').innerHTML.includes('&lt;svg/&gt;'));
    assert(!elements.get('chart-box').innerHTML.includes(malicious));
    assert(!elements.get('chart-tooltip').innerHTML.includes(malicious));
    applySnapshot({
      trade_log: [{ engine: 'HFT_ENGINE', action: 'EXIT', reason: malicious,
        proceeds_usd: 12, entry_px_usd: 1, timestamp: '2026-11-08T10:00:00Z' }],
      equity_history: history,
    });
    assert(elements.get('trades-tbody').innerHTML.includes('&lt;svg/&gt;'));
    assert(!elements.get('trades-tbody').innerHTML.includes(malicious));
    assert(elements.get('trades-tbody').innerHTML.includes('Sold for $12.00'));
  } finally {
    delete globalThis.document;
  }
});

test('portfolio execution block stays visible as text and clears on recovery', () => {
  const banner = { hidden: true, textContent: '' };
  globalThis.document = {
    getElementById(id) { return id === 'execution-status' ? banner : null; },
    querySelectorAll() { return []; },
  };
  try {
    const reason = 'Invalid cash <img src=x onerror=alert(1)>';
    applySnapshot({ execution_blocked_reason: reason });
    assert.equal(banner.hidden, false);
    assert(banner.textContent.includes(reason));
    assert(banner.textContent.includes('last durable portfolio'));
    applySnapshot({ persistence_error: 'Storage unavailable; pending changes retained in memory' });
    assert.equal(banner.hidden, false);
    assert(banner.textContent.includes('Storage unavailable'));
    applySnapshot({});
    assert.equal(banner.hidden, true);
    assert.equal(banner.textContent, '');
  } finally { delete globalThis.document; }
});

test('scorecard renders live values and clears stale values for older snapshots', () => {
  const ids = ['pf', 'wr', 'payoff', 'wavetp', 'feedrag', 'dd'];
  const elements = new Map(ids.map(id => [`sc-${id}`, { textContent: '' }]));
  globalThis.document = {
    getElementById(id) { return elements.get(id) ?? null; },
    querySelectorAll() { return []; },
  };
  try {
    applySnapshot({ quant_scorecard: {
      net_profit_factor: 1.5, win_rate_pct: 60, winning_exits: 3, losing_exits: 2,
      avg_win_usd: 10, avg_loss_usd: -10, payoff_ratio: 1,
      wave_tp_hits: 2, completed_round_trips: 4, wave_tp_hit_rate_pct: 50,
      fee_drag_pct: 12, max_drawdown_usd: 300, max_drawdown_pct: 2,
      ema_tick_latency_us: 1.25,
    } });
    const expected = ['1.50x', '60.0% · 3 / 2', '+$10.00 / -$10.00 (1.00x)',
      '50.0% · 2 / 4', '12%', '-$300.00 (2.00%) · 1.25 µs'];
    ids.forEach((id, i) => assert.equal(elements.get(`sc-${id}`).textContent, expected[i]));
    applySnapshot({ quant_scorecard: {
      net_profit_factor: 0, win_rate_pct: 0, winning_exits: 0, losing_exits: 10,
      avg_win_usd: 0, avg_loss_usd: -6.99, payoff_ratio: 0,
      wave_tp_hits: 0, completed_round_trips: 10, wave_tp_hit_rate_pct: 0,
      fee_drag_pct: null, max_drawdown_usd: 69.92, max_drawdown_pct: 0.7,
      ema_tick_latency_us: 1.25,
    } });
    assert.equal(elements.get('sc-feedrag').textContent, 'N/A');
    assert.equal(elements.get('sc-pf').textContent, '0.00x');
    assert.equal(elements.get('sc-wr').textContent, '0.0% · 0 / 10');
    applySnapshot({});
    ids.forEach(id => assert.equal(elements.get(`sc-${id}`).textContent, '—'));
    applySnapshot({ quant_scorecard: { net_profit_factor: null } });
    ids.forEach(id => assert.equal(elements.get(`sc-${id}`).textContent, '—'));
  } finally {
    delete globalThis.document;
  }
});


test('stale positions and security diagnostics are visible, escaped, and absent on legacy snapshots', () => {
  const malicious = '<img src=x onerror="alert(1)">';
  const elements = new Map(['overview-hft-tbody', 'trades-tbody'].map(id => [id, { innerHTML: '' }]));
  globalThis.document = {
    getElementById(id) { return elements.get(id) ?? null; },
    querySelectorAll() { return []; },
  };
  const position = {
    symbol: 'TEST', entry_px_usd: 1, current_px_usd: 0.98, remaining_cost_usd: 100,
    unrealized_pnl_usd: -2, gain_pct: -2, peak_gain_pct: 0, target_wave_tp_px_usd: 1.08,
    stop_loss_px_usd: 0.96, impulse_score: 80, hold_seconds: 9,
  };
  try {
    applySnapshot({
      hft_positions: [{ ...position, quote_stale: true, quote_age_seconds: 8.25,
        security_exit_pending: true, pending_security_check: { verdict: malicious },
        pending_cross_chain_exit: { sol_perp_3s_impulse_pct: -1 }, execution_blocked_reason: malicious }],
      trade_log: [{ engine: 'HFT_ENGINE', action: 'HFT_SCALP_EXIT', timestamp: '2026-11-09T04:00:00Z',
        proceeds_usd: 98, diagnostics: { quote_age_seconds: 0.25, quote_source: malicious,
          quote_slot: 123, trade_fee_bps: 150, security_check: { verdict: malicious } } }],
    });
    const positions = elements.get('overview-hft-tbody').innerHTML;
    const trades = elements.get('trades-tbody').innerHTML;
    assert(positions.includes('Stale quote · 8.3s old'));
    assert(positions.includes('Security exit pending'));
    assert(positions.includes('SOL crash exit pending'));
    assert(positions.includes('Execution blocked'));
    assert(positions.includes(escapeHtml(malicious)));
    assert(!positions.includes(malicious));
    assert(trades.includes('Quote 0.25s old'));
    assert(trades.includes('slot 123'));
    assert(trades.includes('Modeled swap fee 150.00 bps'));
    assert(trades.includes(`Security: ${escapeHtml(malicious)}`));
    assert(!trades.includes(malicious));
    applySnapshot({ hft_positions: [position], trade_log: [] });
    const legacy = elements.get('overview-hft-tbody').innerHTML;
    assert(!legacy.includes('Stale quote'));
    assert(!legacy.includes('Security exit pending'));
  } finally { delete globalThis.document; }
});


test('sensor readiness distinguishes a measured horizon from warmup and stale data', () => {
  const badge = { textContent: '', className: '' };
  globalThis.document = { getElementById(id) { return id === 'sensor-status-badge' ? badge : null; }, querySelectorAll() { return []; } };
  const now = Date.now() / 1000;
  const sensor = { updated_at_epoch: now, sol_mid_px_usd: 100, sol_perp_3s_impulse_pct: 0, sol_perp_l2_obi: 0.1 };
  try {
    applySnapshot({ cross_chain_sensor: sensor });
    assert.match(badge.textContent, /warming up/);
    applySnapshot({ cross_chain_sensor: { ...sensor, impulse_window_seconds: 3.2 } });
    assert.match(badge.textContent, /SOL \$100.00/);
    applySnapshot({ cross_chain_sensor: { ...sensor, impulse_window_seconds: 3.2, sol_perp_l2_obi: -0.9 } });
    assert.match(badge.textContent, /Veto/);
    applySnapshot({ cross_chain_sensor: { ...sensor, impulse_window_seconds: 3.2, sol_perp_l2_obi: -0.2 } });
    assert.match(badge.textContent, /alignment — entries blocked/);
    applySnapshot({ cross_chain_sensor: { ...sensor, impulse_window_seconds: 3.2, sol_perp_l2_obi: -0.1 } });
    assert.match(badge.textContent, /SOL \$100.00/);
    applySnapshot({ cross_chain_sensor: { ...sensor, impulse_window_seconds: 3.2, updated_at_epoch: now - 20 } });
    assert.match(badge.textContent, /stale/);
  } finally { delete globalThis.document; }
});

test('hyperliquid perp telemetry renders live books badge, macro regime, and 18-perp scanner without false SOL block', () => {
  const ids = [
    'sensor-status-badge', 'macro-regime-badge', 'macro-btc-px', 'macro-ema-spread',
    'sleeve-a-badge', 'sa-zlead-val', 'sleeve-b-badge', 'sb-elig-count',
    'sb-closest-watch', 'hl-scanner-tbody', 'tab-scanner-cnt'
  ];
  const elements = new Map(ids.map(id => [id, { textContent: '', innerHTML: '', className: '', style: {} }]));
  globalThis.document = {
    getElementById(id) { return elements.get(id) ?? null; },
    querySelectorAll() { return []; },
  };
  try {
    applySnapshot({
      version: '10.2.8',
      architecture: 'Hyperliquid Perp CLOB Multi-Alpha ($10k 1x L/S; Sleeve A Lead-Lag + Sleeve B Zarattini)',
      cross_chain_sensor: { updated_at_epoch: Date.now() / 1000 - 12, sol_mid_px_usd: 60.05, sol_perp_l2_obi: -0.52 },
      hl_telemetry: {
        warmup_ready: true,
        fresh_books_count: 18,
        total_universe_count: 18,
        warm_5m_count: 18,
        warm_15m_count: 18,
        next_5m_close_in_sec: 120,
        next_15m_close_in_sec: 420,
        utc_session_phase: 'ACTIVE (00:30-23:15 UTC)',
        btc_mid_px: 47520.0,
        btc_ema24: 47215.0,
        btc_ema72: 47314.0,
        btc_ema_spread_bps: -20.9,
        macro_regime: 'COIL_TRANSITION',
        sleeve_a_open_slots: 0,
        sleeve_a_max_slots: 2,
        sleeve_a_slot_usd: 2400,
        sleeve_a_risk_usd: 48,
        lead_15m_ret_pct: 0.24,
        lead_z_score: 0.85,
        lead_vol_ratio: 1.32,
        lead_synced: true,
        lead_g1_pass: false,
        sleeve_b_open_slots: 0,
        sleeve_b_max_slots: 2,
        sleeve_b_slot_usd: 1800,
        sleeve_b_risk_usd: 33.5,
        coins: [
          {
            coin: 'BTC', mid_px: 47520, spread_bps: 0.21, eff_spread_bps: 0.21, obi_5: 0.15,
            top5_depth_usd: 4200000, day_ntl_vlm_usd: 2100000000, open_interest_usd: 850000000,
            funding_1h_bps: 0.125, premium_bps: -1.1, trend_15m: 'COIL',
            zarattini_upper: 47900, zarattini_lower: 46800, vwap_00z: 47300,
            dist_upper_bps: -79, dist_lower_bps: -153, z_ema24: 0.18,
            sleeve_a_eligible: false, sleeve_b_eligible: true, cooldown_rem_sec: 0,
          },
          {
            coin: 'HYPE', mid_px: 62.5, spread_bps: 0.17, eff_spread_bps: 0.17, obi_5: 0.34,
            top5_depth_usd: 620000, day_ntl_vlm_usd: 510000000, open_interest_usd: 190000000,
            funding_1h_bps: 0.125, premium_bps: 1.4, trend_15m: 'BULL',
            zarattini_upper: 62.65, zarattini_lower: 60.1, vwap_00z: 61.4,
            dist_upper_bps: -24, dist_lower_bps: -399, z_ema24: 0.32,
            beta_lead: 1.24, r2_lead: 0.63, lag_15m_bps: 35,
            sleeve_a_eligible: true, sleeve_b_eligible: true, cooldown_rem_sec: 0,
          },
        ],
      },
    });
    assert.equal(elements.get('sensor-status-badge').textContent, '18/18 Books Live · BTC $47520.0 · SOL $60.05');
    assert(!elements.get('sensor-status-badge').textContent.includes('blocked'));
    assert.match(elements.get('macro-regime-badge').textContent, /COIL TRANSITION/);
    assert.match(elements.get('sb-closest-watch').textContent, /HYPE \(-24bp to Upper\)/);
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('A + B READY'));
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('openTickerModal'));

    setScannerFilter('SLEEVE_A');
    assert.equal(elements.get('tab-scanner-cnt').textContent, '1');
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('HYPE'));
    assert(!elements.get('hl-scanner-tbody').innerHTML.includes('LEADER'));
    setScannerFilter('ALL');
  } finally {
    setScannerFilter('ALL');
    delete globalThis.document;
  }
});

test('v10.3.2 renders Sleeve C shooting-star slot summary, C>=0.85 overextension indicator, and SLEEVE C position badge', () => {
  const ids = [
    'kpi-slots-sub', 'hl-scanner-tbody', 'overview-hft-tbody', 'tab-scanner-cnt'
  ];
  const elements = new Map(ids.map(id => [id, { textContent: '', innerHTML: '', className: '', style: {} }]));
  globalThis.document = {
    getElementById(id) { return elements.get(id) ?? null; },
    querySelectorAll() { return []; },
  };
  try {
    applySnapshot({
      version: '10.3.2',
      open_hft_positions_count: 1,
      hft_positions: [
        {
          strategy_id: 'HL_SLEEVE_C_SHOOTING_STAR',
          chain: 'hyperliquid',
          symbol: 'HYPE',
          token_address: 'HL:HYPE',
          pool_address: 'HL_PERP:HYPE',
          side: 'SHORT',
          size_coins: 190.0,
          entry_px_usd: 53.30,
          current_px_usd: 52.10,
          peak_px_usd: 52.00,
          initial_cost_usd: 4050.80,
          remaining_cost_usd: 4050.80,
          current_value_usd: 4274.24,
          fees_paid_usd: 4.56,
          unrealized_pnl_usd: 223.44,
          gain_pct: 2.25,
          peak_gain_pct: 2.44,
          liquidity_usd: 620000,
          target_wave_tp_px_usd: 50.10,
          stop_loss_px_usd: 56.40,
          impulse_score: 91.2,
          max_hold_seconds: 28800,
          hold_seconds: 600,
        },
      ],
      hl_telemetry: {
        warmup_ready: true,
        fresh_books_count: 18,
        total_universe_count: 18,
        warm_5m_count: 18,
        warm_15m_count: 18,
        next_5m_close_in_sec: 120,
        next_15m_close_in_sec: 420,
        utc_session_phase: 'ACTIVE · LATE US 0.65x (18:00-23:15 UTC)',
        macro_regime: 'BULL_ARMED',
        sleeve_a_open_slots: 0,
        sleeve_a_max_slots: 2,
        sleeve_a_slot_usd: 30000,
        sleeve_a_risk_usd: 600,
        lead_synced: true,
        lead_g1_pass: false,
        sleeve_b_open_slots: 0,
        sleeve_b_max_slots: 2,
        sleeve_b_slot_usd: 14625,
        sleeve_b_risk_usd: 272.19,
        sleeve_c_open_slots: 1,
        sleeve_c_max_slots: 1,
        sleeve_c_slot_usd: 10125,
        sleeve_c_margin_usd: 4050,
        sleeve_c_risk_usd: 188.44,
        iso_margin_leverage: 2.5,
        coins: [
          {
            coin: 'XRP', mid_px: 2.45, spread_bps: 0.41, eff_spread_bps: 0.41, obi_5: -0.22,
            top5_depth_usd: 950000, day_ntl_vlm_usd: 380000000, open_interest_usd: 140000000,
            funding_1h_bps: 0.15, premium_bps: 2.1, ema_acc_10h_bps: -52.4, trend_15m: 'BULL',
            zarattini_upper: 2.40, zarattini_lower: 2.28, vwap_00z: 2.35,
            dist_upper_bps: 208, dist_lower_bps: 745, z_ema24: 1.12,
            sleeve_a_eligible: true, sleeve_b_eligible: true, sleeve_c_eligible: true, cooldown_rem_sec: 0,
          },
        ],
      },
    });
    assert.match(elements.get('kpi-slots-sub').textContent, /C: 1\/1 \(\$10\.1K Ntl\)/);
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('C≥0.85'));
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('R0.3x'));
    assert(elements.get('overview-hft-tbody').innerHTML.includes('SLEEVE C · 15m FADE'));
  } finally {
    delete globalThis.document;
  }
});

test('trader-first cockpit renders exposure delta, locked ratchet, +1%/day goal, DD guard buffer, Sleeve C card, and blotter filters', () => {
  const ids = [
    'kpi-buying-power', 'kpi-daily-val', 'kpi-daily-bar', 'kpi-dd-buffer', 'kpi-exposure-sub',
    'risk-gross', 'risk-split', 'risk-delta', 'risk-margin', 'risk-stops', 'risk-locked',
    'risk-target', 'risk-funding', 'risk-open', 'positions-flat-watch', 'overview-hft-tbody',
    'sleeve-c-badge', 'sc-elig-count', 'sc-top-zup', 'sc-roll-count',
    'ledger-trips', 'ledger-split', 'ledger-realized', 'ledger-avg', 'ledger-fees', 'ledger-hold',
    'trades-tbody', 'tab-trade-cnt', 'hl-scanner-tbody', 'tab-scanner-cnt',
  ];
  const elements = new Map(
    ids.map((id) => [id, { textContent: '', innerHTML: '', className: '', style: {} }])
  );
  globalThis.document = {
    getElementById(id) { return elements.get(id) ?? null; },
    querySelectorAll() { return []; },
  };
  try {
    const nowIso = new Date().toISOString();
    const snap = {
      version: '10.3.5',
      initial_capital_usd: 50000,
      trading_equity_usd: 50320,
      trading_net_pnl_usd: 320,
      total_equity_usd: 50350,
      net_pnl_usd: 350,
      total_fees_paid_usd: 18.5,
      unrealized_hft_pnl_usd: 240,
      balances: {
        hft_cash_usd: 40080,
        hft_invested_usd: 10000,
        profit_reserve_usd: 0,
        realized_pnl_usd: 80,
        sweep_cash_usd: 30,
        accrued_yield_usd: 30,
      },
      equity_history: [
        { epoch: Math.floor(Date.now() / 1000) - 3600, total_equity_usd: 50110, net_pnl_usd: 110 },
        { epoch: Math.floor(Date.now() / 1000), total_equity_usd: 50350, net_pnl_usd: 350 },
      ],
      hft_positions: [
        {
          strategy_id: 'HL_SLEEVE_B_ZARATTINI',
          chain: 'hyperliquid',
          symbol: 'SOL',
          token_address: 'HL:SOL',
          pool_address: 'HL_PERP:SOL',
          side: 'LONG',
          size_coins: 250,
          entry_px_usd: 60.0,
          current_px_usd: 61.0,
          oracle_px_usd: 60.98,
          remaining_cost_usd: 6000,
          unrealized_pnl_usd: 250,
          gain_pct: 1.67,
          peak_gain_pct: 1.95,
          target_wave_tp_px_usd: 63.0,
          resting_tp_px_usd: 63.0,
          stop_loss_px_usd: 60.4, // ratcheted above entry -> +$100 locked!
          cum_funding_pnl_usd: -2.5,
          fees_paid_usd: 6.75,
          impulse_score: 88.4,
          max_hold_seconds: 86400,
          hold_seconds: 3600,
        },
        {
          strategy_id: 'HL_SLEEVE_C_SHOOTING_STAR',
          chain: 'hyperliquid',
          symbol: 'XRP',
          token_address: 'HL:XRP',
          pool_address: 'HL_PERP:XRP',
          side: 'SHORT',
          size_coins: 10000,
          entry_px_usd: 1.00,
          current_px_usd: 1.001,
          remaining_cost_usd: 4000,
          unrealized_pnl_usd: -10,
          gain_pct: -0.1,
          peak_gain_pct: 0.2,
          target_wave_tp_px_usd: 0.96,
          stop_loss_px_usd: 1.02, // initial hard stop -> -$200 risk!
          cum_funding_pnl_usd: 1.25,
          fees_paid_usd: 4.5,
          impulse_score: 91.0,
          max_hold_seconds: 28800,
          hold_seconds: 900,
        },
      ],
      trade_log: [
        {
          engine: 'HFT_ENGINE',
          action: 'HL_PERP_LONG_OPEN',
          side: 'LONG',
          chain: 'hyperliquid',
          symbol: 'ETH',
          token_address: 'HL:ETH',
          pool_address: 'HL_PERP:ETH',
          bullet_usd: 5850,
          entry_px_usd: 1500,
          fee_paid_usd: 6.5,
          timestamp: nowIso,
        },
        {
          engine: 'HFT_ENGINE',
          action: 'HL_PERP_EXIT',
          side: 'LONG',
          chain: 'hyperliquid',
          symbol: 'ETH',
          token_address: 'HL:ETH',
          pool_address: 'HL_PERP:ETH',
          proceeds_usd: 5936.5,
          fee_paid_usd: 2.2,
          realized_pnl_usd: 86.5,
          hold_seconds: 7200,
          timestamp: nowIso,
          diagnostics: {
            decision_epoch: 1,
            mark_px_usd: 1515,
            quote_observed_at_epoch: 1,
            quote_age_seconds: 0.2,
            quote_slot: 0,
            quote_source: 'HYPERLIQUID_L2_BOOK',
            liquidity_usd: 3000000,
            stop_before_px_usd: 1480,
            stop_after_px_usd: 1480,
            position_realized_pnl_usd: 80.0,
          },
        },
      ],
      hl_telemetry: {
        warmup_ready: true,
        fresh_books_count: 18,
        total_universe_count: 18,
        warm_5m_count: 18,
        warm_15m_count: 18,
        next_5m_close_in_sec: 90,
        next_15m_close_in_sec: 390,
        utc_session_phase: 'ACTIVE · CORE 1.20x (08:00-17:00 UTC)',
        macro_regime: 'BEAR_ARMED',
        sleeve_a_open_slots: 0,
        sleeve_a_max_slots: 2,
        sleeve_a_slot_usd: 30000,
        sleeve_a_risk_usd: 600,
        lead_synced: true,
        lead_g1_pass: false,
        sleeve_b_open_slots: 1,
        sleeve_b_max_slots: 2,
        sleeve_b_slot_usd: 27000,
        sleeve_b_risk_usd: 502.5,
        sleeve_c_open_slots: 1,
        sleeve_c_max_slots: 1,
        sleeve_c_slot_usd: 10125,
        sleeve_c_risk_usd: 188.44,
        iso_margin_leverage: 2.5,
        coins: [
          {
            coin: 'ENA', mid_px: 0.42, spread_bps: 0.5, eff_spread_bps: 0.5, obi_5: -0.18,
            top5_depth_usd: 420000, day_ntl_vlm_usd: 85000000, open_interest_usd: 32000000,
            funding_1h_bps: 0.12, premium_bps: 1.5, ema_acc_10h_bps: -48.5, trend_15m: 'BEAR',
            zarattini_upper: 0.44, zarattini_lower: 0.415, vwap_00z: 0.425,
            dist_upper_bps: -454, dist_lower_bps: -120, z_ema24: 0.92,
            sleeve_a_eligible: true, sleeve_b_eligible: true, sleeve_c_eligible: true, cooldown_rem_sec: 0,
          },
          {
            coin: 'BTC', mid_px: 46750, spread_bps: 0.2, eff_spread_bps: 0.2, obi_5: 0.1,
            top5_depth_usd: 4500000, day_ntl_vlm_usd: 2200000000, open_interest_usd: 900000000,
            funding_1h_bps: 0.125, premium_bps: -0.5, ema_acc_10h_bps: 12.0, ps_gam_24h: -0.18, trend_15m: 'BEAR',
            zarattini_upper: 47900, zarattini_lower: 46200, vwap_00z: 47000,
            dist_upper_bps: -240, dist_lower_bps: -119, z_ema24: 0.12,
            sleeve_a_eligible: false, sleeve_b_eligible: true, sleeve_c_eligible: false, cooldown_rem_sec: 0,
          },
          {
            coin: 'AVAX', mid_px: 21.5, spread_bps: 0.8, eff_spread_bps: 0.8, obi_5: 0.15,
            top5_depth_usd: 900000, day_ntl_vlm_usd: 85000000, open_interest_usd: 40000000,
            funding_1h_bps: 0.10, premium_bps: 0.5, ema_acc_10h_bps: 22.0, ps_gam_24h: -0.24, lmsw_c2_24h: -0.19, trend_15m: 'BULL',
            zarattini_upper: 22.0, zarattini_lower: 20.8, vwap_00z: 21.4,
            dist_upper_bps: -180, dist_lower_bps: -320, z_ema24: 0.18,
            sleeve_a_eligible: true, sleeve_b_eligible: true, sleeve_c_eligible: false, cooldown_rem_sec: 0,
          },
          {
            coin: 'PUMP', mid_px: 0.0052, spread_bps: 1.2, eff_spread_bps: 1.2, obi_5: -0.05,
            top5_depth_usd: 650000, day_ntl_vlm_usd: 65000000, open_interest_usd: 25000000,
            funding_1h_bps: 0.12, premium_bps: 1.2, ema_acc_10h_bps: 45.0, ps_gam_24h: 0.16, lmsw_c2_24h: 0.21, trend_15m: 'BULL',
            zarattini_upper: 0.0054, zarattini_lower: 0.0049, vwap_00z: 0.0051,
            dist_upper_bps: -210, dist_lower_bps: -410, z_ema24: 0.24,
            sleeve_a_eligible: true, sleeve_b_eligible: true, sleeve_c_eligible: false, cooldown_rem_sec: 0,
          },
          {
            coin: 'NEAR', mid_px: 4.85, spread_bps: 0.5, eff_spread_bps: 0.5, obi_5: 0.12,
            top5_depth_usd: 1100000, day_ntl_vlm_usd: 95000000, open_interest_usd: 42000000,
            funding_1h_bps: 0.08, premium_bps: 0.4, ema_acc_10h_bps: 18.0, ps_gam_24h: -0.31, lmsw_c2_24h: -0.22, jkl_nc2_24h: -0.14, trend_15m: 'BULL',
            zarattini_upper: 5.00, zarattini_lower: 4.65, vwap_00z: 4.80,
            dist_upper_bps: -140, dist_lower_bps: -280, z_ema24: 0.14,
            sleeve_a_eligible: true, sleeve_b_eligible: true, sleeve_c_eligible: false, cooldown_rem_sec: 0,
          },
          {
            coin: 'DOGE', mid_px: 0.145, spread_bps: 0.6, eff_spread_bps: 0.6, obi_5: -0.08,
            top5_depth_usd: 1400000, day_ntl_vlm_usd: 120000000, open_interest_usd: 55000000,
            funding_1h_bps: 0.14, premium_bps: 1.8, ema_acc_10h_bps: 31.0, ps_gam_24h: 0.19, lmsw_c2_24h: 0.25, jkl_nc2_24h: 0.18, trend_15m: 'BULL',
            zarattini_upper: 0.150, zarattini_lower: 0.138, vwap_00z: 0.144,
            dist_upper_bps: -195, dist_lower_bps: -380, z_ema24: 0.29,
            sleeve_a_eligible: true, sleeve_b_eligible: true, sleeve_c_eligible: false, cooldown_rem_sec: 0,
          },
          {
            coin: 'LINK', mid_px: 18.25, spread_bps: 0.7, eff_spread_bps: 0.7, obi_5: 0.06,
            top5_depth_usd: 950000, day_ntl_vlm_usd: 90000000, open_interest_usd: 38000000,
            funding_1h_bps: 0.09, premium_bps: 0.6, ema_acc_10h_bps: 15.0, ps_gam_24h: -0.31, lmsw_c2_24h: -0.22, jkl_nc2_24h: -0.14, aoib_pbd_beta4_72h: 1120.5, trend_15m: 'BULL',
            zarattini_upper: 18.70, zarattini_lower: 17.60, vwap_00z: 18.10,
            dist_upper_bps: -160, dist_lower_bps: -310, z_ema24: 0.16,
            sleeve_a_eligible: true, sleeve_b_eligible: true, sleeve_c_eligible: false, cooldown_rem_sec: 0,
          },
          {
            coin: 'ARB', mid_px: 0.82, spread_bps: 0.8, eff_spread_bps: 0.8, obi_5: 0.05,
            top5_depth_usd: 820000, day_ntl_vlm_usd: 75000000, open_interest_usd: 31000000,
            funding_1h_bps: 0.11, premium_bps: 0.8, ema_acc_10h_bps: 18.0, ps_gam_24h: -0.28, lmsw_c2_24h: -0.19, jkl_nc2_24h: -0.09, aoib_pbd_beta4_72h: 410.0, dlnt_dglrng1h_aprm_exc_70h: 18.4, trend_15m: 'BULL',
            zarattini_upper: 0.84, zarattini_lower: 0.79, vwap_00z: 0.815,
            dist_upper_bps: -140, dist_lower_bps: -290, z_ema24: 0.19,
            sleeve_a_eligible: true, sleeve_b_eligible: true, sleeve_c_eligible: false, cooldown_rem_sec: 0,
          },
        ],
      },
    };

    const desk = computeDeskNumbers(snap);
    assert.equal(desk.longNotionalUsd, 15250);
    assert.equal(desk.shortNotionalUsd, 10010);
    assert.equal(desk.grossNotionalUsd, 25260);
    assert.equal(desk.netDeltaUsd, 5240);
    assert.equal(desk.totalLockedProfitUsd, 100);
    assert.equal(desk.totalRiskToStopUsd, 200);
    assert.equal(desk.peakTradingEquityUsd, 50320); // strips $30 sweep offset cleanly
    assert.equal(desk.ddBufferUsd, 3019.2); // 50320 - 0.94 * 50320

    applySnapshot(snap);
    assert.match(elements.get('kpi-buying-power').textContent, /Buying Power \$100,200\.00 \(2\.50x\)/);
    assert.equal(elements.get('kpi-daily-val').textContent, '+$320.00 / +$500.00');
    assert.match(elements.get('kpi-dd-buffer').textContent, /0\.94x Guard Buffer \$3,019\.20 · Peak \$50,320\.00/);
    assert.equal(elements.get('risk-gross').textContent, '$25,260.00');
    assert.equal(elements.get('risk-delta').textContent, '+$5,240.00');
    assert.equal(elements.get('risk-stops').textContent, '-$200.00');
    assert.equal(elements.get('risk-locked').textContent, '+$100.00');
    assert(elements.get('overview-hft-tbody').innerHTML.includes('RAT. LOCKED +$100.00'));
    assert(elements.get('overview-hft-tbody').innerHTML.includes('SL→TP'));
    assert.equal(elements.get('sleeve-c-badge').textContent, 'SHORT ACTIVE · 1/1');
    assert.match(elements.get('sc-roll-count').textContent, /1 Active \(ENA\)/);
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('PS1.2x'));
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('PS1.29x'));
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('PS0.65x'));
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('PS1.35x'));
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('PS0.56x'));
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('PS0.92x'));
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('PS0.68x'));

    setScannerFilter('SLEEVE_C');
    assert.equal(elements.get('tab-scanner-cnt').textContent, '1');
    assert(elements.get('hl-scanner-tbody').innerHTML.includes('ENA'));
    setScannerFilter('ALL');

    assert.equal(elements.get('tab-trade-cnt').textContent, '2');
    setTradeFilter('EXITS');
    assert.equal(elements.get('tab-trade-cnt').textContent, '1');
    assert(elements.get('trades-tbody').innerHTML.includes('EXIT (PROFIT)'));
    setTradeFilter('ENTRIES');
    assert.equal(elements.get('tab-trade-cnt').textContent, '1');
    assert(elements.get('trades-tbody').innerHTML.includes('LONG OPEN'));
    setTradeFilter('ALL');
  } finally {
    setScannerFilter('ALL');
    setTradeFilter('ALL');
    delete globalThis.document;
  }
});
