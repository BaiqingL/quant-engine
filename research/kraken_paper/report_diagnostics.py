"""Export source-pinned diagnostics after checking an original offline report."""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

from research.btc_paper.journal import _decode, _encode
from research.kraken_paper import cli, storage, worker
from research.kraken_source.validate import read_file


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def publish(path, value):
    """Publish complete immutable bytes with Linux RENAME_NOREPLACE."""
    path = Path(path)
    raw = json.dumps(value, sort_keys=True, indent=2, allow_nan=False).encode() + b"\n"
    descriptor, name = tempfile.mkstemp(prefix=".diagnostics-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            require(handle.write(raw) == len(raw), "short_diagnostic_write")
            handle.flush()
            os.fchmod(handle.fileno(), 0o444)
            os.fsync(handle.fileno())
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(temporary), -100, os.fsencode(path), 1) != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(path))
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)
    return digest(raw)


def export(*, registration_path, evidence_path, collector_amendment_path,
           report_amendment_path, freeze_path, freeze_sha256, original_report_path,
           original_report_sha256, as_of_ns, output_path):
    frozen = _decode(read_file(freeze_path, 1024 * 1024, freeze_sha256))
    require(set(frozen) == {"schema", "collector_registration_sha256",
        "collector_source_amendment_sha256", "report_source_amendment_sha256"}, "diagnostic_freeze_shape")
    require(frozen["schema"] == "kraken-paper-diagnostic-source-freeze-v1", "diagnostic_freeze_schema")
    report_amendment_raw = read_file(report_amendment_path, 1024 * 1024,
                                   frozen["report_source_amendment_sha256"])
    registration, registration_sha = cli.load_registration(registration_path,
                                                          source_amendment=report_amendment_path)
    require(registration_sha == frozen["collector_registration_sha256"], "collector_registration_binding")
    collector_amendment = _decode(read_file(collector_amendment_path, 1024 * 1024,
                                           frozen["collector_source_amendment_sha256"]))
    require(collector_amendment.get("schema") == "kraken-paper-source-amendment-v1"
            and collector_amendment.get("registration_sha256") == registration_sha,
            "collector_amendment_binding")
    original = _decode(read_file(original_report_path, 16 * 1024 * 1024, original_report_sha256))
    require(original.get("source_amendment_sha256") == frozen["collector_source_amendment_sha256"],
            "original_report_collector_binding")
    require(type(as_of_ns) is int and original.get("as_of_ns") == as_of_ns, "original_report_as_of")
    with storage.read_store(evidence_path) as store:
        cli._bind_store(store, registration, registration_sha)
        rebuilt = worker.build_report(store, as_of_ns=as_of_ns)
        snapshot = store.snapshot()
    original_values = {key: value for key, value in original.items()
                       if key not in {"source_amendment_sha256", "diagnostics"}}
    rebuilt_values = {key: value for key, value in rebuilt.items() if key != "diagnostics"}
    require(_encode(original_values) == _encode(rebuilt_values), "original_report_parity_failed")
    require(cli.load_source_amendment(report_amendment_path, registration_sha)
            == frozen["report_source_amendment_sha256"], "report_source_changed")
    supplement = {"schema": "kraken-paper-diagnostic-supplement-v1", "status": "completed",
        "as_of_ns": as_of_ns, "computed_at_ns": time.time_ns(), "exact_report_parity": True,
        "original_report_path": str(Path(original_report_path).absolute()),
        "original_report_sha256": original_report_sha256,
        "collector_registration_sha256": registration_sha,
        "collector_source_amendment_sha256": frozen["collector_source_amendment_sha256"],
        "report_source_amendment_sha256": frozen["report_source_amendment_sha256"],
        "report_source_pins": _decode(report_amendment_raw)["source_pins"],
        "diagnostic_source_freeze_sha256": freeze_sha256,
        "snapshot_chain_sha256": snapshot["chain_sha256"],
        "diagnostics": rebuilt["diagnostics"], "source_admission": False,
        "contemporaneous_validation": False, "live_orders": False}
    output_sha = publish(output_path, supplement)
    return {"status": "completed", "output_sha256": output_sha,
        "original_report_sha256": original_report_sha256,
        "collector_registration_sha256": registration_sha,
        "collector_source_amendment_sha256": frozen["collector_source_amendment_sha256"],
        "report_source_amendment_sha256": frozen["report_source_amendment_sha256"],
        "diagnostic_source_freeze_sha256": freeze_sha256}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("registration", "evidence", "collector-amendment", "report-amendment",
                 "freeze", "freeze-sha256", "original-report", "original-report-sha256", "output"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--as-of-ns", type=int, required=True)
    args = parser.parse_args(argv)
    result = export(registration_path=args.registration, evidence_path=args.evidence,
        collector_amendment_path=args.collector_amendment, report_amendment_path=args.report_amendment,
        freeze_path=args.freeze, freeze_sha256=args.freeze_sha256, original_report_path=args.original_report,
        original_report_sha256=args.original_report_sha256, as_of_ns=args.as_of_ns, output_path=args.output)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
