"""Fabricated durable evidence and exact arithmetic oracles only."""
from copy import deepcopy
from decimal import Decimal, localcontext
from fractions import Fraction
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from research.btc_cost_band_forward import forward as f
from research.kraken_paper import ledger, native_daily, storage


class Fixture:
    def __init__(self, path):
        self.now = f.SOURCE_START
        self.store = storage.EvidenceStore.create(path, protocol_sha256=f.COLLECTOR_SHA256,
            source_mode="synthetic", study_start_ms=f.SOURCE_START // 1_000_000, clock=self.clock)
        self.decider = native_daily.NativeDailyDecider(source_mode="synthetic")
        self.prices, self.versions = {}, {}

    def clock(self):
        return {"wall_ns": self.now, "monotonic_ns": self.now - 1000}

    def append(self, event):
        self.now += 1_000_000
        return self.store.append(event)

    def daily(self, index, *, completed=True, change_sum=False, bad_ack=False):
        day = f.SOURCE_START + index * ledger.DAY
        self.now = day + 5 * ledger.SECOND
        self.store.claim_job(f"day-{index:03d}-rest")
        rows = []
        for i in range(201):
            at = day - (200 - i) * ledger.DAY
            close = self.prices.get(at, "100")
            rows.append([at // ledger.SECOND, close, close, close, close, close, "5", 2])
        body = json.dumps({"error": [], "result": {"XXBTZUSD": rows, "last": day // ledger.SECOND}}).encode()
        received = self.now // 1_000_000
        raw = self.store.store_blob(body, "rest-ohlc")
        self.append({"kind": "rest_response", "response": {"kind": "ohlc", "raw_reference": raw,
            "after": {"wall_ns": received * 1_000_000}, "complete": True, "status": 200,
            "failure": None, "possible_unrecorded_bytes": False}})
        tick = self.now // 1_000_000 + 1
        self.append({"kind": "native_input", "raw_reference": raw, "day_start_ms": day // 1_000_000,
                     "received_at_ms": received, "decision_tick_ms": tick})
        candidate = self.decider.decide(body, day_start_ms=day // 1_000_000,
                                       received_at_ms=received, decision_tick_ms=tick)
        stored_candidate = deepcopy(candidate)
        if change_sum:
            stored_candidate["sum_closes"] = "1"
        valid = candidate["status"] == "candidate_ready"
        ack = self.append({"kind": "daily_decision", "day_start_ns": day,
                           "candidate": stored_candidate, "valid_candidate": valid, "errors": []})
        linked = self.append({"kind": "decision_acknowledgement", "acknowledgement": ack,
                              "deadline_ns": day + ledger.MINUTE})
        marks = []
        for observed in self.decider.snapshot()["observations"]:
            boundary = observed["period_end_exclusive_ms"] * 1_000_000
            version = f.event_hash(observed)
            if f.SOURCE_START < boundary < f.END and self.versions.get(boundary) != version:
                good = observed["valid"] and not observed["revised"]
                marks.append({"period_end_ns": boundary, "version": version,
                    "observed_at_ns": observed["first_received_at_ms"] * 1_000_000,
                    "close": observed["normalized_row"][4] if good else None, "valid": good})
                self.versions[boundary] = version
        report = {"kind": "daily_report", "day_start_ns": day, "valid": valid,
                  "target_long": candidate["target_long"], "decision_ack": {**ack, "linked_ack": linked},
                  "marks": marks, "source_mode": "synthetic", "source_admission": False}
        if bad_ack:
            report["decision_ack"]["event_sha256"] = "0" * 64
        report_ack = self.append(report)
        if completed:
            self.append({"kind": "job_finished", "job_id": f"day-{index:03d}-rest", "report_ack": report_ack})

    def reference(self, index, *, price="100", valid=True, coverage=True, terminal=False, changed_price=False):
        window = f.TERMINAL if terminal else f.SOURCE_START + index * ledger.DAY + ledger.HOUR
        self.now = window + ledger.SECOND
        job = "terminal-execution" if terminal else f"day-{index:03d}-execution"
        self.store.claim_job(job)
        observed = self.now
        raw = self.store.store_blob(b'{"synthetic":"selected trade"}', "websocket")
        self.append({"kind": "websocket_receipt", "record": {"sequence": 1,
            "after": {"wall_ns": observed}}, "raw_reference": raw})
        candidate = {"raw_sequence": 1, "raw_sha256": raw["sha256"], "row_index": 0,
            "observed_at_ns": observed, "source_time_ns": observed, "price": price,
            "errors": [] if valid else ["synthetic_invalid"], "valid": False}
        ack = self.append({"kind": "execution_reference", "candidate": candidate,
                           "validation_passed": valid})
        linked = self.append({"kind": "execution_acknowledgement", "acknowledged_kind": "execution_reference",
                              "acknowledgement": ack, "deadline_ns": window + ledger.MINUTE})
        candidate = {**candidate, "valid": valid, "ack": ack, "linked_ack": linked}
        if changed_price:
            candidate["price"] = "999"
        report_ack = self.append({"kind": "execution_report", "report": {"candidate": candidate,
            "window_start_ns": window, "coverage_valid": coverage}})
        self.append({"kind": "job_finished", "job_id": job, "report_ack": report_ack})

    def report(self, as_of):
        return f.build_report(self.store, as_of_ns=as_of, clock=lambda: max(as_of, self.now))


class ForwardTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.fixture = Fixture(Path(self.tmp) / "snapshot")
        self.addCleanup(self.fixture.store.close)

    def test_definition_has_exact_89_day_common_horizon(self):
        definition = f.registration()
        self.assertEqual(definition["duration_days"], 89)
        self.assertEqual(f.END, f.SOURCE_START + 90 * ledger.DAY)
        self.assertEqual(f.TERMINAL, f.SOURCE_START + 89 * ledger.DAY + 23 * ledger.HOUR)
        result = self.fixture.report(f.START)
        self.assertEqual(len(result["models"]), 8)
        self.assertEqual(len(result["coverage"]["decisions"]), 89)
        self.assertEqual(len(result["coverage"]["references"]), 90)
        self.assertEqual(len(result["coverage"]["daily_marks"]), 88)
        self.assertEqual(result["models"]["cash/base"]["valuation"]["pending_samples"], 89)

    def test_prestart_report_preserves_actual_as_of_and_pending_models(self):
        self.fixture.daily(0)
        result = self.fixture.report(self.fixture.now)
        self.assertLess(result["as_of_ns"], f.START)
        self.assertEqual(result["status"], "awaiting_comparison_start")
        self.assertEqual(result["coverage"]["decision_counts"]["pending"], 89)
        self.assertTrue(all(model["status"] == "pending" for model in result["models"].values()))
        self.assertEqual(result["candidate_decisions"], [])

    def test_filters_old_positions_and_resets_all_models_to_same_start(self):
        self.fixture.prices[f.SOURCE_START - ledger.DAY] = "110"
        self.fixture.prices[f.SOURCE_START] = "102"
        self.fixture.daily(0)
        self.fixture.reference(0, price="1")
        self.fixture.daily(1)
        self.fixture.reference(1, price="125")
        result = self.fixture.report(f.START + ledger.HOUR + ledger.MINUTE)
        for name, model in result["models"].items():
            if name.startswith("cash/"):
                self.assertEqual(model["fills"], [])
            else:
                self.assertEqual(len(model["fills"]), 1)
                self.assertEqual(model["fills"][0]["reference_price"], "125")
                self.assertEqual(model["fills"][0]["window_start_ns"], f.START + ledger.HOUR)
        self.assertEqual(len(result["candidate_decisions"]), 1)
        self.assertLess(result["candidate_decisions"][0]["source_acknowledged_at_ns"], f.START + ledger.MINUTE)

    def test_wide_native_decimal_boundary_uses_exact_fraction(self):
        with localcontext() as context:
            context.prec = 1100
            total = str(Decimal(200000) + Decimal("1e-1000"))
        self.assertFalse(f.band_target({"reference_count": 200, "latest_daily_close": "992", "sum_closes": total}, True))
        for held in (False, True):
            for close in ("992", "1000", "1008"):
                self.assertEqual(f.band_target({"reference_count": 200, "latest_daily_close": close,
                                               "sum_closes": "200000"}, held), held)

    def test_native_sum_and_decision_ack_mismatches_fail(self):
        self.fixture.daily(0, change_sum=True)
        with self.assertRaisesRegex(f.ForwardError, "native_candidate_replay_mismatch"):
            self.fixture.report(f.START)

    def test_bad_decision_ack_fails(self):
        self.fixture.daily(0, bad_ack=True)
        with self.assertRaisesRegex(f.ForwardError, "ack_record_mismatch"):
            self.fixture.report(f.START)

    def test_candidate_retains_units_and_controls_remain_independent(self):
        self.fixture.prices[f.SOURCE_START] = "100.5"
        self.fixture.prices[f.START] = "102"
        self.fixture.daily(0)
        self.fixture.daily(1)  # Missing reference affects raw SMA and buy-hold only.
        self.fixture.daily(2)
        self.fixture.reference(2)
        result = self.fixture.report(f.START + ledger.DAY + ledger.HOUR + ledger.MINUTE)
        for scenario in ledger.SLIPPAGE:
            self.assertFalse(result["models"][f"sma200/{scenario}"]["financial_state_known"])
            self.assertFalse(result["models"][f"buy_hold/{scenario}"]["financial_state_known"])
            candidate = result["models"][f"{f.POLICY}/{scenario}"]
            self.assertTrue(candidate["financial_state_known"])
            self.assertEqual(candidate["entries"], 1)
        self.assertEqual([row["target_long"] for row in result["candidate_decisions"]], [False, True])

    def test_missing_needed_reference_is_permanently_unresolved(self):
        self.fixture.prices[f.SOURCE_START] = "102"
        self.fixture.prices[f.START] = "103"
        self.fixture.daily(0)
        self.fixture.daily(1)
        self.fixture.daily(2)
        self.fixture.reference(2)
        result = self.fixture.report(f.START + ledger.DAY + ledger.HOUR + ledger.MINUTE)
        candidate = result["models"][f"{f.POLICY}/base"]
        self.assertFalse(candidate["financial_state_known"])
        self.assertEqual(candidate["unresolved_since_ns"], f.START + ledger.HOUR)
        self.assertEqual(candidate["fills"], [])
        self.assertEqual(len(result["candidate_decisions"]), 1)

    def test_incomplete_report_cannot_supply_decision(self):
        self.fixture.prices[f.SOURCE_START] = "102"
        self.fixture.daily(0)
        self.fixture.daily(1, completed=False)
        result = self.fixture.report(f.START + ledger.HOUR + ledger.MINUTE)
        self.assertEqual(result["coverage"]["decision_counts"]["missing"], 1)
        self.assertFalse(result["models"][f"{f.POLICY}/base"]["financial_state_known"])

    def test_later_revision_taints_mark_and_next_decision_without_rewriting_first(self):
        self.fixture.prices[f.SOURCE_START] = "102"
        self.fixture.daily(0)
        self.fixture.daily(1)
        self.fixture.reference(1)
        self.fixture.daily(2)
        self.fixture.reference(2)
        first = self.fixture.report(f.START + ledger.DAY + ledger.HOUR + ledger.MINUTE)
        self.fixture.prices[f.START] = "101"
        self.fixture.daily(3)
        second = self.fixture.report(f.START + 2 * ledger.DAY + ledger.HOUR + ledger.MINUTE)
        self.assertEqual(first["models"][f"{f.POLICY}/base"]["fills"],
                         second["models"][f"{f.POLICY}/base"]["fills"])
        self.assertEqual(second["coverage"]["daily_mark_counts"]["revised"], 1)
        self.assertFalse(second["models"][f"{f.POLICY}/base"]["financial_state_known"])

    def test_selected_reference_price_cannot_change_in_final_report(self):
        self.fixture.daily(0)
        self.fixture.reference(0, changed_price=True)
        with self.assertRaisesRegex(f.ForwardError, "selected_reference_changed"):
            self.fixture.report(f.START)

    def test_valid_selected_reference_survives_later_coverage_failure(self):
        self.fixture.prices[f.SOURCE_START] = "102"
        self.fixture.daily(0)
        self.fixture.daily(1)
        self.fixture.reference(1, coverage=False)
        result = self.fixture.report(f.START + ledger.HOUR + ledger.MINUTE)
        self.assertEqual(result["coverage"]["reference_counts"]["invalid"], 1)
        self.assertTrue(result["models"][f"{f.POLICY}/base"]["financial_state_known"])
        self.assertEqual(result["models"][f"{f.POLICY}/base"]["entries"], 1)

    def test_snapshot_corruption_and_active_writer_fail_closed(self):
        self.fixture.daily(0)
        with self.assertRaises(storage.StoreLocked):
            with storage.read_store(Path(self.tmp) / "snapshot"):
                self.fail("competing reader acquired active writer")
        self.fixture.store.close()
        blob = next((Path(self.tmp) / "snapshot/blobs").iterdir())
        blob.chmod(0o600)
        blob.write_bytes(b"corrupt")
        with self.assertRaises(storage.StorageError):
            storage.read_store(Path(self.tmp) / "snapshot")


class LedgerExtensionTests(unittest.TestCase):
    def test_default_and_explicit_90_days_are_identical(self):
        self.assertEqual(ledger.build_report([], study_start_ns=f.START, as_of_ns=f.START),
                         ledger.build_report([], study_start_ns=f.START, as_of_ns=f.START, duration_days=90))

    def test_invalid_duration_and_hook_contracts(self):
        for duration in (True, 0, 91, 89.0):
            with self.assertRaises(ledger.LedgerError):
                ledger.build_report([], study_start_ns=f.START, as_of_ns=f.START, duration_days=duration)
        for hook, label in ((None, "band"), (True, "band"), (lambda d, h: True, "sma200")):
            with self.assertRaises(ledger.LedgerError):
                ledger.build_report([], study_start_ns=f.START, as_of_ns=f.START,
                                    signal_policy=hook, signal_policy_label=label)

    def test_hook_return_must_be_boolean(self):
        decision = {"kind": "decision", "evidence_id": "day", "recorded_at_ns": f.START + ledger.SECOND,
                    "day_start_ns": f.START, "target_long": False, "valid": True}
        for value in (None, 0, 1, "false"):
            with self.assertRaisesRegex(ledger.LedgerError, "nonboolean_signal_policy_target"):
                ledger.build_report([decision], study_start_ns=f.START, as_of_ns=f.START + ledger.HOUR,
                    duration_days=89, signal_policy=lambda day, held: value, signal_policy_label="band")

    def test_89_day_terminal_and_fraction_accounting(self):
        facts = []
        for i in range(89):
            day = f.START + i * ledger.DAY
            facts.append({"kind": "decision", "evidence_id": f"d{i}", "recorded_at_ns": day + ledger.SECOND,
                          "day_start_ns": day, "target_long": True, "valid": True})
        facts.extend([
            {"kind": "reference", "evidence_id": "first", "recorded_at_ns": f.START + ledger.HOUR + 2 * ledger.SECOND,
             "window_start_ns": f.START + ledger.HOUR, "observed_at_ns": f.START + ledger.HOUR + ledger.SECOND,
             "price": "125", "valid": True, "coverage_valid": True},
            {"kind": "reference", "evidence_id": "terminal", "recorded_at_ns": f.TERMINAL + 2 * ledger.SECOND,
             "window_start_ns": f.TERMINAL, "observed_at_ns": f.TERMINAL + ledger.SECOND,
             "price": "150", "valid": True, "coverage_valid": True}])
        facts.sort(key=lambda row: row["recorded_at_ns"])
        result = ledger.build_report(facts, study_start_ns=f.START, as_of_ns=f.END, duration_days=89)
        self.assertEqual(result["terminal_window_start_ns"], f.TERMINAL)
        for scenario, bps in (("base", 5), ("stress", 25)):
            fee, slip = Fraction(8, 1000), Fraction(bps, 10000)
            expected = Fraction(10000) * 150 * (1-slip) * (1-fee) / (125 * (1+slip) * (1+fee))
            self.assertLess(abs(Fraction(result["models"][f"sma200/{scenario}"]["terminal_net_cash"]) - expected),
                            Fraction(1, 10**65))
            self.assertEqual(len(result["models"][f"sma200/{scenario}"]["valuation"]["samples"]), 90)


class FreezeTests(unittest.TestCase):
    def test_optional_amendment_is_verified_and_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            amendment = root / "amendment.json"
            amendment.write_bytes(b'{"synthetic_source_amendment":true}\n')
            freeze = {"schema": "btc-cost-band-forward-source-freeze-v1",
                "registration_sha256": f.REGISTRATION_SHA256, "source_sha256": f.source_hashes(),
                "independent_review_passed": True, "synthetic_tests_passed": True,
                "frozen_at_ns": f.START - ledger.DAY}
            path = root / "freeze.json"
            reader = MagicMock()
            reader.__enter__.return_value.header = {"source_mode": "unverified_external", "clock_source": "system"}
            with patch.object(f.storage, "read_store", return_value=reader), patch.object(f, "build_report", return_value={}):
                path.write_text(json.dumps(freeze))
                result = f.evaluate("synthetic", path, as_of_ns=f.START)
                self.assertIsNone(result["collector_source_amendment_sha256"])
                freeze.update(collector_source_amendment_path=str(amendment),
                              collector_source_amendment_sha256=f.digest(amendment.read_bytes()))
                path.write_text(json.dumps(freeze))
                result = f.evaluate("synthetic", path, as_of_ns=f.START)
                self.assertEqual(result["collector_source_amendment_sha256"], freeze["collector_source_amendment_sha256"])
                amendment.write_bytes(b"changed")
                with self.assertRaisesRegex(f.ForwardError, "collector_source_amendment_mismatch"):
                    f.evaluate("synthetic", path, as_of_ns=f.START)

    def test_freeze_at_future_start_is_rejected_before_snapshot_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "freeze.json"
            path.write_text(json.dumps({"schema": "btc-cost-band-forward-source-freeze-v1",
                "registration_sha256": f.REGISTRATION_SHA256, "source_sha256": f.source_hashes(),
                "independent_review_passed": True, "synthetic_tests_passed": True, "frozen_at_ns": f.START}))
            with patch.object(f.storage, "read_store", side_effect=AssertionError("snapshot must not open")):
                with self.assertRaisesRegex(f.ForwardError, "forward_source_freeze_required"):
                    f.evaluate("synthetic", path, as_of_ns=f.START)


if __name__ == "__main__":
    unittest.main()
