import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import zipfile
import zlib

from research.weekly_momentum import download as d


def archive(filename, content=b"synthetic-price-data\n", extra=False):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(filename.removesuffix(".zip") + ".csv", content)
        if extra:
            z.writestr("unexpected.txt", b"extra")
    return output.getvalue()


class Response(io.BytesIO):
    status = 200

    def __init__(self, raw, url, headers=None):
        super().__init__(raw)
        self.url = url
        self.headers = {"Content-Length": str(len(raw))} if headers is None else headers

    def geturl(self):
        return self.url


class FakeOpener:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request.full_url, timeout))
        value = self.mapping[request.full_url]
        if isinstance(value, Exception):
            raise value
        return Response(value, request.full_url)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.registration = self.root / "registration.json"
        self.registration.write_bytes(b'{"synthetic":true}\n')
        self.registration_patch = patch.object(d, "REGISTRATION_SHA256", d.sha256(self.registration.read_bytes()))
        self.registration_patch.start()

    def tearDown(self):
        self.registration_patch.stop()
        self.temp.cleanup()

    def mapping(self, months):
        values = {}
        for month in months:
            filename = f"SOLUSDT-1h-{month}.zip"
            raw = archive(filename)
            values[d.BASE_URL + filename] = raw
            values[d.BASE_URL + filename + ".CHECKSUM"] = f"{d.sha256(raw)}  {filename}\n".encode()
        return values

    def test_complete_transport_manifest_preserves_raw_hashes_and_unit_boundary(self):
        months = ("2024-12", "2025-01")
        opener = FakeOpener(self.mapping(months))
        with patch.object(d, "MONTHS", months):
            result = d.download_archives(self.registration, self.root / "run", opener=opener)
        self.assertTrue(result["complete"])
        self.assertEqual(result["actual_requests"], 4)
        self.assertEqual([x["native_timestamp_unit"] for x in result["files"]], ["milliseconds", "microseconds"])
        for record in result["files"]:
            for kind in ("zip", "checksum"):
                path = Path(record[kind + "_path"])
                self.assertEqual(d.sha256(path.read_bytes()), record[kind + "_sha256"])
                self.assertEqual(path.stat().st_mode & 0o777, 0o444)
        self.assertEqual(json.loads((self.root / "run/manifest.json").read_text()), result)

    def test_fixed_month_inventory_has_no_gaps(self):
        self.assertEqual(len(d.MONTHS), 71)
        self.assertEqual(d.MONTHS[0], "2020-12")
        self.assertEqual(d.MONTHS[-1], "2026-10")
        ordinals = [int(x[:4]) * 12 + int(x[5:]) for x in d.MONTHS]
        self.assertTrue(all(b - a == 1 for a, b in zip(ordinals, ordinals[1:])))

    def test_registration_mismatch_precedes_any_network_or_output_mutation(self):
        self.registration.write_bytes(b"changed")
        opener = FakeOpener({})
        with self.assertRaisesRegex(d.DownloadError, "registration_hash_mismatch"):
            d.download_archives(self.registration, self.root / "run", opener=opener)
        self.assertEqual(opener.calls, [])
        self.assertFalse((self.root / "run").exists())

    def test_existing_run_is_not_overwritten_or_resumed(self):
        output = self.root / "run"
        output.mkdir()
        marker = output / "original"
        marker.write_bytes(b"keep")
        opener = FakeOpener({})
        with self.assertRaises(FileExistsError):
            d.download_archives(self.registration, output, opener=opener)
        self.assertEqual(marker.read_bytes(), b"keep")
        self.assertEqual(opener.calls, [])

    def test_missing_archive_preserves_failure_and_no_sample_shortening(self):
        months = ("2024-12", "2025-01")
        mapping = self.mapping(months)
        missing = d.BASE_URL + "SOLUSDT-1h-2025-01.zip"
        mapping[missing] = urllib.error.HTTPError(missing, 404, "missing", {}, None)
        opener = FakeOpener(mapping)
        with patch.object(d, "MONTHS", months):
            result = d.download_archives(self.registration, self.root / "run", opener=opener)
        self.assertFalse(result["complete"])
        self.assertEqual(result["expected_months"], list(months))
        self.assertEqual(len(result["files"]), 1)
        self.assertEqual(result["failure"]["category"], "http_status_404")
        self.assertTrue((self.root / "run/manifest.failed.json").exists())
        self.assertFalse((self.root / "run/manifest.json").exists())
        self.assertEqual(len(opener.calls), 4)

    def test_checksum_mismatch_never_publishes_archive(self):
        months = ("2024-12",)
        mapping = self.mapping(months)
        mapping[d.BASE_URL + "SOLUSDT-1h-2024-12.zip"] += b"changed"
        with patch.object(d, "MONTHS", months):
            result = d.download_archives(self.registration, self.root / "run", opener=FakeOpener(mapping))
        self.assertEqual(result["failure"]["category"], "archive_checksum_mismatch")
        self.assertFalse((self.root / "run/SOLUSDT-1h-2024-12.zip").exists())

    def test_checksum_name_and_extra_lines_are_rejected(self):
        name = "SOLUSDT-1h-2024-12.zip"
        digest = "a" * 64
        self.assertEqual(d.checksum_digest(f"{digest} *{name}\n".encode(), name), digest)
        for tail in ("../" + name, "OTHER.zip", name + "\nextra", name + "\n" + digest + " " + name):
            with self.subTest(tail=tail), self.assertRaises(d.DownloadError):
                d.checksum_digest(f"{digest} {tail}".encode(), name)

    def test_archive_identity_and_extra_members_are_rejected(self):
        name = "SOLUSDT-1h-2024-12.zip"
        for raw in (archive("OTHER.zip"), archive(name, extra=True)):
            with self.assertRaisesRegex(d.DownloadError, "invalid_archive_identity"):
                d.check_archive(raw, name)

    def test_uncompressed_limit_is_enforced_before_large_member_read(self):
        name = "SOLUSDT-1h-2024-12.zip"
        raw = archive(name, content=b"x" * 100)
        with patch.object(d, "MAX_CSV_BYTES", 50), self.assertRaisesRegex(d.DownloadError, "uncompressed_byte_limit"):
            d.check_archive(raw, name)

    def test_corrupt_compressed_payload_is_sanitized(self):
        name = "SOLUSDT-1h-2024-12.zip"
        raw = archive(name)
        with patch.object(zipfile.ZipFile, "open", side_effect=zlib.error("invalid stream")):
            with self.assertRaisesRegex(d.DownloadError, "corrupt_archive"):
                d.check_archive(raw, name)

    def test_response_limits_with_and_without_content_length(self):
        url = d.BASE_URL + "a"
        class Opener:
            def __init__(self, headers): self.headers = headers
            def open(self, request, timeout): return Response(b"12345", url, self.headers)
        for headers in ({}, {"Content-Length": "5"}):
            with self.subTest(headers=headers), self.assertRaisesRegex(d.DownloadError, "response_byte_limit"):
                d.fetch(url, 4, d.Budget(), Opener(headers))

    def test_length_mismatch_and_foreign_response_url_rejected(self):
        url = d.BASE_URL + "a"
        class Opener:
            def __init__(self, target, headers): self.target, self.headers = target, headers
            def open(self, request, timeout): return Response(b"123", self.target, self.headers)
        with self.assertRaisesRegex(d.DownloadError, "response_length_mismatch"):
            d.fetch(url, 10, d.Budget(), Opener(url, {"Content-Length": "5"}))
        with self.assertRaisesRegex(d.DownloadError, "unexpected_response_url"):
            d.fetch(url, 10, d.Budget(), Opener("https://other.invalid/", {}))

    def test_request_time_and_total_byte_budgets(self):
        budget = d.Budget()
        budget.requests = d.MAX_REQUESTS
        with self.assertRaisesRegex(d.DownloadError, "request_limit"):
            d.fetch(d.BASE_URL + "a", 10, budget, FakeOpener({}))
        budget = d.Budget()
        budget.started -= d.MAX_SECONDS + 1
        with self.assertRaisesRegex(d.DownloadError, "elapsed_time_limit"):
            budget.remaining_time()
        with patch.object(d, "MAX_TOTAL_BYTES", 2), self.assertRaisesRegex(d.DownloadError, "total_byte_limit"):
            d.Budget().add_bytes(3)

    def test_redirect_handler_fails_without_requesting_new_destination(self):
        with self.assertRaisesRegex(d.DownloadError, "unexpected_redirect"):
            d.NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.invalid/")


if __name__ == "__main__":
    unittest.main()
