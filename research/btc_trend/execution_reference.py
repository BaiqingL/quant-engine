"""One pinned minute OPEN corroboration; never supplies an hourly price mark."""
from __future__ import annotations

import csv
from decimal import Decimal
import io
import json
import re
import zipfile

from research.btc_trend import backtest as b

AMENDMENT_SHA256 = "bee0f7bd25a88335956568e7988aae03172bec466b56fcbc7a6a42866a1b83de"
TARGET = 1628816400
MINUTE = 60
DAY_START = TARGET - b.HOUR
MEMBER = "BTCUSDT-1m-2021-08-13.csv"
ZIP_NAME = MEMBER[:-4] + ".zip"
ZIP_URL = "https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1m/" + ZIP_NAME
MINUTE_READER_SHA256 = "8d8981e8b903bf95f0a881e1c5818a071258c1a05c2a8d61bdf86a8e03e42691"
TRANSPORT_SHA256 = "0e4f564e68c95008cd376ab7a9f6e074b14bc0862789c05d3a0cc394c9733e65"


def row_hash(row):
    return b.sha(json.dumps(row, separators=(",", ":")).encode())


def archive_content(raw, expected_member):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) != 1 or entries[0].filename != expected_member:
            raise ValueError("execution_reference_archive_identity")
        entry = entries[0]
        if (entry.is_dir() or entry.flag_bits & 1 or not 0 < entry.file_size <= b.MAX_BYTES
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise ValueError("execution_reference_archive_bounds")
        with archive.open(entry) as source:
            content = source.read(b.MAX_BYTES + 1)
        if len(content) != entry.file_size or len(content) > b.MAX_BYTES:
            raise ValueError("execution_reference_inflation")
    return content


def price_fields(row):
    if len(row) != 12:
        raise ValueError("invalid_column_count")
    op, high, low, close = (b.number(v, positive=True) for v in row[1:5])
    if not low <= min(op, close) <= max(op, close) <= high:
        raise ValueError("incoherent_ohlc")
    volume, quote, taker, taker_quote = (b.number(row[i]) for i in (5, 7, 9, 10))
    return dict(open=op, volume=volume, trades=b.integer(row[8]))


def validate_minute_archive(raw, original_row):
    """Pure schema/identity/equality check, also exercised with fabricated rows."""
    if (len(original_row) != 12 or b.integer(original_row[0]) != TARGET * 1000
            or b.integer(original_row[6]) != 1628819999000):
        raise ValueError("original_quarantined_row_identity")
    original = price_fields(original_row)
    if original["volume"] <= 0 or original["trades"] <= 0:
        raise ValueError("original_execution_activity_missing")
    content = archive_content(raw, MEMBER)
    previous, seen, defects, target = DAY_START - MINUTE, set(), [], None
    target_row_number = None
    for row_number, row in enumerate(csv.reader(io.StringIO(content.decode("utf-8"))), 1):
        try:
            native = b.integer(row[0])
        except (IndexError, ValueError):
            raise ValueError("ambiguous_minute_identity") from None
        if native % (1000 * MINUTE):
            raise ValueError("noncanonical_minute_identity_or_unit")
        at = native // 1000
        if not DAY_START <= at < DAY_START + b.DAY or at <= previous:
            raise ValueError("duplicate_reordered_out_of_range_minute")
        previous = at
        seen.add(at)
        try:
            parsed = price_fields(row)
            if b.integer(row[6]) != (at + MINUTE) * 1000 - 1:
                raise ValueError("noncanonical_minute_close")
            if at == TARGET:
                if parsed["volume"] <= 0 or parsed["trades"] <= 0:
                    raise ValueError("minute_execution_activity_missing")
                if parsed["open"] != original["open"]:
                    raise ValueError("minute_open_mismatch")
                target, target_row_number = parsed, row_number
        except ValueError as error:
            if at == TARGET:
                raise
            defects.append(dict(row_number=row_number, minute_open_epoch=at, reason=str(error)))
    if target is None:
        raise ValueError("required_minute_absent")
    # Only OPEN and activity enter the execution channel. No minute valuation
    # price is returned, even if other minute fields are perfectly canonical.
    return {TARGET: dict(open=target["open"], volume=target["volume"], trades=target["trades"],
                         amendment_sha256=AMENDMENT_SHA256)}, dict(
        verified=True, target_hour_epoch=TARGET, target_minute_row_number=target_row_number,
        target_minute_open_ms=TARGET * 1000, target_minute_close_ms=(TARGET + MINUTE) * 1000 - 1,
        exact_open_equality=True, csv_sha256=b.sha(content), csv_bytes=len(content),
        original_row_sha256=row_hash(original_row), minute_row_count=len(seen),
        missing_minute_epochs=sorted(set(range(DAY_START, DAY_START + b.DAY, MINUTE)) - seen),
        non_target_row_defects=defects, hourly_mark_repaired=False)


def validate_lookup(bars, references):
    """Reject any broader override, even in a pure ledger invocation."""
    if references is None or references == {}:
        return {}
    if set(references) != {TARGET} or TARGET in bars:
        raise ValueError("execution_override_must_preserve_single_quarantined_hour")
    row = references[TARGET]
    if (set(row) != {"open", "volume", "trades", "amendment_sha256"}
            or row["amendment_sha256"] != AMENDMENT_SHA256
            or not isinstance(row["open"], Decimal) or not row["open"].is_finite() or row["open"] <= 0
            or not isinstance(row["volume"], Decimal) or not row["volume"].is_finite() or row["volume"] <= 0
            or type(row["trades"]) is not int or row["trades"] <= 0):
        raise ValueError("invalid_execution_only_reference")
    return references


def load_reference(amendment_path, minute_manifest_path, monthly_manifest_path, bars, provenance):
    """Verify all pinned artifacts before allowing a single execution override."""
    amendment_raw = b.read_regular(amendment_path, 65536)
    if b.sha(amendment_raw) != AMENDMENT_SHA256:
        raise ValueError("execution_amendment_hash_mismatch")
    amendment = b.strict_json(amendment_raw)
    monthly_raw = b.read_regular(monthly_manifest_path, 2 * 1024 * 1024)
    parent_hash = b.sha(monthly_raw)
    if (parent_hash != amendment["original_monthly_manifest_sha256"]
            or provenance["manifest_sha256"] != parent_hash
            or provenance["registration_sha256"] != amendment["original_registration_sha256"]):
        raise ValueError("execution_reference_parent_mismatch")
    retained = {}
    for key in ("original_coverage", "failed_daily_recovery"):
        raw = b.read_regular(amendment[key + "_path"], 2 * 1024 * 1024)
        if b.sha(raw) != amendment[key + "_sha256"]:
            raise ValueError("execution_reference_failed_evidence_mismatch")
        retained[key] = b.strict_json(raw)
    original_provenance = retained["original_coverage"]["provenance"]
    for key in ("source_missing_hour_epochs", "quarantined_rows"):
        if original_provenance[key] != provenance[key]:
            raise ValueError("execution_reference_changed_hourly_gap_inventory")
    original_coverage = retained["original_coverage"]["coverage"]
    if original_coverage["passed"] is not False or TARGET in bars:
        raise ValueError("execution_reference_original_failure_not_preserved")
    target_quarantine = [r for r in provenance["quarantined_rows"] if r["hour_open_epoch"] == TARGET]
    if len(target_quarantine) != 1 or target_quarantine[0]["reason"] != "noncanonical_close_clock":
        raise ValueError("execution_reference_target_quarantine_mismatch")
    manifest = b.strict_json(monthly_raw)
    monthly_files = [r for r in manifest["files"] if r["month"] == "2021-08"]
    if len(monthly_files) != 1:
        raise ValueError("execution_reference_month_identity")
    target_spec = amendment["target"]
    monthly_zip = b.read_regular(monthly_files[0]["zip_path"], b.MAX_BYTES)
    if b.sha(monthly_zip) != target_spec["monthly_archive_sha256"]:
        raise ValueError("execution_reference_month_hash")
    monthly_csv = archive_content(monthly_zip, "BTCUSDT-1h-2021-08.csv")
    if b.sha(monthly_csv) != target_spec["monthly_csv_sha256"]:
        raise ValueError("execution_reference_month_csv_hash")
    original_rows = [r for r in csv.reader(io.StringIO(monthly_csv.decode("utf-8")))
                     if r and r[0] == str(TARGET * 1000)]
    if len(original_rows) != 1 or row_hash(original_rows[0]) != target_spec["original_row_sha256"]:
        raise ValueError("execution_reference_original_row_hash")

    minute_raw = b.read_regular(minute_manifest_path, 65536)
    minute = b.strict_json(minute_raw)
    if (minute.get("schema") != "btc-minute-reference-fetch-v1"
            or minute.get("plan_sha256") != AMENDMENT_SHA256
            or minute.get("reader_sha256") != MINUTE_READER_SHA256
            or minute.get("transport_sha256") != TRANSPORT_SHA256
            or minute.get("complete") is not True or minute.get("failure") is not None):
        raise ValueError("incomplete_or_mismatched_minute_manifest")
    elapsed = minute.get("elapsed_seconds")
    if type(elapsed) not in (int, float) or not 0 <= elapsed <= 60:
        raise ValueError("minute_transport_elapsed_limit")
    requests = minute.get("requests")
    urls = [ZIP_URL + ".CHECKSUM", ZIP_URL]
    if not isinstance(requests, list) or len(requests) != 2 or [r.get("url") for r in requests] != urls:
        raise ValueError("minute_request_inventory_mismatch")
    payloads = []
    for request, maximum in zip(requests, (1024, b.MAX_BYTES)):
        if (request.get("status") != 200 or request.get("body_complete") is not True
                or request.get("failure") is not None):
            raise ValueError("unsuccessful_minute_request")
        payload = b.read_regular(request["path"], maximum)
        if b.sha(payload) != request["sha256"] or len(payload) != request["bytes"]:
            raise ValueError("minute_response_hash_mismatch")
        payloads.append(payload)
    if minute.get("actual_bytes") != sum(map(len, payloads)) or sum(map(len, payloads)) > 2098176:
        raise ValueError("minute_byte_accounting_mismatch")
    checksum, zipped = payloads
    match = re.fullmatch(r"([a-fA-F0-9]{64})[ \t]+\*?" + re.escape(ZIP_NAME) + r"[\r\n]*", checksum.decode("ascii"))
    if not match or match[1].lower() != b.sha(zipped):
        raise ValueError("minute_official_checksum_mismatch")
    references, audit = validate_minute_archive(zipped, original_rows[0])
    if minute.get("archive") != {"csv_member": MEMBER, "csv_bytes": audit["csv_bytes"], "csv_sha256": audit["csv_sha256"]}:
        raise ValueError("minute_csv_metadata_mismatch")
    validate_lookup(bars, references)
    audit.update(amendment_sha256=AMENDMENT_SHA256, minute_manifest_sha256=b.sha(minute_raw),
                 original_monthly_manifest_sha256=parent_hash,
                 original_registration_sha256=amendment["original_registration_sha256"],
                 original_coverage_sha256=amendment["original_coverage_sha256"],
                 failed_daily_recovery_sha256=amendment["failed_daily_recovery_sha256"],
                 monthly_archive_sha256=b.sha(monthly_zip), monthly_csv_sha256=b.sha(monthly_csv),
                 minute_archive_sha256=b.sha(zipped), minute_checksum_sha256=b.sha(checksum),
                 minute_reader_sha256=minute.get("reader_sha256"), transport_sha256=minute.get("transport_sha256"),
                 original_v2_mandatory_coverage_passed=False,
                 interpretation="Canonical minute OPEN corroborates the same scheduled price proxy only. The original hour remains quarantined for marks; no fill or trade ID is established.")
    return references, audit
