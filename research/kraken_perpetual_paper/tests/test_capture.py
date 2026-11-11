from contextlib import nullcontext, redirect_stdout
from datetime import datetime, timedelta, timezone
from email.message import Message
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from research.kraken_perpetual_paper import capture, source
from research.kraken_perpetual_paper.tests.test_source import NOW_NS, book, encode, funding, receipt, ticker


class Response:
    code = 200

    def __init__(self, body, headers=None):
        self.body = io.BytesIO(body)
        self.headers = headers or {"Content-Length": str(len(body))}

    def read(self, size):
        return self.body.read(size)

    def close(self):
        self.body.close()


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / "capture"
        self.requested = []
        self.enterContext(mock.patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")))
        self.enterContext(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")))

    def fetch(self, kind):
        self.requested.append(kind)
        return {"kind": kind, "url": capture.BASE + capture.ROUTES[kind],
                **receipt(), "headers": {"date": "Wed, 11 Nov 2026 20:30:00 GMT", "age": "0"},
                "header_pairs": [["Age", "0"]], "raw": encode({"book": book, "ticker": ticker, "funding": funding}[kind]())}

    def transport(self, kind, response):
        return capture.fetch_public(kind, clock=lambda: {"wall_ns": NOW_NS, "monotonic_ns": 1_000_000_000},
                                    guard=lambda _end: nullcontext(),
                                    opener=SimpleNamespace(open=lambda *args, **kwargs: response))

    def test_normal_capture_is_durable_readonly_and_hash_bound(self):
        manifest = capture.capture_public(self.output, include_funding=True, fetcher=self.fetch)
        self.assertEqual(self.requested, ["book", "ticker", "funding"])
        self.assertTrue(manifest["qualified"])
        self.assertEqual(json.loads((self.output / "manifest.json").read_bytes()), manifest)
        for record in manifest["sources"].values():
            for reference in (record["body"], record["receipt"]):
                path = self.output / reference["path"]
                self.assertEqual(path.stat().st_size, reference["bytes"])
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), reference["sha256"])
                self.assertEqual(path.stat().st_mode & 0o222, 0)
        self.assertEqual(self.output.stat().st_mode & 0o222, 0)
        self.assertFalse((self.output / ".manifest.tmp").exists())

    def test_existing_directory_rejected_before_network(self):
        self.output.mkdir()
        with self.assertRaises(FileExistsError):
            capture.capture_public(self.output, fetcher=self.fetch)
        self.assertEqual(self.requested, [])

    def test_all_raw_and_receipts_fsynced_before_atomic_manifest_publish(self):
        synced = set()
        real_sync, real_link = os.fsync, os.link

        def sync(fd):
            synced.add(os.fstat(fd).st_ino)
            real_sync(fd)

        def publish(*args, **kwargs):
            self.assertFalse((self.output / "manifest.json").exists())
            for name in ("book.body", "book.receipt.json", "ticker.body", "ticker.receipt.json", ".manifest.tmp"):
                self.assertIn((self.output / name).stat().st_ino, synced)
            return real_link(*args, **kwargs)

        with mock.patch.object(capture.os, "fsync", side_effect=sync), mock.patch.object(capture.os, "link", side_effect=publish):
            capture.capture_public(self.output, fetcher=self.fetch)

    def test_failed_write_does_not_publish_manifest(self):
        with mock.patch.object(capture.os, "fsync", side_effect=OSError("synthetic fsync failure")):
            with self.assertRaises(OSError):
                capture.capture_public(self.output, fetcher=self.fetch)
        self.assertFalse((self.output / "manifest.json").exists())

    def test_invalid_source_and_transport_preserve_raw_receipts(self):
        def invalid(kind):
            response = self.fetch(kind)
            response.update(raw=b'{"result":NaN}', complete=False, failure="body_byte_limit")
            return response

        manifest = capture.capture_public(self.output, fetcher=invalid)
        self.assertFalse(manifest["qualified"])
        for kind, record in manifest["sources"].items():
            self.assertIsNotNone(record["parse_error"])
            self.assertEqual((self.output / (kind + ".body")).read_bytes(), b'{"result":NaN}')
            self.assertEqual(json.loads((self.output / (kind + ".receipt.json")).read_bytes())["failure"], "body_byte_limit")

    def test_extreme_json_number_failure_is_durable(self):
        body = b'{"result":"success","serverTime":1e999999999999999999999999999}'

        def malformed(kind):
            response = self.fetch(kind)
            response["raw"] = body
            return response

        manifest = capture.capture_public(self.output, fetcher=malformed)
        self.assertFalse(manifest["qualified"])
        self.assertEqual(manifest["sources"]["ticker"]["parse_error"], "invalid_numeric_json")
        self.assertEqual((self.output / "ticker.body").read_bytes(), body)

    def test_stale_ticker_retained_with_visible_clock_failure(self):
        def stale(kind):
            response = self.fetch(kind)
            if kind == "ticker":
                payload = ticker()
                payload["serverTime"] = "2026-11-11T20:29:00Z"
                response["raw"] = encode(payload)
            return response

        manifest = capture.capture_public(self.output, fetcher=stale)
        self.assertFalse(manifest["qualified"])
        self.assertFalse(manifest["current_funding_hour_unambiguous"])
        record = manifest["sources"]["ticker"]
        self.assertIsNotNone(record["parsed"])
        self.assertIn("stale_server_clock", record["qualification"]["reasons"])

    def test_funding_body_above_old_cap_is_complete_and_parseable(self):
        start = datetime(2025, 1, 1, tzinfo=timezone.utc)
        payload = funding()
        payload["rates"] = [{"timestamp": (start + timedelta(hours=hour)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "fundingRate": "0.123456789123456789", "relativeFundingRate": "0.000001234567891234"}
                            for hour in range(10000)]
        body = encode(payload)
        self.assertGreater(len(body), 1042526)
        result = self.transport("funding", Response(body))
        self.assertTrue(result["complete"])
        self.assertEqual(result["raw"], body)
        self.assertEqual(len(source.parse_funding(result["raw"])["rows"]), 10000)

    def test_funding_remains_bounded_at_four_mib(self):
        result = self.transport("funding", Response(b"x" * (source.MAX_BYTES["funding"] + 1)))
        self.assertEqual(len(result["raw"]), 4 * 1024 * 1024)
        self.assertFalse(result["complete"])
        self.assertEqual(result["failure"], "body_byte_limit")

    def test_cache_headers_and_duplicate_pairs_retained(self):
        headers = Message()
        for key, value in (("Content-Length", "2"), ("Age", "0"), ("Cache-Control", "public"),
                           ("Cache-Control", "max-age=1"), ("ETag", "test"), ("CF-Cache-Status", "HIT")):
            headers[key] = value
        result = self.transport("ticker", Response(b"{}", headers))
        self.assertEqual(result["headers"]["age"], "0")
        self.assertEqual(result["header_pairs"].count(["Cache-Control", "public"]), 1)
        self.assertIn(["Cache-Control", "max-age=1"], result["header_pairs"])

    def test_fixed_public_endpoints_only(self):
        with self.assertRaises(ValueError):
            capture.fetch_public("accounts")
        self.assertEqual(set(capture.ROUTES), {"book", "ticker", "funding"})

    def test_cli_normal_entrypoint_optional_funding_and_failure_exit(self):
        output = io.StringIO()
        with mock.patch.object(capture, "fetch_public", side_effect=self.fetch), redirect_stdout(output):
            code = capture.main(["--output", str(self.output), "--funding"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["sources"], ["book", "ticker", "funding"])
        output = io.StringIO()
        with mock.patch.object(capture, "fetch_public", side_effect=self.fetch), redirect_stdout(output):
            code = capture.main(["--output", str(self.output)])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue())["error"], "FileExistsError")


if __name__ == "__main__":
    unittest.main()
