"""Exercise real shared-library ABI and Python persistence, without network calls."""
import ctypes
import hashlib
import struct
import time
import unittest
from unittest.mock import Mock, patch

from core.rust_ffi import Web3QuantRustCore
from network.solana_onchain_oracle import LAYOUTS, decode_pool, mint_decimals
from network.ws_streamer import MultiChainPushStreamer
from test_consolidation import account, mint, tlv


def pool(kind):
    owner, (_, length, name, offsets) = next((k, v) for k, v in LAYOUTS.items() if v[0] == kind)
    raw = bytearray(length)
    raw[:8] = hashlib.sha256(('account:' + name).encode()).digest()[:8]
    for i, offset in enumerate(offsets):
        raw[offset:offset + 32] = bytes([i + 1]) * 32
    return owner, raw


class NativeFFITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = Web3QuantRustCore()

    def test_pool_layouts_and_bad_discriminators(self):
        for kind in ('PUMP', 'CPMM', 'WHIRLPOOL'):
            owner, raw = pool(kind)
            self.assertEqual(decode_pool(account(raw, owner))[0], kind)
            with self.assertRaises(ValueError):
                decode_pool(account(raw[:-1], owner))
            raw[0] ^= 1
            with self.assertRaises(ValueError):
                decode_pool(account(raw, owner))

    def test_invalid_keys_owner_and_executable(self):
        owner, raw = pool('PUMP')
        raw[43:75] = raw[75:107]
        with self.assertRaises(ValueError):
            decode_pool(account(raw, owner))
        owner, raw = pool('PUMP')
        for obj in (account(raw, 'unknown'), dict(account(raw, owner), executable=True)):
            with self.assertRaises(ValueError):
                decode_pool(obj)

    def test_tlv_trailing_garbage_and_duplicates(self):
        for tail in (b'\x01', b'\0\0\0\x01', tlv(18)):
            with self.assertRaises(ValueError):
                mint_decimals(account(mint(tlv(18)) + tail))
        self.assertEqual(mint_decimals(account(mint(tlv(18)) + bytes(8))), 6)

    def test_cpmm_and_whirlpool_price_abi(self):
        _, raw = pool('CPMM')
        for offset in (341, 349, 357, 365, 397, 405):
            struct.pack_into('<Q', raw, offset, 10)
        def price(raw, kind=2, r0=130, r1=230, d0=0, d1=0, ti=0, quote=1):
            return self.core.lib.rust_solana_pool_price(bytes(raw), len(raw), kind, r0, r1, d0, d1, ti, quote, 100)
        r = price(raw)
        self.assertEqual((r.status, r.price, r.liquidity, r.token_amount, r.quote_amount), (0, 2, 400, 100, 200))
        self.assertNotEqual(price(raw, r0=20).status, 0)
        self.assertNotEqual(price(raw, quote=float('nan')).status, 0)
        raw[329] = 4
        self.assertNotEqual(price(raw).status, 0)
        raw[329] = 0
        struct.pack_into('<Q', raw, 373, 101)
        self.assertNotEqual(price(raw).status, 0)
        _, raw = pool('WHIRLPOOL')
        raw[65:81] = (2 << 64).to_bytes(16, 'little')
        self.assertEqual(price(raw, 3, d0=9, d1=6).price, 4000)
        self.assertEqual(price(raw, 3, d0=9, d1=6, ti=1).price, 1 / 4000)
        self.assertEqual(price(raw, 3).liquidity, 0)

    def test_null_ffi_inputs(self):
        self.assertNotEqual(self.core.lib.rust_decode_solana_pool(None, 301, 1).status, 0)
        self.assertNotEqual(self.core.lib.rust_decode_solana_token(None, 82, 1, 0).status, 0)
        self.assertEqual(self.core.lib.rust_evaluate_l2_hft_entry(None, None, 5, None, None, 5, 100, 3).action_code, 0)

    def test_entry_scoring_and_short_symmetry(self):
        for sign in (1, -1):
            bids = [{'px': 99.99, 'sz': 100 if sign == 1 else 10}] * 5
            asks = [{'px': 100.01, 'sz': 10 if sign == 1 else 100}] * 5
            r = self.core.evaluate_l2_hft_entry(bids, asks, 100 - sign * 0.05, 3)
            self.assertEqual(r.action_code, sign)
            self.assertGreater(r.score, 60)
            self.assertGreater(r.bullet_usd, 0)
            self.assertLessEqual(r.bullet_usd * 4, r.depth_usd * 0.05)
            self.assertAlmostEqual(r.bullet_usd, min(round(1250 * abs(r.obi_5), 2), int(r.depth_usd * 0.05 / 4 * 100) / 100))
            self.assertEqual(r.entry_fee, round(r.bullet_usd * 4 * 0.00015 + 0.02, 2))
            self.assertEqual(self.core.evaluate_l2_hft_entry(bids, asks, 100, 2).action_code, 0)

    def test_tick_abi_and_accounting(self):
        r = self.core.lib.rust_evaluate_l2_hft_tick(1, 100, 100.21, 0, 99.85, 200, 4, 1, 180, 0, 0.8)
        self.assertEqual((r.action_code, r.fraction, r.cost_sold, r.remaining, r.fee), (1, 0.6, 120, 80, 0.09))
        self.assertAlmostEqual(r.pnl, 0.92)
        self.assertAlmostEqual(r.proceeds, 120.92)
        self.assertEqual(r.value, 80.67)
        bad = self.core.lib.rust_evaluate_l2_hft_tick(1, 0, 100, 0, 0, 200, 4, 1, 180, 0, 0)
        self.assertEqual(bad.action_code, -1)

    def test_hft_streamer_applies_trim_once(self):
        streamer = MultiChainPushStreamer.__new__(MultiChainPushStreamer)
        streamer.rust_core = self.core
        streamer.last_l2_hft_ts = 0
        streamer.hft_l2_history = {}
        streamer.live_l2_books = {'SOL': {'time': 1000000, 'levels': [
            [{'px': 100.20, 'sz': 100}] * 5, [{'px': 100.22, 'sz': 100}] * 5]}}
        pos = dict(scalp_type='L2_OFI_SCALP', coin='SOL', side='LONG', entry_px_usd=100,
                   remaining_cost_usd=200, leverage=4, opened_at_epoch=999, stop_loss_px_usd=99.85)
        state = {'hft_positions': {'L2:SOL': pos}, 'balances': {'hft_invested_usd': 200}}
        with patch('network.ws_streamer.time.time', return_value=1000):
            self.assertTrue(streamer._evaluate_subsecond_l2_obi_hft(state))
        self.assertEqual(pos['remaining_cost_usd'], 80)
        self.assertTrue(pos['wave_tp_triggered'])
        self.assertEqual(state['balances']['hft_invested_usd'], 80)
        with patch('network.ws_streamer.time.time', return_value=1001):
            streamer._evaluate_subsecond_l2_obi_hft(state)
        self.assertEqual(len(state['trade_log']), 1)
        self.assertEqual(pos['remaining_cost_usd'], 80)

    def test_limit_native_cancel_and_fill(self):
        call = self.core.lib.rust_evaluate_perp_limit
        args = (1, 100, 100, 100, 105, 1, 5400, 0.022, 0.005, 200, 4, 1.5)
        r = call(*args)
        self.assertEqual((r.action_code, r.maker_fee_usd, r.size_coins), (1, 0.12, 8))
        args = list(args)
        args[2] = 99
        self.assertEqual(call(*args).action_code, -3)
        args[2] = 100
        args[5] = 5400
        self.assertEqual(call(*args).action_code, -2)


if __name__ == '__main__':
    unittest.main()
