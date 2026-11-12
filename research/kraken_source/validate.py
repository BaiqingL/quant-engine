"""Offline source-fact audit only. Never connects or calculates signals/returns."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import zlib


DAY = 86400
BOUNDARY = 1794268800
CRC_REFERENCE = "https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2"
_RFC3339 = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z\Z")


class AuditError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise AuditError(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def parse(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate_json_key")
            result[key] = value
        return result

    def reject(_value):
        raise AuditError("nonfinite_json")

    try:
        return json.loads(raw.decode("utf-8"), parse_float=Decimal,
                          parse_constant=reject, object_pairs_hook=unique)
    except (ValueError, UnicodeError, RecursionError):
        raise AuditError("invalid_json") from None


def number(value, *, zero=False):
    require(type(value) in (str, int, Decimal), "invalid_decimal_type")
    try:
        result = Decimal(value)
        require(result.is_finite() and (result >= 0 if zero else result > 0),
                "invalid_decimal_value")
        # Prevent pathological exponents in untrusted source files.
        require(abs(result.as_tuple().exponent) <= 32 and len(result.as_tuple().digits) <= 64,
                "decimal_precision_limit")
        return result
    except InvalidOperation:
        raise AuditError("invalid_decimal") from None


def integer(value, minimum=0):
    require(type(value) is int and value >= minimum, "invalid_integer")
    return value


def timestamp_ns(value):
    match = _RFC3339.fullmatch(value) if isinstance(value, str) else None
    require(match is not None, "invalid_rfc3339")
    try:
        seconds = int(datetime.fromisoformat(match[1]).replace(tzinfo=timezone.utc).timestamp())
        return seconds * 1_000_000_000 + int((match[2] or "").ljust(9, "0"))
    except ValueError:
        raise AuditError("invalid_rfc3339") from None


def read_file(path, limit, expected=None):
    """Bounded, regular-file read with symlink and concurrent-change checks."""
    path = Path(path).absolute()
    require(path.parent.resolve() == path.parent, "symlink_parent")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, "nonregular_evidence")
        require(before.st_size <= limit, "evidence_size_limit")
        with os.fdopen(os.dup(fd), "rb") as handle:
            raw = handle.read(limit + 1)
        after = os.fstat(fd)
        keys = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        require(all(getattr(before, k) == getattr(after, k) for k in keys), "changed_evidence")
        require(path.lstat().st_ino == before.st_ino and len(raw) <= limit, "changed_evidence")
        require(expected is None or digest(raw) == expected, "evidence_hash_mismatch")
        return raw
    finally:
        os.close(fd)


def receipt(value):
    require(isinstance(value, dict), "invalid_local_receipt")
    return integer(value["wall_ns"]), integer(value["monotonic_ns"])


def receipt_interval(record):
    before, after = receipt(record["before"]), receipt(record["after"])
    require(before[1] <= after[1], "reversed_monotonic_receipt")
    return before, after


def bounded_interval(record, lower, upper, previous):
    before, after = receipt_interval(record)
    require(lower <= before[1] <= after[1] <= upper and before[1] >= previous,
            "unordered_or_out_of_bounds_receipt")
    return before, after


def server_clock_evidence(seconds, request):
    before, after = receipt_interval(request)
    low = seconds * 1_000_000_000 - after[0]
    high = (seconds + 1) * 1_000_000_000 - before[0]
    return {"server_reported_second": seconds,
            "server_second_uncertainty_ns": [seconds * 1_000_000_000, (seconds + 1) * 1_000_000_000],
            "local_request_wall_bounds_ns": [before[0], after[0]],
            "server_minus_local_possible_offset_ns": [low, high],
            "zero_offset_compatible": before[0] <= after[0] and low <= 0 <= high,
            "interpretation": "Reported integer second is treated as a one-second bin. Offset bounds assume generation during this local request interval; no precise synchronization or network latency is established."}


def ohlc(result, interval, required):
    require(isinstance(result, dict) and set(result) == {"XXBTZUSD", "last"}, "ohlc_result_keys")
    integer(result["last"])
    rows = result["XXBTZUSD"]
    require(isinstance(rows, list) and 1 <= len(rows) <= 720, "ohlc_row_count")
    times, zero_trade_times = [], []
    for row in rows:
        require(isinstance(row, list) and len(row) == 8, "ohlc_row_shape")
        t = integer(row[0])
        require(t % interval == 0 and (not times or t > times[-1]), "ohlc_grid_or_order")
        opening, high, low, closing, vwap = [number(v) for v in row[1:6]]
        require(low <= opening <= high and low <= closing <= high and low <= vwap <= high,
                "ohlc_price_bounds")
        number(row[6], zero=True)
        if integer(row[7]) == 0:
            zero_trade_times.append(t)
        times.append(t)
    # Kraken explicitly always includes an uncommitted final row. Exclude it
    # even if its timestamp looks older than the fixed research boundary.
    closed = {t for t in times[:-1] if t < BOUNDARY}
    expected = set(range(BOUNDARY - required * interval, BOUNDARY, interval))
    missing = sorted(expected - closed)
    return {"rows": len(rows), "first_start_seconds": times[0], "last_start_seconds": times[-1],
            "excluded_uncommitted_start_seconds": times[-1], "required_intervals": required,
            "covered_required_intervals": len(expected & closed), "missing_start_seconds": missing,
            "zero_trade_required_intervals": len(set(zero_trade_times) & expected & closed),
            "post_boundary_rows": sum(t >= BOUNDARY for t in times)}


def metadata_pair(result):
    require(isinstance(result, dict) and set(result) == {"XXBTZUSD"}, "metadata_pair_identity")
    pair = result["XXBTZUSD"]
    require(pair.get("base") == "XXBT" and pair.get("quote") == "ZUSD"
            and pair.get("altname") == "XBTUSD" and pair.get("wsname") == "XBT/USD"
            and pair.get("aclass_base") == "currency" and pair.get("aclass_quote") == "currency"
            and pair.get("lot") == "unit" and pair.get("lot_multiplier") == 1,
            "metadata_asset_identity")
    require(pair.get("status") == "online", "metadata_not_online")
    quantity_precision = integer(pair["lot_decimals"])
    price_precision = integer(pair["pair_decimals"])
    require(quantity_precision <= 18 and price_precision <= 18, "metadata_precision")
    return pair, {"qty_min": number(pair["ordermin"]), "cost_min": number(pair["costmin"]),
                  "price_increment": number(pair["tick_size"]),
                  "qty_increment": Decimal(10) ** -quantity_precision,
                  "qty_precision": quantity_precision, "price_precision": price_precision}


def crc32_book(asks, bids):
    """Official top-ten asks then bids algorithm, retaining decimal precision."""
    parts = []
    for levels, reverse in ((asks, False), (bids, True)):
        for key in sorted(levels, reverse=reverse)[:10]:
            price, quantity = levels[key]
            for value in (price, quantity):
                parts.append(format(value, "f").replace(".", "").lstrip("0"))
    return zlib.crc32("".join(parts).encode("ascii")) & 0xffffffff


class Book:
    def __init__(self, depth=10):
        require(type(depth) is int and depth in (10, 25, 100, 500, 1000), "book_depth")
        self.depth = depth
        self.asks, self.bids = {}, {}
        self.snapshots = self.updates = 0

    def apply(self, kind, row):
        require(row.get("symbol") == "BTC/USD", "book_symbol")
        if kind == "snapshot":
            require(self.snapshots == 0 and self.updates == 0, "duplicate_book_snapshot")
            self.snapshots += 1
        else:
            require(kind == "update" and self.snapshots == 1, "book_update_before_snapshot")
            self.updates += 1
        for name, levels, reverse in (("asks", self.asks, False), ("bids", self.bids, True)):
            incoming = row.get(name, [])
            require(isinstance(incoming, list), "book_level_shape")
            if kind == "snapshot":
                require(1 <= len(incoming) <= self.depth, "book_snapshot_depth")
            for level in incoming:
                price, quantity = number(level["price"]), number(level["qty"], zero=True)
                if kind == "snapshot":
                    require(price not in levels and quantity > 0, "invalid_snapshot_level")
                if quantity == 0:
                    levels.pop(price, None)
                else:
                    levels[price] = (price, quantity)
            keep = set(sorted(levels, reverse=reverse)[:self.depth])
            for key in set(levels) - keep:
                del levels[key]
        require(self.asks and self.bids and max(self.bids) < min(self.asks), "empty_or_crossed_book")
        checksum = integer(row["checksum"])
        require(checksum <= 0xffffffff and checksum == crc32_book(self.asks, self.bids), "book_crc32_mismatch")


def fee_evidence(pair):
    findings = {"public_base_taker_percent": "0.80", "public_base_maker_percent": "0.40",
                "public_source": "https://www.kraken.com/pro/fees", "account_rate_verified": False,
                "rest_fees": pair.get("fees"), "rest_fees_maker": pair.get("fees_maker"),
                "conflicts": [], "effective_fee_selected": None,
                "actual_fee_readiness": "unverified_account_rate"}
    for field, public in (("fees", Decimal("0.80")), ("fees_maker", Decimal("0.40"))):
        entries = pair.get(field)
        if isinstance(entries, list):
            for entry in entries:
                require(isinstance(entry, list) and len(entry) == 2, "fee_schedule_shape")
                threshold, rate = number(entry[0], zero=True), number(entry[1], zero=True)
                if threshold == 0 and rate != public:
                    findings["conflicts"].append({"field": field, "rest_percent": str(rate),
                                                 "public_percent": str(public)})
    if findings["conflicts"]:
        findings["actual_fee_readiness"] = "unresolved_public_metadata_conflict_and_unverified_account"
    return findings


def inspect_messages(messages, metadata, pair, constraints):
    book = Book()
    acks, instrument_seen, trades = set(), False, {}
    live_trades = snapshot_trades = duplicate_trades = out_of_order = id_gaps = 0
    last_live_id, snapshot_max = None, None
    lags = []
    missing_snapshot_clock = 0
    for payload, record in zip(messages, metadata):
        require(isinstance(payload, dict) and "error" not in payload, "websocket_error_or_shape")
        channel, kind = payload.get("channel"), payload.get("type")
        if payload.get("method") == "subscribe":
            req = integer(payload["req_id"], 1)
            require(req in (1, 2, 3) and req not in acks and payload.get("success") is True, "subscription_ack")
            result = payload["result"]
            require(result.get("channel") == {1: "instrument", 2: "book", 3: "trade"}[req], "subscription_channel")
            if req != 1:
                require(result.get("symbol") == "BTC/USD", "subscription_symbol")
            if req == 2:
                require(result.get("depth") == 10 and result.get("snapshot") is True, "subscription_depth")
            acks.add(req)
        elif channel == "instrument":
            require(kind in ("snapshot", "update"), "instrument_message_kind")
            for instrument in payload["data"].get("pairs", []):
                if instrument.get("symbol") == "BTC/USD":
                    require(instrument.get("base") == "BTC" and instrument.get("quote") == "USD"
                            and instrument.get("status") == "online", "instrument_identity_status")
                    for field, expected in constraints.items():
                        require(number(instrument[field], zero=True) == expected,
                                "rest_ws_instrument_conflict_" + field)
                    instrument_seen = True
        elif channel == "book":
            require(isinstance(payload["data"], list) and len(payload["data"]) == 1, "book_data_shape")
            row = payload["data"][0]
            book.apply(kind, row)
            if "timestamp" in row:
                source_ns = timestamp_ns(row["timestamp"])
                lags.append(record["after"]["wall_ns"] - source_ns)
            elif kind == "snapshot":
                missing_snapshot_clock += 1
            else:
                raise AuditError("book_update_clock_missing")
        elif channel == "trade":
            require(kind in ("snapshot", "update") and isinstance(payload["data"], list), "trade_data_shape")
            for trade in payload["data"]:
                require(trade.get("symbol") == "BTC/USD" and trade.get("side") in ("buy", "sell")
                        and trade.get("ord_type") in ("limit", "market"), "trade_identity")
                tid = integer(trade["trade_id"], 1)
                identity = (number(trade["price"]), number(trade["qty"]), trade["side"],
                            timestamp_ns(trade["timestamp"]))
                if tid in trades:
                    require(trades[tid] == identity, "conflicting_trade_identity")
                    duplicate_trades += 1
                trades[tid] = identity
                if kind == "snapshot":
                    snapshot_trades += 1
                    snapshot_max = tid if snapshot_max is None else max(tid, snapshot_max)
                else:
                    live_trades += 1
                    prior = last_live_id if last_live_id is not None else snapshot_max
                    if prior is not None:
                        out_of_order += int(tid < prior)
                        id_gaps += int(tid > prior + 1)
                    last_live_id = tid
                    lags.append(record["after"]["wall_ns"] - identity[-1])
        else:
            require(channel in ("status", "heartbeat"), "unexpected_channel")
    require(acks == {1, 2, 3}, "missing_acknowledgments")
    return {"instrument_seen": instrument_seen, "book_snapshots": book.snapshots,
            "book_updates_crc_checked": book.updates, "book_levels": {"asks": len(book.asks), "bids": len(book.bids)},
            "snapshot_trades": snapshot_trades, "live_trades": live_trades,
            "duplicate_trade_ids": duplicate_trades, "out_of_order_live_ids": out_of_order,
            "observed_id_gaps": id_gaps, "id_gap_semantics": "No strict +1 guarantee inferred.",
            "book_snapshots_without_source_timestamp": missing_snapshot_clock,
            "source_to_dequeue_difference_ns": {"min": min(lags) if lags else None,
                                                "max": max(lags) if lags else None},
            "clock_limit": "Clock differences include buffering/skew; they are not measured network latency.",
            "fees": fee_evidence(pair)}


def validate(directory, plan_path, expected_plan_sha256):
    report = {"schema": "kraken-btcusd-offline-source-audit-v1", "status": "failed",
              "source_feasibility_passed": False, "strategy_or_returns_evaluated": False,
              "trading_eligibility_verified": False, "account_fees_verified": False,
              "new_network_authorized": False, "future_paper_study_validated": False,
              "validator_sha256": digest(Path(__file__).read_bytes()),
              "plan_sha256": expected_plan_sha256, "failures": []}
    try:
        plan = parse(read_file(plan_path, 65536, expected_plan_sha256))
        directory = Path(directory).absolute()
        raw_manifest = read_file(directory / "manifest.json", 16 * 1024 * 1024)
        report["manifest_sha256"] = digest(raw_manifest)
        manifest = parse(raw_manifest)
        require(manifest["schema"] == "kraken-btcusd-source-capture-v1", "capture_schema")
        require(manifest["source_sha256"] == plan["source_files"]["research/kraken_source/capture.py"], "capture_source_hash")
        report["capture_status"] = manifest["status"]
        report["capture_stop_reason"] = manifest.get("stop_reason")
        require(manifest["status"] == "transport_capture_complete_pending_offline_audit", "capture_not_complete")
        require(manifest["fixed_boundary_unix_seconds"] == BOUNDARY
                and manifest["strategy_or_returns_evaluated"] is False, "capture_scope")
        start, end = receipt_interval(manifest)
        clock_points = [start]
        previous_end = start[1]
        requests = manifest["requests"]
        require(len(requests) == 4, "request_inventory")
        results = []
        for index, record in enumerate(requests):
            require(record["url"] == plan["http"]["exact_urls_in_order"][index]
                    and record["method"] == "GET" and record["status"] == 200
                    and record["body_complete"] is True and not record["body_truncated"]
                    and record["failure"] is None and record["body_path"] == f"http-{index + 1}.body", "http_evidence")
            before, after = bounded_interval(record, start[1], end[1], previous_end)
            headers = receipt(record["headers_received"])
            require(before[1] <= headers[1] <= after[1], "headers_clock_outside_request")
            clock_points.extend((before, headers, after))
            previous_end = after[1]
            raw = read_file(directory / record["body_path"], 524288, record["body_sha256"])
            require(len(raw) == record["body_bytes"], "http_byte_count")
            value = parse(raw)
            require(value["error"] == [] and isinstance(value["result"], dict), "rest_error")
            results.append(value["result"])
        integer(results[0]["unixtime"])
        report["server_time_seconds"] = results[0]["unixtime"]
        report["server_clock"] = server_clock_evidence(results[0]["unixtime"], requests[0])
        pair, constraints = metadata_pair(results[1])
        report["daily"] = ohlc(results[2], DAY, 200)
        report["hourly"] = ohlc(results[3], 3600, 48)
        ws = manifest["websocket"]
        require(ws["url"] == plan["websocket"]["exact_url"] and ws["failure"] is None
                and ws["handshake"]["status"] == 101 and ws["payload_integrity_valid"] is True
                and ws["payload_path"] == "ws-payloads.bin", "websocket_evidence")
        require(len(ws["sent"]) == 3 and len(ws["messages"]) <= 10000, "websocket_inventory")
        ws_before, ws_after = bounded_interval(ws, start[1], end[1], previous_end)
        connected, close_before, close_after = (receipt(ws[name]) for name in ("connected", "close_before", "close_after"))
        require(ws_before[1] <= connected[1] <= close_before[1] <= close_after[1] <= ws_after[1],
                "websocket_lifecycle_clocks")
        clock_points.extend((ws_before, connected))
        previous_end = connected[1]
        for sent, expected in zip(ws["sent"], plan["websocket"]["subscriptions_in_order"]):
            require(parse(sent["text"].encode()) == expected and digest(sent["text"].encode()) == sent["sha256"], "subscription_evidence")
            before, after = bounded_interval(sent, connected[1], close_before[1], previous_end)
            clock_points.extend((before, after))
            previous_end = after[1]
        raw = read_file(directory / "ws-payloads.bin", 8388608, ws["payload_sha256"])
        require(len(raw) == ws["received_payload_bytes"], "websocket_byte_count")
        offset, messages = 0, []
        for record in ws["messages"]:
            count = integer(record["bytes"])
            require(record["offset"] == offset and count <= 2097152 and offset + count <= len(raw)
                    and not record["truncated"] and record["schema_checked"] is True
                    and record["message_type"] == "text", "message_record")
            before, after = bounded_interval(record, connected[1], close_before[1], previous_end)
            clock_points.extend((before, after))
            previous_end = after[1]
            chunk = raw[offset:offset + count]
            require(digest(chunk) == record["sha256"], "message_hash")
            messages.append(parse(chunk))
            offset += count
        require(offset == len(raw), "unindexed_payload")
        clock_points.extend((close_before, close_after, ws_after, end))
        reversals = sum(later[0] < earlier[0] for earlier, later in zip(clock_points, clock_points[1:]))
        report["local_clocks"] = {"monotonic_intervals_ordered_and_contained": True,
                                  "wall_clock_reversals": reversals,
                                  "capture_elapsed_ns": end[1] - start[1],
                                  "websocket_connected_to_close_ns": close_before[1] - connected[1]}
        report["websocket"] = inspect_messages(messages, ws["messages"], pair, constraints)
        report["constraints"] = {key: str(value) for key, value in constraints.items()}
        report["old_200_closing_hour_gate_established"] = False
        report["hourly_scope"] = "Recent 48-hour coverage facts only; no 200-day closing-hour evidence."
        report["missing_hourly_policy"] = "Any missing required recent hour makes this source audit inconclusive. No filling, shortened coverage claim, or additional request is permitted."
        missing = []
        if report["daily"]["missing_start_seconds"]:
            missing.append("daily_200_day_coverage_incomplete")
        if report["hourly"]["missing_start_seconds"]:
            missing.append("recent_48_hour_coverage_incomplete")
        if reversals or not report["server_clock"]["zero_offset_compatible"]:
            missing.append("local_or_server_clock_disagreement")
        facts = report["websocket"]
        if not facts["instrument_seen"]:
            missing.append("missing_instrument_snapshot")
        if facts["book_snapshots"] != 1 or facts["book_updates_crc_checked"] == 0:
            missing.append("missing_live_book_activity")
        if facts["live_trades"] == 0:
            missing.append("missing_live_trade_activity")
        if facts["duplicate_trade_ids"] or facts["out_of_order_live_ids"]:
            missing.append("trade_order_or_duplicate_anomaly")
        if facts["fees"]["conflicts"]:
            missing.append("public_fee_metadata_conflict_unresolved")
        report["failures"] = missing
        report["status"] = "inconclusive" if missing else "source_facts_passed_only"
        report["source_feasibility_passed"] = not missing
    except (AuditError, KeyError, TypeError, OSError, ValueError) as exc:
        report["failures"].append(str(exc) if isinstance(exc, AuditError) else type(exc).__name__)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", required=True)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--expected-plan-sha256", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    report = validate(args.capture, args.plan, args.expected_plan_sha256)
    with Path(args.output).open("x") as output:
        json.dump(report, output, sort_keys=True, indent=2, default=str)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    print(json.dumps({"status": report["status"], "failures": report["failures"]}))
    return 0 if report["source_feasibility_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
