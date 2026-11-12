"""Exact public source parsing for the native Hyperliquid paper studies."""
from __future__ import annotations

from fractions import Fraction
import hashlib
import json
from pathlib import Path

from research.hyperliquid_carry import instruments


HOUR_MS = 3_600_000
MILLISECOND_NS = 1_000_000
UBTC_TOKEN_ID = "0x8f254b963e8468305d409b33aa137c67"
USDC_TOKEN_ID = "0x6d1e7cde53ba9467b783cb7c530ce054"


def exact(value, label):
    if isinstance(value, bool) or not isinstance(value, (str, int, Fraction)):
        raise ValueError(f"{label}_must_be_exact")
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as error:
        raise ValueError(f"invalid_{label}") from error


def integer(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid_{label}")
    return value


def unique(rows, label):
    if len(rows) != 1:
        raise ValueError(f"ambiguous_{label}")
    return rows[0]


def native(value):
    if isinstance(value, Fraction):
        return str(value)
    if isinstance(value, dict):
        return {key: native(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [native(item) for item in value]
    return value


def pin(path):
    path = Path(path)
    raw = path.read_bytes()
    return {"path": str(path.resolve()), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def read_pinned_bytes(reference):
    path = Path(reference["path"])
    raw = path.read_bytes()
    if len(raw) != reference["bytes"] or hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise ValueError("source_pin_mismatch")
    return raw


def read_pin(reference):
    return json.loads(read_pinned_bytes(reference))


def receipt_clock(receipt):
    for clock in ("wall_ns", "monotonic_ns"):
        before = integer(receipt["before"][clock], "before_" + clock)
        after = integer(receipt["after"][clock], "after_" + clock)
        if after < before:
            raise ValueError("receipt_clock_regressed")
    return {"before": receipt["before"], "after": receipt["after"]}


def parse_spot_metadata(body, market="BTC"):
    profile = instruments.instrument(market)
    base_label = profile.spot_asset.lower()
    metadata, contexts = body
    base = unique([row for row in metadata["tokens"] if row.get("tokenId") == profile.spot_token_id], base_label + "_identity")
    quote = unique([row for row in metadata["tokens"] if row.get("tokenId") == USDC_TOKEN_ID], "usdc_identity")
    pair = unique([row for row in metadata["universe"] if row["tokens"] == [base["index"], quote["index"]]], base_label + "_pair")
    index = integer(pair["index"], "spot_pair_index")
    if pair["name"] != "@" + str(index):
        raise ValueError("spot_pair_name_index_mismatch")
    context = unique([row for row in contexts if row.get("coin") == pair["name"]], base_label + "_context")
    for row in (base, quote):
        integer(row["szDecimals"], "spot_size_precision")
        integer(row["weiDecimals"], "spot_balance_precision")
    return {"base": base, "quote": quote, "pair": pair, "context": context,
            "source_time_ns": None, "source_age_known": False}


def parse_perpetual_metadata(body, receipt, market="BTC"):
    profile = instruments.instrument(market)
    metadata, contexts = body
    index = unique([i for i, row in enumerate(metadata["universe"]) if row["name"] == profile.market], market.lower() + "_perpetual")
    if len(metadata["universe"]) != len(contexts):
        raise ValueError("perpetual_context_alignment")
    instrument, context = metadata["universe"][index], contexts[index]
    integer(instrument["szDecimals"], "perpetual_size_precision")
    mark = exact(context["markPx"], "mark")
    oracle = exact(context["oraclePx"], "oracle")
    if min(mark, oracle) <= 0:
        raise ValueError("nonpositive_mark_or_oracle")
    funding = exact(context["funding"], "funding_estimate")
    table_id = integer(instrument["marginTableId"], "margin_table_id")
    if table_id == 0:
        raise ValueError("zero_margin_table_id")
    if table_id < 50:
        if integer(instrument["maxLeverage"], "maximum_leverage") != table_id:
            raise ValueError("implicit_margin_leverage_mismatch")
        # Native IDs below50 define a single tier at that maximum leverage.
        table = {"description": "Implicit single tier defined by native margin-table ID",
                 "marginTiers": [{"lowerBound": "0", "maxLeverage": table_id}]}
    else:
        table = unique([row[1] for row in metadata["marginTables"] if row[0] == table_id], market.lower() + "_margin_table")
    lower_bounds = [exact(tier["lowerBound"], "margin_tier") for tier in table["marginTiers"]]
    if not lower_bounds or lower_bounds[0] != 0 or lower_bounds != sorted(set(lower_bounds)):
        raise ValueError("invalid_margin_tier_bounds")
    for tier in table["marginTiers"]:
        if integer(tier["maxLeverage"], "maximum_leverage") == 0:
            raise ValueError("zero_maximum_leverage")
    return {"instrument": instrument, "context": context, "margin_table": table,
            "mark": mark, "oracle": oracle, "funding_estimate": funding,
            "receipt": receipt_clock(receipt), "source_time_ns": None, "source_age_known": False,
            "qualification": "Asset contexts have receipt clocks and no native source timestamp. Current oracle and funding estimates do not identify an earlier settlement payment."}


def parse_book(body, coin, receipt):
    if body.get("coin") != coin:
        raise ValueError("book_coin_mismatch")
    stamp = integer(body["time"], "book_time")
    clocks = receipt_clock(receipt)
    source_ns = stamp * MILLISECOND_NS
    if source_ns > clocks["after"]["wall_ns"]:
        raise ValueError("source_clock_after_receipt_under_aligned_utc")
    if not isinstance(body.get("levels"), list) or len(body["levels"]) != 2:
        raise ValueError("invalid_book_sides")
    sides = []
    for index, rows in enumerate(body["levels"]):
        levels = [(exact(row["px"], "price"), exact(row["sz"], "quantity")) for row in rows]
        if any(price <= 0 or quantity <= 0 for price, quantity in levels):
            raise ValueError("nonpositive_book_level")
        prices = [price for price, _ in levels]
        if prices != sorted(set(prices), reverse=index == 0):
            raise ValueError("unordered_or_duplicate_book_level")
        sides.append(levels)
    if sides[0] and sides[1] and sides[0][0][0] >= sides[1][0][0]:
        raise ValueError("crossed_or_locked_book")
    age = clocks["after"]["wall_ns"] - source_ns
    return {"coin": coin, "bids": sides[0], "asks": sides[1], "source_time_ms": stamp,
            "receipt": clocks, "source_age_at_receipt_ns_interval": [age - MILLISECOND_NS, age],
            "source_clock_assumption": "Aligned exchange and local UTC, with millisecond native timestamp precision."}


def funding_coverage(pages, start_ms, end_ms, market="BTC"):
    profile = instruments.instrument(market)
    by_time, conflicts, rejected = {}, {}, []
    duplicate_count = 0
    for page in pages:
        for row in page:
            try:
                stamp = integer(row["time"], "funding_time")
                if row["coin"] != profile.market or not start_ms <= stamp <= end_ms:
                    raise ValueError("funding_identity_or_range")
                exact(row["fundingRate"], "funding_rate")
                if stamp in by_time:
                    if by_time[stamp] != row:
                        conflicts.setdefault(stamp, [by_time[stamp]]).append(row)
                    else:
                        duplicate_count += 1
                else:
                    by_time[stamp] = row
            except (KeyError, TypeError, ValueError, ZeroDivisionError) as error:
                rejected.append({"row": row, "reason": str(error)})
    by_hour = {}
    for stamp, row in sorted(by_time.items()):
        hour = stamp // HOUR_MS * HOUR_MS
        by_hour.setdefault(hour, []).append(row)
    bad_hours = {stamp // HOUR_MS * HOUR_MS for stamp in conflicts}
    bad_hours.update(hour for hour, rows in by_hour.items() if len(rows) != 1)
    first_full = ((start_ms + HOUR_MS - 1) // HOUR_MS) * HOUR_MS
    full_end = (end_ms + 1) // HOUR_MS * HOUR_MS
    full_hours = list(range(first_full, full_end, HOUR_MS))
    valid_rows = [row for hour, rows in sorted(by_hour.items()) if hour not in bad_hours for row in rows]
    return {"rows": valid_rows, "start_ms": start_ms, "end_ms": end_ms,
            "identical_duplicates": duplicate_count, "conflicting_rows": conflicts,
            "ambiguous_hour_buckets": sorted(bad_hours), "rejected_rows": rejected,
            "complete_requested_hour_buckets": [hour for hour in full_hours if hour in by_hour and hour not in bad_hours],
            "missing_or_ambiguous_full_hour_buckets": [hour for hour in full_hours if hour not in by_hour or hour in bad_hours],
            "observed_hour_buckets": [hour for hour in sorted(by_hour) if hour not in bad_hours],
            "qualification": "Exact native payment timestamps are retained. Current-hour completeness and settlement oracle prices are separate from observed funding rows."}


def parse_funding_page(body):
    if not isinstance(body, list):
        raise ValueError("funding_not_array")
    return body


def parse_candles(rows, start_ms, end_ms, observed_wall_ns, market="BTC"):
    profile = instruments.instrument(market)
    return _parse_candles(rows, start_ms, end_ms, observed_wall_ns, profile.market)


def parse_spot_candles(rows, start_ms, end_ms, observed_wall_ns, coin):
    """Parse a native spot pair selected from verified spot metadata."""
    if not isinstance(coin, str) or not coin.startswith("@") or not coin[1:].isascii() or not coin[1:].isdecimal():
        raise ValueError("invalid_spot_candle_coin")
    if coin != "@" + str(int(coin[1:])):
        raise ValueError("invalid_spot_candle_coin")
    result = _parse_candles(rows, start_ms, end_ms, observed_wall_ns, coin)
    return {"coin": coin, **result}


def _parse_candles(rows, start_ms, end_ms, observed_wall_ns, coin):
    if not isinstance(rows, list):
        raise ValueError("candles_not_array")
    accepted, conflicts, rejected = {}, {}, []
    receipt_cutoff = observed_wall_ns // (HOUR_MS * MILLISECOND_NS) * HOUR_MS
    cutoff = min(receipt_cutoff, end_ms // HOUR_MS * HOUR_MS)
    for row in rows:
        try:
            stamp = integer(row["t"], "candle_open")
            if stamp % HOUR_MS or not start_ms <= stamp <= end_ms or row["s"] != coin or row["i"] != "1h":
                raise ValueError("candle_identity_or_range")
            if row["T"] != stamp + HOUR_MS - 1:
                raise ValueError("candle_close_time")
            prices = [exact(row[key], "candle_price") for key in ("l", "o", "c", "h")]
            low, opening, close, high = prices
            if low <= 0 or not low <= min(opening, close) <= max(opening, close) <= high:
                raise ValueError("candle_ohlc")
            if exact(row["v"], "candle_volume") < 0:
                raise ValueError("negative_candle_volume")
            integer(row["n"], "candle_trade_count")
            if stamp in accepted and accepted[stamp] != row:
                conflicts.setdefault(stamp, [accepted[stamp]]).append(row)
            accepted[stamp] = row
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as error:
            rejected.append({"row": row, "reason": str(error)})
    for stamp in conflicts:
        accepted.pop(stamp, None)
    closed = [row for stamp, row in sorted(accepted.items()) if stamp < cutoff]
    partial = [row for stamp, row in sorted(accepted.items()) if stamp >= cutoff]
    last_closed_exclusive = min(cutoff, ((end_ms // HOUR_MS) + 1) * HOUR_MS)
    return {"completed_rows": closed, "partial_rows": partial, "completion_cutoff_ms": cutoff,
            "receipt_hour_cutoff_ms": receipt_cutoff, "request_end_ms": end_ms,
            "missing_completed_hours": [hour for hour in range(start_ms, last_closed_exclusive, HOUR_MS) if hour not in accepted],
            "conflicting_hours": sorted(conflicts), "conflicting_rows": conflicts, "rejected_rows": rejected,
            "zero_activity_hours": [stamp for stamp, row in accepted.items() if exact(row["v"], "volume") == 0 or row["n"] == 0],
            "qualification": "Completed trade candles and current partial candles are separate observations. Oracle and mark containment are modeling assumptions. Later captures can revise either candle class."}
