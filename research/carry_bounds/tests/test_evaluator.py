"""Synthetic economic counterexamples; never opens primary market archives."""
import io
import json
import os
import tempfile
import unittest
import zipfile
from decimal import Decimal as D
from fractions import Fraction as Q
from pathlib import Path
from unittest.mock import patch

from research.carry_bounds import evaluator as e


def candle(time, low="90", high="110", opened="100", volume="1", trades=1):
    return e.Candle(1, time, D(opened), D(high), D(low), D(opened), D(volume), trades, ())


def event(row, time, rate="0.01", hours=1):
    return e.Event(row, time, hours, D(rate), (str(time), str(hours), rate))


def candle_csv(time=0, scale=1, step=e.MINUTE, opened="100", volume="1", trades="1", close_override=None):
    row = [str(time*scale), opened, "110", "90", "100", volume,
           str(close_override if close_override is not None else (time+step)*scale-1), "1", trades, "0", "0", "0"]
    return (",".join(row)+"\n").encode()


SCENARIO = {"name": "synthetic", "adverse_price_bps_per_fill": "25",
            "spot_fee_bps_per_fill": "10", "perp_fee_bps_per_fill": "10"}


class ChargeWindows(unittest.TestCase):
    def test_negative_rate_reverses_mark_endpoints_and_zero_is_retained(self):
        marks = {0: candle(0, "80", "120"), e.HOUR: candle(e.HOUR, "60", "150")}
        debit = e.funding_range(Q(2), event(1, e.HOUR, "-0.1"), marks)
        credit = e.funding_range(Q(2), event(2, e.HOUR, "0.1"), marks)
        self.assertEqual((debit["lower"], debit["upper"]), (Q(-30), Q(-12)))
        self.assertEqual((credit["lower"], credit["upper"]), (Q(12), Q(30)))
        zero = e.funding_range(Q(2), event(3, e.HOUR, "0"), marks)
        self.assertEqual((zero["lower"], zero["upper"]), (Q(), Q()))
        with self.assertRaises(e.InvalidInput):
            e.funding_range(Q(2), event(3, e.HOUR, "0"), {0: marks[0]})

    def test_closed_hour_boundaries_require_every_adjacent_bar(self):
        self.assertEqual(e.intersecting_hours(e.HOUR, e.HOUR), [0, e.HOUR])
        self.assertEqual(e.intersecting_hours(e.HOUR, 2*e.HOUR), [0, e.HOUR, 2*e.HOUR])
        self.assertEqual(e.intersecting_hours(e.HOUR+1, 2*e.HOUR-1), [e.HOUR])
        marks = {e.HOUR: candle(e.HOUR)}
        with self.assertRaises(e.InvalidInput):
            e.funding_range(Q(1), event(1, e.HOUR+e.JITTER), marks)

    def test_closed_entry_exit_touches_are_ambiguous(self):
        entry, exit = e.HOUR, 4*e.HOUR
        # Equalities at each of the four relevant boundary contacts are unknown.
        for time in (entry-e.JITTER, entry+e.MINUTE+e.JITTER,
                     exit-e.JITTER, exit+e.MINUTE+e.JITTER):
            self.assertEqual(e.classify(event(1, time), entry, exit), "ambiguous")
        self.assertEqual(e.classify(event(1, entry-e.JITTER-1), entry, exit), "excluded")
        self.assertEqual(e.classify(event(1, entry+e.MINUTE+e.JITTER+1), entry, exit), "held")
        self.assertEqual(e.classify(event(1, exit-e.JITTER-1), entry, exit), "held")

    def test_one_orientation_cannot_hide_schedule_change_or_missing_charge(self):
        # Prior interval explains a 2h gap; current interval does not. Neither wins.
        events = [event(1, 0, hours=2), event(2, 2*e.HOUR, hours=1), event(3, 3*e.HOUR)]
        errors = []
        result = e.clock_coverage(events, e.MINUTE, 3*e.HOUR+e.MINUTE, True, errors)
        self.assertTrue(any(x["code"] == "dual_cadence_failure" for x in errors))
        self.assertTrue(result["cadence_checks"][0]["previous_interval_forward_pass"])
        self.assertFalse(result["cadence_checks"][0]["current_interval_backward_pass"])
        for index in (1, 2):
            missing = [event(i, i*e.HOUR) for i in range(4) if i != index]
            errors = []
            e.clock_coverage(missing, e.MINUTE, 3*e.HOUR+e.MINUTE, True, errors)
            self.assertTrue(any(x["code"] == "dual_cadence_failure" for x in errors))

    def test_both_orientations_allow_only_declared_thirty_second_clock_tolerance(self):
        for jitter, expected in ((30000, True), (30001, False)):
            errors = []
            r = e.clock_coverage([event(1, 0), event(2, e.HOUR+jitter)], e.MINUTE,
                                 e.HOUR+2*e.MINUTE, True, errors)
            self.assertEqual(r["cadence_checks"][0]["previous_interval_forward_pass"], expected)
            self.assertEqual(r["cadence_checks"][0]["current_interval_backward_pass"], expected)

    def test_synthetic_successor_has_no_cashflow_and_requires_explicit_c6(self):
        events = [event(1, 0), event(2, e.HOUR)]
        errors = []
        r = e.clock_coverage(events, e.MINUTE, e.HOUR+e.MINUTE, True, errors)
        self.assertEqual(errors, [])
        self.assertEqual(r["tail"]["status"], "assumed_tail_coverage")
        self.assertFalse(r["tail"]["observed"])
        self.assertIsNone(r["tail"]["cashflow"])
        self.assertEqual(len(r["events"]), 2)
        errors = []
        e.clock_coverage(events, e.MINUTE, e.HOUR+e.MINUTE, False, errors)
        self.assertTrue(any(x["code"] == "missing_tail_coverage" for x in errors))
        errors = []
        e.clock_coverage(events, e.MINUTE, 2*e.HOUR, True, errors)
        self.assertTrue(any(x["code"] == "tail_window_not_after_exit" for x in errors))

    def test_head_cannot_be_invented_and_post_exit_gap_is_checked(self):
        errors = []
        e.clock_coverage([event(1, e.HOUR), event(2, 2*e.HOUR)], e.MINUTE, e.HOUR+e.MINUTE, True, errors)
        self.assertTrue(any(x["code"] == "missing_observed_head" for x in errors))
        errors = []
        r = e.clock_coverage([event(1, 0), event(2, e.HOUR), event(3, 3*e.HOUR)],
                             e.MINUTE, e.HOUR+e.MINUTE, True, errors)
        self.assertEqual(r["tail"]["status"], "observed_post_exit")
        self.assertTrue(any(x["code"] == "dual_cadence_failure" for x in errors))


class InputIntegrity(unittest.TestCase):
    def test_funding_duplicates_nan_fractional_interval_wrong_units_fail(self):
        for body in ("1000,1,0.1\n1000,1,-0.2\n", "1000,1,NaN\n", "1000,1.5,0.1\n",
                     "1000,0,0.1\n", "1000000000000000,1,0.1\n", "2000,1,0.1\n1000,1,0.1\n"):
            errors = []
            e.parse_funding((",".join(e.FUNDING_HEADER)+"\n"+body).encode(), 0, 10000, errors)
            self.assertTrue(errors, body)
        errors = []
        parsed = e.parse_funding(b"calc_time,funding_interval_hours,last_funding_rate\n1000,1,-0.01\n2000,1,0\n", 0, 10000, errors)
        self.assertEqual(errors, [])
        self.assertEqual(parsed[0].row, 2)
        self.assertEqual(parsed[0].original, ("1000", "1", "-0.01"))

    def test_spot_microseconds_and_futures_milliseconds_are_not_guessed(self):
        time = 10*e.MINUTE
        for scale in (1, 1000):
            errors = []
            bars = e.parse_candles(candle_csv(time, scale), "test", e.MINUTE, scale, time, time+e.MINUTE, False, errors)
            self.assertEqual(list(bars), [time])
            self.assertFalse(errors)
            errors = []
            e.parse_candles(candle_csv(time, scale), "test", e.MINUTE, 1000 if scale == 1 else 1,
                            time, time+e.MINUTE, False, errors)
            self.assertTrue(errors)

    def test_invalid_ohlc_close_duplicate_and_no_activity_remain_failures(self):
        for content in (candle_csv(opened="120"), candle_csv(close_override=e.MINUTE),
                        candle_csv()+candle_csv()):
            errors = []
            e.parse_candles(content, "test", e.MINUTE, 1, 0, e.HOUR, False, errors)
            self.assertTrue(errors)
        # Zero-volume/zero-trade mark candles remain legal; endpoint activity is a separate gate.
        errors = []
        bars = e.parse_candles(candle_csv(volume="0", trades="0"), "test", e.MINUTE, 1, 0, e.HOUR, False, errors)
        self.assertFalse(errors)
        self.assertEqual(bars[0].trades, 0)

    def test_read_is_bounded_hashed_and_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"input"
            path.write_bytes(b"trusted")
            self.assertEqual(e.ImmutableInputs().read(path, e.sha(b"trusted")), b"trusted")
            for digest, limit in (("0"*64, 100), (e.sha(b"trusted"), 3)):
                with self.assertRaises(e.InvalidInput):
                    e.ImmutableInputs().read(path, digest, limit)
            link = Path(directory)/"link"
            link.symlink_to(path)
            with self.assertRaises(e.InvalidInput):
                e.ImmutableInputs().read(link, e.sha(b"trusted"))

    def test_fifo_and_replaced_path_fail_without_blocking_or_silent_substitution(self):
        with tempfile.TemporaryDirectory() as directory:
            fifo = Path(directory)/"fifo"
            os.mkfifo(fifo)
            with self.assertRaises(e.InvalidInput):
                e.ImmutableInputs().read(fifo, e.sha(b""))
            path = Path(directory)/"input"
            path.write_bytes(b"trusted")
            other = Path(directory)/"other"
            other.write_bytes(b"trusted")
            original_fstat = os.fstat
            calls = []
            def replace_at_second_stat(fd):
                calls.append(fd)
                if len(calls) == 2:
                    os.replace(other, path)
                return original_fstat(fd)
            with patch.object(e.os, "fstat", side_effect=replace_at_second_stat):
                with self.assertRaises(e.InvalidInput):
                    e.ImmutableInputs().read(path, e.sha(b"trusted"))

    def test_same_length_in_place_mutation_is_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"input"
            path.write_bytes(b"trusted")
            original_fstat = os.fstat
            calls = []
            def mutate_at_second_stat(fd):
                calls.append(fd)
                if len(calls) == 2:
                    path.write_bytes(b"altered")
                return original_fstat(fd)
            with patch.object(e.os, "fstat", side_effect=mutate_at_second_stat):
                with self.assertRaises(e.InvalidInput):
                    e.ImmutableInputs().read(path, e.sha(b"trusted"))

    def test_official_checksum_member_and_inflation_fail_closed(self):
        def archive(names):
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as z:
                for name in names:
                    z.writestr(name, b"abc")
            return buffer.getvalue()
        raw = archive(["expected.csv"])
        checksum = (e.sha(raw)+"  expected.zip\n").encode()
        self.assertEqual(e.inflate(raw, checksum, "expected.zip", "expected.csv", 3), b"abc")
        for member, size in (("other.csv", 3), ("expected.csv", e.MAX_FILE+1), ("expected.csv", 2)):
            with self.assertRaises(e.InvalidInput):
                e.inflate(raw, checksum, "expected.zip", member, size)
        for raw2, checksum2 in ((raw, b"0"*64+b"  expected.zip\n"), (raw, (e.sha(raw)+" other.zip").encode()),
                                (archive(["expected.csv", "extra.csv"]), None)):
            checksum2 = checksum2 or (e.sha(raw2)+" expected.zip").encode()
            with self.assertRaises(e.InvalidInput):
                e.inflate(raw2, checksum2, "expected.zip", "expected.csv", 3)

    def test_freeze_receipt_rejects_source_drift_and_outcome_without_review(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"freeze.json"
            base = {"plan_sha256": e.PLAN_SHA256, "source_sha256": {"source": "old"},
                    "independent_review_passed": True, "synthetic_tests_passed": True, "outcomes_authorized": True}
            path.write_text(json.dumps(base))
            with patch.object(e, "source_hashes", return_value={"source": "new"}):
                with self.assertRaises(e.InvalidInput):
                    e.verify_freeze(path)
            with patch.object(e, "source_hashes", return_value={"source": "old"}):
                self.assertEqual(e.verify_freeze(path)["receipt"], base)
                base["independent_review_passed"] = False
                path.write_text(json.dumps(base))
                with self.assertRaises(e.InvalidInput):
                    e.verify_freeze(path)


class EconomicsAndMargin(unittest.TestCase):
    def endpoints(self, spot_exit="100", perp_exit="100"):
        return {"spot_entry": candle(0), "spot_exit": candle(e.HOUR, opened=spot_exit),
                "perp_entry": candle(0), "perp_exit": candle(e.HOUR, opened=perp_exit)}

    def test_flat_market_loses_four_fees_and_all_four_adverse_fills(self):
        econ = e.economics(self.endpoints(), SCENARIO)
        q = econ["quantity_sol_constant"]
        self.assertEqual(econ["raw_paired_trade_pnl"], 0)
        self.assertEqual(econ["adverse_price_drag"], q)  # 4 * 100 * 25bps = 1/SOL.
        self.assertEqual(len(econ["four_fee_legs"]), 4)
        self.assertEqual(econ["four_fees_total"], q*Q(2, 5))
        self.assertEqual(econ["nonfunding_net"], -q*Q(7, 5))
        self.assertGreaterEqual(econ["spot_cash_unused_separate"], 0)
        self.assertLess(econ["perp_initial_margin_after_entry_fee"], 7500)
        self.assertEqual(econ["perp_initial_margin_after_entry_fee"], 7500-econ["four_fee_legs"]["perp_entry"])
        self.assertEqual(q, Q(2500)/(Q("100.25")*Q("1.001")))

    def test_matched_quantity_removes_common_move_but_retains_basis_change(self):
        econ = e.economics(self.endpoints("200", "210"), SCENARIO)
        self.assertEqual(econ["raw_paired_trade_pnl"], -10*econ["quantity_sol_constant"])
        self.assertTrue(econ["basis_identity_exact"])
        self.assertEqual(econ["raw_basis_change"], 10)
        common = e.economics(self.endpoints("200", "200"), SCENARIO)
        self.assertEqual(common["raw_paired_trade_pnl"], 0)
        self.assertEqual(common["quantity_sol_constant"], econ["quantity_sol_constant"])

    def test_fee_reserve_can_fail_stress_even_with_positive_cash(self):
        econ = {"quantity_sol_constant": Q(1), "adverse_prices": {"perp_entry": Q(100)},
                "perp_initial_margin_after_entry_fee": Q(10), "perp_fee_rate": Q(1, 100)}
        result = e.margin_bounds(econ, [], [], {0: candle(0, high="100")}, [0])
        self.assertEqual(result["minimum_conditional_margin_lower"], 10)
        self.assertEqual(result["breach_hours"], [0])
        self.assertFalse(result["historical_liquidation_survival_verified"])

    def test_future_credit_cannot_rescue_earlier_drawdown_but_possible_debit_counts(self):
        econ = {"quantity_sol_constant": Q(1), "adverse_prices": {"perp_entry": Q(100)},
                "perp_initial_margin_after_entry_fee": Q(100), "perp_fee_rate": Q(0)}
        events = [event(1, e.HOUR, "1"), event(2, e.HOUR, "-1")]
        ranges = [{"row": 1, "lower": Q(50)}, {"row": 2, "lower": Q(-20)}]
        marks = {0: candle(0, high="200"), e.HOUR: candle(e.HOUR, high="100"), 2*e.HOUR: candle(2*e.HOUR, high="100")}
        result = e.margin_bounds(econ, ranges, events, marks, list(marks))
        self.assertEqual([r["conditional_margin_lower"] for r in result["hours"]], [-20, 80, 130])
        self.assertEqual(result["hours"][0]["positive_credit_rows_available"], [])
        self.assertEqual(result["hours"][0]["negative_debit_rows_possible"], [2])
        self.assertEqual(result["breach_hours"], [0])
        self.assertFalse(result["spot_assets_or_cash_transferred"])

    def test_exact_credit_and_debit_availability_equalities(self):
        econ = {"quantity_sol_constant": Q(1), "adverse_prices": {"perp_entry": Q(100)},
                "perp_initial_margin_after_entry_fee": Q(100), "perp_fee_rate": Q(0)}
        events = [event(1, e.HOUR-e.JITTER, "1"), event(2, 2*e.HOUR+e.JITTER, "-1")]
        result = e.margin_bounds(econ, [{"row": 1, "lower": Q(5)}, {"row": 2, "lower": Q(-8)}],
                                 events, {e.HOUR: candle(e.HOUR, high="100")}, [e.HOUR])
        self.assertEqual(result["minimum_conditional_margin_lower"], 97)

    def test_unknown_funding_is_never_zero_and_endpoint_algebra_remains(self):
        plan = {"unchanged_v2_economic_and_execution_sections": {"cost_scenarios": [SCENARIO, SCENARIO]}}
        state = {"entry": e.MINUTE, "exit": e.HOUR+e.MINUTE, "events": [event(1, e.HOUR)],
                 "mark": {0: candle(0)}, "endpoints": self.endpoints(), "path": [0]}
        validation = {"validation_failures": [{"scope": "funding_mark", "code": "missing_event_mark"}]}
        report = e.evaluate(plan, validation, state)
        for result in report["scenarios"]:
            self.assertIsNone(result["conditional_funding_interval"])
            self.assertIsNone(result["conditional_net_interval"])
            self.assertEqual(result["conditional_margin"]["status"], "unknown")
            self.assertIn("validated_nonfunding_components", result)
        self.assertEqual(report["decision"], "inconclusive")

    def test_missing_holding_path_outside_charge_windows_vetoes_totals(self):
        plan = {"unchanged_v2_economic_and_execution_sections": {"cost_scenarios": [SCENARIO, SCENARIO]}}
        state = {"entry": e.MINUTE, "exit": 3*e.HOUR+e.MINUTE, "events": [event(1, e.HOUR, "1")],
                 "mark": {0: candle(0), e.HOUR: candle(e.HOUR)}, "endpoints": self.endpoints(), "path": [0,e.HOUR,2*e.HOUR]}
        validation = {"validation_failures": [{"scope": "margin_path", "code": "missing_mark_path"}]}
        report = e.evaluate(plan, validation, state)
        for result in report["scenarios"]:
            self.assertIsNone(result["conditional_funding_interval"])
            self.assertIsNone(result["conditional_net_interval"])
            self.assertEqual(result["conditional_margin"]["status"], "unknown")
            self.assertEqual(result["economic_decision"], "inconclusive")
            self.assertEqual(len(result["validated_event_components_not_a_total"]), 1)
            self.assertIn("validated_nonfunding_components", result)


class SyntheticPipeline(unittest.TestCase):
    """Exercise schema -> coverage -> totals with invented constant prices only."""
    def inputs(self, rate="0.0001"):
        start, stop = e.utc_ms("2026-10-01T00:00:00Z"), e.utc_ms("2026-11-01T00:00:00Z")
        entry, exit = start+e.HOUR+e.MINUTE, stop-e.HOUR+e.MINUTE
        futures_header = (",".join(e.CANDLE_HEADER)+"\n").encode()
        archives = {"spot1h": b"".join(candle_csv(t,1000,e.HOUR) for t in range(start,stop,e.HOUR))}
        for name in ("USDⓈ-M trade1h", "USDⓈ-M mark1h"):
            archives[name] = futures_header+b"".join(candle_csv(t,1,e.HOUR) for t in range(start,stop,e.HOUR))
        for leg in ("spot", "perp"):
            for endpoint, time in (("entry", entry), ("exit", exit)):
                archives[f"{leg} {endpoint}1m"] = (futures_header if leg == "perp" else b"")+candle_csv(time, 1000 if leg == "spot" else 1)
        archives["funding archive corroboration only"] = (",".join(e.FUNDING_HEADER)+"\n"+
            "".join(f"{t},8,{rate}\n" for t in range(start,stop,8*e.HOUR))).encode()
        plan = {"unchanged_v2_economic_and_execution_sections": {
                    "pilot": {"entry_minute_open_utc": "2026-10-01T01:01:00Z", "exit_minute_open_utc": "2026-10-31T23:01:00Z"},
                    "cost_scenarios": [SCENARIO, {**SCENARIO, "name": "synthetic_second"}]},
                "report_contract": {"required_status_flags": e.REQUIRED_FLAGS},
                "unverified_conditions_required_for_any_numeric_bound": [{"id": f"C{i}", "condition": "synthetic test"} for i in range(1,7)]}
        return plan, archives

    def test_end_to_end_flat_prices_and_small_credit_reject_both_scenarios(self):
        plan, archives = self.inputs()
        validation, state = e.validate(plan, archives, {"synthetic": True})
        self.assertEqual(validation["validation_failures"], [])
        self.assertTrue(validation["no_funding_aggregates_rate_sign_summaries_prices_or_returns_emitted"])
        encoded = json.dumps(validation)
        self.assertNotIn("original_record", encoded)
        self.assertNotIn("0.0001", encoded)
        report = e.evaluate(plan, validation, state)
        self.assertEqual(report["decision"], "reject_current_pilot_conditional_economics")
        for result in report["scenarios"]:
            q = result["validated_nonfunding_components"]["quantity_sol_constant"]
            # 92 held synthetic 8-hour events. All mark ranges are [90,110].
            self.assertEqual(result["conditional_funding_interval"], {"lower": 92*q*Q("0.0001")*90,
                                                                      "upper": 92*q*Q("0.0001")*110})
            self.assertEqual(result["conditional_full_capital_return_interval"]["lower"], result["conditional_net_interval"]["lower"]/10000)
            self.assertFalse(report["profitable_strategy_established"])
            self.assertFalse(any(validation["required_status_flags"].values()))

    def test_inactive_exact_endpoint_vetoes_execution_and_totals(self):
        plan, archives = self.inputs()
        time = e.utc_ms("2026-10-01T01:01:00Z")
        archives["spot entry1m"] = candle_csv(time,1000,volume="0",trades="0")
        validation, state = e.validate(plan, archives, {})
        self.assertTrue(any(x["code"] == "endpoint_unavailable_or_inactive" for x in validation["validation_failures"]))
        for result in e.evaluate(plan, validation, state)["scenarios"]:
            self.assertIsNone(result["conditional_net_interval"])
            self.assertEqual(result["component_status"], "execution_prices_unknown")

    def test_zero_rate_boundary_overlap_is_unknown_not_free_funding(self):
        plan, archives = self.inputs("0")
        entry = e.utc_ms("2026-10-01T01:01:00Z")
        lines = archives["funding archive corroboration only"].decode().splitlines()
        lines.insert(2, f"{entry},8,0")
        archives["funding archive corroboration only"] = ("\n".join(lines)+"\n").encode()
        validation, state = e.validate(plan, archives, {})
        self.assertTrue(any(x["code"] == "boundary_ambiguous" for x in validation["validation_failures"]))
        for result in e.evaluate(plan, validation, state)["scenarios"]:
            self.assertIsNone(result["conditional_funding_interval"])
            self.assertIsNone(result["conditional_net_interval"])


if __name__ == "__main__":
    unittest.main()
