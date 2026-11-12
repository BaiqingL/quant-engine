"""Synthetic retained prefixes only, with real storage/worker/observer producers."""
from copy import deepcopy
import json
import unittest
from unittest import mock

from research.kraken_paper import execution as e, reference_recovery as r, worker as w
from research.kraken_paper.tests import test_worker as fixtures
from research.kraken_paper.tests.test_execution import trade, trades


class View:
    def __init__(self, store, rows):
        self.store, self.rows, self.header = store, deepcopy(rows), store.header

    def iter_events(self):
        return iter(deepcopy(self.rows))

    def read_blob(self, reference):
        return self.store.read_blob(reference)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.h = fixtures.WorkerTests()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)

    def fixture(self, *, exact=False, multi=False, rejected=False, invalid=False, later_bad=False, interrupt=False):
        if rejected:
            original = self.h.fetch
            def fetch(kind, day, **kwargs):
                result = original(kind, day, **kwargs)
                if kind == "ohlc":
                    body = json.loads(result["raw"])
                    body["result"]["XXBTZUSD"][0][7] = 0
                    result["raw"] = json.dumps(body).encode()
                return result
            self.h.worker.fetch = fetch
        daily = self.h.daily()
        self.assertEqual(daily["valid"], not rejected)
        job = self.h.worker.jobs[1]
        self.window = job.window_start_ns
        connection = self.h.execution_connection(job)
        if multi:
            connection.events[-1] = (self.window, json.dumps(trades(trade(self.window), trade(self.window, tid=2))))
        if later_bad:
            connection.events[-1] = (self.window, json.dumps(trades(trade(self.window), trade(self.window, tid=2, price="0"))))
        if invalid:
            connection.events[-1] = (self.window, json.dumps(trades(trade(self.window, price="0"), trade(self.window, tid=2))))
        connection.events.append((self.window + w.SECOND, json.dumps({"channel": "heartbeat"})))
        if interrupt:
            original = self.h.worker._append
            def append(event):
                if event["kind"] == "lifecycle_report":
                    raise KeyboardInterrupt("synthetic loss of final reporting")
                return original(event)
            with mock.patch.object(self.h.worker, "_append", side_effect=append), self.assertRaises(KeyboardInterrupt):
                self.h.worker.run_job(job)
            return View(self.h.store, list(self.h.store.iter_events()))
        self.h.worker.run_job(job)
        self.all_rows = list(self.h.store.iter_events())
        cut = next(i for i, row in enumerate(self.all_rows) if row["payload"].get("kind") == "lifecycle_report")
        rows = self.all_rows[:-1] if exact else self.all_rows[:cut]
        return View(self.h.store, rows)

    def recover(self, view, as_of=None, **kwargs):
        return r.recover_references(view, as_of_ns=self.h.clock.now if as_of is None else as_of, **kwargs)

    def test_bounded_completion_recovers_original_price_with_failed_coverage(self):
        view = self.fixture()
        facts, audit = self.recover(view)
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["price"], "100.0")
        self.assertFalse(facts[0]["coverage_valid"])
        self.assertEqual(audit[0]["kind"], "storage_owned_completion_upper_bound")
        self.assertIsNone(audit[0]["actual_link_post_fsync_ns"])
        self.assertEqual(facts[0]["recorded_at_ns"], audit[0]["completion_upper_bound_ns"])
        report = w.build_report(view, as_of_ns=self.h.clock.now)
        self.assertEqual(report["models"]["sma200/base"]["entries"], 1)
        self.assertEqual(report["models"]["buy_hold/base"]["entries"], 1)
        self.assertEqual(report["recovered_references"], audit)
        diagnostic = report["diagnostics"]["references"][0]
        self.assertEqual(diagnostic["financial_reference_status"], "qualified")
        self.assertEqual(diagnostic["qualification_method"], "storage_owned_completion_upper_bound")
        self.assertEqual(diagnostic["full_window_coverage_status"], "invalid")
        self.assertEqual(report["diagnostics"]["jobs"][-1]["status"], "claimed")

    def test_exact_retained_link_receipt_preferred(self):
        view = self.fixture(exact=True)
        facts, audit = self.recover(view)
        self.assertEqual(len(facts), 1)
        self.assertEqual(audit[0]["kind"], "exact_retained_ack")
        self.assertEqual(audit[0]["actual_link_post_fsync_ns"], facts[0]["recorded_at_ns"])

    def test_exact_receipt_works_without_following_receive_after_same_batch_fault(self):
        view = self.fixture(exact=True, later_bad=True)
        facts, audit = self.recover(view)
        self.assertEqual(len(facts), 1)
        self.assertEqual(audit[0]["kind"], "exact_retained_ack")
        self.assertFalse(facts[0]["coverage_valid"])

    def test_exact_timely_receipt_remains_authoritative_with_late_follower(self):
        view = self.fixture(exact=True)
        selected = next(row for row in view.rows if row["payload"].get("kind") == "execution_reference")
        follower = next(row for row in view.rows if row["record_type"] == "blob" and row["sequence"] > selected["sequence"])
        follower["payload"]["stored_at"]["wall_ns"] = self.window + w.MINUTE
        self.assertEqual(self.recover(view)[1][0]["kind"], "exact_retained_ack")

    def test_later_clock_step_does_not_erase_exact_timely_selection(self):
        view = self.fixture(exact=True)
        reference = next(row for row in view.rows if row["payload"].get("kind") == "execution_reference")
        for row in view.rows:
            if row["sequence"] > reference["sequence"] + 1:
                row["appended_ns"] += w.SECOND
        facts, audit = self.recover(view, as_of=self.h.clock.now + w.SECOND)
        self.assertEqual(len(facts), 1)
        self.assertEqual(audit[0]["kind"], "exact_retained_ack")
        self.assertFalse(facts[0]["coverage_valid"])

    def test_same_batch_later_rows_do_not_change_original_selection(self):
        view = self.fixture(multi=True)
        facts, audit = self.recover(view)
        self.assertEqual(len(facts), 1)
        self.assertEqual(audit[0]["row_index"], 0)

    def test_rejected_sma_attempt_can_supply_buy_hold_price(self):
        view = self.fixture(rejected=True)
        self.assertEqual(len(self.recover(view)[0]), 1)
        report = w.build_report(view, as_of_ns=self.h.clock.now)
        self.assertEqual(report["models"]["buy_hold/base"]["entries"], 1)
        self.assertEqual(report["models"]["sma200/base"]["entries"], 0)

    def test_invalid_original_first_row_is_never_replaced(self):
        self.assertEqual(self.recover(self.fixture(invalid=True)), ([], []))

    def test_completed_invalid_report_keeps_its_original_invalid_fact(self):
        self.fixture(invalid=True)
        full = View(self.h.store, self.all_rows)
        self.assertEqual(self.recover(full), ([], []))
        references = [fact for fact in w.normalized_facts(full, as_of_ns=self.h.clock.now) if fact["kind"] == "reference"]
        self.assertEqual(len(references), 1)
        self.assertFalse(references[0]["valid"])

    def test_completed_window_retains_priority(self):
        view = self.fixture()
        self.assertEqual(self.recover(view, completed_windows={self.window}), ([], []))
        full = View(self.h.store, self.all_rows)
        self.assertEqual(self.recover(full), ([], []))

    def test_as_of_requires_all_completion_proof_append_clocks(self):
        view = self.fixture()
        _, audit = self.recover(view)
        needed = audit[0]["proof_sequences"][-1]
        at = next(row["appended_ns"] for row in view.rows if row["sequence"] == needed)
        self.assertEqual(audit[0]["proof_append_cutoff_ns"], at)
        self.assertEqual(self.recover(view, as_of=at - 1), ([], []))
        self.assertEqual(len(self.recover(view, as_of=at)[0]), 1)

    def test_missing_reference_link_or_follower_or_receipt_fails_closed(self):
        view = self.fixture()
        _, audit = self.recover(view)
        for sequence in [audit[0]["link_sequence"], *audit[0]["proof_sequences"]]:
            with self.subTest(sequence=sequence):
                broken = View(view.store, [row for row in view.rows if row["sequence"] != sequence])
                self.assertEqual(self.recover(broken), ([], []))

    def test_wrong_job_and_reversed_or_late_bound_fail_closed(self):
        view = self.fixture()
        _, audit = self.recover(view)
        sequence = audit[0]["proof_sequences"][0]
        for change in ("job", "reversed", "late"):
            broken = View(view.store, view.rows)
            blob = next(row for row in broken.rows if row["sequence"] == sequence)
            if change == "job":
                blob["job_id"] = "different-job"
            else:
                blob["payload"]["stored_at"]["wall_ns"] = self.window + (w.MINUTE if change == "late" else -w.MINUTE)
            with self.subTest(change=change):
                self.assertEqual(self.recover(broken), ([], []))

    def test_preselection_orphan_or_duplicate_derived_event_fails_closed(self):
        view = self.fixture()
        receipt = next(row for row in view.rows if row["payload"].get("kind") == "websocket_receipt")
        broken = View(view.store, [row for row in view.rows if row["sequence"] != receipt["sequence"]])
        self.assertEqual(self.recover(broken), ([], []))
        index = next(i for i, row in enumerate(view.rows) if row["payload"].get("kind") == "trade_batch_index")
        broken = View(view.store, view.rows[:index] + [view.rows[index]] + view.rows[index:])
        self.assertEqual(self.recover(broken), ([], []))

    def test_native_receipt_clock_must_match_prior_rest_evidence(self):
        view = self.fixture()
        native = next(row for row in view.rows if row["payload"].get("kind") == "native_input")
        native["payload"]["received_at_ms"] += 1
        self.assertEqual(self.recover(view), ([], []))

    def test_replay_preserves_native_input_without_final_daily_report(self):
        view = self.fixture()
        daily = [row for row in view.rows if row["job_id"] == "day-000-rest"]
        prefix = daily[:next(i for i, row in enumerate(daily) if row["payload"].get("kind") == "daily_decision")]
        with mock.patch.object(r.native_daily.NativeDailyDecider, "decide", wraps=self.h.worker.decider.decide) as decide:
            self.assertEqual(self.recover(View(view.store, prefix)), ([], []))
            self.assertEqual(decide.call_count, 1)

    def test_prior_unreported_native_history_preserves_later_rejected_attempt(self):
        self.h.daily()
        first = list(self.h.store.iter_events())
        cutoff = next(row["sequence"] for row in first if row["payload"].get("kind") == "daily_report")
        self.h.changed = fixtures.START // w.SECOND - 86400
        self.assertFalse(self.h.daily(1)["valid"])
        job = self.h.worker.jobs[3]
        connection = self.h.execution_connection(job)
        connection.events.append((job.window_start_ns + w.SECOND, json.dumps({"channel": "heartbeat"})))
        self.h.worker.run_job(job)
        rows = list(self.h.store.iter_events())
        end = next(row["sequence"] for row in rows if row["payload"].get("kind") == "lifecycle_report")
        prefix = [row for row in rows if row["sequence"] < cutoff or
                  (row["job_id"].startswith("day-001-") and row["sequence"] < end)]
        facts, _ = self.recover(View(self.h.store, prefix))
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["window_start_ns"], job.window_start_ns)

    def test_recovered_reference_merges_before_later_completed_day(self):
        self.fixture(interrupt=True)
        self.h.daily(1)
        facts = w.normalized_facts(self.h.store, as_of_ns=self.h.clock.now)
        self.assertEqual([fact["recorded_at_ns"] for fact in facts], sorted(fact["recorded_at_ns"] for fact in facts))
        report = w.build_report(self.h.store, as_of_ns=self.h.clock.now)
        self.assertEqual(report["models"]["buy_hold/base"]["entries"], 1)
        self.assertEqual(len(report["recovered_references"]), 1)

    def test_forward_adapter_reuses_same_proof_and_filters_prior_start(self):
        from research.btc_cost_band_forward import forward
        view = self.fixture()
        with mock.patch.multiple(forward, COLLECTOR_SHA256=w.protocol_sha256(), SOURCE_START=fixtures.START,
                                 START=fixtures.START, END=fixtures.START + 89*w.DAY):
            facts, _, snapshot = forward.extract(view, as_of_ns=self.h.clock.now)
            self.assertEqual([fact["price"] for fact in facts if fact["kind"] == "reference"], ["100.0"])
            self.assertEqual(len(snapshot["recovered_references"]), 1)
            with mock.patch.object(forward, "START", fixtures.START + w.DAY):
                facts, _, snapshot = forward.extract(view, as_of_ns=self.h.clock.now)
                self.assertEqual(facts, [])
                self.assertEqual(snapshot["recovered_references"], [])


if __name__ == "__main__":
    unittest.main()
