import assert from 'node:assert/strict';
import { test } from 'node:test';
import { escapeHtml } from '../dist/html.js';
import { renderChart, handleChartPointer } from '../dist/chart.js';
import { applySnapshot } from '../dist/app.js';

test('untrusted trade reasons and timestamps remain text in HTML and SVG', () => {
  const malicious = '<img src=x onerror=alert(1)>';
  assert.equal(escapeHtml(malicious), '&lt;img src=x onerror=alert(1)&gt;');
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
      epoch, total_equity_usd: 15000, net_pnl_usd: 0, timestamp: malicious,
    }));
    renderChart(history);
    handleChartPointer(100);
    assert(!elements.get('chart-box').innerHTML.includes('<img'));
    assert(!elements.get('chart-tooltip').innerHTML.includes('<img'));
    applySnapshot({
      trade_log: [{ engine: 'HFT_ENGINE', action: 'EXIT', reason: malicious }],
      equity_history: history,
    });
    assert(elements.get('trades-tbody').innerHTML.includes('&lt;img'));
    assert(!elements.get('trades-tbody').innerHTML.includes('<img'));
  } finally {
    delete globalThis.document;
  }
});
