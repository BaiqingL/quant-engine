"""Exact public PF_XBTUSD observations and receipt-clock qualification."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re

from research.kraken_source.capture import strict_object


SYMBOL = "PF_XBTUSD"
SECOND = 1_000_000_000
HOUR = 3600 * SECOND
MAX_BYTES = {"book": 524288, "ticker": 524288, "funding": 4 * 1024 * 1024}
NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z", re.ASCII)
TIMESTAMP = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?Z\Z", re.ASCII)


def timestamp_ns(value):
    """Parse UTC timestamps without rounding subsecond precision through float."""
    match = TIMESTAMP.fullmatch(value) if type(value) is str else None
    if match is None:
        raise ValueError("invalid_utc_timestamp")
    stamp = datetime.strptime(match[1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    delta = stamp - datetime(1970, 1, 1, tzinfo=timezone.utc)
    result = (delta.days * 86400 + delta.seconds) * SECOND + int((match[2] or "").ljust(9, "0"))
    if result < 0:
        raise ValueError("negative_timestamp")
    return result


def _amount(value, *, positive=False):
    if type(value) not in (str, int, Decimal):
        raise ValueError("invalid_number_type")
    text = str(value)
    if len(text) > 128 or not NUMBER.fullmatch(text):
        raise ValueError("invalid_number")
    try:
        number = Decimal(text)
    except InvalidOperation:
        raise ValueError("invalid_number") from None
    if (not number.is_finite() or abs(number.adjusted()) > 100
            or abs(number.as_tuple().exponent) > 100 or positive and number <= 0):
        raise ValueError("invalid_number_value")
    return number


def _envelope(raw, kind):
    if type(raw) is not bytes or len(raw) > MAX_BYTES[kind]:
        raise ValueError("invalid_body_or_byte_limit")
    try:
        payload = strict_object(raw)
    except ArithmeticError:
        raise ValueError("invalid_numeric_json") from None
    if payload.get("result") != "success":
        raise ValueError("unsuccessful_response")
    return payload, timestamp_ns(payload.get("serverTime"))


def parse_book(raw):
    payload, server = _envelope(raw, "book")
    book = payload.get("orderBook")
    if type(book) is not dict or set(book) != {"bids", "asks"}:
        raise ValueError("invalid_book_schema")
    result = {"symbol": SYMBOL, "server_time_ns": server}
    for side in ("bids", "asks"):
        if type(book[side]) is not list or not book[side]:
            raise ValueError("empty_or_invalid_book_side")
        levels, prices = [], set()
        for level in book[side]:
            if type(level) is not list or len(level) != 2:
                raise ValueError("invalid_book_level")
            price, quantity = (_amount(value, positive=True) for value in level)
            if price in prices:
                raise ValueError("duplicate_book_price")
            levels.append([str(price), str(quantity)])
            prices.add(price)
        levels.sort(key=lambda level: Decimal(level[0]), reverse=side == "bids")
        result[side] = levels
    if Decimal(result["bids"][0][0]) >= Decimal(result["asks"][0][0]):
        raise ValueError("crossed_or_locked_book")
    result["all_returned_levels_retained"] = True
    return result


def _funding_values(row, absolute_key, relative_key):
    return {"absolute_rate_usd_per_btc_hour": str(_amount(row.get(absolute_key))),
            "relative_rate_per_hour": str(_amount(row.get(relative_key)))}


def _optional_amount(row, key):
    return str(_amount(row[key])) if key in row else None


def parse_ticker(raw):
    payload, server = _envelope(raw, "ticker")
    ticker = payload.get("ticker")
    if type(ticker) is not dict or ticker.get("symbol") != SYMBOL or ticker.get("tag") != "perpetual":
        raise ValueError("invalid_ticker_identity")
    if any(type(ticker.get(key)) is not bool for key in ("suspended", "postOnly")):
        raise ValueError("invalid_ticker_trading_status")
    current = {"absolute_rate_usd_per_btc_hour": str(_amount(ticker.get("fundingRate"))),
               "relative_rate_per_hour": _optional_amount(ticker, "relativeFundingRate")}
    current["candidate_period_start_ns"] = server // HOUR * HOUR
    prediction = None
    if "fundingRatePrediction" in ticker or "relativeFundingRatePrediction" in ticker:
        prediction = {"absolute_rate_usd_per_btc_hour": _optional_amount(ticker, "fundingRatePrediction"),
                      "relative_rate_per_hour": _optional_amount(ticker, "relativeFundingRatePrediction")}
    return {"symbol": SYMBOL, "server_time_ns": server,
            "mark_price": str(_amount(ticker.get("markPrice"), positive=True)),
            "index_price": str(_amount(ticker.get("indexPrice"), positive=True)),
            "current_funding": current, "funding_prediction": prediction,
            "suspended": ticker["suspended"], "post_only": ticker["postOnly"],
            "funding_period_qualification": "The current-hour candidate requires a qualified receipt clock and an unambiguous hour. Predictions remain separate observations."}


def parse_funding(raw):
    payload, server = _envelope(raw, "funding")
    rates = payload.get("rates")
    if type(rates) is not list:
        raise ValueError("invalid_funding_rows")
    rows, gaps, previous = [], [], None
    for rate in rates:
        if type(rate) is not dict or set(rate) != {"timestamp", "fundingRate", "relativeFundingRate"}:
            raise ValueError("invalid_funding_schema")
        period = timestamp_ns(rate["timestamp"])
        if period % HOUR or period > server // HOUR * HOUR or previous is not None and period <= previous:
            raise ValueError("invalid_funding_period_order")
        if previous is not None and period > previous + HOUR:
            gaps.append({"start_ns": previous + HOUR, "end_exclusive_ns": period,
                         "hours": (period - previous) // HOUR - 1})
        rows.append({"period_start_ns": period, **_funding_values(rate, "fundingRate", "relativeFundingRate")})
        previous = period
    return {"symbol": SYMBOL, "server_time_ns": server, "rows": rows,
            "missing_periods": gaps, "timestamp_semantics": "start_of_effective_hour",
            "long_cashflow_formula": "-quantity_btc * absolute_rate_usd_per_btc_hour",
            "retained_coverage_only": True}


def parse_response(kind, raw):
    parsers = {"book": parse_book, "ticker": parse_ticker, "funding": parse_funding}
    if kind not in parsers:
        raise ValueError("invalid_public_request")
    return parsers[kind](raw)


def qualify_receipt(parsed, receipt, *, max_age_ns=5 * SECOND, clock_tolerance_ns=SECOND):
    """Qualify request/response clock bounds, with explicit hour ambiguity.

    Server time describes response generation. Exchange event age and actual
    executable liquidity require additional observations.
    """
    if any(type(value) is not int or value < 0 for value in (max_age_ns, clock_tolerance_ns)):
        raise ValueError("invalid_clock_limits")
    before, after = receipt.get("before"), receipt.get("after")
    for stamp in (before, after):
        if (type(stamp) is not dict or set(stamp) != {"wall_ns", "monotonic_ns"}
                or any(type(value) is not int or value < 0 for value in stamp.values())):
            raise ValueError("invalid_receipt_clock")
    server = parsed["server_time_ns"]
    wall_delta = after["wall_ns"] - before["wall_ns"]
    mono_delta = after["monotonic_ns"] - before["monotonic_ns"]
    reasons = []
    if receipt.get("status") != 200 or receipt.get("complete") is not True or receipt.get("failure"):
        reasons.append("incomplete_transport")
    if min(wall_delta, mono_delta) < 0 or abs(wall_delta - mono_delta) > clock_tolerance_ns:
        reasons.append("local_clock_discontinuity")
    if server < before["wall_ns"] - clock_tolerance_ns or after["wall_ns"] - server > max_age_ns:
        reasons.append("stale_server_clock")
    if server > after["wall_ns"] + clock_tolerance_ns:
        reasons.append("future_server_clock")
    lower = min(before["wall_ns"] - clock_tolerance_ns, server)
    upper = max(after["wall_ns"] + clock_tolerance_ns, server)
    cross_hour = lower // HOUR != upper // HOUR
    return {"server_clock_qualified": not reasons, "reasons": reasons,
            "server_time_ns": server, "server_age_at_receipt_ns": after["wall_ns"] - server,
            "cross_hour_ambiguous": cross_hour,
            "current_funding_period_start_ns": server // HOUR * HOUR if not reasons and not cross_hour else None,
            "max_age_ns": max_age_ns, "clock_tolerance_ns": clock_tolerance_ns,
            "clock_semantics": "Local wall and monotonic clocks bracket the HTTP request. Server time qualifies response age, while market-event age remains unverified."}
