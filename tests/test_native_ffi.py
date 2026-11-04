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
        self.assertEqual(self.core.lib.rust_evaluate_sol_l2_sensor(None, None, 5, None, None, 5, 100, 3).mid, 0)






if __name__ == '__main__':
    unittest.main()
