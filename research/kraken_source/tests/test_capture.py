import io
import http.client
import json
from pathlib import Path
from types import SimpleNamespace
import socket
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

from research.kraken_source import capture as c


class Headers(dict):
    def raw_items(self):
        return self.items()


class Response(io.BytesIO):
    def __init__(self, raw=b'{"error":[],"result":{}}', status=200, url=None):
        super().__init__(raw)
        self.status, self.url = status, url
        self.headers = Headers({"Content-Length": str(len(raw)), "Content-Type": "application/json"})

    def geturl(self):
        return self.url


class Opener:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or [Response() for _ in c.URLS]

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        response = self.responses.pop(0)
        response.url = response.url or request.full_url
        return response


def ack(number):
    channel = c.SUBSCRIPTIONS[number - 1]["params"]["channel"]
    result = {"channel": channel}
    if number != 1:
        result["symbol"] = "BTC/USD"
    return json.dumps({"method": "subscribe", "req_id": number, "success": True, "result": result})


class Websocket:
    def __init__(self, messages=None):
        self.messages = list(messages if messages is not None else [ack(i) for i in (1, 2, 3)])
        self.response = SimpleNamespace(status_code=101, headers=Headers({"Upgrade": "websocket"}))
        self.close_code = None
        self.close_reason = None
        self.sent = []
        self.closed = False

    def send(self, message):
        self.sent.append(message)

    def recv(self, timeout):
        if self.messages:
            return self.messages.pop(0)
        # Exercise normal receive timeout independently of the hard alarm.
        time.sleep(max(0, timeout - .0005))
        raise TimeoutError()

    def close(self, code, reason):
        self.close_code, self.close_reason = code, reason

    def close_socket(self):
        self.closed = True


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "capture"
        self.enterContext(mock.patch.object(c, "HTTP_SPACING_SECONDS", 0))
        self.enterContext(mock.patch.object(c, "CAPTURE_SECONDS", .01))
        self.enterContext(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")))
        self.enterContext(mock.patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")))

    def run_capture(self, opener=None, ws=None, connector=None):
        opener = opener or Opener()
        ws = ws or Websocket()
        connector = connector or mock.Mock(return_value=ws)
        return c.capture(self.output, opener=opener, connector=connector)

    def test_exact_inventory_receipts_and_raw_hashes(self):
        opener, ws = Opener(), Websocket()
        connector = mock.Mock(return_value=ws)
        result = self.run_capture(opener, ws, connector)
        self.assertEqual(result["status"], "transport_capture_complete_pending_offline_audit")
        self.assertEqual([req.full_url for req, _ in opener.calls], list(c.URLS))
        self.assertTrue(all(req.method == "GET" and not req.data for req, _ in opener.calls))
        connector.assert_called_once()
        self.assertEqual([json.loads(v) for v in ws.sent], list(c.SUBSCRIPTIONS))
        for record in result["requests"]:
            raw = (self.output / record["body_path"]).read_bytes()
            self.assertEqual(c.sha256(raw), record["body_sha256"])
            self.assertLessEqual(record["before"]["monotonic_ns"], record["after"]["monotonic_ns"])
        raw = (self.output / "ws-payloads.bin").read_bytes()
        for record in result["websocket"]["messages"]:
            self.assertEqual(c.sha256(raw[record["offset"]:record["offset"] + record["bytes"]]), record["sha256"])
        self.assertFalse(result["strategy_or_returns_evaluated"])
        self.assertFalse(result["source_audit_passed"])
        self.assertTrue(ws.closed)
        self.assertEqual(json.loads((self.output / "manifest.json").read_bytes()), result)

    def test_http_denial_and_redirect_preserve_body_and_stop(self):
        for status in (401, 403, 451, 429, 302):
            with self.subTest(status=status):
                self.output = self.root / str(status)
                opener = Opener([Response(b'{"error":"restricted"}', status)])
                connector = mock.Mock()
                result = self.run_capture(opener=opener, connector=connector)
                self.assertEqual(result["stop_reason"], f"http_status_{status}")
                self.assertEqual((self.output / "http-1.body").read_bytes(), b'{"error":"restricted"}')
                self.assertEqual(len(opener.calls), 1)
                connector.assert_not_called()

    def test_redirect_handler_never_follows(self):
        handler = c.NoRedirect()
        request = urllib.request.Request(c.URLS[0])
        with self.assertRaises(urllib.error.HTTPError) as raised:
            handler.http_error_302(request, io.BytesIO(b"moved"), 302, "Moved", Headers({"Location": "https://elsewhere.invalid/"}))
        self.assertEqual(raised.exception.read(), b"moved")

    def test_default_http_opener_explicitly_disables_proxies(self):
        opener = Opener()
        with mock.patch.object(c.urllib.request, "build_opener", return_value=opener) as build:
            c.capture(self.output, connector=mock.Mock(return_value=Websocket()))
        handlers = build.call_args.args
        self.assertEqual(handlers[0].proxies, {})
        self.assertIsInstance(handlers[1], c.NoRedirect)

    def test_bound_http_body_and_failure_manifest(self):
        with mock.patch.object(c, "MAX_HTTP_BYTES", 16):
            result = self.run_capture(Opener([Response(b"x" * 100)]))
        self.assertEqual(result["stop_reason"], "http_body_limit")
        self.assertEqual((self.output / "http-1.body").stat().st_size, 16)
        self.assertTrue(result["requests"][0]["body_truncated"])

    def test_continuous_stream_hits_absolute_request_deadline(self):
        class Slow(Response):
            def read1(self, _count):
                time.sleep(.003)
                return b"x"
        with mock.patch.object(c, "REQUEST_SECONDS", .02):
            result = self.run_capture(Opener([Slow()]))
        self.assertEqual(result["stop_reason"], "request_deadline")
        self.assertGreater((self.output / "http-1.body").stat().st_size, 0)
        self.assertTrue(result["requests"][0]["body_truncated"])

    def test_invalid_declared_content_length_retains_bounded_body(self):
        raw = b'{"error":[],"result":{}}'
        for index, length in enumerate(("wrong", "-1", "1.0", "2,2", "\u0662", "")):
            self.output = self.root / f"invalid-length-{index}"
            response = Response(raw)
            response.headers["Content-Length"] = length
            result = self.run_capture(Opener([response]))
            self.assertEqual(result["stop_reason"], "invalid_content_length")
            self.assertEqual((self.output / "http-1.body").read_bytes(), raw)
            self.assertTrue(result["requests"][0]["invalid_declared_content_length"])

    def test_declared_content_length_mismatch_retains_body(self):
        raw = b'{"error":[],"result":{}}'
        for declared in (len(raw) - 1, len(raw) + 1):
            self.output = self.root / f"mismatch-{declared}"
            response = Response(raw)
            response.headers["Content-Length"] = str(declared)
            result = self.run_capture(Opener([response]))
            self.assertEqual(result["stop_reason"], "http_length_mismatch")
            self.assertEqual((self.output / "http-1.body").read_bytes(), raw)

    def test_incomplete_read_preserves_partial_prefix_within_bound(self):
        class Partial(Response):
            reads = 0
            def read1(self, _count):
                self.reads += 1
                if self.reads == 1:
                    return b"abc"
                raise http.client.IncompleteRead(b"defghijklmnop", 30)
        with mock.patch.object(c, "MAX_HTTP_BYTES", 8):
            result = self.run_capture(Opener([Partial()]))
        self.assertEqual(result["stop_reason"], "IncompleteRead")
        self.assertEqual((self.output / "http-1.body").read_bytes(), b"abcdefgh")
        self.assertEqual(result["requests"][0]["incomplete_read_partial_bytes"], 5)
        self.assertTrue(result["requests"][0]["incomplete_read_partial_truncated"])
        self.assertTrue(result["requests"][0]["body_truncated"])

    def test_overall_deadline_wins_request_limit(self):
        class Slow(Response):
            def read1(self, _count):
                time.sleep(.1)
                return b"x"
        with mock.patch.object(c, "TOTAL_SECONDS", .015):
            result = self.run_capture(Opener([Slow()]))
        self.assertEqual(result["stop_reason"], "overall_deadline")

    def test_rest_application_error_and_duplicate_json_stop(self):
        for i, raw in enumerate((b'{"error":["rate limited"],"result":{}}', b'{"error":[],"error":[],"result":{}}')):
            self.output = self.root / str(i)
            opener, connector = Opener([Response(raw)]), mock.Mock()
            result = self.run_capture(opener=opener, connector=connector)
            self.assertEqual(result["status"], "failed")
            self.assertIsNotNone(result["requests"][0]["failure"])
            connector.assert_not_called()

    def test_websocket_error_and_invalid_ack_are_raw_preserved(self):
        for i, message in enumerate((json.dumps({"error": "denied"}), ack(1), '{"method":"subscribe","req_id":true,"success":true}')):
            self.output = self.root / str(i)
            ws = Websocket([ack(1), message])
            result = self.run_capture(ws=ws)
            self.assertEqual(result["status"], "failed")
            self.assertIn(message.encode(), (self.output / "ws-payloads.bin").read_bytes())
            self.assertTrue(ws.closed)

    def test_missing_ack_is_inconclusive_failure_not_source_success(self):
        result = self.run_capture(ws=Websocket([]))
        self.assertEqual(result["stop_reason"], "missing_subscription_ack")
        self.assertFalse(result["source_audit_passed"])

    def test_websocket_byte_bound_preserves_prefix_and_stops(self):
        ws = Websocket(["x" * 100])
        with mock.patch.object(c, "MAX_WS_BYTES", 20):
            result = self.run_capture(ws=ws)
        self.assertEqual(result["stop_reason"], "websocket_payload_limit")
        self.assertEqual((self.output / "ws-payloads.bin").read_bytes(), b"x" * 20)
        self.assertTrue(result["websocket"]["messages"][0]["truncated"])

    def test_websocket_message_count_limit(self):
        with mock.patch.object(c, "MAX_WS_MESSAGES", 1):
            result = self.run_capture()
        self.assertEqual(result["stop_reason"], "websocket_message_count_limit")

    def test_interrupted_websocket_record_state_cannot_pass_capture(self):
        validator = c.payload_records_valid
        for index, change in enumerate(("offset", "length", "hash", "missing")):
            self.output = self.root / f"interrupted-{index}"
            def interrupted(raw, records):
                if change == "offset":
                    records[-1]["offset"] += 1
                elif change == "length":
                    records[-1]["bytes"] -= 1
                elif change == "hash":
                    records[-1]["sha256"] = "0" * 64
                else:
                    records.pop()
                return validator(raw, records)
            with mock.patch.object(c, "payload_records_valid", side_effect=interrupted):
                result = self.run_capture()
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["stop_reason"], "websocket_capture_integrity_failure")
            self.assertFalse(result["websocket"]["payload_integrity_valid"])
            self.assertGreater((self.output / "ws-payloads.bin").stat().st_size, 0)

    def test_hard_deadline_after_recv_before_record_is_explicit_failure(self):
        class Dequeued(Websocket):
            count = 0
            def recv(self, timeout):
                result = super().recv(timeout)
                self.count += 1
                return result
        ws = Dequeued([ack(1), ack(2), ack(3), '{"channel":"heartbeat"}'])
        real_clock, interrupted = c.clock, False

        def interrupt_after_recv():
            nonlocal interrupted
            if ws.count == 4 and not interrupted:
                interrupted = True
                raise c.ProbeError("websocket_capture_deadline")
            return real_clock()

        with mock.patch.object(c, "clock", side_effect=interrupt_after_recv):
            result = self.run_capture(ws=ws)
        self.assertEqual(ws.count, 4)
        self.assertEqual(len(result["websocket"]["messages"]), 3)
        self.assertTrue(result["websocket"]["payload_integrity_valid"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["stop_reason"], "websocket_capture_deadline")
        self.assertTrue(result["websocket"]["interrupted_message_may_be_unrecorded"])

    def test_websocket_handshake_denial_keeps_body_and_never_retries(self):
        from websockets.exceptions import InvalidStatus
        from websockets.http11 import Response as WSResponse
        from websockets.datastructures import Headers as WSHeaders
        exc = InvalidStatus(WSResponse(451, "Restricted", WSHeaders(), b"unavailable"))
        connector = mock.Mock(side_effect=exc)
        result = self.run_capture(connector=connector)
        connector.assert_called_once()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["websocket"]["handshake"]["status"], 451)
        self.assertEqual((self.output / "ws-handshake-error.body").read_bytes(), b"unavailable")

    def test_websocket_handshake_absolute_deadline(self):
        def slow(_timeout):
            time.sleep(.1)
            return Websocket()
        with mock.patch.object(c, "REQUEST_SECONDS", .02):
            result = self.run_capture(connector=slow)
        self.assertEqual(result["stop_reason"], "websocket_handshake_deadline")
        self.assertEqual((self.output / "ws-payloads.bin").read_bytes(), b"")

    def test_interrupt_retains_failure_manifest(self):
        opener = mock.Mock()
        opener.open.side_effect = KeyboardInterrupt()
        result = self.run_capture(opener=opener)
        self.assertEqual(result["stop_reason"], "KeyboardInterrupt")
        self.assertTrue((self.output / "manifest.json").is_file())

    def test_real_pinned_connector_configuration_and_redirect_refusal(self):
        from websockets.sync.client import reconnect
        from websockets.exceptions import InvalidStatus
        from websockets.http11 import Response as WSResponse
        from websockets.datastructures import Headers as WSHeaders
        exc = InvalidStatus(WSResponse(302, "Moved", WSHeaders({"Location": "wss://elsewhere.invalid/"}), b"moved"))
        configurations = []

        def open_connection(instance, _deadline):
            configurations.append(instance)
            raise exc

        with mock.patch.object(reconnect, "open_connection", open_connection):
            with self.assertRaises(InvalidStatus):
                c.websocket_connector(1)
        self.assertEqual(len(configurations), 1)
        instance = configurations[0]
        self.assertEqual(instance.uri, c.WS_URL)
        self.assertIsNone(instance.proxy)
        self.assertIsNone(instance.protocol_kwargs["extensions"])
        self.assertIsNone(instance.connection_kwargs["ping_interval"])
        self.assertEqual(instance.connection_kwargs["max_queue"], 1)
        self.assertEqual(instance.protocol_kwargs["max_size"], c.MAX_WS_MESSAGE_BYTES)

    def test_exclusive_output_and_symlink_parent(self):
        self.run_capture()
        before = (self.output / "manifest.json").read_bytes()
        with self.assertRaises(FileExistsError):
            self.run_capture()
        self.assertEqual((self.output / "manifest.json").read_bytes(), before)
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(c.ProbeError):
            c.capture(alias / "new", opener=Opener(), connector=mock.Mock())

    def test_strict_json_and_market_identity_schema(self):
        for raw in (b'[]', b'{"x":NaN}', b'{"x":1,"x":2}', b'\xff'):
            with self.assertRaises(c.ProbeError):
                c.strict_object(raw)
        with self.assertRaises(c.ProbeError):
            c.ws_schema({"channel": "trade", "type": "update", "data": [{"symbol": "BTC/USDT"}]}, set())


if __name__ == "__main__":
    unittest.main()
