import copy
import json
from pathlib import Path
import tempfile
import unittest

from research.policy_panel.analysis import AnalysisError, JournalSnapshot, _match, analyze
from research.policy_panel.study import PolicyPanel, _identity, POLICY_VERSION
from research.policy_panel.tests.test_study import decisions, row
from research.whale_flow.study import WhaleStudy


def start(at, flag, *, pool="pool", token="token", fee=25.0, cost=136.0,
          revision="rev", horizon=900, cutoff=1):
    panel = PolicyPanel(cutoff)
    if flag is not None:
        panel.observe(decisions(at - 300, row(at - 300, pool=pool, token=token,
                                             fee=fee, entry=False)), at - 300, revision)
    candidate = row(at, 1.02 if flag else 1.0, pool=pool, token=token, fee=fee)
    candidate["features"]["modeled_flat_cost_bps"] = cost
    records = panel.observe(decisions(at, candidate), at, revision)
    return next(r for r in records if r["kind"] == "policy_panel_start" and r["horizon_seconds"] == horizon)


def outcome(sample, *, missing=None, price=1.03):
    event = copy.deepcopy(sample)
    sample_id = event["sample_id"]
    at = sample["due_at_epoch"] + (3 if missing else 0)
    quote = {**sample["entry_quote"], "price_usd": price, "updated_at_epoch": at,
             "slot": int(at * 10)}
    event.update(kind="policy_panel_outcome", recorded_at_epoch=at,
                 status="missing" if missing else "labeled", missing_reason=missing,
                 endpoint_delay_seconds=at - sample["due_at_epoch"],
                 result=None if missing else WhaleStudy._liquidation(sample, quote),
                 exit_quote=None if missing else quote)
    event["id"] = event["record_id"] = "policy-panel:" + _identity(POLICY_VERSION, "outcome", sample_id)
    return event


def segment(records, **kwargs):
    return analyze(records, **kwargs)["segments"][0]


class MatchingTests(unittest.TestCase):
    def test_pairs_use_entry_fields_not_outcomes_and_never_replace_missing_control(self):
        earlier = start(36100, False)
        treated = start(37002, True)
        later = start(37904, False)
        records = [later, treated, earlier, outcome(earlier, missing="quote_unavailable"),
                   outcome(treated, price=1.10), outcome(later, price=1.10)]
        report = segment(records)
        pair = report["pairs"][0]
        self.assertEqual(pair["control_sample_id"], earlier["sample_id"])
        self.assertEqual(report["matched_pairs"], 1)
        self.assertEqual(report["complete_pairs"], 0)
        self.assertEqual(report["pairs_with_missing"], 1)
        self.assertIsNone(report["mean_paired_net_pnl_difference_usd_observed"])
        self.assertEqual(report["unused_nonqualifying_sample_ids"], [later["sample_id"]])
        without_outcomes = segment([treated, earlier, later])["pairs"][0]
        self.assertEqual(without_outcomes["control_sample_id"], pair["control_sample_id"])

    def test_treated_processed_chronologically_control_used_once_and_order_independent(self):
        first, control, last = start(36100, True), start(37002, False), start(37904, True)
        result = analyze([last, control, first])
        self.assertEqual(result, analyze([first, control, last]))
        report = result["segments"][0]
        self.assertEqual(report["pairs"][0]["treated_sample_id"], first["sample_id"])
        self.assertEqual(report["unmatched_qualifying_sample_ids"], [last["sample_id"]])

    def test_final_tie_break_is_stable_sample_id(self):
        # Same-time controls cannot occur in a valid producer stream, but the
        # registered comparator still has a deterministic final tie breaker.
        treated = start(37002, True)
        a, b = start(36100, False), start(36100, False)
        a["sample_id"], b["sample_id"] = "a", "b"
        pairs, _, unused = _match([b, treated, a])
        self.assertEqual(pairs[0][1]["sample_id"], "a")
        self.assertEqual(unused, ["b"])

    def test_exact_market_hour_fee_and_half_open_cost_bucket(self):
        treated = start(36100, True, cost=125.0)
        for kwargs, at in (({"pool": "other"}, 37002), ({"token": "other"}, 37002),
                           ({"fee": 25.00001}, 37002), ({"cost": 124.999}, 37002),
                           ({"cost": 150}, 37002), ({}, 39702)):
            with self.subTest(kwargs=kwargs, at=at):
                report = segment([treated, start(at, False, **kwargs)])
                self.assertEqual(report["matched_pairs"], 0)
                self.assertEqual(len(report["unmatched_qualifying_sample_ids"]), 1)
        report = segment([treated, start(37002, False, cost=149.999)])
        self.assertEqual(report["matched_pairs"], 1)
        self.assertEqual(report["pairs"][0]["flat_cost_bucket_lower_bps"], 125)

    def test_unknown_is_excluded_and_diagnostic_horizons_never_become_controls(self):
        treated, unknown = start(36100, True), start(37002, None)
        diagnostic = start(37904, False, horizon=300)
        report = segment([treated, unknown, diagnostic])
        self.assertEqual(report["matched_pairs"], 0)
        self.assertEqual(report["primary_groups"]["unknown_excluded"]["starts"], 1)
        self.assertEqual(report["primary_cohort_start_counts"]["past_300s_above_cost"],
                         {"true": 1, "false": 0, "unknown": 1})
        self.assertEqual(report["starts_by_horizon"], {"300": 1, "900": 2, "3600": 0})

    def test_post_registration_receipt_can_observe_slightly_older_source(self):
        panel = PolicyPanel(1000)
        first = row(1000, observed=999, entry=False)
        panel.observe(decisions(1000, first), 1000, "rev")
        records = panel.observe(decisions(1299, row(1299, 1.02)), 1299, "rev")
        report = analyze(records)
        self.assertEqual(report["segments"][0]["primary_groups"]["qualifying"]["starts"], 1)

    def test_releases_and_registrations_are_separate_analyses(self):
        treated = start(36100, True)
        for control in (start(37002, False, revision="new"), start(37002, False, cutoff=2)):
            report = analyze([treated, control])
            self.assertEqual(len(report["segments"]), 2)
            self.assertTrue(all(s["matched_pairs"] == 0 for s in report["segments"]))

    def test_complete_case_difference_and_denominators(self):
        treated, control = start(36100, True), start(37002, False)
        t, c = outcome(treated, price=1.10), outcome(control, price=1.02)
        report = segment([treated, control, t, c], as_of_epoch=40000)
        expected = t["result"]["net_pnl_usd"] - c["result"]["net_pnl_usd"]
        self.assertEqual(report["mean_paired_net_pnl_difference_usd_observed"], expected)
        self.assertEqual(report["complete_pairs"], 1)
        self.assertEqual(report["primary_groups"]["qualifying"]["positive_net"], 1)
        self.assertEqual(report["pairs_in_open_entry_hour"], 0)

    def test_open_pairs_are_not_missing_or_zero_and_open_hours_are_provisional(self):
        treated, control = start(36100, True), start(37002, False)
        report = segment([treated, control], as_of_epoch=37003)
        pair = report["pairs"][0]
        self.assertEqual((pair["treated_status"], pair["control_status"]), ("open_overdue", "open"))
        self.assertEqual(report["pairs_with_open"], 1)
        self.assertEqual(report["pairs_with_missing"], 0)
        self.assertEqual(report["pairs_in_open_entry_hour"], 1)
        self.assertIsNone(pair["net_pnl_difference_usd_observed"])

    def test_orphan_outcome_counted_but_never_reconstructed_as_control(self):
        treated, absent = start(36100, True), start(37002, False)
        report = analyze([treated, outcome(absent)])
        self.assertEqual(report["inputs"]["orphan_outcomes"], 1)
        self.assertEqual(report["inputs"]["unique_starts"], 1)
        self.assertEqual(report["segments"][0]["matched_pairs"], 0)


class ValidationTests(unittest.TestCase):
    def test_exact_duplicates_ignore_only_storage_envelope(self):
        event = start(36100, True)
        repeated = {**copy.deepcopy(event), "schema_version": 1, "written_at": "later"}
        report = analyze([event, repeated, outcome(event), outcome(event)])
        self.assertEqual(report["inputs"]["identical_duplicate_events"], 2)
        self.assertEqual(report["inputs"]["unique_starts"], 1)
        conflict = copy.deepcopy(event)
        conflict["features"]["signal_rejection"] = "different"
        with self.assertRaisesRegex(AnalysisError, "conflicting_duplicate"):
            analyze([event, conflict])

    def test_changed_frozen_outcome_is_not_a_new_cohort(self):
        event = start(36100, True)
        result = outcome(event)
        result["features"]["signal_rejection"] = "changed"
        with self.assertRaisesRegex(AnalysisError, "outcome_changed_frozen_entry"):
            analyze([event, result])

    def test_unknown_return_cannot_retain_a_known_history_reference(self):
        event = start(36100, True)
        features = event["features"]
        features.update(past_300s_return_bps=None, past_300s_above_cost=None,
                        past_300s_return_to_flat_cost_ratio=None)
        features["cohorts"].remove("past_300s_above_cost")
        with self.assertRaisesRegex(AnalysisError, "invalid_panel_event"):
            analyze([event])

    def test_corrupt_flags_numbers_clocks_and_identity_fail_closed(self):
        original = start(36100, True)
        mutations = [lambda r: r["features"].update(past_300s_above_cost=1),
                     lambda r: r["features"].update(past_300s_above_cost=False),
                     lambda r: r["features"].update(modeled_flat_cost_bps=float("nan")),
                     lambda r: r.update(registration_cutoff_epoch=40000),
                     lambda r: r.update(sample_id="a" * 64),
                     lambda r: r.update(horizon_seconds=900.0),
                     lambda r: r["entry_quote"].update(trade_fee_bps=-1),
                     lambda r: r["features"]["security_check_at_entry"].update(is_safe=False)]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                event = copy.deepcopy(original)
                mutate(event)
                with self.assertRaises(AnalysisError):
                    analyze([event])
        with self.assertRaisesRegex(AnalysisError, "events_after_analysis_clock"):
            analyze([original], as_of_epoch=36099)

    def test_overlap_and_caps_fail_without_selected_prefix_report(self):
        first, second = start(36100, True), start(36200, False)
        with self.assertRaisesRegex(AnalysisError, "overlapping"):
            analyze([first, second])
        with self.assertRaisesRegex(AnalysisError, "panel_record_limit"):
            analyze([first, first], max_panel_records=1)
        with self.assertRaisesRegex(AnalysisError, "input_record_limit"):
            analyze([{"kind": "input_timer"}, first], max_input_records=1)

    def test_empty_and_nonpanel_input_has_no_invented_observations(self):
        result = analyze([{"kind": "input_rpc", "response": {"secret": "not reported"}}])
        self.assertEqual(result["segments"], [])
        self.assertEqual(result["inputs"]["unique_starts"], 0)
        self.assertNotIn("secret", json.dumps(result))
        self.assertIsNone(result["as_of_epoch"])
        self.assertEqual(result["inputs"]["identical_duplicate_events"], 0)
        self.assertEqual(analyze([])["inputs"]["panel_records"], 0)
        with self.assertRaisesRegex(AnalysisError, "invalid_journal_kind"):
            analyze([{"kind": []}])


class ReaderTests(unittest.TestCase):
    def test_snapshot_ignores_appended_bytes_and_counts_partial_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            event = start(36100, True)
            complete = (json.dumps(event) + "\n").encode()
            path.write_bytes(complete + b'{"kind":')
            reader = JournalSnapshot([path, path])
            with path.open("ab") as output:
                output.write(b'"future"}\n')
            self.assertEqual(list(reader), [event])
            self.assertEqual(reader.stats["files"], 1)
            self.assertEqual(reader.stats["partial_tail_records_ignored"], 1)
            self.assertEqual(reader.stats["bytes_read"], len(complete) + len(b'{"kind":'))

    def test_size_json_and_shrink_errors_are_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            path.write_bytes(b'{"a":1,"a":2}\n')
            with self.assertRaisesRegex(AnalysisError, "read_bytes"):
                JournalSnapshot([path], max_read_bytes=2)
            with self.assertRaisesRegex(AnalysisError, "record_bytes"):
                list(JournalSnapshot([path], max_record_bytes=2))
            with self.assertRaisesRegex(AnalysisError, "invalid_journal_json"):
                list(JournalSnapshot([path]))
            path.write_bytes(b'{"a":1}\n')
            reader = JournalSnapshot([path])
            path.write_bytes(b'')
            with self.assertRaisesRegex(AnalysisError, "shrank"):
                list(reader)
            path.write_bytes(b'{"a":1}\n')
            reader = JournalSnapshot([path])
            path.write_bytes(b'{')
            with self.assertRaisesRegex(AnalysisError, "shrank"):
                list(reader)


if __name__ == "__main__":
    unittest.main()
