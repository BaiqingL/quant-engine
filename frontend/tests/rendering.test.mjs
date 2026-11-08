import assert from 'node:assert/strict';
import { test } from 'node:test';
import { escapeHtml } from '../dist/html.js';
import { renderChart, handleChartPointer } from '../dist/chart.js';
import { applySnapshot } from '../dist/app.js';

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
    applySnapshot({});
    ids.forEach(id => assert.equal(elements.get(`sc-${id}`).textContent, '—'));
    applySnapshot({ quant_scorecard: { net_profit_factor: null } });
    ids.forEach(id => assert.equal(elements.get(`sc-${id}`).textContent, '—'));
  } finally {
    delete globalThis.document;
  }
});
