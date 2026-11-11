"""Offline BTC SMA200 study. Actual inputs require a reviewed source receipt.

Validation reports identities and coverage only. Evaluation uses adverse hourly
trade-price proxies; it does not establish executable fills or future profits.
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
import re
import stat
import zipfile
import zlib

HOUR, DAY, WEEK = 3600, 86400, 604800
LOOKBACK = 200
CAPITAL, FEE = Decimal("10000"), Decimal("0.001")
SLIPPAGE = {"base": Decimal("0.0005"), "stress": Decimal("0.0025")}
REGISTRATION_SHA256 = "dc60a76b5599da9ee4a81134a7ecbd3bd1d41d4dbeafdbff53120e3bcfb818fa"
SCHEMA = "btcusdt-sma200-hourly-archives-v1"
BASE_URL = "https://data.binance.vision/data/spot/monthly/klines/BTCUSDT/1h/"
ARCHIVE_START, ARCHIVE_END = 1527811200, 1793491200
MICROSECOND_START = 1735689600
PERIODS = {
    "historical_development": (1546300800, 1640995200),
    "later_historical_validation": (1640995200, ARCHIVE_END),
}
MAX_BYTES = 2 * 1024 * 1024


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def read_regular(path, maximum):
    path = Path(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= maximum:
            raise ValueError("invalid_input_file")
        raw = source.read(maximum + 1)
        after = os.fstat(source.fileno())
    identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    if (len(raw) != before.st_size or len(raw) > maximum or identity(before) != identity(after)
            or identity(after) != identity(path.lstat())):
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
    def nonfinite(_):
        raise ValueError("nonfinite_json")
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=nonfinite)


def number(value, *, positive=False):
    if not isinstance(value, str) or not 0 < len(value) <= 80:
        raise ValueError("invalid_decimal")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise ValueError("invalid_decimal") from None
    if (not result.is_finite() or result < 0 or (positive and result == 0)
            or (result and not -30 <= result.adjusted() <= 20)):
        raise ValueError("invalid_decimal")
    return result if result else Decimal(0)


def integer(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,24}", value):
        raise ValueError("invalid_integer")
    return int(value)


def months():
    return tuple(f"{y:04d}-{m:02d}" for y in range(2018, 2027) for m in range(1, 13)
                 if "2018-06" <= f"{y:04d}-{m:02d}" <= "2026-10")


def decode_archive(raw, month):
    """Parse one month without computing any signal, price change or return."""
    year, month_number = map(int, month.split("-"))
    start = calendar.timegm((year, month_number, 1, 0, 0, 0))
    end = start + calendar.monthrange(year, month_number)[1] * DAY
    multiplier = 1_000_000 if start >= MICROSECOND_START else 1000
    expected = f"BTCUSDT-1h-{month}.csv"
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) != 1 or entries[0].filename != expected:
            raise ValueError("invalid_archive_members")
        entry = entries[0]
        if (entry.is_dir() or entry.flag_bits & 1 or not 0 < entry.file_size <= MAX_BYTES
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise ValueError("invalid_archive_member_bounds")
        with archive.open(entry) as member:
            content = member.read(MAX_BYTES + 1)
        if len(content) != entry.file_size or len(content) > MAX_BYTES:
            raise ValueError("invalid_archive_inflation")
    bars, quarantined, seen = {}, [], set()
    previous = start - HOUR
    for row_number, row in enumerate(csv.reader(io.StringIO(content.decode("utf-8"))), 1):
        # Identity errors are global failures, including identities of bad rows.
        try:
            native = integer(row[0])
        except (ValueError, IndexError):
            raise ValueError("ambiguous_hour_identity") from None
        if native % (multiplier * HOUR):
            raise ValueError("noncanonical_open_identity_or_unit")
        at = native // multiplier
        if not start <= at < end or at <= previous:
            raise ValueError("duplicate_reordered_out_of_range_or_wrong_unit")
        seen.add(at)
        previous = at
        try:
            if len(row) != 12:
                raise ValueError("invalid_column_count")
            if integer(row[6]) != (at + HOUR) * multiplier - 1:
                raise ValueError("noncanonical_close_clock")
            op, high, low, close = (number(v, positive=True) for v in row[1:5])
            if not low <= min(op, close) <= max(op, close) <= high:
                raise ValueError("incoherent_ohlc")
            volume, quote, taker, taker_quote = (number(row[i]) for i in (5, 7, 9, 10))
            count = integer(row[8])
            bars[at] = dict(open=op, high=high, low=low, close=close, volume=volume,
                            quote_volume=quote, taker_volume=taker,
                            taker_quote_volume=taker_quote, trades=count)
        except ValueError as error:
            quarantined.append(dict(month=month, row_number=row_number,
                                    hour_open_epoch=at, reason=str(error)))
    return bars, dict(month=month, row_count=len(seen), usable_rows=len(bars),
                      csv_sha256=sha(content), csv_bytes=len(content),
                      native_timestamp_unit="microseconds" if multiplier == 1_000_000 else "milliseconds",
                      missing_hour_epochs=sorted(set(range(start, end, HOUR)) - seen),
                      quarantined_rows=quarantined)


def load_manifest(path):
    raw = read_regular(path, 2 * 1024 * 1024)
    manifest = strict_json(raw)
    if (manifest.get("schema") != SCHEMA or manifest.get("complete") is not True
            or manifest.get("status") != "complete" or manifest.get("symbol") != "BTCUSDT"
            or manifest.get("market") != "spot" or manifest.get("interval") != "1h"
            or manifest.get("registration_sha256") != REGISTRATION_SHA256):
        raise ValueError("incomplete_or_mismatched_manifest")
    expected = list(months())
    files = manifest.get("files")
    if (not isinstance(files, list) or [r.get("month") for r in files] != expected
            or manifest.get("expected_months") != expected):
        raise ValueError("unexpected_month_inventory")
    if manifest.get("input_range") != dict(start_inclusive_utc="2018-06-01T00:00:00Z",
            end_exclusive_utc="2026-11-01T00:00:00Z", first_month="2018-06", last_month="2026-10"):
        raise ValueError("input_range_mismatch")
    bars, audits, identities, total_bytes = {}, [], [], 0
    for row in files:
        name = f"BTCUSDT-1h-{row['month']}.zip"
        if row.get("zip_url") != BASE_URL + name or row.get("checksum_url") != BASE_URL + name + ".CHECKSUM":
            raise ValueError("source_url_mismatch")
        zipped = read_regular(row["zip_path"], MAX_BYTES)
        checksum = read_regular(row["checksum_path"], 1024)
        total_bytes += len(zipped) + len(checksum)
        if total_bytes > 33554432:
            raise ValueError("total_input_byte_limit")
        match = re.fullmatch(r"([a-fA-F0-9]{64})[ \t]+\*?" + re.escape(name) + r"[\r\n]*",
                             checksum.decode("ascii"))
        if (not match or match[1].lower() != sha(zipped) or row.get("zip_sha256") != sha(zipped)
                or row.get("checksum_sha256") != sha(checksum) or row.get("zip_bytes") != len(zipped)):
            raise ValueError("archive_checksum_mismatch")
        decoded, audit = decode_archive(zipped, row["month"])
        if (row.get("csv_member") != name[:-4] + ".csv" or row.get("csv_bytes") != audit["csv_bytes"]
                or row.get("csv_sha256") != audit["csv_sha256"]
                or row.get("native_timestamp_unit") != audit["native_timestamp_unit"]):
            raise ValueError("csv_metadata_mismatch")
        if bars.keys() & decoded.keys():
            raise ValueError("overlapping_archives")
        bars.update(decoded)
        audits.append(audit)
        identities.append({k: row[k] for k in ("month", "zip_sha256", "checksum_sha256", "csv_sha256", "native_timestamp_unit")})
    missing = [at for audit in audits for at in audit["missing_hour_epochs"]]
    quarantine = [r for audit in audits for r in audit["quarantined_rows"]]
    absent = set(missing) | {r["hour_open_epoch"] for r in quarantine}
    if set(bars) != set(range(ARCHIVE_START, ARCHIVE_END, HOUR)) - absent:
        raise ValueError("inconsistent_gap_inventory")
    return bars, dict(manifest_sha256=sha(raw), registration_sha256=REGISTRATION_SHA256,
                      downloader_sha256=manifest.get("downloader_sha256"), files=identities,
                      source_missing_hour_epochs=missing, quarantined_rows=quarantine,
                      archive_audits=audits, usable_candle_count=len(bars),
                      archive_start_epoch=ARCHIVE_START, archive_end_exclusive_epoch=ARCHIVE_END)


def schedule(start, end):
    if start % DAY or end % DAY or end <= start:
        raise ValueError("invalid_daily_period")
    return range(start, end, DAY)


def execution_lookup(bars, references):
    if references is None:
        return {}
    from research.btc_trend.execution_reference import validate_lookup
    return validate_lookup(bars, references)


def preflight_period(bars, start, end, *, execution_references=None):
    overrides = execution_lookup(bars, execution_references)
    references, executions = set(), {end - HOUR}
    for decision in schedule(start, end):
        references.update(decision - HOUR - k * DAY for k in range(LOOKBACK))
        executions.add(decision + HOUR)
    # Every daily close includes all Monday/week and year boundary marks.
    reports = set(range(start + DAY - HOUR, end, DAY))
    required = references | executions | reports
    # A separate minute OPEN may satisfy an execution role only. Signals and
    # reporting marks still require the original valid hourly series.
    missing = sorted(((references | reports) - bars.keys())
                     | (executions - bars.keys() - overrides.keys()))
    inactive = sorted(at for at in (references | executions) & bars.keys()
                      if bars[at]["volume"] <= 0 or bars[at]["trades"] <= 0)
    return dict(passed=not missing and not inactive, start_epoch=start, end_exclusive_epoch=end,
                theoretical_decision_count=len(schedule(start, end)),
                mandatory_unique_hour_count=len(required), signal_reference_hour_count=len(references),
                potential_execution_hour_count=len(executions), reporting_hour_count=len(reports),
                missing_required_hour_epochs=missing, inactive_required_hour_epochs=inactive)


def preflight(bars, periods=None, *, execution_references=None):
    checks = {name: preflight_period(bars, start, end, execution_references=execution_references)
              for name, (start, end) in (PERIODS if periods is None else periods).items()}
    return dict(passed=all(r["passed"] for r in checks.values()), periods=checks,
                scope="Coverage and activity only; no signals, rankings, returns or price aggregates.")


def signal(bars, decision):
    refs = [decision - HOUR - k * DAY for k in range(LOOKBACK)]
    # Inputs have <=80 characters and adjusted exponents in [-30,20]. This
    # precision preserves their exact sum/product, independently of ledger precision.
    with localcontext() as context:
        context.prec = 200
        recent = bars[refs[0]]["close"]
        total = sum((bars[at]["close"] for at in refs), Decimal(0))
        target = LOOKBACK * recent > total
    return dict(latest_reference_hour_epoch=refs[0], oldest_reference_hour_epoch=refs[-1],
                reference_count=LOOKBACK, latest_daily_close=str(recent),
                sum_daily_closes=str(total), signal_target_long=target)


def simulate(bars, start, end, policy, slippage, fee=FEE, *, gap_reasons=None,
             execution_references=None, signal_policy=None, signal_policy_label=None):
    """Pure synthetic-testable ledger; actual-data CLI uses the separate freeze gate."""
    if policy not in {"sma200", "buy_hold", "cash"}:
        raise ValueError("invalid_policy")
    if not Decimal(0) <= slippage < 1 or not Decimal(0) <= fee < 1:
        raise ValueError("invalid_cost")
    if signal_policy is not None:
        if (policy != "sma200" or not callable(signal_policy)
                or not isinstance(signal_policy_label, str) or not signal_policy_label.strip()
                or signal_policy_label in {"sma200", "buy_hold", "cash"}):
            raise ValueError("invalid_signal_policy")
    elif signal_policy_label is not None:
        raise ValueError("signal_policy_label_without_policy")
    overrides = execution_lookup(bars, execution_references)
    if not preflight_period(bars, start, end, execution_references=overrides)["passed"]:
        raise ValueError("required_coverage_failed")
    with localcontext() as context:
        context.prec = 50
        return _simulate(bars, start, end, policy, slippage, fee, gap_reasons or {}, overrides,
                         signal_policy=signal_policy, signal_policy_label=signal_policy_label)


def _simulate(bars, start, end, policy, slippage, fee, gap_reasons, execution_references,
              *, signal_policy=None, signal_policy_label=None):
    terminal = end - HOUR
    plans = {}
    for decision in schedule(start, end):
        item = signal(bars, decision)
        item.update(decision_epoch=decision, execution_epoch=decision + HOUR,
                    target_long=item["signal_target_long"] if policy == "sma200" else policy == "buy_hold")
        plans[decision + HOUR] = item
    cash, units, fees, turnover = CAPITAL, Decimal(0), Decimal(0), Decimal(0)
    ledger, signals, daily, missing, roundtrips = [], [], [], [], []
    weekly_boundaries = {start: CAPITAL}
    peak, drawdown, held_hours, entry_cost = CAPITAL, Decimal(0), 0, None

    def trade(at, buy, reason):
        nonlocal cash, units, fees, turnover, entry_cost
        reference = execution_references[at]["open"] if at in execution_references else bars[at]["open"]
        price = reference * (1 + slippage if buy else 1 - slippage)
        if buy:
            entry_cost = cash
            quantity = cash / (price * (1 + fee))
            notional = quantity * price
            cost = notional * fee
            cash, units = Decimal(0), quantity
        else:
            quantity = units
            notional = quantity * price
            cost = notional * fee
            proceeds = notional - cost
            cash, units = cash + proceeds, Decimal(0)
            roundtrips.append(dict(exit_epoch=at, net_pnl=str(proceeds - entry_cost),
                                   return_fraction=str(proceeds / entry_cost - 1)))
            entry_cost = None
        fees += cost
        turnover += notional
        ledger.append(dict(epoch=at, side="buy" if buy else "sell", reason=reason,
                           reference_open=str(reference), assumed_price=str(price), quantity=str(quantity),
                           notional=str(notional), fee=str(cost), cash_after=str(cash), units_after=str(units)))
        if at in execution_references:
            ledger[-1]["execution_reference_source"] = "canonical_minute_open_only"

    for at in range(start, end, HOUR):
        if at == terminal:
            if units:
                trade(at, False, "predetermined_terminal_liquidation")
            equity, stamp = cash, at
        else:
            if at in plans:
                plan = plans[at]
                plan.update(units_before=str(units), cash_before=str(cash))
                if signal_policy is not None:
                    # The callback receives only this decision's completed-close
                    # evidence and the position established by earlier fills.
                    evidence = {key: plan[key] for key in (
                        "latest_reference_hour_epoch", "oldest_reference_hour_epoch",
                        "reference_count", "latest_daily_close", "sum_daily_closes")}
                    target = signal_policy(evidence, bool(units))
                    if type(target) is not bool:
                        raise ValueError("nonboolean_signal_policy_target")
                    plan.update(unbuffered_signal_target_long=plan["signal_target_long"],
                                signal_target_long=target, target_long=target,
                                signal_policy_previous_long=bool(units),
                                signal_policy_label=signal_policy_label)
                if plan["target_long"] and not units:
                    trade(at, True, "daily_target_long")
                    plan["action"] = "buy"
                elif not plan["target_long"] and units:
                    trade(at, False, "daily_target_cash")
                    plan["action"] = "sell"
                else:
                    plan["action"] = "hold_units" if units else "stay_cash"
                plan.update(units_after=str(units), cash_after=str(cash))
                signals.append(plan)
            held_hours += bool(units)
            stamp = at + HOUR
            if at in bars:
                equity = cash + units * bars[at]["close"]
            else:
                equity = None if units else cash
                missing.append(dict(hour_open_epoch=at, reason=gap_reasons.get(at, "source_missing"),
                                    units=str(units), cash=str(cash), price=None,
                                    equity=None if equity is None else str(equity)))
        if equity is not None:
            peak = max(peak, equity)
            drawdown = min(drawdown, equity / peak - 1)
        if stamp % WEEK == 4 * DAY or at == terminal:
            weekly_boundaries[stamp] = equity
        if stamp % DAY == 0 or at == terminal:
            daily.append(dict(epoch=stamp, equity=str(equity), cash=str(cash), units=str(units),
                              kind="terminal_liquidation" if at == terminal else "daily_close"))

    def path_flags(left, right):
        gaps = [r for r in missing if left <= r["hour_open_epoch"] < right]
        return dict(hourly_price_path_complete=not gaps,
                    equity_path_complete=not any(r["equity"] is None for r in gaps))

    weekly, previous_at, previous_equity = [], start, CAPITAL
    for stamp, equity in sorted(weekly_boundaries.items()):
        if stamp == start:
            continue
        weekly.append(dict(start_epoch=previous_at, end_epoch=stamp,
                           complete_calendar_week=stamp - previous_at == WEEK,
                           return_fraction=str(equity / previous_equity - 1), **path_flags(previous_at, stamp)))
        previous_at, previous_equity = stamp, equity
    annual_last, daily_peak, daily_drawdown = {}, CAPITAL, Decimal(0)
    for mark in daily:
        annual_last[datetime.fromtimestamp(mark["epoch"] - 1, timezone.utc).year] = mark
        equity = Decimal(mark["equity"])
        daily_peak = max(daily_peak, equity)
        daily_drawdown = min(daily_drawdown, equity / daily_peak - 1)
    annual, prior_equity, prior_stamp = [], CAPITAL, start
    for year, mark in sorted(annual_last.items()):
        equity = Decimal(mark["equity"])
        year_start = calendar.timegm((year, 1, 1, 0, 0, 0))
        next_year = calendar.timegm((year + 1, 1, 1, 0, 0, 0))
        annual.append(dict(year=year, start_epoch=prior_stamp, final_mark_epoch=mark["epoch"],
                           complete_calendar_year=prior_stamp == year_start and mark["epoch"] == next_year,
                           starting_equity=str(prior_equity), ending_equity=str(equity),
                           net_pnl_quote_units=str(equity - prior_equity),
                           return_fraction=str(equity / prior_equity - 1), **path_flags(prior_stamp, mark["epoch"])))
        prior_equity, prior_stamp = equity, mark["epoch"]
    complete_weeks = [Decimal(r["return_fraction"]) for r in weekly if r["complete_calendar_week"]]
    modeled = (end - start) // HOUR - 1
    unknown = sum(r["equity"] is None for r in missing)
    gap_counts = {kind: sum(r["reason"] == kind for r in missing) for kind in sorted({r["reason"] for r in missing})}
    return dict(policy=signal_policy_label if signal_policy is not None else policy,
                start_epoch=start, end_exclusive_epoch=end,
                terminal_execution_epoch=terminal, initial_quote_units=str(CAPITAL),
                final_quote_units=str(cash), net_pnl_quote_units=str(cash - CAPITAL),
                total_return_fraction=str(cash / CAPITAL - 1), fees_quote_units=str(fees),
                gross_traded_notional=str(turnover), fill_assumptions=len(ledger),
                closed_roundtrips=len(roundtrips), positive_roundtrips=sum(Decimal(r["net_pnl"]) > 0 for r in roundtrips),
                sampled_max_drawdown_fraction=str(drawdown), daily_marked_max_drawdown_fraction=str(daily_drawdown),
                hourly_price_path_complete=not missing, equity_path_complete=not unknown,
                missing_price_hours=len(missing), unknown_equity_hours=unknown,
                missing_price_hours_by_kind=gap_counts, known_cash_gap_hours=len(missing) - unknown,
                usable_price_mark_hours=modeled - len(missing), known_cash_only_equity_hours=modeled - held_hours,
                exposed_hours=held_hours, modeled_hours=modeled, terminal_units=str(units),
                missing_hour_records=missing, signals=signals, ledger=ledger, roundtrips=roundtrips,
                daily_marks=daily, calendar_years=annual, weekly_return_intervals=weekly,
                worst_calendar_week_return_fraction=str(min(complete_weeks)) if complete_weeks else None,
                sampled_drawdown_interpretation="Observed hourly/daily marks only. Missing held marks are unknown; loss magnitude is a lower bound on full-path drawdown. No intrahour guarantee.",
                mark_count_definition="Holding-hour counters exclude the separately reported terminal OPEN liquidation.")


def analyze(bars, provenance, *, execution_references=None, execution_reference_provenance=None):
    if provenance.get("registration_sha256") != REGISTRATION_SHA256:
        raise ValueError("registration_manifest_mismatch")
    overrides = execution_lookup(bars, execution_references)
    if overrides:
        from research.btc_trend.execution_reference import AMENDMENT_SHA256
        proof = execution_reference_provenance or {}
        if (proof.get("verified") is not True or proof.get("amendment_sha256") != AMENDMENT_SHA256
                or proof.get("original_monthly_manifest_sha256") != provenance.get("manifest_sha256")
                or proof.get("original_v2_mandatory_coverage_passed") is not False
                or proof.get("hourly_mark_repaired") is not False):
            raise ValueError("execution_reference_provenance_required")
    elif execution_reference_provenance is not None:
        raise ValueError("execution_reference_provenance_without_override")
    coverage = preflight(bars, execution_references=overrides)  # BOTH periods before any signal or return.
    if not coverage["passed"]:
        raise ValueError("required_coverage_failed")
    reasons = {at: "source_missing" for at in provenance["source_missing_hour_epochs"]}
    reasons.update({r["hour_open_epoch"]: "quarantined_invalid_row" for r in provenance["quarantined_rows"]})
    if set(reasons) != set(range(ARCHIVE_START, ARCHIVE_END, HOUR)) - bars.keys():
        raise ValueError("gap_provenance_mismatch")
    periods = {}
    for name, (start, end) in PERIODS.items():
        periods[name] = {}
        for cost_name, slippage in SLIPPAGE.items():
            policies = {p: simulate(bars, start, end, p, slippage, gap_reasons=reasons,
                                    execution_references=overrides)
                        for p in ("sma200", "buy_hold", "cash")}
            with localcontext() as context:
                context.prec = 50
                difference = Decimal(policies["sma200"]["total_return_fraction"]) - Decimal(policies["buy_hold"]["total_return_fraction"])
            periods[name][cost_name] = dict(policies=policies, sma200_minus_buy_hold_terminal_return=str(difference))
    later = periods["later_historical_validation"]
    report = dict(schema="btcusdt-sma200-study-report-v1", registration_sha256=REGISTRATION_SHA256,
                source_sha256=source_hashes(), provenance=provenance, coverage=coverage, periods=periods,
                later_period_positive_in_both_scenarios=all(Decimal(r["policies"]["sma200"]["net_pnl_quote_units"]) > 0 for r in later.values()),
                interpretation="Historical funded spot ledgers in USDT. Costs and hourly opens are assumptions, not actual fills. Positive returns do not establish alpha or future profitability. Independent reconciliation and prospective work remain required; no activation.")
    if overrides:
        report.update(schema="btcusdt-sma200-amended-study-report-v1",
                      original_v2_coverage=preflight(bars), execution_reference=execution_reference_provenance)
    return report


def source_hashes():
    root = Path(__file__).resolve().parents[2]
    return {str(p.relative_to(root)): sha(read_regular(p, 2 * 1024 * 1024))
            for p in sorted(Path(__file__).resolve().parent.rglob("*.py"))}


def verify_freeze(path, registration, manifest, *, execution_reference_amendment=None, minute_manifest=None):
    if path is None:
        raise ValueError("reviewed_freeze_required")
    if sha(read_regular(registration, 65536)) != REGISTRATION_SHA256:
        raise ValueError("registration_hash_mismatch")
    receipt_raw = read_regular(path, 65536)
    receipt = strict_json(receipt_raw)
    if bool(execution_reference_amendment) != bool(minute_manifest):
        raise ValueError("both_execution_amendment_and_minute_manifest_required")
    amendment_hash = sha(read_regular(execution_reference_amendment, 65536)) if execution_reference_amendment else None
    minute_hash = sha(read_regular(minute_manifest, 65536)) if minute_manifest else None
    if (receipt.get("schema") != "btcusdt-sma200-source-freeze-v1"
            or receipt.get("plan_sha256") != REGISTRATION_SHA256
            or receipt.get("source_sha256") != source_hashes()
            or receipt.get("manifest_sha256") != sha(read_regular(manifest, 2 * 1024 * 1024))
            or receipt.get("execution_reference_amendment_sha256") != amendment_hash
            or receipt.get("minute_manifest_sha256") != minute_hash
            or receipt.get("independent_review_passed") is not True
            or receipt.get("synthetic_tests_passed") is not True):
        raise ValueError("invalid_or_stale_freeze")
    return dict(receipt_sha256=sha(receipt_raw), **receipt)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fingerprint", "validate", "evaluate"))
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--registration", type=Path)
    parser.add_argument("--freeze", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--execution-reference-amendment", type=Path)
    parser.add_argument("--minute-manifest", type=Path)
    args = parser.parse_args(argv)
    if args.mode == "fingerprint":
        print(json.dumps(dict(plan_sha256=REGISTRATION_SHA256, source_sha256=source_hashes()), indent=2))
        return 0
    if not args.manifest or not args.registration or not args.output:
        parser.error("validate/evaluate require --manifest, --registration and --output")
    try:
        freeze = verify_freeze(args.freeze, args.registration, args.manifest,
                               execution_reference_amendment=args.execution_reference_amendment,
                               minute_manifest=args.minute_manifest)
        bars, provenance = load_manifest(args.manifest)
        if provenance["manifest_sha256"] != freeze["manifest_sha256"]:
            raise ValueError("manifest_changed_after_freeze_check")
        overrides, reference_proof = None, None
        original_coverage = preflight(bars)
        if args.execution_reference_amendment:
            from research.btc_trend.execution_reference import load_reference
            overrides, reference_proof = load_reference(args.execution_reference_amendment,
                args.minute_manifest, args.manifest, bars, provenance)
            if reference_proof["minute_manifest_sha256"] != freeze["minute_manifest_sha256"]:
                raise ValueError("minute_manifest_changed_after_freeze_check")
        coverage = preflight(bars, execution_references=overrides)
        report = dict(schema="btcusdt-sma200-coverage-report-v1", registration_sha256=REGISTRATION_SHA256,
                      implementation_freeze=freeze, provenance=provenance, coverage=coverage)
        if overrides:
            report.update(original_v2_coverage=original_coverage, execution_reference=reference_proof)
        if args.mode == "evaluate" and coverage["passed"]:
            report = analyze(bars, provenance, execution_references=overrides,
                             execution_reference_provenance=reference_proof)
            report["implementation_freeze"] = freeze
        with args.output.open("x", encoding="utf-8") as out:
            json.dump(report, out, indent=2, allow_nan=False)
            out.write("\n")
        print(json.dumps(dict(output=str(args.output.resolve()), coverage_passed=coverage["passed"], mode=args.mode)))
        return 0 if coverage["passed"] else 2
    except (ValueError, OSError, KeyError, TypeError, zipfile.BadZipFile, UnicodeError, EOFError, RuntimeError, zlib.error) as error:
        print(f"btc_study_failed: {type(error).__name__}: {error}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
