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

