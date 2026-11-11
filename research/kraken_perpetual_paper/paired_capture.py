"""Capture adjacent public BTCUSD and PF_XBTUSD books with their clocks."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from research.kraken_paper.http import bounded_get
from research.kraken_paper.lifecycle import absolute_deadline, system_clock
from research.kraken_perpetual_paper import capture, paired_source, source


SPOT_BASE = "https://api.kraken.com/0/public/"
ROUTES = {
    "spot_time": SPOT_BASE + "Time",
    "spot_metadata": SPOT_BASE + "AssetPairs?pair=XBTUSD",
    "spot_book": SPOT_BASE + "Depth?pair=XBTUSD&count=100",
    "perpetual_book": capture.BASE + capture.ROUTES["book"],
    "perpetual_ticker": capture.BASE + capture.ROUTES["ticker"],
    "perpetual_funding": capture.BASE + capture.ROUTES["funding"],
    "perpetual_mark": "https://futures.kraken.com/api/charts/v1/mark/PF_XBTUSD/1h",
}
MAX_BYTES = {**paired_source.MAX_BYTES,
             **{"perpetual_" + kind: limit for kind, limit in source.MAX_BYTES.items()}}


def fetch_public(kind, *, mark_from_epoch=None, mark_to_epoch=None,
                 clock=system_clock, guard=absolute_deadline, opener=None):
    if kind not in ROUTES:
        raise ValueError("invalid_paired_public_request")
    url = ROUTES[kind]
    if kind == "perpetual_mark":
        paired_source.validate_mark_window(mark_from_epoch, mark_to_epoch)
        url += f"?from={mark_from_epoch}&to={mark_to_epoch}&count=500"
    elif mark_from_epoch is not None or mark_to_epoch is not None:
        raise ValueError("mark_window_only_applies_to_mark_requests")
    return bounded_get(url, kind=kind, max_bytes=MAX_BYTES[kind],
                       retain_headers=None, clock=clock, guard=guard, opener=opener)


def _parse(kind, raw, receipt, mark_from_epoch, mark_to_epoch):
    if kind == "perpetual_mark":
        parsed = paired_source.parse_mark_candles(raw, mark_from_epoch, mark_to_epoch)
        return parsed, paired_source.qualify_receipt(kind, parsed, receipt)
    if kind.startswith("spot_"):
        parsed = paired_source.parse_response(kind, raw)
        return parsed, paired_source.qualify_receipt(kind, parsed, receipt)
    parsed = source.parse_response(kind.removeprefix("perpetual_"), raw)
    return parsed, source.qualify_receipt(parsed, receipt)


def _pair_clock(receipts):
    spot, perpetual = (receipts[kind] for kind in ("spot_book", "perpetual_book"))
    for receipt in (spot, perpetual):
        # The common qualifier validates both exact local clock records.
        source.qualify_receipt({"server_time_ns": receipt["after"]["wall_ns"]}, receipt)
    span = perpetual["after"]["monotonic_ns"] - spot["before"]["monotonic_ns"]
    gap = perpetual["after"]["monotonic_ns"] - spot["after"]["monotonic_ns"]
    ordered = (spot["before"]["monotonic_ns"] <= spot["after"]["monotonic_ns"]
               <= perpetual["before"]["monotonic_ns"] <= perpetual["after"]["monotonic_ns"])
    return {"request_order_qualified": ordered,
            "book_request_span_ns": span,
            "book_response_completion_gap_ns": gap,
            "book_request_wall_intervals_ns": {
                kind: [receipts[kind][edge]["wall_ns"] for edge in ("before", "after")]
                for kind in ("spot_book", "perpetual_book")},
            "book_request_monotonic_intervals_ns": {
                kind: [receipts[kind][edge]["monotonic_ns"] for edge in ("before", "after")]
                for kind in ("spot_book", "perpetual_book")},
            "simultaneous_execution_verified": False,
            "interpretation": "Adjacent sequential REST requests provide asynchronous displayed liquidity. Policy-specific receipt-age and execution assumptions apply to subsequent PAPER calculations."}


def capture_paired(output, *, include_funding=False, mark_from_epoch=None, mark_to_epoch=None,
                   fetcher=None, clock=system_clock):
    """Persist raw sources and receipts before publishing a final manifest."""
    if type(include_funding) is not bool:
        raise ValueError("invalid_funding_option")
    include_marks = mark_from_epoch is not None or mark_to_epoch is not None
    if include_marks:
        paired_source.validate_mark_window(mark_from_epoch, mark_to_epoch)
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
        manifest = {"schema": "kraken-paired-public-capture-v1",
                    "spot_symbol": "BTCUSD", "perpetual_symbol": source.SYMBOL,
                    "created": clock(), "include_funding": include_funding,
                    "mark_window": {"from_epoch": mark_from_epoch, "to_epoch_inclusive": mark_to_epoch}
                    if include_marks else None,
                    "sources": {}, "pair_clock": None, "pair_clock_error": None}
        kinds = ["spot_time", "spot_metadata"]
        if include_funding:
            kinds.append("perpetual_funding")
        if include_marks:
            kinds.append("perpetual_mark")
        kinds.extend(["spot_book", "perpetual_book", "perpetual_ticker"])
        receipts = {}
        for kind in kinds:
            response = (fetcher(kind, mark_from_epoch=mark_from_epoch, mark_to_epoch=mark_to_epoch)
                        if kind == "perpetual_mark" else fetcher(kind))
            raw = response["raw"]
            if type(raw) is not bytes or len(raw) > MAX_BYTES[kind]:
                raise ValueError("invalid_transport_body")
            body = capture._write(directory_fd, kind + ".body", raw)
            receipt = {key: value for key, value in response.items() if key != "raw"}
            receipt["body"] = body
            receipts[kind] = receipt
            reference = capture._write(directory_fd, kind + ".receipt.json", capture._encode(receipt))
            record = {"body": body, "receipt": reference, "parsed": None,
                      "qualification": None, "parse_error": None}
            try:
                parsed, qualification = _parse(kind, raw, receipt, mark_from_epoch, mark_to_epoch)
                record.update(parsed=parsed, qualification=qualification)
            except (ValueError, TypeError, KeyError, OverflowError) as error:
                record["parse_error"] = str(error)
            manifest["sources"][kind] = record
        try:
            manifest["pair_clock"] = _pair_clock(receipts)
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            manifest["pair_clock_error"] = str(error)
        manifest["completed"] = clock()
        manifest["qualified"] = (
            manifest["pair_clock"] is not None and manifest["pair_clock"]["request_order_qualified"]
            and all(record["qualification"] is not None and record["qualification"]["server_clock_qualified"]
                    for record in manifest["sources"].values()))
        ticker = manifest["sources"]["perpetual_ticker"]["qualification"]
        manifest["current_funding_hour_unambiguous"] = (
            ticker is not None and ticker["current_funding_period_start_ns"] is not None)
        os.fsync(directory_fd)
        capture._write(directory_fd, ".manifest.tmp", capture._encode(manifest))
        os.link(".manifest.tmp", "manifest.json", src_dir_fd=directory_fd, dst_dir_fd=directory_fd,
                follow_symlinks=False)
        os.unlink(".manifest.tmp", dir_fd=directory_fd)
        os.fchmod(directory_fd, 0o555)
        os.fsync(directory_fd)
        return manifest
    finally:
        os.close(directory_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Capture public BTC spot and perpetual observations.")
    parser.add_argument("--output", required=True, type=Path, help="New directory beneath an existing parent")
    parser.add_argument("--funding", action="store_true", help="Include historical hourly funding, bounded to 4 MiB")
    parser.add_argument("--mark-from-epoch", type=int, help="First requested hourly mark start in UTC seconds")
    parser.add_argument("--mark-to-epoch", type=int, help="Last requested hourly mark start in UTC seconds, inclusive")
    args = parser.parse_args(argv)
    try:
        manifest = capture_paired(args.output, include_funding=args.funding,
                                  mark_from_epoch=args.mark_from_epoch, mark_to_epoch=args.mark_to_epoch)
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
