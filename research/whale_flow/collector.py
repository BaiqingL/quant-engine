"""Read-only confirmed-swap observer, independent of the trading daemon.

Run from the repository root with ``python3 -m research.whale_flow.collector``.
All RPC requests are reads. Polling coverage, delays, missing outcomes and parser
rejections are retained; observing a transaction does not authorize an order.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
from email.utils import parsedate_to_datetime
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import signal
import select
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib

from .parser import ParseError, parse_transaction
from .storage import Journal
from .study import WhaleStudy

SCHEMA_VERSION = 1
SIGNATURE_LIMIT = 50
MAX_PENDING_TRANSACTIONS = 256
FOLLOW_UP_SECONDS = 120.0
POLL_SECONDS = 10.0
TRANSACTION_EXPIRY_SECONDS = 90.0
RPC_METHODS = frozenset({"getSignaturesForAddress", "getTransaction"})
ACTIVE_LOOP_SECONDS = 0.25
IDLE_LOOP_SECONDS = 1.0
MIN_RPC_INTERVAL_SECONDS = 1.0
HELPER_INTERVAL_SECONDS = 2.0


def collection_interval(pending_markets):
    """Sample local availability promptly without increasing provider request rates."""
    return ACTIVE_LOOP_SECONDS if pending_markets else IDLE_LOOP_SECONDS


def load_values(path: Path) -> dict[str, str]:
    """Read simple dotenv/credential files without executing shell content."""
    values = {}
    if path.exists():
        for raw in path.read_text().splitlines():
            if "=" in raw and not raw.lstrip().startswith("#"):
                key, value = raw.split("=", 1)
                values[key.strip()] = value.strip().strip("\"'")
    return values


def finite(value, default=0.0):
    return float(value) if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) else default


def read_json(request, timeout=4.0):
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("response_size_limit")
    def checked_float(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("nonfinite_json")
        return result
    return json.loads(data, parse_float=checked_float,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite_json")))


def error_kind(exc: Exception) -> str:
    # Exceptions can contain provider URLs with secrets. Persist types/codes only.
    if isinstance(exc, urllib.error.HTTPError):
        return f"http_{exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return "network_error"
    return type(exc).__name__


class RpcReader:
    def __init__(self, endpoint: str, fallbacks=()):
        self.endpoints = list(dict.fromkeys((endpoint, *fallbacks)))
        self.available_at = [0.0] * len(self.endpoints)
        self.failures = [0] * len(self.endpoints)
        self.preferred = 0

    def call(self, task: dict) -> dict:
        method = task["method"]
        if method not in RPC_METHODS:
            raise ValueError("RPC method is not a permitted read")
        started = time.time()
        ready = [i for i in range(len(self.endpoints)) if self.available_at[i] <= started]
        if not ready:
            return {"error": "rpc_backoff", "retry_after_epoch": min(self.available_at),
                    "request_started_at_epoch": started, "received_at_epoch": started}
        index = self.preferred if self.preferred in ready else ready[0]
        request = urllib.request.Request(
            self.endpoints[index],
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": task["params"]}).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "defi-whale-research/1"},
        )
        try:
            response = read_json(request)
            if not isinstance(response, dict):
                raise ValueError("invalid_rpc_response")
            if response.get("error"):
                code = response["error"].get("code") if isinstance(response["error"], dict) else None
                self.failed(index, started)
                return {"error": "rpc_error", "rpc_code": code if isinstance(code, int) else None,
                        "provider_index": index, "request_started_at_epoch": started,
                        "retry_after_epoch": min(self.available_at), "received_at_epoch": time.time()}
            if "result" not in response:
                raise ValueError("missing_rpc_result")
            self.failures[index] = 0
            self.available_at[index] = 0.0
            self.preferred = index
            return {"result": response["result"], "provider_index": index, "request_started_at_epoch": started,
                    "received_at_epoch": time.time()}
        except Exception as exc:
            retry_seconds = 0.0
            if isinstance(exc, urllib.error.HTTPError):
                try:
                    retry_seconds = float(exc.headers.get("Retry-After", "0"))
                except (ValueError, TypeError, AttributeError):
                    try:
                        retry_seconds = parsedate_to_datetime(exc.headers["Retry-After"]).timestamp() - started
                    except (ValueError, TypeError, KeyError, AttributeError):
                        pass
                if exc.code in (401, 403):
                    retry_seconds = max(retry_seconds, 300.0)
            self.failed(index, started, retry_seconds)
            return {"error": error_kind(exc), "provider_index": index, "request_started_at_epoch": started,
                    "retry_after_epoch": min(self.available_at),
                    "received_at_epoch": time.time()}

    def failed(self, index, now, retry_seconds=0.0):
        self.failures[index] += 1
        delay = min(120.0, 5.0 * 2 ** min(self.failures[index] - 1, 5))
        if math.isfinite(retry_seconds) and retry_seconds > 0:
            delay = max(delay, min(retry_seconds, 3600.0))
        self.available_at[index] = now + delay


def market_key(pool: str, token: str) -> str:
    return pool + ":" + token


def supported_market(row):
    candidate, quote = row.get("candidate", {}), row.get("quote") or {}
    fee = quote.get("trade_fee_bps")
    return (candidate.get("chain") == "solana"
            and quote.get("pool_address") == candidate.get("pool_address")
            and quote.get("token_address") == candidate.get("token_address")
            and quote.get("execution_liquidity_supported") is True
            and type(fee) in (int, float) and math.isfinite(fee) and 0 <= fee < 10000
            and finite(quote.get("price_usd")) > 0 and finite(quote.get("liquidity_usd")) > 0)


def compact_snapshot(snapshot: dict) -> dict:
    """Exclude account balances and unrelated telemetry from research storage."""
    keys = ("schema_version", "captured_at_epoch", "release_revision", "candidate_scope", "mode",
            "latest_solana_slot", "sensor", "candidates", "research_cohort")
    return {key: snapshot[key] for key in keys if key in snapshot}


def pack_input(record):
    """Losslessly compress large public RPC/snapshot payloads, retaining headers."""
    field = {"input_snapshot": "snapshot", "input_followup": "snapshot", "input_rpc": "response",
             "input_policy_panel": "response"}.get(record.get("kind"))
    if field is None:
        return record
    raw = json.dumps(record[field], separators=(",", ":"), allow_nan=False).encode()
    if len(raw) < 1024:
        return record
    stored = {k: v for k, v in record.items() if k != field}
    stored.update(payload_field=field, payload_encoding="zlib+base64",
                  payload_data=base64.b64encode(zlib.compress(raw)).decode())
    return stored


def unpack_input(record):
    if "payload_encoding" not in record:
        return record
    if record["payload_encoding"] != "zlib+base64" or record.get("payload_field") not in {"snapshot", "response"}:
        raise ValueError("invalid_journal_payload_encoding")
    decoder = zlib.decompressobj()
    raw = decoder.decompress(base64.b64decode(record["payload_data"], validate=True), 8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024 or not decoder.eof or decoder.unused_data:
        raise ValueError("invalid_or_oversized_journal_payload")
    restored = {k: v for k, v in record.items() if k not in {"payload_field", "payload_encoding", "payload_data"}}
    restored[record["payload_field"]] = json.loads(raw)
    return restored


class Observer:
    def __init__(self, journal: Journal, max_markets: int = 8, revision: str = "working-tree", *, policy_panel=False):
        self.journal = journal
        self.max_markets = max_markets
        self.observer_revision = revision
        self.study = WhaleStudy()
        self.policy_panel = None
        self.markets = {}
        self.jobs = {}
        self.latest_snapshot = {}
        self.last_input_id = None
        self.last_snapshot_recorded = 0.0
        self.last_rpc_kind = "transaction"
        self.counts = {}
        self.last_errors = {}
        self.started_at_epoch = time.time()
        self.last_snapshot_received = 0.0
        self.last_checkpoint_monotonic = float("-inf")
        saved = journal.load_checkpoint()
        if saved:
            if saved.get("collector_schema_version") != SCHEMA_VERSION:
                raise ValueError("unsupported_collector_checkpoint")
            self.study = WhaleStudy.from_state(saved["study"])
            if saved.get("policy_panel_state") is not None:
                from research.policy_panel.study import PolicyPanel
                self.policy_panel = PolicyPanel.from_state(saved["policy_panel_state"])
            for name in ("markets", "jobs", "latest_snapshot", "last_input_id", "counts", "last_errors",
                         "last_snapshot_recorded", "last_snapshot_received", "started_at_epoch"):
                if name in saved:
                    setattr(self, name, saved[name])
        # Old code omits unknown checkpoint fields. A separate atomic anchor
        # survives rollback and retains the original cutoff and lifetime counts.
        # If retention removed its cursor, fail explicitly rather than inventing
        # a fresh experiment or silently accepting an incomplete reconstruction.
        panel_recovered_to_tail = False
        if self.policy_panel is None:
            anchor = journal.load_checkpoint(namespace="policy-panel")
            if anchor is not None:
                from research.policy_panel.study import PolicyPanel
                if anchor.get("anchor_version") != 1 or "last_input_id" not in anchor:
                    raise ValueError("invalid_policy_panel_anchor")
                self.policy_panel = PolicyPanel.from_state(anchor["state"])
                cursor = anchor["last_input_id"]
                if cursor is not None and journal.get(cursor) is None:
                    raise ValueError("incomplete_policy_panel_recovery_pruned_cursor")
                for record in journal.iter_records(after_id=cursor):
                    if record.get("kind") == "input_policy_panel":
                        self.apply_policy_panel(unpack_input(record))
                    elif record.get("kind") == "input_timer":
                        for output in self.policy_panel.advance(record["received_at_epoch"]):
                            self.emit(output)
                panel_recovered_to_tail = True
            elif saved and self.last_input_id:
                records = journal.iter_records()
                try:
                    for record in records:
                        if record.get("kind") == "input_policy_panel":
                            raise ValueError("incomplete_policy_panel_recovery_missing_anchor")
                        if record["id"] == self.last_input_id:
                            break
                finally:
                    records.close()
        # A crash after journal fsync but before checkpoint must preserve the
        # original detection time and replay the input, not rediscover it later.
        for record in journal.iter_records(after_id=self.last_input_id):
            if record.get("kind", "").startswith("input_"):
                self.apply(record, recovering=True, recover_policy_panel=not panel_recovered_to_tail)
        if policy_panel and self.policy_panel is None:
            from research.policy_panel.study import PolicyPanel
            self.policy_panel = PolicyPanel(registration_cutoff_epoch=time.time())
            self.apply({"id": "policy-registration:" + uuid.uuid4().hex,
                "kind": "input_policy_registration", "received_at_epoch": time.time(),
                "registration_cutoff_epoch": self.policy_panel.registration_cutoff_epoch})

    def count(self, name):
        self.counts[name] = self.counts.get(name, 0) + 1

    def emit(self, record):
        record = dict(record)
        if "id" not in record and "record_id" in record:
            record["id"] = record["record_id"]
        record.setdefault("schema_version", SCHEMA_VERSION)
        record.setdefault("observer_revision", self.observer_revision)
        self.journal.append(record)

    def diagnostic(self, record, reason, **extra):
        self.count(reason)
        self.emit({"id": record["id"] + ":" + reason, "kind": "coverage",
                   "observed_at_epoch": record["received_at_epoch"], "reason": reason, **extra})

    def pending_markets(self):
        return self.study.pending_markets()

    def apply_policy_panel(self, record):
        # Use a field understood by older journal decoders so a code rollback
        # can skip this unknown input without making the journal unreadable.
        if self.policy_panel is None:
            from research.policy_panel.study import PolicyPanel
            self.policy_panel = PolicyPanel(registration_cutoff_epoch=record["registration_cutoff_epoch"])
        revision = self.study_revision(record["release_revision"], record)
        revision += "|policy:" + record["helper_sha256"]
        for output in self.policy_panel.observe(record["response"], record["received_at_epoch"], revision):
            self.emit(output)

    def study_revision(self, daemon_revision, record):
        observer_revision = record.get("observer_revision", self.observer_revision)
        return f"{daemon_revision}|observer:{observer_revision}"

    def update_markets(self, snapshot, now):
        pending = set(self.pending_markets())
        candidates = snapshot.get("candidates", [])
        live_keys = set()
        for row in candidates:
            candidate = row.get("candidate", {})
            pool, token = candidate.get("pool_address"), candidate.get("token_address")
            if candidate.get("chain") != "solana" or not pool or not token:
                continue
            key = market_key(pool, token)
            live_keys.add(key)
            if key in self.markets:
                self.markets[key]["last_shortlisted_at_epoch"] = now
                self.markets[key]["candidate"] = candidate
        for key, market in list(self.markets.items()):
            pair = (market["candidate"]["pool_address"], market["candidate"]["token_address"])
            has_jobs = any(job["market"] == key for job in self.jobs.values())
            if key not in live_keys and now - market["last_shortlisted_at_epoch"] > FOLLOW_UP_SECONDS and pair not in pending and not has_jobs:
                del self.markets[key]
        # Selection is deterministic and uses availability at observation time,
        # never subsequent returns. Existing cohort members are not displaced.
        for row in sorted(candidates, key=lambda row: row.get("candidate", {}).get("pool_address", "")):
            if not supported_market(row):
                continue
            candidate = row.get("candidate", {})
            pool, token = candidate.get("pool_address"), candidate.get("token_address")
            if candidate.get("chain") != "solana" or not pool or not token:
                continue
            key = market_key(pool, token)
            if key not in self.markets and len(self.markets) < self.max_markets:
                self.markets[key] = {"candidate": candidate, "head": None,
                    "bootstrapped": False, "head_slot": 0,
                    "last_polled_at_epoch": 0.0, "last_shortlisted_at_epoch": now,
                    "joined_at_epoch": now}

    def apply(self, record, recovering=False, *, recover_policy_panel=True):
        if recovering:
            record = unpack_input(record)
        kind, now = record["kind"], record["received_at_epoch"]
        if not recovering:
            # A duplicate input from retry uses its original timestamp/payload.
            existing = self.journal.get(record["id"])
            if existing is not None:
                return
            else:
                self.emit(pack_input(record))
        if kind in {"input_snapshot", "input_followup"}:
            snapshot = record["snapshot"]
            if kind == "input_snapshot":
                self.latest_snapshot = snapshot
                self.last_snapshot_received = now
                self.last_snapshot_recorded = now
                self.update_markets(snapshot, now)
            study_snapshot = {**snapshot, "release_revision": self.study_revision(snapshot["release_revision"], record)}
            for output in self.study.observe_snapshot(study_snapshot, received_at_epoch=now):
                self.emit(output)
        elif kind == "input_rpc":
            self.apply_rpc(record)
        elif kind == "input_policy_panel" and recover_policy_panel:
            # Native outputs are durable inputs. Recovery must never rerun old
            # classifications with a newer helper or move the registration date.
            self.apply_policy_panel(record)
        elif kind == "input_policy_registration" and recover_policy_panel and self.policy_panel is None:
            from research.policy_panel.study import PolicyPanel
            self.policy_panel = PolicyPanel(registration_cutoff_epoch=record["registration_cutoff_epoch"])
        elif kind == "input_timer":
            for output in self.study.advance(now):
                self.emit(output)
            if self.policy_panel is not None and recover_policy_panel:
                for output in self.policy_panel.advance(now):
                    self.emit(output)
            for key, job in list(self.jobs.items()):
                if now - job["first_seen_at_epoch"] > TRANSACTION_EXPIRY_SECONDS:
                    self.diagnostic({**record, "id": record["id"] + ":" + key}, "transaction_fetch_expired", signature=job["signature"], market=job["market"])
                    del self.jobs[key]
        elif kind == "input_error":
            self.last_errors[record["component"]] = {"at_epoch": now, "error": record["error"]}
            self.count(record["component"] + "_error")
        self.last_input_id = record["id"]
        if not recovering and time.monotonic() - self.last_checkpoint_monotonic >= 30:
            self.checkpoint()

    def apply_rpc(self, record):
        task, response = record["task"], record["response"]
        now = record["received_at_epoch"]
        key = task["market"]
        if response.get("error") == "rpc_backoff":
            self.count("rpc_backoff")
            return
        self.count("rpc_requests")
        if response.get("error"):
            self.last_errors["rpc"] = {"at_epoch": now, "error": response["error"], "rpc_code": response.get("rpc_code")}
            self.count("rpc_error")
            if task["method"] == "getTransaction" and task["job_id"] in self.jobs:
                self.jobs[task["job_id"]]["next_attempt_at_epoch"] = now + 15.0
            return
        self.count("rpc_successes")
        self.count("provider_" + str(response.get("provider_index", "unknown")) + "_successes")
        result = response.get("result")
        if task["method"] == "getSignaturesForAddress":
            market = self.markets.get(key)
            if market is None:
                return
            market["last_polled_at_epoch"] = now
            if not isinstance(result, list):
                self.diagnostic(record, "invalid_signature_response")
                return
            rows = [r for r in result if isinstance(r, dict) and isinstance(r.get("signature"), str)]
            # Cold starts establish a high-water mark; historical transactions
            # are not silently presented as newly observable live signals.
            if not market.get("bootstrapped", False):
                market["bootstrapped"] = True
                market["head"] = rows[0]["signature"] if rows else None
                market["head_slot"] = finite(rows[0].get("slot")) if rows else 0
                self.diagnostic(record, "market_bootstrap", market=key, skipped_existing=len(rows))
                return
            if not rows:
                return
            if finite(rows[0].get("slot")) < market.get("head_slot", 0):
                self.diagnostic(record, "signature_watermark_regressed", market=key)
                return
            if len(rows) >= SIGNATURE_LIMIT:
                self.diagnostic(record, "signature_window_truncated", market=key, limit=SIGNATURE_LIMIT)
            head = market["head"]
            market["head"] = rows[0]["signature"]
            market["head_slot"] = finite(rows[0].get("slot"))
            for row in reversed(rows):
                sig = row["signature"]
                if sig == head or row.get("err") is not None:
                    continue
                job_id = sig + "@" + key
                if job_id in self.jobs:
                    continue
                if len(self.jobs) >= MAX_PENDING_TRANSACTIONS:
                    self.diagnostic({**record, "id": record["id"] + ":" + sig}, "transaction_queue_full", market=key, signature=sig)
                    continue
                self.jobs[job_id] = {"signature": sig, "market": key,
                    "pool_address": market["candidate"]["pool_address"],
                    "token_address": market["candidate"]["token_address"],
                    "first_seen_at_epoch": now, "next_attempt_at_epoch": now,
                    "signature_slot": row.get("slot"), "block_time": row.get("blockTime")}
            return
        job = self.jobs.get(task["job_id"])
        if job is None:
            return
        if result is None:
            job["next_attempt_at_epoch"] = now + 5.0
            self.diagnostic(record, "transaction_unavailable", signature=job["signature"])
            return
        try:
            event = parse_transaction(result, pool_address=job["pool_address"], token_address=job["token_address"])
            if event["signature"] != job["signature"]:
                raise ValueError("transaction_signature_mismatch")
        except ParseError as exc:
            self.diagnostic(record, "parser_rejected", signature=job["signature"], parser_reason=exc.reason)
        except (ValueError, KeyError, TypeError):
            self.diagnostic(record, "invalid_transaction", signature=job["signature"])
        else:
            self.count("parsed_swaps")
            event["signature_first_seen_at_epoch"] = job["first_seen_at_epoch"]
            event["decoded_at_epoch"] = now
            revision = self.study_revision(self.latest_snapshot.get("release_revision", "unknown"), record)
            for output in self.study.observe_event(event, received_at_epoch=now, release_revision=revision):
                self.emit(output)
        del self.jobs[task["job_id"]]

    def next_task(self, now):
        jobs = sorted(((k, j) for k, j in self.jobs.items() if j["next_attempt_at_epoch"] <= now),
                      key=lambda item: (item[1]["first_seen_at_epoch"], item[0]))
        polls = sorted(((k, m) for k, m in self.markets.items() if now - m["last_polled_at_epoch"] >= POLL_SECONDS
                        and now - m["last_shortlisted_at_epoch"] <= FOLLOW_UP_SECONDS),
                       key=lambda item: (item[1]["last_polled_at_epoch"], item[0]))
        if jobs and (not polls or self.last_rpc_kind == "signatures"):
            key, job = jobs[0]
            self.last_rpc_kind = "transaction"
            return {"method": "getTransaction", "market": job["market"], "job_id": key,
                    "params": [job["signature"], {"commitment": "confirmed", "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}]}
        if polls:
            key, market = polls[0]
            self.last_rpc_kind = "signatures"
            market["last_polled_at_epoch"] = now
            options = {"commitment": "confirmed", "limit": SIGNATURE_LIMIT}
            if market["head"]:
                options["until"] = market["head"]
            return {"method": "getSignaturesForAddress", "market": key,
                    "params": [market["candidate"]["pool_address"], options]}
        return None

    def checkpoint(self):
        if self.policy_panel is not None:
            self.journal.checkpoint({"anchor_version": 1,
                "last_input_id": self.last_input_id, "state": self.policy_panel.to_state()},
                namespace="policy-panel")
        self.journal.checkpoint({"collector_schema_version": SCHEMA_VERSION,
            "observer_revision": self.observer_revision, "mode": "SHADOW_RESEARCH_ONLY",
            "updated_at_epoch": time.time(), "started_at_epoch": self.started_at_epoch,
            "study": self.study.to_state(), "summary": self.study.summary(),
            "policy_panel_state": self.policy_panel.to_state() if self.policy_panel is not None else None,
            "policy_panel_summary": self.policy_panel.summary() if self.policy_panel is not None else None,
            "markets": self.markets, "jobs": self.jobs, "latest_snapshot": self.latest_snapshot,
            "last_input_id": self.last_input_id, "counts": self.counts, "last_errors": self.last_errors,
            "last_snapshot_received": self.last_snapshot_received,
            "last_snapshot_recorded": self.last_snapshot_recorded,
            "coverage": {"max_markets": self.max_markets, "poll_seconds": POLL_SECONDS,
                "signature_page_limit": SIGNATURE_LIMIT, "follow_up_seconds": FOLLOW_UP_SECONDS,
                "scope": "bounded security-shortlisted, identified execution-supported pools with verified fees at admission; incomplete confirmed-transaction polling"}})
        self.last_checkpoint_monotonic = time.monotonic()


def credentials(root, path):
    values = {**load_values(root / ".env"), **os.environ, **load_values(path)}
    user = values.get("USERNAME", values.get("DASHBOARD_USERNAME", "admin"))
    password = values.get("PASSWORD", values.get("DASHBOARD_PASSWORD", ""))
    if not password:
        raise ValueError("dashboard_credentials_missing")
    return "Basic " + base64.b64encode((user + ":" + password).encode()).decode()


def dashboard_snapshot(url, auth):
    for attempt in range(3):
        try:
            return compact_snapshot(read_json(urllib.request.Request(url, headers={"Authorization": auth}), timeout=2.0))
        except urllib.error.HTTPError as exc:
            if exc.code != 503 or attempt == 2:
                raise
            # Retry only the local transient publication boundary. Never reuse
            # an old snapshot or bypass a financial-validation/persistence block.
            time.sleep(0.05 * (attempt + 1))


def followup_snapshot(observer, rows, sensor, requested_revision, current_revision, received_at, *, source_error):
    """A completed public quote may finish during a transient dashboard 503.

    Preserve the helper's actual FX observation, omit all security approvals,
    and require a recent primary snapshot plus unchanged on-disk daemon release.
    This does not renew primary freshness or admit new collection markets.
    """
    primary = observer.latest_snapshot
    primary_captured = finite(primary.get("source_snapshot_captured_at_epoch", primary.get("captured_at_epoch")))
    if (source_error != "http_503" or not rows or primary.get("mode") != "PAPER"
            or not requested_revision or requested_revision != current_revision
            or requested_revision != primary.get("release_revision")
            or not 0 <= received_at - primary_captured < 5.0
            or not 0 <= received_at - observer.last_snapshot_received < 5.0):
        return None
    return {
        "schema_version": SCHEMA_VERSION, "captured_at_epoch": received_at,
        "release_revision": requested_revision, "mode": "PAPER",
        "candidate_scope": "existing study follow-up; primary snapshot unavailable",
        "candidates": [],
        "research_cohort": [{"candidate": row["candidate"], "quote": row["quote"],
                             "security_check": None} for row in rows],
        "sensor": dict(sensor),
        "source_snapshot_available": False,
        "source_snapshot_error": source_error,
        "source_snapshot_captured_at_epoch": primary_captured,
        "source_snapshot_received_at_epoch": observer.last_snapshot_received,
    }


def cohort_quote_rows(quotes, candidates):
    """Keep valid identified helper rows and report malformed/unrequested rows."""
    requested = {(c["pool_address"], c["token_address"]): c for c in candidates}
    rows, rejected = [], 0
    for quote in quotes:
        if not isinstance(quote, dict):
            rejected += 1
            continue
        pool, token = quote.get("pool_address"), quote.get("token_address")
        if not isinstance(pool, str) or not isinstance(token, str):
            rejected += 1
            continue
        candidate = requested.get((pool, token))
        if candidate is None:
            rejected += 1
            continue
        rows.append({"candidate": candidate, "quote": quote, "security_check": None})
    return rows, rejected


class QuoteBridge:
    """Use the native oracle for bounded follow-up markets outside discovery."""
    def __init__(self, binary: Path, root: Path, endpoint: str):
        self.binary, self.root, self.endpoint = binary, root, endpoint
        self.process = None

    def close(self):
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = None

    def fetch(self, candidates, sensor):
        if not candidates:
            return {"quotes": [], "completed_at_epoch": time.time()}
        try:
            if self.process is None or self.process.poll() is not None:
                self.close()
                self.process = subprocess.Popen([str(self.binary)], cwd=self.root,
                    env={**os.environ, "WHALE_RPC_URL": self.endpoint},
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            request = {"candidates": candidates, "conversion": {
                "price_usd": sensor.get("sol_mid_px_usd") or 0.0,
                "observed_at_epoch": sensor.get("updated_at_epoch") or 0.0}}
            self.process.stdin.write(json.dumps(request, allow_nan=False).encode() + b"\n")
            self.process.stdin.flush()
            readable, _, _ = select.select([self.process.stdout], [], [], 12)
            if not readable:
                raise TimeoutError("quote_bridge_timeout")
            raw = self.process.stdout.readline(128 * 1024)
            if not raw.endswith(b"\n"):
                raise ValueError("quote_bridge_framing")
            response = json.loads(raw)
            if not isinstance(response, dict) or not isinstance(response.get("quotes"), list):
                raise ValueError("quote_bridge_response")
            return response
        except Exception as exc:
            self.close()
            return {"quotes": [], "error": error_kind(exc), "completed_at_epoch": time.time()}


class PolicyBridge:
    """Bounded local arithmetic only; the native helper performs no network I/O."""
    TIMEOUT_SECONDS = 2.0
    def __init__(self, binary: Path, root: Path):
        self.binary, self.root = binary, root
        self.process = None
        self.helper_sha256 = ""

    def close(self):
        process = self.process
        QuoteBridge.close(self)
        if process is not None:
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()

    def exchange(self, request):
        # A readable pipe can contain only a partial line. Bound both writes and
        # reads by one deadline rather than blocking in readline after select.
        deadline = time.monotonic() + self.TIMEOUT_SECONDS
        pending = memoryview(request)
        output = bytearray()
        while pending or not output.endswith(b"\n"):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("policy_bridge_timeout")
            readable, writable, _ = select.select(
                [] if pending else [self.process.stdout],
                [self.process.stdin] if pending else [], [], remaining)
            if writable:
                try:
                    written = os.write(self.process.stdin.fileno(), pending)
                except BlockingIOError:
                    continue
                if written <= 0:
                    raise OSError("policy_bridge_closed")
                pending = pending[written:]
            if readable:
                try:
                    chunk = os.read(self.process.stdout.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    raise OSError("policy_bridge_closed")
                output.extend(chunk)
                if len(output) > 2 * 1024 * 1024 or b"\n" in output[:-1]:
                    raise ValueError("policy_bridge_framing")
        return output

    def fetch(self, request):
        try:
            raw = json.dumps(request, allow_nan=False).encode() + b"\n"
            if len(raw) > 1024 * 1024:
                raise ValueError("policy_request_too_large")
            if self.process is None or self.process.poll() is not None:
                self.close()
                self.helper_sha256 = hashlib.sha256(self.binary.read_bytes()).hexdigest()
                self.process = subprocess.Popen([str(self.binary)], cwd=self.root,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TZ": "UTC"},
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    bufsize=0)
                os.set_blocking(self.process.stdin.fileno(), False)
                os.set_blocking(self.process.stdout.fileno(), False)
            raw = self.exchange(raw)
            response = json.loads(raw)
            if (not isinstance(response, dict) or response.get("schema_version") != 1
                    or not isinstance(response.get("rows"), list)
                    or len(response["rows"]) > 128):
                raise ValueError("policy_bridge_response")
            if not response.get("error") and (
                    response.get("requested_rows") != len(request["rows"])
                    or len(response["rows"]) != len(request["rows"])
                    or response.get("evaluated_at_epoch") != request["received_at_epoch"]
                    or any(not isinstance(row, dict) for row in response["rows"])):
                raise ValueError("policy_bridge_response_identity")
            return response
        except Exception as exc:
            self.close()
            return {"error": error_kind(exc)}


def observe_policy_panel(observer, bridge, snapshot, *, primary_available):
    if bridge is None:
        return
    # Preserve the engine's primary quote/features for entry classification.
    # Cohort helper quotes can mark or liquidate a sample, never open one.
    rows = [{**row, "allow_entry": True} for row in snapshot.get("candidates", [])]
    rows += [{**row, "allow_entry": False, "security_check": None}
             for row in snapshot.get("research_cohort", [])]
    if len(rows) > 128:
        observer.apply({"id": "error:" + uuid.uuid4().hex, "kind": "input_error",
                        "received_at_epoch": time.time(), "component": "policy_panel",
                        "error": "row_limit", "rows": len(rows)})
        return
    decisions = bridge.fetch({"received_at_epoch": time.time(),
                              "latest_solana_slot": snapshot.get("latest_solana_slot"),
                              "sensor": snapshot.get("sensor", {}), "rows": rows})
    received = time.time()
    if decisions.get("error"):
        observer.apply({"id": "error:" + uuid.uuid4().hex, "kind": "input_error",
                        "received_at_epoch": received, "component": "policy_panel",
                        "error": decisions["error"]})
        return
    if primary_available:
        decisions["shortlisted_markets"] = [[r["candidate"]["pool_address"], r["candidate"]["token_address"]]
                                             for r in snapshot.get("candidates", [])]
    observer.apply({"id": "policy:" + uuid.uuid4().hex, "kind": "input_policy_panel",
                    "received_at_epoch": received, "release_revision": snapshot["release_revision"],
                    "registration_cutoff_epoch": observer.policy_panel.registration_cutoff_epoch,
                    "helper_sha256": bridge.helper_sha256, "response": decisions})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--data-dir", type=Path, default=Path("data/whale-research"))
    parser.add_argument("--credentials-file", type=Path)
    parser.add_argument("--dashboard-url", default="http://127.0.0.1:8080/api/research")
    parser.add_argument("--max-markets", type=int, default=8)
    parser.add_argument("--max-bytes", type=int, default=4 * 1024 ** 3)
    parser.add_argument("--retention-days", type=int, default=7)
    parser.add_argument("--duration", type=float, default=0.0, help="0 runs until stopped")
    parser.add_argument("--rpc-interval", type=float, default=1.0)
    parser.add_argument("--quote-helper", type=Path)
    parser.add_argument("--policy-panel", action="store_true", help="Record the registered longer-horizon research panel; no orders")
    parser.add_argument("--policy-helper", type=Path)
    args = parser.parse_args(argv)
    if not 1 <= args.max_markets <= 16 or not math.isfinite(args.rpc_interval) or args.rpc_interval < MIN_RPC_INTERVAL_SECONDS:
        parser.error("max-markets must be 1..16 and rpc-interval at least 1 second")
    root = args.root.resolve()
    values = {**load_values(root / ".env"), **os.environ}
    endpoint = values.get("WHALE_RPC_URL") or values.get("HELIUS_FRANKFURT_RPC_URL")
    if not endpoint:
        key = values.get("HELIUS_API_KEY")
        endpoint = "https://mainnet.helius-rpc.com/?api-key=" + key if key else values.get("SOLANA_RPC_URL", "https://solana-rpc.publicnode.com")
    if urllib.parse.urlparse(endpoint).scheme not in ("http", "https"):
        parser.error("RPC endpoint must use HTTP(S)")
    auth = credentials(root, args.credentials_file or root / ".dashboard_credentials")
    revision_path = root / "WHALE_RELEASE_REVISION"
    revision = revision_path.read_text().strip() if revision_path.exists() else "working-tree"
    rpc = RpcReader(endpoint, ("https://api.mainnet-beta.solana.com", "https://solana-rpc.publicnode.com"))
    helper_path = args.quote_helper or root / "rust_core/target/release/research_quote"
    bridge = QuoteBridge(helper_path, root, endpoint) if helper_path.is_file() else None
    policy_path = args.policy_helper or root / "rust_core/target/release/research_policy"
    if args.policy_panel and not policy_path.is_file():
        parser.error("policy panel requires the native research_policy helper")
    policy_bridge = PolicyBridge(policy_path, root) if args.policy_panel else None
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    deadline = time.monotonic() + args.duration if args.duration > 0 else float("inf")
    with Journal(args.data_dir, retention_days=args.retention_days, max_bytes=args.max_bytes) as journal, ThreadPoolExecutor(max_workers=2) as executor:
        observer = Observer(journal, args.max_markets, revision, policy_panel=args.policy_panel)
        future, task, last_rpc_request = None, None, float("-inf")
        rpc_retry_after_epoch = 0.0
        last_prune = 0.0
        quote_future, quote_candidates, quote_revision = None, [], None
        quote_sensor = {}
        cohort_rows = []
        cohort_revision = None
        last_quote_request = float("-inf")
        while not stopping and time.monotonic() < deadline:
            cycle_started = time.monotonic()
            now = time.time()
            snapshot = None
            snapshot_error = None
            try:
                snapshot = dashboard_snapshot(args.dashboard_url, auth)
                if not isinstance(snapshot.get("candidates"), list) or snapshot.get("mode") != "PAPER" or not snapshot.get("release_revision"):
                    raise ValueError("invalid_research_snapshot")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                snapshot = None
                snapshot_error = error_kind(exc)
                observer.apply({"id": "error:" + uuid.uuid4().hex, "kind": "input_error",
                                "received_at_epoch": time.time(), "component": "snapshot", "error": snapshot_error})
            # Drain completed helper work even when the primary API is in its
            # transient publication boundary. A failure still remains recorded.
            helper_completed = quote_future is not None and quote_future.done()
            if helper_completed:
                quote_response = quote_future.result()
                if quote_response.get("error"):
                    observer.apply({"id": "error:" + uuid.uuid4().hex, "kind": "input_error",
                                    "received_at_epoch": time.time(), "component": "cohort_quote",
                                    "error": quote_response["error"]})
                cohort_rows, rejected_quotes = cohort_quote_rows(quote_response["quotes"], quote_candidates)
                if rejected_quotes:
                    observer.apply({"id": "error:" + uuid.uuid4().hex, "kind": "input_error",
                                    "received_at_epoch": time.time(), "component": "cohort_quote",
                                    "error": "invalid_quote_rows", "rejected_quote_rows": rejected_quotes})
                cohort_revision = quote_revision
                quote_future = None
            if snapshot is None and helper_completed:
                try:
                    current_revision = (root / "RELEASE_REVISION").read_text().strip()
                except OSError:
                    current_revision = None
                received = time.time()
                followup = followup_snapshot(observer, cohort_rows, quote_sensor,
                                             quote_revision, current_revision, received,
                                             source_error=snapshot_error)
                if followup is not None:
                    observer.apply({"id": "followup:" + uuid.uuid4().hex, "kind": "input_followup",
                                    "received_at_epoch": received, "snapshot": followup})
                    observe_policy_panel(observer, policy_bridge, followup, primary_available=False)
            if snapshot is not None:
                received = time.time()
                if cohort_revision != snapshot["release_revision"]:
                    cohort_rows = []
                if cohort_rows:
                    snapshot["source_snapshot_captured_at_epoch"] = snapshot["captured_at_epoch"]
                    snapshot["captured_at_epoch"] = received
                    snapshot["research_cohort"] = cohort_rows
                # Even an idle capture can admit a newly supported quote for an
                # unchanged candidate list. Persist it before dependent RPCs so
                # crash replay keeps the original bootstrap and detection time.
                observer.apply({"id": "snapshot:" + uuid.uuid4().hex, "kind": "input_snapshot",
                                "received_at_epoch": received, "snapshot": snapshot})
                observe_policy_panel(observer, policy_bridge, snapshot, primary_available=True)
                current = {(r["candidate"]["pool_address"], r["candidate"]["token_address"]) for r in snapshot["candidates"]}
                if bridge and quote_future is None and time.monotonic() - last_quote_request >= HELPER_INTERVAL_SECONDS:
                    pending_markets = set(observer.pending_markets())
                    quote_candidates = [m["candidate"] for m in observer.markets.values()
                        if (m["candidate"]["pool_address"], m["candidate"]["token_address"]) not in current
                        or (m["candidate"]["pool_address"], m["candidate"]["token_address"]) in pending_markets]
                    if quote_candidates:
                        active_endpoint = rpc.endpoints[rpc.preferred]
                        if bridge.endpoint != active_endpoint:
                            bridge.close()
                            bridge.endpoint = active_endpoint
                        quote_revision = snapshot["release_revision"]
                        quote_sensor = dict(snapshot.get("sensor", {}))
                        last_quote_request = time.monotonic()
                        quote_future = executor.submit(bridge.fetch, quote_candidates, quote_sensor)
            if future is not None and future.done():
                response = future.result()
                observer.apply({"id": "rpc:" + uuid.uuid4().hex, "kind": "input_rpc", "task": task,
                                "received_at_epoch": time.time(), "response": response})
                future = task = None
                if response.get("error") and finite(response.get("retry_after_epoch")) > time.time():
                    rpc_retry_after_epoch = max(rpc_retry_after_epoch, response["retry_after_epoch"])
            now = time.time()
            if (observer.pending_markets() or observer.jobs
                    or observer.policy_panel is not None and observer.policy_panel.has_pending()):
                observer.apply({"id": "timer:" + uuid.uuid4().hex, "kind": "input_timer", "received_at_epoch": now})
            now = time.time()
            if (future is None and time.monotonic() - last_rpc_request >= args.rpc_interval
                    and now >= rpc_retry_after_epoch and now - observer.last_snapshot_received < 5):
                task = observer.next_task(now)
                if task:
                    last_rpc_request = time.monotonic()
                    future = executor.submit(rpc.call, task)
            if now - last_prune >= 60:
                journal.prune()
                observer.checkpoint()
                last_prune = now
            time.sleep(max(0.0, collection_interval(observer.pending_markets()) - (time.monotonic() - cycle_started)))
        observer.checkpoint()
        print(json.dumps({"mode": "SHADOW_RESEARCH_ONLY", "counts": observer.counts,
                          "summary": observer.study.summary()}, allow_nan=False))
    if bridge:
        bridge.close()
    if policy_bridge:
        policy_bridge.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never print exception text, which may include credentials or URLs.
        print(json.dumps({"fatal": error_kind(exc)}), flush=True)
        raise SystemExit(1) from None
