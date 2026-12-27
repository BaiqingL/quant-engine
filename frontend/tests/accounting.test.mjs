import { test } from 'node:test';
import assert from 'node:assert/strict';
import { applySnapshot, setTradeFilter } from '../dist/app.js';
import { haltFeedback, readiness } from '../dist/live.js';
import { computeDeskNumbers, computeTradeBlotterStats } from '../dist/positions.js';
import { enrichTradeHistory, isExecution, perpTradeDetail } from '../dist/trades.js';

const now = Date.parse('2026-12-26T11:00:00Z');
const midnight = Date.parse('2026-12-26T00:00:00Z');
const base = {
  initial_capital_usd: 500, trading_equity_usd: 505, total_equity_usd: 508,
  balances: { hft_cash_usd: 505, hft_invested_usd: 0, profit_reserve_usd: 0, sweep_cash_usd: 3 },
  unrealized_hft_pnl_usd: 0, hft_positions: [], equity_history: [],
};
const trade = { engine: 'HFT_ENGINE', chain: 'hyperliquid', symbol: 'SOL', token_address: 'HL:SOL',
  side: 'LONG', mode: 'LIVE', entry_px_usd: 90 };
const open = { ...trade, action: 'HL_PERP_LONG_OPEN', timestamp: '2026-12-26T00:00:00Z', fee_paid_usd: 1 };
const part = { ...trade, action: 'HL_PERP_PARTIAL_EXIT', timestamp: '2026-12-26T02:00:00Z',
  realized_pnl_usd: 2, fee_paid_usd: 0.1, proceeds_usd: 32, diagnostics: { mark_px_usd: 95 } };
const exit = { ...trade, action: 'HL_PERP_EXIT', timestamp: '2026-12-26T04:00:00Z',
  realized_pnl_usd: 4, fee_paid_usd: 0.3, proceeds_usd: 74, diagnostics: { mark_px_usd: 96 } };
const reserve = { action: 'PAPER_PROFIT_RESERVE', engine: 'CASH_SWEEP_OVERLAY', skim_amount_usd: 450,
  timestamp: '2026-12-26T03:00:00Z' };

test('an interrupted exit leaves the entry open and nets its fee exactly once', () => {
  const events = enrichTradeHistory([exit, reserve, part, open]);
  assert.equal(events[1].entry_timestamp, open.timestamp);
  assert.equal(events[3].entry_timestamp, open.timestamp);
  assert.equal(events[1].round_trip_pnl_usd, undefined);
  assert.equal(events[3].round_trip_pnl_usd, 5);
  const stats = computeTradeBlotterStats(events);
  assert.equal(stats.entriesCount, 1);
  assert.equal(stats.completedExits, 1);
  assert.equal(stats.netRealizedUsd, 5);
  assert.equal(stats.totalFeesUsd, 1.4);
  assert.equal(stats.wins, 1);
  assert.match(perpTradeDetail(part), /Exit \$95\.0000 · Cash returned \$32\.00/);
  assert.equal(computeTradeBlotterStats(events.slice(0, 2)).completedExits, 0);
  assert.equal(computeTradeBlotterStats([exit]).netRealizedUsd, null);
  assert.equal(isExecution(reserve), false);
  assert.equal(isExecution({ ...reserve, engine: undefined }), false);
});

test('different modes and directions cannot share an entry at the same ticker', () => {
  for (const change of [{ mode: 'PAPER' }, { side: 'SHORT' }]) {
    const rows = enrichTradeHistory([open, { ...exit, ...change, entry_px_usd: undefined }]);
    assert.equal(rows[1].entry_timestamp, undefined);
    assert.equal(rows[1].round_trip_pnl_usd, undefined);
  }
});

test('blotter excludes treasury events and distinguishes a partial close', () => {
  const nodes = new Map(['trades-tbody','tab-trade-cnt','ledger-trips'].map(id => [id, {}]));
  globalThis.document = { getElementById: id => nodes.get(id) ?? null, querySelectorAll: () => [] };
  try {
    applySnapshot({ ...base, trade_log: [open, part, reserve, exit] });
    assert.equal(nodes.get('tab-trade-cnt').textContent, '3');
    assert.equal(nodes.get('ledger-trips').textContent, '1 Exit · 1 Open');
    setTradeFilter('EXITS');
    assert.equal(nodes.get('tab-trade-cnt').textContent, '2');
    assert.match(nodes.get('trades-tbody').innerHTML, /PARTIAL EXIT/);
    assert.doesNotMatch(nodes.get('trades-tbody').innerHTML, /RESERVE|LONG OPEN/);
    assert.match(nodes.get('trades-tbody').innerHTML, /Net \+\$5\.00/);
  } finally {
    setTradeFilter('ALL');
    delete globalThis.document;
  }
});

test('today uses the recorded trading baseline including overnight marks and excluding carry', t => {
  t.mock.method(Date, 'now', () => now);
  const desk = computeDeskNumbers({ ...base, trade_log: [exit], hft_positions: [
    { opened_at_epoch: midnight / 1000 - 1, unrealized_pnl_usd: 55 },
  ], equity_history: [
    { epoch: midnight / 1000 - 180, total_equity_usd: 540, trading_equity_usd: 538 },
    { epoch: midnight / 1000 - 10, total_equity_usd: 512, trading_equity_usd: 510 },
  ] });
  assert.equal(desk.dailyPnlEstimated, false);
  assert.equal(desk.todayUtcPnlUsd, -5);
  assert.equal(desk.peakTradingEquityUsd, 538);
  assert.equal(desk.dailyTargetProgressPct, -100);
});

test('the standard risk reference and observed ledger drawdown are distinct at $5,000', () => {
  for (const [capital, reference] of [[500, 500], [4999, 4999], [5000, 10000], [7500, 10000], [50000, 50000]]) {
    const desk = computeDeskNumbers({ ...base, initial_capital_usd: capital, trading_equity_usd: capital });
    assert.equal(desk.currentDdPct, 0);
    assert.equal(desk.peakTradingEquityUsd, capital);
    assert.equal(desk.guardReferenceUsd, reference);
    assert.equal(desk.ddGuardTriggerUsd, Math.round(reference * 94) / 100);
  }
});

test('legacy day estimate sums only same-day leg PnL and current-day entry fees', t => {
  t.mock.method(Date, 'now', () => now);
  const closed = { ...exit, diagnostics: { position_realized_pnl_usd: 44 } };
  const prior = { ...open, timestamp: '2026-12-25T23:59:59Z' };
  const estimate = trades => computeDeskNumbers({ ...base, trade_log: trades });
  assert.equal(estimate([open, part, reserve, closed]).todayUtcPnlUsd, 5);
  assert.equal(estimate([prior, part, closed]).todayUtcPnlUsd, 6);
  assert.equal(estimate([prior, part, closed]).dailyPnlEstimated, true);
  assert.equal(estimate(Array(300).fill(part)).todayUtcPnlUsd, null);
  assert.equal(computeDeskNumbers({ ...base, trade_log: [prior],
    hft_positions: [{ opened_at: prior.timestamp }] }).todayUtcPnlUsd, null);
});

test('legacy day estimate never double-counts a partial exit fee on an open position', t => {
  t.mock.method(Date, 'now', () => now);
  const desk = computeDeskNumbers({ ...base, trade_log: [open, part], unrealized_hft_pnl_usd: 1.5,
    hft_positions: [{ opened_at: open.timestamp, fees_paid_usd: 1.1 }] });
  assert.equal(desk.todayUtcPnlUsd, 2.5);
});

test('reported ledger base distinguishes a correctly sized canary from paused entries', () => {
  const live = {
    active_mode: 'LIVE', requested_mode: 'LIVE', wallet_configured: true, entries_blocked: false,
    mainnet: false, max_daily_loss_pct: 2, kill_switch_active: false, last_clearinghouse_sync_epoch: 100,
    exchange_account_value_usd: 500, exchange_withdrawable_usd: 400, ledger_capital_usd: 500,
  };
  const view = readiness(live, 115);
  assert.equal(view.state, 'Live');
  assert.match(view.balances, /Ledger base \$500\.00/);
  const warning = readiness({ ...live, entries_blocked: true, blocker_reason: 'Reconcile positions.' }, 115);
  assert.equal(warning.state, 'Entries paused');
  assert.equal(warning.note, 'Reconcile positions.');
  const unsynced = readiness({ ...live, last_clearinghouse_sync_epoch: undefined, entries_blocked: true,
    blocker_reason: 'Entry filled. Verify protection.' }, 115);
  assert.equal(unsynced.state, 'Check sync');
  assert.equal(unsynced.note, 'Entry filled. Verify protection.');
  assert.equal(warning.halted, false);
  assert.equal(readiness({ ...live, entries_blocked: true, kill_switch_active: true }, 115).state, 'Halted');
});

test('halt feedback distinguishes unknown and residual exposure from confirmed flat', () => {
  const report = { kill_switch_active: true, wallet_configured: true, exchange_clear: false,
    remaining_orders: null, remaining_positions: 1 };
  assert.match(haltFeedback(report), /Remaining orders unknown · positions 1/);
  assert.match(haltFeedback({ ...report, exchange_clear: true, remaining_orders: 0,
    remaining_positions: 0 }), /no open orders or positions/);
  assert.match(haltFeedback({ ...report, halt_persisted: false }), /Do not restart/);
  assert.match(haltFeedback({ ...report, wallet_configured: false }), /No exchange actions/);
});

test('testnet market links follow the exchange network and reset for legacy data', async () => {
  const { renderTokenLink } = await import('../dist/ticker.js');
  const market = () => renderTokenLink({ symbol: 'SOL', chain: 'hyperliquid', tokenAddress: 'HL:SOL' });
  globalThis.document = { getElementById: () => null, querySelectorAll: () => [] };
  try {
    applySnapshot({ ...base, hl_live_execution: { mainnet: false } });
    assert.match(market(), /https:\/\/app\.hyperliquid-testnet\.xyz\/trade\/SOL/);
    applySnapshot(base);
    assert.match(market(), /https:\/\/app\.hyperliquid\.xyz\/trade\/SOL/);
  } finally {
    delete globalThis.document;
  }
});
