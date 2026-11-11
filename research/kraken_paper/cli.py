"""Offline registration/reporting; public collection requires an explicit flag."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import sys
import time

from research.btc_paper.journal import _decode, _directory, _write_all
from research.kraken_paper import http, lifecycle, storage, worker
from research.kraken_source.validate import read_file


ROOT = Path(__file__).resolve().parents[2]
SCHEMA = "kraken-paper-dated-registration-v1"
DAY = 86_400_000_000_000
TRANSITIVE = ("research/kraken_source/capture.py", "research/kraken_source/validate.py",
              "research/btc_paper/journal.py", "research/__init__.py",
              "research/btc_paper/__init__.py",
              "research/kraken_source/tests/fixtures/kraken_book_crc_reference.json")
OPTIONAL_TRANSITIVE = ("research/kraken_source/__init__.py",)
_UTC = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)\Z")


class RegistrationError(ValueError):
    pass


def _require(value, reason):
    if not value:
        raise RegistrationError(reason)


def utc_ns(value):
    _require(type(value) is str and _UTC.fullmatch(value), "expected explicit ISO UTC timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    delta = parsed - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000


def runtime():
    version = importlib.metadata.version("websockets")
    _require(version == "17.4", "websockets 17.4 is required")
    return {"python": sys.version, "implementation": platform.python_implementation(),
            "websockets": version}


def source_pins():
    package = ROOT / "research/kraken_paper"
    paths = {str(path.relative_to(ROOT)) for path in package.rglob("*")
             if path.is_file() and path.suffix in (".py", ".json")}
    paths.update(TRANSITIVE)
    paths.update(name for name in OPTIONAL_TRANSITIVE if (ROOT / name).exists() or (ROOT / name).is_symlink())
    _require("research/kraken_paper/cli.py" in paths
             and "research/kraken_paper/tests/test_cli.py" in paths, "CLI source/test inventory missing")
    pins = {}
    for name in sorted(paths):
        path = ROOT / name
        _require(path.is_file() and not path.is_symlink(), "source inventory missing or symlinked")
        pins[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return pins


def _write_registration(path, raw):
    path = Path(os.path.abspath(os.fspath(path)))
    _require(not path.is_relative_to(ROOT / "research/kraken_paper"),
             "registration output must be outside the pinned source package")
    parent, fd = _directory(path.parent), None
    try:
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=parent)
        _write_all(fd, raw)
        os.fchmod(fd, 0o444)
        os.fsync(fd)
        os.fsync(parent)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent)


def register(start, output):
    created, study_start = time.time_ns(), utc_ns(start)
    _require(study_start % DAY == 0 and study_start > created, "start must be a future UTC midnight")
    registration = {"schema": SCHEMA, "created_at_ns": created, "study_start_ns": study_start,
                    "study_end_exclusive_ns": study_start + 90 * DAY,
                    "terminal_window_start_ns": study_start + 89 * DAY + 23 * DAY // 24,
                    "duration_days": 90, "market": storage.MARKET, "source_mode": "unverified_external",
                    "source_admission": False, "contemporaneous_validation": False,
                    "live_orders": False, "runtime": runtime(), "source_pins": source_pins()}
    raw = json.dumps(registration, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False).encode() + b"\n"
    _write_registration(output, raw)
    return {"status": "registered_offline", "registration_sha256": hashlib.sha256(raw).hexdigest(),
            "study_start_ns": study_start, "study_end_exclusive_ns": registration["study_end_exclusive_ns"]}


def load_source_amendment(path, registration_digest):
    raw = read_file(path, 1_048_576)
    value = _decode(raw)
    keys = {"schema", "registration_sha256", "created_at_ns", "reason", "source_pins"}
    _require(type(value) is dict and set(value) == keys, "source amendment shape mismatch")
    _require(value["schema"] == "kraken-paper-source-amendment-v1"
             and value["registration_sha256"] == registration_digest,
             "source amendment registration mismatch")
    _require(type(value["created_at_ns"]) is int
             and 0 <= value["created_at_ns"] <= time.time_ns()
             and type(value["reason"]) is str and bool(value["reason"].strip()),
             "source amendment clock or reason invalid")
    _require(value["source_pins"] == source_pins(), "amended source inventory or hashes changed")
    return hashlib.sha256(raw).hexdigest()


def load_registration(path, *, source_amendment=None):
    raw = read_file(path, 1_048_576)
    value = _decode(raw)
    keys = {"schema", "created_at_ns", "study_start_ns", "study_end_exclusive_ns",
            "terminal_window_start_ns", "duration_days", "market", "source_mode", "source_admission",
            "contemporaneous_validation", "live_orders", "runtime", "source_pins"}
    _require(type(value) is dict and set(value) == keys, "registration shape mismatch")
    start, created = value["study_start_ns"], value["created_at_ns"]
    _require(type(start) is int and type(created) is int and 0 <= created < start
             and start % DAY == 0, "registration was not future at creation")
    _require(value["schema"] == SCHEMA and value["duration_days"] == 90
             and type(value["duration_days"]) is int
             and type(value["study_end_exclusive_ns"]) is int
             and type(value["terminal_window_start_ns"]) is int
             and value["study_end_exclusive_ns"] == start + 90 * DAY
             and value["terminal_window_start_ns"] == start + 89 * DAY + 23 * DAY // 24,
             "registration schedule mismatch")
    _require(value["market"] == storage.MARKET and value["source_mode"] == "unverified_external"
             and all(value[key] is False for key in ("source_admission", "contemporaneous_validation", "live_orders")),
             "registration scope mismatch")
    _require(value["runtime"] == runtime(), "registered runtime mismatch")
    digest = hashlib.sha256(raw).hexdigest()
    if source_amendment is None:
        _require(value["source_pins"] == source_pins(), "registered source inventory or hashes changed")
    else:
        load_source_amendment(source_amendment, digest)
    return value, digest


def _bind_store(store, registration, digest):
    header = store.header
    _require(header["protocol_sha256"] == digest and header["source_mode"] == "unverified_external"
             and header["market"] == storage.MARKET
             and header["study_start_ms"] == registration["study_start_ns"] // 1_000_000
             and header["clock_source"] == "system", "evidence registration binding mismatch")


def run(registration_path, evidence_path, *, collect_public_data=False, source_amendment=None):
    _require(collect_public_data is True, "public collection requires --collect-public-data")
    registration, digest = load_registration(registration_path, source_amendment=source_amendment)
    path = Path(evidence_path)
    bindings = {"protocol_sha256": digest, "source_mode": "unverified_external", "market": storage.MARKET}
    if path.exists():
        store = storage.EvidenceStore.open(path, **bindings)
    else:
        store = storage.EvidenceStore.create(path, study_start_ms=registration["study_start_ns"] // 1_000_000,
                                             **bindings)
    with store:
        _bind_store(store, registration, digest)
        worker.Worker(store, fetch=http.fetch, connection_factory=lifecycle.public_connection_factory,
                      storage_limits_amendment=True).run()
    result = {"status": "worker_returned", "registration_sha256": digest}
    if source_amendment is not None:
        result["source_amendment_sha256"] = load_source_amendment(source_amendment, digest)
    return result


def report(registration_path, evidence_path, *, as_of=None, source_amendment=None):
    registration, digest = load_registration(registration_path, source_amendment=source_amendment)
    at = time.time_ns() if as_of is None else utc_ns(as_of)
    with storage.read_store(evidence_path) as store:
        _bind_store(store, registration, digest)
        result = worker.build_report(store, as_of_ns=at)
    if source_amendment is not None:
        result["source_amendment_sha256"] = load_source_amendment(source_amendment, digest)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    registration = commands.add_parser("register")
    registration.add_argument("--start", required=True)
    registration.add_argument("--output", required=True)
    for name in ("run", "report"):
        command = commands.add_parser(name)
        command.add_argument("--registration", required=True)
        command.add_argument("--evidence", required=True)
        command.add_argument("--source-amendment")
        if name == "run":
            command.add_argument("--collect-public-data", action="store_true")
        else:
            command.add_argument("--as-of")
    args = parser.parse_args(argv)
    try:
        if args.command == "register":
            result = register(args.start, args.output)
        elif args.command == "run":
            result = run(args.registration, args.evidence, collect_public_data=args.collect_public_data,
                         source_amendment=args.source_amendment)
        else:
            result = report(args.registration, args.evidence, as_of=args.as_of,
                            source_amendment=args.source_amendment)
        result = {**result, "source_admission": False, "contemporaneous_validation": False, "live_orders": False}
        print(json.dumps(worker.plain(result), sort_keys=True, ensure_ascii=False, allow_nan=False))
        return 0
    except (Exception, lifecycle.EmergencyDeadline, KeyboardInterrupt) as error:
        print(json.dumps({"status": "failed", "error": type(error).__name__,
                          "reason": str(error) if isinstance(error, RegistrationError) else "command failed",
                          "source_admission": False, "contemporaneous_validation": False, "live_orders": False}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
