"""One fixed exploratory SMA200 band on retained, hash-verified BTC data."""
from __future__ import annotations

import argparse
from decimal import Decimal, localcontext
import json
from pathlib import Path

from research.btc_trend import backtest as original
from research.btc_trend.execution_reference import load_reference

ROOT = Path(__file__).resolve().parents[2]
REGISTRATION = Path(__file__).with_name("registration.json")
REGISTRATION_SHA256 = "31bd9d38870e977985a7875c01723f3cec6522b9acb2b9bebb70d1cc05fde7b9"
POLICY = "sma200_symmetric_80bps"
BAND = Decimal("0.008")
FEE = Decimal("0.008")
RESEARCH_BASIS = {
    "sources": [
        {"title": "Optimal Trading with Linear Costs",
         "authors": "Joachim de Lataillade, Cyril Deremble, Marc Potters, Jean-Philippe Bouchaud",
         "year": 2012, "url": "https://arxiv.org/abs/1203.5957",
         "mechanism": "Proposition 1 retains positions inside cost-dependent thresholds under a symmetric Markov predictor, linear costs and capped long/short positions."},
        {"title": "Optimal two-parameter portfolio management strategy with transaction costs",
         "authors": "Chutian Ma, Paul Smith", "year": 2024,
         "url": "https://arxiv.org/abs/2411.07949",
         "mechanism": "Equation 4 uses hysteresis under a Gaussian predictive-input model with EMA and long/short positions."}],
    "interpretation": "The papers support position retention inside transaction-cost no-trade regions under specified predictive-process models. The 80bps half-band, SMA200 indicator, long/cash states and strict equality convention are exploratory design choices. Profitability, optimal band width and BTC drawdown improvement require empirical evaluation."
}


def band_target(evidence, held):
    """Compare exact cross-products and retain the actual position inside ties."""
    if type(held) is not bool or evidence["reference_count"] != 200:
        raise ValueError("invalid_band_state_or_reference_count")
    with localcontext() as context:
        context.prec = 200
        current = Decimal(evidence["latest_daily_close"])
        total = Decimal(evidence["sum_daily_closes"])
        scaled = 200000 * current
        if held:
            return not scaled < 992 * total
        return scaled > 1008 * total


def simulate(bars, start, end, slippage, *, gap_reasons=None, execution_references=None):
    result = original.simulate(bars, start, end, "sma200", slippage, FEE,
        gap_reasons=gap_reasons, execution_references=execution_references,
        signal_policy=band_target, signal_policy_label=POLICY)
    result["band_fraction"] = str(BAND)
    result["fee_bps_each_fill"] = "80"
    return result


def source_hashes():
    paths = {ROOT / "research/__init__.py"}
    for folder in (ROOT / "research/btc_trend", ROOT / "research/btc_cost_band"):
        paths.update(folder.rglob("*.py"))
    return {str(path.relative_to(ROOT)): original.sha(original.read_regular(path, 2 * 1024 * 1024))
            for path in sorted(paths)}


def registered_inputs():
    raw = original.read_regular(REGISTRATION, 65536)
    if original.sha(raw) != REGISTRATION_SHA256:
        raise ValueError("cost_band_registration_changed")
    registration = original.strict_json(raw)
    for name in ("monthly_manifest", "minute_manifest", "prior_result"):
        spec = registration["source"]
        raw = original.read_regular(spec[name + "_path"], 64 * 1024 * 1024)
        if original.sha(raw) != spec[name + "_sha256"]:
            raise ValueError("retained_input_changed:" + name)
    return registration


def evaluate(freeze_path):
    """Require a separately reviewed source freeze before retained-data outcomes."""
    registration = registered_inputs()
    freeze_raw = original.read_regular(freeze_path, 1024 * 1024)
    freeze = original.strict_json(freeze_raw)
    if (freeze.get("schema") != "btc-cost-band-source-freeze-v1"
            or freeze.get("registration_sha256") != REGISTRATION_SHA256
            or freeze.get("source_sha256") != source_hashes()
            or freeze.get("independent_review_passed") is not True
            or freeze.get("synthetic_tests_passed") is not True):
        raise ValueError("cost_band_source_freeze_required")
    spec = registration["source"]
    bars, provenance = original.load_manifest(spec["monthly_manifest_path"])
    references, reference_proof = load_reference(ROOT / spec["execution_amendment_path"],
        spec["minute_manifest_path"], spec["monthly_manifest_path"], bars, provenance)
    coverage = original.preflight(bars, execution_references=references)
    if not coverage["passed"]:
        raise ValueError("both_periods_required_coverage_failed")
    # Reproduce every legacy policy at its original 10bps cost before the new
    # candidate. Only deterministic source/provenance metadata differ by source.
    prior = original.strict_json(original.read_regular(spec["prior_result_path"], 64 * 1024 * 1024))
    regression = original.analyze(bars, provenance, execution_references=references,
                                  execution_reference_provenance=reference_proof)
    if regression["periods"] != prior["periods"]:
        raise ValueError("default_historical_output_regression")
    del regression
    reasons = {at: "source_missing" for at in provenance["source_missing_hour_epochs"]}
    reasons.update({r["hour_open_epoch"]: "quarantined_invalid_row" for r in provenance["quarantined_rows"]})
    periods = {}
    for name, (start, end) in original.PERIODS.items():
        label = "later_seen_exploratory" if name == "later_historical_validation" else name
        periods[label] = {}
        for cost, slippage in original.SLIPPAGE.items():
            policies = {POLICY: simulate(bars, start, end, slippage, gap_reasons=reasons,
                                         execution_references=references)}
            for policy, key in (("sma200", "original_sma200_at80bps"),
                                ("buy_hold", "buy_hold_at80bps"), ("cash", "cash")):
                policies[key] = original.simulate(bars, start, end, policy, slippage, FEE,
                    gap_reasons=reasons, execution_references=references)
            periods[label][cost] = {"fee_bps_each_fill": "80",
                                    "adverse_bps_each_fill": str(slippage * 10000), "policies": policies}
        base = periods[label]["base"]["policies"][POLICY]
        stress = periods[label]["stress"]["policies"][POLICY]
        if ([(r["decision_epoch"], r["target_long"]) for r in base["signals"]]
                != [(r["decision_epoch"], r["target_long"]) for r in stress["signals"]]):
            raise ValueError("cost_scenario_changed_strategy_targets")
    return {"schema": "btc-cost-band-exploratory-results-v1",
            "registration_sha256": REGISTRATION_SHA256, "source_sha256": source_hashes(),
            "freeze_receipt_sha256": original.sha(freeze_raw),
            "default_legacy_12_cases_exactly_match_retained_report": True,
            "prior_report_sha256": spec["prior_result_sha256"],
            "historical_reproduction": registration["reproducibility"],
            "research_basis": RESEARCH_BASIS,
            "coverage": coverage, "original_v2_coverage": original.preflight(bars),
            "provenance": provenance, "execution_reference": reference_proof,
            "periods": periods,
            "interpretation": "Both periods have been seen. This is one fixed exploratory cost-band comparison using historical price proxies."}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fingerprint", "evaluate"))
    parser.add_argument("--freeze", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.mode == "fingerprint":
        print(json.dumps({"registration_sha256": REGISTRATION_SHA256, "source_sha256": source_hashes()}, indent=2))
        return 0
    if args.freeze is None or args.output is None:
        parser.error("evaluate requires --freeze and --output")
    result = evaluate(args.freeze)
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, allow_nan=False)
        handle.write("\n")
    print(json.dumps({"output": str(args.output.resolve()), "coverage_passed": result["coverage"]["passed"],
                      "default_regression_passed": result["default_legacy_12_cases_exactly_match_retained_report"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
