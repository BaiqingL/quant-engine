"""Serialized portfolio transactions; the configured disk file is authoritative.

A sidecar flock protects independent processes, and a mutex protects threads.
Realtime callers skip a busy transaction instead of blocking the event loop.
"""
import fcntl
import json
import logging
import os
import tempfile
import threading
from contextlib import contextmanager
from functools import wraps

_locks = {}
_registry_lock = threading.Lock()
SHM_STATE_PATH = "/dev/shm/q5_portfolio_state.json"
DEFAULT_STATE_PATH = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "data", "portfolio_state.json"))


@contextmanager
def portfolio_lock(path, blocking=True):
    path = os.path.realpath(path)
    with _registry_lock:
        lock = _locks.setdefault(path, threading.Lock())
    acquired = lock.acquire(blocking=blocking)
    if not acquired:
        yield False
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + '.lock', 'a') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        lock.release()


def refresh_position_marks(state):
    for group in ("spot_positions", "hft_positions"):
        for pos in state.get(group, {}).values():
            cost = float(pos.get("remaining_cost_usd") or 0)
            entry = float(pos.get("entry_px_usd") or 0)
            current = float(pos.get("current_px_usd") or 0)
            if entry <= 0 or current <= 0:
                continue
            gain = current / entry - 1
            if pos.get("scalp_type") == "L2_OFI_SCALP":
                gain *= float(pos.get("leverage") or 1) * (-1 if pos.get("side") == "SHORT" else 1)
            pos["unrealized_pnl_usd"] = round(cost * gain, 2)
            pos["current_value_usd"] = round(cost + pos["unrealized_pnl_usd"], 2)


def atomic_write_json(path, state):
    refresh_position_marks(state)
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.portfolio-', dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(state, handle, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def publish_portfolio_state(path, state):
    """Publish disk first, then the optional shared-memory mirror under caller's lock.

    Custom portfolios must not overwrite the single default portfolio mirror.
    Dashboard and FreqUI readers use the authoritative disk snapshot.
    """
    # Apply the same rolling history limit to supervisor and websocket writers.
    if len(state.get("trade_log", [])) > 300:
        state["trade_log"] = state["trade_log"][-300:]
    atomic_write_json(path, state)
    if os.path.realpath(path) == DEFAULT_STATE_PATH and os.path.isdir("/dev/shm"):
        try:
            atomic_write_json(SHM_STATE_PATH, state)
        except OSError:
            logging.getLogger(__name__).warning("Portfolio saved to disk; shared-memory mirror failed", exc_info=True)


def portfolio_transaction(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with portfolio_lock(self.state_path):
            self.state = self._load_or_init_state()
            return method(self, *args, **kwargs)
    return wrapped


def realtime_transaction(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with portfolio_lock(self.state_path, blocking=False) as acquired:
            if acquired:
                return method(self, *args, **kwargs)
    return wrapped
