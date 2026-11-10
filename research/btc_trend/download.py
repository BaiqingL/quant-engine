"""Bounded, immutable transport for the preregistered BTC SMA200 study.

Only transport, checksum, member identity and CRC are checked here. No candle
values are interpreted. Every attempted response is preserved, including failed
or truncated bodies; only validated months enter the manifest's ``files`` list.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import signal
import threading
import time
import urllib.error
import urllib.request
import zipfile
import zlib


REGISTRATION_SHA256 = "dc60a76b5599da9ee4a81134a7ecbd3bd1d41d4dbeafdbff53120e3bcfb818fa"
SCHEMA = "btcusdt-sma200-hourly-archives-v1"
BASE_URL = "https://data.binance.vision/data/spot/monthly/klines/BTCUSDT/1h/"
MONTHS = tuple(f"{year:04d}-{month:02d}" for year in range(2018, 2027)
               for month in range(1, 13)
               if "2018-06" <= f"{year:04d}-{month:02d}" <= "2026-10")
MAX_ZIP_BYTES = MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_CHECKSUM_BYTES = 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_REQUESTS = 202
MAX_SECONDS = 600
REQUEST_TIMEOUT_SECONDS = 20


class DownloadError(ValueError):
    """Sanitized failure category, with evidence retained in the manifest."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Expose the original redirect response without following its Location."""

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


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


@contextmanager
def network_deadline(seconds, category):
    """An absolute deadline also interrupts slow continuous response streams.

    This standalone research downloader requires the Unix main thread. Refuse
    an existing process alarm instead of disturbing another caller's deadline.
    The alarm is cleared before response preservation and the final manifest.
    """
    if threading.current_thread() is not threading.main_thread():
        raise DownloadError("deadline_requires_main_thread")
    if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
        raise DownloadError("preexisting_process_alarm")
    prior = signal.getsignal(signal.SIGALRM)

    def expired(signum, frame):
        raise DownloadError(category)

    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prior)


def write_new(path, raw):
    with path.open("xb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    path.chmod(0o444)


def write_json_new(path, value):
    write_new(path, json.dumps(value, indent=2, sort_keys=True,
                               allow_nan=False).encode() + b"\n")


def _source_allowed(url):
    return any(url == BASE_URL + f"BTCUSDT-1h-{month}.zip" + suffix
               for month in MONTHS for suffix in ("", ".CHECKSUM"))


def fetch(url, limit, budget, opener, body_path, requests):
    """One exact GET, preserving a bounded response even on HTTP/stream failure."""
    if not _source_allowed(url):
        raise DownloadError("unexpected_source_url")
    if budget.requests >= MAX_REQUESTS:
        raise DownloadError("request_limit")
    if budget.bytes >= MAX_TOTAL_BYTES:
        raise DownloadError("total_byte_limit")
    remaining = budget.remaining_time()
    metadata = {"method": "GET", "url": url, "started_at_utc": utc_now(),
                "response_received": False, "http_status": None,
                "body_path": str(body_path), "body_complete": False,
                "body_truncated": False, "failure": None}
    chunks = []
    total = 0
    error = None
    response = None
    # Refusal to install a hard deadline happens before a counted GET.
    request_seconds = min(REQUEST_TIMEOUT_SECONDS, remaining)
    deadline_category = ("elapsed_time_limit" if remaining <= REQUEST_TIMEOUT_SECONDS
                         else "request_time_limit")
    with network_deadline(request_seconds, deadline_category):
        budget.requests += 1
        metadata["request_number"] = budget.requests
        requests.append(metadata)
        request = urllib.request.Request(url, method="GET",
                                         headers={"User-Agent": "BTC-SMA200-research/1"})
        try:
            try:
                response = opener.open(request, timeout=request_seconds)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                metadata["response_received"] = True
                metadata["http_status"] = int(response.status)
                metadata["response_url"] = response.geturl()
                if metadata["response_url"] != url:
                    raise DownloadError("unexpected_response_url")
                status = metadata["http_status"]
                status_error = ("unexpected_redirect" if 300 <= status < 400
                                else f"http_status_{status}" if status != 200 else None)
                declared = response.headers.get("Content-Length")
                metadata["declared_content_length"] = declared[:128] if declared is not None else None
                if declared is not None:
                    try:
                        declared = int(declared)
                    except ValueError:
                        declared = None
                        error = "invalid_content_length"
                    if declared is not None and declared < 0:
                        declared = None
                        error = "invalid_content_length"
                if declared is not None and declared > limit:
                    error = "response_byte_limit"
                while True:
                    budget.remaining_time()
                    available = min(limit - total, MAX_TOTAL_BYTES - budget.bytes)
                    if available <= 0:
                        # Known exact Content-Length needs no extra byte. With
                        # unknown length, reject at the bound, never read past it.
                        if declared is not None and total == declared:
                            metadata["body_complete"] = True
                            break
                        metadata["body_truncated"] = True
                        error = error or ("total_byte_limit" if budget.bytes >= MAX_TOTAL_BYTES
                                          else "response_byte_limit")
                        break
                    chunk = response.read1(min(65536, available))
                    if not chunk:
                        metadata["body_complete"] = True
                        break
                    if len(chunk) > available:
                        raise DownloadError("reader_exceeded_bound")
                    chunks.append(chunk)
                    total += len(chunk)
                    budget.bytes += len(chunk)
                if declared is not None and total != declared and metadata["body_complete"]:
                    error = error or "response_length_mismatch"
                error = status_error or error
        except DownloadError as exc:
            error = str(exc)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
            error = "transport_failure"
    # The request/total network alarm is off so failure evidence can be finalized.
    raw = b"".join(chunks)
    metadata.update(body_bytes=len(raw), body_sha256=sha256(raw),
                    completed_at_utc=utc_now(), failure=error)
    if not metadata["body_complete"] and metadata["response_received"]:
        metadata["body_truncated"] = True
    write_new(body_path, raw)
    if error:
        raise DownloadError(error)
    return raw


def checksum_digest(raw, filename):
    try:
        value = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise DownloadError("invalid_checksum_encoding") from exc
    match = re.fullmatch(r"([a-fA-F0-9]{64})[ \t]+\*?" + re.escape(filename) + r"[\r\n]*", value)
    if not match:
        raise DownloadError("invalid_checksum_identity")
    return match.group(1).lower()


def check_archive(raw, filename):
    if len(raw) > MAX_ZIP_BYTES:
        raise DownloadError("response_byte_limit")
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
            with archive.open(entry) as member:
                payload = member.read(MAX_CSV_BYTES + 1)
            if len(payload) != entry.file_size or len(payload) > MAX_CSV_BYTES:
                raise DownloadError("uncompressed_size_mismatch")
            return {"csv_member": expected, "csv_bytes": len(payload),
                    "csv_sha256": sha256(payload)}
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, zlib.error) as exc:
        raise DownloadError("corrupt_archive") from exc


def read_registration(path):
    with path.open("rb") as source:
        raw = source.read(65537)
    if len(raw) > 65536 or sha256(raw) != REGISTRATION_SHA256:
        raise DownloadError("registration_hash_mismatch")
    return raw


def download_archives(registration, output_dir, *, opener=None):
    registration = Path(registration).resolve()
    read_registration(registration)
    output_dir = Path(output_dir).absolute()
    output_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
    budget = Budget()
    # Explicit empty ProxyHandler prevents environment proxy routing.
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    manifest = {
        "schema": SCHEMA, "registration_path": str(registration),
        "registration_sha256": REGISTRATION_SHA256,
        "downloader_sha256": sha256(Path(__file__).read_bytes()),
        "download_started_at_utc": utc_now(), "symbol": "BTCUSDT",
        "market": "spot", "interval": "1h",
        "input_range": {"start_inclusive_utc": "2018-06-01T00:00:00Z",
                        "end_exclusive_utc": "2026-11-01T00:00:00Z",
                        "first_month": "2018-06", "last_month": "2026-10"},
        "expected_months": list(MONTHS), "files": [], "requests": [],
        "limits": {"requests": MAX_REQUESTS, "total_bytes": MAX_TOTAL_BYTES,
                   "zip_bytes_each": MAX_ZIP_BYTES, "csv_bytes_each": MAX_CSV_BYTES,
                   "checksum_bytes_each": MAX_CHECKSUM_BYTES, "elapsed_seconds": MAX_SECONDS,
                   "request_timeout_seconds": REQUEST_TIMEOUT_SECONDS, "redirects": 0,
                   "retries": 0, "alternate_hosts_or_routes": 0},
        "validation_scope": "Transport, exact archive/member identity, official SHA256 and CRC only; no prices, signals or returns parsed. Failed/truncated raw response files are evidence, never validated data.",
    }
    current_month, phase = None, "initialization"
    try:
        for current_month in MONTHS:
            budget.remaining_time()
            filename = f"BTCUSDT-1h-{current_month}.zip"
            zip_url = BASE_URL + filename
            checksum_url = zip_url + ".CHECKSUM"
            checksum_path, zip_path = output_dir / (filename + ".CHECKSUM"), output_dir / filename
            phase = "checksum"
            checksum = fetch(checksum_url, MAX_CHECKSUM_BYTES, budget, opener,
                             checksum_path, manifest["requests"])
            expected_hash = checksum_digest(checksum, filename)
            phase = "archive"
            raw = fetch(zip_url, MAX_ZIP_BYTES, budget, opener, zip_path, manifest["requests"])
            if sha256(raw) != expected_hash:
                raise DownloadError("archive_checksum_mismatch")
            metadata = check_archive(raw, filename)
            budget.remaining_time()
            manifest["files"].append({
                "month": current_month, "zip_path": str(zip_path), "zip_sha256": sha256(raw),
                "zip_bytes": len(raw), "zip_url": zip_url,
                "checksum_path": str(checksum_path), "checksum_sha256": sha256(checksum),
                "checksum_url": checksum_url,
                "native_timestamp_unit": "microseconds" if current_month >= "2025-01" else "milliseconds",
                **metadata,
            })
        manifest.update(status="complete", complete=True)
    except (DownloadError, OSError) as exc:
        manifest.update(status="failed", complete=False,
                        failure={"month": current_month, "phase": phase,
                                 "category": str(exc) if isinstance(exc, DownloadError) else "local_io_failure"})
    manifest.update(downloaded_at=utc_now(), actual_requests=budget.requests,
                    actual_bytes=budget.bytes, elapsed_seconds=time.monotonic() - budget.started)
    write_json_new(output_dir / ("manifest.json" if manifest["complete"] else "manifest.failed.json"), manifest)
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
    print(json.dumps({"status": result["status"], "complete_files": len(result["files"]),
                      "requests": result["actual_requests"], "bytes": result["actual_bytes"],
                      "failure": result.get("failure")}))
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
