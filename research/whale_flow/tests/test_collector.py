import copy
import json
from pathlib import Path
import tempfile
import unittest
import io
import urllib.error
from unittest.mock import patch

from research.whale_flow.collector import Observer, RpcReader, compact_snapshot, error_kind, read_json, pack_input, unpack_input
from research.whale_flow.storage import Journal, DiskLimitExceeded
from research.whale_flow.tests.test_study import event, snapshot


def snap_record(at=100.0):
    snap = snapshot(at)
    snap["candidates"][0]["candidate"]["chain"] = "solana"
    return {"id": f"snapshot:{at}", "kind": "input_snapshot", "received_at_epoch": at, "snapshot": snap}


def rpc_record(at, rows, method="getSignaturesForAddress", **task_fields):
    return {"id": f"rpc:{at}", "kind": "input_rpc", "received_at_epoch": at,
            "task": {"method": method, "market": "pool1:token1", **task_fields},
            "response": {"result": rows, "received_at_epoch": at - 0.1}}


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


if __name__ == "__main__":
    unittest.main()
