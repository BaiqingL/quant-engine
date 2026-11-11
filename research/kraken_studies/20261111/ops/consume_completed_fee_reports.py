"""Publish frozen fee accounting for completed checkpoint forward reports."""
from __future__ import annotations

import argparse
import ctypes
from datetime import date, datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from research.kraken_fee_replay import replay as fee


FEE_FREEZE_SHA256 = "2d44e155bd4560c865a68214edc77e6eed4bcc14c3720df8b63b00e44df793cb"
SECOND = 1_000_000_000
HASH = re.compile(r"[0-9a-f]{64}\Z")
LOCK_NAME = ".completed-fee-reports.lock"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def schedules():
    result = {"day30": "2026-12-11T02:00:00Z", "final": "2027-02-09T00:00:00Z"}
    day = date(2026, 11, 12)
    while day < date(2027, 2, 8):
        if day != date(2026, 12, 11):
            result["daily-" + day.isoformat()] = day.isoformat() + "T02:00:00Z"
        day += timedelta(days=1)
    return result


SCHEDULES = schedules()


def scheduled_ns(label):
    delta = datetime.fromisoformat(SCHEDULES[label].replace("Z", "+00:00")) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * SECOND


def timestamp(value):
    require(type(value) is int and value >= 0, "invalid_timestamp")
    return value


def sha256_value(value):
    require(isinstance(value, str) and HASH.fullmatch(value) is not None, "invalid_sha256")
    return value


def serialized(value):
    return (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def sync_directory(directory):
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def publish(path, raw):
    """Make a complete immutable file visible without replacing any destination."""
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    descriptor, temporary_name = tempfile.mkstemp(prefix=".fee-publication-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            require(handle.write(raw) == len(raw), "short_publication_write")
            handle.flush()
            os.fchmod(handle.fileno(), 0o444)
            os.fsync(handle.fileno())
        # Linux RENAME_NOREPLACE keeps complete conflicting files intact.
        result = rename(-100, os.fsencode(temporary), -100, os.fsencode(path), 1)
        if result != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(path))
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def verify_fee_freeze(path):
    raw = fee.read_file(path, 1024 * 1024, FEE_FREEZE_SHA256)
    frozen = fee.parse(raw)
    require(frozen["source_sha256"] == fee.source_hashes(), "fee_source_changed")
    fee.registration()


def admit(directory, label):
    receipt_path = directory / (label + "-receipt.json")
    raw = fee.read_file(receipt_path, 1024 * 1024)
    receipt = fee.parse(raw)
    require(isinstance(receipt, dict) and receipt.get("checkpoint") == label, "checkpoint_label")
    require(receipt.get("scheduled_as_of") == SCHEDULES[label], "checkpoint_schedule")
    code = receipt.get("forward_report_exit_code")
    require(type(code) is int and code == 0, "forward_report_unsuccessful")
    as_of = scheduled_ns(label)
    finished = timestamp(receipt.get("finished_at_ns"))
    require(as_of <= finished <= time.time_ns(), "checkpoint_completion_clock")
    require(receipt.get("registration_sha256") == fee.COLLECTOR_SHA256, "collector_registration")
    source_hash = sha256_value(receipt.get("forward_report_sha256"))
    amendment_hash = sha256_value(receipt.get("source_amendment_sha256"))
    report_path = directory / (label + "-forward-report.json")
    source = fee.parse(fee.read_file(report_path, 16 * 1024 * 1024, source_hash))
    require(isinstance(source, dict), "forward_report_object")
    require(source.get("as_of_ns") == as_of, "forward_as_of")
    require(as_of <= timestamp(source.get("computed_at_ns")) <= finished, "forward_completion_clock")
    require(source.get("collector_registration_sha256") == receipt["registration_sha256"]
            and source.get("collector_source_amendment_sha256") == amendment_hash,
            "checkpoint_source_binding")
    return receipt, fee.digest(raw), report_path, source_hash


def operational_outcomes(receipt):
    names = {"report_exit_code", "report_sha256", "forward_report_exit_code", "clean_planned_stop",
             "restart_requested", "post_worker_state", "restart_blocked_by_changed_worker_state"}
    return {key: value for key, value in receipt.items() if key in names or key.endswith("_error_type")}


def process(directory, label, freeze_path):
    checkpoint, checkpoint_hash, source_path, source_hash = admit(directory, label)
    report_path = directory / (label + "-fee-report.json")
    receipt_path = directory / (label + "-fee-receipt.json")
    require(not receipt_path.exists() or report_path.exists(), "fee_receipt_without_report")
    expected = fee.evaluate(source_path, source_hash, freeze_path)
    require(checkpoint["finished_at_ns"] <= timestamp(expected.get("computed_at_ns")) <= time.time_ns(),
            "fee_computation_clock")
    require(expected["as_of_ns"] == scheduled_ns(label), "fee_as_of_changed")
    had_report = report_path.exists()
    if had_report:
        report_raw = fee.read_file(report_path, 32 * 1024 * 1024)
        existing = fee.parse(report_raw)
        require(isinstance(existing, dict), "invalid_existing_fee_report")
        computed = timestamp(existing.get("computed_at_ns"))
        require(checkpoint["finished_at_ns"] <= computed <= expected["computed_at_ns"], "existing_fee_clock")
        # The frozen evaluator changes only this processing-time field on rerun.
        expected["computed_at_ns"] = computed
        require(serialized(existing) == serialized(expected), "existing_fee_report_conflict")
    else:
        report_raw = serialized(expected)
        publish(report_path, report_raw)
    output_hash = fee.digest(report_raw)
    receipt = {
        "schema": "kraken-completed-fee-report-receipt-v1", "status": "completed",
        "checkpoint": label, "scheduled_as_of": SCHEDULES[label], "as_of_ns": expected["as_of_ns"],
        "checkpoint_receipt_sha256": checkpoint_hash, "forward_report_sha256": source_hash,
        "fee_report_sha256": output_hash, "fee_source_freeze_sha256": FEE_FREEZE_SHA256,
        "consumer_source_sha256": fee.digest(fee.read_file(Path(__file__).absolute(), 1024 * 1024)),
        "source_admission": expected["source_admission"], "live_orders": False,
        "checkpoint_operational_outcomes": operational_outcomes(checkpoint),
        "completed_at_ns": time.time_ns(),
    }
    require(receipt["completed_at_ns"] >= expected["computed_at_ns"], "fee_receipt_clock")
    if receipt_path.exists():
        existing_receipt = fee.parse(fee.read_file(receipt_path, 2 * 1024 * 1024))
        require(isinstance(existing_receipt, dict), "invalid_existing_fee_receipt")
        completed = timestamp(existing_receipt.get("completed_at_ns"))
        require(expected["computed_at_ns"] <= completed <= receipt["completed_at_ns"], "existing_fee_receipt_clock")
        receipt["completed_at_ns"] = completed
        receipt["consumer_source_sha256"] = sha256_value(existing_receipt.get("consumer_source_sha256"))
        require(serialized(existing_receipt) == serialized(receipt), "existing_fee_receipt_conflict")
        disposition = "already_complete"
    else:
        publish(receipt_path, serialized(receipt))
        disposition = "recovered_receipt" if had_report else "created"
    sync_directory(directory)
    return {"checkpoint": label, "disposition": disposition, "fee_report_sha256": output_hash,
            "fee_report_path": str(report_path), "fee_receipt_path": str(receipt_path)}


def scan(reports_dir, fee_freeze):
    directory = Path(reports_dir).absolute()
    require(directory.resolve() == directory and directory.is_dir(), "reports_directory")
    freeze_path = Path(fee_freeze).absolute()
    verify_fee_freeze(freeze_path)
    lock_path = directory / LOCK_NAME
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(descriptor)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and lock_path.lstat().st_ino == info.st_ino, "invalid_scanner_lock")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy", "processed": [], "errors": [], "ignored": []}
        output = {"status": "completed", "processed": [], "errors": [], "ignored": []}
        for path in sorted(directory.glob("*-receipt.json")):
            label = path.name.removesuffix("-receipt.json")
            if label not in SCHEDULES:
                output["ignored"].append(path.name)
                continue
            try:
                output["processed"].append(process(directory, label, freeze_path))
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                output["errors"].append({"checkpoint": label, "error_type": type(error).__name__,
                                         "error": str(error)})
        if output["errors"]:
            output["status"] = "failed"
        return output
    finally:
        os.close(descriptor)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports-dir", type=Path, required=True)
    parser.add_argument("--fee-freeze", type=Path, required=True)
    args = parser.parse_args(argv)
    result = scan(args.reports_dir, args.fee_freeze)
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return int(result["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
