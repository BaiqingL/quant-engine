"""State migration, payload and executed dashboard contract regressions."""
import copy
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from core.schema import normalize_portfolio
from engines.copy_engine import CopyTradingEngine
from web.metrics import generate_prometheus_metrics
from web.ui_template import DASHBOARD_HTML


class SchemaTest(unittest.TestCase):
    def test_cash_migration_preserves_value_and_removes_dead_metadata(self):
        state = {'balances': {'hft_cash_usd': 10, 'spot_cash_usd': 20,
                              'spot_solana_cash_usd': 20, 'sleeve5_core_cash_usd': 3,
                              'accrued_funding_and_carry_usd': 3,
                              'skimmed_profit_hlp_vault_usd': 5},
                 'wallet_strikes': {}, 'blacklisted_wallets': ['old'],
                 'yield_sweep_state': {'combined_sleeve5_annual_yield_usd': 5},
                 'ws_stream_telemetry': {'base_block_events_pushed': 10, 'latest_solana_slot': 3}}
        normalize_portfolio(state)
        first = copy.deepcopy(state)
        normalize_portfolio(state)
        self.assertEqual(state, first)
        self.assertEqual(state['balances'], dict(hft_cash_usd=30, sweep_cash_usd=3,
                                               accrued_yield_usd=3, profit_reserve_usd=5))
        self.assertNotIn('wallet_strikes', state)
        self.assertNotIn('blacklisted_wallets', state)
        self.assertEqual(state['ws_stream_telemetry'], {'latest_solana_slot': 3})

    def test_retired_exposure_is_rejected_before_mutation(self):
        for key, value in [('spot_positions', {'token': {}}),
                           ('perp_resting_limit_orders', {'SOL': {}}),
                           ('sleeve5_funding_arb_positions', [{}]),
                           ('hft_positions', {'L2:SOL': {}})]:
            state = {'balances': {}, key: value}
            before = copy.deepcopy(state)
            with self.assertRaises(ValueError):
                normalize_portfolio(state)
            self.assertEqual(state, before)

    def test_summary_chart_tables_and_zero_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            state = json.loads(Path('data/portfolio_state.json').read_text())
            state['balances']['hft_cash_usd'] = 0
            state['trade_log'] = [{'engine': 'HFT_ENGINE', 'action': 'BUY', 'symbol': '<TOKEN>', 'fee_paid_usd': 1}]
            state['hft_positions'] = {'token': {'symbol': '<TOKEN>', 'remaining_cost_usd': 0}}
            path.write_text(json.dumps(state))
            history = [{'epoch': 1700000000 + i * 60, 'total_equity_usd': 15000 - i,
                        'net_pnl_usd': -i, 'btc_benchmark_usd': 999} for i in range(100)]
            (path.parent / 'equity_history.json').write_text(json.dumps(history))
            summary = CopyTradingEngine.read_portfolio_summary(str(path))
        self.assertEqual(summary['total_equity_usd'], 0)
        self.assertEqual(len(summary['equity_history']), 100)
        self.assertNotIn('btc_benchmark_usd', summary['equity_history'][0])
        self.assertNotIn('live_scorecard', summary)
        self.assertNotIn('recent_trades', summary)
        metrics = generate_prometheus_metrics(summary)
        self.assertIn('q5_portfolio_total_equity_usd 0.0', metrics)
        self.assertNotIn('io_uring', metrics)
        script = re.search(r'<script>(.*?)</script>', DASHBOARD_HTML, re.S).group(1)
        # Disable startup network activity; execute the actual rendering functions.
        script = script.rsplit('connectDashboard();', 1)[0]
        harness = r'''
const assert = require('node:assert/strict');
const nodes = new Map();
const document = {
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, {innerHTML:'', textContent:'', style:{},
      clientWidth:920, offsetWidth:235, classList:{add(){},remove(){}},
      addEventListener(){}, setAttribute(){}, getBoundingClientRect(){return {left:0,width:920}}});
    return nodes.get(id);
  }, querySelectorAll(){return []}
};
const window = {addEventListener(){}};
'''
        checks = '''
applySnapshot(SNAPSHOT);
assert.equal(nodes.get('kpi-equity').textContent, '$0.00');
assert.equal(nodes.get('kpi-hft-eq').textContent, '$0.00');
assert.equal(nodes.get('kpi-alpha').textContent, '-$15,000.00');
assert.equal(nodes.get('hft-tbody').innerHTML, nodes.get('overview-hft-tbody').innerHTML);
assert.ok(nodes.get('hft-tbody').innerHTML.includes('&lt;TOKEN&gt;'));
assert.ok(nodes.get('hft-history-tbody').innerHTML.includes('&lt;TOKEN&gt;'));
assert.ok(nodes.get('chart-box').innerHTML.includes('equity-svg'));
assert.equal(activeChartGeom.hist.length, 100);
handleChartPointer(400);
assert.ok(nodes.get('chart-tooltip').innerHTML.includes('2023-11-14'));
setChartRange('15M');
assert.equal(activeChartGeom.hist.length, 16);
hideChartPointer();
'''
        import shutil
        if shutil.which('node'):
            result = subprocess.run(['node', '-'], input=harness + script + '\nconst SNAPSHOT = ' + json.dumps(summary) + ';\n' + checks,
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
