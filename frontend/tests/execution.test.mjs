import { test } from 'node:test';
import assert from 'node:assert/strict';
import { depthCoverage, orderMetrics, recentEntries } from '../dist/ioc.js';
import { readiness, showExecution } from '../dist/live.js';
import { executionMetrics } from '../dist/trades.js';

const fill = {
  coin: 'SOL', side: 'SHORT', outcome: 'partial', decision_epoch: 100,
  planned_qty: 50.25, submitted_qty: 5.1, filled_qty: 0.25,
  decision_mid_px: 100, avg_px: 99.99, limit_px: 99.95, sent_epoch: 100.1, ack_epoch: 100.51,
};
const snapshot = {
  requested_mode: 'LIVE', active_mode: 'LIVE', mainnet: true, wallet_configured: true,
  kill_switch_active: false, max_daily_loss_pct: 2, ledger_capital_usd: 1000,
  last_clearinghouse_sync_epoch: 100, depth_reference_usd: 50_000, depth_share_pct: 1.987,
  recent_entry_attempts: [fill],
};

test('same-decision rechecks separate the original depth reduction from a second cut', () => {
  const row = recentEntries([{ ...fill, depth_qty: 6 }])[0];
  assert.match(row.details, /Depth cap 50.25 → 6 · After recheck 5.1 · Filled 0.25 of 5.1/);
  for (const depth_qty of [Infinity, -1, 100, 1, null]) {
    assert.deepEqual(orderMetrics({ ...fill, depth_qty }), orderMetrics(fill));
  }
});

test('local skips explain the check without rendering untrusted reasons or implying a fill', () => {
  const skip = {
    coin: 'HYPE', side: 'SHORT', decision_epoch: 100, planned_qty: 0, submitted_qty: 0, outcome: 'skipped',
  };
  for (const [skip_reason, label] of Object.entries({
    account: /Account or protection/, plan: /Book, size or cost/, recheck: /Updated book/,
    expired: /quote expired/, preflight: /final risk check/,
  })) {
    const [row] = recentEntries([{ ...skip, skip_reason }]);
    assert.match(row.title, /Skipped before submission/);
    assert.match(row.details, label);
    assert.match(row.details, /No order sent/);
    assert.doesNotMatch(row.details, /Filled|Sent \d|ms/);
  }
  for (const skip_reason of ['__proto__', 'unknown', '<script>', null]) {
    assert.deepEqual(orderMetrics({ ...skip, skip_reason }), ['No order sent']);
  }
  assert.deepEqual(orderMetrics({ ...fill, skip_reason: 'account' }), orderMetrics(fill));
});

test('the desk displays only a current executor depth share and preserves older snapshots', () => {
  assert.equal(readiness(snapshot, 101).depth, '1.99% of eligible depth · $50,000 reference');
  assert.doesNotMatch(readiness(snapshot, 161).depth, /%/);
  assert.doesNotMatch(readiness({ ...snapshot, entries_blocked: true }, 101).depth, /%/);
  assert.doesNotMatch(readiness({ ...snapshot, kill_switch_active: true }, 101).depth, /%/);
  assert.equal(readiness({ ...snapshot, depth_reference_usd: undefined }, 101).depth, '');
  const paper = readiness({ ...snapshot, active_mode: 'PAPER', requested_mode: 'PAPER' }, 101);
  assert.equal(paper.depth, '');
  assert.deepEqual(paper.entries, []);
});

test('the entry history and trade rows agree on cap, fill quantities and local timings', () => {
  const row = recentEntries([fill])[0];
  assert.equal(row.time, '1970-01-01 00:01:40 UTC');
  assert.equal(row.title, 'SOL short · Partial fill');
  assert.match(row.details, /Depth cap 50.25 → 5.1 · Filled 0.25 of 5.1/);
  assert.match(row.details, /Mid \$100.0000 · Limit \$99.9500 · Average \$99.9900/);
  assert.match(row.details, /Decision to send 100 ms · Order response 410 ms/);
  const fields = executionMetrics({ diagnostics: { hl_ioc: fill, stop_overshoot_bps: 0 } });
  assert.equal(fields[0], 'Stop overshoot 0.00 bp');
  assert.equal(fields.slice(1).join(' · '), row.details);
  assert.deepEqual(executionMetrics({ diagnostics: {} }), []);
});

test('a missed order, unknown acknowledgement and pre-submission skip remain distinct', () => {
  const miss = { ...fill, outcome: 'no_fill', filled_qty: 0, avg_px: null };
  const unknown = { ...miss, outcome: 'unconfirmed', filled_qty: null, ack_epoch: null };
  const skip = { ...unknown, outcome: 'depth_skipped', sent_epoch: null, submitted_qty: 0 };
  const rows = recentEntries([miss, unknown, skip]);
  assert.match(rows[0].title, /No fill/);
  assert.match(rows[0].details, /Filled 0 of 5.1/);
  assert.match(rows[1].title, /Unconfirmed/);
  assert.doesNotMatch(rows[1].details, /Filled|Order response/);
  assert.match(rows[2].title, /Below minimum/);
  assert.match(rows[2].details, /no order sent/);
  assert.doesNotMatch(rows[2].details, /Decision to send/);
  assert.doesNotMatch(orderMetrics({ ...miss, sent_epoch: 99, ack_epoch: 98 }).join(' '), /ms/);
});

test('invalid optional reports cannot break the halt display or inject markup', () => {
  assert.equal(recentEntries(Array(12).fill(fill)).length, 5);
  assert.deepEqual(recentEntries([null, { ...fill, decision_epoch: Infinity }, { ...fill, outcome: '__proto__' },
    { ...fill, coin: '<img>' }, { ...fill, side: 'UNKNOWN' }]), []);
  const nodes = new Map(['live-attempts', 'live-attempt-list', 'live-attempt-summary', 'live-depth',
    'kill-open', 'live-state', 'kill-banner'].map(id => [id, { dataset: {} }]));
  globalThis.document = { getElementById: id => nodes.get(id) };
  try {
    showExecution({ ...snapshot, recent_entry_attempts: [fill, { ...fill, coin: '<script>' }] });
    assert.equal(nodes.get('live-attempts').hidden, false);
    assert.match(nodes.get('live-attempt-summary').textContent, /Partial fill/);
    assert.doesNotMatch(nodes.get('live-attempt-list').innerHTML, /script/);
    showExecution(null);
    assert.equal(nodes.get('live-attempts').hidden, true);
    assert.equal(nodes.get('live-depth').textContent, '');
    assert.equal(nodes.get('live-attempt-list').innerHTML, '');
    showExecution({ ...snapshot, kill_switch_active: true, recent_entry_attempts: 'broken' });
    assert.equal(nodes.get('kill-banner').hidden, false);
    assert.equal(nodes.get('kill-open').disabled, true);
  } finally {
    delete globalThis.document;
  }
});

test('recent and full book coverage are independent from best-price freshness', () => {
  const data = { total_universe_count: 18, recent_depth_count: 18, full_depth_count: 7 };
  assert.equal(depthCoverage(data), 'Depth ≤2s 18/18 · Full book ≤25s 7/18');
  assert.equal(depthCoverage({ ...data, recent_depth_count: 0 }), 'Depth ≤2s 0/18 · Full book ≤25s 7/18');
  for (const count of [-1, 19, 0.5, undefined, Infinity]) {
    assert.equal(depthCoverage({ ...data, recent_depth_count: count }), '');
  }
  assert.equal(depthCoverage({ fresh_books_count: 18 }), '');
});
