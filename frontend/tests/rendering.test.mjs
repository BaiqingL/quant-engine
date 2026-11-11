import assert from 'node:assert/strict';
import { test } from 'node:test';
import { escapeHtml } from '../dist/html.js';
import { renderChart, handleChartPointer, setChartContext } from '../dist/chart.js';
import { applySnapshot } from '../dist/app.js';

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
