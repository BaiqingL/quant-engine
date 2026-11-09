import assert from 'node:assert/strict';
import { test } from 'node:test';
import { enrichTradeHistory, matchesMarket, exitMarkPrice } from '../dist/trades.js';
import { applySnapshot, getExecutionMarkersForMarket, openTickerModal, closeTickerModal } from '../dist/app.js';

const buy = (token, timestamp, price = 1) => ({
  engine: 'HFT_ENGINE', action: 'HFT_SLOT0_JITO_BUY', symbol: 'SAME',
  token_address: token, timestamp, entry_px_usd: price, bullet_usd: 100,
});
const sell = (token, timestamp) => ({
  engine: 'HFT_ENGINE', action: 'HFT_SCALP_EXIT', symbol: 'SAME',
  token_address: token, timestamp, proceeds_usd: 105, realized_pnl_usd: 5, fee_paid_usd: 1,
});

test('history sorts events and keeps same-ticker tokens and repeated trades distinct', () => {
  const events = [buy('a', '01'), buy('b', '02', 10), sell('a', '03'), sell('b', '04'), sell('a', '05')];
  const enriched = enrichTradeHistory([...events].reverse());
  assert.equal(enriched[2].entry_px_usd, 1);
  assert.equal(enriched[3].entry_px_usd, 10);
  assert.equal(enriched[4].entry_px_usd, undefined, 'orphan exit must not reuse a closed entry');
  assert.equal(events[2].entry_px_usd, undefined, 'input remains untouched');
  assert.equal(matchesMarket(enriched[2], 'b', ''), false);
  assert.equal(matchesMarket(enriched[2], 'a', ''), true);
  const legacy = enrichTradeHistory([buy(undefined, '01'), sell('a', '02')]);
  assert.equal(legacy[0].token_address, 'a');
  assert.equal(legacy[1].entry_timestamp, '01');
  const ambiguous = enrichTradeHistory([buy('a', '01'), buy('b', '02'), sell(undefined, '03')]);
  assert.equal(ambiguous[2].entry_px_usd, undefined);
});

test('exit markers use sold cost from accounting without inventing missing sizes', () => {
  // $60.01 cost sold, $5 realized net profit, $1 fee => $66.01 gross proceeds.
  const partial = { ...sell('a', '02'), entry_px_usd: 2, proceeds_usd: 65.01, realized_pnl_usd: 5 };
  assert(Math.abs(exitMarkPrice(partial) - 2 * 66.01 / 60.01) < 1e-12);
  assert.equal(exitMarkPrice({ ...partial, realized_pnl_usd: undefined }), null);
  assert.equal(exitMarkPrice({ ...partial, proceeds_usd: 5 }), null);
});

test('exit markers prefer valid recorded marks and fall back for invalid diagnostics', () => {
  const event = { ...sell('a', '02'), entry_px_usd: 2 };
  const fallback = exitMarkPrice(event);
  assert.equal(exitMarkPrice({ ...event, diagnostics: { mark_px_usd: 2.123456789 } }), 2.123456789);
  assert.equal(exitMarkPrice({ diagnostics: { mark_px_usd: 0.25 } }), 0.25,
    'recorded marks do not require reconstructable historical accounting');
  for (const invalid of [0, -1, NaN, Infinity, null, '2.5']) {
    assert.equal(exitMarkPrice({ ...event, diagnostics: { mark_px_usd: invalid } }), fallback);
  }
});

test('old selected trades retain their markers beyond six more recent fills', () => {
  globalThis.document = { getElementById() { return null; }, querySelectorAll() { return []; } };
  try {
    const events = [];
    for (let i = 0; i < 8; i++) events.push(buy('a', new Date(1794000000000 + i * 60000).toISOString()));
    events.push(buy('b', '2026-11-08T10:00:00Z', 999));
    applySnapshot({ trade_log: events });
    const markers = getExecutionMarkersForMarket('a', '', 0, 0);
    assert.equal(markers.length, 8);
    assert.equal(markers[0].epochSec, 1794000000);
    assert(markers.every(m => m.price === 1));
  } finally { delete globalThis.document; }
});

test('a legacy ticker without an address links to search instead of a guessed token', () => {
  const table = { innerHTML: '' };
  globalThis.document = { getElementById(id) { return id === 'trades-tbody' ? table : null; }, querySelectorAll() { return []; } };
  try {
    applySnapshot({ trade_log: [{ ...buy(undefined, '2026-11-08T10:00:00Z'), symbol: 'DESSA' }] });
    assert(table.innerHTML.includes('https://dexscreener.com/solana?q=DESSA'));
    assert(!table.innerHTML.includes('openTickerModal'));
  } finally { delete globalThis.document; }
});

test('historical buy does not borrow a previous trade sell price', async () => {
  const elements = new Map(['ticker-modal', 'modal-entry-chart', 'modal-cur-pill', 'modal-sym-title'].map(id =>
    [id, { innerHTML: '', textContent: '', classList: { add() {}, remove() {} } }]));
  globalThis.document = {
    getElementById(id) { return elements.get(id) ?? null; },
    querySelectorAll() { return []; },
  };
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => ({ ok: true, async json() { return {
    data: { attributes: { ohlcv_list: [[1794001200, 4, 4, 4, 4, 1], [1794000900, 4, 4, 4, 4, 1]] } },
  }; } });
  const timestamp = offset => new Date((1794000000 + offset) * 1000).toISOString();
  try {
    applySnapshot({ trade_log: [
      buy('a', timestamp(0)),
      { ...sell('a', timestamp(300)), proceeds_usd: 109, realized_pnl_usd: 9 },
      buy('a', timestamp(900), 3),
    ] });
    await openTickerModal({ sym: 'SAME', token: 'a', pool: 'pool-a', entry: '3', ts: timestamp(900) });
    assert.equal(elements.get('modal-cur-pill').textContent, 'Sell / Mark: $4.0000', 'buy uses the fetched mark, not the earlier exit');
    await openTickerModal({ sym: 'SAME', token: 'a', pool: 'pool-a', entry: '1', ts: timestamp(300) });
    assert.equal(elements.get('modal-cur-pill').textContent, 'Sell / Mark: $1.1000', 'clicked sell keeps its exact execution mark');
  } finally {
    closeTickerModal();
    globalThis.fetch = originalFetch;
    delete globalThis.document;
  }
});

test('late responses cannot replace a newer modal chart', async () => {
  const elements = new Map(['ticker-modal', 'modal-entry-chart', 'modal-cur-pill', 'modal-sym-title'].map(id =>
    [id, { innerHTML: '', textContent: '', classList: { add() {}, remove() {} } }]));
  globalThis.document = { getElementById(id) { return elements.get(id) ?? null; } };
  const originalFetch = globalThis.fetch;
  const pending = [];
  globalThis.fetch = () => new Promise(resolve => pending.push(resolve));
  const response = price => ({ ok: true, async json() { return {
    data: { attributes: { ohlcv_list: [[1794000060, price, price, price, price, 1], [1794000000, price, price, price, price, 1]] } },
  }; } });
  try {
    const first = openTickerModal({ sym: 'A', token: 'a', pool: 'pool-a' });
    const second = openTickerModal({ sym: 'B', token: 'b', pool: 'pool-b' });
    pending[1](response(20));
    await second;
    const expected = elements.get('modal-entry-chart').innerHTML;
    pending[0](response(1));
    await first;
    assert.equal(elements.get('modal-entry-chart').innerHTML, expected);
    assert(elements.get('modal-cur-pill').textContent.includes('20.0000'));
    assert(elements.get('modal-sym-title').textContent.startsWith('B /'));
  } finally {
    closeTickerModal();
    globalThis.fetch = originalFetch;
    delete globalThis.document;
  }
});
