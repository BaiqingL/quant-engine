"""One weekly long/cash rule, evaluated on verified public spot archives.

Bar opens with adverse price adjustments are execution assumptions, not fills.
Historical evidence cannot establish prospective profitability or venue access.
"""
from __future__ import annotations

import argparse
import calendar
import csv
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import zipfile

HOUR = 3600
DAY = 86400
WEEK = 7 * DAY
CAPITAL = Decimal("10000")
FEE = Decimal("0.001")
REGISTRATION_SHA256 = "310221013f34dd5958cb366ccd5742d7e3d8b0e00e590583a291c9eefe26cef4"
AMENDMENT_SHA256 = "ddba67cd781d65950491e30eaad603266722a9b022637d5b5af15266170ce958"
SLIPPAGE = {"base": Decimal("0.0005"), "stress": Decimal("0.0025")}
ARCHIVE_START = 1606780800  # 2020-12-01 UTC
ARCHIVE_END = 1793491200  # 2026-11-01 UTC
MICROSECOND_START = 1735689600  # Binance spot archive format changed 2025-01-01.
PERIODS = {
    "development": (1609459200, 1704067200),  # 2021-01-01 through 2024-01-01 exclusive
    "later_historical": (1704067200, ARCHIVE_END),
}
METHOD = {
    "version": "solusdt-weekly-long-cash-v1",
    "market": "Binance SOLUSDT spot; research data venue only",
    "signal": "At Monday00:00UTC: close of Sunday23h bar divided by close168h earlier minus1; long iff strictly positive, otherwise cash.",
    "execution": "Monday01:00UTC bar open, adverse price adjustment plus fee; same target retains units without rebalance or weekly roundtrip.",
    "sizing": "Spend all available cash including fee at a long transition; unrounded hypothetical units. No borrowing, shorting or funding.",
    "initial_capital_quote_units": "10000",
    "fee_fraction_per_fill": "0.001",
    "slippage_fraction_per_fill": {key: str(value) for key, value in SLIPPAGE.items()},
    "periods": {key: list(value) for key, value in PERIODS.items()},
    "period_boundaries": "Separate cash-funded experiments; warmup may precede each period, positions do not. Liquidate at open of last included hour, determined before data inspection.",
    "controls": "Cash and buy-and-hold use identical period, first Monday01:00 start, terminal liquidation and costs. Buy-and-hold buys once at first scheduled execution.",
    "marks": "Hourly closes after any scheduled open execution; terminal mark is liquidation at predetermined final-hour open. Drawdown is sampled, not an intrahour worst loss.",
    "missing": "Require exact complete hourly grid, unique timestamps, valid OHLCV and checksum-verified archives. No interpolation, substituted market or shortened date window.",
    "selection": "One7day sign rule; no lookback, threshold, direction, date, fee or asset optimization. Development and later historical periods reported separately; no tuning between them.",
    "limitations": "Historical pilot, not untouched prospective validation. SOL and venue are selected today; bars lack historical executable depth, spreads, availability and lot/minimum rules. Fee and adverse adjustment are fixed scenarios, not reconstructed historical charges. USDT is the quote unit, not guaranteed USD. No execution service, account or order is created.",
}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def read_regular(path, maximum):
    path = Path(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= maximum:
            raise ValueError("invalid_input_file")
        raw = source.read(maximum + 1)
        after = os.fstat(source.fileno())
    current = path.stat()
    identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
    if len(raw) > maximum or identity(info) != identity(after) or identity(after) != identity(current):
        raise ValueError("input_changed_or_oversized")
    return raw


def strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result
    def bad(_):
        raise ValueError("nonfinite_json")
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=bad)


def number(value, *, positive=False):
    if not isinstance(value, str) or not 0 < len(value) <= 80:
        raise ValueError("invalid_decimal")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise ValueError("invalid_decimal") from None
    if (not result.is_finite() or result < 0 or (positive and result == 0)
            or (result != 0 and not -30 <= result.adjusted() <= 20)):
        raise ValueError("invalid_decimal")
    return Decimal(0) if result == 0 else result


def months():
    for year in range(2020, 2027):
        for month in range(1, 13):
            if (2020, 12) <= (year, month) <= (2026, 10):
                yield f"{year:04d}-{month:02d}"


def decode_archive(raw, month, missing_hours=(), invalid_clock_hours=()):
    year, month_number = map(int, month.split("-"))
    start = calendar.timegm((year, month_number, 1, 0, 0, 0))
    count = calendar.monthrange(year, month_number)[1] * 24
    multiplier = 1_000_000 if start >= MICROSECOND_START else 1000
    expected_name = f"SOLUSDT-1h-{month}.csv"
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) != 1 or entries[0].filename != expected_name or not 0 < entries[0].file_size <= 2 * 1024 * 1024:
            raise ValueError("invalid_archive_members")
        content = archive.read(entries[0]).decode("utf-8")
    rows = list(csv.reader(io.StringIO(content)))
    complete = set(range(start, start+count*HOUR, HOUR))
    expected = sorted(complete-set(missing_hours))
    allowed_invalid = complete & set(invalid_clock_hours)
    if len(rows) != len(expected):
        raise ValueError("incomplete_month")
    result = {}
    for index, row in enumerate(rows):
        if len(row) != 12:
            raise ValueError("invalid_candle_columns")
        stamp = expected[index]
        if (not row[0].isdigit() or not row[6].isdigit()
                or int(row[0]) != stamp * multiplier):
            raise ValueError("candle_clock_gap_duplicate_or_unit_mismatch")
        clock_valid = int(row[6]) == (stamp+HOUR)*multiplier-1
        if clock_valid == (stamp in allowed_invalid):
            raise ValueError("unexpected_close_clock_or_changed_quarantine")
        op, high, low, close = (number(value, positive=True) for value in row[1:5])
        volume, quote_volume, taker_volume, taker_quote = (number(row[i]) for i in (5, 7, 9, 10))
        if not low <= min(op, close) <= max(op, close) <= high:
            raise ValueError("invalid_ohlc_order")
        if not row[8].isdigit() or int(row[8]) > 10**12 or taker_volume > volume or taker_quote > quote_volume:
            raise ValueError("invalid_trade_volume")
        if (volume == 0) != (int(row[8]) == 0):
            raise ValueError("inconsistent_trade_count")
        if stamp not in allowed_invalid:
            result[stamp] = dict(open=op, high=high, low=low, close=close, volume=volume)
    return result


def load_amendment(path):
    raw = read_regular(path, 1024*1024)
    if sha(raw) != AMENDMENT_SHA256:
        raise ValueError("amendment_hash_mismatch")
    amendment = strict_json(raw)
    amendment["_artifact_sha256"] = sha(raw)
    return amendment


def load_manifest(path, amendment=None):
    raw = read_regular(path, 1024 * 1024)
    manifest = strict_json(raw)
    missing, invalid = set(), set()
    if amendment is not None:
        if (amendment.get("_artifact_sha256") != AMENDMENT_SHA256
                or amendment.get("original_manifest_sha256") != sha(raw)
                or amendment.get("original_registration_sha256") != REGISTRATION_SHA256):
            raise ValueError("amended_input_identity_mismatch")
        missing = set(amendment["missing_hour_epochs"])
        invalid = set(amendment["invalid_close_clock_hour_epochs"])
        if missing & invalid:
            raise ValueError("overlapping_missing_and_invalid_inventory")
    if manifest.get("schema") != "solusdt-hourly-archives-v1":
        raise ValueError("invalid_manifest_schema")
    if (manifest.get("complete") is not True or manifest.get("status") != "complete"
            or manifest.get("symbol") != "SOLUSDT" or manifest.get("market") != "spot"
            or manifest.get("interval") != "1h"
            or manifest.get("registration_sha256") != REGISTRATION_SHA256):
        raise ValueError("incomplete_or_mismatched_manifest")
    files = manifest.get("files")
    expected = list(months())
    if not isinstance(files, list) or [row.get("month") for row in files] != expected:
        raise ValueError("unexpected_month_inventory")
    bars = {}
    identities = []
    for row in files:
        zipped = read_regular(row["zip_path"], 2 * 1024 * 1024)
        checksum = read_regular(row["checksum_path"], 4096)
        parts = checksum.decode("ascii").strip().split()
        if (sha(zipped) != row["zip_sha256"] or sha(checksum) != row["checksum_sha256"]
                or len(parts) != 2 or parts[0].lower() != sha(zipped)
                or parts[1].lstrip("*") != f"SOLUSDT-1h-{row['month']}.zip"):
            raise ValueError("archive_checksum_mismatch")
        decoded = decode_archive(zipped, row["month"], missing, invalid)
        if bars.keys() & decoded.keys():
            raise ValueError("overlapping_archives")
        bars.update(decoded)
        identities.append(dict(month=row["month"], zip_sha256=sha(zipped), checksum_sha256=sha(checksum)))
    if set(bars) != set(range(ARCHIVE_START, ARCHIVE_END, HOUR))-missing-invalid:
        raise ValueError("incomplete_full_grid")
    return bars, dict(manifest_sha256=sha(raw), files=identities,
                      candle_count=len(bars), start_epoch=ARCHIVE_START,
                      end_exclusive_epoch=ARCHIVE_END,
                      coverage_mode="explicit_v3_amendment" if amendment else "strict_original_v2",
                      coverage_amendment_sha256=amendment["_artifact_sha256"] if amendment else None,
                      source_missing_hour_epochs=sorted(missing),
                      quarantined_invalid_clock_hour_epochs=sorted(invalid),
                      registration_sha256=manifest.get("registration_sha256"))


def schedule(start, end):
    day = start - start % DAY
    if day < start:
        day += DAY
    while datetime.fromtimestamp(day, timezone.utc).weekday() != 0:
        day += DAY
    return list(range(day, end - HOUR, WEEK))


def preflight_period(bars, start, end, allow_missing_marks=False):
    decisions = schedule(start, end)
    required = set(range(start, end, HOUR)) if not allow_missing_marks else {
        at for at in range(start, end, HOUR) if (at+HOUR) % DAY == 0}
    required.add(end-HOUR)
    required.update(t-HOUR for t in decisions)
    required.update(t-HOUR-WEEK for t in decisions)
    required.update(t+HOUR for t in decisions if t+HOUR < end-HOUR)
    if not required.issubset(bars):
        raise ValueError("missing_required_bar")


def _simulate(bars, start, end, policy, slippage, fee, allow_missing_marks=False):
    if policy not in {"momentum", "buy_hold", "cash"}:
        raise ValueError("invalid_policy")
    if start % HOUR or end % HOUR or end <= start + HOUR:
        raise ValueError("invalid_period")
    if not Decimal(0) <= slippage < 1 or not Decimal(0) <= fee < 1:
        raise ValueError("invalid_cost")
    decisions = schedule(start, end)
    terminal = end - HOUR
    preflight_period(bars, start, end, allow_missing_marks)
    plans = {}
    for decision in decisions:
        execution = decision + HOUR
        if execution >= terminal:
            continue
        recent = bars[decision-HOUR]["close"]
        prior = bars[decision-HOUR-WEEK]["close"]
        past_return = recent / prior - 1
        plans[execution] = dict(decision_epoch=decision, execution_epoch=execution,
                                signal_return=str(past_return),
                                signal_reference_close_epoch=decision-WEEK,
                                signal_latest_close_epoch=decision,
                                target_long=past_return > 0 if policy == "momentum" else policy == "buy_hold")
    cash, units = CAPITAL, Decimal(0)
    ledger, marks, signals = [], [], []
    boundary_equity = {start: CAPITAL}
    fees, turnover = Decimal(0), Decimal(0)
    peak, max_drawdown = CAPITAL, Decimal(0)
    entry_cost = None
    roundtrips = []
    held_hours = 0
    missing_marks = []

    def trade(at, buy, reason):
        nonlocal cash, units, fees, turnover, entry_cost
        reference = bars[at]["open"]
        price = reference * (1 + slippage if buy else 1 - slippage)
        if bars[at]["volume"] <= 0:
            raise ValueError("execution_bar_has_no_trades")
        if buy:
            before = cash
            quantity = cash / (price * (1 + fee))
            notional = quantity * price
            cost = notional * fee
            units = quantity
            cash = Decimal(0)
            entry_cost = before
        else:
            quantity = units
            notional = quantity * price
            cost = notional * fee
            cash += notional - cost
            units = Decimal(0)
            roundtrips.append(dict(exit_epoch=at, net_pnl=str(notional-cost-entry_cost),
                                   return_fraction=str((notional-cost)/entry_cost-1)))
            entry_cost = None
        fees += cost
        turnover += notional
        ledger.append(dict(epoch=at, side="buy" if buy else "sell", reason=reason,
                           reference_open=str(reference), assumed_price=str(price),
                           quantity=str(quantity), notional=str(notional), fee=str(cost),
                           cash_after=str(cash), units_after=str(units)))

    for at in range(start, end, HOUR):
        if at not in bars:
            held_hours += bool(units)
            missing_marks.append(dict(hour_open_epoch=at, units=str(units), cash=str(cash),
                                      equity=None if units else str(cash), price=None))
            continue
        if at == terminal:
            if units:
                trade(at, False, "predetermined_terminal_liquidation")
            equity = cash
        else:
            if at in plans:
                plan = plans[at]
                plan["units_before"] = str(units)
                if plan["target_long"] and not units:
                    trade(at, True, "weekly_target_long")
                    plan["action"] = "buy"
                elif not plan["target_long"] and units:
                    trade(at, False, "weekly_target_cash")
                    plan["action"] = "sell"
                else:
                    plan["action"] = "hold_units" if units else "stay_cash"
                plan["units_after"] = str(units)
                signals.append(plan)
            held_hours += bool(units)
            equity = cash + units * bars[at]["close"]
        peak = max(peak, equity)
        max_drawdown = min(max_drawdown, equity / peak - 1)
        stamp = at if at == terminal else at + HOUR
        if stamp % WEEK == 4 * DAY or at == terminal:
            # Unix epoch Thursday: Monday00 is day4 modulo7. Terminal
            # liquidation replaces a coincident pre-liquidation mark.
            boundary_equity[stamp] = equity
        if at == terminal or (at + HOUR) % DAY == 0:
            marks.append(dict(epoch=at if at == terminal else at+HOUR,
                              equity=str(equity), cash=str(cash), units=str(units),
                              kind="terminal_liquidation" if at == terminal else "daily_close"))
    previous_at, previous_equity = start, CAPITAL
    weekly = []
    for stamp, equity in sorted(boundary_equity.items()):
        if stamp == start:
            continue
        weekly.append(dict(start_epoch=previous_at, end_epoch=stamp,
                           complete_calendar_week=stamp-previous_at == WEEK,
                           hourly_price_path_complete=not any(previous_at <= row["hour_open_epoch"] < stamp for row in missing_marks),
                           return_fraction=str(equity/previous_equity-1)))
        previous_at, previous_equity = stamp, equity
    annual_last = {}
    daily_peak, daily_drawdown = CAPITAL, Decimal(0)
    for mark in marks:
        year = datetime.fromtimestamp(mark["epoch"]-1, timezone.utc).year
        annual_last[year] = mark
        equity = Decimal(mark["equity"])
        daily_peak = max(daily_peak, equity)
        daily_drawdown = min(daily_drawdown, equity/daily_peak-1)
    annual, prior_equity, prior_stamp = [], CAPITAL, start
    for year, mark in sorted(annual_last.items()):
        equity = Decimal(mark["equity"])
        year_start = calendar.timegm((year, 1, 1, 0, 0, 0))
        next_year = calendar.timegm((year+1, 1, 1, 0, 0, 0))
        annual.append(dict(year=year, start_epoch=prior_stamp, final_mark_epoch=mark["epoch"],
                           complete_calendar_year=prior_stamp == year_start and mark["epoch"] == next_year,
                           hourly_price_path_complete=not any(prior_stamp <= row["hour_open_epoch"] < mark["epoch"] for row in missing_marks),
                           starting_equity=str(prior_equity), ending_equity=str(equity),
                           return_fraction=str(equity/prior_equity-1)))
        prior_equity, prior_stamp = equity, mark["epoch"]
    complete_week_returns = [Decimal(row["return_fraction"]) for row in weekly if row["complete_calendar_week"]]
    return dict(policy=policy, start_epoch=start, end_exclusive_epoch=end,
                terminal_execution_epoch=terminal, initial_quote_units=str(CAPITAL),
                final_quote_units=str(cash), net_pnl_quote_units=str(cash-CAPITAL),
                total_return_fraction=str(cash/CAPITAL-1), fees_quote_units=str(fees),
                gross_traded_notional=str(turnover), fill_assumptions=len(ledger),
                closed_roundtrips=len(roundtrips), positive_roundtrips=sum(Decimal(t["net_pnl"]) > 0 for t in roundtrips),
                sampled_max_drawdown_fraction=str(max_drawdown),
                daily_marked_max_drawdown_fraction=str(daily_drawdown),
                hourly_price_path_complete=not missing_marks,
                missing_price_hours=len(missing_marks),
                unknown_equity_hours=sum(row["equity"] is None for row in missing_marks),
                missing_hour_records=missing_marks,
                sampled_drawdown_interpretation="Observed marks only; unknown held-price hours are omitted without carrying prices forward. Loss magnitude is a lower bound on full-path drawdown; no intrahour risk guarantee.",
                exposed_hours=held_hours, modeled_hours=(end-start)//HOUR-1,
                terminal_units=str(units), signals=signals, ledger=ledger,
                roundtrips=roundtrips, daily_marks=marks, calendar_years=annual,
                weekly_return_intervals=weekly,
                worst_calendar_week_return_fraction=str(min(complete_week_returns)) if complete_week_returns else None)


def simulate(bars, start, end, policy, slippage, fee=FEE, *, allow_missing_marks=False):
    with localcontext() as context:
        context.prec = 40
        return _simulate(bars, start, end, policy, slippage, fee, allow_missing_marks)


def annotate_coverage(result, provenance):
    source_missing = set(provenance.get("source_missing_hour_epochs", []))
    quarantined = set(provenance.get("quarantined_invalid_clock_hour_epochs", []))
    counts = {"source_missing": 0, "quarantined_invalid_close_clock": 0}
    for row in result["missing_hour_records"]:
        stamp = row["hour_open_epoch"]
        if stamp in source_missing:
            reason = "source_missing"
        elif stamp in quarantined:
            reason = "quarantined_invalid_close_clock"
        else:
            raise ValueError("unregistered_missing_mark")
        row["reason"] = reason
        counts[reason] += 1
    result.update(missing_price_hours_by_kind=counts,
                  usable_price_mark_hours=result["modeled_hours"]-result["missing_price_hours"],
                  known_cash_only_equity_hours=result["modeled_hours"]-result["exposed_hours"],
                  known_cash_gap_hours=result["missing_price_hours"]-result["unknown_equity_hours"],
                  equity_path_complete=result["unknown_equity_hours"] == 0,
                  mark_count_definition="Hourly holding marks exclude the separately reported terminal liquidation mark.")
    for row in result["weekly_return_intervals"]+result["calendar_years"]:
        right = row.get("end_epoch", row.get("final_mark_epoch"))
        row["equity_path_complete"] = not any(row["start_epoch"] <= item["hour_open_epoch"] < right
            and item["equity"] is None for item in result["missing_hour_records"])
    return result


def analyze(bars, provenance, registration_hash):
    if registration_hash != REGISTRATION_SHA256 or provenance.get("registration_sha256") != registration_hash:
        raise ValueError("registration_manifest_mismatch")
    periods = {}
    amended = provenance.get("coverage_mode") == "explicit_v3_amendment"
    if amended and provenance.get("coverage_amendment_sha256") != AMENDMENT_SHA256:
        raise ValueError("amendment_provenance_mismatch")
    # Check BOTH periods and ALL possible execution/reference/calendar marks
    # before computing any signal, including times when a later target is cash.
    for start, end in PERIODS.values():
        preflight_period(bars, start, end, amended)
    for name, (start, end) in PERIODS.items():
        scenarios = {}
        for cost_name, slippage in SLIPPAGE.items():
            policies = {policy: annotate_coverage(simulate(bars, start, end, policy, slippage, allow_missing_marks=amended), provenance)
                        for policy in ("momentum", "buy_hold", "cash")}
            momentum = Decimal(policies["momentum"]["total_return_fraction"])
            benchmark = Decimal(policies["buy_hold"]["total_return_fraction"])
            scenarios[cost_name] = dict(policies=policies,
                                       momentum_minus_buy_hold_terminal_return=str(momentum-benchmark))
        periods[name] = scenarios
    return dict(method=METHOD, method_sha256=sha(canonical(METHOD)),
                original_method_retained_verbatim=True,
                coverage_amendment_sha256=provenance.get("coverage_amendment_sha256"),
                coverage_interpretation="Original full-grid v2 validation failed. Explicit v3 amendment permits only the pinned missing/invalid interior marks; fixed strategy, execution and calendar endpoints remain mandatory." if amended else "Original strict full-grid contract.",
                registration_sha256=registration_hash,
                implementation_sha256=sha(Path(__file__).read_bytes()),
                provenance=provenance, periods=periods,
                interpretation="Historical bar-based pilot only. Fixed assumptions do not prove executable fills, actual fees, future profit, or incremental alpha. No parameter search or strategy promotion. Quote unit is USDT. Periods are separately funded, not one continuous portfolio.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--registration", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--coverage-amendment", type=Path)
    args = parser.parse_args(argv)
    try:
        registration_hash = sha(read_regular(args.registration, 1024*1024))
        amendment = load_amendment(args.coverage_amendment) if args.coverage_amendment else None
        bars, provenance = load_manifest(args.manifest, amendment)
        report = analyze(bars, provenance, registration_hash)
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2, allow_nan=False)
            output.write("\n")
    except (ValueError, OSError, KeyError, zipfile.BadZipFile, UnicodeError) as error:
        print(f"weekly_pilot_failed: {type(error).__name__}: {error}")
        return 2
    print(json.dumps(dict(output=str(args.output.resolve()), method_sha256=report["method_sha256"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
