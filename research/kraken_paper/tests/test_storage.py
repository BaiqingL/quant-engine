import hashlib
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest import mock

from research.kraken_paper import storage as s


PROTOCOL = "a" * 64
START = 1_794_355_200_000


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode()


class Clock:
    def __init__(self):
        self.now = 1000

    def __call__(self):
        self.now += 1
        return {"wall_ns": self.now + 10_000, "monotonic_ns": self.now}


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "study"
        self.clock = Clock()
        self.enterContext(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("no network")))
        self.enterContext(mock.patch.object(socket, "create_connection", side_effect=AssertionError("no network")))

    def create(self, **kwargs):
        args = dict(protocol_sha256=PROTOCOL, source_mode="synthetic", study_start_ms=START,
                    clock=self.clock)
        args.update(kwargs)
        return s.EvidenceStore.create(self.path, **args)

    def reopen(self, **kwargs):
        args = dict(protocol_sha256=PROTOCOL, source_mode="synthetic", clock=self.clock)
        args.update(kwargs)
        return s.EvidenceStore.open(self.path, **args)

    def raw_rows(self):
        return [json.loads(line) for line in (self.path / "events.jsonl").read_bytes().splitlines()]

    def test_create_claim_blob_event_independent_hashes_and_replay(self):
        event = {"kind": "decision", "asserted_source_time": 1, "unicode": "π"}
        with self.create() as store:
            claim = store.claim_job("rest:day0")
            blob = store.store_blob(b"fabricated REST body", "rest")
            ack = store.append(event)
            self.assertEqual(store.read_blob(blob), b"fabricated REST body")
            self.assertEqual(ack["event_sha256"], hashlib.sha256(canonical(event)).hexdigest())
            self.assertTrue(ack["durable"])
            self.assertEqual((claim["sequence"], blob["sequence"], ack["sequence"]), (1, 2, 3))
            self.assertEqual(store.header["schema"], "kraken-paper-evidence-v1")
            self.assertEqual(store.header["market"], "Kraken BTC/USD spot")
            self.assertEqual(store.header["clock_source"], "injected_test")
            self.assertNotIn("records", store.snapshot())
        previous = None
        rows = self.raw_rows()
        for index, row in enumerate(rows):
            expected = hashlib.sha256(canonical({k: v for k, v in row.items() if k != "sha256"})).hexdigest()
            self.assertEqual(row["sha256"], expected)
            if index:
                self.assertEqual(row["sequence"], index)
                self.assertEqual(row["prev_sha256"], previous)
            previous = expected
        with s.read_store(self.path) as store:
            self.assertEqual(list(store.iter_events()), rows[1:])
            self.assertEqual(store.claimed_jobs, frozenset({"rest:day0"}))
            self.assertEqual(store.read_blob(blob), b"fabricated REST body")

    def test_exclusive_creation_and_immutable_binding(self):
        with self.create():
            with self.assertRaises(s.StorageError):
                self.create()
        before = (self.path / "events.jsonl").read_bytes()
        for fields in ({"protocol_sha256": "b" * 64}, {"source_mode": "unverified_external"},
                       {"market": "Binance BTCUSDT spot"}):
            with self.subTest(fields=fields), self.assertRaises(s.StorageError):
                self.reopen(**fields)
        self.assertEqual((self.path / "events.jsonl").read_bytes(), before)

    def test_invalid_binding_does_not_create_directory(self):
        for fields in ({"protocol_sha256": "wrong"}, {"source_mode": "verified_live"},
                       {"study_start_ms": START + 1}, {"study_start_ms": True},
                       {"market": "BTC/USDT"}):
            with self.subTest(fields=fields), self.assertRaises(s.StorageError):
                self.create(**fields)
            self.assertFalse(self.path.exists())

    def test_external_system_clock_binding_cannot_reopen_with_test_clock(self):
        with self.create(source_mode="unverified_external", clock=s.system_clock) as store:
            self.assertEqual(store.header["clock_source"], "system")
        with self.assertRaises(s.StorageError):
            self.reopen(source_mode="unverified_external")
        with self.reopen(source_mode="unverified_external", clock=s.system_clock):
            pass

    def test_reopen_consumes_old_claim_and_requires_fresh_job(self):
        with self.create() as store:
            store.claim_job("window:day0")
        with self.reopen() as store:
            with self.assertRaises(s.JobAlreadyClaimed):
                store.claim_job("window:day0")
            with self.assertRaises(s.StorageError):
                store.append({"not": "resumed"})
            with self.assertRaises(s.StorageError):
                store.store_blob(b"not resumed", "ws")
            store.claim_job("window:day1")
            store.append({"kind": "new_job"})
        with s.read_store(self.path) as store:
            self.assertEqual(store.claimed_jobs, frozenset({"window:day0", "window:day1"}))

    def test_storage_clocks_are_owned_and_payload_ack_mutations_detached(self):
        with self.create() as store:
            store.claim_job("job")
            event = {"persisted_at": {"wall_ns": 1}, "nested": [1]}
            ack = store.append(event)
            self.assertGreater(ack["persisted_at"]["wall_ns"], 1)
            event["nested"].append(2)
            ack["persisted_at"]["wall_ns"] = 0
            records = list(store.iter_events())
            self.assertEqual(records[-1]["payload"]["nested"], [1])
            self.assertEqual(records[-1]["payload"]["persisted_at"], {"wall_ns": 1})
            records[-1]["payload"]["nested"].append(3)
            self.assertEqual(list(store.iter_events())[-1]["payload"]["nested"], [1])

    def test_blob_and_reference_fsync_precede_ack_clock(self):
        with self.create() as store:
            store.claim_job("job")
            real_sync, seen = os.fsync, []

            def synced(fd):
                seen.append((os.fstat(fd).st_ino, self.clock.now))
                real_sync(fd)

            with mock.patch.object(s.os, "fsync", side_effect=synced):
                ref = store.store_blob(b"fabricated", "rest")
            expected = [(self.path / "blobs" / ref["path"]).stat().st_ino,
                        (self.path / "blobs").stat().st_ino,
                        (self.path / "events.jsonl").stat().st_ino]
            self.assertEqual([inode for inode, _ in seen], expected)
            self.assertGreater(ref["stored_at"]["monotonic_ns"], seen[1][1])
            self.assertGreater(ref["persisted_at"]["monotonic_ns"], seen[-1][1])
            self.assertLessEqual(ref["stored_at"]["monotonic_ns"], ref["persisted_at"]["monotonic_ns"])

    def test_header_and_directory_creation_fsynced(self):
        real_sync, seen = os.fsync, []

        def synced(fd):
            seen.append(os.fstat(fd).st_ino)
            real_sync(fd)

        with mock.patch.object(s.os, "fsync", side_effect=synced):
            with self.create():
                expected = [(self.path / "events.jsonl").stat().st_ino,
                            (self.path / "blobs").stat().st_ino, self.path.stat().st_ino,
                            self.root.stat().st_ino]
                self.assertEqual(seen, expected)

    def test_lock_excludes_writer_and_reader_until_release(self):
        with self.create():
            with self.assertRaises(s.StoreLocked):
                self.reopen()
            with self.assertRaises(s.StoreLocked):
                s.read_store(self.path)
        with s.read_store(self.path), s.read_store(self.path) as reader:
            with self.assertRaises(s.StorageError):
                reader.claim_job("forbidden")

    def test_short_writes_completed_before_ack(self):
        real_write = os.write
        with self.create() as store:
            store.claim_job("job")
            with mock.patch.object(s.os, "write", side_effect=lambda fd, raw: real_write(fd, raw[:7])):
                ref = store.store_blob(b"synthetic" * 10, "ws")
                store.append({"kind": "complete"})
            self.assertEqual(store.read_blob(ref), b"synthetic" * 10)

    def test_claim_fsync_failure_poisoned_but_complete_claim_cannot_retry(self):
        with self.create() as store:
            with mock.patch.object(s.os, "fsync", side_effect=OSError("private details")):
                with self.assertRaises(s.StorageError) as caught:
                    store.claim_job("consumed")
            self.assertNotIn("private", str(caught.exception))
            with self.assertRaises(s.StorageError):
                store.claim_job("another")
        with self.reopen() as store:
            with self.assertRaises(s.JobAlreadyClaimed):
                store.claim_job("consumed")
            store.claim_job("next")

    def test_partial_journal_tail_rejected_without_repair(self):
        real_write, calls = os.write, 0

        def partial(fd, raw):
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_write(fd, raw[:9])
            raise OSError("write failed")

        with self.create() as store:
            store.claim_job("job")
            with mock.patch.object(s.os, "write", side_effect=partial):
                with self.assertRaises(s.StorageError):
                    store.append({"kind": "partial"})
            with self.assertRaises(s.StorageError):
                store.append({"kind": "retry"})
        before = (self.path / "events.jsonl").read_bytes()
        with self.assertRaises(s.CorruptStore):
            self.reopen()
        self.assertEqual((self.path / "events.jsonl").read_bytes(), before)

    def test_partial_raw_blob_is_orphan_and_blocks_restart(self):
        real_write, calls = os.write, 0

        def partial(fd, raw):
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_write(fd, raw[:2])
            raise OSError("write failed")

        with self.create() as store:
            store.claim_job("job")
            with mock.patch.object(s.os, "write", side_effect=partial):
                with self.assertRaises(s.StorageError):
                    store.store_blob(b"fabricated raw", "ws")
            with self.assertRaises(s.StorageError):
                store.append({"kind": "retry"})
        orphan = list((self.path / "blobs").iterdir())
        self.assertEqual(len(orphan), 1)
        self.assertEqual(orphan[0].read_bytes(), b"fa")
        with self.assertRaises(s.CorruptStore):
            self.reopen()
        self.assertEqual(orphan[0].read_bytes(), b"fa")

    def test_blob_fsync_failure_retains_orphan_and_poison(self):
        with self.create() as store:
            store.claim_job("job")
            with mock.patch.object(s.os, "fsync", side_effect=OSError("failed")):
                with self.assertRaises(s.StorageError):
                    store.store_blob(b"raw", "rest")
            with self.assertRaises(s.StorageError):
                store.snapshot()
        with self.assertRaises(s.CorruptStore):
            self.reopen()

    def test_raw_reference_fsync_failure_still_leaves_valid_consumed_job(self):
        real_sync, calls = os.fsync, 0

        def fail_third(fd):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("reference sync failed")
            real_sync(fd)

        with self.create() as store:
            store.claim_job("job")
            with mock.patch.object(s.os, "fsync", side_effect=fail_third):
                with self.assertRaises(s.StorageError):
                    store.store_blob(b"raw", "rest")
        with self.reopen() as store:
            self.assertEqual(len(list(store.iter_events())), 2)
            with self.assertRaises(s.JobAlreadyClaimed):
                store.claim_job("job")

    def test_corrupt_blob_hash_is_rejected_on_open_and_replay(self):
        with self.create() as store:
            store.claim_job("job")
            ref = store.store_blob(b"aaa", "ws")
        path = self.path / "blobs" / ref["path"]
        path.chmod(0o600)
        path.write_bytes(b"bbb")
        with self.assertRaises(s.CorruptStore):
            self.reopen()
        with self.assertRaises(s.CorruptStore):
            s.read_store(self.path)

    def test_missing_raw_reference_is_rejected(self):
        with self.create() as store:
            store.claim_job("job")
            ref = store.store_blob(b"raw", "ws")
        (self.path / "blobs" / ref["path"]).unlink()
        with self.assertRaises(s.StorageError):
            self.reopen()

    def test_orphan_and_unexpected_top_level_file_rejected(self):
        with self.create():
            pass
        orphan = self.path / "blobs" / "unexpected.bin"
        orphan.write_bytes(b"raw")
        with self.assertRaises(s.CorruptStore):
            self.reopen()
        orphan.unlink()  # Test setup only; production storage has no repair API.
        (self.path / "unexpected").write_bytes(b"x")
        with self.assertRaises(s.CorruptStore):
            self.reopen()

    def test_symlink_ancestor_and_blob_rejected(self):
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(s.StorageError):
            s.EvidenceStore.create(alias / "bad", protocol_sha256=PROTOCOL,
                                  source_mode="synthetic", study_start_ms=START)
        with self.create() as store:
            store.claim_job("job")
            ref = store.store_blob(b"raw", "ws")
        path = self.path / "blobs" / ref["path"]
        other = self.root / "other"
        path.rename(other)
        path.symlink_to(other)
        with self.assertRaises(s.StorageError):
            self.reopen()

    def test_hardlink_to_journal_or_blob_rejected(self):
        with self.create() as store:
            store.claim_job("job")
            ref = store.store_blob(b"raw", "ws")
        link = self.root / "hard"
        os.link(self.path / "blobs" / ref["path"], link)
        with self.assertRaises(s.CorruptStore):
            self.reopen()
        link.unlink()
        os.link(self.path / "events.jsonl", link)
        with self.assertRaises(s.CorruptStore):
            self.reopen()

    def test_changed_directory_or_blob_poison_existing_writer(self):
        with self.create() as store:
            store.claim_job("job")
            ref = store.store_blob(b"raw", "ws")
            blob = self.path / "blobs" / ref["path"]
            replacement = self.root / "replacement"
            replacement.write_bytes(b"raw")
            replacement.replace(blob)
            with self.assertRaises(s.StorageError):
                store.append({"kind": "blocked"})
            with self.assertRaises(s.StorageError):
                store.claim_job("next")

    def test_metadata_raw_and_total_limits_fail_before_write_without_eviction(self):
        with mock.patch.object(s, "MAX_METADATA_BYTES", 2000), \
             mock.patch.object(s, "MAX_RAW_BYTES", 10), \
             mock.patch.object(s, "MAX_STUDY_BYTES", 5000):
            with self.create() as store:
                store.claim_job("job")
                ref = store.store_blob(b"0123456789", "ws")
                before = (self.path / "events.jsonl").read_bytes()
                with self.assertRaises(s.StorageLimitExceeded):
                    store.store_blob(b"x", "ws")
                with self.assertRaises(s.StorageLimitExceeded):
                    store.append({"big": "x" * 2000})
                self.assertEqual((self.path / "events.jsonl").read_bytes(), before)
                self.assertEqual(store.read_blob(ref), b"0123456789")
                store.claim_job("next")
                while True:
                    try:
                        store.claim_job(f"next{store.snapshot()['sequence']}")
                    except s.StorageLimitExceeded:
                        break
                self.assertLessEqual(store.snapshot()["study_bytes"], 5000)

    def test_legacy_full_job_with_final_blob_reopens_before_new_declared_policy(self):
        with self.create() as store:
            store.claim_job("day-000-execution")
            store.append({"padding": "x" * (s.MAX_METADATA_BYTES - 2048)})
            ref = store.store_blob(b"last frame before companion receipt failed", "websocket")
            with self.assertRaises(s.StorageLimitExceeded):
                store.append({"kind": "websocket_receipt", "padding": "x" * 2048})
        original = (self.path / "events.jsonl").read_bytes()
        original_header = original.splitlines()[0]
        with self.reopen() as store:
            with self.assertRaises(s.JobAlreadyClaimed):
                store.claim_job("day-000-execution", storage_policy=s.STORAGE_POLICY)
            store.claim_job("day-001-execution", storage_policy=s.STORAGE_POLICY)
            store.append({"padding": "x" * (s.MAX_METADATA_BYTES + 1)})
            store.begin_finalization()
            store.append({"kind": "job_finished"})
            self.assertEqual(store.read_blob(ref), b"last frame before companion receipt failed")
        amended = (self.path / "events.jsonl").read_bytes()
        self.assertTrue(amended.startswith(original))
        self.assertEqual(amended.splitlines()[0], original_header)
        with self.reopen() as store:
            state = store.snapshot()
            self.assertIsNone(state["storage_policies_by_job"]["day-000-execution"])
            self.assertEqual(state["storage_policies_by_job"]["day-001-execution"], s.STORAGE_POLICY)
            self.assertEqual(state["finalizing_jobs"], ["day-001-execution"])

    def test_reserved_metadata_is_available_only_after_durable_finalization(self):
        policy = {**s.STORAGE_POLICY, "metadata_bytes_per_job": 32_768,
                  "finalization_metadata_bytes": 8192, "terminal_metadata_bytes": 512}
        with mock.patch.object(s, "STORAGE_POLICY", policy), self.create() as store:
            store.claim_job("job", storage_policy=policy)
            store.append({"padding": "x" * 22_000})
            prefix = (self.path / "events.jsonl").read_bytes()
            with self.assertRaises(s.CollectionBudgetExceeded):
                store.append({"padding": "x" * 2048})
            self.assertEqual((self.path / "events.jsonl").read_bytes(), prefix)
            self.assertFalse(store._poisoned)
            store.begin_finalization()
            ref = store.store_blob(b"already dequeued", "interrupted-websocket")
            store.append({"kind": "failed_lifecycle", "padding": "x" * 2048})
            store.append({"kind": "job_finished"})
            self.assertEqual(store.read_blob(ref), b"already dequeued")
            self.assertEqual(store.snapshot()["finalizing_jobs"], ["job"])
            with self.assertRaises(s.StorageError):
                store.check_collection_budget()
            store.close()
            with self.reopen() as reopened:
                self.assertEqual(reopened.snapshot()["finalizing_jobs"], ["job"])

    def test_global_reserve_stops_collection_and_preserves_raw_plus_failure(self):
        policy = {**s.STORAGE_POLICY, "metadata_bytes_per_job": 64_000,
                  "finalization_metadata_bytes": 8192, "finalization_study_bytes": 16_384,
                  "terminal_metadata_bytes": 512}
        with mock.patch.object(s, "STORAGE_POLICY", policy), \
             mock.patch.object(s, "MAX_STUDY_BYTES", 48_000), self.create() as store:
            store.claim_job("job", storage_policy=policy)
            store.append({"padding": "x" * 29_000})
            with self.assertRaises(s.CollectionBudgetExceeded):
                store.store_blob(b"x" * 2048, "websocket")
            self.assertEqual(len(list((self.path / "blobs").iterdir())), 0)
            store.begin_finalization()
            store.store_blob(b"x" * 2048, "interrupted-websocket")
            store.append({"kind": "job_failed", "reason": "collection budget"})
            self.assertLessEqual(store.snapshot()["study_bytes"], 48_000)

    def test_unexpected_large_final_report_leaves_terminal_failure_capacity(self):
        policy = {**s.STORAGE_POLICY, "metadata_bytes_per_job": 32_768,
                  "finalization_metadata_bytes": 8192, "terminal_metadata_bytes": 2048}
        with mock.patch.object(s, "STORAGE_POLICY", policy), self.create() as store:
            store.claim_job("job", storage_policy=policy)
            store.append({"padding": "x" * 22_000})
            store.begin_finalization()
            store.append({"kind": "lifecycle_report", "padding": "x" * 6000})
            with self.assertRaises(s.StorageLimitExceeded):
                store.append({"kind": "execution_report", "padding": "x" * 1800})
            store.append({"kind": "job_failed", "reason": "summary exceeds reserved budget"})
            self.assertEqual(list(store.iter_events())[-1]["payload"]["kind"], "job_failed")

    def test_unknown_claim_policy_rejected_without_writes(self):
        with self.create() as store:
            original = (self.path / "events.jsonl").read_bytes()
            with self.assertRaises(s.CorruptStore):
                store.claim_job("job", storage_policy={**s.STORAGE_POLICY, "metadata_bytes_per_job": 65 * 1024**2})
            self.assertEqual((self.path / "events.jsonl").read_bytes(), original)
            self.assertFalse(store.claimed_jobs)

    def test_whole_chain_corruption_and_duplicate_json_keys_rejected(self):
        with self.create() as store:
            store.claim_job("job")
            store.append({"kind": "event"})
        path = self.path / "events.jsonl"
        raw = path.read_bytes()
        for changed in (raw.replace(b'"kind":"event"', b'"kind":"other"'),
                        raw + b'{"duplicate":1,"duplicate":2}\n', raw + b'{"bad":NaN}\n'):
            path.write_bytes(changed)
            with self.assertRaises(s.CorruptStore):
                self.reopen()

    def test_invalid_event_values_do_not_poison_unchanged_store(self):
        with self.create() as store:
            store.claim_job("job")
            for event in ([], {"v": float("nan")}, {"v": object()}, {1: "wrong key"}):
                with self.assertRaises(s.StorageError):
                    store.append(event)
            store.append({"kind": "valid"})

    def test_writing_during_replay_is_rejected_and_stream_remains_complete(self):
        with self.create() as store:
            store.claim_job("job")
            store.append({"one": 1})
            stream = store.iter_events()
            self.assertEqual(next(stream)["record_type"], "claim_job")
            with self.assertRaises(s.StorageError):
                store.append({"forbidden": 1})
            self.assertEqual([row["payload"] for row in stream], [{"one": 1}])
            store.append({"two": 2})

    def test_clock_failure_after_fsync_poison_preserves_committed_claim(self):
        with self.create() as store:
            good = self.clock()
            with mock.patch.object(store, "_clock", side_effect=[good, {"wall_ns": 1, "monotonic_ns": 0}]):
                with self.assertRaises(s.StorageError):
                    store.claim_job("consumed")
            with self.assertRaises(s.StorageError):
                store.claim_job("next")
        with self.reopen() as store:
            self.assertIn("consumed", store.claimed_jobs)

    def test_interrupt_after_commit_before_claim_activation_poisoned(self):
        with self.create() as store:
            original = store._commit

            def interrupted(*args, **kwargs):
                original(*args, **kwargs)
                raise KeyboardInterrupt("after durable claim before assignment")

            with mock.patch.object(store, "_commit", side_effect=interrupted):
                with self.assertRaises(KeyboardInterrupt):
                    store.claim_job("consumed")
            with self.assertRaises(s.StorageError):
                store.append({"must": "not append"})
        with self.reopen() as store:
            with self.assertRaises(s.JobAlreadyClaimed):
                store.claim_job("consumed")

    def test_nested_replay_cannot_reenable_writing_in_outer_stream(self):
        with self.create() as store:
            store.claim_job("job")
            store.append({"kind": "event"})
            stream = store.iter_events()
            next(stream)
            with self.assertRaises(s.StorageError):
                next(store.iter_events())
            with self.assertRaises(s.StorageError):
                store.append({"must": "not append"})
            self.assertEqual(len(list(stream)), 1)

    def test_deleted_journal_path_fails_as_storage_error_and_poison(self):
        with self.create() as store:
            store.claim_job("job")
            (self.path / "events.jsonl").rename(self.root / "moved")
            with self.assertRaises(s.StorageError):
                store.snapshot()
            with self.assertRaises(s.StorageError):
                store.claim_job("next")

    def test_ordinary_writes_do_not_rescan_historical_blob_inventory(self):
        with self.create() as store:
            store.claim_job("job")
            for _ in range(20):
                store.store_blob(b"fabricated", "ws")
            with mock.patch.object(store, "_inventory", wraps=store._inventory) as inventory:
                store.append({"kind": "event"})
                store.store_blob(b"next", "ws")
                inventory.assert_not_called()
                store.snapshot()
                inventory.assert_called_once()

    def test_historical_inplace_mutation_detected_on_read_or_full_validation(self):
        for validation in ("read", "snapshot", "replay"):
            with self.subTest(validation=validation):
                self.path = self.root / validation
                with self.create() as store:
                    store.claim_job("job")
                    ref = store.store_blob(b"aaa", "ws")
                    path = self.path / "blobs" / ref["path"]
                    path.chmod(0o600)
                    path.write_bytes(b"bbb")
                    # The amended contract defers unrelated historical content
                    # validation; ordinary appends do not claim a full re-audit.
                    store.append({"kind": "unrelated_event"})
                    with self.assertRaises(s.CorruptStore):
                        if validation == "read":
                            store.read_blob(ref)
                        elif validation == "snapshot":
                            store.snapshot()
                        else:
                            list(store.iter_events())
                    with self.assertRaises(s.StorageError):
                        store.append({"kind": "poisoned"})


if __name__ == "__main__":
    unittest.main()
