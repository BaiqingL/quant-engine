"""Native BTCUSD spot observations for paired spot/perpetual research."""
from __future__ import annotations

from datetime import timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime

from research.kraken_source.capture import strict_object
from research.kraken_source.validate import integer, metadata_pair, number, server_clock_evidence
from research.kraken_perpetual_paper import source


MAX_BYTES = {"spot_time": 65536, "spot_metadata": 524288, "spot_book": 524288,
             "perpetual_mark": 524288}
SPOT_PAIR = "XXBTZUSD"
BOOK_DEPTH = 100
HOUR_SECONDS = 3600
MAX_MARK_HOURS = 500


def _result(raw, kind):
    if type(raw) is not bytes or len(raw) > MAX_BYTES[kind]:
        raise ValueError("invalid_body_or_byte_limit")
    try:
        payload = strict_object(raw)
    except ArithmeticError:
        raise ValueError("invalid_numeric_json") from None
    if payload.get("error") != [] or type(payload.get("result")) is not dict:
        raise ValueError("unsuccessful_spot_response")
    return payload["result"]


def parse_spot_time(raw):
    result = _result(raw, "spot_time")
    seconds = integer(result.get("unixtime"))
    return {"server_reported_second": seconds, "server_time_ns": seconds * source.SECOND}


def parse_spot_metadata(raw):
    pair, rules = metadata_pair(_result(raw, "spot_metadata"))
    fees = {}
    for name in ("fees", "fees_maker"):
        rows = pair.get(name, [])
        if type(rows) is not list:
            raise ValueError("invalid_spot_fee_table")
        parsed = []
        for row in rows:
            if type(row) is not list or len(row) != 2:
                raise ValueError("invalid_spot_fee_row")
            parsed.append([str(number(value, zero=True)) for value in row])
        fees[name] = parsed
    return {"symbol": "BTCUSD", "pair_key": SPOT_PAIR, "status": pair["status"],
            "rules": {name: str(value) if isinstance(value, Decimal) else value
                      for name, value in rules.items()},
            "published_fee_tables": fees,
            "fee_scope": "Public metadata tables retain their captured contents. Account fee eligibility remains unobserved."}


def parse_spot_book(raw):
    result = _result(raw, "spot_book")
    if set(result) != {SPOT_PAIR} or type(result[SPOT_PAIR]) is not dict:
        raise ValueError("invalid_spot_book_identity")
    book = result[SPOT_PAIR]
    if set(book) != {"bids", "asks"}:
        raise ValueError("invalid_spot_book_schema")
    parsed = {"symbol": "BTCUSD", "pair_key": SPOT_PAIR, "level_update_seconds": {}}
    for side in ("bids", "asks"):
        rows = book[side]
        if type(rows) is not list or not 1 <= len(rows) <= BOOK_DEPTH:
            raise ValueError("invalid_spot_book_depth")
        levels, prices = [], set()
        for row in rows:
            if type(row) is not list or len(row) != 3:
                raise ValueError("invalid_spot_book_level")
            price, quantity = number(row[0]), number(row[1])
            updated = integer(row[2])
            if price in prices:
                raise ValueError("duplicate_spot_book_price")
            levels.append((price, quantity, updated))
            prices.add(price)
        levels.sort(key=lambda row: row[0], reverse=side == "bids")
        parsed[side] = [[str(price), str(quantity)] for price, quantity, _ in levels]
        parsed["level_update_seconds"][side] = [[str(price), updated] for price, _, updated in levels]
    if Decimal(parsed["bids"][0][0]) >= Decimal(parsed["asks"][0][0]):
        raise ValueError("crossed_or_locked_spot_book")
    parsed["all_returned_levels_retained"] = True
    parsed["requested_depth"] = BOOK_DEPTH
    parsed["timestamp_semantics"] = "Level update timestamps are retained separately from HTTP response clocks. Resting levels can have older update timestamps."
    return parsed


def parse_response(kind, raw):
    parsers = {"spot_time": parse_spot_time, "spot_metadata": parse_spot_metadata,
               "spot_book": parse_spot_book}
    if kind not in parsers:
        raise ValueError("invalid_spot_request")
    return parsers[kind](raw)


def validate_mark_window(start_epoch, end_epoch):
    for value in (start_epoch, end_epoch):
        integer(value)
        if value % HOUR_SECONDS:
            raise ValueError("mark_window_must_be_hour_aligned")
    if not 0 <= end_epoch - start_epoch < MAX_MARK_HOURS * HOUR_SECONDS:
        raise ValueError("mark_window_must_contain_one_to_500_hours")


def parse_mark_candles(raw, start_epoch, end_epoch):
    validate_mark_window(start_epoch, end_epoch)
    if type(raw) is not bytes or len(raw) > MAX_BYTES["perpetual_mark"]:
        raise ValueError("invalid_body_or_byte_limit")
    try:
        payload = strict_object(raw)
    except ArithmeticError:
        raise ValueError("invalid_numeric_json") from None
    if type(payload.get("candles")) is not list or type(payload.get("more_candles")) is not bool:
        raise ValueError("invalid_mark_candle_response")
    if len(payload["candles"]) > MAX_MARK_HOURS:
        raise ValueError("mark_candle_count_limit")
    candles, epochs = [], []
    for row in payload["candles"]:
        if type(row) is not dict:
            raise ValueError("invalid_mark_candle_row")
        milliseconds = integer(row.get("time"))
        epoch, remainder = divmod(milliseconds, 1000)
        if (remainder or epoch % HOUR_SECONDS or not start_epoch <= epoch <= end_epoch
                or epochs and epoch <= epochs[-1]):
            raise ValueError("invalid_mark_candle_time_or_order")
        opening, high, low, closing = [number(row.get(name)) for name in ("open", "high", "low", "close")]
        volume = number(row.get("volume"), zero=True)
        if not low <= min(opening, closing) <= max(opening, closing) <= high:
            raise ValueError("incoherent_mark_candle_ohlc")
        candles.append({"time": milliseconds, "open": str(opening), "high": str(high),
                        "low": str(low), "close": str(closing), "volume": str(volume)})
        epochs.append(epoch)
    missing = sorted(set(range(start_epoch, end_epoch + HOUR_SECONDS, HOUR_SECONDS)) - set(epochs))
    return {"symbol": source.SYMBOL, "kind": "mark", "resolution": "1h", "candles": candles,
            "requested_from_epoch": start_epoch, "requested_to_epoch_inclusive": end_epoch,
            "missing_requested_epochs": missing, "more_candles": payload["more_candles"],
            "requested_coverage_complete": not missing and not payload["more_candles"],
            "timestamp_semantics": "Candle time is the interval start in epoch milliseconds. Completion requires the interval end to precede the qualified response clock."}


def http_date_second(receipt):
    pairs = receipt.get("header_pairs")
    if (type(pairs) is not list or any(type(pair) is not list or len(pair) != 2
                                     or any(type(value) is not str for value in pair) for pair in pairs)):
        raise ValueError("invalid_http_header_pairs")
    values = [value for name, value in pairs if name.lower() == "date"]
    if len(values) != 1:
        raise ValueError("missing_or_duplicate_http_date")
    try:
        date = parsedate_to_datetime(values[0])
        if date.tzinfo is None or date.utcoffset().total_seconds() != 0:
            raise ValueError("non_utc_http_date")
        date = date.astimezone(timezone.utc)
        seconds = int(date.timestamp())
        integer(seconds)
        return seconds
    except (TypeError, OverflowError, ValueError):
        raise ValueError("invalid_http_date") from None


def qualify_receipt(kind, parsed, receipt):
    """Use the Time body or HTTP Date as response-generation clock evidence.

    Date has one-second precision. Book level timestamps describe updates and
    cannot establish when the complete REST book snapshot was constructed.
    """
    seconds = parsed["server_reported_second"] if kind == "spot_time" else http_date_second(receipt)
    qualified = source.qualify_receipt({"server_time_ns": seconds * source.SECOND}, receipt)
    qualified["clock_kind"] = "native_spot_time_body" if kind == "spot_time" else "http_date_second_bin"
    qualified["second_bin_evidence"] = server_clock_evidence(seconds, receipt)
    qualified["clock_semantics"] = "Response-generation clocks retain one-second resolution. Book event age and simultaneous executable liquidity remain unverified."
    if kind == "spot_book":
        future_levels = [price for rows in parsed["level_update_seconds"].values()
                         for price, updated in rows if updated > seconds + 1]
        qualified["future_level_update_prices"] = future_levels
        if future_levels:
            qualified["reasons"].append("future_spot_level_update")
            qualified["server_clock_qualified"] = False
    if kind == "perpetual_mark":
        current_hour = seconds - seconds % HOUR_SECONDS
        epochs = [row["time"] // 1000 for row in parsed["candles"]]
        qualified["uncommitted_start_epochs"] = [epoch for epoch in epochs if epoch >= current_hour]
        qualified["future_start_epochs"] = [epoch for epoch in epochs if epoch > current_hour]
        qualified["completed_candle_count"] = sum(epoch < current_hour for epoch in epochs)
        if qualified["future_start_epochs"]:
            qualified["reasons"].append("future_mark_candle")
            qualified["server_clock_qualified"] = False
    return qualified
