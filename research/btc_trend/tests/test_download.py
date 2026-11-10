"""Synthetic transport fixtures only: no network and no actual BTC prices."""

import io
import json
from pathlib import Path
import signal
import tempfile
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import zipfile

from research.btc_trend import download as d


def archive(filename, content=b"synthetic transport payload, not candles\n", extra=False,
            compression=zipfile.ZIP_DEFLATED):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression) as z:
        z.writestr(filename.removesuffix(".zip") + ".csv", content)
        if extra:
            z.writestr("extra.csv", b"extra")
    return output.getvalue()


class Response(io.BytesIO):
    def __init__(self, raw, url, headers=None, status=200):
        super().__init__(raw)
        self.url, self.status = url, status
        self.headers = {"Content-Length": str(len(raw))} if headers is None else headers

    def geturl(self):
        return self.url


class FakeOpener:
    def __init__(self, mapping):
        self.mapping, self.calls = mapping, []

    def open(self, request, timeout):
        self.calls.append((request.full_url, timeout, request.get_method()))
        value = self.mapping[request.full_url]
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, Response) else Response(value, request.full_url)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.registration = self.root / "registration.json"
        self.registration.write_bytes(b'{"synthetic":true}\n')
        self.pin = patch.object(d, "REGISTRATION_SHA256", d.sha256(self.registration.read_bytes()))
        self.pin.start()
        self.month = "2024-12"
        self.name = f"BTCUSDT-1h-{self.month}.zip"
        self.url = d.BASE_URL + self.name

    def tearDown(self):
        self.pin.stop()
        self.temp.cleanup()

    def mapping(self, months):
        result = {}
        for month in months:
            filename = f"BTCUSDT-1h-{month}.zip"
            raw = archive(filename)
            result[d.BASE_URL + filename] = raw
            result[d.BASE_URL + filename + ".CHECKSUM"] = f"{d.sha256(raw)}  {filename}\n".encode()
        return result

    def run_download(self, mapping, months=None):
        opener = FakeOpener(mapping)
        with patch.object(d, "MONTHS", tuple(months or [self.month])):
            result = d.download_archives(self.registration, self.root / "run", opener=opener)
        return result, opener

    def fetch(self, response, limit=100, budget=None, url=None):
        target = url or self.url
        opener = FakeOpener({target: response})
        requests = []
        path = self.root / "response.body"
        try:
            value = d.fetch(target, limit, budget or d.Budget(), opener, path, requests)
        except d.DownloadError as exc:
            return str(exc), path, requests, opener
        return value, path, requests, opener

    def test_fixed_inventory_and_registration_transport_limits(self):
        self.assertEqual(len(d.MONTHS), 101)
        self.assertEqual((d.MONTHS[0], d.MONTHS[-1]), ("2018-06", "2026-10"))
        ordinals = [int(x[:4]) * 12 + int(x[5:]) for x in d.MONTHS]
        self.assertTrue(all(b - a == 1 for a, b in zip(ordinals, ordinals[1:])))
        self.assertEqual(d.MAX_REQUESTS, 202)
        self.assertEqual(d.MAX_TOTAL_BYTES, 32 * 1024 * 1024)
        self.assertEqual((d.MAX_ZIP_BYTES, d.MAX_CSV_BYTES), (2097152, 2097152))
        self.assertEqual((d.MAX_CHECKSUM_BYTES, d.MAX_SECONDS, d.REQUEST_TIMEOUT_SECONDS), (1024, 600, 20))

    def test_all_101_months_use_exactly_202_gets(self):
        result, opener = self.run_download(self.mapping(d.MONTHS), d.MONTHS)
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["files"]), 101)
        self.assertEqual(result["actual_requests"], 202)
        self.assertEqual(len(opener.calls), 202)
        self.assertTrue(all(method == "GET" and 0 < timeout <= 20 for _, timeout, method in opener.calls))

    def test_manifest_preserves_raw_hashes_crc_identity_and_unit_boundary(self):
        months = ("2024-12", "2025-01")
        result, opener = self.run_download(self.mapping(months), months)
        self.assertTrue(result["complete"])
        self.assertEqual(result["schema"], "btcusdt-sma200-hourly-archives-v1")
        self.assertEqual([r["native_timestamp_unit"] for r in result["files"]], ["milliseconds", "microseconds"])
        self.assertEqual(result["actual_requests"], 4)
        self.assertEqual(result["actual_bytes"], sum(r["body_bytes"] for r in result["requests"]))
        for r in result["files"]:
            for kind in ("zip", "checksum"):
                p = Path(r[kind + "_path"])
                self.assertEqual(d.sha256(p.read_bytes()), r[kind + "_sha256"])
                self.assertEqual(p.stat().st_mode & 0o777, 0o444)
            self.assertEqual(r["csv_sha256"], d.sha256(b"synthetic transport payload, not candles\n"))
        for r in result["requests"]:
            self.assertEqual(r["http_status"], 200)
            self.assertTrue(r["body_complete"])
            self.assertFalse(r["body_truncated"])
            self.assertIsNone(r["failure"])
        self.assertEqual(json.loads((self.root / "run/manifest.json").read_text()), result)

    def test_registration_mismatch_before_output_or_requests(self):
        self.registration.write_bytes(b"changed")
        opener = FakeOpener({})
        with self.assertRaisesRegex(d.DownloadError, "registration_hash_mismatch"):
            d.download_archives(self.registration, self.root / "run", opener=opener)
        self.assertFalse((self.root / "run").exists())
        self.assertEqual(opener.calls, [])

    def test_existing_or_partial_run_cannot_resume_or_overwrite(self):
        out = self.root / "run"
        out.mkdir()
        (out / "original").write_bytes(b"preserve")
        opener = FakeOpener({})
        with self.assertRaises(FileExistsError):
            d.download_archives(self.registration, out, opener=opener)
        self.assertEqual(opener.calls, [])
        self.assertEqual((out / "original").read_bytes(), b"preserve")

    def test_http451_preserved_and_stops_without_retry_or_archive_fetch(self):
        target = self.url + ".CHECKSUM"
        raw = b'{"restricted":true}'
        error = urllib.error.HTTPError(target, 451, "restricted", {"Content-Length": str(len(raw))}, io.BytesIO(raw))
        result, opener = self.run_download({target: error})
        self.assertEqual(result["failure"]["category"], "http_status_451")
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(result["files"], [])
        r = result["requests"][0]
        self.assertEqual(r["http_status"], 451)
        self.assertEqual(Path(r["body_path"]).read_bytes(), raw)
        self.assertEqual(r["body_sha256"], d.sha256(raw))
        self.assertTrue((self.root / "run/manifest.failed.json").exists())
        self.assertFalse((self.root / "run/manifest.json").exists())

    def test_later_failure_preserves_complete_inventory_and_prefix_evidence(self):
        months = ("2024-12", "2025-01")
        mapping = self.mapping(months)
        target = d.BASE_URL + "BTCUSDT-1h-2025-01.zip"
        mapping[target] = urllib.error.HTTPError(target, 404, "missing", {}, io.BytesIO(b"absent"))
        result, opener = self.run_download(mapping, months)
        self.assertFalse(result["complete"])
        self.assertEqual(result["expected_months"], list(months))
        self.assertEqual(len(result["files"]), 1)
        self.assertEqual(len(opener.calls), 4)
        self.assertEqual(result["failure"], {"month": "2025-01", "phase": "archive", "category": "http_status_404"})

    def test_redirect_body_preserved_but_destination_never_requested(self):
        req = urllib.request.Request(self.url)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            d.NoRedirect().http_error_302(req, io.BytesIO(b"moved"), 302, "moved", {"Location": "https://other.invalid/"})
        value, path, records, opener = self.fetch(caught.exception)
        self.assertEqual(value, "unexpected_redirect")
        self.assertEqual(path.read_bytes(), b"moved")
        self.assertEqual(records[0]["http_status"], 302)
        self.assertEqual([c[0] for c in opener.calls], [self.url])

    def test_default_opener_disables_environment_proxies(self):
        fake = FakeOpener(self.mapping([self.month]))
        with patch.object(d, "MONTHS", (self.month,)), patch.object(d.urllib.request, "build_opener", return_value=fake) as build:
            result = d.download_archives(self.registration, self.root / "run")
        self.assertTrue(result["complete"])
        handlers = build.call_args.args
        self.assertIsInstance(handlers[0], urllib.request.ProxyHandler)
        self.assertEqual(handlers[0].proxies, {})
        self.assertIsInstance(handlers[1], d.NoRedirect)

    def test_foreign_query_or_unregistered_month_urls_rejected_without_get(self):
        for url in (self.url + "?x=1", self.url.replace("BTCUSDT", "SOLUSDT"), self.url.replace("2024-12", "2018-05"), "https://other.invalid/" + self.name):
            with self.subTest(url=url):
                value, path, records, opener = self.fetch(b"", url=url)
                self.assertEqual(value, "unexpected_source_url")
                self.assertEqual(opener.calls, [])
                self.assertFalse(path.exists())

    def test_checksum_failure_retains_raw_zip_but_never_marks_month_valid(self):
        mapping = self.mapping([self.month])
        mapping[self.url] += b"tampered"
        result, _ = self.run_download(mapping)
        self.assertEqual(result["failure"]["category"], "archive_checksum_mismatch")
        self.assertEqual(result["files"], [])
        self.assertEqual((self.root / "run" / self.name).read_bytes(), mapping[self.url])

    def test_checksum_identity_extra_lines_and_encoding_fail_closed(self):
        digest = "a" * 64
        self.assertEqual(d.checksum_digest(f"{digest} *{self.name}\n".encode(), self.name), digest)
        for raw in (f"{digest} ../{self.name}".encode(), f"{digest} OTHER.zip".encode(), f"{digest} {self.name}\nextra".encode(), b"\xff"):
            with self.subTest(raw=raw), self.assertRaises(d.DownloadError):
                d.checksum_digest(raw, self.name)

    def test_archive_identity_members_compression_and_inflation_bounds(self):
        for raw in (archive("OTHER.zip"), archive(self.name, extra=True)):
            with self.assertRaisesRegex(d.DownloadError, "invalid_archive_identity"):
                d.check_archive(raw, self.name)
        with self.assertRaisesRegex(d.DownloadError, "unsupported_archive_compression"):
            d.check_archive(archive(self.name, compression=zipfile.ZIP_BZIP2), self.name)
        raw = archive(self.name, b"x" * 100)
        with patch.object(d, "MAX_CSV_BYTES", 50), self.assertRaisesRegex(d.DownloadError, "uncompressed_byte_limit"):
            d.check_archive(raw, self.name)

    def test_corrupt_member_crc_is_rejected(self):
        content = b"distinct payload for crc"
        raw = archive(self.name, content, compression=zipfile.ZIP_STORED)
        raw = raw.replace(content, b"X" + content[1:], 1)
        with self.assertRaisesRegex(d.DownloadError, "corrupt_archive"):
            d.check_archive(raw, self.name)

    def test_response_body_limits_preserve_prefix_without_overreading(self):
        for headers in ({}, {"Content-Length": "5"}):
            with self.subTest(headers=headers):
                value, path, records, _ = self.fetch(Response(b"12345", self.url, headers), limit=4)
                self.assertEqual(value, "response_byte_limit")
                self.assertEqual(path.read_bytes(), b"1234")
                self.assertTrue(records[0]["body_truncated"])
                self.assertEqual(records[0]["body_bytes"], 4)
                path.unlink()

    def test_exact_known_limit_succeeds_unknown_length_at_limit_rejects(self):
        value, path, _, _ = self.fetch(Response(b"1234", self.url), limit=4)
        self.assertEqual(value, b"1234")
        path.unlink()
        value, _, _, _ = self.fetch(Response(b"1234", self.url, {}), limit=4)
        self.assertEqual(value, "response_byte_limit")

    def test_bad_lengths_and_response_url_are_preserved_as_failures(self):
        for response, expected in ((Response(b"123", self.url, {"Content-Length": "5"}), "response_length_mismatch"), (Response(b"123", self.url, {"Content-Length": "bad"}), "invalid_content_length"), (Response(b"123", "https://other.invalid/"), "unexpected_response_url")):
            value, path, records, _ = self.fetch(response)
            self.assertEqual(value, expected)
            self.assertEqual(records[0]["failure"], expected)
            path.unlink()

    def test_total_bytes_request_and_elapsed_budgets(self):
        budget = d.Budget()
        with patch.object(d, "MAX_TOTAL_BYTES", 3):
            value, path, _, _ = self.fetch(Response(b"12345", self.url), budget=budget)
        self.assertEqual(value, "total_byte_limit")
        self.assertEqual(budget.bytes, 3)
        self.assertEqual(path.read_bytes(), b"123")
        path.unlink()
        budget = d.Budget()
        budget.requests = d.MAX_REQUESTS
        self.assertEqual(self.fetch(b"", budget=budget)[0], "request_limit")
        budget = d.Budget()
        budget.started -= d.MAX_SECONDS + 1
        self.assertEqual(self.fetch(b"", budget=budget)[0], "elapsed_time_limit")

    def test_partial_transport_failure_preserves_received_prefix(self):
        class Broken(Response):
            calls = 0
            def read1(self, n):
                self.calls += 1
                if self.calls == 1:
                    return b"abc"
                raise TimeoutError("synthetic")
        value, path, records, _ = self.fetch(Broken(b"", self.url, {}))
        self.assertEqual(value, "transport_failure")
        self.assertEqual(path.read_bytes(), b"abc")
        self.assertEqual(records[0]["body_bytes"], 3)
        self.assertTrue(records[0]["body_truncated"])

    def test_absolute_deadline_interrupts_a_slow_stream_and_restores_alarm(self):
        class Slow(Response):
            calls = 0
            def read1(self, n):
                self.calls += 1
                if self.calls == 1:
                    return b"abc"
                time.sleep(.5)
                return b"more"
        previous = signal.getsignal(signal.SIGALRM)
        with patch.object(d, "MAX_SECONDS", .03):
            value, path, records, _ = self.fetch(Slow(b"", self.url, {}))
        self.assertEqual(value, "elapsed_time_limit")
        self.assertEqual(path.read_bytes(), b"abc")
        self.assertTrue(records[0]["body_truncated"])
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0., 0.))
        self.assertEqual(signal.getsignal(signal.SIGALRM), previous)

    def test_request_wall_deadline_stops_continuous_stream_before_total_budget(self):
        class Continuous(Response):
            def read1(self, n):
                time.sleep(.005)
                return b"x"
        budget = d.Budget()
        with patch.object(d, "REQUEST_TIMEOUT_SECONDS", .03):
            value, path, records, opener = self.fetch(Continuous(b"", self.url, {}), budget=budget)
        self.assertEqual(value, "request_time_limit")
        self.assertGreater(len(path.read_bytes()), 0)
        self.assertLess(time.monotonic() - budget.started, 1)
        self.assertGreater(budget.remaining_time(), d.MAX_SECONDS - 1)
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(records[0]["failure"], "request_time_limit")
        self.assertTrue(records[0]["body_truncated"])
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0., 0.))


if __name__ == "__main__":
    unittest.main()
