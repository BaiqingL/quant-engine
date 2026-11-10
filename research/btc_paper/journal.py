"""Bounded offline JSONL journal. No network or order interfaces.

Every acknowledged append has been fsynced. A failed append is ambiguous and
poisons that writer; reopening validates the entire file without repairing it.
Hash chaining detects inconsistent records, not a rewrite by someone controlling
the file. Storage clocks record local append receipt, never market-data receipt.
Payload timestamps are assertions, including in ``unverified_external`` mode.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import time


SCHEMA = "btc-paper-journal-v1"
MAX_LINE_BYTES = 64 * 1024
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_EVENTS = 100_000
MAX_JSON_DEPTH = 32
SOURCE_MODES = frozenset({"synthetic", "unverified_external"})
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_HEADER_KEYS = {"schema", "protocol_sha256", "source_mode", "study_start_ms",
                "created_ns", "sha256"}
_EVENT_KEYS = {"sequence", "prev_sha256", "sha256", "appended_ns",
               "appended_monotonic_ns", "payload"}


class JournalError(RuntimeError):
    """Safe-to-log error; intentionally excludes payloads and OS error details."""


class CorruptJournal(JournalError):
    pass


class JournalLocked(JournalError):
    pass


class JournalLimitExceeded(JournalError):
    pass


def _json_value(value, depth=0):
    if depth > MAX_JSON_DEPTH:
        raise JournalError("JSON nesting limit exceeded")
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise JournalError("JSON object keys must be strings")
            _json_value(item, depth + 1)
    elif type(value) is list:
        for item in value:
            _json_value(item, depth + 1)
    elif type(value) is float:
        if not math.isfinite(value):
            raise JournalError("JSON numbers must be finite")
    elif value is not None and type(value) not in (str, int, bool):
        raise JournalError("unsupported JSON value")


def _encode(value):
    try:
        _json_value(value)
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, OverflowError, UnicodeError, RecursionError):
        raise JournalError("record is not strict JSON") from None


def _decode(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate key")
            value[key] = item
        return value

    def reject(_value):
        raise ValueError("non-finite number")

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                           parse_constant=reject)
        _json_value(value)
        return value
    except (JournalError, TypeError, ValueError, OverflowError, UnicodeError,
            RecursionError):
        raise CorruptJournal("journal contains invalid strict JSON") from None


def _seal(value):
    return {**value, "sha256": hashlib.sha256(_encode(value)).hexdigest()}


def _positive_int(value):
    return type(value) is int and value >= 0


def _binding(protocol_sha256, source_mode):
    if (type(protocol_sha256) is not str or not _HASH.fullmatch(protocol_sha256)
            or type(source_mode) is not str or source_mode not in SOURCE_MODES):
        raise JournalError("invalid protocol hash or source mode")


def _header_valid(header):
    if type(header) is not dict or set(header) != _HEADER_KEYS:
        raise CorruptJournal("invalid journal header fields")
    try:
        _binding(header["protocol_sha256"], header["source_mode"])
    except JournalError:
        raise CorruptJournal("invalid journal header binding") from None
    if (header["schema"] != SCHEMA or not _positive_int(header["created_ns"])
            or not _positive_int(header["study_start_ms"])
            or header["study_start_ms"] % 86_400_000):
        raise CorruptJournal("invalid journal header values")


def _write_all(fd, raw):
    remaining = memoryview(raw)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise OSError("short write")
        remaining = remaining[written:]


def _directory(path):
    """Open an existing absolute directory without following any symlink."""
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in path.parts[1:]:
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                              dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _identity(info):
    return info.st_dev, info.st_ino


def _stamp(info):
    return (_identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            info.st_nlink)


class Journal:
    """Use create/open; keep this context open for the whole writer lifetime.

    Creation requires an existing real parent directory and exclusively creates
    one file. Reopen requires matching protocol/mode and an intact bounded chain.
    There is no retention, repair, deduplication, or caller-supplied append clock.
    If a write fails, inspect/replay the intact file before deciding what to retry.
    """

    def __init__(self):
        raise TypeError("use Journal.create or Journal.open")

    @classmethod
    def create(cls, path, *, protocol_sha256, source_mode, study_start_ms):
        _binding(protocol_sha256, source_mode)
        if not _positive_int(study_start_ms) or study_start_ms % 86_400_000:
            raise JournalError("study start must be an integer UTC midnight")
        return cls._acquire(path, create=True, protocol_sha256=protocol_sha256,
                            source_mode=source_mode, study_start_ms=study_start_ms)

    @classmethod
    def open(cls, path, *, protocol_sha256, source_mode):
        _binding(protocol_sha256, source_mode)
        return cls._acquire(path, protocol_sha256=protocol_sha256, source_mode=source_mode)

    @classmethod
    def _acquire(cls, path, *, create=False, read_only=False,
                 protocol_sha256=None, source_mode=None, study_start_ms=None):
        self = cls.__new__(cls)
        self._mutex = threading.RLock()
        self._fd = self._parent_fd = None
        self._poisoned = False
        self._read_only = read_only
        self._pid = os.getpid()
        try:
            self._path = Path(os.path.abspath(os.fspath(path)))
            self._parent_fd = _directory(self._path.parent)
            self._parent_identity = _identity(os.fstat(self._parent_fd))
            flags = (os.O_RDONLY if read_only else os.O_RDWR | os.O_APPEND)
            flags |= os.O_NOFOLLOW | os.O_NONBLOCK
            if create:
                flags |= os.O_CREAT | os.O_EXCL
            self._fd = os.open(self._path.name, flags, 0o600, dir_fd=self._parent_fd)
            info = os.fstat(self._fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise JournalError("journal must be a regular file with one link")
            self._identity = _identity(info)
            try:
                mode = fcntl.LOCK_SH if read_only else fcntl.LOCK_EX
                fcntl.flock(self._fd, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                raise JournalLocked("journal is already locked") from None
            self._check_path()
            if create:
                header = _seal({"schema": SCHEMA, "protocol_sha256": protocol_sha256,
                                "source_mode": source_mode, "study_start_ms": study_start_ms,
                                "created_ns": time.time_ns()})
                _header_valid(header)
                raw = _encode(header) + b"\n"
                if len(raw) > min(MAX_LINE_BYTES, MAX_FILE_BYTES):
                    raise JournalLimitExceeded("journal header exceeds byte limit")
                _write_all(self._fd, raw)
                os.fsync(self._fd)
                os.fsync(self._parent_fd)
            snapshot = self._scan()
            header = snapshot["header"]
            if protocol_sha256 is not None and (header["protocol_sha256"] != protocol_sha256
                                                or header["source_mode"] != source_mode):
                raise JournalError("journal protocol or source mode mismatch")
            self._sequence = len(snapshot["records"])
            self._head_hash = (snapshot["records"][-1] if self._sequence else header)["sha256"]
            self._expected_stamp = self._validated_stamp
            return self
        except BaseException as error:
            self.close()
            if isinstance(error, (JournalError, KeyboardInterrupt, SystemExit)):
                raise
            raise JournalError("journal initialization failed") from None

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, _kind, _value, _traceback):
        self.close()

    def close(self):
        with self._mutex:
            for name in ("_fd", "_parent_fd"):
                fd = getattr(self, name)
                if fd is not None:
                    os.close(fd)
                    setattr(self, name, None)

    def _ensure_open(self):
        if self._fd is None or self._pid != os.getpid():
            raise JournalError("journal is closed or belongs to another process")
        if self._poisoned:
            raise JournalError("journal requires explicit inspection after failure")

    def _check_path(self):
        parent = _directory(self._path.parent)
        try:
            if _identity(os.fstat(parent)) != self._parent_identity:
                raise JournalError("journal parent directory changed")
        finally:
            os.close(parent)
        info = os.stat(self._path.name, dir_fd=self._parent_fd, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or _identity(info) != self._identity):
            raise JournalError("journal path identity changed")

    def _unchanged(self):
        self._check_path()
        if _stamp(os.fstat(self._fd)) != self._expected_stamp:
            raise JournalError("journal changed outside this writer")

    def _scan(self):
        self._check_path()
        before = os.fstat(self._fd)
        if before.st_size > MAX_FILE_BYTES:
            raise JournalLimitExceeded("journal file byte limit exceeded")
        records = []
        header = None
        previous = None
        scanned_bytes = 0
        os.lseek(self._fd, 0, os.SEEK_SET)
        with os.fdopen(os.dup(self._fd), "rb") as handle:
            while raw := handle.readline(MAX_LINE_BYTES + 1):
                scanned_bytes += len(raw)
                if scanned_bytes > MAX_FILE_BYTES:
                    raise JournalLimitExceeded("journal file byte limit exceeded during read")
                if len(raw) > MAX_LINE_BYTES:
                    raise JournalLimitExceeded("journal line byte limit exceeded")
                if not raw.endswith(b"\n"):
                    raise CorruptJournal("journal has a truncated tail; no repair performed")
                item = _decode(raw[:-1])
                if type(item) is not dict or _encode(item) + b"\n" != raw:
                    raise CorruptJournal("journal record is not canonical JSON")
                claimed = item.get("sha256")
                if (type(claimed) is not str or not _HASH.fullmatch(claimed)
                        or _seal({k: v for k, v in item.items() if k != "sha256"})["sha256"] != claimed):
                    raise CorruptJournal("journal hash mismatch")
                if header is None:
                    _header_valid(item)
                    header = item
                else:
                    if len(records) >= MAX_EVENTS:
                        raise JournalLimitExceeded("journal event count limit exceeded")
                    if (set(item) != _EVENT_KEYS or type(item["sequence"]) is not int
                            or item["sequence"] != len(records) + 1
                            or item["prev_sha256"] != previous
                            or not _positive_int(item["appended_ns"])
                            or not _positive_int(item["appended_monotonic_ns"])
                            or type(item["payload"]) is not dict):
                        raise CorruptJournal("invalid journal event envelope")
                    records.append(item)
                previous = claimed
        if header is None:
            raise CorruptJournal("journal header is missing")
        self._check_path()
        after = _stamp(os.fstat(self._fd))
        if after != _stamp(before):
            raise CorruptJournal("journal changed during validation")
        self._validated_stamp = after
        return {"header": header, "records": records}

    def snapshot(self):
        """Return a newly parsed, validated header and event envelopes."""
        with self._mutex:
            self._ensure_open()
            try:
                self._unchanged()
                return self._scan()
            except (JournalError, OSError):
                self._poisoned = True
                raise JournalError("journal snapshot validation failed") from None

    def append(self, payload):
        """Append one object, then fsync before returning its owned envelope."""
        with self._mutex:
            self._ensure_open()
            if self._read_only:
                raise JournalError("journal is read-only")
            if type(payload) is not dict:
                raise JournalError("journal payload must be a JSON object")
            # Freeze caller data; caller-controlled clocks remain inside payload.
            owned = _decode(_encode(payload))
            item = _seal({"sequence": self._sequence + 1, "prev_sha256": self._head_hash,
                          "appended_ns": time.time_ns(),
                          "appended_monotonic_ns": time.monotonic_ns(), "payload": owned})
            if not _positive_int(item["appended_ns"]) or not _positive_int(item["appended_monotonic_ns"]):
                raise JournalError("invalid storage clock")
            raw = _encode(item) + b"\n"
            if (len(raw) > MAX_LINE_BYTES or self._sequence >= MAX_EVENTS
                    or self._expected_stamp[1] + len(raw) > MAX_FILE_BYTES):
                raise JournalLimitExceeded("journal append limit exceeded")
            try:
                self._unchanged()
                _write_all(self._fd, raw)
                os.fsync(self._fd)
                self._check_path()
                after = os.fstat(self._fd)
                if after.st_size != self._expected_stamp[1] + len(raw):
                    raise JournalError("journal size changed during append")
                self._expected_stamp = _stamp(after)
            except BaseException as error:
                self._poisoned = True
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    raise
                raise JournalError("durable journal append failed; inspect before retry") from None
            self._sequence += 1
            self._head_hash = item["sha256"]
            return item


def read_journal(path):
    """Read only, under a nonblocking shared lock; never repair or create files."""
    with Journal._acquire(path, read_only=True) as journal:
        return journal.snapshot()
