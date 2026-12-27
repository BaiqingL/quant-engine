import { test } from 'node:test';
import assert from 'node:assert/strict';
import { balanceSeries, currentBalance, readiness, requestHalt, showExecution } from '../dist/live.js';
import { chartScale, filterHistoryByRange, setChartContext, setChartRange, setRawEquityHistory } from '../dist/chart.js';
import { legValues } from '../dist/legs.js';
import { executionMetrics, exitMarkPrice, perpTradeDetail } from '../dist/trades.js';
import { selectPill, updateMarkup } from '../dist/html.js';
import { marketGate, nearestBand } from '../dist/scanner.js';
import { renderFlatWatch } from '../dist/positions.js';
import { applySnapshot, openTickerModal, closeTickerModal, setScannerFilter } from '../dist/app.js';

const live = {
  active_mode: 'LIVE', requested_mode: 'LIVE', wallet_configured: true,
  account_address_masked: '0xabcd...1234', agent_address: '0x' + 'a'.repeat(40),
  mainnet: false, max_daily_loss_pct: 2, kill_switch_active: false,
  last_clearinghouse_sync_epoch: 100, exchange_open_positions: 0,
};

test('masks both identities and distinguishes configured, stale, blocked and halted', () => {
  const v = readiness(live, 102);
  assert.equal(v.account, '0xabcd…1234');
  assert.equal(v.agent, '0xaaaa…aaaa');
  assert.equal(v.network, 'Testnet');
  assert.equal(v.sync, '2s ago · 0 open');
  assert.equal(v.breaker, '2.0% daily');
  assert.equal(readiness(live, 161).state, 'Check sync');
  assert.equal(readiness({ ...live, active_mode: 'PAPER' }).state, 'Live blocked');
  assert.equal(readiness({ ...live, kill_switch_active: true }).state, 'Halted');
  assert.throws(() => readiness({}));
});

test('Unified collateral distinguishes available USDC from held funds and ledger sizing', () => {
  const snapshot = { ...live, account_mode: 'UNIFIED', ledger_capital_usd: 1000,
    exchange_account_value_usd: 2500, exchange_withdrawable_usd: 1850.25 };
  assert.equal(readiness(snapshot, 105).balances,
    'Ledger base $1,000.00 · Unified USDC $2,500.00 · Available $1,850.25');
  assert.equal(readiness(snapshot, 161).balances, 'Ledger base $1,000.00');
  assert.doesNotMatch(readiness({ ...snapshot, exchange_withdrawable_usd: null }, 105).balances, /Available/);
});

test('the live curve uses only time-ordered exchange readings, including the latest sync', () => {
  const snapshot = { ...live, exchange_account_value_usd: 501.09 };
  const latest = currentBalance(snapshot, 160);
  assert.deepEqual(latest, { epoch: 100, value_usd: 501.09 });
  assert.equal(currentBalance(snapshot, 161), undefined);
  assert.equal(currentBalance(snapshot, 99), undefined);
  assert.equal(currentBalance({ ...snapshot, active_mode: 'PAPER' }, 110), undefined);
  assert.equal(currentBalance({ ...snapshot, last_clearinghouse_sync_epoch: 86395 }, 86401), undefined);
  const ledger = { epoch: 81, total_equity_usd: 800, trading_equity_usd: 600, net_pnl_usd: 300 };
  const first = { ...ledger, exchange: { epoch: 80, value_usd: 498.25 } };
  const series = balanceSeries([ledger, first, first, { exchange: { epoch: 91, value_usd: Infinity } }], latest, 500);
  assert.deepEqual(series.map(p => [p.epoch, p.total_equity_usd]), [[80, 498.25], [100, 501.09]]);
  assert.equal(series[0].net_pnl_usd, -1.75);
  assert.equal(series[0].trading_equity_usd, undefined);
  assert.deepEqual(balanceSeries([ledger], undefined, 500), []);
});

test('mainnet headline never falls back to simulated equity, even during a sync gap', () => {
  const nodes = new Map(['equity-card-label', 'kpi-equity', 'kpi-pnl', 'chart-benchmark-title',
    'kpi-reported-total', 'kpi-modeled-accrual'].map(id => [id, {}]));
  globalThis.document = { getElementById: id => nodes.get(id) ?? null, querySelectorAll: () => [] };
  try {
    const execution = { ...live, mainnet: true, account_mode: 'UNIFIED', exchange_account_value_usd: 498.25,
      exchange_withdrawable_usd: 300, last_clearinghouse_sync_epoch: Math.floor(Date.now() / 1000) };
    const summary = { mode: 'LIVE', initial_capital_usd: 500.25, trading_equity_usd: 525,
      total_equity_usd: 580, hl_live_execution: execution };
    applySnapshot(summary);
    assert.equal(nodes.get('equity-card-label').textContent, 'Mainnet · Unified USDC');
    assert.equal(nodes.get('kpi-equity').textContent, '$498.25');
    assert.equal(nodes.get('kpi-pnl').textContent, 'Available $300.00');
    assert.equal(nodes.get('chart-benchmark-title').textContent, 'Mainnet balance · $500.25 base');
    assert.equal(nodes.get('kpi-reported-total').textContent, 'Trading ledger $525.00 · excludes modeled sweep');
    for (const broken of [undefined, { ...execution, last_clearinghouse_sync_epoch: 100 }]) {
      applySnapshot({ ...summary, hl_live_execution: broken });
      assert.equal(nodes.get('kpi-equity').textContent, '—');
    }
    applySnapshot({ ...summary, mode: 'PAPER', hl_live_execution: undefined });
    assert.equal(nodes.get('kpi-equity').textContent, '$525.00');
  } finally {
    setChartContext({ initialCapital: 50_000 });
    delete globalThis.document;
  }
});

test('loss and balances require fresh exchange observations and a current UTC anchor', () => {
  const sample = {
    ...live, daily_loss_pct: 1.5, exchange_account_value_usd: 49250,
    exchange_withdrawable_usd: 0, last_clearinghouse_sync_epoch: 86339,
  };
  const v = readiness(sample, 86399);
  assert.equal(v.loss, '1.50% loss');
  assert.equal(v.balances, 'Exchange value $49,250.00 · Withdrawable $0.00');
  assert.equal(readiness({ ...sample, daily_loss_pct: 0 }, 86399).loss, '0.00% loss');
  for (const now of [86338, 86399.1, 86500]) {
    assert.equal(readiness(sample, now).loss, 'No current reading');
    assert.equal(readiness(sample, now).balances, '');
  }
  const yesterday = { ...sample, last_clearinghouse_sync_epoch: 86399 };
  assert.equal(readiness(yesterday, 86401).loss, 'No current reading');
  assert.equal(readiness(yesterday, 86401).sync, '2s ago · 0 open');
  for (const loss of [undefined, null, NaN, -1, '2.0']) {
    assert.equal(readiness({ ...sample, daily_loss_pct: loss }, 86399).loss, 'No current reading');
  }
});

test('small live account warning is separate from mode, freshness and the emergency latch', () => {
  const small = { ...live, exchange_account_value_usd: 500 };
  const view = readiness(small, 102);
  assert.equal(view.mode, 'LIVE');
  assert.equal(view.state, 'Check sizing');
  assert.match(view.note, /\$10,000 ledger floor/);
  assert.equal(readiness({ ...small, exchange_account_value_usd: 10000 }, 102).state, 'Live');
  assert.equal(readiness(small, 161).state, 'Check sync');
  assert.equal(readiness({ ...small, kill_switch_active: true }, 102).state, 'Halted');
});

test('daily halt amount comes only from the live exchange reference for this UTC day', () => {
  const snapshot = { ...live, ledger_capital_usd: 500, exchange_withdrawable_usd: 650,
    daily_loss_pct: 0, daily_loss_reference_usd: 1842, daily_loss_trigger_usd: 1805.16 };
  const actual = readiness(snapshot, 110).levels;
  assert.equal(actual, 'UTC reference $1,842.00 · Halt at ≈$1,805.16');
  assert.equal(readiness(snapshot, 161).levels, '');
  assert.equal(readiness({ ...snapshot, last_clearinghouse_sync_epoch: 86399 }, 86401).levels, '');
  for (const change of [
    { active_mode: 'PAPER' }, { daily_loss_pct: null }, { daily_loss_trigger_usd: undefined },
    { daily_loss_reference_usd: Infinity }, { daily_loss_trigger_usd: 0 }, { daily_loss_trigger_usd: 2000 },
  ]) {
    assert.equal(readiness({ ...snapshot, ...change }, 110).levels, '');
  }
});

test('readiness writes text only and drops stale account details on failure', () => {
  const elements = new Map(['kill-open', 'live-agent', 'live-note', 'mode-badge'].map(id => [id, {}]));
  globalThis.document = { getElementById: id => elements.get(id) };
  try {
    showExecution({ ...live, kill_switch_active: true, kill_switch_reason: '<img>' });
    assert.equal(elements.get('live-note').textContent, '<img>');
    assert.equal(elements.get('live-note').innerHTML, undefined);
    assert.equal(elements.get('kill-open').disabled, true);
    showExecution(live);
    assert.equal(elements.get('kill-open').disabled, true, 'a buffered summary cannot clear the latch');
    showExecution(null);
    assert.equal(elements.get('mode-badge').textContent, 'Unknown');
    assert.equal(elements.get('live-agent').textContent, '—');
  } finally {
    delete globalThis.document;
  }
});

test('a daily halt stays visible on stale data until direct readiness confirms recovery', async () => {
  const { bindExecution, showExecution } = await import('../dist/live.js?halt-notice');
  const nodes = new Map(['kill-open', 'kill-confirm', 'kill-cancel', 'kill-feedback', 'kill-banner',
    'kill-cause', 'execution-link'].map(id => [id, { dataset: {} }]));
  const select = selector => nodes.get(selector.slice(1));
  const dialog = { open: true, querySelector: select, close() { this.open = false; } };
  nodes.set('kill-dialog', dialog);
  globalThis.document = { querySelector: select, getElementById: id => nodes.get(id) };
  let refresh;
  globalThis.window = { setInterval(fn) { refresh = fn; } };
  const originalFetch = globalThis.fetch;
  const automatic = { ...live, kill_switch_active: true,
    kill_switch_reason: 'Daily loss circuit breaker tripped (2.10% >= 2.00% limit)' };
  let current = automatic;
  let requests = 0;
  globalThis.fetch = async path => {
    requests++;
    assert.equal(path, '/api/v5/live_readiness');
    return Response.json(current);
  };
  try {
    showExecution({ ...live, entries_blocked: true });
    assert.equal(select('#kill-banner').hidden, true, 'a paused entry alone is not a halt');
    bindExecution();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(dialog.open, false);
    assert.equal(select('#kill-banner').hidden, false);
    assert.match(select('#kill-cause').textContent, /Daily loss limit reached/);
    assert.equal(select('#execution-link').textContent, 'Halted');
    assert.equal(select('#execution-link').dataset.halted, 'true');
    showExecution(live);
    showExecution(null);
    assert.equal(select('#kill-banner').hidden, false);
    assert.equal(select('#kill-open').disabled, true);
    current = live;
    await refresh();
    assert.equal(select('#kill-banner').hidden, true);
    assert.equal(select('#execution-link').textContent, 'Execution');
    assert.equal(select('#execution-link').dataset.halted, 'false');
    assert.equal(select('#kill-open').disabled, false);
    assert.match(select('#kill-feedback').textContent, /Kill switch was engaged/);
    assert.equal(requests, 2);
  } finally {
    globalThis.fetch = originalFetch;
    delete globalThis.document;
    delete globalThis.window;
  }
});

test('halt needs confirmation, sends a single session POST and requires an explicit latch', async () => {
  let calls = 0;
  const send = async (path, opts) => {
    calls++;
    assert.equal(path, '/api/v5/kill_switch');
    assert.equal(opts.method, 'POST');
    assert.equal(opts.credentials, 'same-origin');
    return Response.json({ kill_switch_active: true, flattened_positions: 0 });
  };
  assert.equal(await requestHalt(false, send), false);
  assert.equal(calls, 0);
  assert.equal(await requestHalt(true, send), true);
  assert.equal(calls, 1);
  await assert.rejects(requestHalt(true, async () => new Response(null, { status: 401 })), /Sign in/);
  await assert.rejects(requestHalt(true, async () => Response.json({})), /unconfirmed/);
  await assert.rejects(requestHalt(true, async () => new Response(null, { status: 500 })), /unconfirmed/);
});

test('dialog cancel and duplicate confirmation cannot issue a second halt', async () => {
  const { bindExecution } = await import('../dist/live.js?confirmation');
  const nodes = new Map(['kill-open', 'kill-confirm', 'kill-cancel', 'kill-feedback', 'live-state',
    'kill-banner', 'kill-cause', 'execution-link']
    .map(id => [id, { dataset: {} }]));
  const select = selector => nodes.get(selector.slice(1));
  const dialog = { open: false, querySelector: select, showModal() { this.open = true; }, close() { this.open = false; } };
  nodes.set('kill-dialog', dialog);
  globalThis.document = { querySelector: select, getElementById: id => nodes.get(id) };
  globalThis.window = { setInterval() {} };
  const originalFetch = globalThis.fetch;
  let posts = 0;
  let release;
  globalThis.fetch = async (path, opts) => {
    if (path === '/api/v5/live_readiness') {
      assert.equal(opts.credentials, 'same-origin');
      assert.equal(opts.cache, 'no-store');
      return Response.json({ ...live, kill_switch_active: posts > 0,
        kill_switch_reason: posts > 0 ? 'Manual authenticated POST /api/v5/kill_switch' : null });
    }
    assert.equal(path, '/api/v5/kill_switch');
    posts++;
    return new Promise(resolve => { release = resolve; });
  };
  try {
    bindExecution();
    await new Promise(resolve => setImmediate(resolve));
    const open = select('#kill-open');
    const confirm = select('#kill-confirm');
    assert.equal(select('#kill-banner').hidden, true);
    open.onclick();
    assert.equal(dialog.open, true);
    select('#kill-cancel').onclick();
    await confirm.onclick();
    assert.equal(posts, 0);
    open.onclick();
    const first = confirm.onclick();
    assert.equal(open.disabled, true);
    open.onclick();
    assert.equal(dialog.open, false);
    await confirm.onclick();
    assert.equal(posts, 1);
    assert.equal(select('#kill-banner').hidden, true, 'an unconfirmed POST cannot announce a halt');
    release(Response.json({ kill_switch_active: true }));
    await first;
    assert.equal(open.disabled, true);
    assert.match(select('#kill-feedback').textContent, /Verify cancellations and fills/);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(select('#live-state').textContent, 'Halted');
    assert.equal(select('#kill-banner').hidden, false);
    assert.match(select('#kill-cause').textContent, /Manual halt/);
    assert.equal(select('#execution-link').textContent, 'Halted');
  } finally {
    globalThis.fetch = originalFetch;
    delete globalThis.document;
    delete globalThis.window;
  }
});

test('each chart range includes its exact boundary and excludes older sparse points', () => {
  for (const [range, seconds] of Object.entries({ '15M': 900, '1H': 3600, '6H': 21600, '24H': 86400, '7D': 604800 })) {
    const hist = [0, 1, seconds+1].map(epoch => ({ epoch }));
    assert.deepEqual(filterHistoryByRange(hist, range), hist.slice(1));
    assert.deepEqual(filterHistoryByRange([hist[0],hist[2]], range), [hist[2]]);
    assert.deepEqual(filterHistoryByRange(hist, 'ALL'), hist);
  }
});

test('equity scale brackets fractional, flat, negative and portfolio-sized values', () => {
  for (const [low, high] of [[51799.99, 51800.09], [450, 450], [-12.25, 90.55], [50000, 52382.43]]) {
    const { min, max, step, levels } = chartScale(low, high);
    assert.ok(min < low && max > high);
    assert.ok(levels >= 2 && levels <= 8);
    assert.ok(step >= 0.01);
    assert.ok(Math.abs((max - min) - levels * step) < 1e-8);
  }
});

test('ALL compares to base while a narrow window reveals cent moves and keeps the benchmark available', () => {
  const box = { clientWidth: 380, innerHTML: '' };
  const toggle = {};
  const label = {};
  const caption = {};
  const nodes = new Map([
    ['chart-box', box], ['chart-benchmark', toggle], ['leg-benchmark', label], ['chart-summary', caption],
  ]);
  globalThis.document = { getElementById: id => nodes.get(id) };
  try {
    setRawEquityHistory([
      { epoch: 1, total_equity_usd: 50000 },
      { epoch: 5000, total_equity_usd: 51799.99 },
      { epoch: 5900, total_equity_usd: 51800.09 },
    ]);
    setChartRange('ALL');
    assert.equal(toggle.checked, true);
    assert.match(caption.textContent, /ALL · \+\$1,800.09 \(3.60%\)/);
    setChartRange('15M');
    assert.equal(toggle.checked, false);
    assert.equal(toggle.disabled, false);
    assert.equal(label.textContent, '$50,000.00');
    assert.match(caption.textContent, /15M · \+\$0.10/);
    assert.doesNotMatch(box.innerHTML, /NaN|Infinity/);
    setRawEquityHistory([]);
    setChartRange('ALL');
    assert.equal(toggle.disabled, true);
    assert.equal(caption.textContent, '');
    assert.match(box.innerHTML, /Waiting for two equity samples/);
  } finally {
    delete globalThis.document;
  }
});

test('scanner reports all fourteen distinct legs, preserving zeros and missing fields', () => {
  const rows = legValues({ v1013_c18n_o1: 0, v1015_n_p_imp12_72_o1: -0.12345 });
  assert.equal(new Set(rows.map(r => r.key)).size, 14);
  assert.equal(rows[0].value, '0.0000');
  assert.equal(rows[1].value, '—');
  assert.equal(rows[13].value, '-0.1235');
});

test('market filters keep A eligibility independent of B spread and report stale books', () => {
  const c = { book_age_sec: 25, day_ntl_vlm_usd: 5_000_000, spread_bps: 6, eff_spread_bps: 3 };
  const gate = overrides => marketGate({ ...c, ...overrides }).label;
  assert.equal(gate({}), 'SCANNING');
  assert.equal(gate({ book_age_sec: 25.01 }), 'STALE BOOK');
  assert.equal(gate({ book_age_sec: -2 }), 'STALE BOOK');
  assert.equal(gate({ day_ntl_vlm_usd: 4_999_999 }), 'VOL < $5M');
  assert.equal(gate({ spread_bps: 6.01 }), 'RAW > 6 bp');
  assert.equal(gate({ eff_spread_bps: 3.01 }), 'SPREAD > 3 bp');
  assert.equal(gate({ sleeve_a_eligible: true, spread_bps: 10, eff_spread_bps: 8 }), 'A READY');
  assert.equal(gate({ sleeve_a_eligible: true, sleeve_b_eligible: true, sleeve_c_eligible: true }), 'A + B + C READY');
  assert.equal(gate({ held_side: 'SHORT', sleeve_c_eligible: true }), 'HELD SHORT');
  assert.equal(marketGate({}).label, 'NO SPREAD');
});

test('closest band uses signed measurements and never turns absent data into a hit', () => {
  assert.equal(nearestBand({ dist_lower_bps: null, dist_upper_bps: Infinity }), null);
  assert.deepEqual(nearestBand({ dist_lower_bps: 0 }), { side: 'Lower', gap: 0 });
  assert.deepEqual(nearestBand({ dist_upper_bps: -10, dist_lower_bps: -14 }), { side: 'Upper', gap: -10 });
  assert.deepEqual(nearestBand({ dist_upper_bps: -55, dist_lower_bps: 3 }), { side: 'Lower', gap: 3 });
});

test('venue listing status takes priority over old volume, spreads and signals', () => {
  const halted = { listing_status: 'DELISTED', book_age_sec: 99, day_ntl_vlm_usd: 0, sleeve_b_eligible: true };
  assert.equal(marketGate(halted).label, 'DELISTED');
  assert.deepEqual(marketGate({ ...halted, held_side: 'LONG' }),
    { label: 'HELD LONG · DELISTED', tone: 'badge-red' });
  assert.equal(marketGate({ ...halted, listing_status: 'UNLISTED' }).label, 'NOT LISTED');
  assert.equal(marketGate({ ...halted, listing_status: 'ACTIVE' }).label, 'STALE BOOK');
});

test('the full scanner explains unavailable markets and excludes them from signal filters', () => {
  const ids = ['hl-scanner-tbody', 'tab-scanner-cnt', 'kpi-books-sub'];
  const nodes = new Map(ids.map(id => [id, {}]));
  globalThis.document = { getElementById: id => nodes.get(id), querySelectorAll: () => [] };
  const coins = ['BTC', 'ETH', 'SOL', 'HYPE', 'XRP', 'DOGE', 'SUI', 'NEAR', 'AVAX', 'LINK',
    'ADA', 'AAVE', 'ENA', 'ARB', 'BNB', 'ZEC', 'PUMP', 'kPEPE'].map(coin => ({
    coin, listing_status: coin === 'ZEC' ? 'DELISTED' : ['XRP', 'LINK', 'ENA'].includes(coin) ? 'UNLISTED' : 'ACTIVE',
    mid_px: 105, z_ema24: 0.91, dist_upper_bps: 7, sleeve_b_eligible: true,
  }));
  const rows = () => nodes.get('hl-scanner-tbody').innerHTML;
  try {
    applySnapshot({ hl_telemetry: { coins, total_universe_count: 18, fresh_books_count: 14,
      warm_5m_count: 14, warm_15m_count: 14, warmup_ready: true } });
    assert.equal(nodes.get('tab-scanner-cnt').textContent, '18');
    assert.match(nodes.get('kpi-books-sub').textContent, /4 unavailable on this network/);
    assert.equal(rows().match(/NOT LISTED/g)?.length, 3);
    assert.equal(rows().match(/DELISTED/g)?.length, 1);
    assert.equal(rows().match(/data-levels="bands"/g)?.length, 14);
    assert.equal(rows().match(/Warming 15m/g)?.length, 14);
    for (const filter of ['SLEEVE_B', 'SLEEVE_C', 'NEAR_BAND']) {
      setScannerFilter(filter);
      assert.equal(nodes.get('tab-scanner-cnt').textContent, '14');
      assert.doesNotMatch(rows(), /XRP|LINK|ENA|ZEC/);
    }
  } finally {
    setScannerFilter('ALL');
    delete globalThis.document;
  }
});

test('a listed coin without two-sided depth is missing from fresh coverage, independent of volume', () => {
  const badge = {};
  const table = {};
  const nodes = new Map([['sensor-status-badge', badge], ['hl-scanner-tbody', table]]);
  globalThis.document = { getElementById: id => nodes.get(id) };
  const hype = { coin: 'HYPE', listing_status: 'ACTIVE', day_ntl_vlm_usd: 8000 };
  assert.deepEqual(marketGate({ ...hype, held_side: 'LONG' }),
    { label: 'HELD LONG · NO BOOK', tone: 'badge-red' });
  const coins = [hype, { coin: 'ZEC', listing_status: 'DELISTED' }];
  const render = count => applySnapshot({ hl_telemetry: {
    warmup_ready: true, total_universe_count: 15, fresh_books_count: count, coins,
  }});
  try {
    render(13);
    assert.match(badge.textContent, /Partial feed · 13\/14 listed books fresh/);
    assert.match(badge.className, /amber/);
    assert.match(table.innerHTML, /NO BOOK/);
    assert.match(table.innerHTML, /Waiting for book/);
    assert.doesNotMatch(table.innerHTML, /VOL &lt;/);
    Object.assign(hype, { mid_px: 68, book_age_sec: 0, spread_bps: 9 });
    render(14);
    assert.match(badge.textContent, /14\/14 Books Live/);
    assert.match(badge.className, /green/);
    assert.match(table.innerHTML, /VOL &lt; \$5M/);
    assert.doesNotMatch(table.innerHTML, /NO BOOK/);
  } finally {
    delete globalThis.document;
  }
});

test('a removed listing drops cached values and leg selection but keeps exposure and cooldowns', () => {
  const nodes = new Map(['hl-scanner-tbody', 'leg-grid', 'leg-count', 'sc-roll-count'].map(id => [id, {}]));
  const select = {
    options: [], value: '', get length() { return this.options.length; },
    replaceChildren(...options) { this.options = options; this.value = options[0]?.value ?? ''; },
  };
  nodes.set('leg-coin', select);
  const previousOption = globalThis.Option;
  globalThis.Option = class { constructor(_, value) { this.value = value; } };
  globalThis.document = { getElementById: id => nodes.get(id) };
  const coin = { coin: 'ZEC', held_side: 'SHORT', cooldown_rem_sec: 60, mid_px: 101,
    trend_15m: 'BEAR', ema_acc_10h_bps: -45, v1013_c18n_o1: 1 };
  const render = listing_status => applySnapshot({ hl_telemetry: {
    coins: [{ ...coin, listing_status }, { coin: 'SOL', listing_status: 'ACTIVE' }],
  }});
  try {
    render('ACTIVE');
    assert.equal(select.value, 'ZEC');
    assert.match(nodes.get('leg-count').textContent, /1\/14/);
    render('DELISTED');
    const row = nodes.get('hl-scanner-tbody').innerHTML.split('</tr>')[0];
    assert.match(row, /HELD SHORT · DELISTED/);
    assert.match(row, /Cooldown · A\/B 1m/);
    assert.doesNotMatch(row, /101\.00|BEAR|WARM|Warming|data-levels/);
    assert.equal(row.match(/<td\b/g)?.length, 11);
    assert.doesNotMatch(nodes.get('sc-roll-count').textContent, /ZEC/);
    assert.deepEqual(select.options.map(o => o.value), ['SOL']);
    assert.match(nodes.get('leg-count').textContent, /0\/14/);
    render('ACTIVE');
    assert.equal(select.value, 'SOL');
    assert.equal(select.length, 2);
  } finally {
    delete globalThis.document;
    if (previousOption === undefined) delete globalThis.Option;
    else globalThis.Option = previousOption;
  }
});

test('a warm but illiquid feed leaves all sleeves without eligible entries', () => {
  const ids = ['sleeve-a-badge', 'sleeve-b-badge', 'sleeve-c-badge', 'sb-closest-watch'];
  const nodes = new Map(ids.map(id => [id, {}]));
  globalThis.document = { getElementById: id => nodes.get(id) };
  const telemetry = {
    utc_session_phase: 'ACTIVE · ASIA', warmup_ready: true, lead_g1_pass: true, lead_z_score: 3,
    coins: [
      { coin: 'SOL', listing_status: 'ACTIVE', day_ntl_vlm_usd: 720000 },
      { coin: 'ZEC', listing_status: 'DELISTED', sleeve_a_eligible: true, sleeve_b_eligible: true,
        sleeve_c_eligible: true, z_ema24: 1, dist_upper_bps: 0 },
    ],
  };
  try {
    applySnapshot({ hl_telemetry: telemetry });
    const label = id => nodes.get(id).textContent;
    assert.match(label('sleeve-a-badge'), /NO FOLLOWERS/);
    assert.match(label('sleeve-b-badge'), /NO ELIGIBLE MARKETS/);
    assert.match(label('sleeve-c-badge'), /NO ELIGIBLE MARKETS/);
    assert.equal(label('sb-closest-watch'), 'No eligible markets');
    applySnapshot({ hl_telemetry: { ...telemetry, sleeve_c_open_slots: 1 } });
    assert.match(label('sleeve-c-badge'), /SHORT ACTIVE/);
  } finally {
    delete globalThis.document;
  }
});

test('scanner bands and session VWAP stay distinct from trade fills and protection orders', async () => {
  const ids = ['ticker-modal', 'modal-entry-chart', 'modal-entry-pill', 'modal-tp-pill',
    'modal-sl-pill', 'modal-cur-pill', 'modal-status', 'hl-scanner-tbody'];
  const nodes = new Map(ids.map(id => [id, {}]));
  const originalFetch = globalThis.fetch;
  globalThis.document = { getElementById: id => nodes.get(id) };
  globalThis.fetch = async () => new Response(null, { status: 503 });
  try {
    const coin = { coin: 'BTC', mid_px: 105, vwap_00z: 100, zarattini_upper: 108, zarattini_lower: 94,
      sleeve_c_cooldown_rem_sec: 25, cooldown_rem_sec: 0 };
    applySnapshot({ hl_telemetry: { coins: [coin], total_universe_count: 18 } });
    const rows = nodes.get('hl-scanner-tbody').innerHTML;
    assert.match(rows, /data-levels="bands"/);
    assert.match(rows, /Cooldown · C 25s/);
    assert.doesNotMatch(rows, /NaN|Infinity/);
    await openTickerModal({ sym: 'BTC', chain: 'hyperliquid', levels: 'bands',
      entry: '100', cur: '105', tp: '108', sl: '94' });
    assert.equal(nodes.get('modal-entry-pill').textContent, '00Z VWAP: $100.0000');
    assert.equal(nodes.get('modal-cur-pill').textContent, 'Mid: $105.0000');
    assert.match(nodes.get('modal-tp-pill').textContent, /Upper band/);
    assert.match(nodes.get('modal-sl-pill').textContent, /Lower band/);
    assert.match(nodes.get('modal-status').textContent, /unavailable/);
    assert.doesNotMatch(nodes.get('modal-entry-chart').innerHTML, /BUY IN|SELL|STOP-LOSS/);
    applySnapshot({});
    assert.match(nodes.get('hl-scanner-tbody').innerHTML, /Waiting for market telemetry/);
    assert.doesNotMatch(nodes.get('hl-scanner-tbody').innerHTML, /BTC/);
  } finally {
    closeTickerModal();
    globalThis.fetch = originalFetch;
    delete globalThis.document;
  }
});

test('a shared A/B cooldown leaves C visible, and partial capacity is never reported as zero', () => {
  const hl = {
    warmup_ready: true, sleeve_a_max_slots: 2, sleeve_a_open_slots: 0, sleeve_a_slot_usd: 22000,
    sleeve_a_risk_usd: 200, sleeve_b_max_slots: 2, sleeve_b_open_slots: 1, sleeve_b_slot_usd: 18500,
    sleeve_b_risk_usd: 155, sleeve_c_max_slots: 1, sleeve_c_open_slots: 0, sleeve_c_slot_usd: 10000,
    sleeve_c_risk_usd: 100,
    coins: [{ coin: 'DOGE', sleeve_c_eligible: true, z_ema24: 0.9, cooldown_rem_sec: 1200 }],
  };
  assert.match(renderFlatWatch(hl, 1), /DOGE C-FADE/);
  assert.doesNotMatch(renderFlatWatch({ ...hl, coins: [
    { ...hl.coins[0], listing_status: 'UNLISTED' },
  ] }, 1), /DOGE C-FADE/);
  hl.coins[0].sleeve_c_cooldown_rem_sec = 120;
  assert.doesNotMatch(renderFlatWatch(hl, 1), /DOGE C-FADE/);
  assert.match(renderFlatWatch({ coins: [] }, 0), /Waiting for Hyperliquid sleeve capacity/);
});

test('short open uses the observed mark while a cover keeps the exact exit mark', async () => {
  const nodes = new Map(['ticker-modal', 'modal-entry-chart', 'modal-cur-pill'].map(id => [id, {}]));
  const originalFetch = globalThis.fetch;
  globalThis.document = { getElementById: id => nodes.get(id) };
  globalThis.fetch = async () => Response.json({ candles: [[1000, 101, 102, 100, 101], [1300, 101, 102, 95, 96]] });
  const event = { chain: 'hyperliquid', token_address: 'HL:ETH', side: 'SHORT', entry_px_usd: 101 };
  const start = new Date(1000_000).toISOString();
  const end = new Date(1300_000).toISOString();
  const data = { sym: 'ETH', token: 'HL:ETH', entry: '101', side: 'SHORT' };
  try {
    applySnapshot({ trade_log: [
      { ...event, action: 'HL_PERP_SHORT_OPEN', timestamp: start },
      { ...event, action: 'HL_PERP_EXIT', timestamp: end, diagnostics: { mark_px_usd: 97 } },
    ] });
    await openTickerModal({ ...data, ts: start });
    assert.equal(nodes.get('modal-cur-pill').textContent, 'Cover / Mark: $96.0000');
    await openTickerModal({ ...data, ts: end });
    assert.equal(nodes.get('modal-cur-pill').textContent, 'Cover / Mark: $97.0000');
  } finally {
    closeTickerModal();
    globalThis.fetch = originalFetch;
    delete globalThis.document;
  }
});

test('trade metrics preserve signed funding and omit unavailable measurements', () => {
  assert.deepEqual(executionMetrics({ diagnostics: {
    spread_bps: 0, funding_rate_1h_bps: -0.1, premium_bps: NaN,
  }}), ['Spread 0.00 bp', 'Funding/h -0.10 bp']);
});

test('perp trade prices are distinct from margin and returned cash', () => {
  const entry = { action: 'HL_PERP_SHORT_OPEN', bullet_usd: 400, entry_px_usd: 101 };
  const exit = { ...entry, action: 'HL_PERP_EXIT', proceeds_usd: 430, realized_pnl_usd: 30, fee_paid_usd: 1 };
  assert.equal(perpTradeDetail(entry), 'Entry $101.0000 · Margin $400.00');
  assert.equal(exitMarkPrice(exit), null);
  assert.match(perpTradeDetail(exit), /Exit — · Cash returned \$430.00/);
  assert.match(perpTradeDetail({ ...exit, diagnostics: { mark_px_usd: 98 } }), /Exit \$98.0000/);
});

test('updating market rows avoids redundant writes and preserves keyboard focus by market identity', () => {
  const dataset = { sym: 'ETH', token: 'HL:ETH' };
  let writes = 0;
  let restored;
  const rows = {
    set innerHTML(_) { writes++; },
    querySelectorAll: () => [ { dataset: { ...dataset, token: 'old' }, focus: assert.fail },
      { dataset, focus: options => { restored = options; } } ],
  };
  globalThis.document = { activeElement: { closest: () => ({ dataset, closest: () => rows }) } };
  try {
    updateMarkup(rows, 'first');
    updateMarkup(rows, 'first');
    updateMarkup(rows, 'next');
    assert.equal(writes, 2);
    assert.deepEqual(restored, { preventScroll: true });
  } finally { delete globalThis.document; }
});

test('filter selection updates visual and accessible state together', () => {
  const pills = [0,1].map(() => ({
    classList: { toggle(_, value) { this.active = value; } },
    setAttribute(k, v) { this[k] = v; },
  }));
  pills[1].parentElement = { querySelectorAll: () => pills };
  selectPill(pills[1]);
  assert.deepEqual(pills.map(p => [p.classList.active, p['aria-pressed']]), [[false,'false'], [true,'true']]);
});
