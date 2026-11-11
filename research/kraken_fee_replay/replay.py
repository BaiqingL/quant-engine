"""Offline event accounting from completed reports and selected references.

Each model carries its funded cash, inventory and rolling execution volume.
"""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import json
import os
from pathlib import Path
import time

from research.kraken_source.validate import parse, read_file


ROOT = Path(__file__).resolve().parents[2]
REGISTRATION = Path(__file__).with_name("registration.json")
REGISTRATION_SHA256 = "769611a48017f32732c6945620da67e10e76c33730163d6d1b75c9af6abb1b79"
FORWARD_SHA256 = "c31031a81e50b7488747297f67e0bf644f50dc6c04166fd5a109921ccda48118"
COLLECTOR_SHA256 = "680aca6167dc768580d8a389cf58b80c011bbca120f61adf2d0559cecd222ed0"
SECOND = 1_000_000_000
MINUTE = 60 * SECOND
HOUR = 3600 * SECOND
DAY = 24 * HOUR
START = 1794441600000000000
END = START + 89 * DAY
TERMINAL = END - HOUR
INITIAL = Decimal("10000")
STATIC_FEE = Decimal("0.008")
POLICIES = ("sma200_symmetric_80bps", "sma200", "buy_hold", "cash")
SLIPPAGE = {"base": Decimal("0.0005"), "stress": Decimal("0.0025")}
MODEL_KEYS = {f"{policy}/{scenario}" for policy in POLICIES for scenario in SLIPPAGE}
BASE_COSTS = {
    "fee_bps_each_fill": "80",
    "base_adverse_bps_each_fill": "5",
    "stress_adverse_bps_each_fill": "25",
}


class FeeReplayError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise FeeReplayError(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def integer(value):
    require(type(value) is int and value >= 0, "invalid_integer")
    return value


def number(value, *, positive=False, signed=False):
    require(isinstance(value, str) and len(value) <= 256, "invalid_decimal_representation")
    try:
        result = Decimal(value)
        require(result.is_finite(), "invalid_decimal")
        if not signed:
            require(result > 0 if positive else result >= 0, "invalid_decimal")
        require(abs(result.adjusted()) <= 2000 and abs(result.as_tuple().exponent) <= 2000,
                "decimal_exponent_bound")
        return result
    except InvalidOperation:
        raise FeeReplayError("invalid_decimal") from None


def registration():
    raw = read_file(REGISTRATION, 65536, REGISTRATION_SHA256)
    value = parse(raw)
    require(value["schema"] == "kraken-forward-current-fee-registration-v1"
            and 0 <= integer(value["created_at_ns"]) < START, "registration_not_prestart")
    require(value["study_start_ns"] == START and value["study_end_exclusive_ns"] == END
            and value["terminal_window_start_ns"] == TERMINAL and value["duration_days"] == 89,
            "registration_schedule")
    return value


def source_hashes():
    paths = set(Path(__file__).parent.rglob("*.py"))
    paths.update(ROOT / name for name in ("research/__init__.py", "research/kraken_source/validate.py"))
    optional = ROOT / "research/kraken_source/__init__.py"
    if optional.exists() or optional.is_symlink():
        paths.add(optional)
    return {
        str(path.relative_to(ROOT)): digest(read_file(path, 2 * 1024 * 1024))
        for path in sorted(paths)
    }


def fee_rate(volume, schedule):
    result = None
    for threshold, bps in zip(schedule["thresholds_usd"], schedule["taker_bps"]):
        if volume < Decimal(threshold):
            break
        result = Decimal(bps) / 10000
    require(result is not None and 0 < result < 1, "invalid_fee_schedule")
    return result


def funded_replay(fills, scenario, schedule=None):
    """Recompute every amount using this model's cash and its own prior volume."""
    cash, units = INITIAL, Decimal(0)
    fees = adverse = Decimal(0)
    entry_wealth = None
    entry_observed = None
    open_entry_fee = Decimal(0)
    volume_history, ledger, cycles = [], [], []
    with localcontext() as context:
        context.prec = 80
        for source in fills:
            observed = source["observed_at_ns"]
            surviving = [(when, value) for when, value in volume_history if when > observed - 30 * DAY]
            expired = [when for when, _ in volume_history if when <= observed - 30 * DAY]
            prior_volume = sum((value for _, value in surviving), Decimal(0))
            rate = STATIC_FEE if schedule is None else fee_rate(prior_volume, schedule)
            reference = number(source["reference_price"], positive=True)
            slip = SLIPPAGE[scenario]
            if source["side"] == "buy":
                require(units == 0 and cash > 0, "buy_requires_cash_state")
                entry_wealth = cash
                entry_observed = observed
                effective = reference * (1 + slip)
                quantity = cash / (effective * (1 + rate))
                gross = quantity * effective
                fee = gross * rate
                cash, units = Decimal(0), quantity
                open_entry_fee = fee
            else:
                require(units > 0 and entry_wealth is not None, "sell_requires_held_state")
                effective = reference * (1 - slip)
                quantity = units
                gross = quantity * effective
                fee = gross * rate
                cash += gross - fee
                units = Decimal(0)
                cycles.append({
                    "entry_wealth_usd": entry_wealth,
                    "exit_cash_usd": cash,
                    "net_pnl_usd": cash - entry_wealth,
                    "return_fraction": cash / entry_wealth - 1,
                    "entry_observed_at_ns": entry_observed,
                    "exit_observed_at_ns": observed,
                    "entry_fee_usd": open_entry_fee,
                    "exit_fee_usd": fee,
                    "terminal": source["terminal"],
                })
                entry_wealth = None
                entry_observed = None
                open_entry_fee = Decimal(0)
            adverse_cost = quantity * reference * slip
            fees += fee
            adverse += adverse_cost
            volume_history = surviving + [(observed, gross)]
            ledger.append({
                **{key: source[key] for key in (
                    "side", "terminal", "window_start_ns", "observed_at_ns", "recorded_at_ns", "evidence_id")},
                "reference_price": reference,
                "effective_price": effective,
                "quantity": quantity,
                "gross": gross,
                "fee": fee,
                "adverse_price_cost": adverse_cost,
                "cash_after": cash,
                "units_after": units,
                "fee_bps": rate * 10000,
                "pre_order_volume_usd": prior_volume,
                "qualifying_prior_observed_times_ns": [when for when, _ in surviving],
                "expired_observed_times_ns": expired,
                "post_order_volume_usd": prior_volume + gross,
            })
        closed_cycle_net_pnl = sum((cycle["net_pnl_usd"] for cycle in cycles), Decimal(0))
    return {
        "cash": cash, "units": units, "fees": fees, "adverse": adverse,
        "open_entry_fee": open_entry_fee, "cycles": cycles, "ledger": ledger,
        "closed_cycle_net_pnl": closed_cycle_net_pnl,
        "volume_history": volume_history,
    }


def validate_model(model, policy, scenario, as_of):
    require(model.get("policy") == policy and model.get("scenario") == scenario, "model_identity")
    fills = model.get("fills")
    require(isinstance(fills, list) and len(fills) <= 90, "invalid_fills")
    windows = {START + index * DAY + HOUR for index in range(89)} | {TERMINAL}
    seen_windows, seen_evidence = set(), set()
    previous = -1
    for fill in fills:
        window = integer(fill.get("window_start_ns"))
        observed = integer(fill.get("observed_at_ns"))
        recorded = integer(fill.get("recorded_at_ns"))
        evidence = fill.get("evidence_id")
        require(window in windows and window not in seen_windows, "duplicate_or_invalid_fill_window")
        require(previous < observed and window <= observed <= recorded < window + MINUTE
                and recorded <= as_of, "fill_chronology")
        require(isinstance(evidence, str) and 1 <= len(evidence) <= 256
                and evidence not in seen_evidence, "fill_evidence_identity")
        require(fill.get("side") in ("buy", "sell") and type(fill.get("terminal")) is bool,
                "fill_action")
        require(fill["terminal"] == (window == TERMINAL)
                and (not fill["terminal"] or fill["side"] == "sell"), "terminal_fill")
        require(policy != "cash" and (policy != "buy_hold" or fill["side"] == "buy" or fill["terminal"]),
                "control_policy_fill")
        if policy == "buy_hold" and fill["side"] == "buy":
            require(window == START + HOUR, "buy_hold_entry_window")
        number(fill.get("reference_price"), positive=True)
        previous = observed
        seen_windows.add(window)
        seen_evidence.add(evidence)
    require(type(model.get("financial_state_known")) is bool, "financial_state_flag")
    if model["financial_state_known"]:
        require(model.get("unresolved_since_ns") is None and model.get("unresolved_reason") is None,
                "known_model_unresolved_fields")
    else:
        unresolved = integer(model.get("unresolved_since_ns"))
        require(policy != "cash" and unresolved in windows and unresolved <= as_of
                and isinstance(model.get("unresolved_reason"), str)
                and bool(model["unresolved_reason"])
                and all(fill["window_start_ns"] < unresolved for fill in fills), "unresolved_boundary")
    static = funded_replay(fills, scenario)
    for old, computed in zip(fills, static["ledger"]):
        for key in ("reference_price", "effective_price", "quantity", "gross", "fee",
                    "adverse_price_cost", "cash_after", "units_after"):
            require(number(old.get(key)) == computed[key], "source_static_fill_arithmetic:" + key)
    for source_key, own_key in (("last_known_cash", "cash"), ("last_known_units", "units"),
                                ("fees_paid", "fees"), ("adverse_price_cost", "adverse")):
        require(number(model.get(source_key)) == static[own_key], "source_static_state:" + source_key)
    require(all(type(model.get(key)) is int for key in ("entries", "exits", "terminal_exits")),
            "source_fill_count_types")
    require(model.get("entries") == sum(fill["side"] == "buy" for fill in fills)
            and model.get("exits") == len(static["cycles"])
            and model.get("terminal_exits") == sum(fill["terminal"] for fill in fills), "source_fill_counts")
    expected_terminal = (static["cash"] if as_of >= TERMINAL and model["financial_state_known"]
                         and static["units"] == 0 else None)
    require((model.get("terminal_net_cash") is None) == (expected_terminal is None), "terminal_cash_status")
    if expected_terminal is not None:
        require(number(model["terminal_net_cash"]) == expected_terminal, "terminal_cash_value")
        with localcontext() as context:
            context.prec = 80
            expected_pnl = expected_terminal - INITIAL
            expected_return = expected_terminal / INITIAL - 1
        for key, expected in (("net_pnl", expected_pnl), ("total_return", expected_return)):
            require(number(model.get(key), signed=True) == expected, "terminal_result_value:" + key)
    else:
        require(model.get("net_pnl") is None and model.get("total_return") is None,
                "unknown_terminal_result")
    return static


def validate_report(report):
    require(isinstance(report, dict) and report.get("schema") == "kraken-btc-cost-band-forward-report-v1",
            "forward_report_schema")
    require(report.get("registration_sha256") == FORWARD_SHA256
            and report.get("collector_registration_sha256") == COLLECTOR_SHA256, "forward_registration")
    require(report.get("study_start_ns") == START and report.get("study_end_exclusive_ns") == END
            and report.get("terminal_window_start_ns") == TERMINAL and report.get("duration_days") == 89,
            "forward_schedule")
    as_of = integer(report.get("as_of_ns"))
    require(as_of >= START - DAY and integer(report.get("computed_at_ns")) >= as_of, "report_clock")
    require(report.get("cash_currency") == "USD" and report.get("initial_cash_each_model") == "10000"
            and report.get("costs") == BASE_COSTS, "forward_economics")
    require(report.get("source_mode") in ("synthetic", "unverified_external")
            and all(report.get(key) is False for key in ("source_admission", "contemporaneous_validation", "live_orders")),
            "forward_source_claims")
    require(report.get("model_count") == 8 and isinstance(report.get("models"), dict)
            and set(report["models"]) == MODEL_KEYS, "forward_models")
    require(isinstance(report.get("coverage"), dict) and isinstance(report.get("snapshot"), dict)
            and isinstance(report.get("source_sha256"), dict), "forward_provenance")
    expected_status = "awaiting_comparison_start" if as_of < START else "prefix" if as_of < TERMINAL + MINUTE else "terminal"
    require(report.get("status") == expected_status, "forward_report_status")
    return as_of


def strings(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [strings(item) for item in value]
    return value


def _build_report(source, *, report_sha256):
    definition = registration()
    as_of = validate_report(source)
    models = {}
    for policy in POLICIES:
        if as_of >= START:
            identity_keys = ("side", "terminal", "window_start_ns", "observed_at_ns",
                             "recorded_at_ns", "evidence_id", "reference_price")
            paths = []
            for scenario in SLIPPAGE:
                original_model = source["models"][f"{policy}/{scenario}"]
                fills = original_model.get("fills")
                require(isinstance(fills, list), "invalid_fills")
                require(all(isinstance(fill, dict) for fill in fills), "invalid_fill_object")
                paths.append({
                    "fills": [[fill.get(key) for key in identity_keys] for fill in fills],
                    "financial_state_known": original_model.get("financial_state_known"),
                    "unresolved_since_ns": original_model.get("unresolved_since_ns"),
                    "unresolved_reason": original_model.get("unresolved_reason"),
                })
            require(paths[0] == paths[1], "cost_scenario_reference_mismatch")
        for scenario in SLIPPAGE:
            key = f"{policy}/{scenario}"
            original = source["models"][key]
            require(original.get("policy") == policy and original.get("scenario") == scenario, "model_identity")
            if as_of < START:
                require(original.get("status") == "pending" and original.get("declared_initial_cash") == "10000",
                        "prestart_model")
                models[key] = {"policy": policy, "scenario": scenario, "state": "pending",
                               "declared_initial_cash_usd": INITIAL, "net_account_pnl_usd": None}
                continue
            static = validate_model(original, policy, scenario, as_of)
            own = funded_replay(original["fills"], scenario, definition["fee_schedule"])
            known = original["financial_state_known"]
            state = "unresolved" if not known else "open_inventory" if own["units"] else "flat_known"
            terminal_cash = own["cash"] if original["terminal_net_cash"] is not None else None
            flat_pnl = own["cash"] - INITIAL if known and not own["units"] else None
            models[key] = {
                "policy": policy, "scenario": scenario, "state": state,
                "financial_state_known": known,
                "unresolved_since_ns": original["unresolved_since_ns"],
                "unresolved_reason": original["unresolved_reason"],
                "last_known_cash_usd": own["cash"], "last_known_units_btc": own["units"],
                "fees_paid_usd": own["fees"], "adverse_price_cost_usd": own["adverse"],
                "open_entry_fee_paid_usd": own["open_entry_fee"],
                "closed_cycle_net_pnl_usd": own["closed_cycle_net_pnl"],
                "flat_cash_net_pnl_usd": flat_pnl, "net_account_pnl_usd": flat_pnl,
                "terminal_net_cash_usd": terminal_cash,
                "terminal_net_pnl_usd": None if terminal_cash is None else terminal_cash - INITIAL,
                "realized_cycles": own["cycles"], "fills": own["ledger"],
                "fee_tier_counts": dict(Counter(str(fill["fee_bps"]) for fill in own["ledger"])),
                "static_fees_paid_usd": static["fees"],
                "commission_difference_static_minus_dynamic_usd": static["fees"] - own["fees"],
                "daily_path_computed": False, "drawdown": None,
            }
    return strings({
        "schema": "kraken-forward-current-fee-report-v1",
        "registration_sha256": REGISTRATION_SHA256, "input_report_sha256": report_sha256,
        "source_mode": source["source_mode"], "source_admission": source["source_admission"],
        "contemporaneous_validation": source["contemporaneous_validation"], "live_orders": False,
        "study_start_ns": START, "study_end_exclusive_ns": END, "terminal_window_start_ns": TERMINAL,
        "as_of_ns": as_of, "duration_days": 89, "models": models,
        "coverage": deepcopy(source["coverage"]),
        "source_report_provenance": {key: deepcopy(source.get(key)) for key in (
            "registration_sha256", "collector_registration_sha256", "source_sha256", "snapshot",
            "freeze_receipt_sha256", "collector_source_amendment_sha256", "accounting_recovery_amendment_sha256",
            "recovered_references", "computed_at_ns", "candidate_decisions")},
        "fee_schedule": definition["fee_schedule"],
        "volume_clock": "Source fill observed_at_ns with strict30-day prior-volume expiry.",
        "interpretation": definition["limits"],
        "open_position_valuation_computed": False,
        "commission_difference_added_to_cash": False,
    })


def build_report(source, *, report_sha256):
    with localcontext() as context:
        context.prec = 80
        return _build_report(source, report_sha256=report_sha256)


def evaluate(report_path, expected_sha256, freeze_path):
    freeze_raw = read_file(freeze_path, 1024 * 1024)
    freeze = parse(freeze_raw)
    require(freeze.get("schema") == "kraken-fee-replay-source-freeze-v1"
            and freeze.get("registration_sha256") == REGISTRATION_SHA256
            and freeze.get("source_sha256") == source_hashes()
            and freeze.get("independent_review_passed") is True
            and freeze.get("synthetic_tests_passed") is True
            and 0 <= integer(freeze.get("frozen_at_ns")) < START, "source_freeze_mismatch")
    raw = read_file(report_path, 16 * 1024 * 1024, expected_sha256)
    source = parse(raw)
    result = build_report(source, report_sha256=digest(raw))
    result["source_freeze_sha256"] = digest(freeze_raw)
    result["input_report_path"] = str(Path(report_path).absolute())
    result["computed_at_ns"] = time.time_ns()
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--report-sha256", required=True)
    parser.add_argument("--freeze", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    require(not args.output.exists(), "output_already_exists")
    result = evaluate(args.report, args.report_sha256, args.freeze)
    raw = (json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    with args.output.open("xb", buffering=0) as destination:
        if destination.write(raw) != len(raw):
            raise FeeReplayError("short_output_write")
        os.fsync(destination.fileno())
    print(json.dumps({"output": str(args.output.absolute()), "sha256": digest(raw), "models": len(result["models"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
