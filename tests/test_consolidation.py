import base64
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from core import state_store
from engines.copy_engine import CopyTradingEngine
from network.ws_streamer import MultiChainPushStreamer
from network.solana_onchain_oracle import b58encode, mint_decimals, vault_amount

TOKEN_2022 = 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb'
TOKEN = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'


def account(raw, owner=TOKEN_2022):
    return {'owner': owner, 'data': [base64.b64encode(raw).decode(), 'base64']}


def mint(*extensions):
    raw = bytearray(82)
    raw[44:46] = bytes([6, 1])
    if extensions:
        raw.extend(bytes(83) + b'\x01' + b''.join(extensions))
    return raw


def tlv(kind, value=b''):
    return struct.pack('<HH', kind, len(value)) + value


class TokenExtensionsTest(unittest.TestCase):
    def test_legacy_and_bare_token_2022_mints(self):
        for owner in (TOKEN, TOKEN_2022):
            self.assertEqual(mint_decimals(account(mint(), owner)), 6)

    def test_metadata_pointer_and_multiple_extensions(self):
        self.assertEqual(mint_decimals(account(mint(tlv(18, bytes(64)), tlv(19, b'metadata')))), 6)

    def test_immutable_owner_vault(self):
        raw = bytearray(165)
        raw[:32] = bytes([7]) * 32
        struct.pack_into('<Q', raw, 64, 123456789)
        raw[108] = 1
        raw.extend(b'\x02' + tlv(7))
        self.assertEqual(len(raw), 170)
        self.assertEqual(vault_amount(account(raw), b58encode(raw[:32])), 123456789)
        with self.assertRaises(ValueError):
            vault_amount(account(raw), b58encode(bytes([8]) * 32))

    def test_fee_after_benign_extension_rejected(self):
        with self.assertRaisesRegex(ValueError, 'TransferFeeConfig'):
            mint_decimals(account(mint(tlv(18, bytes(64)), tlv(1, bytes(108)))))

    def test_bad_layouts_rejected(self):
        valid = mint(tlv(18, bytes(64)))
        variants = [valid[:-1], valid[:168], mint() + b'\0', valid[:165] + b'\x02' + valid[166:]]
        for raw in variants:
            with self.subTest(length=len(raw)), self.assertRaises(ValueError):
                mint_decimals(account(raw))
        with self.assertRaises(ValueError):
            mint_decimals(account(valid, TOKEN))


class TapeMergeTest(unittest.TestCase):
    def setUp(self):
        self.engine = CopyTradingEngine.__new__(CopyTradingEngine)
        self.engine.state = {}
        self.engine._known_solana_items = {'Token': {'token_address': 'Token', 'pool_address': 'Pool'}}
        self.engine.fetch_sol_sensor_mid = Mock(return_value=150)
        self.live = dict(price_usd=2, liquidity_usd=200000, pool_address='Pool',
                         m5_chg_pct=0, h1_chg_pct=0, m5_buys=0, m5_sells=0,
                         m5_bs_ratio=1, h1_bs_ratio=1, observed_window_seconds=0)
        self.engine.solana_oracle = Mock()
        self.engine.solana_oracle.fetch_live_onchain_tape.return_value = ({}, {}, {'Token': self.live})
        self.engine.session = Mock()
        self.pair = dict(baseToken={'address': 'Token'}, pairAddress='Pool', chainId='solana',
                         priceUsd='1', liquidity={'usd': 100000}, priceChange={'m5': 5, 'h1': 10},
                         txns={'m5': {'buys': 20, 'sells': 4}, 'h1': {'buys': 100, 'sells': 49}})

    def test_indexed_statistics_survive_oracle_warmup_and_maturity(self):
        for window in (0, 299, 300, 600):
            self.live['observed_window_seconds'] = window
            self.engine.session.get.return_value.json.return_value = {'pairs': [self.pair]}
            tape = self.engine.fetch_dexscreener_live_tape(['Token'])['Token']
            self.assertEqual((tape['price_usd'], tape['liquidity_usd']), (2, 200000))
            self.assertEqual((tape['m5_chg_pct'], tape['h1_chg_pct'], tape['m5_buys'], tape['m5_bs_ratio']), (5, 10, 20, 4.2))

    def test_wrong_pool_not_mixed(self):
        self.engine.session.get.return_value.json.return_value = {'pairs': [dict(self.pair, pairAddress='Other')]}
        self.assertEqual(self.engine.fetch_dexscreener_live_tape(['Token'])['Token'], self.live)

    def test_indexer_failure_preserves_live_price(self):
        self.engine.session.get.side_effect = OSError('offline')
        self.assertEqual(self.engine.fetch_dexscreener_live_tape(['Token'])['Token']['price_usd'], 2)

    def test_indexed_fallback_without_oracle(self):
        self.engine.solana_oracle.fetch_live_onchain_tape.side_effect = OSError('offline')
        self.engine.session.get.return_value.json.return_value = {'pairs': [self.pair]}
        self.assertEqual(self.engine.fetch_dexscreener_live_tape(['Token'])['Token']['price_usd'], 1)


class StatePublicationTest(unittest.TestCase):
    def test_disk_and_mirror_receive_latest_state(self):
        with tempfile.TemporaryDirectory() as directory:
            disk, mirror = Path(directory) / 'disk.json', Path(directory) / 'shm.json'
            with patch.object(state_store, 'DEFAULT_STATE_PATH', str(disk)), patch.object(state_store, 'SHM_STATE_PATH', str(mirror)):
                for version in (1, 2):
                    state_store.publish_portfolio_state(disk, {'version': version})
                    self.assertEqual(json.loads(disk.read_text()), {'version': version})
                    self.assertEqual(disk.read_bytes(), mirror.read_bytes())

    def test_realtime_tick_publishes_disk_and_mirror(self):
        with tempfile.TemporaryDirectory() as directory:
            disk, mirror = Path(directory) / 'disk.json', Path(directory) / 'mirror.json'
            disk.write_text('{"balances": {}, "updated_at": "old"}')
            streamer = MultiChainPushStreamer.__new__(MultiChainPushStreamer)
            streamer.state_path = str(disk)
            streamer.last_flush_ts = 0
            streamer.started_at = 0
            streamer.live_mids = {}
            streamer.live_l2_books = {}
            streamer.http = Mock()
            streamer.http.get_latency_stats.return_value = {}
            streamer.active_solana_ws_url = 'wss://example.invalid'
            for name in ('ticks_received', 'l2_updates_received', 'solana_slot_events',
                         'base_block_events', 'whale_fills_received', 'latest_solana_slot', 'latest_base_block'):
                setattr(streamer, name, 0)
            def update(state):
                state['balances']['hft_cash_usd'] = 123
                return True
            streamer._refresh_hft_prices_on_push = lambda state, prices: update(state)
            with patch.object(state_store, 'DEFAULT_STATE_PATH', str(disk)), patch.object(state_store, 'SHM_STATE_PATH', str(mirror)), patch('network.ws_streamer.orjson', None), patch('network.ws_streamer.json.dumps', side_effect=OSError('optional book telemetry unavailable')):
                streamer._apply_realtime_tick(({}, {}))
            result = json.loads(disk.read_text())
            self.assertEqual(result['balances']['hft_cash_usd'], 123)
            self.assertNotEqual(result['updated_at'], 'old')
            self.assertEqual(disk.read_bytes(), mirror.read_bytes())

    def test_custom_portfolio_does_not_publish_global_mirror(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(state_store, 'SHM_STATE_PATH', str(Path(directory) / 'mirror.json')):
            state_store.publish_portfolio_state(Path(directory) / 'custom.json', {})
            self.assertFalse(Path(state_store.SHM_STATE_PATH).exists())

    def test_failed_serialization_keeps_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            state_store.atomic_write_json(path, {'version': 1})
            with self.assertRaises(ValueError):
                state_store.atomic_write_json(path, {'value': float('nan')})
            self.assertEqual(json.loads(path.read_text()), {'version': 1})
            self.assertEqual(list(Path(directory).iterdir()), [path])


if __name__ == '__main__':
    unittest.main()
