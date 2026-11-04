"""Offline regression checks for bounded work, lock isolation and input guards."""
import asyncio
import ctypes
import http.client
import math
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from core.bounded_cache import BoundedCache
from core.guards import ContractSecurityShield
from core.rust_ffi import Web3QuantRustCore
from core.state_store import portfolio_lock
from engines.copy_engine import CopyTradingEngine
from network.solana_onchain_oracle import SolanaOnChainOracle
from network.telegram_notifier import TelegramTradeNotifier
from network.ws_streamer import MultiChainPushStreamer
from web.server import DashboardHandler, ThreadingHTTPServer


class ReadinessTest(unittest.TestCase):
    def test_all_caches_are_bounded_fifo(self):
        oracle = SolanaOnChainOracle(Mock())
        shield = ContractSecurityShield(Mock())
        with tempfile.TemporaryDirectory() as tmp:
            engine = CopyTradingEngine(state_path=str(Path(tmp) / 'state.json'))
            for cache in (oracle.pool_meta_cache, oracle.last_errors, shield._cache, engine._known_solana_items):
                self.assertIsInstance(cache, BoundedCache)
                for i in range(1024):
                    cache[str(i)] = i
                self.assertEqual(len(cache), 512)
                self.assertNotIn('511', cache)
                self.assertEqual(cache['512'], 512)
                cache['512'] = 'updated'
                cache['1024'] = 1024
                self.assertNotIn('512', cache)

    def test_notification_burst_has_one_bounded_worker(self):
        started, release = threading.Event(), threading.Event()
        def blocked_send(message):
            started.set()
            release.wait(3)
        with patch.object(TelegramTradeNotifier, 'send_message_sync', side_effect=blocked_send) as send:
            notifier = TelegramTradeNotifier(Mock())
            notifier.format_trade_message = Mock(return_value='test')
            notifier.notify_trade_async({})
            self.assertTrue(started.wait(1))
            worker = notifier._worker
            try:
                for _ in range(1000):
                    notifier.notify_trade_async({})
                self.assertIs(notifier._worker, worker)
                self.assertEqual(notifier._notifications.qsize(), 512)
                self.assertEqual(notifier.dropped_notifications, 488)
                self.assertEqual(send.call_count, 1)
            finally:
                release.set()
                notifier._notifications.join()

    def test_login_limits_and_parallel_requests(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), DashboardHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        host, port = server.server_address
        slow = http.client.HTTPConnection(host, port, timeout=2)
        try:
            slow.putrequest('POST', '/api/login')
            slow.putheader('Content-Length', '100')
            slow.endheaders()  # Leave one handler waiting for the body.
            for length, expected in [('8193', 413), ('-1', 400), ('invalid', 400)]:
                conn = http.client.HTTPConnection(host, port, timeout=2)
                conn.request('POST', '/api/login', headers={'Content-Length': length})
                self.assertEqual(conn.getresponse().status, expected)
                conn.close()
            conn = http.client.HTTPConnection(host, port, timeout=2)
            conn.request('POST', '/api/login', body='[]')
            self.assertEqual(conn.getresponse().status, 400)
            conn.close()
        finally:
            slow.close()
            server.shutdown()
            server.server_close()
            worker.join()

    def test_native_rejects_nonfinite_and_nonpositive_inputs(self):
        lib = Web3QuantRustCore().lib
        cases = [
            ('perp_entry', [1, 1, 100., 100., .9, 3, 1, 0, 0., 0., .01, 20e6, 10e6, 200.], [2, 3, 10, 11, 12, 13]),
            ('perp_tick', [1, 100., 100., 100., 95., 105., 101., 110., 200., 4., .9, 0, 0, 0., 4.5, 0.], [1, 2, 3, 8, 9, 10]),
            ('perp_limit', [1, 100., 101., 101., 105., 0., 4500., .02, .005, 200., 4., 1.5], [1, 2, 3, 6, 7, 8, 9, 10]),
            ('spot_tick', [1, 100., 100., 100., 0., 0., 150., 150000., 150000., 0., 0, 0, 0, 0, 0], [1, 2, 3, 6, 7, 8]),
            ('hft_scalp_tick', [100., 100., 100., 0., 150., 150000., 0., 900., 0, 0., 0.], [0, 1, 2, 4, 5, 7]),
        ]
        for name, args, positive in cases:
            fn = getattr(lib, 'rust_evaluate_' + name)
            self.assertNotEqual(fn(*args).action_code, -9, name)
            for index, kind in enumerate(fn.argtypes):
                if kind is not ctypes.c_double:
                    continue
                for value in (float('nan'), float('inf'), -float('inf')):
                    bad = args.copy()
                    bad[index] = value
                    result = fn(*bad)
                    self.assertEqual(result.action_code, -9, (name, index, value))
                    for field, typ in result._fields_:
                        if typ is ctypes.c_double:
                            self.assertTrue(math.isfinite(getattr(result, field)))
            for index in positive:
                for value in (0., -1.):
                    bad = args.copy()
                    bad[index] = value
                    self.assertEqual(fn(*bad).action_code, -9, (name, index, value))

    def test_prefetch_does_not_hold_portfolio_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = CopyTradingEngine(state_path=str(Path(tmp) / 'state.json'))
            def assert_unlocked(*args, **kwargs):
                with portfolio_lock(engine.state_path, blocking=False) as acquired:
                    self.assertTrue(acquired)
                return {}
            engine.fetch_hl_all_mids = Mock(side_effect=assert_unlocked)
            engine.fetch_dexscreener_live_tape = Mock(side_effect=assert_unlocked)
            engine.security_shield.verify_token = Mock(side_effect=assert_unlocked)
            engine.fill_verifier.fetch_hl_l2_book = Mock(side_effect=assert_unlocked)
            data = {'dex_markets': {'solana_breakout_tokens': [{'token_address':'mint', 'chain':'solana'}]},
                    'strategy_p6_perp_ensemble': {'immediate_actionable_orders':[{'coin':'SOL'}]}}
            engine._sync_perp_positions = Mock()
            engine._sync_spot_positions = Mock()
            engine._sync_hft_scalp_positions = Mock()
            engine.sync_perp_positions(data)
            engine.sync_spot_positions(data)
            engine.sync_hft_scalp_positions(data)
            engine.fetch_hl_all_mids.assert_called_once()
            self.assertEqual(engine.fetch_dexscreener_live_tape.call_count, 2)
            self.assertEqual(engine.security_shield.verify_token.call_count, 2)
            engine.fill_verifier.fetch_hl_l2_book.assert_called_once_with('SOL')


class RealtimeLatencyTest(unittest.IsolatedAsyncioTestCase):
    async def test_slow_io_does_not_block_or_overlap_ticks_even_on_cancel(self):
        streamer = MultiChainPushStreamer()
        started, release = threading.Event(), threading.Event()
        calls = []
        def slow_tick(spot):
            calls.append(spot)
            started.set()
            release.wait(3)
        streamer._process_realtime_tick = slow_tick
        streamer._schedule_realtime_tick()
        try:
            for _ in range(100):
                await asyncio.sleep(.001)
                if started.is_set():
                    break
            self.assertTrue(started.is_set())
            for _ in range(1000):
                streamer._schedule_realtime_tick(True)
            self.assertEqual(calls, [False])
            task = streamer._tick_task
            task.cancel()
            await asyncio.sleep(.01)
            streamer._schedule_realtime_tick()
            self.assertIs(streamer._tick_task, task)
            self.assertFalse(task.done())
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await streamer._tick_task
        streamer._schedule_realtime_tick()
        await streamer._tick_task
        self.assertEqual(calls, [False, True])

    async def test_rpc_prefetch_releases_writer_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            streamer = MultiChainPushStreamer(str(Path(tmp) / 'state.json'))
            def fetch(state):
                with portfolio_lock(streamer.state_path, blocking=False) as acquired:
                    self.assertTrue(acquired)
                return {}, {}
            streamer._fetch_spot_prices = fetch
            streamer._apply_realtime_tick = Mock()
            await asyncio.to_thread(streamer._process_realtime_tick, True)
            streamer._apply_realtime_tick.assert_called_once_with(({}, {}))
