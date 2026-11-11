"""Capture bounded public PF_XBTUSD evidence into an exclusive directory."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from research.kraken_paper.http import bounded_get
from research.kraken_paper.lifecycle import absolute_deadline, system_clock
from research.kraken_perpetual_paper import source


BASE = "https://futures.kraken.com/derivatives/api/v3/"
ROUTES = {"book": "orderbook?symbol=PF_XBTUSD", "ticker": "tickers/PF_XBTUSD",
          "funding": "historical-funding-rates?symbol=PF_XBTUSD"}


def fetch_public(kind, *, clock=system_clock, guard=absolute_deadline, opener=None):
    if kind not in ROUTES:
        raise ValueError("invalid_public_request")
    return bounded_get(BASE + ROUTES[kind], kind=kind, max_bytes=source.MAX_BYTES[kind],
                       retain_headers=None, clock=clock, guard=guard, opener=opener)


def _encode(value):
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def _write(directory_fd, name, raw):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(name, flags, 0o600, dir_fd=directory_fd)
    with os.fdopen(fd, "wb") as output:
        output.write(raw)
        output.flush()
        os.fchmod(output.fileno(), 0o444)
        os.fsync(output.fileno())
    return {"path": name, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def capture_public(output, *, include_funding=False, fetcher=None, clock=system_clock):
    """Persist each raw body and receipt before atomically publishing a manifest.

    Existing directories fail before requests. A failed write leaves evidence in
    an incomplete directory. The caller selects a fresh directory for retries.
    Transport and parsing failures remain durable records in the manifest.
    """
    if type(include_funding) is not bool:
        raise ValueError("invalid_funding_option")
    fetcher = fetcher or fetch_public
    path = Path(output)
    path.mkdir(mode=0o700, parents=False, exist_ok=False)
    directory_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        manifest = {"schema": "kraken-perpetual-public-capture-v1", "symbol": source.SYMBOL,
                    "created": clock(), "include_funding": include_funding, "sources": {}}
        kinds = ["book", "ticker"] + (["funding"] if include_funding else [])
        for kind in kinds:
            response = fetcher(kind)
            raw = response["raw"]
            if type(raw) is not bytes or len(raw) > source.MAX_BYTES[kind]:
                raise ValueError("invalid_transport_body")
            raw_reference = _write(directory_fd, kind + ".body", raw)
            receipt = {key: value for key, value in response.items() if key != "raw"}
            receipt["body"] = raw_reference
            receipt_reference = _write(directory_fd, kind + ".receipt.json", _encode(receipt))
            record = {"body": raw_reference, "receipt": receipt_reference,
                      "parsed": None, "qualification": None, "parse_error": None}
            try:
                parsed = source.parse_response(kind, raw)
                qualification = source.qualify_receipt(parsed, receipt)
                record.update(parsed=parsed, qualification=qualification)
            except (ValueError, TypeError, KeyError, OverflowError) as error:
                record["parse_error"] = str(error)
            manifest["sources"][kind] = record
        manifest["completed"] = clock()
        manifest["qualified"] = all(
            record["qualification"] is not None and record["qualification"]["server_clock_qualified"]
            for record in manifest["sources"].values())
        manifest["current_funding_hour_unambiguous"] = (
            manifest["sources"]["ticker"]["qualification"] is not None
            and manifest["sources"]["ticker"]["qualification"]["current_funding_period_start_ns"] is not None)
        # Raw files and receipts have completed fsync before this final link.
        os.fsync(directory_fd)
        _write(directory_fd, ".manifest.tmp", _encode(manifest))
        os.link(".manifest.tmp", "manifest.json", src_dir_fd=directory_fd, dst_dir_fd=directory_fd,
                follow_symlinks=False)
        os.unlink(".manifest.tmp", dir_fd=directory_fd)
        os.fchmod(directory_fd, 0o555)
        os.fsync(directory_fd)
        return manifest
    finally:
        os.close(directory_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Capture public PF_XBTUSD book and ticker evidence.")
    parser.add_argument("--output", required=True, type=Path, help="New directory beneath an existing parent")
    parser.add_argument("--funding", action="store_true", help="Include historical hourly funding, bounded to 4 MiB")
    args = parser.parse_args(argv)
    try:
        manifest = capture_public(args.output, include_funding=args.funding)
    except (OSError, ValueError) as error:
        print(json.dumps({"status": "failed", "error": type(error).__name__, "message": str(error)}))
        return 1
    print(json.dumps({"manifest": str(args.output.resolve() / "manifest.json"),
                      "qualified": manifest["qualified"],
                      "current_funding_hour_unambiguous": manifest["current_funding_hour_unambiguous"],
                      "sources": list(manifest["sources"])}))
    return 0 if manifest["qualified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
