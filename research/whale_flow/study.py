"""Prospective, cost-adjusted event study of observed completed swaps.

This module never places an order. It studies a fixed $100 hypothetical purchase
after a decoded buy becomes available to the observer. It cannot establish what
could have been traded before that observation. The first fresh quote whose
observation time is after detection starts the holding horizon, not block time.

The 1% quote-reserve classification and 60-second accumulation window are fixed
research choices, not calibrated trading thresholds. Cohorts overlap, markets
can be dependent, and missing endpoints can be informative. This is not a
portfolio backtest: capacity, intervening stops/security exits and hypothetical
market feedback are omitted. USD returns include conversion-currency changes.

The cost approximation and cent rounding mirror rust_core/src/hft_engine.rs
estimate_net_liquidation_value_usd_with_fee, including its zero proceeds floor.
It is not an exact protocol/integer swap simulator.
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
import hashlib
import json
import math
from typing import Any


STUDY_VERSION = "whale-flow-v1"
STATE_VERSION = 1
WSOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
# Preserve the Rust ledger's separate additions at floating-point cent ties.
# The nominal fixed-cost policy remains $0.20 per leg.
TIP_USD_EACH_LEG = 0.18
NETWORK_FEE_USD_EACH_LEG = 0.02
POLICY = {
    "horizons_seconds": [10, 30, 60],
    "notional_usd": 100.0,
    "entry_wait_seconds": 5.0,
    "endpoint_tolerance_seconds": 2.0,
    "quote_max_age_seconds": 3.5,
    "security_max_age_seconds": 60.0,
    "large_buy_quote_reserve_fraction": 0.01,
    "accumulation_window_seconds": 60.0,
    "accumulation_minimum_buys": 2,
    "accumulation_net_quote_reserve_fraction": 0.01,
    "slippage_bps_each_leg": 18.0,
    "fixed_cost_usd_each_leg": 0.20,
    "chronological_block_seconds": 300,
    "dedup_retention_seconds": 86400.0,
    "chronological_block_retention_seconds": 7 * 86400.0,
    "retained_release_segments": 128,
    "maintenance_interval_seconds": 60.0,
}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _positive(value: Any) -> float | None:
    result = _number(value)
    return result if result is not None and result > 0.0 else None


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def round2(value: float) -> float:
    """Rust f64::round semantics, rather than Python's ties-to-even round."""
    scaled = value * 100.0
    if not math.isfinite(scaled):
        return value
    return math.copysign(math.floor(abs(scaled) + 0.5), scaled) / 100.0


def _identity(*parts: Any) -> str:
    return hashlib.sha256(
        json.dumps(parts, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _event_key(event: dict) -> str:
    return _identity(event["signature"], event["pool_address"])


def _market(event: dict) -> str:
    return _identity(event["pool_address"], event["token_address"])


def _numeric_quote(quote: Any) -> Any:
    if not isinstance(quote, dict):
        return quote
    out = dict(quote)
    for field in ("price_usd", "liquidity_usd", "trade_fee_bps", "updated_at_epoch"):
        out[field] = _number(out.get(field))
    return out


def _quote_error(quote: Any, event: dict, captured_at: float, received_at: float) -> str | None:
    if not isinstance(quote, dict):
        return "quote_unavailable"
    if (quote.get("pool_address") != event["pool_address"]
            or quote.get("token_address") != event["token_address"]):
        return "quote_identity_mismatch"
    if quote.get("execution_liquidity_supported") is not True:
        return "unsupported_execution_liquidity"
    fee = _number(quote.get("trade_fee_bps"))
    if fee is None or not 0.0 <= fee < 10000.0:
        return "missing_or_invalid_fee"
    slot = quote.get("slot")
    if isinstance(slot, bool) or not isinstance(slot, int) or slot < max(1, event["slot"]):
        return "quote_precedes_swap_slot"
    observed = _positive(quote.get("updated_at_epoch"))
    if observed is None or observed > captured_at or captured_at > received_at:
        return "quote_time_invalid_or_future"
    if received_at - observed > POLICY["quote_max_age_seconds"]:
        return "quote_stale"
    if (_positive(quote.get("price_usd")) is None
            or _positive(quote.get("liquidity_usd")) is None):
        return "quote_price_or_liquidity_invalid"
    if quote.get("source") not in {
        "SOLANA_RPC_SNAPSHOT", "YELLOWSTONE_TRANSACTION", "PROCESSED_POOL_OBSERVATION"
    }:
        return "quote_source_unsupported"
    return None


def _fx_price(event: dict, snapshot: dict, received_at: float) -> float | None:
    if event["quote_mint"] == USDC_MINT:
        # Same nominal-USDC conversion convention as the current paper engine.
        return 1.0
    if event["quote_mint"] != WSOL_MINT:
        return None
    sensor = snapshot.get("sensor")
    if not isinstance(sensor, dict):
        return None
    observed = _positive(sensor.get("updated_at_epoch"))
    captured = _positive(snapshot.get("captured_at_epoch"))
    if (observed is None or captured is None or observed > captured
            or not 0.0 <= received_at - observed <= POLICY["quote_max_age_seconds"]):
        return None
    return _positive(sensor.get("sol_mid_px_usd"))


class WhaleStudy:
    """Deterministic state machine; callers durably journal inputs and outputs.

    Methods return JSON-safe records with deterministic ``record_id`` values.
    Persist ``to_state()`` atomically together with the collector's input cursor;
    journal writers should deduplicate record IDs if a crash requires replay.
    Event signatures are also deduplicated here for 24 hours. The collector must
    maintain its durable transaction cursor across longer restarts.
    """

    def __init__(self) -> None:
        self.revision: str | None = None
        self.segment = 0
        self.last_clock: float | None = None
        self.last_prune_epoch: float | None = None
        self.seen: dict[str, float] = {}
        self.flows: list[dict] = []
        self.waiting: dict[str, dict] = {}
        self.pending: dict[str, dict] = {}
        self.blocked_until: dict[str, float] = {}
        self.counters: Counter = Counter()
        self.metrics: dict[str, dict] = {}

    def _record(self, kind: str, key: str, now: float, **payload: Any) -> dict:
        return {
            "record_id": _identity(STUDY_VERSION, kind, key),
            "kind": kind,
            "study_version": STUDY_VERSION,
            "recorded_at_epoch": now,
            **payload,
        }

    def _clock(self, now: Any) -> float | None:
        checked = _positive(now)
        if checked is None or (self.last_clock is not None and checked < self.last_clock):
            self.counters["invalid_or_regressed_clock"] += 1
            return None
        self.last_clock = checked
        if (self.last_prune_epoch is None
                or checked - self.last_prune_epoch >= POLICY["maintenance_interval_seconds"]):
            self.seen = {key: stamp for key, stamp in self.seen.items()
                         if checked - stamp <= POLICY["dedup_retention_seconds"]}
            self.flows = [flow for flow in self.flows
                          if checked - flow["received_at_epoch"] <= POLICY["accumulation_window_seconds"]]
            self.blocked_until = {key: stamp for key, stamp in self.blocked_until.items()
                                  if stamp >= checked}
            self._prune_metrics(checked)
            self.last_prune_epoch = checked
        return checked

    def _prune_metrics(self, now: float) -> None:
        oldest_segment = max(1, self.segment - POLICY["retained_release_segments"] + 1)
        cutoff = now - POLICY["chronological_block_retention_seconds"]
        kept = {}
        for key, metric in self.metrics.items():
            block = metric["chronological_block_epoch"]
            if metric["release_segment"] < oldest_segment:
                self.counters["pruned_revision_metric_groups"] += 1
            elif block is not None and block + POLICY["chronological_block_seconds"] < cutoff:
                self.counters["pruned_chronological_metric_groups"] += 1
            else:
                kept[key] = metric
        self.metrics = kept

    def _revision(self, revision: Any, now: float) -> list[dict] | None:
        if not _text(revision) or revision == "unknown":
            self.counters["invalid_revision"] += 1
            return None
        if revision == self.revision:
            return []
        output = []
        for key, item in list(self.waiting.items()):
            output.append(self._missing_entry(key, item, now, "release_changed"))
        for key, sample in list(self.pending.items()):
            output.append(self._finish(key, sample, now, "release_changed"))
        self.waiting.clear()
        self.pending.clear()
        self.flows.clear()
        self.blocked_until.clear()
        self.segment += 1
        self.revision = revision
        self._prune_metrics(now)
        self.counters["release_segments"] += 1
        return output

    def observe_event(self, event: dict, received_at_epoch: float,
                      release_revision: str) -> list[dict]:
        now = self._clock(received_at_epoch)
        if now is None:
            return []
        output = self._revision(release_revision, now)
        if output is None:
            return []
        output.extend(self._expire(now))
        required = ("signature", "pool_address", "token_address", "quote_mint")
        if (not isinstance(event, dict)
                or any(not _text(event.get(field)) for field in required)
                or event.get("direction") not in {"buy", "sell"}
                or isinstance(event.get("slot"), bool)
                or not isinstance(event.get("slot"), int) or event["slot"] <= 0
                or _positive(event.get("pool_quote_amount")) is None
                or _positive(event.get("token_amount")) is None
                or _positive(event["pool_quote_amount"]) > 2**64
                or _positive(event["token_amount"]) > 2**64
                or (event.get("trader") is not None and not _text(event["trader"]))):
            self.counters["invalid_events"] += 1
            return output
        key = _event_key(event)
        if key in self.seen:
            self.counters["duplicate_events"] += 1
            return output
        # Store only normalized inputs required by the evaluator. Unknown parser
        # metadata cannot introduce NaN into state or leak through record output.
        flow = {
            **{field: event[field] for field in required},
            "slot": event["slot"],
            "direction": event["direction"],
            "trader": event.get("trader"),
            "pool_quote_amount": _positive(event["pool_quote_amount"]),
            "token_amount": _positive(event["token_amount"]),
            "block_time": _number(event.get("block_time")),
            "received_at_epoch": now,
        }
        if flow["block_time"] is not None and flow["block_time"] > now:
            self.counters["invalid_future_event_block_time"] += 1
            return output
        self.seen[key] = now
        self.flows.append(flow)
        self.counters["observed_" + flow["direction"] + "s"] += 1
        output.append(self._record(
            "observed_flow", key, now, event_id=key, event=deepcopy(flow),
            release_revision=self.revision, release_segment=self.segment,
            block_to_detection_seconds=(now - flow["block_time"]
                                        if flow["block_time"] is not None else None),
        ))
        if flow["direction"] == "buy":
            # Freeze the contemporaneously known wallet history. Events learned
            # after this detection cannot retrospectively classify this buy.
            history = [old for old in self.flows
                       if flow["trader"] is not None
                       and old["trader"] == flow["trader"]
                       and old["pool_address"] == flow["pool_address"]
                       and old["quote_mint"] == flow["quote_mint"]
                       and 0 <= now - old["received_at_epoch"] <= POLICY["accumulation_window_seconds"]]
            self.waiting[key] = {
                "event": flow,
                "release_revision": self.revision,
                "release_segment": self.segment,
                "entry_deadline": now + POLICY["entry_wait_seconds"],
                "last_entry_rejection": "quote_unavailable",
                "prior_observed_buy_count": sum(old["direction"] == "buy" for old in history),
                "prior_observed_sell_count": sum(old["direction"] == "sell" for old in history),
                "observed_net_quote_amount_60s": sum(
                    old["pool_quote_amount"] * (1 if old["direction"] == "buy" else -1)
                    for old in history
                ) if flow["trader"] is not None else None,
            }
        return output

    def observe_snapshot(self, snapshot: dict,
                         received_at_epoch: float | None = None) -> list[dict]:
        if not isinstance(snapshot, dict):
            self.counters["invalid_snapshots"] += 1
            return []
        captured = _positive(snapshot.get("captured_at_epoch"))
        now = self._clock(received_at_epoch if received_at_epoch is not None else captured)
        if now is None:
            return []
        if captured is None or captured > now or snapshot.get("mode") != "PAPER":
            self.counters["invalid_snapshots"] += 1
            return self._expire(now)
        output = self._revision(snapshot.get("release_revision"), now)
        if output is None:
            return self._expire(now)
        output.extend(self._expire(now))
        self.counters["snapshots"] += 1
        by_market: dict[str, dict] = {}
        # Follow-up rows have the same envelope as candidates. When a shortlist
        # and cohort row duplicate a pool, prefer the newest observation, never
        # an arbitrary first occurrence of a stale quote.
        for field in ("candidates", "research_cohort"):
            rows = snapshot.get(field, [])
            if not isinstance(rows, list):
                self.counters["invalid_snapshot_rows"] += 1
                continue
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("candidate"), dict):
                    continue
                candidate = row["candidate"]
                if not _text(candidate.get("pool_address")) or not _text(candidate.get("token_address")):
                    continue
                market = _market(candidate)
                existing = by_market.get(market)
                def stamp(value: dict | None) -> float:
                    quote = value.get("quote") if value is not None else None
                    return (_number(quote.get("updated_at_epoch")) or 0.0) if isinstance(quote, dict) else 0.0
                if existing is None or stamp(row) > stamp(existing):
                    by_market[market] = row

        # Resolve existing endpoints before admitting new starts at this time.
        for key, sample in list(self.pending.items()):
            if now < sample["due_at_epoch"]:
                continue
            row = by_market.get(_market(sample["event"]))
            quote = _numeric_quote(row.get("quote") if row else None)
            error = _quote_error(quote, sample["event"], captured, now)
            if error is None and quote["updated_at_epoch"] < sample["due_at_epoch"]:
                error = "quote_precedes_horizon"
            if error is None and quote["slot"] < sample["entry_quote"]["slot"]:
                error = "quote_slot_regressed"
            if error is not None:
                sample["last_endpoint_rejection"] = error
                continue
            outcome = self._liquidation(sample, quote)
            if outcome is None:
                sample["last_endpoint_rejection"] = "nonfinite_cost_calculation"
                continue
            output.append(self._finish(key, sample, now, None, quote, outcome))
            del self.pending[key]

        for key, item in list(self.waiting.items()):
            row = by_market.get(_market(item["event"]))
            quote = _numeric_quote(row.get("quote") if row else None)
            error = _quote_error(quote, item["event"], captured, now)
            if error is None and quote["updated_at_epoch"] < item["event"]["received_at_epoch"]:
                error = "quote_precedes_detection"
            if error is not None:
                item["last_entry_rejection"] = error
                continue
            entry = self._entry(quote)
            if entry is None:
                item["last_entry_rejection"] = "nonfinite_cost_calculation"
                continue
            features = self._features(item, quote, snapshot, now)
            security = row.get("security_check")
            security_at = _positive(security.get("checked_at_epoch")) if isinstance(security, dict) else None
            security_approved = (
                isinstance(security, dict) and security.get("is_safe") is True
                and security.get("token_address") == item["event"]["token_address"]
                and security_at is not None
                and 0.0 <= now - security_at <= POLICY["security_max_age_seconds"]
            )
            for horizon in POLICY["horizons_seconds"]:
                sample_key = _identity(key, item["release_segment"], horizon)
                overlap_key = _identity(item["release_segment"], _market(item["event"]), horizon)
                if self.blocked_until.get(overlap_key, 0.0) > now:
                    self.counters["overlapping_starts_skipped"] += 1
                    for cohort in features["cohorts"]:
                        self.counters["overlapping_" + cohort + "_starts_skipped"] += 1
                    output.append(self._record(
                        "study_skipped", sample_key, now, event_id=key,
                        horizon_seconds=horizon, reason="overlapping_market_horizon",
                        release_revision=self.revision, release_segment=self.segment,
                        features=deepcopy(features),
                        detection_to_observation_seconds=now - item["event"]["received_at_epoch"],
                    ))
                    continue
                sample = {
                    "sample_id": sample_key,
                    "event_id": key,
                    "event": deepcopy(item["event"]),
                    "release_revision": item["release_revision"],
                    "release_segment": item["release_segment"],
                    "horizon_seconds": horizon,
                    "entry_at_epoch": now,
                    "entry_quote": self._quote_fields(quote),
                    "due_at_epoch": now + horizon,
                    "deadline_epoch": now + horizon + POLICY["endpoint_tolerance_seconds"],
                    "entry": entry,
                    "features": features,
                    "last_endpoint_rejection": "quote_unavailable",
                }
                self.blocked_until[overlap_key] = sample["deadline_epoch"]
                self.pending[sample_key] = sample
                self._metric(sample, "selected")
                output.append(self._record(
                    "study_start", sample_key, now, **deepcopy(sample),
                    detection_to_entry_seconds=now - item["event"]["received_at_epoch"],
                    security_approved_at_entry=security_approved,
                    security_checked_at_epoch=security_at,
                ))
            del self.waiting[key]
        return output

    @staticmethod
    def _quote_fields(quote: dict) -> dict:
        return {key: quote[key] for key in (
            "pool_address", "token_address", "price_usd", "liquidity_usd",
            "trade_fee_bps", "updated_at_epoch", "slot", "source",
        )}

    @staticmethod
    def _entry(quote: dict) -> dict | None:
        notional = POLICY["notional_usd"]
        effective = quote["price_usd"] * (
            1.0 + 2.0 * notional / quote["liquidity_usd"]
            + POLICY["slippage_bps_each_leg"] / 10000.0
        )
        fee = round2(notional * quote["trade_fee_bps"] / 10000.0
                     + TIP_USD_EACH_LEG + NETWORK_FEE_USD_EACH_LEG)
        if not math.isfinite(effective) or effective <= 0.0 or not math.isfinite(fee):
            return None
        return {"notional_usd": notional, "effective_price_usd": effective, "fee_usd": fee}

    @staticmethod
    def _features(item: dict, quote: dict, snapshot: dict, now: float) -> dict:
        fx = _fx_price(item["event"], snapshot, now)
        quote_usd = item["event"]["pool_quote_amount"] * fx if fx is not None else None
        if quote_usd is not None and not math.isfinite(quote_usd):
            quote_usd = None
        reserve = quote["liquidity_usd"] / 2.0
        ratio = quote_usd / reserve if quote_usd is not None and reserve > 0 else None
        if ratio is not None and not math.isfinite(ratio):
            ratio = None
        net_quote = item["observed_net_quote_amount_60s"]
        net_usd = net_quote * fx if net_quote is not None and fx is not None else None
        if net_usd is not None and not math.isfinite(net_usd):
            net_usd = None
        net_fraction = net_usd / reserve if net_usd is not None and reserve > 0 else None
        if net_fraction is not None and not math.isfinite(net_fraction):
            net_fraction = None
        large = ratio >= POLICY["large_buy_quote_reserve_fraction"] if ratio is not None else None
        repeated = (item["prior_observed_buy_count"] >= POLICY["accumulation_minimum_buys"]
                    and net_fraction >= POLICY["accumulation_net_quote_reserve_fraction"]
                    if net_fraction is not None else None)
        cohorts = ["all_buys"]
        if large:
            cohorts.append("large_buy")
        if repeated:
            cohorts.append("repeated_accumulation")
        return {
            "valuation_basis": "entry_observation_liquidity_and_fx; not historical execution USD",
            "pool_quote_amount_usd_at_observation": quote_usd,
            "quote_usd_price_at_observation": fx,
            "pool_quote_reserve_usd_at_observation": reserve,
            "buy_quote_reserve_fraction": ratio,
            "large_buy": large,
            "trader_attributed": item["event"]["trader"] is not None,
            "observed_buy_count_60s_including_current": item["prior_observed_buy_count"],
            "observed_sell_count_60s": item["prior_observed_sell_count"],
            "observed_net_quote_amount_60s": net_quote,
            "observed_net_quote_usd_60s": net_usd,
            "observed_net_quote_reserve_fraction_60s": net_fraction,
            "repeated_accumulation": repeated,
            "cohorts": cohorts,
        }

    @staticmethod
    def _liquidation(sample: dict, quote: dict, *, slippage_bps: float | None = None) -> dict | None:
        # The registered whale/panel studies retain their original default.
        # Separate execution diagnostics can explicitly declare a stress regime.
        slippage = POLICY["slippage_bps_each_leg"] if slippage_bps is None else _number(slippage_bps)
        if slippage is None or not 0 <= slippage < 10000:
            return None
        entry = sample["entry"]
        notional = entry["notional_usd"]
        price_return = (quote["price_usd"] - entry["effective_price_usd"]) / entry["effective_price_usd"]
        gross = notional * (1.0 + price_return)
        denominator = quote["liquidity_usd"] + 2.0 * gross
        if not math.isfinite(gross) or not math.isfinite(denominator) or denominator <= 0:
            return None
        impact = 2.0 * gross / denominator
        costs = round2(gross * (quote["trade_fee_bps"] / 10000.0 + impact
                               + slippage / 10000.0)
                       + TIP_USD_EACH_LEG + NETWORK_FEE_USD_EACH_LEG)
        # Match the ledger's realized-PnL-first cent rounding exactly, including
        # binary floating-point ties; rounding proceeds first can differ by 1c.
        exit_pnl = round2(max(gross - costs, 0.0) - notional)
        proceeds = round2(notional + exit_pnl)
        pnl = round2(exit_pnl - entry["fee_usd"])
        mark = (quote["price_usd"] / sample["entry_quote"]["price_usd"] - 1.0) * 10000.0
        result = {
            "mark_return_bps": mark,
            "net_return_bps_on_notional": pnl / notional * 10000.0,
            "net_return_bps_on_committed_cash": pnl / (notional + entry["fee_usd"]) * 10000.0,
            "net_pnl_usd": pnl,
            "exit_proceeds_usd": proceeds,
            "entry_recorded_cost_usd": entry["fee_usd"],
            "exit_recorded_cost_usd": costs,
            "entry_impact_and_slippage_in_price": True,
        }
        return result if all(math.isfinite(value) for value in result.values()) else None

    def _metric(self, sample: dict, status: str, result: dict | None = None) -> None:
        block = int(sample["entry_at_epoch"] // POLICY["chronological_block_seconds"]) * POLICY["chronological_block_seconds"]
        for cohort in sample["features"]["cohorts"]:
            for period in ("total", str(block)):
                key = json.dumps([sample["release_revision"], sample["release_segment"],
                                  sample["horizon_seconds"], cohort, period], separators=(",", ":"))
                metric = self.metrics.setdefault(key, {
                    "release_revision": sample["release_revision"],
                    "release_segment": sample["release_segment"],
                    "horizon_seconds": sample["horizon_seconds"], "cohort": cohort,
                    "chronological_block_epoch": None if period == "total" else block,
                    "selected": 0, "labeled": 0, "missing": 0, "positive_net": 0,
                    "sum_net_pnl_usd": 0.0, "sum_mark_return_bps": 0.0,
                    "sum_net_return_bps_on_notional": 0.0,
                })
                metric[status] += 1
                if result is not None:
                    metric["positive_net"] += int(result["net_pnl_usd"] > 0)
                    for field in ("net_pnl_usd", "mark_return_bps", "net_return_bps_on_notional"):
                        metric["sum_" + field] += result[field]

    def _finish(self, key: str, sample: dict, now: float, missing_reason: str | None,
                quote: dict | None = None, result: dict | None = None) -> dict:
        self._metric(sample, "labeled" if result is not None else "missing", result)
        self.counters["labeled" if result is not None else "missing_endpoints"] += 1
        return self._record(
            "study_outcome", key, now, sample_id=key, event_id=sample["event_id"],
            release_revision=sample["release_revision"], release_segment=sample["release_segment"],
            horizon_seconds=sample["horizon_seconds"], entry_at_epoch=sample["entry_at_epoch"],
            due_at_epoch=sample["due_at_epoch"], status="labeled" if result is not None else "missing",
            missing_reason=missing_reason,
            last_endpoint_rejection=sample["last_endpoint_rejection"] if result is None else None,
            endpoint_delay_seconds=now - sample["due_at_epoch"] if result is not None else None,
            exit_quote=self._quote_fields(quote) if quote is not None else None,
            cohorts=sample["features"]["cohorts"], result=result,
        )

    def _missing_entry(self, key: str, item: dict, now: float, reason: str) -> dict:
        self.counters["missing_entries"] += 1
        return self._record(
            "study_entry_missing", _identity(key, item["release_segment"]), now,
            event_id=key, release_revision=item["release_revision"], release_segment=item["release_segment"],
            reason=reason, last_entry_rejection=item["last_entry_rejection"],
            received_at_epoch=item["event"]["received_at_epoch"], result=None,
        )

    def _expire(self, now: float) -> list[dict]:
        output = []
        for key, item in list(self.waiting.items()):
            if now > item["entry_deadline"]:
                output.append(self._missing_entry(key, item, now, "entry_window_elapsed"))
                del self.waiting[key]
        for key, sample in list(self.pending.items()):
            if now > sample["deadline_epoch"]:
                output.append(self._finish(key, sample, now, "endpoint_window_elapsed"))
                del self.pending[key]
        return output

    def advance(self, now_epoch: float) -> list[dict]:
        now = self._clock(now_epoch)
        return self._expire(now) if now is not None else []

    def pending_markets(self) -> set[tuple[str, str]]:
        """Pool/token identities needing follow-up quotes, including entry waits."""
        return {
            (item["event"]["pool_address"], item["event"]["token_address"])
            for item in [*self.waiting.values(), *self.pending.values()]
        }

    def summary(self, include_blocks: bool = False) -> dict:
        """Aggregate status by default; optional recent five-minute block detail.

        Aggregate metrics cover up to the latest 128 contiguous release segments;
        chronological blocks are kept seven days. Old raw records follow the
        collector's separate storage retention policy. None is a lifetime claim.
        """
        metrics = []
        for metric in self.metrics.values():
            if not include_blocks and metric["chronological_block_epoch"] is not None:
                continue
            out = deepcopy(metric)
            count = metric["labeled"]
            for field in ("net_pnl_usd", "mark_return_bps", "net_return_bps_on_notional"):
                out["mean_" + field] = metric["sum_" + field] / count if count else None
            metrics.append(out)
        return {
            "study_version": STUDY_VERSION, "policy": deepcopy(POLICY),
            "release_revision": self.revision, "release_segment": self.segment,
            "counters": dict(self.counters), "pending_entries": len(self.waiting),
            "pending_endpoints": len(self.pending), "metrics": metrics,
            "chronological_blocks_included": include_blocks,
            "metric_scope": "Aggregate metrics for latest 128 release segments; chronological blocks retained 7 days",
            "interpretation": "Descriptive opportunity study; overlapping cohorts and dependent markets; not a portfolio backtest or significance estimate",
        }

    def to_state(self) -> dict:
        state = {
            "state_version": STATE_VERSION, "study_version": STUDY_VERSION,
            "policy": deepcopy(POLICY), "revision": self.revision,
            "segment": self.segment, "last_clock": self.last_clock,
            "last_prune_epoch": self.last_prune_epoch,
            "seen": self.seen, "flows": self.flows, "waiting": self.waiting,
            "pending": self.pending, "blocked_until": self.blocked_until,
            "counters": dict(self.counters), "metrics": self.metrics,
        }
        return json.loads(json.dumps(state, allow_nan=False))

    @classmethod
    def from_state(cls, state: dict) -> "WhaleStudy":
        if (not isinstance(state, dict) or state.get("state_version") != STATE_VERSION
                or state.get("study_version") != STUDY_VERSION or state.get("policy") != POLICY):
            raise ValueError("Incompatible whale study checkpoint")
        checked = json.loads(json.dumps(state, allow_nan=False))
        required_dicts = ("seen", "waiting", "pending", "blocked_until", "counters", "metrics")
        if (any(not isinstance(checked.get(key), dict) for key in required_dicts)
                or not isinstance(checked.get("flows"), list)
                or isinstance(checked.get("segment"), bool)
                or not isinstance(checked.get("segment"), int) or checked["segment"] < 0
                or (checked.get("revision") is not None and not _text(checked["revision"]))
                or (checked.get("last_clock") is not None and _positive(checked["last_clock"]) is None)
                or (checked.get("last_prune_epoch") is not None
                    and (_positive(checked["last_prune_epoch"]) is None
                         or checked.get("last_clock") is None
                         or checked["last_prune_epoch"] > checked["last_clock"]))):
            raise ValueError("Malformed whale study checkpoint")
        for key in ("seen", "blocked_until"):
            if any(_positive(value) is None for value in checked[key].values()):
                raise ValueError("Malformed whale study checkpoint clock")
        for value in checked["counters"].values():
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("Malformed whale study checkpoint counters")
        def valid_flow(flow):
            return (
                isinstance(flow, dict)
                and all(_text(flow.get(key)) for key in
                        ("signature", "pool_address", "token_address", "quote_mint"))
                and flow.get("direction") in {"buy", "sell"}
                and isinstance(flow.get("slot"), int) and not isinstance(flow["slot"], bool)
                and flow["slot"] > 0
                and _positive(flow.get("pool_quote_amount")) is not None
                and _positive(flow.get("token_amount")) is not None
                and (flow.get("trader") is None or _text(flow["trader"]))
                and _positive(flow.get("received_at_epoch")) is not None
                and checked["last_clock"] is not None
                and flow["received_at_epoch"] <= checked["last_clock"]
            )

        def valid_count(value):
            return isinstance(value, int) and not isinstance(value, bool) and value >= 0

        # Treat nested state as internal, versioned data. Check required shape so
        # truncated files fail during restoration rather than in the live loop.
        for flow in checked["flows"]:
            if not valid_flow(flow):
                raise ValueError("Malformed whale study checkpoint flow")
        for item in checked["waiting"].values():
            if (not isinstance(item, dict) or not valid_flow(item.get("event"))
                    or _positive(item.get("entry_deadline")) is None
                    or item["entry_deadline"] != item["event"]["received_at_epoch"] + POLICY["entry_wait_seconds"]
                    or item.get("release_revision") != checked["revision"]
                    or item.get("release_segment") != checked["segment"]
                    or not _text(item.get("last_entry_rejection"))
                    or not valid_count(item.get("prior_observed_buy_count"))
                    or not valid_count(item.get("prior_observed_sell_count"))
                    or "observed_net_quote_amount_60s" not in item
                    or (item["observed_net_quote_amount_60s"] is not None
                        and _number(item["observed_net_quote_amount_60s"]) is None)):
                raise ValueError("Malformed whale study checkpoint entry")
        for sample in checked["pending"].values():
            if (not isinstance(sample, dict) or not valid_flow(sample.get("event"))
                    or not isinstance(sample.get("features"), dict)
                    or not isinstance(sample["features"].get("cohorts"), list)
                    or not sample["features"]["cohorts"]
                    or not all(_text(value) for value in sample["features"]["cohorts"])
                    or sample["features"]["cohorts"][0] != "all_buys"
                    or not set(sample["features"]["cohorts"]) <= {"all_buys", "large_buy", "repeated_accumulation"}
                    or not isinstance(sample.get("entry_quote"), dict)
                    or not isinstance(sample.get("entry"), dict)
                    or _positive(sample.get("deadline_epoch")) is None
                    or _positive(sample.get("entry_at_epoch")) is None
                    or sample.get("horizon_seconds") not in POLICY["horizons_seconds"]
                    or sample["entry_at_epoch"] < sample["event"]["received_at_epoch"]
                    or sample["entry_at_epoch"] > checked["last_clock"]
                    or sample.get("due_at_epoch") != sample["entry_at_epoch"] + sample["horizon_seconds"]
                    or sample["deadline_epoch"] != sample["due_at_epoch"] + POLICY["endpoint_tolerance_seconds"]
                    or sample.get("release_revision") != checked["revision"]
                    or sample.get("release_segment") != checked["segment"]
                    or not _text(sample.get("last_endpoint_rejection"))
                    or not _text(sample.get("sample_id")) or not _text(sample.get("event_id"))):
                raise ValueError("Malformed whale study checkpoint endpoint")
            quote = {**sample["entry_quote"], "execution_liquidity_supported": True}
            if (_quote_error(quote, sample["event"], sample["entry_at_epoch"], sample["entry_at_epoch"]) is not None
                    or quote["updated_at_epoch"] < sample["event"]["received_at_epoch"]
                    or sample["entry"] != cls._entry(quote)):
                raise ValueError("Malformed whale study checkpoint entry quote")
        for metric in checked["metrics"].values():
            if (not isinstance(metric, dict)
                    or any(not valid_count(metric.get(key)) for key in ("selected", "labeled", "missing", "positive_net"))
                    or metric["selected"] < metric["labeled"] + metric["missing"]
                    or metric["positive_net"] > metric["labeled"]
                    or not isinstance(metric.get("release_segment"), int)
                    or isinstance(metric["release_segment"], bool)
                    or metric["release_segment"] <= 0
                    or (metric.get("chronological_block_epoch") is not None
                        and (not isinstance(metric["chronological_block_epoch"], int)
                             or metric["chronological_block_epoch"] < 0))
                    or any(_number(metric.get("sum_" + key)) is None for key in (
                        "net_pnl_usd", "mark_return_bps", "net_return_bps_on_notional"))):
                raise ValueError("Malformed whale study checkpoint metrics")
        obj = cls()
        for key in ("revision", "segment", "last_clock", "last_prune_epoch", "seen", "flows", "waiting",
                    "pending", "blocked_until", "metrics"):
            setattr(obj, key, checked[key])
        obj.counters = Counter(checked["counters"])
        return obj
