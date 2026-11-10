import copy
import json
from pathlib import Path
import tempfile
import unittest
import io
import urllib.error
from concurrent.futures import Future
from contextlib import redirect_stdout
from unittest.mock import patch

from research.whale_flow.collector import Observer, RpcReader, compact_snapshot, error_kind, read_json, pack_input, unpack_input, collection_interval, followup_snapshot, cohort_quote_rows, main
from research.whale_flow.storage import Journal, DiskLimitExceeded
from research.whale_flow.study import WhaleStudy
from research.whale_flow.tests.test_study import event, snapshot


def snap_record(at=100.0):
    snap = snapshot(at)
    snap["candidates"][0]["candidate"]["chain"] = "solana"
    return {"id": f"snapshot:{at}", "kind": "input_snapshot", "received_at_epoch": at, "snapshot": snap}


def rpc_record(at, rows, method="getSignaturesForAddress", **task_fields):
    return {"id": f"rpc:{at}", "kind": "input_rpc", "received_at_epoch": at,
            "task": {"method": method, "market": "pool1:token1", **task_fields},
            "response": {"result": rows, "received_at_epoch": at - 0.1}}


class ImmediateExecutor:
    def __init__(self, **_): pass
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def submit(self, function, *args):
        future = Future()
        future.set_result(function(*args))
        return future


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.journal = Journal(self.temp.name)
        self.observer = Observer(self.journal)
        self.observer.apply(snap_record())

    def tearDown(self):
        self.journal.close()
        self.temp.cleanup()

    def seed(self):
        self.observer.apply(rpc_record(100.1, [{"signature": "old", "slot": 90, "err": None}]))

    def enqueue(self):
        self.seed()
        self.observer.apply(rpc_record(101, [{"signature": "sig1", "slot": 100, "err": None}]))

    def test_bootstrap_does_not_backdate_old_transactions(self):
        self.seed()
        self.assertEqual(self.observer.jobs, {})
        self.assertEqual(self.observer.markets["pool1:token1"]["head"], "old")
        self.assertEqual(self.observer.counts["market_bootstrap"], 1)

    def test_empty_bootstrap_then_first_new_transaction(self):
        self.observer.apply(rpc_record(100.1, []))
        self.observer.apply(rpc_record(101, [{"signature": "sig1", "slot": 100, "err": None}]))
        self.assertEqual(len(self.observer.jobs), 1)

    def test_polling_cursor_and_transaction_version(self):
        self.enqueue()
        task = self.observer.next_task(102)
        self.assertEqual(task["method"], "getTransaction")
        self.assertEqual(task["params"][1]["maxSupportedTransactionVersion"], 1)
        self.assertEqual(task["params"][1]["commitment"], "confirmed")
        self.observer.jobs.clear()
        task = self.observer.next_task(120)
        self.assertEqual(task["params"][1]["until"], "sig1")

    def test_decoded_event_waits_for_quote_after_actual_availability(self):
        self.enqueue()
        record = rpc_record(102, {}, "getTransaction", job_id="sig1@pool1:token1")
        with patch("research.whale_flow.collector.parse_transaction", return_value=event()):
            self.observer.apply(record)
        self.assertEqual(self.observer.study.counters["observed_buys"], 1)
        self.assertEqual(self.observer.pending_markets(), {("pool1", "token1")})
        self.observer.apply(snap_record(103))
        outputs = list(self.journal.iter_records())
        flow = next(r for r in outputs if r["kind"] == "observed_flow")
        starts = [r for r in outputs if r["kind"] == "study_start"]
        self.assertEqual(flow["event"]["received_at_epoch"], 102)
        self.assertEqual([r["due_at_epoch"] for r in starts], [113, 133, 163])
        self.assertTrue(all(r["id"] == r["record_id"] for r in starts))

    def test_duplicate_input_does_not_rewind_cursor_or_count(self):
        self.enqueue()
        latest = self.observer.last_input_id
        self.observer.apply(snap_record())
        self.assertEqual(self.observer.last_input_id, latest)

    def test_crash_after_input_append_replays_once_with_original_time(self):
        self.enqueue()
        record = rpc_record(102, {}, "getTransaction", job_id="sig1@pool1:token1")
        self.journal.append(record)
        self.journal.close()
        self.journal = Journal(self.temp.name)
        with patch("research.whale_flow.collector.parse_transaction", return_value=event()):
            recovered = Observer(self.journal)
        self.assertEqual(recovered.study.counters["observed_buys"], 1)
        self.assertEqual(next(iter(recovered.study.waiting.values()))["event"]["received_at_epoch"], 102)
        recovered.checkpoint()
        again = Observer(self.journal)
        self.assertEqual(again.study.counters["observed_buys"], 1)
        self.assertEqual(len([r for r in self.journal.iter_records() if r["kind"] == "observed_flow"]), 1)

    def test_error_response_does_not_consume_transaction(self):
        self.enqueue()
        record = rpc_record(102, None, "getTransaction", job_id="sig1@pool1:token1")
        record["response"] = {"error": "http_429"}
        self.observer.apply(record)
        self.assertIn("sig1@pool1:token1", self.observer.jobs)
        self.assertEqual(self.observer.jobs["sig1@pool1:token1"]["next_attempt_at_epoch"], 117)

    def test_expired_transaction_recorded_as_missing(self):
        self.enqueue()
        self.observer.apply({"id": "timer1", "kind": "input_timer", "received_at_epoch": 200})
        self.assertFalse(self.observer.jobs)
        self.assertEqual(self.observer.counts["transaction_fetch_expired"], 1)

    def test_regressed_signature_watermark_is_rejected(self):
        self.seed()
        self.observer.apply(rpc_record(101, [{"signature": "older", "slot": 80, "err": None}]))
        self.assertEqual(self.observer.markets["pool1:token1"]["head"], "old")
        self.assertFalse(self.observer.jobs)

    def test_disappeared_market_retained_for_followup(self):
        snap = snapshot(110)
        snap["candidates"] = []
        self.observer.update_markets(snap, 110)
        self.assertIn("pool1:token1", self.observer.markets)
        self.observer.update_markets(snap, 221)
        self.assertNotIn("pool1:token1", self.observer.markets)

    def test_unidentified_or_unsupported_pools_do_not_consume_poll_budget(self):
        snap = snap_record(101)["snapshot"]
        other = copy.deepcopy(snap["candidates"][0])
        other["candidate"]["pool_address"] = "unidentified_pool"
        other["quote"] = None
        snap["candidates"].append(other)
        self.observer.update_markets(snap, 101)
        self.assertEqual(len(self.observer.markets), 1)

    def test_rpc_reader_forbids_trading_methods(self):
        with self.assertRaises(ValueError):
            RpcReader("http://127.0.0.1").call({"method": "sendTransaction"})

    def test_rpc_rate_limit_uses_fallback_and_respects_retry_after(self):
        reader = RpcReader("http://configured.example", ("http://fallback.example",))
        task = {"method": "getTransaction", "params": []}
        limited = urllib.error.HTTPError("http://configured.example?secret=private", 429, "limited", {"Retry-After": "30"}, None)
        with patch("research.whale_flow.collector.time.time", return_value=100), patch("research.whale_flow.collector.read_json", side_effect=limited):
            first = reader.call(task)
        self.assertEqual(first["error"], "http_429")
        self.assertEqual(reader.available_at[0], 130)
        self.assertNotIn("secret", json.dumps(first))
        with patch("research.whale_flow.collector.time.time", return_value=101), patch("research.whale_flow.collector.read_json", return_value={"result": {}}):
            second = reader.call(task)
        self.assertEqual(second["provider_index"], 1)
        self.assertEqual(reader.preferred, 1)

    def test_all_providers_backing_off_makes_no_request(self):
        reader = RpcReader("http://configured.example")
        reader.available_at = [200]
        with patch("research.whale_flow.collector.time.time", return_value=100), patch("research.whale_flow.collector.read_json") as call:
            result = reader.call({"method": "getTransaction", "params": []})
        self.assertEqual(result["error"], "rpc_backoff")
        call.assert_not_called()

    def test_error_redaction_and_snapshot_compaction(self):
        self.assertEqual(error_kind(ValueError("api-key=secret")), "ValueError")
        self.assertNotIn("balances", compact_snapshot({"candidates": [], "balances": {"secret": 1}}))

    def test_storage_failure_is_not_treated_as_network_failure(self):
        self.observer.last_checkpoint_monotonic = float("-inf")
        with patch.object(self.journal, "checkpoint", side_effect=DiskLimitExceeded("cap")):
            with self.assertRaises(DiskLimitExceeded):
                self.observer.apply(snap_record(101))

    def test_provider_numeric_overflow_is_rejected_before_journaling(self):
        with patch("urllib.request.urlopen", return_value=io.BytesIO(b'{"result":1e999}')):
            with self.assertRaises(ValueError):
                read_json("http://unused")

    def test_input_compression_preserves_payload_and_replays(self):
        record = snap_record(101)
        record["snapshot"]["padding"] = "public-data" * 1000
        packed = pack_input(record)
        self.assertLess(len(json.dumps(packed)), len(json.dumps(record)) / 2)
        self.assertEqual(unpack_input(packed), record)
        self.journal.append(packed)
        recovered = Observer(self.journal)
        self.assertEqual(recovered.latest_snapshot["padding"], record["snapshot"]["padding"])

    def test_observer_release_change_closes_prior_policy_windows(self):
        self.enqueue()
        with patch("research.whale_flow.collector.parse_transaction", return_value=event()):
            self.observer.apply(rpc_record(102, {}, "getTransaction", job_id="sig1@pool1:token1"))
        self.observer.apply(snap_record(103))
        self.observer.checkpoint()
        self.journal.close()
        self.journal = Journal(self.temp.name)
        revised = Observer(self.journal, revision="new-observer-code")
        revised.apply(snap_record(104))
        missing = [r for r in self.journal.iter_records() if r["kind"] == "study_outcome"]
        self.assertEqual(len(missing), 3)
        self.assertTrue(all(r["missing_reason"] == "release_changed" for r in missing))
        self.assertEqual(revised.study.revision, "rev1|observer:new-observer-code")

    def test_active_sampling_catches_available_quote_without_relaxing_deadline(self):
        def simulate(interval):
            study = WhaleStudy()
            study.observe_event(event(), 100, "rev1")
            study.observe_snapshot(snapshot(101))
            now, output = 101.0, []
            while now < 113.1:
                now += interval + 0.0001  # small real scheduler drift
                # A post-horizon quote becomes available after source/RPC delay.
                observed = 111.5 if now >= 112.6 else min(now, 110.9)
                output.extend(study.observe_snapshot(snapshot(now, observed=observed), now))
            return next(r for r in output if r["kind"] == "study_outcome" and r["horizon_seconds"] == 10)
        slow = simulate(collection_interval(set()))
        fast = simulate(collection_interval({("pool1", "token1")}))
        self.assertEqual(slow["status"], "missing")
        self.assertEqual(fast["status"], "labeled")
        self.assertLessEqual(fast["endpoint_delay_seconds"], 2.0)
        self.assertGreaterEqual(fast["exit_quote"]["updated_at_epoch"], fast["due_at_epoch"])

    def prepare_followup(self):
        self.enqueue()
        with patch("research.whale_flow.collector.parse_transaction", return_value=event()):
            self.observer.apply(rpc_record(102, {}, "getTransaction", job_id="sig1@pool1:token1"))
        self.observer.apply(snap_record(103))
        self.observer.apply(snap_record(112))
        self.observer.checkpoint()
        row = snap_record(114)["snapshot"]["candidates"][0]
        sensor = self.observer.latest_snapshot["sensor"]
        return followup_snapshot(self.observer, [row], sensor, "rev1", "rev1", 114, source_error="http_503")

    def test_completed_followup_during_primary_failure_does_not_renew_primary(self):
        followup = self.prepare_followup()
        self.assertIsNotNone(followup)
        self.assertFalse(followup["source_snapshot_available"])
        self.assertEqual(followup["source_snapshot_error"], "http_503")
        self.assertEqual(followup["sensor"]["updated_at_epoch"], 112)
        self.assertIsNone(followup["research_cohort"][0]["security_check"])
        record = {"id": "followup:test", "kind": "input_followup", "received_at_epoch": 114, "snapshot": followup}
        self.observer.apply(record)
        self.assertEqual(self.observer.last_snapshot_received, 112)
        self.assertEqual(self.observer.latest_snapshot["captured_at_epoch"], 112)
        self.assertEqual(self.observer.study.counters["labeled"], 1)
        recovered = Observer(self.journal)
        self.assertEqual(recovered.study.to_state(), self.observer.study.to_state())
        self.assertEqual(len([r for r in self.journal.iter_records() if r["kind"] == "study_outcome"]), 1)

    def test_followup_requires_recent_primary_and_unchanged_release(self):
        row = snap_record(101)["snapshot"]["candidates"][0]
        self.assertIsNone(followup_snapshot(self.observer, [row], {}, "rev1", "new-release", 101, source_error="http_503"))
        self.assertIsNone(followup_snapshot(self.observer, [row], {}, "rev1", "rev1", 106, source_error="http_503"))
        self.assertIsNone(followup_snapshot(self.observer, [row], {}, "rev1", "rev1", 99, source_error="http_503"))
        self.assertIsNone(followup_snapshot(self.observer, [row], {}, "rev1", "rev1", 101, source_error="http_401"))
        self.observer.latest_snapshot["source_snapshot_captured_at_epoch"] = 95
        self.assertIsNone(followup_snapshot(self.observer, [row], {}, "rev1", "rev1", 101, source_error="http_503"))

    def test_followup_cannot_admit_future_or_stale_quotes(self):
        followup = self.prepare_followup()
        quote = followup["research_cohort"][0]["quote"]
        quote["updated_at_epoch"] = 114.1
        self.observer.apply({"id": "followup:future", "kind": "input_followup", "received_at_epoch": 114, "snapshot": followup})
        self.assertEqual(self.observer.study.counters.get("labeled", 0), 0)
        quote["updated_at_epoch"] = 110
        followup["captured_at_epoch"] = 114.5
        self.observer.apply({"id": "followup:stale", "kind": "input_followup", "received_at_epoch": 114.5, "snapshot": followup})
        self.assertEqual(self.observer.study.counters.get("labeled", 0), 0)

    def test_malformed_helper_rows_preserve_valid_partial_response(self):
        row = snap_record(101)["snapshot"]["candidates"][0]
        rows, rejected = cohort_quote_rows([
            None, "bad", {"pool_address": [], "token_address": "token1"},
            {"pool_address": "unrequested", "token_address": "token1"}, row["quote"],
        ], [row["candidate"]])
        self.assertEqual(rejected, 4)
        self.assertEqual(rows, [{"candidate": row["candidate"], "quote": row["quote"], "security_check": None}])

    def test_active_loop_preserves_provider_rates_and_drains_during_503(self):
        clock = [100.0]
        calls = {"snapshot": [], "rpc": [], "helper": []}
        def source_snapshot(*_):
            now = clock[0]
            calls["snapshot"].append(now)
            if now == 100.25:
                failure = urllib.error.HTTPError("http://localhost", 503, "pending publication", {}, None)
                failure.close()
                raise failure
            snap = snap_record(now)["snapshot"]
            row = snap["candidates"][0]
            snap["candidates"] = []
            for index in range(1, 9):
                item = copy.deepcopy(row)
                for field in ("candidate", "quote"):
                    item[field].update(pool_address=f"pool{index}", token_address=f"token{index}")
                snap["candidates"].append(item)
            return snap
        def rpc_call(_self, _task):
            calls["rpc"].append(clock[0])
            return {"result": [], "received_at_epoch": clock[0]}
        def helper_call(_self, _candidates, _sensor):
            calls["helper"].append(clock[0])
            return {"quotes": [None, snap_record(clock[0])["snapshot"]["candidates"][0]["quote"]], "completed_at_epoch": clock[0]}
        root = Path(self.temp.name) / "runtime"
        root.mkdir()
        (root / ".dashboard_credentials").write_text("USERNAME=test\nPASSWORD=test\n")
        (root / "RELEASE_REVISION").write_text("rev1\n")
        helper = root / "research_quote"
        helper.touch()
        data = root / "observer"
        with patch("research.whale_flow.collector.time.time", side_effect=lambda: clock[0]), \
             patch("research.whale_flow.collector.time.monotonic", side_effect=lambda: clock[0]), \
             patch("research.whale_flow.collector.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)), \
             patch("research.whale_flow.collector.signal.signal"), \
             patch("research.whale_flow.collector.ThreadPoolExecutor", ImmediateExecutor), \
             patch("research.whale_flow.collector.dashboard_snapshot", side_effect=source_snapshot), \
             patch("research.whale_flow.collector.RpcReader.call", rpc_call), \
             patch("research.whale_flow.collector.QuoteBridge.fetch", helper_call), \
             patch.object(Observer, "pending_markets", return_value={("pool1", "token1")}), \
             redirect_stdout(io.StringIO()):
            main(["--root", str(root), "--data-dir", str(data), "--quote-helper", str(helper), "--duration", "3"])
        self.assertEqual(len(calls["snapshot"]), 12)
        self.assertEqual(calls["rpc"], [100, 101, 102])
        self.assertEqual(calls["helper"], [100, 102])
        with Journal(data) as journal:
            records = list(journal.iter_records())
        self.assertEqual(len([r for r in records if r["kind"] == "input_followup"]), 1)
        self.assertEqual(len([r for r in records if r["kind"] == "input_error" and r["error"] == "http_503"]), 1)
        invalid_quotes = [r for r in records if r["kind"] == "input_error" and r["error"] == "invalid_quote_rows"]
        self.assertEqual(len(invalid_quotes), 2)
        self.assertTrue(all(r["rejected_quote_rows"] == 1 for r in invalid_quotes))

    def test_idle_eligibility_change_is_durable_before_dependent_rpc(self):
        clock = [100.0]
        signature_requests = [0]
        def source_snapshot(*_):
            snap = snap_record(clock[0])["snapshot"]
            if clock[0] == 100:
                snap["candidates"][0]["quote"] = None
            return snap
        def rpc_call(_self, task):
            if task["method"] == "getSignaturesForAddress":
                signature_requests[0] += 1
                result = [] if signature_requests[0] == 1 else [{"signature": "sig1", "slot": 100, "err": None}]
            else:
                result = {}
            return {"result": result, "received_at_epoch": clock[0]}
        root = Path(self.temp.name) / "idle-runtime"
        root.mkdir()
        (root / ".dashboard_credentials").write_text("USERNAME=test\nPASSWORD=test\n")
        data = root / "observer"
        with patch("research.whale_flow.collector.time.time", side_effect=lambda: clock[0]), \
             patch("research.whale_flow.collector.time.monotonic", side_effect=lambda: clock[0]), \
             patch("research.whale_flow.collector.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)), \
             patch("research.whale_flow.collector.signal.signal"), \
             patch("research.whale_flow.collector.ThreadPoolExecutor", ImmediateExecutor), \
             patch("research.whale_flow.collector.dashboard_snapshot", side_effect=source_snapshot), \
             patch("research.whale_flow.collector.RpcReader.call", rpc_call), \
             patch("research.whale_flow.collector.parse_transaction", return_value=event()), \
             redirect_stdout(io.StringIO()):
            main(["--root", str(root), "--data-dir", str(data), "--duration", "17"])
            with Journal(data) as journal:
                saved = journal.load_checkpoint()
                self.assertEqual(saved["study"]["counters"]["observed_buys"], 1)
                self.assertEqual(len(saved["study"]["pending"]), 3)
                # A rebuild without a checkpoint must retain the idle change
                # from quote=None to eligible, even with identical membership.
                with patch.object(journal, "load_checkpoint", return_value=None):
                    rebuilt = Observer(journal)
                self.assertEqual(rebuilt.study.to_state(), saved["study"])
                self.assertEqual(rebuilt.markets, saved["markets"])
                # Restore the actual checkpoint, then continue the same fresh
                # endpoint input on both sides of the crash boundary.
                recovered = Observer(journal)
                live = WhaleStudy.from_state(saved["study"])
                due = min(s["due_at_epoch"] for s in live.pending.values())
                record = snap_record(due + 0.5)
                reference = copy.deepcopy(record["snapshot"])
                reference["release_revision"] = live.revision
                expected = live.observe_snapshot(reference, due + 0.5)
                recovered.apply(record)
                self.assertEqual(recovered.study.to_state(), live.to_state())
                self.assertEqual(len([r for r in expected if r["kind"] == "study_outcome" and r["status"] == "labeled"]), 1)

    def test_slow_journal_writes_do_not_shorten_provider_submit_intervals(self):
        clock = [100.0]
        calls = {"rpc": [], "helper": []}
        delayed = set()
        original_append = Journal.append
        def slow_append(journal, record):
            result = original_append(journal, record)
            kind = record["kind"]
            if kind in {"input_snapshot", "input_timer"} and kind not in delayed:
                delayed.add(kind)
                clock[0] += 1.9
            return result
        def source_snapshot(*_):
            snap = snap_record(1000 + clock[0])["snapshot"]
            row = snap["candidates"][0]
            snap["candidates"] = []
            for index in range(1, 9):
                item = copy.deepcopy(row)
                for field in ("candidate", "quote"):
                    item[field].update(pool_address=f"pool{index}", token_address=f"token{index}")
                snap["candidates"].append(item)
            return snap
        def rpc_call(_self, _task):
            calls["rpc"].append(clock[0])
            if len(calls["rpc"]) == 1:
                return {"error": "http_429", "retry_after_epoch": 1000 + clock[0] + 2.5}
            return {"result": [], "received_at_epoch": 1000 + clock[0]}
        def helper_call(_self, _candidates, _sensor):
            calls["helper"].append(clock[0])
            return {"quotes": [], "completed_at_epoch": clock[0]}
        root = Path(self.temp.name) / "slow-journal-runtime"
        root.mkdir()
        (root / ".dashboard_credentials").write_text("USERNAME=test\nPASSWORD=test\n")
        helper = root / "research_quote"
        helper.touch()
        with patch("research.whale_flow.collector.time.time", side_effect=lambda: 1000 + clock[0]), \
             patch("research.whale_flow.collector.time.monotonic", side_effect=lambda: clock[0]), \
             patch("research.whale_flow.collector.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)), \
             patch("research.whale_flow.collector.signal.signal"), \
             patch("research.whale_flow.collector.ThreadPoolExecutor", ImmediateExecutor), \
             patch("research.whale_flow.collector.dashboard_snapshot", side_effect=source_snapshot), \
             patch("research.whale_flow.collector.RpcReader.call", rpc_call), \
             patch("research.whale_flow.collector.QuoteBridge.fetch", helper_call), \
             patch.object(Observer, "pending_markets", return_value={("pool1", "token1")}), \
             patch.object(Journal, "append", slow_append), \
             redirect_stdout(io.StringIO()):
            main(["--root", str(root), "--data-dir", str(root / "observer"), "--quote-helper", str(helper), "--duration", "8"])
        self.assertGreaterEqual(len(calls["rpc"]), 3)
        self.assertGreaterEqual(len(calls["helper"]), 2)
        # Provider backoff remains a wall-clock deadline even though request
        # spacing uses a different monotonic time base.
        self.assertGreaterEqual(calls["rpc"][1] - calls["rpc"][0], 2.5)
        self.assertTrue(all(b - a >= 1.0 for a, b in zip(calls["rpc"], calls["rpc"][1:])), calls)
        self.assertTrue(all(b - a >= 2.0 for a, b in zip(calls["helper"], calls["helper"][1:])), calls)


if __name__ == "__main__":
    unittest.main()
