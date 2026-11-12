"""Bounded public decisions and causally ordered paper execution references."""
from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import urllib.error
import urllib.request

from research.kraken_paper.lifecycle import EmergencyDeadline, absolute_deadline, system_clock
from research.kraken_source.capture import NoRedirect
from research.hyperliquid_carry import instruments, source


ENDPOINT = "https://api.hyperliquid.xyz/info"
MAX_BYTES = 4 * 1024 * 1024
SECOND = 1_000_000_000
PUBLIC_TYPES = {"spotMetaAndAssetCtxs", "metaAndAssetCtxs", "l2Book", "fundingHistory", "candleSnapshot"}


def sync_directory(directory):
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_record(directory, name, value):
    raw = value if isinstance(value, bytes) else (json.dumps(source.native(value), sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    path = directory / name
    with path.open("xb") as handle:
        handle.write(raw)
        handle.flush()
        os.fchmod(handle.fileno(), 0o444)
        os.fsync(handle.fileno())
    sync_directory(directory)
    return source.pin(path)


def fetch_public(directory, name, payload, *, clock=system_clock, opener=None, guard=absolute_deadline):
    """Persist each public request, bounded body and failure-aware receipt."""
    if payload.get("type") not in PUBLIC_TYPES:
        raise ValueError("unsupported_public_request")
    request_pin = write_record(directory, name + ".request.json", {"url": ENDPOINT, "body": payload, "created": clock()})
    before = clock()
    receipt = {"request": request_pin, "before": before, "status": None, "header_pairs": [],
               "complete": False, "error": None, "possible_unrecorded_bytes": False}
    raw = b""
    try:
        with guard(before["monotonic_ns"] + 10 * SECOND):
            request = urllib.request.Request(ENDPOINT, data=json.dumps(payload).encode(), method="POST",
                                            headers={"Content-Type": "application/json", "Accept-Encoding": "identity",
                                                     "User-Agent": "defi-public-carry-research/1"})
            opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
            try:
                response = opener.open(request, timeout=10)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                receipt["status"] = response.status
                receipt["header_pairs"] = list(response.headers.items())
                while len(raw) <= MAX_BYTES:
                    try:
                        part = response.read(min(16384, MAX_BYTES + 1 - len(raw)))
                    except http.client.IncompleteRead as error:
                        raw += error.partial[:MAX_BYTES + 1 - len(raw)]
                        raise
                    raw += part
                    if not part:
                        receipt["complete"] = True
                        break
                lengths = response.headers.get_all("Content-Length", [])
                if len(raw) > MAX_BYTES:
                    receipt["complete"] = False
                    receipt["error"] = "body_limit"
                elif len(lengths) > 1 or lengths and (not lengths[0].isascii() or not lengths[0].isdecimal() or int(lengths[0]) != len(raw)):
                    receipt["complete"] = False
                    receipt["error"] = "content_length_mismatch"
    except (EmergencyDeadline, Exception) as error:
        receipt["complete"] = False
        receipt["error"] = type(error).__name__
        receipt["possible_unrecorded_bytes"] = True
    receipt["after"] = clock()
    if receipt["status"] != 200:
        receipt["complete"] = False
        receipt["error"] = receipt["error"] or "http_status"
    if receipt["after"]["monotonic_ns"] >= before["monotonic_ns"] + 10 * SECOND:
        receipt["complete"] = False
        receipt["error"] = receipt["error"] or "request_deadline"
    receipt["body"] = write_record(directory, name + ".body", raw)
    return write_record(directory, name + ".receipt.json", receipt)


def parsed_record(directory, name, payload, parser, fetcher):
    reference = fetcher(directory, name, payload)
    receipt = source.read_pin(reference)
    record = {"receipt": reference, "parsed": None, "error": None}
    try:
        source.receipt_clock(receipt)
        request = source.read_pin(receipt["request"])
        if request["url"] != ENDPOINT or request["body"] != payload:
            raise ValueError("public_request_mismatch")
        if receipt["status"] != 200 or receipt["complete"] is not True or receipt.get("error"):
            raise ValueError("incomplete_public_response")
        body = source.read_pin(receipt["body"])
        record["parsed"] = parser(body, receipt)
    except (AttributeError, KeyError, TypeError, ValueError, ZeroDivisionError) as error:
        record["error"] = str(error)
    return record


def start_capture(output, stage, options, clock):
    directory = Path(output)
    directory.mkdir(mode=0o700, parents=False, exist_ok=False)
    sync_directory(directory.parent)
    plan = {"schema": "hyperliquid-forward-source-plan-v1", "stage": stage, "created": clock(),
            "options": options, "code_pins": [source.pin(Path(__file__)), source.pin(Path(source.__file__)),
                                               source.pin(Path(instruments.__file__))],
            "transport_bounds": {"bytes_per_body_with_overflow_sentinel": MAX_BYTES + 1, "seconds_per_request": 10}}
    plan_pin = write_record(directory, "plan.json", plan)
    return directory, {"schema": "hyperliquid-forward-source-capture-v1", "stage": stage,
                       "plan": plan_pin, "market": options.get("market", "BTC"),
                       "created": plan["created"], "records": {}, "failure": None}


def finish_capture(directory, manifest, clock):
    manifest["completed"] = clock()
    manifest["responses_complete"] = manifest["failure"] is None and all(record["error"] is None for record in manifest["records"].values())
    write_record(directory, "manifest.json", manifest)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
        os.fchmod(descriptor, 0o555)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return manifest


def capture_decision(output, *, history_start_ms=None, max_funding_pages=2, fetcher=fetch_public, clock=system_clock, market="BTC", include_spot_candles=False):
    """Collect public history and current decision references into a new directory."""
    profile = instruments.instrument(market)
    if type(max_funding_pages) is not int or not 1 <= max_funding_pages <= 10:
        raise ValueError("invalid_funding_page_bound")
    if type(include_spot_candles) is not bool:
        raise ValueError("invalid_spot_candle_option")
    end_ms = clock()["wall_ns"] // source.MILLISECOND_NS
    start_ms = end_ms - 7 * 24 * source.HOUR_MS if history_start_ms is None else history_start_ms
    source.integer(start_ms, "history_start_ms")
    if start_ms > end_ms:
        raise ValueError("history_start_after_end")
    candle_start = start_ms // source.HOUR_MS * source.HOUR_MS
    options = {"market": profile.market, "history_start_ms": start_ms, "history_end_ms": end_ms, "candle_start_ms": candle_start,
               "max_funding_pages": max_funding_pages, "maximum_requests": max_funding_pages + 6}
    if include_spot_candles:
        options.update(include_spot_candles=True, maximum_requests=max_funding_pages + 7)
    directory, manifest = start_capture(output, "decision", options, clock)
    records = manifest["records"]
    try:
        records["spot_metadata"] = parsed_record(directory, "spot_metadata", {"type": "spotMetaAndAssetCtxs"}, lambda body, receipt: source.parse_spot_metadata(body, market), fetcher)
        records["perpetual_metadata"] = parsed_record(directory, "perpetual_metadata", {"type": "metaAndAssetCtxs"}, lambda body, receipt: source.parse_perpetual_metadata(body, receipt, market), fetcher)
        pages, cursor, exhausted = [], start_ms, False
        pagination_error = None
        for index in range(max_funding_pages):
            name = f"funding_{index:02d}"
            payload = {"type": "fundingHistory", "coin": market, "startTime": cursor, "endTime": end_ms}
            records[name] = parsed_record(directory, name, payload, lambda body, receipt: source.parse_funding_page(body), fetcher)
            rows = records[name]["parsed"]
            if rows is None:
                break
            pages.append(rows)
            if len(rows) < 500:
                exhausted = True
                break
            try:
                stamps = [source.integer(row["time"], "funding_time") for row in rows]
                if any(stamp < cursor or stamp > end_ms for stamp in stamps):
                    raise ValueError("funding_page_timestamp_outside_request")
                next_cursor = max(stamps)
                if next_cursor <= cursor:
                    raise ValueError("funding_pagination_did_not_advance")
            except (KeyError, TypeError, ValueError) as error:
                pagination_error = type(error).__name__ + ": " + str(error)
                break
            cursor = next_cursor
        manifest["funding"] = source.funding_coverage(pages, start_ms, end_ms, market)
        manifest["funding"]["pagination_exhausted"] = exhausted
        manifest["funding"]["next_start_ms"] = None if exhausted else cursor
        manifest["funding"]["pagination_error"] = pagination_error
        payload = {"type": "candleSnapshot", "req": {"coin": market, "interval": "1h", "startTime": candle_start, "endTime": end_ms}}
        records["perpetual_candles"] = parsed_record(directory, "perpetual_candles", payload, lambda body, receipt: source.parse_candles(body, candle_start, end_ms, receipt["after"]["wall_ns"], market), fetcher)
        spot = records["spot_metadata"]["parsed"]
        if spot is not None:
            coin = spot["pair"]["name"]
            if include_spot_candles:
                payload = {"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": candle_start, "endTime": end_ms}}
                records["spot_candles"] = parsed_record(directory, "spot_candles", payload, lambda body, receipt: source.parse_spot_candles(body, candle_start, end_ms, receipt["after"]["wall_ns"], coin), fetcher)
            records["spot_book"] = parsed_record(directory, "spot_book", {"type": "l2Book", "coin": coin}, lambda body, receipt: source.parse_book(body, coin, receipt), fetcher)
        records["perpetual_book"] = parsed_record(directory, "perpetual_book", {"type": "l2Book", "coin": market}, lambda body, receipt: source.parse_book(body, market, receipt), fetcher)
        records["perpetual_context_after"] = parsed_record(directory, "perpetual_context_after", {"type": "metaAndAssetCtxs"}, lambda body, receipt: source.parse_perpetual_metadata(body, receipt, market), fetcher)
    except (EmergencyDeadline, Exception) as error:
        manifest["failure"] = type(error).__name__ + ": " + str(error)
    required = ("spot_metadata", "spot_book", "perpetual_book", "perpetual_context_after")
    manifest["decision_references_qualified"] = all(name in records and records[name]["parsed"] is not None for name in required)
    return finish_capture(directory, manifest, clock)


def capture_execution(output, decision_manifest_path, *, leg_order, on_first_leg=None, fetcher=fetch_public, clock=system_clock, market=None):
    """Persist the first reference before invoking the accounting callback."""
    if leg_order not in ("spot_first", "perpetual_first"):
        raise ValueError("invalid_leg_order")
    decision_pin = source.pin(Path(decision_manifest_path))
    decision = load_capture(decision_manifest_path)
    if decision["stage"] != "decision" or not decision["decision_references_qualified"]:
        raise ValueError("decision_references_unqualified")
    market = decision["market"] if market is None else instruments.instrument(market).market
    if market != decision["market"]:
        raise ValueError("execution_decision_market_mismatch")
    spot_coin = decision["records"]["spot_metadata"]["parsed"]["pair"]["name"]
    first, second = ("spot", "perpetual") if leg_order == "spot_first" else ("perpetual", "spot")
    options = {"market": market, "leg_order": leg_order, "decision_manifest": decision_pin, "spot_coin": spot_coin,
               "maximum_requests": 4}
    directory, manifest = start_capture(output, "execution", options, clock)
    manifest.update(first_leg=first, second_leg=second, first_leg_callback_result=None, first_leg_callback_completed=False)
    records = manifest["records"]
    try:
        records["context_before"] = parsed_record(directory, "context_before", {"type": "metaAndAssetCtxs"}, lambda body, receipt: source.parse_perpetual_metadata(body, receipt, market), fetcher)
        coin = spot_coin if first == "spot" else market
        records["first_book"] = parsed_record(directory, "first_book", {"type": "l2Book", "coin": coin}, lambda body, receipt: source.parse_book(body, coin, receipt), fetcher)
        if on_first_leg is not None:
            callback_result = on_first_leg(records["first_book"], manifest)
            json.dumps(source.native(callback_result), allow_nan=False)
            manifest["first_leg_callback_result"] = callback_result
            manifest["first_leg_callback_completed"] = True
            write_record(directory, "first_leg_callback.json", {"result": manifest["first_leg_callback_result"], "completed": clock()})
        records["context_between"] = parsed_record(directory, "context_between", {"type": "metaAndAssetCtxs"}, lambda body, receipt: source.parse_perpetual_metadata(body, receipt, market), fetcher)
        coin = spot_coin if second == "spot" else market
        records["second_book"] = parsed_record(directory, "second_book", {"type": "l2Book", "coin": coin}, lambda body, receipt: source.parse_book(body, coin, receipt), fetcher)
    except (EmergencyDeadline, Exception) as error:
        manifest["failure"] = type(error).__name__ + ": " + str(error)
    return finish_capture(directory, manifest, clock)


def load_capture(manifest_path):
    """Reparse verified raw responses and preserve individual source failures."""
    manifest = source.read_pin(source.pin(Path(manifest_path)))
    plan = source.read_pin(manifest["plan"])
    if manifest["stage"] != plan["stage"]:
        raise ValueError("capture_stage_mismatch")
    options = plan["options"]
    if type(options.get("include_spot_candles", False)) is not bool:
        raise ValueError("invalid_spot_candle_option")
    market = instruments.instrument(options.get("market", "BTC")).market
    if manifest.get("market", market) != market:
        raise ValueError("capture_market_mismatch")
    manifest["market"] = market
    if manifest["stage"] == "execution":
        decision = source.read_pin(options["decision_manifest"])
        if decision["stage"] != "decision":
            raise ValueError("execution_decision_stage")
        decision = load_capture(options["decision_manifest"]["path"])
        if decision["market"] != market:
            raise ValueError("execution_decision_market_mismatch")
        metadata = decision["records"].get("spot_metadata", {}).get("parsed")
        if metadata is None or options["spot_coin"] != metadata["pair"]["name"]:
            raise ValueError("execution_decision_spot_mismatch")
        if options["leg_order"] not in ("spot_first", "perpetual_first"):
            raise ValueError("invalid_leg_order")
    for name, record in manifest["records"].items():
        receipt = source.read_pin(record["receipt"])
        request = source.read_pin(receipt["request"])
        payload = request["body"]
        raw = source.read_pinned_bytes(receipt["body"])
        if receipt["status"] != 200 or receipt["complete"] is not True or receipt.get("error"):
            record["parsed"] = None
            record["error"] = "incomplete_public_response"
            continue
        try:
            body = json.loads(raw)
            kind = payload["type"]
            source.receipt_clock(receipt)
            if request["url"] != ENDPOINT:
                raise ValueError("public_endpoint_mismatch")
            if name in ("spot_candles", "perpetual_candles") and kind != "candleSnapshot":
                raise ValueError("candle_response_type_mismatch")
            if kind == "spotMetaAndAssetCtxs":
                parsed = source.parse_spot_metadata(body, market)
            elif kind == "metaAndAssetCtxs":
                parsed = source.parse_perpetual_metadata(body, receipt, market)
            elif kind == "l2Book":
                parsed = source.parse_book(body, payload["coin"], receipt)
            elif kind == "candleSnapshot":
                request_options = payload["req"]
                if request_options["interval"] != "1h":
                    raise ValueError("candle_request_instrument_mismatch")
                if (source.integer(request_options["startTime"], "candle_start_time") != options["candle_start_ms"]
                        or source.integer(request_options["endTime"], "candle_end_time") != options["history_end_ms"]):
                    raise ValueError("candle_request_range_mismatch")
                if name == "spot_candles":
                    if not options.get("include_spot_candles", False):
                        raise ValueError("unregistered_spot_candle_response")
                    parsed = source.parse_spot_candles(body, options["candle_start_ms"], options["history_end_ms"], receipt["after"]["wall_ns"], request_options["coin"])
                else:
                    if request_options["coin"] != market:
                        raise ValueError("candle_request_instrument_mismatch")
                    parsed = source.parse_candles(body, options["candle_start_ms"], options["history_end_ms"], receipt["after"]["wall_ns"], market)
            elif kind == "fundingHistory":
                if payload["coin"] != market:
                    raise ValueError("funding_request_instrument_mismatch")
                parsed = source.parse_funding_page(body)
            else:
                raise ValueError("unsupported_public_response")
            record["parsed"] = parsed
            record["error"] = None
        except (AttributeError, KeyError, TypeError, ValueError, ZeroDivisionError) as error:
            record["parsed"] = None
            record["error"] = str(error)
    if manifest["stage"] == "decision":
        pages = [record["parsed"] for name, record in manifest["records"].items() if name.startswith("funding_") and record["parsed"] is not None]
        coverage = source.funding_coverage(pages, options["history_start_ms"], options["history_end_ms"], market)
        prior = manifest.get("funding", {})
        coverage.update(pagination_exhausted=prior.get("pagination_exhausted", False),
                        next_start_ms=prior.get("next_start_ms", options["history_start_ms"]),
                        pagination_error=prior.get("pagination_error"))
        manifest["funding"] = coverage
        metadata = manifest["records"].get("spot_metadata", {}).get("parsed")
        spot_candles = manifest["records"].get("spot_candles")
        if spot_candles and spot_candles["parsed"] is not None:
            expected_coin = metadata["pair"]["name"] if metadata else None
            if spot_candles["parsed"].get("coin") != expected_coin:
                spot_candles.update(parsed=None, error="spot_candle_instrument_mismatch")
        for name, coin in (("spot_book", metadata["pair"]["name"] if metadata else None),
                           ("perpetual_book", market)):
            record = manifest["records"].get(name)
            if record and record["parsed"] is not None and record["parsed"].get("coin") != coin:
                record.update(parsed=None, error="book_instrument_mismatch")
        required = ("spot_metadata", "spot_book", "perpetual_book", "perpetual_context_after")
        manifest["decision_references_qualified"] = all(name in manifest["records"] and manifest["records"][name]["parsed"] is not None for name in required)
    elif manifest["stage"] == "execution":
        expected_coins = (options["spot_coin"], market) if options["leg_order"] == "spot_first" else (market, options["spot_coin"])
        for name, coin in zip(("first_book", "second_book"), expected_coins):
            record = manifest["records"].get(name)
            if record and record["parsed"] is not None and record["parsed"].get("coin") != coin:
                record.update(parsed=None, error="book_instrument_mismatch")
    manifest["responses_complete"] = manifest["failure"] is None and all(record["error"] is None for record in manifest["records"].values())
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--history-start-ms", type=int)
    parser.add_argument("--market", choices=("BTC", "HYPE"), default="BTC")
    parser.add_argument("--include-spot-candles", action="store_true")
    args = parser.parse_args(argv)
    manifest = capture_decision(args.output, history_start_ms=args.history_start_ms, market=args.market,
                                include_spot_candles=args.include_spot_candles)
    print(json.dumps({"manifest": str((args.output / "manifest.json").resolve()), "failure": manifest["failure"],
                      "decision_references_qualified": manifest["decision_references_qualified"]}))
    return int(not manifest["decision_references_qualified"])


if __name__ == "__main__":
    raise SystemExit(main())
