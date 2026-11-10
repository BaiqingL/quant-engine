import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from research.whale_flow.storage import (
    AlreadyRunning, CorruptJournal, DiskLimitExceeded, Journal, StorageError,
)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.now = datetime(2026, 11, 10, 0, 1, tzinfo=timezone.utc)

    def journal(self, **kwargs):
        return Journal(self.path, clock=lambda: self.now, **kwargs)

    def test_append_duplicate_and_restart(self):
        with self.journal() as journal:
            self.assertTrue(journal.append({"id": "signature:0", "amount": 42}))
            self.assertFalse(journal.append({"id": "signature:0", "amount": 42}))
            journal.checkpoint({"cursor": "signature"})
        with self.journal() as journal:
            self.assertFalse(journal.append({"id": "signature:0"}))
            self.assertEqual(journal.load_checkpoint(), {"cursor": "signature"})
        rows = (self.path / "whale-events-2026-11-10.jsonl").read_text().splitlines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0])["schema_version"], 1)
        self.assertEqual(json.loads(rows[0])["written_at"], "2026-11-10T00:01:00.000000Z")

    def test_process_lock_and_release(self):
        with self.journal():
            with self.assertRaises(AlreadyRunning):
                self.journal()
        with self.journal() as journal:
            self.assertTrue(journal.append({"id": "after-release"}))

    def test_utc_partition_and_retention_only_owned_files(self):
        unrelated = self.path / "customer-data-2026-01-01.jsonl"
        unrelated.write_text("keep me")
        with self.journal() as journal:
            journal.append({"id": "old"})
            self.now += timedelta(days=6)
            journal.append({"id": "recent"})
            self.assertTrue((self.path / "whale-events-2026-11-10.jsonl").exists())
            self.now += timedelta(days=1)
            journal.prune()
            self.assertFalse((self.path / "whale-events-2026-11-10.jsonl").exists())
            self.assertTrue((self.path / "whale-events-2026-11-16.jsonl").exists())
        self.assertEqual(unrelated.read_text(), "keep me")

    def test_naive_clock_rejected_and_lock_released(self):
        with self.assertRaises(ValueError):
            Journal(self.path, clock=lambda: datetime(2026, 11, 10))
        with self.journal():
            pass

    def test_non_finite_json_and_sensitive_errors(self):
        with self.journal() as journal:
            for value in (float("nan"), float("inf"), {"secret": object()}):
                with self.assertRaises(StorageError) as caught:
                    journal.append({"id": "private-api-key", "value": value})
                self.assertNotIn("private-api-key", str(caught.exception))
            with self.assertRaises(StorageError):
                journal.checkpoint({"cursor": float("nan")})
        self.assertEqual(list(self.path.glob("whale-events-*.jsonl")), [])

    def test_truncated_tail_is_removed_before_retry(self):
        with self.journal() as journal:
            journal.append({"id": "complete"})
        path = self.path / "whale-events-2026-11-10.jsonl"
        with path.open("ab") as handle:
            handle.write(b'{"id":"partial"')
        with self.journal() as journal:
            self.assertFalse(journal.append({"id": "complete"}))
            self.assertTrue(journal.append({"id": "partial"}))
        self.assertEqual([json.loads(line)["id"] for line in path.read_text().splitlines()],
                         ["complete", "partial"])

    def test_malformed_complete_record_fails_closed(self):
        path = self.path / "whale-events-2026-11-10.jsonl"
        path.write_bytes(b'{"id":"bad",}\n')
        before = path.read_bytes()
        with self.assertRaises(CorruptJournal):
            self.journal()
        self.assertEqual(path.read_bytes(), before)

    def test_disk_limit_preserves_existing_events(self):
        with self.journal() as journal:
            journal.append({"id": "kept"})
        event_file = self.path / "whale-events-2026-11-10.jsonl"
        before = event_file.read_bytes()
        with self.journal(max_bytes=len(before) + 8) as journal:
            with self.assertRaises(DiskLimitExceeded):
                journal.append({"id": "over-limit"})
            self.assertFalse(journal.append({"id": "kept"}))
        self.assertEqual(event_file.read_bytes(), before)

    def test_failed_fsync_requires_restart_and_retry_deduplicates(self):
        with self.journal() as journal:
            with mock.patch("research.whale_flow.storage.os.fsync", side_effect=OSError("secret")):
                with self.assertRaises(StorageError) as caught:
                    journal.append({"id": "ambiguous-commit"})
            self.assertNotIn("secret", str(caught.exception))
            with self.assertRaises(StorageError):
                journal.append({"id": "must-not-write"})
        with self.journal() as journal:
            self.assertFalse(journal.append({"id": "ambiguous-commit"}))

    def test_checkpoint_rename_failure_preserves_old_checkpoint(self):
        with self.journal() as journal:
            journal.checkpoint({"cursor": "old"})
            with mock.patch("research.whale_flow.storage.os.replace", side_effect=OSError("secret")):
                with self.assertRaises(StorageError):
                    journal.checkpoint({"cursor": "new"})
        with self.journal() as journal:
            self.assertEqual(journal.load_checkpoint(), {"cursor": "old"})
            self.assertFalse((self.path / ".whale-checkpoint.tmp").exists())

    def test_panel_checkpoint_is_independent_of_default_checkpoint(self):
        with self.journal() as journal:
            self.assertIsNone(journal.load_checkpoint(namespace="policy-panel"))
            journal.checkpoint({"cursor": "main-old"})
            journal.checkpoint({"cursor": "panel", "pending": [1]}, namespace="policy-panel")
            journal.checkpoint({"cursor": "main-new"})
            self.assertEqual(journal.load_checkpoint(namespace="whale"), {"cursor": "main-new"})
            self.assertEqual(journal.load_checkpoint(namespace="policy-panel"), {"cursor": "panel", "pending": [1]})
        with self.journal() as journal:
            self.assertEqual(journal.load_checkpoint(), {"cursor": "main-new"})
            self.assertEqual(journal.load_checkpoint(namespace="policy-panel"), {"cursor": "panel", "pending": [1]})
        self.assertTrue((self.path / "whale-checkpoint.json").is_file())
        self.assertTrue((self.path / "policy-panel-checkpoint.json").is_file())

    def test_panel_rename_failure_preserves_both_checkpoints_and_cleans_both_temps(self):
        with self.journal() as journal:
            journal.checkpoint({"cursor": "main"})
            journal.checkpoint({"cursor": "panel-old"}, namespace="policy-panel")
            with mock.patch("research.whale_flow.storage.os.replace", side_effect=OSError("secret")):
                with self.assertRaises(StorageError):
                    journal.checkpoint({"cursor": "panel-new"}, namespace="policy-panel")
            with self.assertRaises(StorageError):
                journal.checkpoint({"cursor": "must-not-write"})
        (self.path / ".whale-checkpoint.tmp").write_text("interrupted old collector")
        self.assertTrue((self.path / ".policy-panel-checkpoint.tmp").exists())
        with self.journal() as journal:
            self.assertEqual(journal.load_checkpoint(), {"cursor": "main"})
            self.assertEqual(journal.load_checkpoint(namespace="policy-panel"), {"cursor": "panel-old"})
            self.assertFalse((self.path / ".whale-checkpoint.tmp").exists())
            self.assertFalse((self.path / ".policy-panel-checkpoint.tmp").exists())

    def test_panel_checkpoint_and_temporary_publication_count_toward_shared_limit(self):
        with self.journal() as journal:
            journal.checkpoint({"cursor": "main"})
            journal.checkpoint({"cursor": "panel"}, namespace="policy-panel")
        main = self.path / "whale-checkpoint.json"
        panel = self.path / "policy-panel-checkpoint.json"
        before = panel.read_bytes()
        owned = main.stat().st_size + panel.stat().st_size
        with self.assertRaises(DiskLimitExceeded):
            self.journal(max_bytes=owned - 1)
        # The final file would fit, but the old file and its replacement temp
        # coexist until rename, so their peak combined size must fit too.
        with self.journal(max_bytes=owned + len(before) - 1) as journal:
            with self.assertRaises(DiskLimitExceeded):
                journal.checkpoint({"cursor": "panel"}, namespace="policy-panel")
            self.assertEqual(journal.load_checkpoint(namespace="policy-panel"), {"cursor": "panel"})
        self.assertEqual(panel.read_bytes(), before)
        self.assertFalse((self.path / ".policy-panel-checkpoint.tmp").exists())

    def test_checkpoint_namespaces_are_allowlisted_without_echoing_untrusted_names(self):
        with self.journal() as journal:
            for namespace in ("../private-secret", "", None, ["policy-panel"]):
                for operation in (lambda: journal.checkpoint({"cursor": "x"}, namespace=namespace),
                                  lambda: journal.load_checkpoint(namespace=namespace)):
                    with self.subTest(namespace=namespace):
                        with self.assertRaises(StorageError) as caught:
                            operation()
                        self.assertNotIn("private-secret", str(caught.exception))
            journal.checkpoint({"cursor": "default-still-usable"})
            self.assertEqual(journal.load_checkpoint(), {"cursor": "default-still-usable"})
        self.assertFalse((self.path / "policy-panel-checkpoint.json").exists())

    def test_panel_owned_symlinks_are_rejected_without_touching_target(self):
        external = self.path / "outside-data"
        external.write_text("must survive")
        for name in ("policy-panel-checkpoint.json", ".policy-panel-checkpoint.tmp"):
            link = self.path / name
            link.symlink_to(external)
            with self.assertRaises(StorageError):
                self.journal()
            self.assertEqual(external.read_text(), "must survive")
            link.unlink()

    def test_invalid_panel_checkpoint_does_not_replace_valid_main_state(self):
        with self.journal() as journal:
            journal.checkpoint({"cursor": "main"})
        (self.path / "policy-panel-checkpoint.json").write_text(
            '{"schema_version":1,"payload":{"bad":1e999}}')
        with self.journal() as journal:
            self.assertEqual(journal.load_checkpoint(), {"cursor": "main"})
            with self.assertRaises(CorruptJournal):
                journal.load_checkpoint(namespace="policy-panel")

    def test_daily_retention_preserves_panel_anchor(self):
        with self.journal() as journal:
            journal.append({"id": "old-input"})
            journal.checkpoint({"cursor": "old-input", "state": "durable"}, namespace="policy-panel")
            self.now += timedelta(days=8)
            journal.prune()
            self.assertIsNone(journal.get("old-input"))
            self.assertEqual(journal.load_checkpoint(namespace="policy-panel"),
                             {"cursor": "old-input", "state": "durable"})

    def test_checkpoint_syncs_before_and_after_rename(self):
        with self.journal() as journal:
            events = []
            import research.whale_flow.storage as storage
            real_fsync, real_replace = storage.os.fsync, storage.os.replace

            def fsync(fd):
                events.append("fsync")
                return real_fsync(fd)

            def replace(source, destination):
                events.append("rename")
                return real_replace(source, destination)

            for namespace in ("whale", "policy-panel"):
                with self.subTest(namespace=namespace):
                    events.clear()
                    with mock.patch.object(storage.os, "fsync", side_effect=fsync), \
                            mock.patch.object(storage.os, "replace", side_effect=replace):
                        journal.checkpoint({"cursor": "safe"}, namespace=namespace)
                    self.assertEqual(events, ["fsync", "rename", "fsync"])

    def test_owned_symlink_is_rejected_without_touching_target(self):
        external = self.path / "outside-data"
        external.write_text("must survive")
        (self.path / "whale-events-2026-11-01.jsonl").symlink_to(external)
        with self.assertRaises(StorageError):
            self.journal()
        self.assertEqual(external.read_text(), "must survive")

    def test_replay_after_checkpoint_and_lookup(self):
        with self.journal() as journal:
            journal.append({"id": "one", "kind": "observation"})
            journal.checkpoint({"last_id": "one"})
            self.now += timedelta(days=1)
            journal.append({"id": "two", "kind": "observation"})
        with self.journal() as journal:
            cursor = journal.load_checkpoint()["last_id"]
            self.assertEqual([record["id"] for record in journal.iter_records(after_id=cursor)], ["two"])
            self.assertEqual(journal.get("one")["kind"], "observation")
            self.assertIsNone(journal.get("unknown"))
            with self.assertRaises(StorageError):
                list(journal.iter_records(after_id="missing-cursor"))

    def test_replay_has_fixed_end_even_if_consumer_appends(self):
        with self.journal() as journal:
            journal.append({"id": "one"})
            records = journal.iter_records()
            self.assertEqual(next(records)["id"], "one")
            journal.append({"id": "two"})
            self.assertEqual(list(records), [])
            self.assertEqual([record["id"] for record in journal.iter_records()], ["one", "two"])

    def test_complete_nonfinite_record_fails_closed(self):
        path = self.path / "whale-events-2026-11-10.jsonl"
        path.write_bytes(b'{"schema_version":1,"id":"bad","amount":1e999}\n')
        with self.assertRaises(CorruptJournal):
            self.journal()

    def test_partial_write_failure_recovers_uncommitted_tail(self):
        import research.whale_flow.storage as storage
        real_write = storage.os.write
        calls = 0

        def partial_then_fail(fd, data):
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_write(fd, data[:5])
            raise OSError("interrupted write")

        with self.journal() as journal:
            journal.append({"id": "prior"})
            with mock.patch.object(storage.os, "write", side_effect=partial_then_fail):
                with self.assertRaises(StorageError):
                    journal.append({"id": "retry"})
        with self.journal() as journal:
            self.assertTrue(journal.append({"id": "retry"}))
            self.assertEqual([record["id"] for record in journal.iter_records()], ["prior", "retry"])

    def test_checkpoint_directory_fsync_failure_keeps_complete_new_state(self):
        for namespace in ("whale", "policy-panel"):
            with self.subTest(namespace=namespace):
                with self.journal() as journal:
                    journal.checkpoint({"cursor": "old"}, namespace=namespace)
                    with mock.patch.object(journal, "_sync_directory", side_effect=OSError("failure")):
                        with self.assertRaises(StorageError):
                            journal.checkpoint({"cursor": "new"}, namespace=namespace)
                    with self.assertRaises(StorageError):
                        journal.append({"id": "blocked"})
                with self.journal() as journal:
                    self.assertEqual(journal.load_checkpoint(namespace=namespace), {"cursor": "new"})

    def test_new_directory_chain_can_be_reopened(self):
        nested = self.path / "new" / "nested"
        with Journal(nested, clock=lambda: self.now) as journal:
            journal.append({"id": "durable"})
        with Journal(nested, clock=lambda: self.now) as journal:
            self.assertFalse(journal.append({"id": "durable"}))


if __name__ == "__main__":
    unittest.main()
