"""Execute the shipped dashboard JavaScript using Node; no network or trading calls."""
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from web.ui_template import DASHBOARD_HTML
from core.state_store import publish_portfolio_state
from engines.copy_engine import CopyTradingEngine
from network.http_client import HttpSession
import http.client


class DashboardTest(unittest.TestCase):
    def test_overview_hft_rendering_and_polling(self):
        overview = DASHBOARD_HTML.split('id="tab-overview"')[1].split('</section>')[0]
        self.assertIn('overview-hft-tbody', overview)
        self.assertIn('overview-hft-history-tbody', overview)
        self.assertLess(overview.index('pods-tbody'), overview.index('overview-hft-tbody'))
        ids = re.findall(r'id="([^"]+)"', DASHBOARD_HTML)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn('setInterval(refresh, 1000)', DASHBOARD_HTML)
        script = DASHBOARD_HTML.split('<script>')[-1].split('</script>')[0]
        fmt = script[script.index('function fmtUsd'):script.index('function fmtTimeShort')]
        functions = script[script.index('function escapeHtml'):script.index('async function logout')]
        harness = r'''
const assert = require('node:assert/strict');
const elements = Object.fromEntries(IDS.map(id => [id, {}]));
const document = {getElementById: id => elements[id]};
const window = {location: {pathname: '/sleeves', reload() {}}};
let rawEquityHistory = [];
function renderChart() {}
let payload = {}, calls = 0;
let fetch = async () => { calls++; return {ok:true, status:200, json:async () => payload}; };
(async () => {
  for (const action of ['HFT_BUY', 'HFT_L2_OBI_LONG', 'HFT_L2_OBI_SHORT']) {
    const html = renderHftHistory([{action, symbol:'SOL', bullet_usd:200, entry_px_usd:150, impulse_score:0}]);
    assert.match(html, /badge-blue/);
    assert.match(html, /\$200.00 @ \$150 \(Score 0\)/);
    assert.match(html, /<b>Entry<\/b>/);
  }
  for (const pnl of [-3, 2]) {
    const html = renderHftHistory([{action:'WS_HFT_SCALP_EXIT', realized_pnl_usd:pnl, hold_seconds:12}]);
    assert.ok(html.includes(pnl < 0 ? 'badge-red' : 'badge-green'));
    assert.match(html, /12.0s/);
    assert.ok(!html.includes('<b>Entry</b>'));
  }
  assert.ok(!renderHftHistory([{symbol:'<img src=x>', action:'BUY'}]).includes('<img'));
  payload = {hft_positions:[{symbol:'SOLANA-TOKEN'}, {symbol:'ETH-SHORT', scalp_type:'L2_OFI_SCALP'}],
    all_trade_log:[{engine:'HFT_ENGINE', action:'HFT_BUY'}, {engine:'HFT_ENGINE', action:'WS_HFT_SCALP_EXIT'}]};
  await refresh();
  assert.match(elements['overview-hft-tbody'].innerHTML, /SOLANA-TOKEN/);
  assert.match(elements['overview-hft-tbody'].innerHTML, /ETH-SHORT/);
  assert.equal(elements['overview-hft-tbody'].innerHTML, elements['hft-tbody'].innerHTML);
  assert.equal(elements['overview-hft-history-tbody'].innerHTML, elements['hft-history-tbody'].innerHTML);
  assert.match(elements['overview-hft-history-tbody'].innerHTML, /WS_HFT_SCALP_EXIT/);
  const attack = '<img src=x onerror="alert(1)">';
  payload = {
    strategy_pods:[{short_name:attack, market:attack, open_positions_count:attack}],
    perp_positions:[{coin:attack, side:attack, leverage:attack, entry_px:attack, mark_px:attack, stop_loss_px:attack, tp1_50pct_at_2_2_atr_px:attack, margin_roi_pct:attack}],
    perp_resting_limit_orders:[{coin:attack, side:attack, limit_px:attack, current_mark_px:attack, copied_from_label:attack}],
    spot_positions:[{symbol:attack, chain:attack, entry_px_usd:attack, current_px_usd:attack, gain_pct:attack, peak_gain_pct:attack, hold_hours:attack}],
    spot_resting_limit_orders:[{symbol:attack, chain:attack, limit_entry_px_usd:attack, current_px_usd:attack}],
    recent_trades:[{timestamp:attack, engine:attack, action:attack, symbol:attack, reason:attack}]
  };
  await refresh();
  for (const id of ['pods-tbody','perps-tbody','perp-limits-tbody','spot-tbody','spot-limits-tbody','trades-tbody']) {
    assert.ok(!/<img/i.test(elements[id].innerHTML), id);
    assert.match(elements[id].innerHTML, /&lt;img/i, id);
  }
  payload = {};
  await refresh();
  assert.match(elements['overview-hft-tbody'].innerHTML, /No open HFT/);
  assert.match(elements['overview-hft-history-tbody'].innerHTML, /No HFT scalps/);
  let release;
  fetch = () => {calls++; return new Promise(resolve => release = resolve);};
  const first = refresh(), before = calls;
  await refresh();
  assert.equal(calls, before);
  release({ok:true, status:200, json:async () => ({})});
  await first;
  fetch = async () => ({ok:false, status:503});
  await refresh();
  assert.match(elements['hft-refresh-status'].textContent, /Refresh failed/);
  fetch = async () => ({ok:true, status:200, json:async () => ({})});
  await refresh();
  assert.match(elements['hft-refresh-status'].textContent, /Updated/);
})().catch(err => { console.error(err); process.exitCode = 1; });
'''.replace('IDS', json.dumps(ids))
        import shutil
        if shutil.which('node'):
            result = subprocess.run(['node', '-e', fmt + harness.split('(async () =>')[0] + functions + '(async () =>' + harness.split('(async () =>')[1]], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_websocket_history_retention(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            state = {'trade_log': list(range(400))}
            publish_portfolio_state(path, state)
            self.assertEqual(json.loads(path.read_text())['trade_log'], list(range(100, 400)))

    def test_snapshot_reader_does_not_initialize_trading_clients(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            path.write_text('{"balances":{}}')
            with patch.object(CopyTradingEngine, '__init__', side_effect=AssertionError('trading initialization')), patch.object(CopyTradingEngine, 'get_portfolio_summary', return_value={'ok':True}):
                self.assertEqual(CopyTradingEngine.read_portfolio_summary(str(path)), {'ok':True})
            with self.assertRaises(FileNotFoundError):
                CopyTradingEngine.read_portfolio_summary(str(path.parent / 'missing.json'))

    def test_incomplete_response_closes_socket(self):
        session = HttpSession()
        conn = Mock()
        conn.getresponse.return_value.read.side_effect = http.client.IncompleteRead(b'partial')
        with patch.object(session, '_acquire_connection', return_value=(conn, False)):
            with self.assertRaises(http.client.IncompleteRead):
                session._send_once(('https', 'example.invalid', 443), 'GET', '/', None, {}, 1)
        conn.close.assert_called_once()
