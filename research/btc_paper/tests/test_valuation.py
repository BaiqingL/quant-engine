import copy
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import json
import unittest

from research.btc_paper import valuation as v
from research.btc_paper.replay import replay
from research.btc_paper.tests.test_replay import START, fixture


def evaluate(events, *, start=START):
    rows = events.ordered() if hasattr(events, "ordered") else events
    core = replay(rows, study_start_ms=start, source_mode="synthetic")
    return core, v.value_report(rows, core)


def close_event(events, day=START):
    return next(row for row in events.rows if row["kind"] == "daily_close" and row["day_open_ms"] == day)


def daily_slot(report, model="buy_hold/base", day=START):
    return next(slot for slot in report["models"][model]["daily_valuation_slots"]
                if slot["source_day_open_ms"] == day)


def utc_ms(year, month, day):
    return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp()) * 1000


def shift(events, delta):
    for row in events.rows:
        for field in ("observed_at_ms", "day_open_ms", "source_close_ms", "exchange_time_ms"):
            if field in row and row[field] is not None:
                row[field] += delta
    return events


class ValuationTests(unittest.TestCase):
    def test_full_grid_all_six_models_and_terminal_cash_match_unchanged_core(self):
        events = fixture(90)
        rows = events.ordered()
        before = copy.deepcopy(rows)
        core = replay(rows, study_start_ms=START, source_mode="synthetic")
        core_before = copy.deepcopy(core)
        report = v.value_report(rows, core)
        self.assertEqual(core, core_before)
        self.assertEqual(rows, before)
        self.assertFalse(core["daily_path_computed"])
        self.assertTrue(report["daily_path_computed"])
        self.assertFalse(report["contemporaneous_validation"])
        self.assertEqual(report["horizon"]["matured_total_sample_slots"], 91)
        self.assertEqual(report["horizon"]["matured_ordinary_daily_slots"], 89)
        for name, result in report["models"].items():
            slots = result["daily_valuation_slots"]
            self.assertEqual(len(slots), 91)
            self.assertEqual(slots[0]["effective_equity"], "10000")
            self.assertEqual(slots[-1]["effective_equity"], core["models"][name]["last_known_cash"])
            self.assertEqual(Decimal(result["full_period"]["pnl"]), Decimal(core["models"][name]["terminal_pnl"]))
            self.assertEqual(Decimal(result["full_period"]["return_fraction"]), Decimal(core["models"][name]["terminal_return"]))
            self.assertTrue(result["sample_counts"]["all_sample_slots_known"])
        json.dumps(report, allow_nan=False)

    def test_late_mark_after_terminal_sale_uses_source_time_units(self):
        events = fixture(90)
        old = close_event(events)
        old["observed_at_ms"] = START + 90 * v.DAY + 1
        core, report = evaluate(events)
        model = core["models"]["buy_hold/base"]
        self.assertEqual(model["last_known_units"], "0")
        mark = daily_slot(report)
        quantity = Decimal(model["fills"][0]["quantity"])
        with localcontext() as ctx:
            ctx.prec = 50
            expected = quantity * Decimal(old["close"])
        self.assertEqual(Decimal(mark["effective_equity"]), expected)
        self.assertEqual(mark["inventory_units"], model["fills"][0]["quantity"])
        self.assertEqual(mark["receipt_status"], "late")
        self.assertFalse(mark["first_price_available_by_deadline"])
        self.assertEqual(mark["effective_equity_known_at_ms"], old["observed_at_ms"])

    def test_inventory_uses_receipt_time_and_unresolved_boundary_not_current_units(self):
        model = {"fills": [
            {"asserted_observed_at_ms": START + 10, "asserted_exchange_time_ms": START + 5,
             "cash_after": "0", "units_after": "2"},
            {"asserted_observed_at_ms": START + 20, "asserted_exchange_time_ms": START + 15,
             "cash_after": "300", "units_after": "0"}], "unresolved_since": START + 30}
        self.assertEqual(v._inventory_at(model, START + 9, START)["cash"], Decimal("10000"))
        self.assertEqual(v._inventory_at(model, START + 10, START)["units"], Decimal(2))
        self.assertEqual(v._inventory_at(model, START + 19, START)["units"], Decimal(2))
        self.assertEqual(v._inventory_at(model, START + 20, START)["cash"], Decimal(300))
        self.assertTrue(v._inventory_at(model, START + 29, START)["known"])
        self.assertFalse(v._inventory_at(model, START + 30, START)["known"])

    def test_missing_held_price_is_unknown_but_flat_cash_known(self):
        events = fixture(90)
        events.rows.remove(close_event(events))
        _, report = evaluate(events)
        held, flat = daily_slot(report), daily_slot(report, "cash/base")
        self.assertEqual(held["equity_status"], "unknown_price")
        self.assertIsNone(held["effective_equity"])
        self.assertEqual(flat["effective_equity"], "10000")
        self.assertIsNone(flat["first_observed_equity"])
        self.assertEqual(flat["price_status"], "missing")
        self.assertFalse(report["models"]["cash/base"]["sample_counts"]["source_price_coverage_complete"])
        self.assertTrue(report["models"]["cash/base"]["sample_counts"]["all_sample_slots_known"])

    def test_unresolved_state_dominates_known_cash_and_prior_marks_survive(self):
        events = fixture(90)
        events.rows.remove(close_event(events, START + v.DAY))
        core, report = evaluate(events)
        self.assertEqual(core["models"]["sma200/base"]["unresolved_since"], START + 2 * v.DAY + v.HOUR)
        early = daily_slot(report, "sma200/base", START)
        missing_price = daily_slot(report, "sma200/base", START + v.DAY)
        later = daily_slot(report, "sma200/base", START + 2 * v.DAY)
        self.assertIsNotNone(early["effective_equity"])
        self.assertEqual(missing_price["equity_status"], "unknown_price")
        self.assertEqual(later["equity_status"], "unknown_inventory")
        self.assertIsNone(later["inventory_cash"])
        self.assertIsNone(later["first_observed_equity"])
        flat_events = fixture(90, long=False)
        flat_events.rows.remove(close_event(flat_events))
        _, flat_report = evaluate(flat_events)
        unknown_flat = daily_slot(flat_report, "sma200/base", START + v.DAY)
        self.assertEqual(unknown_flat["last_known_cash"], "10000")
        self.assertEqual(unknown_flat["equity_status"], "unknown_inventory")
        self.assertIsNone(unknown_flat["effective_equity"])

    def test_post_terminal_close_is_never_terminal_price(self):
        events = fixture(90)
        core, original = evaluate(events)
        events.close(START + 89 * v.DAY, START + 90 * v.DAY, "1e100")
        changed_core, changed = evaluate(events)
        self.assertEqual(core["models"], changed_core["models"])
        self.assertEqual(original["models"], changed["models"])
        terminal = changed["models"]["buy_hold/base"]["daily_valuation_slots"][-1]
        self.assertEqual(terminal["mark_time_ms"], START + 90 * v.DAY - v.HOUR)
        self.assertGreater(terminal["effective_equity_known_at_ms"], terminal["mark_time_ms"])
        self.assertIsNone(terminal["effective_price"])

    def test_terminal_missing_or_pending_stays_null_even_with_later_close(self):
        events = fixture(90)
        terminal_at = START + 90 * v.DAY - v.HOUR
        events.rows = [row for row in events.rows if not (row["kind"] == "trade" and row["observed_at_ms"] == terminal_at + 10)]
        events.close(START + 89 * v.DAY, START + 90 * v.DAY, "100000", event_id="late-final-close")
        _, report = evaluate(events)
        held = report["models"]["buy_hold/base"]
        self.assertIsNone(held["daily_valuation_slots"][-1]["effective_equity"])
        self.assertIsNone(held["full_period"]["return_fraction"])
        self.assertEqual(report["models"]["cash/base"]["full_period"]["return_fraction"], "0")
        pending = [row for row in fixture(90).ordered() if row["observed_at_ms"] <= terminal_at]
        pending.append({"kind": "tick", "event_id": "pending-terminal", "observed_at_ms": terminal_at})
        _, report = evaluate(pending)
        self.assertTrue(report["horizon"]["terminal_matured"])
        self.assertEqual(report["models"]["buy_hold/base"]["daily_valuation_slots"][-1]["equity_status"], "pending_terminal")
        self.assertIsNone(report["models"]["cash/base"]["full_period"]["return_fraction"])

    def test_valid_first_revision_preserves_evidence_and_fills_but_taints_held_equity(self):
        events = fixture(90)
        core, original = evaluate(events)
        events.close(START, START + 90 * v.DAY + 1, "900")
        changed_core, report = evaluate(events)
        self.assertEqual(core["models"], changed_core["models"])
        old, revised = daily_slot(original), daily_slot(report)
        self.assertEqual(revised["first_observation"], old["first_observation"])
        self.assertEqual(revised["first_observed_price"], old["first_observed_price"])
        self.assertEqual(revised["first_observed_equity"], old["first_observed_equity"])
        self.assertIsNone(revised["effective_price"])
        self.assertIsNone(revised["effective_equity"])
        self.assertTrue(revised["price_revised"])
        self.assertEqual(len(revised["revision_observations"]), 1)
        self.assertEqual(report["models"]["buy_hold/base"]["full_period"]["return_fraction"], original["models"]["buy_hold/base"]["full_period"]["return_fraction"])
        flat = daily_slot(report, "cash/base")
        self.assertTrue(flat["price_revised"])
        self.assertEqual(flat["effective_equity"], "10000")

    def test_first_invalid_then_corrected_remains_unusable(self):
        events = fixture(90)
        close_event(events)["source_close_ms"] -= 1
        events.close(START, START + v.DAY + 10, "110")
        _, report = evaluate(events)
        held, flat = daily_slot(report), daily_slot(report, "cash/base")
        self.assertFalse(held["first_price_initially_valid"])
        self.assertEqual(held["price_status"], "invalid")
        self.assertIsNone(held["first_observed_price"])
        self.assertIsNone(held["first_observed_equity"])
        self.assertIsNone(held["effective_equity"])
        self.assertIsNone(flat["first_observed_equity"])
        self.assertEqual(flat["effective_equity"], "10000")

    def test_missing_adjacent_endpoints_are_not_skipped_but_week_endpoints_survive(self):
        events = fixture(90)
        events.rows.remove(close_event(events, START + 2 * v.DAY))
        _, report = evaluate(events)
        model = report["models"]["buy_hold/base"]
        adjacent = model["adjacent_sample_return_intervals"]
        self.assertIsNone(adjacent[2]["return_fraction"])
        self.assertIsNone(adjacent[3]["return_fraction"])
        self.assertEqual(adjacent[2]["end_slot_id"], f"daily:{START + 2 * v.DAY}")
        self.assertEqual(adjacent[3]["start_slot_id"], f"daily:{START + 2 * v.DAY}")
        week = model["calendar_week_intervals"][0]
        self.assertTrue(week["complete_calendar_week"])
        self.assertTrue(week["endpoints_known"])
        self.assertFalse(week["sample_path_complete"])
        self.assertEqual(week["sample_counts"]["unknown_sample_count"], 1)
        self.assertIsNotNone(week["return_fraction"])
        self.assertIsNotNone(model["full_period"]["return_fraction"])

    def test_exact_week_endpoint_cannot_move_to_nearby_known_price(self):
        events = fixture(90)
        events.rows.remove(close_event(events, START + 6 * v.DAY))
        _, report = evaluate(events)
        weeks = report["models"]["buy_hold/base"]["calendar_week_intervals"]
        self.assertEqual(weeks[0]["end_boundary_ms"], START + 7 * v.DAY)
        self.assertEqual(weeks[0]["end_mark_time_ms"], START + 7 * v.DAY - 1)
        self.assertIsNone(weeks[0]["return_fraction"])
        self.assertIsNone(weeks[1]["return_fraction"])

    def test_calendar_year_boundary_and_partial_subdivisions(self):
        start = utc_ms(2023, 12, 20)
        events = shift(fixture(90), start - START)
        _, report = evaluate(events, start=start)
        years = report["models"]["buy_hold/base"]["calendar_year_intervals"]
        boundary = utc_ms(2024, 1, 1)
        self.assertEqual([row["calendar_year"] for row in years], [2023, 2024])
        self.assertEqual(years[0]["end_boundary_ms"], boundary)
        self.assertEqual(years[0]["end_mark_time_ms"], boundary - 1)
        self.assertEqual(years[1]["start_slot_id"], years[0]["end_slot_id"])
        self.assertTrue(all(not row["complete_calendar_year"] for row in years))
        weeks = report["models"]["buy_hold/base"]["calendar_week_intervals"]
        self.assertFalse(weeks[0]["complete_calendar_week"])
        self.assertFalse(weeks[-1]["complete_calendar_week"])

    def test_drawdown_retains_prior_peak_across_unknown_slot(self):
        slots = []
        for index, equity in enumerate(("10000", "20000", None, "10000")):
            slot = v._base_slot("initial" if index == 0 else "daily", START + index * v.DAY - bool(index), START + index * v.DAY)
            slot.update(effective_equity=equity)
            slots.append(slot)
        with localcontext() as ctx:
            ctx.prec = 50
            metrics = v._metrics(slots, START, START + 90 * v.DAY - v.HOUR)
        self.assertEqual(metrics["sampled_daily_max_drawdown"], "-0.5")
        self.assertEqual(metrics["sample_counts"]["unknown_sample_count"], 1)
        self.assertIsNone(metrics["adjacent_sample_return_intervals"][1]["return_fraction"])
        self.assertIsNone(metrics["adjacent_sample_return_intervals"][2]["return_fraction"])

    def test_empty_prestart_and_start_only_have_no_fabricated_future_marks(self):
        for rows, expected in (([], 0), ([{"kind": "tick", "event_id": "pre", "observed_at_ms": START - 1}], 0),
                               ([{"kind": "tick", "event_id": "start", "observed_at_ms": START}], 1)):
            _, report = evaluate(rows)
            self.assertEqual(report["initial_cash_usdt"], "10000")
            self.assertEqual(report["horizon"]["matured_total_sample_slots"], expected)
            self.assertFalse(report["horizon"]["complete_planned_grid_matured"])
            for model in report["models"].values():
                self.assertEqual(len(model["daily_valuation_slots"]), expected)
                self.assertIsNone(model["sampled_daily_max_drawdown"])
                self.assertIsNone(model["full_period"]["return_fraction"])

    def test_thirty_day_partial_report_excludes_future_slots_and_full_return(self):
        events = fixture(90)
        rows = [row for row in events.ordered() if row["observed_at_ms"] <= START + 30 * v.DAY]
        _, report = evaluate(rows)
        self.assertEqual(report["horizon"]["matured_ordinary_daily_slots"], 30)
        self.assertEqual(report["horizon"]["matured_total_sample_slots"], 31)
        self.assertFalse(report["horizon"]["terminal_matured"])
        model = report["models"]["buy_hold/base"]
        self.assertEqual(model["sample_counts"]["missing_price_slot_count"], 0)
        self.assertEqual(model["elapsed_period"]["end_boundary_ms"], START + 30 * v.DAY)
        self.assertIsNotNone(model["elapsed_period"]["return_fraction"])
        self.assertIsNone(model["full_period"]["return_fraction"])

    def test_due_mark_awaits_receipt_then_missing_then_late_known(self):
        events = fixture(90)
        old = close_event(events)
        old["observed_at_ms"] = START + v.DAY + v.MINUTE
        rows = [row for row in events.ordered() if row["observed_at_ms"] < START + v.DAY]
        rows.append({"kind": "tick", "event_id": "at-midnight", "observed_at_ms": START + v.DAY})
        _, report = evaluate(rows)
        self.assertEqual(daily_slot(report)["price_status"], "awaiting_receipt")
        self.assertIsNone(daily_slot(report)["first_price_available_by_deadline"])
        rows.append({"kind": "tick", "event_id": "at-deadline", "observed_at_ms": START + v.DAY + v.MINUTE})
        _, report = evaluate(rows)
        self.assertEqual(daily_slot(report)["price_status"], "missing")
        rows.append(old)
        _, report = evaluate(rows)
        mark = daily_slot(report)
        self.assertEqual(mark["receipt_status"], "late")
        self.assertIsNotNone(mark["effective_equity"])
        self.assertFalse(mark["first_price_available_by_deadline"])
        self.assertFalse(report["models"]["buy_hold/base"]["sample_counts"]["on_time_price_coverage_complete"])

    def test_binding_rejects_wrong_schema_protocol_mode_count_clock_grid_models(self):
        events = fixture(90).ordered()
        core = replay(events, study_start_ms=START, source_mode="synthetic")
        for changes in ({"schema": "other"}, {"protocol_sha256": "0" * 64}, {"source_mode": "live"},
                        {"event_count": len(events) - 1}, {"as_of_ms": core["as_of_ms"] + 1},
                        {"end_exclusive_ms": core["end_exclusive_ms"] + v.DAY}, {"models": {}}):
            altered = copy.deepcopy(core)
            altered.update(changes)
            with self.assertRaises(v.ValuationError):
                v.value_report(events, altered)
        altered = copy.deepcopy(core)
        altered["models"]["cash/base"]["policy"] = "sma200"
        with self.assertRaises(v.ValuationError):
            v.value_report(events, altered)

    def test_valuation_is_reproducible_without_mutation(self):
        events = fixture(90).ordered()
        core = replay(events, study_start_ms=START, source_mode="synthetic")
        first = v.value_report(events, core)
        self.assertEqual(first, v.value_report(events, core))


if __name__ == "__main__":
    unittest.main()
