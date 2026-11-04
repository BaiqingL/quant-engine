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


class WebSocketTest(unittest.TestCase):
    def test_frame_lengths_and_partial_control(self):
        from web.websocket import frame, pop_control, ProtocolError
        import struct
        for size in (0, 125, 126, 65535, 65536):
            data = frame(b'x' * size)
            self.assertEqual(data[0], 0x81)
            marker = data[1]
            if size < 126:
                self.assertEqual(marker, size)
                offset = 2
            elif size <= 65535:
                self.assertEqual(marker, 126)
                self.assertEqual(struct.unpack('!H', data[2:4])[0], size)
                offset = 4
            else:
                self.assertEqual(marker, 127)
                self.assertEqual(struct.unpack('!Q', data[2:10])[0], size)
                offset = 10
            self.assertEqual(data[offset:], b'x' * size)
        buf = bytearray(b'\x89\x82abcd')
        self.assertIsNone(pop_control(buf))
        buf.extend(bytes((ord('h') ^ ord('a'), ord('i') ^ ord('b'))))
        self.assertEqual(pop_control(buf), (9, b'hi'))
        for invalid in (b'\x89\x00', b'\x09\x80', b'\x89\xfe', b'\x88\x81abcdx'):
            with self.assertRaises(ProtocolError):
                pop_control(bytearray(invalid))

    def test_authenticated_stream_changes_ping_close_and_errors(self):
        import socket
        import struct
        import threading
        import time
        from http.server import ThreadingHTTPServer
        from web.server import DashboardHandler
        from web.auth import default_auth_manager

        def read_exact(sock, count):
            data = b''
            while len(data) < count:
                chunk = sock.recv(count - len(data))
                if not chunk:
                    raise EOFError()
                data += chunk
            return data

        def read_frame(sock):
            first, size = read_exact(sock, 2)
            if size == 126:
                size = struct.unpack('!H', read_exact(sock, 2))[0]
            elif size == 127:
                size = struct.unpack('!Q', read_exact(sock, 8))[0]
            return first & 15, read_exact(sock, size)

        def client_control(opcode, payload):
            mask = b'abcd'
            return bytes((0x80 | opcode, 0x80 | len(payload))) + mask + bytes(v ^ mask[i % 4] for i, v in enumerate(payload))

        with tempfile.TemporaryDirectory() as directory:
            class Handler(DashboardHandler):
                STATE_PATH = str(Path(directory) / 'state.json')
                LIVE_PATH = str(Path(directory) / 'live.json')
                POLL_SECONDS = 0.01
                TICK_SECONDS = 0.05

                def _get_summary(self):
                    return json.loads(Path(self.STATE_PATH).read_text())

            Path(Handler.STATE_PATH).write_text('{"value":1}')
            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            cookie = 'q5_session=' + default_auth_manager.create_session_token('admin')

            def connect(path='/ws', auth=True, extra=''):
                sock = socket.create_connection(server.server_address, timeout=2)
                self.addCleanup(sock.close)
                request = (f'GET {path} HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n'
                           'Connection: keep-alive, Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                           'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n')
                if auth:
                    request += f'Cookie: {cookie}\r\n'
                sock.sendall((request + extra + '\r\n').encode())
                headers = b''
                while not headers.endswith(b'\r\n\r\n'):
                    headers += read_exact(sock, 1)
                return sock, headers

            try:
                sock, headers = connect(auth=False)
                self.assertIn(b'401', headers)
                sock.close()
                sock, headers = connect(extra='Origin: https://evil.invalid\r\n')
                self.assertIn(b'403', headers)
                sock.close()
                for path in ('/ws', '/sleeves/ws'):
                    sock, headers = connect(path)
                    self.assertIn(b'HTTP/1.1 101', headers)
                    self.assertIn(b's3pPLMBiTxaQ9kYGzzhZRbK+xOo=', headers)
                    opcode, data = read_frame(sock)
                    self.assertEqual(opcode, 1)
                    self.assertEqual(json.loads(data)['value'], 1)
                    Path(Handler.STATE_PATH).write_text('{"value":2}')
                    self.assertEqual(json.loads(read_frame(sock)[1])['value'], 2)
                    ping = client_control(9, b'hello')
                    sock.sendall(ping[:3])
                    time.sleep(0.02)
                    sock.sendall(ping[3:])
                    self.assertEqual(read_frame(sock), (10, b'hello'))
                    sock.sendall(client_control(8, struct.pack('!H', 1000)))
                    self.assertEqual(read_frame(sock), (8, struct.pack('!H', 1000)))
                    sock.close()
                    Path(Handler.STATE_PATH).write_text('{"value":1}')
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_live_marks_long_short_staleness_and_no_persistence(self):
        from web.live_marks import overlay_live_marks
        import copy
        state = {'perp_positions': {'BTC': dict(coin='BTC', side='LONG', entry_px=100,
                   size_coins=2, margin_usd=50, leverage=4, opened_at_epoch=990)},
                 'hft_positions': {'L2:BTC': dict(coin='BTC', side='SHORT', entry_px_usd=100,
                   remaining_cost_usd=100, leverage=4, scalp_type='L2_OFI_SCALP', opened_at_epoch=995)}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'mids.json'
            path.write_text(json.dumps({'updated_at_epoch': 1000, 'mids': {'BTC': 110}}))
            raw = path.read_bytes()
            marked = copy.deepcopy(state)
            overlay_live_marks(marked, path, now=1001)
            self.assertEqual(marked['perp_positions']['BTC']['unrealized_pnl_usd'], 20)
            self.assertEqual(marked['perp_positions']['BTC']['hold_seconds'], 11)
            self.assertEqual(marked['hft_positions']['L2:BTC']['unrealized_pnl_usd'], -40)
            self.assertEqual(marked['hft_positions']['L2:BTC']['current_value_usd'], 60)
            self.assertEqual(path.read_bytes(), raw)
            stale = copy.deepcopy(state)
            overlay_live_marks(stale, path, now=1011)
            self.assertNotIn('mark_px', stale['perp_positions']['BTC'])
            self.assertNotIn('mark_px', state['perp_positions']['BTC'])
