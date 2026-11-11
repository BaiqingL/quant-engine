"""Immutable, bounded Kraken evidence directory; no network or trading APIs.

All acknowledgments follow fsync. Failed writes poison the writer; intact-only
reopen verifies the entire chain and every raw blob. A durable job claim is never
resumed or retried, including after a crash. Local storage clocks do not attest
source arrival. Hashes detect inconsistency, not a rewrite by the filesystem owner.
Ordinary writes check directory/journal anchors and the current blob. Unrelated
historical in-place changes are detected on blob read or full validation, not on
each append. Open, snapshot and replay always validate all retained raw hashes.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat
import threading
import time

# These frozen helpers are format-neutral. The BTC Journal and its schema are
# deliberately not used: this module defines and checks a separate Kraken format.
from research.btc_paper.journal import (
    _decode as _json_decode, _directory, _encode, _identity, _seal, _stamp, _write_all,
)


SCHEMA = "kraken-paper-evidence-v1"
MARKET = "Kraken BTC/USD spot"
MAX_STUDY_BYTES = 4 * 1024**3
MAX_METADATA_BYTES = 8 * 1024**2
MAX_RAW_BYTES = 16 * 1024**2
AMENDED_METADATA_BYTES = 64 * 1024**2
FINALIZATION_METADATA_BYTES = 1024**2
FINALIZATION_STUDY_BYTES = FINALIZATION_METADATA_BYTES + 2 * 1024**2
TERMINAL_METADATA_BYTES = 16 * 1024
MAX_TERMINAL_EVENT_BYTES = 8192
COLLECTION_CHECK_BYTES = 64 * 1024
STORAGE_POLICY = {"schema": "kraken-paper-storage-capacity-v1",
                  "metadata_bytes_per_job": AMENDED_METADATA_BYTES,
                  "finalization_metadata_bytes": FINALIZATION_METADATA_BYTES,
                  "finalization_study_bytes": FINALIZATION_STUDY_BYTES,
                  "terminal_metadata_bytes": TERMINAL_METADATA_BYTES}
MAX_CLOCK = 2**63 - 1
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_HEADER_KEYS = {"schema", "protocol_sha256", "source_mode", "study_start_ms",
                "market", "clock_source", "created_at", "limits", "sha256"}
_EVENT_KEYS = {"sequence", "prev_sha256", "sha256", "record_type", "job_id",
               "appended_ns", "appended_monotonic_ns", "payload"}
_BLOB_KEYS = {"path", "sha256", "bytes", "kind", "stored_at"}


class StorageError(RuntimeError):
    """Safe-to-log storage failure, without payload or OS exception details."""


class CorruptStore(StorageError):
    pass


class StoreLocked(StorageError):
    pass


class StorageLimitExceeded(StorageError):
    pass


class CollectionBudgetExceeded(StorageLimitExceeded):
    """Collection stopped before consuming the finalization allowance."""


class JobAlreadyClaimed(StorageError):
    pass


def system_clock():
    return {"wall_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns()}


def _clock_valid(value):
    return (type(value) is dict and set(value) == {"wall_ns", "monotonic_ns"}
            and all(type(v) is int and 0 <= v <= MAX_CLOCK for v in value.values()))


def _limits():
    return {"study_bytes": MAX_STUDY_BYTES, "metadata_bytes_per_job": MAX_METADATA_BYTES,
            "raw_bytes_per_job": MAX_RAW_BYTES}


def _claim_policy(payload, job):
    if payload == {"job_id": job}:
        return None
    if payload == {"job_id": job, "storage_policy": STORAGE_POLICY}:
        return dict(STORAGE_POLICY)
    raise CorruptStore("malformed job claim or storage policy")


def _terminal_event(record_type, payload):
    return (record_type == "event" and payload.get("kind") in ("job_failed", "job_finished", "job_missed")
            and len(_encode(payload)) <= MAX_TERMINAL_EVENT_BYTES)


def _binding(protocol_sha256, source_mode, market):
    if (type(protocol_sha256) is not str or not _HASH.fullmatch(protocol_sha256)
            or source_mode not in ("synthetic", "unverified_external") or market != MARKET):
        raise StorageError("invalid Kraken study binding")


def _name(value):
    if type(value) is not str or not _NAME.fullmatch(value):
        raise StorageError("invalid job or blob kind identifier")
    return value


def _strict(value):
    try:
        return _decode(_encode(value))
    except Exception:
        raise StorageError("value is not bounded strict JSON") from None


def _decode(raw):
    try:
        return _json_decode(raw)
    except Exception:
        raise CorruptStore("evidence contains invalid strict JSON") from None


class EvidenceStore:
    """Keep one context open for a worker's lifetime; no implicit job resume.

    Only claim_job activates a new job. append/store_blob require that active job.
    A second claim selects another fresh job; previously claimed jobs stay consumed.
    Events are detached objects. Receipt persisted_at is sampled after fsync and
    returned to the caller; it isn't retroactively inserted in that same record.
    A later worker event can preserve this acknowledgment. Blob reference records
    do persist the raw-file fsync clock. File-size limits count logical file bytes.
    """

    def __init__(self):
        raise TypeError("use EvidenceStore.create/open or read_store")

    @classmethod
    def create(cls, path, *, protocol_sha256, source_mode, study_start_ms,
               market=MARKET, clock=system_clock):
        _binding(protocol_sha256, source_mode, market)
        if (type(study_start_ms) is not int or study_start_ms < 0
                or study_start_ms % 86_400_000):
            raise StorageError("study start must be an integer UTC midnight")
        return cls._acquire(path, create=True, protocol_sha256=protocol_sha256,
                            source_mode=source_mode, study_start_ms=study_start_ms,
                            market=market, clock=clock)

    @classmethod
    def open(cls, path, *, protocol_sha256, source_mode, market=MARKET, clock=system_clock):
        _binding(protocol_sha256, source_mode, market)
        return cls._acquire(path, protocol_sha256=protocol_sha256,
                            source_mode=source_mode, market=market, clock=clock)

    @classmethod
    def _acquire(cls, path, *, create=False, read_only=False, protocol_sha256=None,
                 source_mode=None, study_start_ms=None, market=None, clock=system_clock):
        self = cls.__new__(cls)
        self._mutex, self._pid = threading.RLock(), os.getpid()
        self._parent_fd = self._dir_fd = self._blobs_fd = self._fd = None
        self._poisoned, self._read_only, self._active_job = False, read_only, None
        self._replaying = False
        self._clock = clock
        try:
            if not callable(clock):
                raise StorageError("storage clock must be callable")
            self._path = Path(os.path.abspath(os.fspath(path)))
            self._parent_fd = _directory(self._path.parent)
            self._parent_identity = _identity(os.fstat(self._parent_fd))
            if create:
                os.mkdir(self._path.name, mode=0o700, dir_fd=self._parent_fd)
            self._dir_fd = os.open(self._path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                   dir_fd=self._parent_fd)
            self._dir_identity = _identity(os.fstat(self._dir_fd))
            flags = os.O_RDONLY if read_only else os.O_RDWR | os.O_APPEND
            flags |= os.O_NOFOLLOW | os.O_NONBLOCK
            if create:
                flags |= os.O_CREAT | os.O_EXCL
            self._fd = os.open("events.jsonl", flags, 0o600, dir_fd=self._dir_fd)
            self._file_identity = _identity(self._regular(self._fd))
            try:
                fcntl.flock(self._fd, (fcntl.LOCK_SH if read_only else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StoreLocked("study is already locked") from None
            if create:
                os.mkdir("blobs", mode=0o700, dir_fd=self._dir_fd)
            self._blobs_fd = os.open("blobs", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                     dir_fd=self._dir_fd)
            self._blobs_identity = _identity(os.fstat(self._blobs_fd))
            if create:
                header = _seal({"schema": SCHEMA, "protocol_sha256": protocol_sha256,
                    "source_mode": source_mode, "study_start_ms": study_start_ms, "market": market,
                    "clock_source": self._clock_source(source_mode), "created_at": self._now(),
                    "limits": _limits()})
                raw = _encode(header) + b"\n"
                if len(raw) > min(MAX_METADATA_BYTES, MAX_STUDY_BYTES):
                    raise StorageLimitExceeded("header exceeds storage limit")
                _write_all(self._fd, raw)
                os.fsync(self._fd)
                os.fsync(self._blobs_fd)
                os.fsync(self._dir_fd)
                os.fsync(self._parent_fd)
            self._scan()
            if protocol_sha256 is not None:
                for key, expected in (("protocol_sha256", protocol_sha256), ("source_mode", source_mode),
                                      ("market", market), ("clock_source", self._clock_source(source_mode))):
                    if self._header[key] != expected:
                        raise StorageError("study binding or clock source mismatch")
            return self
        except BaseException as error:
            self.close()
            if isinstance(error, StorageError) or not isinstance(error, Exception):
                raise
            raise StorageError("study initialization failed") from None

    def _clock_source(self, mode):
        return "injected_test" if mode == "synthetic" or self._clock is not system_clock else "system"

    def _now(self):
        value = self._clock()
        if not _clock_valid(value):
            raise StorageError("invalid storage clock")
        return dict(value)

    @staticmethod
    def _regular(fd):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise CorruptStore("evidence must be regular files with one link")
        return info

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, *_args):
        self.close()

    def close(self):
        with self._mutex:
            for name in ("_fd", "_blobs_fd", "_dir_fd", "_parent_fd"):
                fd = getattr(self, name)
                if fd is not None:
                    os.close(fd)
                    setattr(self, name, None)

    def _ensure_open(self, write=False):
        if self._fd is None or self._pid != os.getpid() or self._poisoned:
            raise StorageError("store is closed, poisoned, or belongs to another process")
        if write and self._read_only:
            raise StorageError("store is read-only")
        if write and self._replaying:
            raise StorageError("cannot append while replay is in progress")

    def _check_path(self):
        parent = _directory(self._path.parent)
        try:
            if _identity(os.fstat(parent)) != self._parent_identity:
                raise CorruptStore("study parent changed")
        finally:
            os.close(parent)
        for name, directory, identity, regular in (
                (self._path.name, self._parent_fd, self._dir_identity, False),
                ("blobs", self._dir_fd, self._blobs_identity, False),
                ("events.jsonl", self._dir_fd, self._file_identity, True)):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1 if regular else stat.S_ISDIR(info.st_mode)
            if not valid or _identity(info) != identity:
                raise CorruptStore("study path identity changed")
        names = set()
        with os.scandir(self._dir_fd) as entries:
            for entry in entries:
                if entry.name not in {"events.jsonl", "blobs"}:
                    raise CorruptStore("unexpected study directory entry")
                names.add(entry.name)
        if names != {"events.jsonl", "blobs"}:
            raise CorruptStore("unexpected study directory entry")

    def _inventory(self, blobs):
        count = 0
        with os.scandir(self._blobs_fd) as entries:
            for entry in entries:
                count += 1
                if entry.name not in blobs or count > len(blobs):
                    raise CorruptStore("orphan or unexpected raw evidence; no repair performed")
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _stamp(info) != blobs[entry.name]:
                    raise CorruptStore("raw evidence changed")
        if count != len(blobs):
            raise CorruptStore("raw evidence is missing")

    def _unchanged(self, extra=None):
        self._check_path()
        if _stamp(self._regular(self._fd)) != self._expected_stamp:
            raise CorruptStore("journal changed outside this writer")
        self._current_blobs_unchanged(extra)

    def _current_blobs_unchanged(self, extra=None):
        if _stamp(os.fstat(self._blobs_fd)) != self._expected_blob_dir_stamp:
            raise CorruptStore("raw evidence directory changed")
        for name, expected in (extra or {}).items():
            info = os.stat(name, dir_fd=self._blobs_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _stamp(info) != expected:
                raise CorruptStore("current raw evidence changed")

    def _rows(self):
        scanned = 0
        fd = os.open("events.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._dir_fd)
        with os.fdopen(fd, "rb") as handle:
            if _identity(self._regular(handle.fileno())) != self._file_identity:
                raise CorruptStore("journal reader identity changed")
            while raw := handle.readline(AMENDED_METADATA_BYTES + 1):
                scanned += len(raw)
                if len(raw) > AMENDED_METADATA_BYTES or scanned > MAX_STUDY_BYTES:
                    raise StorageLimitExceeded("metadata read bound exceeded")
                if not raw.endswith(b"\n"):
                    raise CorruptStore("truncated journal; no repair performed")
                item = _decode(raw[:-1])
                if (type(item) is not dict or _encode(item) + b"\n" != raw
                        or not _HASH.fullmatch(str(item.get("sha256", "")))
                        or _seal({k: v for k, v in item.items() if k != "sha256"})["sha256"] != item["sha256"]):
                    raise CorruptStore("noncanonical record or invalid hash")
                yield item, len(raw)

    def _blob(self, reference, *, read=False):
        if (type(reference) is not dict or set(reference) != _BLOB_KEYS
                or not _HASH.fullmatch(str(reference["sha256"]))
                or type(reference["bytes"]) is not int or not 0 <= reference["bytes"] <= MAX_RAW_BYTES
                or not _clock_valid(reference["stored_at"])):
            raise CorruptStore("invalid raw reference")
        _name(reference["kind"])
        name = reference["path"]
        if type(name) is not str or not re.fullmatch(r"blob-[0-9]{12}\.bin", name):
            raise CorruptStore("invalid raw path")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._blobs_fd)
        try:
            before = self._regular(fd)
            if before.st_size != reference["bytes"]:
                raise CorruptStore("raw size mismatch")
            digest, chunks, total = hashlib.sha256(), [], 0
            while raw := os.read(fd, min(65536, reference["bytes"] - total + 1)):
                total += len(raw)
                if total > reference["bytes"]:
                    raise CorruptStore("raw read exceeded declared bound")
                digest.update(raw)
                if read:
                    chunks.append(raw)
            if (total != reference["bytes"] or digest.hexdigest() != reference["sha256"]
                    or _stamp(self._regular(fd)) != _stamp(before)):
                raise CorruptStore("raw hash or identity mismatch")
            return _stamp(before), b"".join(chunks) if read else None
        finally:
            os.close(fd)

    def _scan(self):
        self._check_path()
        before = _stamp(self._regular(self._fd))
        blob_dir_before = _stamp(os.fstat(self._blobs_fd))
        if before[1] > MAX_STUDY_BYTES:
            raise StorageLimitExceeded("study byte limit exceeded")
        header, previous, sequence, metadata, raw_usage, refs, stamps = None, None, 0, {}, {}, {}, {}
        raw_total, current_job, scanned_bytes = 0, None, 0
        policies, finalizing = {}, set()
        for item, size in self._rows():
            scanned_bytes += size
            if header is None:
                if (set(item) != _HEADER_KEYS or item["schema"] != SCHEMA or item["limits"] != _limits()
                        or not _clock_valid(item["created_at"])
                        or type(item["study_start_ms"]) is not int or item["study_start_ms"] < 0
                        or item["study_start_ms"] % 86_400_000
                        or item["clock_source"] not in ("system", "injected_test")
                        or item["source_mode"] == "synthetic" and item["clock_source"] != "injected_test"):
                    raise CorruptStore("invalid Kraken header")
                _binding(item["protocol_sha256"], item["source_mode"], item["market"])
                header = item
            else:
                sequence += 1
                if (set(item) != _EVENT_KEYS or type(item["sequence"]) is not int
                        or item["sequence"] != sequence or item["prev_sha256"] != previous
                        or type(item["payload"]) is not dict
                        or not _clock_valid({"wall_ns": item["appended_ns"],
                                             "monotonic_ns": item["appended_monotonic_ns"]})):
                    raise CorruptStore("invalid event envelope or chain")
                job = _name(item["job_id"])
                if item["record_type"] == "claim_job":
                    if job in metadata:
                        raise CorruptStore("duplicate or malformed job claim")
                    policies[job] = _claim_policy(item["payload"], job)
                    metadata[job], raw_usage[job] = 0, 0
                    current_job = job
                elif job != current_job or item["record_type"] not in ("event", "blob", "finalize_job"):
                    raise CorruptStore("event lacks a valid job claim")
                if item["record_type"] == "finalize_job":
                    if (policies[job] is None or job in finalizing
                            or item["payload"] != {"job_id": job}):
                        raise CorruptStore("invalid finalization transition")
                    finalizing.add(job)
                metadata[job] += size
                if item["record_type"] == "blob":
                    reference = item["payload"]
                    if reference.get("path") != f"blob-{sequence:012d}.bin":
                        raise CorruptStore("raw reference sequence mismatch")
                    stamp, _ = self._blob(reference)
                    prior = getattr(self, "_blob_stamps", {}).get(reference["path"])
                    if prior is not None and stamp != prior:
                        raise CorruptStore("previously validated raw evidence changed")
                    if reference["stored_at"]["monotonic_ns"] > item["appended_monotonic_ns"]:
                        raise CorruptStore("raw fsync receipt follows its reference append")
                    refs[reference["path"]], stamps[reference["path"]] = reference, stamp
                    raw_usage[job] += reference["bytes"]
                    raw_total += reference["bytes"]
                policy = policies[job]
                cap = policy["metadata_bytes_per_job"] if policy else MAX_METADATA_BYTES
                if metadata[job] > cap or raw_usage[job] > MAX_RAW_BYTES:
                    raise StorageLimitExceeded("job storage limit exceeded")
                if before[1] + raw_total > MAX_STUDY_BYTES:
                    raise StorageLimitExceeded("study storage limit exceeded")
                if policy and job not in finalizing:
                    if (metadata[job] > cap - policy["finalization_metadata_bytes"]
                            or item["record_type"] != "claim_job" and
                            scanned_bytes + raw_total > MAX_STUDY_BYTES - policy["finalization_study_bytes"]):
                        raise CorruptStore("collection consumed reserved finalization capacity")
                    if item["record_type"] == "claim_job" and scanned_bytes + raw_total > (
                            MAX_STUDY_BYTES - policy["terminal_metadata_bytes"] - MAX_TERMINAL_EVENT_BYTES):
                        raise CorruptStore("claim lacks bounded failure capacity")
                if policy and job in finalizing and not _terminal_event(item["record_type"], item["payload"]):
                    reserve = policy["terminal_metadata_bytes"]
                    if metadata[job] > cap - reserve or scanned_bytes + raw_total > MAX_STUDY_BYTES - reserve:
                        raise CorruptStore("finalization consumed reserved terminal capacity")
            previous = item["sha256"]
        if header is None:
            raise CorruptStore("study header is missing")
        self._inventory(stamps)
        self._check_path()
        if _stamp(self._regular(self._fd)) != before:
            raise CorruptStore("journal changed during validation")
        if _stamp(os.fstat(self._blobs_fd)) != blob_dir_before:
            raise CorruptStore("raw evidence directory changed during validation")
        self._header, self._sequence, self._head_hash = header, sequence, previous
        self._metadata, self._raw_usage, self._raw_total = metadata, raw_usage, raw_total
        self._job_policies, self._finalizing = policies, finalizing
        self._refs, self._blob_stamps, self._expected_stamp = refs, stamps, before
        self._expected_blob_dir_stamp = blob_dir_before

    @property
    def header(self):
        self._ensure_open()
        return _strict(self._header)

    @property
    def claimed_jobs(self):
        self._ensure_open()
        return frozenset(self._metadata)

    def snapshot(self):
        with self._mutex:
            self._ensure_open()
            try:
                self._unchanged()
                self._scan()
                return {"header": self.header, "claimed_jobs": sorted(self._metadata),
                        "sequence": self._sequence, "chain_sha256": self._head_hash,
                        "study_bytes": self._expected_stamp[1] + self._raw_total,
                        "metadata_bytes_by_job": dict(self._metadata),
                        "raw_bytes_by_job": dict(self._raw_usage),
                        "storage_policies_by_job": _strict(self._job_policies),
                        "finalizing_jobs": sorted(self._finalizing)}
            except BaseException as error:
                self._poisoned = True
                if isinstance(error, StorageError) or not isinstance(error, Exception):
                    raise
                raise CorruptStore("evidence snapshot validation failed") from None

    def iter_events(self):
        """Validate everything, then stream; consume fully or reopen for inspection."""
        with self._mutex:
            if self._replaying:
                raise StorageError("a replay is already in progress")
            self.snapshot()
            self._replaying = True
            try:
                rows = self._rows()
                next(rows)
                for item, _size in rows:
                    yield item
                self._unchanged()
            except BaseException as error:
                self._poisoned = True
                if isinstance(error, StorageError) or not isinstance(error, Exception):
                    raise
                raise CorruptStore("evidence replay validation failed") from None
            finally:
                self._replaying = False

    def read_blob(self, reference):
        with self._mutex:
            self._ensure_open()
            if type(reference) is not dict:
                raise StorageError("raw reference must be an object")
            try:
                self._unchanged()
                stored = self._refs.get(reference.get("path"))
                if stored is None or any(reference.get(k) != stored[k] for k in _BLOB_KEYS):
                    raise StorageError("raw reference is not committed")
                stamp, raw = self._blob(stored, read=True)
                if stamp != self._blob_stamps[stored["path"]]:
                    raise CorruptStore("raw identity changed")
                self._unchanged()
                return raw
            except BaseException as error:
                self._poisoned = True
                if isinstance(error, StorageError) or not isinstance(error, Exception):
                    raise
                raise CorruptStore("raw evidence validation failed") from None

    def _item(self, record_type, job, payload, receipt):
        return _seal({"sequence": self._sequence + 1, "prev_sha256": self._head_hash,
                      "record_type": record_type, "job_id": job, "payload": payload,
                      "appended_ns": receipt["wall_ns"],
                      "appended_monotonic_ns": receipt["monotonic_ns"]})

    def _preflight(self, job, size, raw_bytes=0, *, finalizing=False, terminal=False, claiming=False):
        policy = self._job_policies.get(job)
        cap = policy["metadata_bytes_per_job"] if policy else MAX_METADATA_BYTES
        metadata = self._metadata.get(job, 0) + size
        total = self._expected_stamp[1] + self._raw_total + size + raw_bytes
        if (size > cap or metadata > cap
                or self._raw_usage.get(job, 0) + raw_bytes > MAX_RAW_BYTES
                or total > MAX_STUDY_BYTES):
            raise StorageLimitExceeded("evidence storage limit exceeded")
        if policy and job not in self._finalizing and not finalizing:
            if (metadata > cap - policy["finalization_metadata_bytes"]
                    or not claiming and total > MAX_STUDY_BYTES - policy["finalization_study_bytes"]):
                raise CollectionBudgetExceeded("collection budget exhausted; finalization capacity reserved")
            if claiming and total > MAX_STUDY_BYTES - policy["terminal_metadata_bytes"] - MAX_TERMINAL_EVENT_BYTES:
                raise StorageLimitExceeded("study lacks bounded claim failure capacity")
        if policy and (job in self._finalizing or finalizing) and not terminal:
            reserve = policy["terminal_metadata_bytes"]
            if metadata > cap - reserve or total > MAX_STUDY_BYTES - reserve:
                raise StorageLimitExceeded("finalization budget exhausted; terminal capacity reserved")

    def _commit(self, record_type, job, payload, *, blob_stamp=None):
        item = self._item(record_type, job, payload, self._now())
        if record_type == "blob" and payload["stored_at"]["monotonic_ns"] > item["appended_monotonic_ns"]:
            raise StorageError("storage monotonic clock reversed")
        raw = _encode(item) + b"\n"
        extra_bytes = payload["bytes"] if record_type == "blob" else 0
        self._preflight(job, len(raw), extra_bytes, finalizing=record_type == "finalize_job",
                        terminal=_terminal_event(record_type, payload), claiming=record_type == "claim_job")
        extra = {payload["path"]: blob_stamp} if record_type == "blob" else None
        try:
            self._unchanged(extra)
            _write_all(self._fd, raw)
            os.fsync(self._fd)
            self._check_path()
            after = self._regular(self._fd)
            if after.st_size != self._expected_stamp[1] + len(raw):
                raise CorruptStore("journal size changed during append")
            self._current_blobs_unchanged(extra)
            self._expected_stamp = _stamp(after)
            self._sequence, self._head_hash = item["sequence"], item["sha256"]
            self._metadata[job] = self._metadata.get(job, 0) + len(raw)
            self._raw_usage[job] = self._raw_usage.get(job, 0) + extra_bytes
            self._raw_total += extra_bytes
            if record_type == "finalize_job":
                self._finalizing.add(job)
            if record_type == "blob":
                self._refs[payload["path"]], self._blob_stamps[payload["path"]] = payload, blob_stamp
            persisted = self._now()
            if persisted["monotonic_ns"] < item["appended_monotonic_ns"]:
                raise StorageError("storage monotonic clock reversed")
            return {"durable": True, "sequence": item["sequence"], "job_id": job,
                    "event_sha256": hashlib.sha256(_encode(payload)).hexdigest(),
                    "chain_sha256": item["sha256"], "persisted_at": persisted}
        except BaseException as error:
            self._poisoned = True
            if not isinstance(error, Exception):
                raise
            raise StorageError("durable evidence append failed; no retry permitted") from None

    def claim_job(self, job_id, *, storage_policy=None):
        with self._mutex:
            self._ensure_open(write=True)
            job = _name(job_id)
            if job in self._metadata:
                raise JobAlreadyClaimed("scheduled job was already claimed; no retry permitted")
            payload = {"job_id": job}
            if storage_policy is not None:
                payload["storage_policy"] = _strict(storage_policy)
            policy = _claim_policy(payload, job)
            previous_sequence = self._sequence
            self._job_policies[job] = policy
            try:
                ack = self._commit("claim_job", job, payload)
                self._active_job = job
                return ack
            except BaseException:
                if self._sequence != previous_sequence:
                    self._poisoned = True
                else:
                    self._job_policies.pop(job, None)
                raise

    def check_collection_budget(self):
        """Check bounded receipt headroom before initiating another source read."""
        with self._mutex:
            self._ensure_open(write=True)
            if self._active_job is None or self._active_job in self._finalizing:
                raise StorageError("collection requires an active collecting job")
            self._preflight(self._active_job, COLLECTION_CHECK_BYTES)

    def begin_finalization(self):
        """Durably stop collection and unlock only the declared remaining capacity."""
        with self._mutex:
            self._ensure_open(write=True)
            job = self._active_job
            if job is None:
                raise StorageError("finalization requires an active job")
            if self._job_policies[job] is None or job in self._finalizing:
                return None
            return self._commit("finalize_job", job, {"job_id": job})

    def append(self, event):
        with self._mutex:
            self._ensure_open(write=True)
            if self._active_job is None:
                raise StorageError("a fresh durable job claim is required")
            if type(event) is not dict:
                raise StorageError("event must be a strict JSON object")
            previous_sequence = self._sequence
            try:
                return self._commit("event", self._active_job, _strict(event))
            except BaseException:
                if self._sequence != previous_sequence:
                    self._poisoned = True
                raise

    def store_blob(self, raw, kind):
        with self._mutex:
            self._ensure_open(write=True)
            if self._active_job is None:
                raise StorageError("a fresh durable job claim is required")
            if type(raw) is not bytes:
                raise StorageError("raw evidence must be bytes")
            _name(kind)
            self._preflight(self._active_job, 0, len(raw))
            name = f"blob-{self._sequence + 1:012d}.bin"
            reference = {"path": name, "sha256": hashlib.sha256(raw).hexdigest(),
                         "bytes": len(raw), "kind": kind,
                         "stored_at": {"wall_ns": MAX_CLOCK, "monotonic_ns": MAX_CLOCK}}
            reservation = self._item("blob", self._active_job, reference, reference["stored_at"])
            self._preflight(self._active_job, len(_encode(reservation)) + 1, len(raw))
            fd = None
            try:
                self._unchanged()
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=self._blobs_fd)
                _write_all(fd, raw)
                os.fchmod(fd, 0o444)
                os.fsync(fd)
                os.fsync(self._blobs_fd)
                reference["stored_at"] = self._now()
                stamp = _stamp(self._regular(fd))
                if stamp[1] != len(raw):
                    raise CorruptStore("raw write size mismatch")
                os.close(fd)
                fd = None
                # This owned creation changes directory metadata. Unrelated
                # entry changes between operations still fail the next check;
                # adversarial mutations interleaved here require full validation.
                self._expected_blob_dir_stamp = _stamp(os.fstat(self._blobs_fd))
                ack = self._commit("blob", self._active_job, reference, blob_stamp=stamp)
                return {**_strict(reference), **ack}
            except BaseException as error:
                self._poisoned = True
                if not isinstance(error, Exception):
                    raise
                raise StorageError("durable raw write failed; no retry or repair permitted") from None
            finally:
                if fd is not None:
                    os.close(fd)


def read_store(path):
    """Return a shared-lock context for complete validation and streaming replay."""
    return EvidenceStore._acquire(path, read_only=True)
