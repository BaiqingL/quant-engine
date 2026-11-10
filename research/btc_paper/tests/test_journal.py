import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from research.btc_paper import journal as storage
from research.btc_paper.journal import (
    CorruptJournal, Journal, JournalError, JournalLimitExceeded, JournalLocked,
    read_journal,
)


PROTOCOL = "a" * 64
START = 1_794_355_200_000  # 2026-11-11 UTC midnight


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode()


def sealed(value):
    return {**value, "sha256": hashlib.sha256(canonical(value)).hexdigest()}


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.path = self.directory / "events.jsonl"

    def create(self, **kwargs):
        return Journal.create(self.path, protocol_sha256=PROTOCOL,
                              source_mode="synthetic", study_start_ms=START, **kwargs)

    def reopen(self):
        return Journal.open(self.path, protocol_sha256=PROTOCOL, source_mode="synthetic")

    def test_create_append_reopen_and_independent_hash_chain(self):
        with self.create() as journal:
            header = journal.snapshot()["header"]
            self.assertEqual(header["study_start_ms"], START)
            first = journal.append({"event_id": "one", "kind": "tick"})
        with self.reopen() as journal:
            second = journal.append({"event_id": "two", "kind": "tick"})
            self.assertEqual(second["sequence"], 2)
            self.assertEqual(second["prev_sha256"], first["sha256"])
        rows = [json.loads(line) for line in self.path.read_bytes().splitlines()]
        previous = None
        for index, row in enumerate(rows):
            expected = hashlib.sha256(canonical({k: v for k, v in row.items()
                                                 if k != "sha256"})).hexdigest()
            self.assertEqual(row["sha256"], expected)
            if index:
                self.assertEqual(row["sequence"], index)
                self.assertEqual(row["prev_sha256"], previous)
            previous = row["sha256"]
        self.assertEqual(read_journal(self.path), {"header": rows[0], "records": rows[1:]})

    def test_storage_clock_is_separate_from_caller_assertions_and_copies(self):
        with self.create() as journal:
            payload = {"observed_at_ms": 1, "appended_ns": 2, "nested": {"v": 3}}
            with mock.patch.object(storage.time, "time_ns", return_value=500), \
                    mock.patch.object(storage.time, "monotonic_ns", return_value=600):
                result = journal.append(payload)
            self.assertEqual(result["appended_ns"], 500)
            self.assertEqual(result["appended_monotonic_ns"], 600)
            self.assertEqual(result["payload"]["appended_ns"], 2)
            payload["nested"]["v"] = 10
            result["payload"]["nested"]["v"] = 20
            self.assertEqual(journal.snapshot()["records"][0]["payload"]["nested"]["v"], 3)

    def test_creation_is_exclusive_and_header_binding_is_immutable(self):
        with self.create():
            with self.assertRaises(JournalError):
                self.create()
        before = self.path.read_bytes()
        for protocol, mode in (("b" * 64, "synthetic"), (PROTOCOL, "unverified_external")):
            with self.assertRaises(JournalError):
                Journal.open(self.path, protocol_sha256=protocol, source_mode=mode)
            self.assertEqual(self.path.read_bytes(), before)
        with self.reopen():
            pass

    def test_invalid_creation_binding_does_not_create_file(self):
        cases = [("not-a-hash", "synthetic", START),
                 (PROTOCOL, "verified_live", START),
                 (PROTOCOL, "synthetic", START + 1),
                 (PROTOCOL, "synthetic", True),
                 (PROTOCOL, "synthetic", -86_400_000)]
        for protocol, mode, start in cases:
            with self.subTest(protocol=protocol, mode=mode, start=start):
                with self.assertRaises(JournalError):
                    Journal.create(self.path, protocol_sha256=protocol, source_mode=mode,
                                   study_start_ms=start)
                self.assertFalse(self.path.exists())

    def test_lock_excludes_other_writer_and_report_until_close(self):
        with self.create():
            with self.assertRaises(JournalLocked):
                self.reopen()
            with self.assertRaises(JournalLocked):
                read_journal(self.path)
        with self.reopen():
            pass
        self.assertEqual(read_journal(self.path)["records"], [])

    def test_fsync_file_and_parent_for_creation_then_file_before_ack(self):
        real_sync = os.fsync
        synced = []

        def sync(fd):
            synced.append(os.fstat(fd).st_ino)
            real_sync(fd)

        with mock.patch.object(storage.os, "fsync", side_effect=sync):
            with self.create() as journal:
                self.assertEqual(synced, [self.path.stat().st_ino, self.directory.stat().st_ino])
                synced.clear()
                result = journal.append({"kind": "tick"})
                self.assertEqual(synced, [self.path.stat().st_ino])
                self.assertEqual(result["sequence"], 1)

    def test_fsync_failure_gives_no_ack_and_poisoned_writer(self):
        with self.create() as journal:
            with mock.patch.object(storage.os, "fsync", side_effect=OSError("sensitive")):
                with self.assertRaises(JournalError) as caught:
                    journal.append({"secret": "private"})
            self.assertNotIn("sensitive", str(caught.exception))
            self.assertNotIn("private", str(caught.exception))
            with self.assertRaises(JournalError):
                journal.append({"must": "not write"})
            with self.assertRaises(JournalError):
                journal.snapshot()
        # A complete but unacknowledged write may exist; explicit replay sees it.
        self.assertEqual(len(read_journal(self.path)["records"]), 1)

    def test_short_writes_are_completed_before_ack(self):
        real_write = os.write
        with self.create() as journal:
            with mock.patch.object(storage.os, "write",
                                   side_effect=lambda fd, raw: real_write(fd, raw[:7])):
                journal.append({"kind": "tick"})
        self.assertEqual(len(read_journal(self.path)["records"]), 1)

    def test_partial_write_poison_and_tail_is_never_repaired(self):
        real_write = os.write
        calls = 0

        def partial_then_fail(fd, raw):
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_write(fd, raw[:9])
            raise OSError("failed")

        with self.create() as journal:
            with mock.patch.object(storage.os, "write",
                                   side_effect=partial_then_fail):
                with self.assertRaises(JournalError):
                    journal.append({"kind": "tick"})
            with self.assertRaises(JournalError):
                journal.append({"kind": "tick"})
        before = self.path.read_bytes()
        with self.assertRaises(CorruptJournal):
            self.reopen()
        with self.assertRaises(CorruptJournal):
            read_journal(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_corrupt_or_truncated_complete_tail_rejected_without_mutation(self):
        with self.create() as journal:
            journal.append({"kind": "tick"})
        valid = self.path.read_bytes()
        for tail in (b'{"tail":1}', b'{"a":1,"a":2}\n', b'{"x":NaN}\n',
                     b'{"x":1e999}\n', b'\xff\n', b'\n'):
            with self.subTest(tail=tail):
                self.path.write_bytes(valid + tail)
                with self.assertRaises(JournalError):
                    self.reopen()
                self.assertEqual(self.path.read_bytes(), valid + tail)

    def test_hash_sequence_previous_and_envelope_shape_are_checked(self):
        with self.create() as journal:
            journal.append({"kind": "tick"})
        header, event = [json.loads(line) for line in self.path.read_bytes().splitlines()]
        changes = [{"sequence": 2}, {"sequence": True}, {"prev_sha256": "0" * 64},
                   {"appended_ns": -1}, {"payload": []}, {"unexpected": 1}]
        for change in changes:
            changed = {k: v for k, v in event.items() if k != "sha256"}
            changed.update(change)
            self.path.write_bytes(canonical(header) + b"\n" + canonical(sealed(changed)) + b"\n")
            with self.assertRaises(CorruptJournal):
                read_journal(self.path)
        event["payload"]["kind"] = "changed"
        self.path.write_bytes(canonical(header) + b"\n" + canonical(event) + b"\n")
        with self.assertRaises(CorruptJournal):
            self.reopen()

    def test_noncanonical_json_and_resealed_invalid_header_rejected(self):
        with self.create():
            pass
        header = json.loads(self.path.read_bytes())
        self.path.write_text(json.dumps(header) + "\n")
        with self.assertRaises(CorruptJournal):
            read_journal(self.path)
        for change in ({"source_mode": "live"}, {"study_start_ms": START + 1},
                       {"schema": "other"}, {"extra": 1}):
            fields = {k: v for k, v in header.items() if k != "sha256"}
            fields.update(change)
            self.path.write_bytes(canonical(sealed(fields)) + b"\n")
            with self.assertRaises(CorruptJournal):
                read_journal(self.path)

    def test_invalid_payloads_are_rejected_without_poison_or_mutation(self):
        nested = None
        for _ in range(storage.MAX_JSON_DEPTH + 1):
            nested = [nested]
        with self.create() as journal:
            before = self.path.read_bytes()
            for payload in ([], {1: "non-string key"}, {"v": float("nan")},
                            {"v": float("inf")}, {"v": object()}, {"v": (1, 2)},
                            {"v": "\ud800"}, {"v": nested}):
                with self.assertRaises(JournalError):
                    journal.append(payload)
                self.assertEqual(self.path.read_bytes(), before)
            journal.append({"valid": True})

    def test_explicit_byte_and_event_exhaustion(self):
        with self.create() as journal:
            before = self.path.read_bytes()
            for constant, value in (("MAX_LINE_BYTES", 1),
                                    ("MAX_FILE_BYTES", len(before)), ("MAX_EVENTS", 0)):
                with mock.patch.object(storage, constant, value):
                    with self.assertRaises(JournalLimitExceeded):
                        journal.append({"kind": "tick"})
                self.assertEqual(self.path.read_bytes(), before)
            journal.append({"valid": True})
        for constant, value in (("MAX_LINE_BYTES", 1), ("MAX_FILE_BYTES", 1),
                                ("MAX_EVENTS", 0)):
            with mock.patch.object(storage, constant, value):
                with self.assertRaises(JournalLimitExceeded):
                    read_journal(self.path)

    def test_file_symlink_hardlink_and_symlink_parent_rejected(self):
        with self.create():
            pass
        alias = self.directory / "alias"
        alias.symlink_to(self.path)
        with self.assertRaises(JournalError):
            read_journal(alias)
        alias.unlink()
        os.link(self.path, alias)
        with self.assertRaises(JournalError):
            self.reopen()
        alias.unlink()
        parent_alias = self.directory / "directory-alias"
        parent_alias.symlink_to(self.directory, target_is_directory=True)
        with self.assertRaises(JournalError):
            read_journal(parent_alias / self.path.name)

    def test_stream_growth_cannot_bypass_total_read_bound(self):
        with self.create() as journal:
            journal.append({"kind": "tick"})
        header_bytes = len(self.path.read_bytes().splitlines(keepends=True)[0])
        inode = self.path.stat().st_ino
        real_fstat = os.fstat

        def stale_initial_size(fd):
            info = real_fstat(fd)
            if info.st_ino != inode:
                return info
            # Model a file growing after the initial size observation: the
            # stream has an extra valid row, but initial fstat reports header.
            fields = {name: getattr(info, name) for name in (
                "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns",
                "st_nlink", "st_mode")}
            fields["st_size"] = header_bytes
            return SimpleNamespace(**fields)

        with mock.patch.object(storage, "MAX_FILE_BYTES", header_bytes), \
                mock.patch.object(storage.os, "fstat", side_effect=stale_initial_size):
            with self.assertRaisesRegex(JournalLimitExceeded, "during read"):
                read_journal(self.path)

    def test_changed_inode_and_changed_same_inode_detected(self):
        with self.create() as journal:
            moved = self.directory / "moved"
            self.path.rename(moved)
            self.path.write_bytes(moved.read_bytes())
            before = self.path.read_bytes()
            with self.assertRaises(JournalError):
                journal.append({"kind": "tick"})
            self.assertEqual(self.path.read_bytes(), before)
        self.path.unlink()
        with self.create() as journal:
            with self.path.open("r+b") as handle:
                handle.write(b"!")
                handle.flush()
            with self.assertRaises(JournalError):
                journal.append({"kind": "tick"})

    def test_changed_parent_detected_before_append(self):
        parent = self.directory / "child"
        parent.mkdir()
        self.path = parent / "events.jsonl"
        with self.create() as journal:
            parent.rename(self.directory / "old-child")
            parent.mkdir()
            with self.assertRaises(JournalError):
                journal.append({"kind": "tick"})
            self.assertFalse(self.path.exists())

    def test_empty_missing_and_nonregular_files_are_rejected(self):
        with self.assertRaises(JournalError):
            read_journal(self.path)
        self.path.touch()
        with self.assertRaises(CorruptJournal):
            self.reopen()
        self.path.unlink()
        os.mkfifo(self.path)
        with self.assertRaises(JournalError):
            read_journal(self.path)

    def test_forked_writer_and_closed_writer_cannot_append(self):
        with self.create() as journal:
            with mock.patch.object(storage.os, "getpid", return_value=journal._pid + 1):
                with self.assertRaises(JournalError):
                    journal.append({"kind": "tick"})
        with self.assertRaises(JournalError):
            journal.append({"kind": "tick"})


if __name__ == "__main__":
    unittest.main()
