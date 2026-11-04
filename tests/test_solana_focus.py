"""Regression coverage for Solana-only allocation, sensor and impact limits."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from config import AppConfig
from engines.copy_engine import CopyTradingEngine
from engines.pod_registry import StrategyPodRegistry
from network.ws_streamer import MultiChainPushStreamer
from core.rust_ffi import Web3QuantRustCore


class SolanaFocusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.engine = CopyTradingEngine(str(Path(self.tmp.name) / 'state.json'))
        self.engine._log_event = Mock()
        self.core = self.engine.rust_core

    def test_initial_capital_and_sweep_no_double_counting(self):
        e = self.engine
        b = e.state['balances']
        self.assertEqual((b['hft_cash_usd'], b['perp_cash_usd'], b['spot_cash_usd']), (15000, 0, 0))
        b['last_yield_accrual_epoch'] = time.time() + 1
        before = e.get_portfolio_summary()['total_equity_usd']
        e._save_state()
        e.sync_yield_sweep_and_ratchet()
        sweep = e.state['yield_sweep_state']
        self.assertEqual(sweep['idle_cash_swept_breakdown']['kamino_usdc_8_45_apy_usd'], 10500)
        self.assertEqual(sweep['idle_cash_swept_breakdown']['jitosol_4_86_apy_usd'], 4500)
        self.assertEqual(sweep['total_idle_cash_swept_usd'], 15000)
        self.assertEqual(e.get_portfolio_summary()['total_equity_usd'], before)
        self.assertEqual(sum(p['allocated_capital_usd'] for p in StrategyPodRegistry.POD_DEFINITIONS), 15000)

    def test_disabled_entries_and_resting_limits(self):
        e = self.engine
        e.state['perp_resting_limit_orders'] = {'SOL': {}}
        e.state['spot_resting_limit_orders'] = {'Token': {}}
        # Nonzero leftover cash cannot override the configuration gate.
        e.state['balances']['perp_cash_usd'] = 5000
        e._save_state()
        self.assertIsNone(e._open_p8_perp_position({}, 100))
        self.assertEqual(e._sync_perp_positions({}, {}, {})['opened'], [])
        self.assertEqual(e._sync_spot_positions({}, {}, {})['opened'], [])
        self.assertEqual(e.state['perp_resting_limit_orders'], {})
        self.assertEqual(e.state['spot_resting_limit_orders'], {})

    def test_legacy_cash_migration_is_idempotent(self):
        e = self.engine
        b = e.state['balances']
        b.update(hft_cash_usd=0, perp_cash_usd=6000, spot_cash_usd=4000,
                 spot_solana_cash_usd=2400, spot_base_cash_usd=1600)
        e._save_state()
        for _ in range(2):
            e._sync_hft_scalp_positions({}, {}, {})
        b = e.state['balances']
        self.assertEqual(b['hft_cash_usd'], 10000)
        self.assertEqual(b['perp_cash_usd'] + b['spot_cash_usd'] + b['spot_solana_cash_usd'] + b['spot_base_cash_usd'], 0)

    def test_native_depth_impulse_sizing_and_crash_guard(self):
        def entry(depth, impulse, crash=0, obi=0):
            return self.core.lib.rust_evaluate_hft_slot0_entry(1, depth, 3, 2.5, impulse, crash, obi, 1, 140)
        shallow = entry(120000, 1)
        deep = entry(600000, 1)
        self.assertGreater(deep.bullet_usd, shallow.bullet_usd)
        self.assertGreater(entry(120000, 3).bullet_usd, shallow.bullet_usd)
        for depth in (120000, 180000, 600000):
            for impulse in (.6, 1.5, 6.5):
                result = entry(depth, impulse)
                impact = (1 + result.bullet_usd / (depth / 2)) ** 2 - 1
                self.assertLessEqual(impact, min(impulse / 100 * .1, .003) + 1e-12)
                self.assertAlmostEqual(result.bullet_usd, round(result.bullet_usd, 2))
        self.assertEqual(entry(180000, 2, -.7).action_code, 2)
        self.assertEqual(entry(180000, 2, 0, -.5).action_code, 2)

    def test_sensor_three_seconds_staleness_and_no_synthetic_entries(self):
        st = MultiChainPushStreamer(str(Path(self.tmp.name) / 'stream.json'))
        def book(t, px):
            return {'time': t * 1000, 'levels': [[{'px': px-.01, 'sz': 100}] * 5,
                                                [{'px': px+.01, 'sz': 10}] * 5]}
        state = {'balances': {'hft_cash_usd': 15000}}
        for t, px in ((1000, 100), (1001, 100.1), (1003, 99)):
            st.live_l2_books = {'SOL': book(t, px)}
            with patch('network.ws_streamer.time.time', return_value=t):
                st._update_cross_chain_sol_impulse()
                st._evaluate_subsecond_l2_obi_hft(state)
        self.assertEqual(st.sol_perp_3s_impulse_pct, -1)
        self.assertEqual(st.sensor_updated_at_epoch, 1003)
        self.assertEqual(state['hft_positions'], {})
        with patch('network.ws_streamer.time.time', return_value=1010):
            st._update_cross_chain_sol_impulse()
        self.assertEqual(st.sensor_updated_at_epoch, 0)

    def test_pool_entry_requires_sensor_and_passes_live_values(self):
        e = self.engine
        info = dict(token_address='Token', pool_address='Pool', symbol='T', chain='solana')
        discovery = {'dex_markets': {'solana_breakout_tokens': [info]}}
        tape = {'Token': dict(price_usd=1, liquidity_usd=180000, m5_chg_pct=2,
                             h1_chg_pct=5, m5_buys=30, m5_bs_ratio=2.5,
                             source='PROCESSED_POOL_OBSERVATION', pool_address='Pool',
                             execution_liquidity_supported=True)}
        verdicts = {('solana', 'Token'): {'is_safe': True}}
        e._save_state()
        e._sync_hft_scalp_positions(discovery, tape, verdicts)
        self.assertEqual(e.state['hft_positions'], {})
        e.state['cross_chain_sensor'] = dict(updated_at_epoch=time.time(), sol_perp_3s_impulse_pct=-1, sol_perp_l2_obi=-.7)
        e._save_state()
        e._sync_hft_scalp_positions(discovery, tape, verdicts)
        self.assertEqual(e.state['hft_positions'], {})
        # Indexer-only or mismatched pools must never become HFT positions.
        e.state['cross_chain_sensor']['sol_perp_3s_impulse_pct'] = .4
        e.state['cross_chain_sensor']['sol_perp_l2_obi'] = .3
        for changes in ({'source': 'INDEXER'}, {'pool_address': 'Wrong'},
                        {'execution_liquidity_supported': False}):
            invalid = {'Token': {**tape['Token'], **changes}}
            e._save_state()
            e._sync_hft_scalp_positions(discovery, invalid, verdicts)
            self.assertEqual(e.state['hft_positions'], {})
        e.state['cross_chain_sensor']['sol_perp_3s_impulse_pct'] = .4
        e.state['cross_chain_sensor']['sol_perp_l2_obi'] = .3
        e._save_state()
        e._sync_hft_scalp_positions(discovery, tape, verdicts)
        self.assertIn('Token', e.state['hft_positions'])
        e.state['cross_chain_sensor']['sol_perp_3s_impulse_pct'] = -1
        e.state['cross_chain_sensor']['sol_perp_l2_obi'] = -.7
        e._save_state()
        e._sync_hft_scalp_positions(discovery, tape, verdicts)
        self.assertEqual(e.state['hft_positions'], {})
