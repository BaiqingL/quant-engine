import copy
from decimal import Decimal, localcontext
import json
import unittest

from research.btc_paper import replay as r


START = 1_704_067_200_000


class Events:
    def __init__(self):
        self.rows = []

    def add(self, kind, at, **fields):
        event = {"kind": kind, "event_id": f"event-{len(self.rows)}", "observed_at_ms": at}
        if kind != "tick":
            event.update(venue="binance_spot", symbol="BTCUSDT", source_id="synthetic",
                         source_sha256="0" * 64)
        event.update(fields)
        self.rows.append(event)
        return event

    def close(self, day, at, value="100", **fields):
        return self.add("daily_close", at, day_open_ms=day, source_close_ms=day + r.DAY - 1,
                        close=value, closing_hour_volume="100", closing_hour_trades=10, **fields)

    def trade(self, at, price="100", **fields):
        defaults = {"exchange_time_ms": at, "price": price, "quantity": "1",
                    "trade_id": f"trade-{len(self.rows)}"}
        defaults.update(fields)
        return self.add("trade", at, **defaults)

    def bbo(self, at, **fields):
        defaults = {"exchange_time_ms": at, "bid": "99", "ask": "101",
                    "bid_quantity": "1000", "ask_quantity": "1000"}
        defaults.update(fields)
        return self.add("bbo", at, **defaults)

    def ordered(self):
        return sorted(self.rows, key=lambda event: event["observed_at_ms"])


def fixture(days=2, *, long=True, terminal_price="150"):
    events = Events()
    events.add("tick", START - 2)
    for k in range(r.LOOKBACK, 0, -1):
        events.close(START - k * r.DAY, START - 1, "110" if long and k == 1 else "100")
    for k in range(days):
        day = START + k * r.DAY
        if k:
            events.close(day - r.DAY, day, "110" if long else "100")
        events.add("tick", day + 1)
        events.add("tick", day + r.HOUR - r.MINUTE)
        events.bbo(day + r.HOUR + 9)
        events.trade(day + r.HOUR + 10)
    terminal = START + days * r.DAY - r.HOUR
    events.add("tick", terminal - r.MINUTE)
    events.bbo(terminal + 9, bid="149", ask="151")
    events.trade(terminal + 10, price=terminal_price)
    events.add("tick", START + days * r.DAY)
    return events


def run(events, days=2):
    engine = r._Engine(study_start_ms=START, source_mode="synthetic", _days=days)
    for event in events.ordered():
        engine.consume(event)
    return engine.report()


def daily_trade(events, day=0):
    return next(row for row in events.rows if row["kind"] == "trade"
                and row["observed_at_ms"] == START + day * r.DAY + r.HOUR + 10)


class ReplayTests(unittest.TestCase):
    def test_all_six_full_90day_cases_and_honest_labels(self):
        events = fixture(90)
        result = r.replay(events.ordered(), study_start_ms=START, source_mode="unverified_external")
        self.assertEqual(len(result["models"]), 6)
        self.assertEqual(len(result["decisions"]), 90)
        self.assertEqual(len(result["observations"]), 91)
        self.assertTrue(result["coverage"]["complete"])
        self.assertFalse(result["contemporaneous_validation"])
        self.assertFalse(result["daily_path_computed"])
        self.assertIsNone(result["drawdown"])
        self.assertFalse(result["executable_quote_fill_simulator"])
        self.assertEqual(result["decision_provenance"], "offline_reconstructed_from_asserted_ticks")
        for policy in ("sma200", "buy_hold"):
            for scenario in ("base", "stress"):
                model = result["models"][f"{policy}/{scenario}"]
                self.assertEqual(model["terminal_status"], "known_cash")
                self.assertEqual(len(model["fills"]), 2)
                self.assertEqual(model["last_known_units"], "0")
        self.assertEqual(result["models"]["cash/base"]["terminal_pnl"], "0")
        self.assertGreater(Decimal(result["models"]["sma200/base"]["terminal_pnl"]),
                           Decimal(result["models"]["sma200/stress"]["terminal_pnl"]))
        json.dumps(result, allow_nan=False)

    def test_funded_formulas_retained_units_and_terminal_fees(self):
        result = run(fixture())
        for scenario, slip in r.SLIPPAGE.items():
            model = result["models"][f"sma200/{scenario}"]
            with localcontext() as ctx:
                ctx.prec = 90
                quantity = Decimal(10000) / (Decimal(100) * (1 + slip) * Decimal("1.001"))
                expected = quantity * Decimal(150) * (1 - slip) * Decimal(".999")
            self.assertLess(abs(Decimal(model["last_known_cash"]) - expected), Decimal("1e-40"))
            self.assertEqual(model["fills"][0]["quantity"], model["fills"][1]["quantity"])
            self.assertEqual(len(model["fills"]), 2)
            with localcontext() as ctx:
                ctx.prec = 50
                self.assertEqual(Decimal(model["fees"]), sum(Decimal(fill["fee"]) for fill in model["fills"]))

    def test_equality_selects_cash_and_strict_small_difference_is_preserved(self):
        events = fixture(long=False)
        result = run(events)
        self.assertFalse(result["decisions"][0]["target_long"])
        self.assertEqual(result["models"]["sma200/base"]["terminal_pnl"], "0")
        next(row for row in events.rows if row["kind"] == "daily_close" and row["day_open_ms"] == START - r.DAY)["close"] = "100." + "0" * 80 + "1"
        self.assertTrue(run(events)["decisions"][0]["target_long"])

    def test_signal_has_exact_200_cutoff_references(self):
        events = fixture()
        events.close(START - 201 * r.DAY, START - 1, "999999")
        result = run(events)
        refs = result["decisions"][0]["references"]
        self.assertEqual(len(refs), 200)
        self.assertEqual(refs[0]["day_open_ms"], START - r.DAY)
        self.assertEqual(refs[-1]["day_open_ms"], START - 200 * r.DAY)
        self.assertEqual(result["decisions"][0]["sum_daily_closes"], "20010")

    def test_pending_tick_then_close_then_later_tick_can_decide(self):
        events = fixture()
        last = next(row for row in events.rows if row["kind"] == "daily_close" and row["day_open_ms"] == START - r.DAY)
        last["observed_at_ms"] = START + 10
        events.add("tick", START + 10)
        events.add("tick", START + 11)
        result = run(events)
        self.assertEqual(result["decisions"][0]["decision_tick_ms"], START + 11)

    def test_last_millisecond_decision_works_but_deadline_tick_does_not(self):
        for offset, expected in ((r.MINUTE - 1, "decided"), (r.MINUTE, "missing_decision")):
            events = fixture()
            tick = next(row for row in events.rows if row["kind"] == "tick" and row["observed_at_ms"] == START + 1)
            tick["observed_at_ms"] = START + offset
            self.assertEqual(run(events)["decisions"][0]["status"], expected)

    def test_close_does_not_decide_without_tick_and_late_startup_is_not_backfilled(self):
        events = fixture()
        events.rows = [row for row in events.rows if not (row["kind"] == "tick" and row["observed_at_ms"] == START + 1)]
        result = run(events)
        self.assertEqual(result["decisions"][0]["status"], "missing_decision")
        self.assertEqual(result["models"]["sma200/base"]["fills"], [])
        late = r.replay([{"kind": "tick", "event_id": "late", "observed_at_ms": START + 91 * r.DAY}],
                        study_start_ms=START, source_mode="unverified_external")
        self.assertTrue(all(row["status"] == "missing_decision" for row in late["decisions"]))
        self.assertTrue(all(row["candidate"] is None for row in late["observations"]))
        self.assertIsNone(late["models"]["sma200/base"]["terminal_pnl"])

    def test_arm_boundaries_and_no_arming_from_trade(self):
        for offset, expected in ((r.HOUR - r.MINUTE - 1, "unarmed"), (r.HOUR - r.MINUTE, "valid_reference"),
                                 (r.HOUR - 1, "valid_reference"), (r.HOUR, "unarmed")):
            events = fixture()
            tick = next(row for row in events.rows if row["kind"] == "tick" and row["observed_at_ms"] == START + r.HOUR - r.MINUTE)
            tick["observed_at_ms"] = START + offset
            self.assertEqual(run(events)["observations"][0]["status"], expected)

    def test_reference_window_boundaries(self):
        for offset, expected in ((r.HOUR, "valid_reference"), (r.HOUR + r.MINUTE - 1, "valid_reference"),
                                 (r.HOUR + r.MINUTE, "missing_reference")):
            events = fixture()
            row = daily_trade(events)
            row["observed_at_ms"] = row["exchange_time_ms"] = START + offset
            self.assertEqual(run(events)["observations"][0]["status"], expected)

    def test_invalid_first_trade_is_consumed_and_cannot_choose_later_price(self):
        events = fixture()
        first = daily_trade(events)
        first["price"] = "0"
        events.trade(START + r.HOUR + 11, "1")
        result = run(events)
        self.assertEqual(result["observations"][0]["candidate"]["event_id"], first["event_id"])
        self.assertEqual(result["observations"][0]["status"], "invalid_reference")
        self.assertIsNone(result["models"]["sma200/base"]["terminal_pnl"])
        self.assertEqual(result["models"]["sma200/base"]["last_known_cash"], "10000")
        self.assertEqual(result["models"]["sma200/base"]["fills"], [])

    def test_first_valid_trade_is_used_even_when_later_more_favorable(self):
        events = fixture()
        events.trade(START + r.HOUR + 11, "1")
        result = run(events)
        self.assertEqual(result["models"]["sma200/base"]["fills"][0]["reference_price"], "100")

    def test_unknown_future_or_outside_source_trade_time_is_invalid(self):
        for value in (None, START + r.HOUR - 1, START + r.HOUR + 11, True):
            events = fixture()
            daily_trade(events)["exchange_time_ms"] = value
            self.assertEqual(run(events)["observations"][0]["status"], "invalid_reference")

    def test_reused_trade_identity_cannot_make_second_observation(self):
        events = fixture()
        daily_trade(events, 1)["trade_id"] = daily_trade(events)["trade_id"]
        result = run(events)
        self.assertEqual(result["observations"][1]["status"], "invalid_reference")
        # A retained-long day needs no fill, so financial state remains determined.
        self.assertEqual(result["models"]["sma200/base"]["status"], "determinate")
        self.assertFalse(result["coverage"]["complete"])

    def test_invalid_first_candidate_still_reserves_trade_identity(self):
        events = fixture()
        first = daily_trade(events)
        first["price"] = "0"
        daily_trade(events, 1)["trade_id"] = first["trade_id"]
        result = run(events)
        self.assertEqual(result["observations"][1]["status"], "invalid_reference")
        self.assertIn("reused", result["observations"][1]["candidate_error"])

    def test_outage_retains_earliest_missing_execution_before_later_decision(self):
        events = fixture()
        rows = [row for row in events.ordered() if row["observed_at_ms"] < START + r.HOUR]
        rows.append({"kind": "tick", "event_id": "resume", "observed_at_ms": START + r.DAY + r.MINUTE})
        engine = r._Engine(study_start_ms=START, source_mode="synthetic", _days=2)
        for row in rows:
            engine.consume(row)
        model = engine.report()["models"]["sma200/base"]
        self.assertEqual(model["unresolved_since"], START + r.HOUR)
        self.assertEqual(model["unresolved_reason"], "missing_reference")

    def test_missing_no_action_reference_preserves_financial_determinacy(self):
        events = fixture()
        events.rows.remove(daily_trade(events, 1))
        result = run(events)
        self.assertEqual(result["observations"][1]["status"], "missing_reference")
        self.assertEqual(result["models"]["sma200/base"]["status"], "determinate")
        self.assertIsNotNone(result["models"]["sma200/base"]["terminal_pnl"])
        self.assertFalse(result["coverage"]["complete"])

    def test_missing_needed_exit_keeps_units_and_never_terminal_recovers(self):
        events = fixture()
        next(row for row in events.rows if row["kind"] == "daily_close" and row["day_open_ms"] == START)["close"] = "1"
        events.rows.remove(daily_trade(events, 1))
        result = run(events)
        model = result["models"]["sma200/base"]
        self.assertEqual(model["status"], "indeterminate")
        self.assertGreater(Decimal(model["last_known_units"]), 0)
        self.assertEqual(model["last_known_units"], model["fills"][0]["quantity"])
        self.assertEqual(len(model["fills"]), 1)
        self.assertIsNone(model["terminal_pnl"])
        self.assertEqual(model["terminal_status"], "unresolved_unliquidated")

    def test_terminal_missing_reference_retains_unliquidated_units(self):
        events = fixture()
        events.rows = [row for row in events.rows if not (row["kind"] == "trade" and row["observed_at_ms"] == START + 2 * r.DAY - r.HOUR + 10)]
        result = run(events)
        self.assertEqual(result["observations"][-1]["status"], "missing_reference")
        self.assertEqual(result["models"]["sma200/base"]["terminal_status"], "unresolved_unliquidated")
        self.assertIsNone(result["models"]["sma200/base"]["terminal_pnl"])
        self.assertEqual(result["models"]["cash/base"]["terminal_pnl"], "0")

    def test_report_does_not_add_ticks_or_pretend_pending_terminal_finished(self):
        engine = r._Engine(study_start_ms=START, source_mode="synthetic", _days=2)
        engine.consume({"kind": "tick", "event_id": "start", "observed_at_ms": START})
        first = engine.report()
        self.assertEqual(first, engine.report())
        self.assertEqual(first["as_of_ms"], START)
        self.assertIsNone(first["models"]["cash/base"]["terminal_pnl"])
        self.assertEqual(first["models"]["cash/base"]["terminal_status"], "pending")

    def test_close_revision_flags_past_without_rewriting_fills(self):
        events = fixture()
        original = run(events)
        events.close(START - r.DAY, START + 2 * r.DAY + 1, "90")
        result = run(events)
        self.assertFalse(result["coverage"]["source_quality_valid"])
        self.assertEqual(result["decisions"][0]["revised_after_use"], [START - r.DAY])
        self.assertEqual(result["models"], original["models"])
        self.assertEqual(result["decisions"][0]["target_long"], original["decisions"][0]["target_long"])

    def test_revision_blocks_future_decision_and_preserves_known_units(self):
        events = fixture()
        events.close(START - r.DAY, START + 2 * r.HOUR, "90")
        result = run(events)
        self.assertEqual(result["decisions"][1]["status"], "missing_decision")
        model = result["models"]["sma200/base"]
        self.assertEqual(len(model["fills"]), 1)
        self.assertEqual(model["last_known_units"], model["fills"][0]["quantity"])

    def test_identical_duplicate_retains_first_observation_and_readiness(self):
        events = fixture()
        first = next(row for row in events.rows if row["kind"] == "daily_close" and row["day_open_ms"] == START - r.DAY)
        events.close(START - r.DAY, START, "110.0")
        result = run(events)
        self.assertTrue(result["coverage"]["complete"])
        self.assertEqual(result["decisions"][0]["references"][0]["event_id"], first["event_id"])

    def test_noncanonical_close_is_quarantined_and_later_good_copy_does_not_repair(self):
        events = fixture()
        first = next(row for row in events.rows if row["kind"] == "daily_close" and row["day_open_ms"] == START - r.DAY)
        first["source_close_ms"] -= 1
        events.close(START - r.DAY, START, "110")
        result = run(events)
        self.assertEqual(result["decisions"][0]["status"], "missing_decision")
        self.assertFalse(result["coverage"]["source_quality_valid"])

    def test_latest_bbo_is_frozen_without_favorable_fallback_or_price_substitution(self):
        events = fixture()
        events.bbo(START + r.HOUR + 9, bid="200", ask="100")
        events.bbo(START + r.HOUR + 11, bid="99.999", ask="100.001")
        result = run(events)
        self.assertEqual(result["observations"][0]["bbo_audit"]["status"], "invalid")
        self.assertEqual(result["models"]["sma200/base"]["fills"][0]["reference_price"], "100")
        self.assertEqual(result["models"]["sma200/base"]["status"], "determinate")

    def test_unknown_bbo_time_is_not_replaced_with_receipt_time(self):
        events = fixture()
        next(row for row in events.rows if row["kind"] == "bbo")["exchange_time_ms"] = None
        audit = run(events)["observations"][0]["bbo_audit"]
        self.assertEqual(audit["status"], "unknown_source_age")
        self.assertIsNone(audit["asserted_source_age_ms"])
        self.assertIsNone(audit["bbo_event"]["exchange_time_ms"])

    def test_bbo_size_audit_uses_scenario_model_quantity_not_ask_affordability(self):
        events = fixture()
        book = next(row for row in events.rows if row["kind"] == "bbo")
        book.update(bid="199", ask="200", ask_quantity="75")
        result = run(events)
        audit = result["observations"][0]["bbo_audit"]
        for scenario in ("base", "stress"):
            name = f"sma200/{scenario}"
            size = audit["required_model_quantities"][name]
            self.assertEqual(size["hypothetical_quantity"], result["models"][name]["fills"][0]["quantity"])
            self.assertFalse(size["displayed_side_quantity_sufficient"])
        self.assertNotEqual(audit["required_model_quantities"]["sma200/base"]["hypothetical_quantity"],
                            audit["required_model_quantities"]["sma200/stress"]["hypothetical_quantity"])
        daily_trade(events)["price"] = "NaN"
        invalid = run(events)["observations"][0]["bbo_audit"]
        self.assertIsNone(invalid["required_model_quantities"]["sma200/base"]["hypothetical_quantity"])

    def test_bbo_missing_stale_insufficient_and_no_action_sizes_are_separate(self):
        events = fixture()
        first = next(row for row in events.rows if row["kind"] == "bbo")
        first["observed_at_ms"] = first["exchange_time_ms"] = START + r.HOUR - 1000
        first["ask_quantity"] = "0.01"
        result = run(events)
        audit = result["observations"][0]["bbo_audit"]
        self.assertEqual(audit["status"], "stale_or_future_asserted_time")
        self.assertFalse(audit["required_model_quantities"]["sma200/base"]["displayed_side_quantity_sufficient"])
        self.assertEqual(result["observations"][1]["bbo_audit"]["required_model_quantities"], {})
        events.rows = [row for row in events.rows if row["kind"] != "bbo"]
        self.assertEqual(run(events)["observations"][0]["bbo_audit"]["status"], "missing")

    def test_structural_errors_do_not_skip_record(self):
        for change in ({"venue": "other"}, {"symbol": "ETHUSDT"}, {"observed_at_ms": True}, {"event_id": ""}):
            events = fixture()
            daily_trade(events).update(change)
            with self.assertRaises(r.ReplayError):
                run(events)
        events = fixture()
        daily_trade(events, 1)["event_id"] = daily_trade(events)["event_id"]
        with self.assertRaises(r.ReplayError):
            run(events)
        with self.assertRaises(r.ReplayError):
            r.replay([{"kind": "daily_close", "event_id": "bad", "observed_at_ms": START}],
                     study_start_ms=START, source_mode="synthetic")
        with self.assertRaises(r.ReplayError):
            r.replay([{"kind": "tick", "event_id": "a", "observed_at_ms": START},
                      {"kind": "tick", "event_id": "b", "observed_at_ms": START - 1}],
                     study_start_ms=START, source_mode="synthetic")

    def test_numeric_limits_block_nonfinite_or_resource_excess(self):
        for value in ("NaN", "Infinity", "1e1001", "1e-1001", "1" * 129, "-1", 100):
            events = fixture()
            daily_trade(events)["price"] = value
            self.assertEqual(run(events)["observations"][0]["status"], "invalid_reference")
        self.assertTrue(r._signal([Decimal("1e1000")] + [Decimal("1e-1000")] * 199)[0])

    def test_reports_and_input_are_not_mutated_by_repeated_replay(self):
        events = fixture()
        before = copy.deepcopy(events.rows)
        first = run(events)
        self.assertEqual(events.rows, before)
        self.assertEqual(first, run(events))


if __name__ == "__main__":
    unittest.main()
