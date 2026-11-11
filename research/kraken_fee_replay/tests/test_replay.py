"""Fabricated reports, selected references and independent Fraction accounting."""
from contextlib import redirect_stdout
from copy import deepcopy
from decimal import Decimal, localcontext
from fractions import Fraction
import io
import json
from pathlib import Path
import tempfile
import unittest

from research.kraken_fee_replay import replay as R
from research.kraken_paper import ledger as L
from research.kraken_source.validate import AuditError


def source_report(targets=None, *, as_of=None, missing=(), prices=None):
    """Use the established static-fee ledger to generate synthetic source facts."""
    targets = targets or {}
    prices = prices or {}
    as_of = R.TERMINAL + R.MINUTE if as_of is None else as_of
    events = []
    for index in range(89):
        day = R.START + index * R.DAY
        events.append({
            "kind": "decision", "evidence_id": f"d{index}",
            "recorded_at_ns": day + R.SECOND, "day_start_ns": day,
            "valid": True, "target_long": targets.get(index, False),
        })
        events.append({
            "kind": "reference", "evidence_id": f"r{index}",
            "recorded_at_ns": day + R.HOUR + 3 * R.SECOND,
            "observed_at_ns": day + R.HOUR + 2 * R.SECOND,
            "window_start_ns": day + R.HOUR, "valid": True,
            "coverage_valid": True, "price": prices.get(index, "100"),
        })
    events.append({
        "kind": "reference", "evidence_id": "terminal",
        "recorded_at_ns": R.TERMINAL + 3 * R.SECOND,
        "observed_at_ns": R.TERMINAL + 2 * R.SECOND,
        "window_start_ns": R.TERMINAL, "valid": True,
        "coverage_valid": True, "price": prices.get("terminal", "120"),
    })
    events = sorted(
        (event for event in events
         if event["recorded_at_ns"] <= as_of and event["evidence_id"] not in missing),
        key=lambda event: event["recorded_at_ns"],
    )
    report = {
        "schema": "kraken-btc-cost-band-forward-report-v1",
        "registration_sha256": R.FORWARD_SHA256,
        "collector_registration_sha256": R.COLLECTOR_SHA256,
        "study_start_ns": R.START, "study_end_exclusive_ns": R.END,
        "terminal_window_start_ns": R.TERMINAL, "duration_days": 89,
        "as_of_ns": as_of, "computed_at_ns": as_of + R.SECOND,
        "cash_currency": "USD", "initial_cash_each_model": "10000",
        "costs": deepcopy(R.BASE_COSTS), "model_count": 8,
        "source_mode": "synthetic", "source_admission": False,
        "contemporaneous_validation": False, "live_orders": False,
        "snapshot": {"snapshot_chain_sha256": "1" * 64},
        "source_sha256": {"old_valid_source.py": "2" * 64},
        "freeze_receipt_sha256": "3" * 64,
        "candidate_decisions": [], "recovered_references": [],
    }
    if as_of < R.START:
        report.update(
            status="awaiting_comparison_start", coverage={"complete": False},
            models={
                f"{policy}/{scenario}": {
                    "policy": policy, "scenario": scenario, "status": "pending",
                    "declared_initial_cash": "10000",
                }
                for policy in R.POLICIES for scenario in R.SLIPPAGE
            },
        )
        return report
    original = L.build_report(events, study_start_ns=R.START, as_of_ns=as_of, duration_days=89)
    models = original["models"]
    for scenario in R.SLIPPAGE:
        candidate = deepcopy(models[f"sma200/{scenario}"])
        candidate["policy"] = "sma200_symmetric_80bps"
        models[f"sma200_symmetric_80bps/{scenario}"] = candidate
    report.update(
        status="prefix" if as_of < R.TERMINAL + R.MINUTE else "terminal",
        models=models, coverage=original["coverage"],
    )
    return report


def selected_fill(day, side, price="100", *, observed_offset=2, recorded_offset=3):
    window = R.START + day * R.DAY + R.HOUR
    return {
        "side": side, "terminal": False, "window_start_ns": window,
        "observed_at_ns": window + observed_offset * R.SECOND,
        "recorded_at_ns": window + recorded_offset * R.SECOND,
        "evidence_id": f"r{day}", "reference_price": price,
    }


def fractional_replay(fills, scenario):
    """A separate rational ledger selects tiers from its own exact gross volume."""
    schedule = R.registration()["fee_schedule"]
    cash, units, fees = Fraction(10000), Fraction(0), Fraction(0)
    history, expected = [], []
    slip = Fraction(5 if scenario == "base" else 25, 10000)
    for fill in fills:
        clock = fill["observed_at_ns"]
        history = [(when, gross) for when, gross in history if clock - when < 30 * R.DAY]
        prior = sum((gross for _, gross in history), Fraction(0))
        tier = max(index for index, limit in enumerate(schedule["thresholds_usd"]) if prior >= limit)
        fee = Fraction(schedule["taker_bps"][tier], 10000)
        price = Fraction(fill["reference_price"])
        if fill["side"] == "buy":
            effective = price * (1 + slip)
            units = cash / (effective * (1 + fee))
            gross = units * effective
            cash = Fraction(0)
        else:
            effective = price * (1 - slip)
            gross = units * effective
            cash = gross * (1 - fee)
            units = Fraction(0)
        commission = gross * fee
        fees += commission
        history.append((clock, gross))
        expected.append({"cash_after": cash, "units_after": units, "gross": gross,
                         "fee": commission, "fee_bps": fee * 10000,
                         "pre_order_volume_usd": prior})
    return cash, units, fees, expected


class FeeReplayTests(unittest.TestCase):
    def assertFraction(self, actual, expected):
        with localcontext() as context:
            context.prec = 100
            wanted = Decimal(expected.numerator) / Decimal(expected.denominator)
            self.assertLess(abs(Decimal(actual) - wanted), Decimal("1e-65"))

    def replay(self, source):
        return R.build_report(source, report_sha256="4" * 64)

    def test_prestart_all_pending_and_older_provenance_preserved(self):
        source = source_report(as_of=R.START - R.HOUR)
        result = self.replay(source)
        self.assertEqual(len(result["models"]), 8)
        self.assertEqual({model["state"] for model in result["models"].values()}, {"pending"})
        self.assertTrue(all(model["net_account_pnl_usd"] is None for model in result["models"].values()))
        self.assertEqual(result["source_report_provenance"]["source_sha256"], source["source_sha256"])
        self.assertFalse(result["source_admission"])

    def test_independent_fraction_multiple_cycles_and_scenarios(self):
        fills = [selected_fill(0, "buy"), selected_fill(1, "sell", "110"),
                 selected_fill(2, "buy", "80"), selected_fill(33, "sell", "90")]
        for scenario in R.SLIPPAGE:
            actual = R.funded_replay(fills, scenario, R.registration()["fee_schedule"])
            cash, units, fees, expected = fractional_replay(fills, scenario)
            for key, value in (("cash", cash), ("units", units), ("fees", fees)):
                self.assertFraction(actual[key], value)
            for received, wanted in zip(actual["ledger"], expected):
                for key, value in wanted.items():
                    self.assertFraction(received[key], value)
            self.assertEqual(actual["ledger"][0]["fee_bps"], 80)
            self.assertEqual(actual["ledger"][1]["fee_bps"], 60)
            self.assertEqual(actual["ledger"][3]["fee_bps"], 80)

    def test_first_funded_gross_does_not_unlock_10000_tier(self):
        actual = R.funded_replay([selected_fill(0, "buy"), selected_fill(1, "sell")],
                                "base", R.registration()["fee_schedule"])
        self.assertLess(actual["ledger"][0]["gross"], 10000)
        self.assertFraction(actual["ledger"][0]["gross"], Fraction(10000) / Fraction("1.008"))
        self.assertEqual(actual["ledger"][1]["fee_bps"], 60)

    def test_observed_clock_strict_thirty_day_expiry(self):
        first = selected_fill(0, "buy", observed_offset=20, recorded_offset=40)
        for offset, expected in ((19, 60), (20, 80), (21, 80)):
            second = selected_fill(30, "sell", observed_offset=offset, recorded_offset=50)
            result = R.funded_replay([first, second], "base", R.registration()["fee_schedule"])
            self.assertEqual(result["ledger"][1]["fee_bps"], expected)
            self.assertEqual(bool(result["ledger"][1]["expired_observed_times_ns"]), expected == 80)

    def test_every_fixed_tier_and_boundary(self):
        schedule = R.registration()["fee_schedule"]
        for index, (limit, bps) in enumerate(zip(schedule["thresholds_usd"], schedule["taker_bps"])):
            self.assertEqual(R.fee_rate(Decimal(limit), schedule), Decimal(bps) / 10000)
            if index:
                self.assertEqual(R.fee_rate(Decimal(limit) - Decimal(".01"), schedule),
                                 Decimal(schedule["taker_bps"][index - 1]) / 10000)

    def test_known_flat_prefix_reports_profit_before_terminal(self):
        source = source_report({0: True}, as_of=R.START + 2 * R.DAY, prices={1: "110"})
        result = self.replay(source)
        model = result["models"]["sma200/base"]
        self.assertEqual(model["state"], "flat_known")
        self.assertGreater(Decimal(model["flat_cash_net_pnl_usd"]), 0)
        self.assertEqual(model["flat_cash_net_pnl_usd"], model["closed_cycle_net_pnl_usd"])
        self.assertIsNone(model["terminal_net_pnl_usd"])
        self.assertEqual(model["open_entry_fee_paid_usd"], "0")

    def test_open_prefix_preserves_completed_cycles_and_paid_entry_fee(self):
        source = source_report({0: True, 2: True}, as_of=R.START + 2 * R.DAY + 2 * R.HOUR)
        model = self.replay(source)["models"]["sma200/stress"]
        self.assertEqual(model["state"], "open_inventory")
        self.assertIsNone(model["net_account_pnl_usd"])
        self.assertEqual(len(model["realized_cycles"]), 1)
        self.assertGreater(Decimal(model["open_entry_fee_paid_usd"]), 0)
        self.assertGreater(Decimal(model["last_known_units_btc"]), 0)

    def test_unresolved_transition_retains_last_known_units(self):
        source = source_report({0: True}, missing=("r1",))
        model = self.replay(source)["models"]["sma200/base"]
        self.assertEqual(model["state"], "unresolved")
        self.assertGreater(Decimal(model["last_known_units_btc"]), 0)
        self.assertIsNone(model["flat_cash_net_pnl_usd"])
        self.assertIsNone(model["terminal_net_cash_usd"])
        self.assertEqual(len(model["fills"]), 1)

    def test_unresolved_cash_does_not_become_known_profit(self):
        source = source_report(missing=("d1",))
        model = self.replay(source)["models"]["sma200/base"]
        self.assertEqual(model["last_known_cash_usd"], "10000")
        self.assertEqual(model["state"], "unresolved")
        self.assertIsNone(model["net_account_pnl_usd"])

    def test_missing_unused_references_keep_cash_and_coverage_failure(self):
        source = source_report(missing=tuple(f"r{i}" for i in range(89)) + ("terminal",))
        result = self.replay(source)
        self.assertFalse(result["coverage"]["complete"])
        self.assertEqual(result["models"]["cash/base"]["terminal_net_cash_usd"], "10000")
        self.assertEqual(result["models"]["sma200/base"]["state"], "flat_known")
        self.assertEqual(result["models"]["buy_hold/base"]["state"], "unresolved")

    def test_terminal_retained_units_full_sale_and_no_mark_inference(self):
        source = source_report({i: True for i in range(89)})
        source["models"]["sma200/base"]["valuation"] = {"equity": "999999999999"}
        result = self.replay(source)
        model = result["models"]["sma200/base"]
        self.assertEqual(model["state"], "flat_known")
        self.assertTrue(model["fills"][-1]["terminal"])
        self.assertEqual(model["fills"][0]["quantity"], model["fills"][-1]["quantity"])
        self.assertIsNotNone(model["terminal_net_pnl_usd"])
        self.assertFalse(model["daily_path_computed"])
        self.assertIsNone(model["drawdown"])

    def test_missing_terminal_retains_inventory_and_unknown_result(self):
        source = source_report({i: True for i in range(89)}, missing=("terminal",))
        model = self.replay(source)["models"]["sma200/base"]
        self.assertEqual(model["state"], "unresolved")
        self.assertEqual(model["unresolved_since_ns"], R.TERMINAL)
        self.assertIsNone(model["terminal_net_pnl_usd"])

    def test_original_input_is_unchanged(self):
        source = source_report({0: True})
        original = deepcopy(source)
        result = self.replay(source)
        result["coverage"]["complete"] = "changed"
        result["source_report_provenance"]["source_sha256"].clear()
        self.assertEqual(source, original)

    def test_invalid_report_bindings_rejected(self):
        source = source_report()
        for key, value in (("schema", "wrong"), ("registration_sha256", "0" * 64),
                           ("collector_registration_sha256", "0" * 64), ("duration_days", 90),
                           ("study_start_ns", R.START - R.DAY), ("cash_currency", "USDT"),
                           ("source_admission", True), ("model_count", 6)):
            altered = deepcopy(source)
            altered[key] = value
            with self.subTest(key=key), self.assertRaises(R.FeeReplayError):
                self.replay(altered)
        source["costs"]["fee_bps_each_fill"] = "10"
        with self.assertRaises(R.FeeReplayError):
            self.replay(source)

    def test_tampered_static_amount_is_rejected(self):
        source = source_report({0: True})
        source["models"]["sma200/base"]["fills"][0]["fee"] = "0"
        with self.assertRaisesRegex(R.FeeReplayError, "source_static_fill_arithmetic"):
            self.replay(source)

    def test_scenario_reference_mismatch_rejected(self):
        source = source_report({0: True})
        source["models"]["sma200/base"]["fills"][0]["observed_at_ns"] += 1
        with self.assertRaisesRegex(R.FeeReplayError, "cost_scenario_reference_mismatch"):
            self.replay(source)

    def test_duplicate_window_and_late_ack_rejected(self):
        for alteration in ("duplicate", "late"):
            source = source_report({0: True})
            for scenario in R.SLIPPAGE:
                model = source["models"][f"sma200/{scenario}"]
                if alteration == "duplicate":
                    model["fills"].insert(1, deepcopy(model["fills"][0]))
                else:
                    model["fills"][0]["recorded_at_ns"] = R.START + R.HOUR + R.MINUTE
            with self.subTest(alteration=alteration), self.assertRaises(R.FeeReplayError):
                self.replay(source)

    def test_terminal_value_and_unknown_state_cannot_be_promoted(self):
        source = source_report(missing=("d1",))
        source["models"]["sma200/base"]["terminal_net_cash"] = "10000"
        with self.assertRaisesRegex(R.FeeReplayError, "terminal_cash_status"):
            self.replay(source)
        source = source_report()
        source["models"]["cash/base"]["net_pnl"] = "1"
        with self.assertRaisesRegex(R.FeeReplayError, "terminal_result_value"):
            self.replay(source)

    def test_cli_hash_freeze_exclusive_output_and_old_provenance(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source_path, freeze_path, output = [directory / name for name in ("input.json", "freeze.json", "output.json")]
            raw = json.dumps(source_report(as_of=R.START - R.HOUR)).encode()
            source_path.write_bytes(raw)
            freeze = {
                "schema": "kraken-fee-replay-source-freeze-v1",
                "registration_sha256": R.REGISTRATION_SHA256,
                "source_sha256": R.source_hashes(), "frozen_at_ns": R.START - R.HOUR,
                "independent_review_passed": True, "synthetic_tests_passed": True,
            }
            freeze_path.write_text(json.dumps(freeze))
            arguments = ["--report", str(source_path), "--report-sha256", R.digest(raw),
                         "--freeze", str(freeze_path), "--output", str(output)]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(R.main(arguments), 0)
            result = json.loads(output.read_text())
            self.assertEqual(result["input_report_sha256"], R.digest(raw))
            self.assertEqual(len(result["models"]), 8)
            with self.assertRaisesRegex(R.FeeReplayError, "output_already_exists"):
                R.main(arguments)
            with self.assertRaises(AuditError):
                R.evaluate(source_path, "0" * 64, freeze_path)
            freeze["frozen_at_ns"] = R.START
            freeze_path.write_text(json.dumps(freeze))
            with self.assertRaisesRegex(R.FeeReplayError, "source_freeze_mismatch"):
                R.evaluate(source_path, R.digest(raw), freeze_path)


if __name__ == "__main__":
    unittest.main()
