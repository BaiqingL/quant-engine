"""Integration checks using a public mainnet v1 transaction, not a parser mock."""

import json
from pathlib import Path
import tempfile
import unittest

from research.whale_flow.collector import Observer, market_key
from research.whale_flow.storage import Journal


class CollectorParserIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads((Path(__file__).parent / "fixtures" / "float_mainnet.json").read_text())
        self.provenance = self.fixture["provenance"]
        self.transaction = self.fixture["transaction"]
        self.start = float(self.transaction["blockTime"]) + 1
        self.pool = self.provenance["pool_address"]
        self.token = self.provenance["token_address"]
        self.signature = self.provenance["signature"]
        self.market = market_key(self.pool, self.token)
        self.temp = tempfile.TemporaryDirectory()
        self.journal = Journal(self.temp.name)
        self.observer = Observer(self.journal, revision="observer-test-revision")
        self.observer.apply(self.snapshot(self.start))

    def tearDown(self):
        self.journal.close()
        self.temp.cleanup()

    def snapshot(self, at, price=0.01):
        return {"id": f"snapshot:{at}", "kind": "input_snapshot", "received_at_epoch": at,
                "snapshot": {"schema_version": 1, "captured_at_epoch": at,
                             "release_revision": "daemon-test-revision", "mode": "PAPER",
                             "sensor": {"updated_at_epoch": at, "sol_mid_px_usd": 86},
                             "candidates": [{"candidate": {"chain": "solana", "pool_address": self.pool,
                                                           "token_address": self.token, "symbol": "FLOAT"},
                                             "quote": {"pool_address": self.pool, "token_address": self.token,
                                                       "price_usd": price, "liquidity_usd": 600000,
                                                       "trade_fee_bps": 150, "updated_at_epoch": at,
                                                       "slot": self.transaction["slot"] + 1,
                                                       "source": "SOLANA_RPC_SNAPSHOT",
                                                       "execution_liquidity_supported": True},
                                             "security_check": {"is_safe": True}}]}}

    def rpc(self, at, method, result, **fields):
        return {"id": f"rpc:{at}", "kind": "input_rpc", "received_at_epoch": at,
                "task": {"method": method, "market": self.market, **fields},
                "response": {"result": result, "received_at_epoch": at - .05}}

    def enqueue(self):
        self.observer.apply(self.rpc(self.start + .1, "getSignaturesForAddress",
                                     [{"signature": "bootstrap-head", "slot": self.transaction["slot"] - 1,
                                       "err": None}]))
        self.observer.apply(self.rpc(self.start + 1, "getSignaturesForAddress",
                                     [{"signature": self.signature, "slot": self.transaction["slot"],
                                       "blockTime": self.transaction["blockTime"], "err": None}]))
        return self.signature + "@" + self.market

    def test_real_v1_swap_to_costed_horizon_and_restart(self):
        job = self.enqueue()
        task = self.observer.next_task(self.start + 1.1)
        self.assertEqual(task["params"][1]["maxSupportedTransactionVersion"], 1)
        self.observer.apply(self.rpc(self.start + 2, "getTransaction", self.transaction, job_id=job))
        self.assertEqual(self.observer.counts["parsed_swaps"], 1)
        self.assertEqual(self.observer.study.counters["observed_buys"], 1)
        self.assertFalse(self.observer.jobs)
        # The fixture is a real confirmed swap; these future quote marks are
        # synthetic integration inputs and are not presented as historical P&L.
        self.observer.apply(self.snapshot(self.start + 3))
        starts = [r for r in self.journal.iter_records() if r["kind"] == "study_start"]
        self.assertEqual(len(starts), 3)
        self.assertTrue(all(r["entry_at_epoch"] == self.start + 3 for r in starts))
        self.observer.apply(self.snapshot(self.start + 13.5, price=.0101))
        outcomes = [r for r in self.journal.iter_records() if r["kind"] == "study_outcome"]
        self.assertEqual(len(outcomes), 1)
        self.assertGreater(outcomes[0]["result"]["mark_return_bps"], 0)
        self.assertLess(outcomes[0]["result"]["net_pnl_usd"], 0)
        self.journal.close()
        self.journal = Journal(self.temp.name)
        recovered = Observer(self.journal, revision="observer-test-revision")
        self.assertEqual(recovered.counts["parsed_swaps"], 1)
        self.assertEqual(recovered.study.counters["observed_buys"], 1)
        self.assertEqual(len(recovered.study.pending), 2)
        recovered.apply({"id": "late-timer", "kind": "input_timer", "received_at_epoch": self.start + 70})
        outcomes = [r for r in self.journal.iter_records() if r["kind"] == "study_outcome"]
        self.assertEqual([r["status"] for r in outcomes], ["labeled", "missing", "missing"])

    def test_real_transaction_crash_replay_preserves_original_detection(self):
        job = self.enqueue()
        record = self.rpc(self.start + 2, "getTransaction", self.transaction, job_id=job)
        self.journal.append(record)  # Simulate crash after fsync, before applying/checkpointing.
        self.journal.close()
        self.journal = Journal(self.temp.name)
        recovered = Observer(self.journal, revision="observer-test-revision")
        flows = [r for r in self.journal.iter_records() if r["kind"] == "observed_flow"]
        self.assertEqual(len(flows), 1)
        self.assertEqual(flows[0]["event"]["signature"], self.signature)
        self.assertEqual(flows[0]["event"]["received_at_epoch"], self.start + 2)
        self.assertIsNotNone(flows[0]["event"]["trader"])
        recovered.checkpoint()
        again = Observer(self.journal, revision="observer-test-revision")
        self.assertEqual(again.counts["parsed_swaps"], 1)
        self.assertEqual(len([r for r in self.journal.iter_records() if r["kind"] == "observed_flow"]), 1)

    def test_each_expired_transaction_has_its_own_coverage_record(self):
        self.enqueue()
        second = {"signature": "second-signature", "slot": self.transaction["slot"] + 1, "err": None}
        self.observer.apply(self.rpc(self.start + 2, "getSignaturesForAddress", [second]))
        self.observer.apply({"id": "expire-two", "kind": "input_timer", "received_at_epoch": self.start + 100})
        expired = [r for r in self.journal.iter_records()
                   if r["kind"] == "coverage" and r["reason"] == "transaction_fetch_expired"]
        self.assertEqual(len(expired), 2)
        self.assertEqual({r["signature"] for r in expired}, {self.signature, "second-signature"})

    def test_observer_release_change_does_not_bridge_study_horizons(self):
        job = self.enqueue()
        self.observer.apply(self.rpc(self.start + 2, "getTransaction", self.transaction, job_id=job))
        self.observer.apply(self.snapshot(self.start + 3))
        self.observer.checkpoint()
        old_segment = self.observer.study.segment
        recovered = Observer(self.journal, revision="new-observer-revision")
        recovered.apply(self.snapshot(self.start + 4))
        outcomes = [r for r in self.journal.iter_records() if r["kind"] == "study_outcome"]
        self.assertEqual(len(outcomes), 3)
        self.assertTrue(all(r["status"] == "missing" and r["missing_reason"] == "release_changed"
                            for r in outcomes))
        self.assertFalse(recovered.study.pending)
        self.assertGreater(recovered.study.segment, old_segment)
        self.assertIn("new-observer-revision", recovered.study.revision)


if __name__ == "__main__":
    unittest.main()
