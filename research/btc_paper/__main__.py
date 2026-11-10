"""Offline journal preparation and deterministic replay; no market connection."""
from __future__ import annotations

import argparse
import calendar
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

from .journal import Journal, JournalError, MAX_LINE_BYTES, _decode, read_journal


PROTOCOL_SHA256 = "ffa17b2deeb497cdfde7c0bb3b2ffe31f7ba38c6127ad5209e31b20292c2295c"
VALUATION_PROTOCOL_SHA256 = "ab0a63f7f4047b71a926a263e300ba37b5a3d71a07ca5ee1f1d9fa1f8d437c52"
PACKAGE = Path(__file__).resolve().parent


def read_input(path, limit=MAX_LINE_BYTES):
    """Bounded ordinary-file input; do not block on FIFOs or follow symlinks."""
    path = Path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:
            raise JournalError("input must be a bounded regular file")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    if (len(raw) != before.st_size or identity(before) != identity(after)
            or identity(after) != identity(path.lstat())):
        raise JournalError("input changed while reading")
    return raw


def protocol():
    raw = read_input(PACKAGE / "protocol.json")
    if hashlib.sha256(raw).hexdigest() != PROTOCOL_SHA256:
        raise JournalError("offline protocol changed without a new implementation binding")
    return _decode(raw)


def utc_start(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value or parsed.year < 1970:
            raise ValueError
        return calendar.timegm(parsed.timetuple()) * 1000
    except ValueError:
        raise argparse.ArgumentTypeError("start must be YYYY-MM-DD in UTC, from 1970 onward") from None


def report_snapshot(snapshot, *, with_valuations=False):
    from .replay import replay

    header = snapshot["header"]
    if header["protocol_sha256"] != PROTOCOL_SHA256:
        raise JournalError("journal belongs to a different offline protocol")
    result = replay([record["payload"] for record in snapshot["records"]],
                    study_start_ms=header["study_start_ms"], source_mode=header["source_mode"])
    records = snapshot["records"]
    result["protocol_sha256"] = PROTOCOL_SHA256
    result["implementation_sha256"] = {
        str(path.relative_to(PACKAGE)): hashlib.sha256(read_input(path)).hexdigest()
        for path in sorted(PACKAGE.rglob("*.py"))
    }
    result["journal_evidence"] = {
        "header": header,
        "event_count": len(records),
        "tail_sha256": records[-1]["sha256"] if records else header["sha256"],
        "first_appended_ns": records[0]["appended_ns"] if records else None,
        "last_appended_ns": records[-1]["appended_ns"] if records else None,
        "interpretation": "Append clocks describe local storage time. Payload observation clocks and source identities are assertions. A valid retained hash chain does not attest external origin, historical truth or contemporaneous decisions.",
    }
    if with_valuations:
        raw = read_input(PACKAGE / "valuation_protocol.json")
        if hashlib.sha256(raw).hexdigest() != VALUATION_PROTOCOL_SHA256:
            raise JournalError("valuation protocol changed without a new implementation binding")
        from .valuation import value_report
        values = value_report([record["payload"] for record in records], result)
        return {
            "schema": "btc-paper-valuation-wrapper-v1",
            "source_mode": header["source_mode"],
            "parent_protocol_sha256": PROTOCOL_SHA256,
            "valuation_protocol_sha256": VALUATION_PROTOCOL_SHA256,
            "contemporaneous_validation": False,
            "daily_path_computed": True,
            "core_replay": result,
            "valuation": values,
        }
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="create a new offline journal")
    init.add_argument("--journal", type=Path, required=True)
    init.add_argument("--start-utc", type=utc_start, required=True)
    init.add_argument("--source-mode", choices=("synthetic", "unverified_external"), required=True)
    append = commands.add_parser("append", help="retain one supplied JSON event; no network or execution")
    append.add_argument("--journal", type=Path, required=True)
    append.add_argument("--event-json", type=Path, required=True)
    report = commands.add_parser("report", help="reconstruct asserted events into an offline model report")
    report.add_argument("--journal", type=Path, required=True)
    report.add_argument("--output", type=Path, required=True)
    report.add_argument("--with-valuations", action="store_true",
                        help="add separately identified daily valuations; keep the v1 core replay intact")
    args = parser.parse_args(argv)
    try:
        protocol()
        if args.command == "init":
            with Journal.create(args.journal, protocol_sha256=PROTOCOL_SHA256,
                                source_mode=args.source_mode, study_start_ms=args.start_utc) as writer:
                snapshot = writer.snapshot()
            result = {"journal": str(args.journal), "header_sha256": snapshot["header"]["sha256"]}
        elif args.command == "append":
            payload = _decode(read_input(args.event_json))
            if type(payload) is not dict:
                raise JournalError("event must be a JSON object")
            header = read_journal(args.journal)["header"]
            with Journal.open(args.journal, protocol_sha256=PROTOCOL_SHA256,
                              source_mode=header["source_mode"]) as writer:
                record = writer.append(payload)
            result = {"journal": str(args.journal), "sequence": record["sequence"],
                      "sha256": record["sha256"], "status": "retained_not_market_validated"}
        else:
            result = report_snapshot(read_journal(args.journal), with_valuations=args.with_valuations)
            # Exclusive creation preserves earlier reports and ambiguous failures.
            with args.output.open("x", encoding="utf-8") as output:
                json.dump(result, output, indent=2, allow_nan=False)
                output.write("\n")
            result = {"output": str(args.output), "contemporaneous_validation": False}
        print(json.dumps({"offline_only": True, **result}, allow_nan=False))
        return 0
    except JournalError as error:
        print(json.dumps({"error": str(error), "offline_only": True}), file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, KeyError) as error:
        # Do not echo supplied market payloads, file contents or OS detail.
        print(json.dumps({"error": type(error).__name__, "offline_only": True}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
