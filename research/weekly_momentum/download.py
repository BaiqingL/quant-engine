"""Bounded, immutable download of the fixed SOL spot historical pilot inputs.

This module checks archive transport, checksum and identity only. It does not
parse prices, compute returns or change the preregistered sample on failure.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from datetime import datetime, timezone


REGISTRATION_SHA256 = "310221013f34dd5958cb366ccd5742d7e3d8b0e00e590583a291c9eefe26cef4"
SCHEMA = "solusdt-hourly-archives-v1"
BASE_URL = "https://data.binance.vision/data/spot/monthly/klines/SOLUSDT/1h/"
MONTHS = tuple(
    f"{year:04d}-{month:02d}"
    for year in range(2020, 2027)
    for month in range(1, 13)
    if "2020-12" <= f"{year:04d}-{month:02d}" <= "2026-10"
)
MAX_ZIP_BYTES = 2 * 1024 * 1024
MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_CHECKSUM_BYTES = 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_REQUESTS = 142
MAX_SECONDS = 600
REQUEST_TIMEOUT_SECONDS = 20


class DownloadError(ValueError):
    """Sanitized, stable download failure category."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise DownloadError("unexpected_redirect")


class Budget:
    def __init__(self):
        self.started = time.monotonic()
        self.requests = 0
        self.bytes = 0

    def remaining_time(self):
        remaining = MAX_SECONDS - (time.monotonic() - self.started)
        if remaining <= 0:
            raise DownloadError("elapsed_time_limit")
        return remaining

    def add_bytes(self, count):
        self.bytes += count
        if self.bytes > MAX_TOTAL_BYTES:
            raise DownloadError("total_byte_limit")


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def fetch(url, limit, budget, opener):
    if not url.startswith(BASE_URL):
        raise DownloadError("unexpected_source_url")
    remaining = budget.remaining_time()
    if budget.requests >= MAX_REQUESTS:
        raise DownloadError("request_limit")
    budget.requests += 1
    request = urllib.request.Request(url, headers={"User-Agent": "SOL-weekly-research/1"})
    try:
        response = opener.open(request, timeout=min(REQUEST_TIMEOUT_SECONDS, remaining))
        with response:
            if response.status != 200:
                raise DownloadError(f"http_status_{int(response.status)}")
            if response.geturl() != url:
                raise DownloadError("unexpected_response_url")
            length = response.headers.get("Content-Length")
            if length is not None:
                try:
                    declared = int(length)
                except ValueError as exc:
                    raise DownloadError("invalid_content_length") from exc
                if declared < 0 or declared > limit:
                    raise DownloadError("response_byte_limit")
            chunks = []
            total = 0
            while True:
                budget.remaining_time()
                # read1 returns after one underlying read so a slow but steady
                # stream cannot hide the total deadline inside read(n).
                chunk = response.read1(min(65536, limit + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                budget.add_bytes(len(chunk))
                if total > limit:
                    raise DownloadError("response_byte_limit")
                chunks.append(chunk)
            if length is not None and total != declared:
                raise DownloadError("response_length_mismatch")
            return b"".join(chunks)
    except urllib.error.HTTPError as exc:
        raise DownloadError(f"http_status_{exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise DownloadError("transport_failure") from exc


def checksum_digest(raw, filename):
    try:
        value = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise DownloadError("invalid_checksum_encoding") from exc
    pattern = r"([a-fA-F0-9]{64})[ \t]+\*?" + re.escape(filename) + r"[\r\n]*"
    match = re.fullmatch(pattern, value)
    if not match:
        raise DownloadError("invalid_checksum_identity")
    return match.group(1).lower()


def check_archive(raw, filename):
    expected = filename.removesuffix(".zip") + ".csv"
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) != 1 or entries[0].filename != expected:
                raise DownloadError("invalid_archive_identity")
            entry = entries[0]
            if entry.is_dir() or entry.flag_bits & 1:
                raise DownloadError("unsupported_archive_entry")
            if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise DownloadError("unsupported_archive_compression")
            if entry.file_size <= 0 or entry.file_size > MAX_CSV_BYTES:
                raise DownloadError("uncompressed_byte_limit")
            # Fully reading this bounded member verifies its CRC, without
            # interpreting the historical prices or extracting a filesystem path.
            with archive.open(entry) as member:
                payload = member.read(MAX_CSV_BYTES + 1)
            if len(payload) != entry.file_size or len(payload) > MAX_CSV_BYTES:
                raise DownloadError("uncompressed_size_mismatch")
            return {"csv_member": expected, "csv_bytes": len(payload)}
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, zlib.error) as exc:
        raise DownloadError("corrupt_archive") from exc


def write_new(path, raw):
    with path.open("xb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    path.chmod(0o444)


def write_json_new(path, value):
    write_new(path, json.dumps(value, indent=2, sort_keys=True, allow_nan=False).encode() + b"\n")


def read_registration(path):
    with path.open("rb") as source:
        raw = source.read(65537)
    if len(raw) > 65536 or sha256(raw) != REGISTRATION_SHA256:
        raise DownloadError("registration_hash_mismatch")
    return raw


def download_archives(registration, output_dir, *, opener=None):
    """Fetch the fixed monthly inventory once; preserve an explicit failure manifest."""
    registration = Path(registration).resolve()
    read_registration(registration)
    output_dir = Path(output_dir).absolute()
    # A new directory is an exclusive run reservation. Existing or partial runs
    # cannot be overwritten, merged or silently retried.
    output_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
    budget = Budget()
    opener = opener or urllib.request.build_opener(NoRedirect())
    manifest = {
        "schema": SCHEMA,
        "registration_path": str(registration),
        "registration_sha256": REGISTRATION_SHA256,
        "downloader_sha256": sha256(Path(__file__).read_bytes()),
        "download_started_at_utc": datetime.now(timezone.utc).isoformat(),
        "symbol": "SOLUSDT",
        "market": "spot",
        "interval": "1h",
        "input_range": {
            "start_inclusive_utc": "2020-12-01T00:00:00Z",
            "end_exclusive_utc": "2026-11-01T00:00:00Z",
            "first_month": "2020-12",
            "last_month": "2026-10",
        },
        "expected_months": list(MONTHS),
        "files": [],
        "limits": {
            "requests": MAX_REQUESTS,
            "total_bytes": MAX_TOTAL_BYTES,
            "zip_bytes_each": MAX_ZIP_BYTES,
            "csv_bytes_each": MAX_CSV_BYTES,
            "elapsed_seconds": MAX_SECONDS,
            "request_timeout_seconds": REQUEST_TIMEOUT_SECONDS,
            "retries": 0,
        },
        "validation_scope": "Transport, archive identity, official SHA256 and CRC only; candle values and complete hourly continuity require the separate evaluator.",
    }
    current_month = None
    phase = "initialization"
    try:
        for current_month in MONTHS:
            filename = f"SOLUSDT-1h-{current_month}.zip"
            zip_url = BASE_URL + filename
            checksum_url = zip_url + ".CHECKSUM"
            phase = "checksum"
            checksum = fetch(checksum_url, MAX_CHECKSUM_BYTES, budget, opener)
            expected_hash = checksum_digest(checksum, filename)
            checksum_path = output_dir / (filename + ".CHECKSUM")
            write_new(checksum_path, checksum)
            phase = "archive"
            raw = fetch(zip_url, MAX_ZIP_BYTES, budget, opener)
            if sha256(raw) != expected_hash:
                raise DownloadError("archive_checksum_mismatch")
            metadata = check_archive(raw, filename)
            zip_path = output_dir / filename
            write_new(zip_path, raw)
            manifest["files"].append({
                "month": current_month,
                "zip_path": str(zip_path),
                "zip_sha256": sha256(raw),
                "zip_bytes": len(raw),
                "zip_url": zip_url,
                "checksum_path": str(checksum_path),
                "checksum_sha256": sha256(checksum),
                "checksum_url": checksum_url,
                "native_timestamp_unit": "microseconds" if current_month >= "2025-01" else "milliseconds",
                **metadata,
            })
        manifest["status"] = "complete"
        manifest["complete"] = True
    except (DownloadError, OSError) as exc:
        manifest["status"] = "failed"
        manifest["complete"] = False
        manifest["failure"] = {
            "month": current_month,
            "phase": phase,
            "category": str(exc) if isinstance(exc, DownloadError) else "local_io_failure",
        }
    manifest["downloaded_at"] = datetime.now(timezone.utc).isoformat()
    manifest["actual_requests"] = budget.requests
    manifest["actual_bytes"] = budget.bytes
    manifest["elapsed_seconds"] = time.monotonic() - budget.started
    name = "manifest.json" if manifest["complete"] else "manifest.failed.json"
    write_json_new(output_dir / name, manifest)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registration", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = download_archives(args.registration, args.output_dir)
    except (DownloadError, OSError) as exc:
        print(json.dumps({"status": "failed", "category": str(exc) if isinstance(exc, DownloadError) else "local_io_failure"}))
        return 1
    print(json.dumps({"status": result["status"], "complete_files": len(result["files"]), "requests": result["actual_requests"], "bytes": result["actual_bytes"], "failure": result.get("failure")}))
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
