from decimal import Decimal
import hashlib
import unittest

from research.hl_book.analyzer import book_values, canonical
from research.hl_book.momentum import (METHOD, PROPOSAL_SHA256, analyze, endpoint_outcome,
                                      entry_candidate, evaluate, features, flat_cost, paired_summary)


def point(at, poll, mid="100", *, valid=True):
    mid = Decimal(mid)
    book = dict(coin="SOL", time=at*1000,
                levels=[[dict(px=str(mid-Decimal('.005')), sz="10", n=1)],
                        [dict(px=str(mid+Decimal('.005')), sz="10", n=1)]])
    return dict(poll_sequence=poll, observed=at, source=at, receipt=at, segment=0,
                valid=valid, invalid_reasons=[] if valid else ["invalid_book_decimal"], values=book_values(book))


def capture(seconds=1300, base=36001.0):
    books = [point(base+second, second, "100" if second < 300 else "100.2" if second < 1000 else "100.4")
             for second in range(seconds+1)]
    return dict(header=dict(capture_started_at_epoch=base, duration_limit_seconds=3600.0),
                observed_until_epoch=base+seconds, books=books, quality_breaks=[],
                counts=dict(book_observation=len(books)), input_sha256="fixture", capture_complete=False)


def break_at(data, second, reason="source_missing"):
    book = next(book for book in data["books"] if book["poll_sequence"] == second)
    data["quality_breaks"].append(dict(poll_sequence=second, observed=book["observed"], reasons=[reason]))
    data["books"].remove(book)
    data["counts"]["book_observation"] -= 1
    data["counts"]["source_missing"] = data["counts"].get("source_missing", 0)+1


def first_row(data):
    return evaluate(data)[0]


class MomentumTests(unittest.TestCase):
    def test_method_is_exact_frozen_proposal(self):
        self.assertEqual(hashlib.sha256(canonical(METHOD)).hexdigest(), PROPOSAL_SHA256)

    def test_feature_reference_is_older_not_younger_than_300_seconds(self):
        data = capture(301)
        value = features(data, 300)
        self.assertEqual(value["actual_span_seconds"], 300)
        self.assertEqual(value["reference_poll"], 0)
        self.assertTrue(value["qualifies"])
        data["books"][0]["source"] += .01
        self.assertEqual(features(data, 300)["status"], "lookback_reference_unknown")

    def test_exact_301p5_second_reference_allowed_beyond_rejected(self):
        data = capture(301)
        data["books"][0]["source"] -= 1.5
        self.assertTrue(features(data, 300)["qualifies"])
        data["books"][0]["source"] -= .001
        self.assertIsNone(features(data, 300)["qualifies"])

    def test_lookback_reference_uses_only_prior_observed_books(self):
        data = capture(301)
        data["books"][0]["observed"] = data["books"][300]["observed"]+1
        self.assertIsNone(features(data, 300)["qualifies"])

    def test_ordinary_intraperiod_gap_preserves_endpoint_momentum(self):
        data = capture(301)
        break_at(data, 100)
        value = features(data, next(i for i, b in enumerate(data["books"]) if b["poll_sequence"] == 300))
        self.assertTrue(value["qualifies"])
        self.assertEqual(value["intervening_quality_breaks"], 1)
        self.assertEqual(value["observed_gaps"]["maximum_observed_source_gap_seconds"], 2)
        self.assertEqual(value["observed_gaps"]["maximum_distinct_book_collector_gap_seconds"], 2)

    def test_clock_identity_and_opaque_payload_fault_make_lookback_unknown(self):
        for reason in ("collector_clock_regressed", "invalid_book_source_identity", "invalid_source_payload"):
            with self.subTest(reason=reason):
                data = capture(301)
                break_at(data, 100, reason)
                index = next(i for i, b in enumerate(data["books"]) if b["poll_sequence"] == 300)
                self.assertEqual(features(data, index)["status"], "lookback_clock_identity_or_payload_fault")

    def test_fixed_300_warmup_grid_no_rebase_after_gap(self):
        data = capture(500)
        break_at(data, 300)
        rows = evaluate(data)
        self.assertEqual([row["grid_index"] for row in rows], [5, 6, 7, 8])
        self.assertEqual(rows[0]["candidate"]["status"], "decision_coverage_gap")
        self.assertEqual(rows[1]["scheduled_at_epoch"], data["header"]["capture_started_at_epoch"]+360)

    def test_first_entry_uses_source_after_observed_intent_delay(self):
        data = capture()
        data["books"][300]["observed"] += .4
        index, error = entry_candidate(data, 300)
        self.assertIsNone(error)
        self.assertEqual(data["books"][index]["poll_sequence"], 302)
        row = first_row(data)
        self.assertEqual(row["candidate"]["entry_poll"], 302)
        self.assertEqual(row["candidate"]["exit_poll"], 1203)

    def test_first_candidate_false_signal_cancels_without_later_recovery(self):
        data = capture()
        data["books"][301] = point(data["books"][301]["observed"], 301, "100.05")
        row = first_row(data)
        self.assertTrue(row["decision_features"]["qualifies"])
        self.assertEqual(row["candidate"]["status"], "entry_cancelled_signal_false")
        self.assertTrue(row["broad_long_control"]["entered_quote_benchmark"])
        self.assertEqual(row["broad_long_control"]["entry_poll"], 301)

    def test_first_candidate_unknown_reference_cancels_without_optimism(self):
        data = capture()
        data["books"][0]["source"] -= 1.4
        break_at(data, 1)
        row = first_row(data)
        self.assertTrue(row["decision_features"]["qualifies"])
        self.assertEqual(row["candidate"]["status"], "entry_cancelled_signal_unknown")
        self.assertTrue(row["broad_long_control"]["entered_quote_benchmark"])

    def test_first_invalid_entry_frame_cannot_be_skipped(self):
        data = capture()
        data["books"][301]["valid"] = False
        data["quality_breaks"].append(dict(poll_sequence=301, observed=data["books"][301]["observed"], reasons=["invalid_book_decimal"]))
        row = first_row(data)
        self.assertEqual(row["candidate"]["status"], "entry_cancelled_coverage_or_invalid_frame")
        self.assertEqual(row["candidate"], row["broad_long_control"])

    def test_missing_poll_after_intent_cancels_even_without_later_book(self):
        data = capture(301)
        break_at(data, 301)
        row = first_row(data)
        self.assertEqual(row["candidate"]["status"], "entry_cancelled_coverage_or_invalid_frame")

    def test_pending_entry_distinguished_from_expired(self):
        data = capture(300)
        row = first_row(data)
        self.assertEqual(row["candidate"]["status"], "entry_pending_at_capture_end")
        data["observed_until_epoch"] += 5
        row = first_row(data)
        self.assertEqual(row["candidate"]["status"], "entry_expired")

    def test_entry_depth_unknown_cannot_be_replaced_by_later_book(self):
        data = capture()
        data["books"][301]["values"]["ask_q"] = Decimal('.1')
        row = first_row(data)
        self.assertEqual(row["candidate"]["status"], "entry_capacity_unknown")
        self.assertEqual(row["candidate"], row["broad_long_control"])

    def test_valid_candidate_and_control_have_identical_delayed_quotes(self):
        row = first_row(capture())
        self.assertEqual(row["candidate"]["status"], "labeled")
        self.assertEqual(row["candidate"], row["broad_long_control"])
        self.assertEqual(row["candidate"]["entry_poll"], 301)
        self.assertEqual(row["candidate"]["exit_poll"], 1202)
        self.assertGreater(row["candidate"]["fee_bps_of_entry_notional"], 9)

    def test_ordinary_gap_inside_hold_does_not_fabricate_stop_or_missing_exit(self):
        data = capture()
        break_at(data, 600)
        row = first_row(data)
        self.assertEqual(row["candidate"]["status"], "labeled")
        self.assertEqual(row["candidate"]["intervening_quality_breaks"], 1)
        self.assertEqual(row["candidate"]["observed_gaps"]["maximum_observed_source_gap_seconds"], 2)
        self.assertFalse(row["candidate"]["unresolved_exposure"])

    def test_identity_or_clock_fault_inside_hold_keeps_exposure_unresolved(self):
        for reason in ("invalid_book_identity", "source_time_regressed", "invalid_source_payload"):
            with self.subTest(reason=reason):
                data = capture()
                break_at(data, 600, reason)
                result = first_row(data)["candidate"]
                self.assertEqual(result["status"], "exit_unresolved_clock_identity_or_payload_fault")
                self.assertTrue(result["unresolved_exposure"])
                self.assertNotIn("net_quoted_return_bps", result)

    def test_first_invalid_exit_never_replaced_with_later_favorable_price(self):
        data = capture()
        data["books"][1202]["valid"] = False
        data["quality_breaks"].append(dict(poll_sequence=1202, observed=data["books"][1202]["observed"], reasons=["invalid_book_decimal"]))
        data["books"][1203] = point(data["books"][1203]["observed"], 1203, "1000")
        result = first_row(data)["candidate"]
        self.assertEqual(result["status"], "exit_unresolved_coverage_or_invalid_frame")
        self.assertEqual(result["exit_poll"], 1202)
        self.assertTrue(result["unresolved_exposure"])
        self.assertNotIn("net_quoted_return_bps", result)

    def test_exit_window_missing_poll_cannot_be_skipped(self):
        data = capture()
        break_at(data, 1201)
        result = first_row(data)["candidate"]
        self.assertEqual(result["status"], "exit_unresolved_coverage_or_invalid_frame")

    def test_insufficient_exit_depth_retains_original_quantity_and_unresolved_exposure(self):
        data = capture()
        data["books"][1202]["values"]["bid_q"] = Decimal('.1')
        result = first_row(data)["candidate"]
        self.assertEqual(result["status"], "exit_unresolved_capacity")
        self.assertTrue(result["unresolved_exposure"])
        self.assertNotIn("net_quoted_return_bps", result)

    def test_tail_is_unresolved_never_zero_and_not_silently_closed(self):
        result = first_row(capture(600))["candidate"]
        self.assertEqual(result["status"], "exit_unresolved_missing")
        self.assertTrue(result["entered_quote_benchmark"])
        self.assertTrue(result["unresolved_exposure"])
        self.assertNotIn("net_quoted_return_bps", result)
        self.assertFalse(result["exit_deadline_reached_in_capture"])
        self.assertEqual(result["observed_gaps"]["observed_until_epoch"], 36601.0)
        self.assertIsNone(result["observed_gaps"]["all_publisher_updates_observed"])
        self.assertEqual(result["entry_notional_quote_currency"], "100")
        self.assertEqual(result["entry_fee_quote_currency"], "0.045")
        self.assertGreater(Decimal(result["hypothetical_unrounded_quantity"]), 0)

    def test_hour_crossing_has_no_total_net_return(self):
        result = first_row(capture(base=39000.0))["candidate"]
        self.assertEqual(result["status"], "funding_unknown")
        self.assertFalse(result["unresolved_exposure"])
        self.assertIn("gross_quoted_return_bps", result)
        self.assertIn("fee_bps_of_entry_notional", result)
        self.assertNotIn("net_quoted_return_bps", result)
        self.assertIsNone(result["total_net_quoted_return_bps"])

    def test_broad_control_retains_unknown_history_without_candidate_entry(self):
        data = capture()
        data["books"][0]["valid"] = False
        row = first_row(data)
        self.assertEqual(row["candidate"]["status"], "signal_unknown")
        self.assertTrue(row["broad_long_control"]["entered_quote_benchmark"])

    def test_summary_denominators_unknown_and_cancellations_not_zero_returns(self):
        result = analyze(capture(600))
        self.assertEqual(result["scheduled_grids"], 6)
        self.assertEqual(sum(cohort["scheduled"] for cohort in result["decision_cohorts"].values()), 6)
        self.assertEqual(result["candidate"]["net_quoted_return_bps"]["n"], 0)
        self.assertIsNone(result["candidate"]["net_quoted_return_bps"]["mean"])
        self.assertGreater(result["candidate"]["unresolved_exposure_count"], 0)
        self.assertNotIn("total_pnl", result)

    def test_flat_cost_uses_spread_and_fees_without_cent_rounding(self):
        value = flat_cost(point(36001.0, 0))
        self.assertGreater(value, Decimal('9'))
        self.assertLess(value, Decimal('10'))
        self.assertNotEqual(value, value.quantize(Decimal('.01')))

    def test_common_eligibility_and_control_only_cases_are_explicit(self):
        data = capture()
        data["books"][301] = point(data["books"][301]["observed"], 301, "100.05")
        result = analyze(data)
        pairs = result["paired_common_eligibility"]
        self.assertGreaterEqual(pairs["control_only_entered_count"], 1)
        self.assertGreaterEqual(pairs["control_only_labeled_count"], 1)
        self.assertGreater(pairs["common_labeled_count"], 0)
        self.assertEqual(pairs["identity_mismatch_count"], 0)
        self.assertEqual(pairs["paired_net_quoted_return_difference_bps"]["mean"], 0)
        self.assertEqual(pairs["candidate_only_entered_count"], 0)
        self.assertEqual(result["implementation_status"], "implemented_offline_only")
        self.assertTrue(result["proposal_record_retained_verbatim"])

    def test_same_clock_execution_identity_mismatch_fails_audit(self):
        rows = evaluate(capture())
        rows[0]["candidate"]["entry_price"] = "999"
        with self.assertRaisesRegex(ValueError, "identity_mismatch"):
            paired_summary(rows)


if __name__ == "__main__":
    unittest.main()
