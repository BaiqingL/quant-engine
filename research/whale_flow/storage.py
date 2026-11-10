"""Durable, bounded, single-process JSONL storage for the research observer.

Append events before checkpointing their source cursor. An append that returned
success has been fsynced; retrying its stable ``id`` after restart is harmless.
Deduplication covers retained files only. This is not an atomic multi-event
transaction: callers must retain/retry their source cursor until every append
has succeeded. One Journal owns its directory for its entire lifetime.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
from typing import Callable, Mapping


SCHEMA_VERSION = 1
_EVENT_NAME = re.compile(r"whale-events-(\d{4}-\d{2}-\d{2})\.jsonl\Z")
_CHECKPOINT = "whale-checkpoint.json"
_TEMP = ".whale-checkpoint.tmp"
_CHECKPOINT_NAMES = {
    "whale": (_CHECKPOINT, _TEMP),
    "policy-panel": ("policy-panel-checkpoint.json", ".policy-panel-checkpoint.tmp"),
}
_LOCK = ".whale-observer.lock"


class StorageError(RuntimeError):
    """Messages intentionally omit record content, URLs, and underlying errors."""


class AlreadyRunning(StorageError):
    pass


class DiskLimitExceeded(StorageError):
    pass


class CorruptJournal(StorageError):
    pass


def _strict_json(raw: bytes):
    def reject_constant(_value):
        raise ValueError("non-finite JSON")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def finite_float(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError("non-finite JSON")
        return parsed

    return json.loads(raw, parse_constant=reject_constant, parse_float=finite_float,
                      object_pairs_hook=unique_object)


def _encode(value) -> bytes:
    try:
        return json.dumps(value, allow_nan=False, ensure_ascii=False,
                          separators=(",", ":"), sort_keys=True).encode("utf-8")
    except (TypeError, ValueError, OverflowError, UnicodeError, RecursionError):
        raise StorageError("record is not strict JSON") from None


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        count = os.write(fd, view)
        if count <= 0:
            raise OSError("short write")
        view = view[count:]


def _checkpoint_names(namespace):
    if not isinstance(namespace, str) or namespace not in _CHECKPOINT_NAMES:
        raise StorageError("unsupported checkpoint namespace")
    return _CHECKPOINT_NAMES[namespace]


class Journal:
    """Append-only UTC-day files, atomic checkpoints, and explicit retention.

    ``append`` requires a stable, nonempty string ``id`` and returns False for
    retained duplicates. ``schema_version`` and ``written_at`` are storage-owned
    fields. The clock must return an aware datetime (primarily for tests).
    Storage exceptions are safe to log, but records/checkpoints may contain
    sensitive caller data and should never be copied into error logs.
    Checkpoints support the allowlisted ``whale`` (default) and ``policy-panel``
    namespaces. Each is atomic independently; their publication is not a single
    transaction, so callers must retain explicit source cursors for recovery.
    """

    def __init__(self, data_dir, *, retention_days: int = 7,
                 max_bytes: int = 128 * 1024 * 1024,
                 max_record_bytes: int = 1024 * 1024,
                 clock: Callable[[], datetime] | None = None):
        for value in (retention_days, max_bytes, max_record_bytes):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError("storage limits must be positive integers")
        self.directory = Path(data_dir)
        self.retention_days = retention_days
        self.max_bytes = max_bytes
        self.max_record_bytes = max_record_bytes
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._mutex = threading.RLock()
        self._lock_fd = None
        self._poisoned = False
        self._ids_by_file: dict[str, set[str]] = {}
        self._ids: set[str] = set()
        try:
            # Flush each new directory entry in its parent as well as file
            # entries below it; fsync(data_dir) alone does not persist mkdir.
            missing = []
            ancestor = self.directory
            while not ancestor.exists():
                missing.append(ancestor)
                ancestor = ancestor.parent
            for path in reversed(missing):
                path.mkdir(mode=0o700, exist_ok=True)
                parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
            if self.directory.is_symlink() or not self.directory.is_dir():
                raise StorageError("observer directory must be a real directory")
            self._lock_fd = os.open(self.directory / _LOCK,
                                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            if not stat.S_ISREG(os.fstat(self._lock_fd).st_mode):
                raise StorageError("observer lock is not a regular file")
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise AlreadyRunning("observer directory is already locked") from None
            self._remove_stale_checkpoint_temp()
            self.prune()
            self._recover()
            self._check_capacity(0)
        except Exception as error:
            self.close()
            if isinstance(error, (StorageError, ValueError)):
                raise
            raise StorageError("observer storage initialization failed") from None

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, _kind, _value, _traceback):
        self.close()

    def close(self):
        with self._mutex:
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    def _ensure_open(self):
        if self._lock_fd is None:
            raise StorageError("observer journal is closed")
        if self._poisoned:
            raise StorageError("observer journal requires restart after a write failure")

    def _now(self):
        now = self._clock()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("storage clock must return an aware datetime")
        return now.astimezone(timezone.utc)

    def _sync_directory(self):
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _regular(self, path: Path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise StorageError("owned storage path is not a regular file")
        return info

    def _event_files(self):
        result = []
        for path in self.directory.iterdir():
            match = _EVENT_NAME.fullmatch(path.name)
            if match:
                try:
                    day = datetime.strptime(match.group(1), "%Y-%m-%d").date()
                except ValueError:
                    continue
                self._regular(path)
                result.append((day, path))
        return sorted(result)

    def _owned_bytes(self):
        paths = [path for _, path in self._event_files()]
        paths.extend(self.directory / name for names in _CHECKPOINT_NAMES.values() for name in names)
        paths.append(self.directory / _LOCK)
        return sum(info.st_size for path in paths if (info := self._regular(path)) is not None)

    def _check_capacity(self, extra: int):
        if self._owned_bytes() + extra > self.max_bytes:
            raise DiskLimitExceeded("observer storage byte limit reached")

    def _remove_stale_checkpoint_temp(self):
        paths = [self.directory / temporary for _, temporary in _CHECKPOINT_NAMES.values()]
        # Validate all owned temporary paths before removing any stale file.
        stale = [path for path in paths if self._regular(path) is not None]
        for path in stale:
            path.unlink()
        if stale:
            self._sync_directory()

    def prune(self):
        """Remove only owned daily files older than the retained UTC dates."""
        with self._mutex:
            self._ensure_open()
            cutoff = self._now().date() - timedelta(days=self.retention_days - 1)
            removed = []
            try:
                for day, path in self._event_files():
                    if day < cutoff:
                        path.unlink()
                        self._ids_by_file.pop(path.name, None)
                        removed.append(path.name)
                if removed:
                    self._sync_directory()
                    self._ids = set().union(*self._ids_by_file.values())
                return removed
            except StorageError:
                raise
            except OSError:
                self._poisoned = True
                raise StorageError("observer retention failed") from None

    def _recover(self):
        for _, path in self._event_files():
            ids = set()
            with path.open("r+b") as handle:
                valid_end = 0
                while raw := handle.readline(self.max_record_bytes + 1):
                    if len(raw) > self.max_record_bytes:
                        raise CorruptJournal("journal record exceeds configured limit")
                    if not raw.endswith(b"\n"):
                        handle.truncate(valid_end)
                        handle.flush()
                        os.fsync(handle.fileno())
                        break
                    try:
                        record = _strict_json(raw)
                        if (not isinstance(record, dict)
                                or type(record.get("schema_version")) is not int
                                or record["schema_version"] != SCHEMA_VERSION
                                or not isinstance(record.get("id"), str)
                                or not record["id"]):
                            raise ValueError("invalid journal envelope")
                    except (ValueError, TypeError, UnicodeError, RecursionError):
                        raise CorruptJournal("journal contains a malformed complete record") from None
                    ids.add(record["id"])
                    valid_end = handle.tell()
            self._ids_by_file[path.name] = ids
        self._ids = set().union(*self._ids_by_file.values())

    def append(self, record: Mapping) -> bool:
        with self._mutex:
            self._ensure_open()
            if not isinstance(record, Mapping):
                raise StorageError("journal record must be an object")
            event_id = record.get("id")
            if not isinstance(event_id, str) or not event_id or len(event_id) > 512:
                raise StorageError("journal record requires a stable string id")
            now = self._now()
            payload = dict(record)
            payload.update(schema_version=SCHEMA_VERSION,
                           written_at=now.isoformat(timespec="microseconds").replace("+00:00", "Z"))
            raw = _encode(payload) + b"\n"
            if len(raw) > self.max_record_bytes:
                raise StorageError("journal record exceeds configured limit")
            self.prune()
            if event_id in self._ids:
                return False
            self._check_capacity(len(raw))
            path = self.directory / f"whale-events-{now.date().isoformat()}.jsonl"
            new_file = self._regular(path) is None
            fd = None
            try:
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                _write_all(fd, raw)
                os.fsync(fd)
                if new_file:
                    self._sync_directory()
            except OSError:
                self._poisoned = True
                raise StorageError("durable journal append failed") from None
            finally:
                if fd is not None:
                    os.close(fd)
            self._ids.add(event_id)
            self._ids_by_file.setdefault(path.name, set()).add(event_id)
            return True

    def iter_records(self, after_id: str | None = None):
        """Read retained records in UTC file/append order, excluding the cursor.

        An unknown/pruned cursor raises rather than silently skipping a gap.
        File lengths are captured before iteration, so appends from a consumer
        do not extend this replay. The lock remains held until iteration ends;
        consumers should exhaust or close the iterator promptly.
        """
        with self._mutex:
            self._ensure_open()
            if after_id is not None and (not isinstance(after_id, str) or not after_id):
                raise StorageError("replay cursor must be a nonempty string")
            if after_id is not None and after_id not in self._ids:
                raise StorageError("replay cursor is outside retained journal history")
            files = [(path, path.stat().st_size) for _, path in self._event_files()]
            found = after_id is None
            for path, size in files:
                try:
                    with path.open("rb") as handle:
                        while handle.tell() < size:
                            raw = handle.readline(min(self.max_record_bytes + 1, size - handle.tell()))
                            if not raw.endswith(b"\n") or len(raw) > self.max_record_bytes:
                                raise CorruptJournal("journal changed during replay")
                            record = _strict_json(raw)
                            if found:
                                yield record
                            elif record["id"] == after_id:
                                found = True
                except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
                    raise CorruptJournal("journal cannot be replayed") from None

    def get(self, record_id: str):
        """Return a retained record by stable ID, or None if absent/pruned."""
        with self._mutex:
            self._ensure_open()
            if not isinstance(record_id, str) or not record_id:
                raise StorageError("record lookup requires a nonempty string id")
            if record_id not in self._ids:
                return None
            records = self.iter_records()
            try:
                return next((record for record in records if record["id"] == record_id), None)
            finally:
                records.close()

    def checkpoint(self, payload: Mapping, *, namespace: str = "whale"):
        with self._mutex:
            self._ensure_open()
            destination_name, temporary_name = _checkpoint_names(namespace)
            if not isinstance(payload, Mapping):
                raise StorageError("checkpoint payload must be an object")
            raw = _encode({"schema_version": SCHEMA_VERSION,
                           "written_at": self._now().isoformat().replace("+00:00", "Z"),
                           "payload": dict(payload)}) + b"\n"
            self.prune()
            # Include both old checkpoint and new temp while the rename is pending.
            self._check_capacity(len(raw))
            destination, temporary = self.directory / destination_name, self.directory / temporary_name
            self._regular(destination)
            fd = None
            try:
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                _write_all(fd, raw)
                os.fsync(fd)
                os.close(fd)
                fd = None
                os.replace(temporary, destination)
                self._sync_directory()
            except OSError:
                self._poisoned = True
                raise StorageError("durable checkpoint publication failed") from None
            finally:
                if fd is not None:
                    os.close(fd)

    def load_checkpoint(self, *, namespace: str = "whale"):
        with self._mutex:
            self._ensure_open()
            destination_name, _ = _checkpoint_names(namespace)
            path = self.directory / destination_name
            info = self._regular(path)
            if info is None:
                return None
            if info.st_size > self.max_bytes:
                raise CorruptJournal("checkpoint exceeds storage byte limit")
            try:
                value = _strict_json(path.read_bytes())
                if (not isinstance(value, dict)
                        or type(value.get("schema_version")) is not int
                        or value["schema_version"] != SCHEMA_VERSION
                        or not isinstance(value.get("payload"), dict)):
                    raise ValueError("invalid checkpoint envelope")
                return value["payload"]
            except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
                raise CorruptJournal("checkpoint is not valid observer state") from None
