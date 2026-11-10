"""Versioned prospective candidate panel over already-collected observations.

The primary hypothesis is a prior 300-second USD move at least as large as the
modeled flat-price round-trip cost predicting positive 900-second net return.
300/3600-second outcomes and the other frozen cohorts are diagnostics. These
fixed-horizon liquidations are alternatives to the engine's path-dependent exit
policy, not a backtest of its stops, partial exits or portfolio admission.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import hashlib
import json
import math

from research.whale_flow.study import WhaleStudy, _quote_error

POLICY_VERSION = "candidate-policy-panel-v1"
STATE_VERSION = 1
POLICY = {
    "horizons_seconds": [300, 900, 3600],
    "primary_horizon_seconds": 900,
    "primary_cohort": "past_300s_above_cost",
    "notional_usd": 100.0,
    "lookbacks_seconds": [60, 300],
    "reference_tolerance_seconds": 3.5,
    "quote_max_age_seconds": 3.5,
    "endpoint_tolerance_seconds": 2.0,
    "endpoint_basis": "first received fresh executable as-of quote at/after due; source may predate due",
    "above_cost_comparison": "prior USD return_bps >= entry modeled_flat_cost_bps",
    "nonoverlap": "one common start clock per pool/token/horizon across all cohorts",
    "retained_utc_days": 7,
    "retained_release_segments": 16,
}
MAX_HISTORY_MARKETS = 128
MAX_HISTORY_POINTS = 2048
MAX_PENDING = MAX_HISTORY_MARKETS * len(POLICY["horizons_seconds"])
MAX_BLOCKED = MAX_PENDING * 2
MAX_METRIC_GROUPS = 16384
COHORTS = ("all_eligible", "current_signal_before_cost_gate", "current_entry",
           "past_60s_above_cost", "past_300s_above_cost")


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _identity(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":"), sort_keys=True,
                                     allow_nan=False).encode()).hexdigest()


def _market(candidate):
    if not isinstance(candidate, dict):
        return None
    pool, token = candidate.get("pool_address"), candidate.get("token_address")
    if not isinstance(pool, str) or not pool or not isinstance(token, str) or not token:
        return None
    return pool, token


def _market_key(market):
    return json.dumps(market, separators=(",", ":"))


def _fee_bucket(fee):
    return "0_to_30_bps" if fee <= 30 else "over_30_to_100_bps" if fee <= 100 else "over_100_bps"


def _liquidity_bucket(liquidity):
    return "under_500k" if liquidity < 500000 else "500k_to_2m" if liquidity < 2000000 else "2m_or_more"


def _valid_quote(row, now, slot=1):
    market = _market(row.get("candidate"))
    if market is None:
        return "invalid_market"
    quote = row.get("quote")
    # Never trust an IPC result's earlier age check at a later local receipt.
    error = _quote_error(quote, {"pool_address": market[0], "token_address": market[1],
                                 "slot": slot}, now, now)
    return error or row.get("quote_rejection")


def _fresh_security(row, now):
    check = row.get("security_check")
    market = _market(row.get("candidate"))
    stamp = _number(check.get("checked_at_epoch")) if isinstance(check, dict) else None
    return (isinstance(check, dict) and market is not None and check.get("chain") == "solana"
            and check.get("token_address") == market[1] and check.get("is_safe") is True
            and stamp is not None and stamp > 0 and 0 <= now - stamp < 60.0)


def _point(quote):
    return [quote["updated_at_epoch"], quote["price_usd"], quote["slot"],
            quote["liquidity_usd"], quote["trade_fee_bps"]]


class PolicyPanel:
    def __init__(self, registration_cutoff_epoch):
        cutoff = _number(registration_cutoff_epoch)
        if cutoff is None or cutoff <= 0:
            raise ValueError("invalid_policy_panel_registration_cutoff")
        self.registration_cutoff_epoch = cutoff
        self.revision = None
        self.segment = 0
        self.last_clock = None
        self.last_observation_id = None
        self.pending = {}
        self.blocked_until = {}
        self.history = {}
        self.metrics = {}
        self.counters = Counter()
        self.shortlisted_markets = None

    def has_pending(self):
        return bool(self.pending)

    def _record(self, kind, key, now, **payload):
        record_id = "policy-panel:" + _identity(POLICY_VERSION, kind, key)
        return {"id": record_id, "record_id": record_id, "kind": "policy_panel_" + kind,
                "policy_version": POLICY_VERSION, "recorded_at_epoch": now,
                "registration_cutoff_epoch": self.registration_cutoff_epoch, **payload}

    def _clock(self, now):
        now = _number(now)
        if now is None or (self.last_clock is not None and now < self.last_clock):
            self.counters["invalid_or_regressed_clock"] += 1
            return None
        if now < self.registration_cutoff_epoch:
            self.counters["pre_registration_inputs_ignored"] += 1
            return None
        self.last_clock = now
        return now

    def _prune(self, now):
        oldest_day = int(now // 86400) * 86400 - (POLICY["retained_utc_days"] - 1) * 86400
        oldest_segment = max(1, self.segment - POLICY["retained_release_segments"] + 1)
        self.metrics = {key: value for key, value in self.metrics.items()
                        if value["entry_utc_day_epoch"] >= oldest_day
                        and value["release_segment"] >= oldest_segment}
        self.blocked_until = {key: value for key, value in self.blocked_until.items() if value >= now}
        active = {sample["market_key"] for sample in self.pending.values()}
        cutoff = now - max(POLICY["lookbacks_seconds"]) - POLICY["reference_tolerance_seconds"] - POLICY["quote_max_age_seconds"]
        self.history = {key: points for key, points in self.history.items()
                        if points and (points[-1][0] >= cutoff or key in active)}
        for key, points in self.history.items():
            self.history[key] = [point for point in points if point[0] >= cutoff][-MAX_HISTORY_POINTS:]

    def _change_revision(self, revision, now):
        if revision == self.revision:
            return []
        output = [self._finish(key, sample, now, "release_changed")
                  for key, sample in list(self.pending.items())]
        self.pending.clear()
        self.blocked_until.clear()
        self.history.clear()
        self.shortlisted_markets = None
        self.segment += 1
        self.revision = revision
        self.counters["release_segments"] += 1
        self._prune(now)
        output.append(self._record("release", [self.segment, revision, now], now,
                                   release_revision=revision, release_segment=self.segment))
        return output

    def _remember(self, market, quote):
        key = _market_key(market)
        points = self.history.get(key)
        if points is None:
            if len(self.history) >= MAX_HISTORY_MARKETS:
                self.counters["history_market_capacity_rejections"] += 1
                return
            points = self.history[key] = []
        stamp = quote["updated_at_epoch"]
        if points and stamp == points[-1][0] and quote["slot"] >= points[-1][2]:
            # The oracle timestamp is the older of account and FX observations;
            # a newer slot may legitimately retain the same FX timestamp.
            points[-1] = _point(quote)
            self.counters["repeated_or_regressed_source_observations"] += 1
            return
        if points and (stamp <= points[-1][0] or quote["slot"] < points[-1][2]):
            self.counters["repeated_or_regressed_source_observations"] += 1
            return
        points.append(_point(quote))
        del points[:-MAX_HISTORY_POINTS]

    def _features(self, row):
        features = deepcopy(row.get("features") or {})
        quote = row["quote"]
        market = _market(row["candidate"])
        points = self.history.get(_market_key(market), [])
        flat_cost = _number(features.get("modeled_flat_cost_bps"))
        if flat_cost is not None and flat_cost <= 0:
            flat_cost = None
        for seconds in POLICY["lookbacks_seconds"]:
            prefix = f"past_{seconds}s"
            target = quote["updated_at_epoch"] - seconds
            reference = next((point for point in reversed(points) if point[0] <= target), None)
            if reference is not None and target - reference[0] > POLICY["reference_tolerance_seconds"]:
                reference = None
            value = ((quote["price_usd"] / reference[1] - 1.0) * 10000.0) if reference else None
            if value is not None and not math.isfinite(value):
                value = None
            features[prefix + "_return_bps"] = value
            features[prefix + "_reference_observed_at_epoch"] = reference[0] if reference else None
            features[prefix + "_actual_span_seconds"] = quote["updated_at_epoch"] - reference[0] if reference else None
            features[prefix + "_above_cost"] = value >= flat_cost if value is not None and flat_cost is not None else None
            features[prefix + "_return_to_flat_cost_ratio"] = value / flat_cost if value is not None and flat_cost is not None and flat_cost > 0 else None
        features["fee_bucket"] = _fee_bucket(quote["trade_fee_bps"])
        features["liquidity_bucket"] = _liquidity_bucket(quote["liquidity_usd"])
        features["cohorts"] = ["all_eligible"] + [name for name in COHORTS[1:] if features.get(name) is True]
        return features

    def _metric(self, sample, status, result=None):
        for cohort in sample["features"]["cohorts"]:
            fields = {"release_revision": sample["release_revision"], "release_segment": sample["release_segment"],
                      "entry_utc_day_epoch": int(sample["entry_at_epoch"] // 86400) * 86400,
                      "pool_address": sample["pool_address"], "token_address": sample["token_address"],
                      "fee_bucket": sample["features"]["fee_bucket"],
                      "liquidity_bucket": sample["features"]["liquidity_bucket"],
                      "cohort": cohort, "horizon_seconds": sample["horizon_seconds"]}
            key = _identity(fields)
            if key not in self.metrics:
                if status != "selected" or len(self.metrics) >= MAX_METRIC_GROUPS:
                    self.counters["aggregate_capacity_skips"] += 1
                    continue
                self.metrics[key] = {**fields, "selected": 0, "labeled": 0, "missing": 0,
                                     "positive_net": 0, "sum_net_pnl_usd": 0.0,
                                     "sum_net_return_bps_on_notional": 0.0,
                                     "sum_mark_return_bps": 0.0}
            metric = self.metrics[key]
            metric[status] += 1
            if result is not None:
                metric["positive_net"] += int(result["net_pnl_usd"] > 0)
                for name in ("net_pnl_usd", "net_return_bps_on_notional", "mark_return_bps"):
                    metric["sum_" + name] += result[name]

    def _finish(self, key, sample, now, missing_reason=None, quote=None, result=None):
        status = "missing" if missing_reason else "labeled"
        self.counters[status] += 1
        self._metric(sample, status, result)
        coverage = {name: sample[name] for name in (
            "last_seen_at_epoch", "last_valid_quote_received_at_epoch", "last_quote_observed_at_epoch",
            "last_quote_slot",
            "max_observation_gap_seconds", "max_receipt_gap_seconds", "shortlist_loss_at_epoch",
            "last_endpoint_rejection")}
        coverage["max_observation_gap_seconds"] = max(coverage["max_observation_gap_seconds"], now - sample["last_quote_observed_at_epoch"])
        coverage["max_receipt_gap_seconds"] = max(coverage["max_receipt_gap_seconds"], now - sample["last_valid_quote_received_at_epoch"])
        return self._record("outcome", key, now, sample_id=key, status=status,
                            missing_reason=missing_reason, release_revision=sample["release_revision"],
                            release_segment=sample["release_segment"], pool_address=sample["pool_address"],
                            token_address=sample["token_address"], horizon_seconds=sample["horizon_seconds"],
                            entry_at_epoch=sample["entry_at_epoch"], due_at_epoch=sample["due_at_epoch"],
                            endpoint_delay_seconds=now - sample["due_at_epoch"], features=deepcopy(sample["features"]),
                            entry=deepcopy(sample["entry"]), entry_quote=deepcopy(sample["entry_quote"]),
                            exit_quote=WhaleStudy._quote_fields(quote) if quote else None,
                            result=deepcopy(result), **coverage)

    def _expire(self, now):
        output = []
        for key, sample in list(self.pending.items()):
            if now > sample["deadline_epoch"]:
                output.append(self._finish(key, sample, now, "endpoint_window_elapsed"))
                del self.pending[key]
        return output

    def advance(self, now):
        now = self._clock(now)
        if now is None:
            return []
        output = self._expire(now)
        self._prune(now)
        return output

    def observe(self, decisions, received_at, revision):
        if not isinstance(decisions, dict) or not isinstance(decisions.get("rows"), list) or len(decisions["rows"]) > 128:
            raise ValueError("invalid_policy_panel_decisions")
        if not isinstance(revision, str) or not revision or revision == "unknown":
            raise ValueError("invalid_policy_panel_revision")
        evaluated_at = _number(decisions.get("evaluated_at_epoch"))
        if "evaluated_at_epoch" in decisions and (evaluated_at is None or evaluated_at <= 0 or evaluated_at > received_at):
            raise ValueError("invalid_policy_panel_evaluation_time")
        members = decisions.get("shortlisted_markets")
        if "shortlisted_markets" in decisions and (not isinstance(members, list) or len(members) > 128 or any(
                not isinstance(x, (tuple, list)) or len(x) != 2 or any(not isinstance(v, str) or not v for v in x) for x in members)):
            raise ValueError("invalid_policy_panel_shortlist")
        observation_id = _identity(received_at, revision, decisions)
        if observation_id == self.last_observation_id:
            return []
        now = self._clock(received_at)
        if now is None:
            return []
        self.last_observation_id = observation_id
        output = self._change_revision(revision, now)
        output.extend(self._expire(now))
        self._prune(now)
        self.counters["observations"] += 1
        if "shortlisted_markets" in decisions:
            self.shortlisted_markets = {_market_key(tuple(x)) for x in members}
        endpoints, entries, seen_markets, rejected_markets, conflicts = {}, {}, set(), {}, set()
        watermarks = {key: points[-1] for key, points in self.history.items() if points}
        for sample in self.pending.values():
            known = watermarks.get(sample["market_key"])
            point = _point(sample["last_observed_quote"])
            if known is None or (point[0], point[2]) > (known[0], known[2]):
                watermarks[sample["market_key"]] = point
        for row in decisions["rows"]:
            if not isinstance(row, dict) or (market := _market(row.get("candidate"))) is None:
                self.counters["invalid_market_rows"] += 1
                continue
            key = _market_key(market)
            seen_markets.add(key)
            quote_error = _valid_quote(row, now)
            quote = row.get("quote")
            known = watermarks.get(key)
            if quote_error is None and known and (quote["updated_at_epoch"] < known[0] or quote["slot"] < known[2]):
                quote_error = "quote_source_or_slot_regressed"
            if quote_error is None and known and quote["updated_at_epoch"] == known[0] and quote["slot"] == known[2] and _point(quote) != known:
                quote_error = "conflicting_same_source_observation"
            if quote_error is not None:
                self.counters["quote_rejections"] += 1
                rejected_markets[key] = quote_error
                continue
            prior_row = endpoints.get(key)
            if prior_row is not None:
                prior = prior_row["quote"]
                stamp_delta = quote["updated_at_epoch"] - prior["updated_at_epoch"]
                slot_delta = quote["slot"] - prior["slot"]
                if stamp_delta * slot_delta < 0 or (stamp_delta == 0 and slot_delta == 0 and _point(quote) != _point(prior)):
                    conflicts.add(key)
            if key not in endpoints or (quote["updated_at_epoch"], quote["slot"]) > (endpoints[key]["quote"]["updated_at_epoch"], endpoints[key]["quote"]["slot"]):
                endpoints[key] = row
            entry = row.get("entry")
            valid_entry = (isinstance(entry, dict) and entry.get("notional_usd") == POLICY["notional_usd"]
                           and (_number(entry.get("effective_price_usd")) or 0) > 0
                           and _number(entry.get("fee_usd")) is not None and entry["fee_usd"] >= 0)
            if (row.get("control_rejection") is None and valid_entry and row.get("allow_entry", True) is True
                    and _fresh_security(row, now) and key not in entries):
                entries[key] = row
            else:
                self.counters["control_rejections"] += 1
        for key in conflicts:
            endpoints.pop(key, None)
            entries.pop(key, None)
            rejected_markets[key] = "conflicting_batch_observations"
            self.counters["conflicting_batch_observations"] += 1
        for key, row in list(entries.items()):
            newest = endpoints[key]["quote"]
            if newest["updated_at_epoch"] > row["quote"]["updated_at_epoch"] or newest["slot"] > row["quote"]["slot"]:
                del entries[key]
                self.counters["entry_superseded_by_newer_quote"] += 1
        for key, row in endpoints.items():
            self._remember(_market(row["candidate"]), row["quote"])
        for key, sample in list(self.pending.items()):
            market_key = sample["market_key"]
            if self.shortlisted_markets is not None and market_key not in self.shortlisted_markets and sample["shortlist_loss_at_epoch"] is None:
                sample["shortlist_loss_at_epoch"] = now
            if market_key in seen_markets:
                sample["last_seen_at_epoch"] = now
            row = endpoints.get(market_key)
            error = _valid_quote(row, now, sample["last_quote_slot"]) if row else rejected_markets.get(market_key, "quote_unavailable")
            if error is None and row["quote"]["updated_at_epoch"] < sample["last_quote_observed_at_epoch"]:
                error = "quote_source_or_slot_regressed"
            if error is None:
                quote = row["quote"]
                sample["max_observation_gap_seconds"] = max(sample["max_observation_gap_seconds"], now - sample["last_quote_observed_at_epoch"])
                sample["max_receipt_gap_seconds"] = max(sample["max_receipt_gap_seconds"], now - sample["last_valid_quote_received_at_epoch"])
                sample["last_valid_quote_received_at_epoch"] = now
                sample["last_quote_observed_at_epoch"] = max(sample["last_quote_observed_at_epoch"], quote["updated_at_epoch"])
                sample["last_quote_slot"] = quote["slot"]
                sample["last_observed_quote"] = WhaleStudy._quote_fields(quote)
            if now < sample["due_at_epoch"]:
                continue
            if error is not None:
                sample["last_endpoint_rejection"] = error
                continue
            result = WhaleStudy._liquidation(sample, row["quote"])
            if result is None:
                sample["last_endpoint_rejection"] = "nonfinite_cost_calculation"
                continue
            sample["last_endpoint_rejection"] = None
            output.append(self._finish(key, sample, now, quote=row["quote"], result=result))
            del self.pending[key]
        for market_key, row in entries.items():
            if market_key not in self.history:
                self.counters["entry_history_capacity_rejections"] += 1
                continue
            market = _market(row["candidate"])
            features = self._features(row)
            features["classifier_evaluated_at_epoch"] = evaluated_at
            features["classifier_latency_seconds"] = now - evaluated_at if evaluated_at is not None else None
            features["security_checked_at_epoch"] = row["security_check"]["checked_at_epoch"]
            features["security_check_at_entry"] = deepcopy(row["security_check"])
            for horizon in POLICY["horizons_seconds"]:
                clock_key = _identity(self.segment, market, horizon)
                if self.blocked_until.get(clock_key, 0) > now:
                    self.counters["eligible_observations_blocked_by_horizon"] += 1
                    continue
                if len(self.pending) >= MAX_PENDING or (clock_key not in self.blocked_until and len(self.blocked_until) >= MAX_BLOCKED):
                    self.counters["pending_capacity_rejections"] += 1
                    continue
                sample_id = _identity(POLICY_VERSION, self.segment, revision, market, horizon, now)
                quote = row["quote"]
                sample = {"sample_id": sample_id, "market_key": market_key,
                          "pool_address": market[0], "token_address": market[1],
                          "release_revision": revision, "release_segment": self.segment,
                          "horizon_seconds": horizon, "entry_at_epoch": now,
                          "due_at_epoch": now + horizon,
                          "deadline_epoch": now + horizon + POLICY["endpoint_tolerance_seconds"],
                          "entry": deepcopy(row["entry"]), "entry_quote": WhaleStudy._quote_fields(quote),
                          "features": deepcopy(features), "last_seen_at_epoch": now,
                          "last_valid_quote_received_at_epoch": now,
                          "last_quote_observed_at_epoch": quote["updated_at_epoch"],
                          "last_quote_slot": quote["slot"],
                          "last_observed_quote": WhaleStudy._quote_fields(quote),
                          "max_observation_gap_seconds": now - quote["updated_at_epoch"],
                          "max_receipt_gap_seconds": 0.0, "shortlist_loss_at_epoch": None,
                          "last_endpoint_rejection": "quote_unavailable"}
                self.pending[sample_id] = sample
                self.blocked_until[clock_key] = sample["deadline_epoch"]
                self._metric(sample, "selected")
                self.counters["selected"] += 1
                output.append(self._record("start", sample_id, now, **deepcopy(sample)))
        return output

    def summary(self):
        metrics = []
        for metric in self.metrics.values():
            row = deepcopy(metric)
            for name in ("net_pnl_usd", "net_return_bps_on_notional", "mark_return_bps"):
                row["mean_" + name] = row["sum_" + name] / row["labeled"] if row["labeled"] else None
            row["pending"] = row["selected"] - row["labeled"] - row["missing"]
            metrics.append(row)
        return {"policy_version": POLICY_VERSION, "policy": deepcopy(POLICY),
                "registration_cutoff_epoch": self.registration_cutoff_epoch,
                "release_revision": self.revision, "release_segment": self.segment,
                "last_observed_at_epoch": self.last_clock, "pending_samples": len(self.pending),
                "history_markets": len(self.history), "counters": dict(self.counters),
                "metrics": sorted(metrics, key=lambda row: (row["entry_utc_day_epoch"], row["pool_address"], row["horizon_seconds"], row["cohort"], row["release_segment"])),
                "interpretation": "Prospective fixed-$100 alternatives, not an engine or portfolio backtest. Means condition on observed endpoints. Cohorts overlap; horizons/markets/time are dependent. Missing history is unknown, missing exits are not zero returns. No new quote/security requests; shortlist loss can censor outcomes. Prior300s USD return includes FX moves. No stops, partial exits, capacity, cooldowns or hypothetical reserve feedback modeled; current_entry is signal/planner eligibility before portfolio admission."}

    def to_state(self):
        return {"state_version": STATE_VERSION, "policy_version": POLICY_VERSION,
                "policy": deepcopy(POLICY), "registration_cutoff_epoch": self.registration_cutoff_epoch,
                "revision": self.revision, "segment": self.segment, "last_clock": self.last_clock,
                "last_observation_id": self.last_observation_id, "pending": deepcopy(self.pending),
                "blocked_until": deepcopy(self.blocked_until), "history": deepcopy(self.history),
                "metrics": deepcopy(self.metrics), "counters": dict(self.counters),
                "shortlisted_markets": sorted(self.shortlisted_markets) if self.shortlisted_markets is not None else None}

    @classmethod
    def from_state(cls, state):
        if not isinstance(state, dict) or type(state.get("state_version")) is not int or state.get("state_version") != STATE_VERSION or state.get("policy_version") != POLICY_VERSION or state.get("policy") != POLICY:
            raise ValueError("unsupported_policy_panel_checkpoint")
        json.dumps(state, allow_nan=False)
        panel = cls(state["registration_cutoff_epoch"])
        for name, maximum in (("pending", MAX_PENDING), ("blocked_until", MAX_BLOCKED),
                              ("history", MAX_HISTORY_MARKETS), ("metrics", MAX_METRIC_GROUPS)):
            if not isinstance(state.get(name), dict) or len(state[name]) > maximum:
                raise ValueError("invalid_policy_panel_checkpoint_bounds")
        if any(not isinstance(points, list) or len(points) > MAX_HISTORY_POINTS for points in state["history"].values()):
            raise ValueError("invalid_policy_panel_history_bounds")
        if not isinstance(state.get("counters"), dict) or not (
                state.get("shortlisted_markets") is None or isinstance(state["shortlisted_markets"], list)):
            raise ValueError("invalid_policy_panel_checkpoint_metadata")
        for name in ("revision", "segment", "last_clock", "last_observation_id", "pending", "blocked_until", "history", "metrics"):
            setattr(panel, name, deepcopy(state[name]))
        panel.counters = Counter(state["counters"])
        panel.shortlisted_markets = set(state["shortlisted_markets"]) if state["shortlisted_markets"] is not None else None
        panel._validate_state()
        return panel

    def _validate_state(self):
        """Reject corrupted checkpoint facts instead of silently repairing them."""
        def require(condition):
            if not condition:
                raise ValueError("invalid_policy_panel_checkpoint_invariant")

        def integer(value, minimum=0):
            return type(value) is int and value >= minimum

        def stamp(value):
            return _number(value) is not None and value > 0

        def market_key(key):
            try:
                parts = json.loads(key)
                return (isinstance(parts, list) and len(parts) == 2
                        and all(isinstance(x, str) and x for x in parts)
                        and _market_key(parts) == key)
            except (ValueError, TypeError):
                return False

        def digest(value):
            return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)

        try:
            require(integer(self.segment))
            require((self.revision is None and self.segment == 0) or
                    (isinstance(self.revision, str) and self.revision not in {"", "unknown"} and self.segment > 0))
            require(self.last_clock is None or (stamp(self.last_clock) and self.last_clock >= self.registration_cutoff_epoch))
            require(self.last_observation_id is None or digest(self.last_observation_id))
            require(self.segment == 0 or (self.last_clock is not None and self.last_observation_id is not None))
            require(len(self.counters) <= 128 and all(isinstance(k, str) and integer(v) for k, v in self.counters.items()))
            require(self.shortlisted_markets is None or (len(self.shortlisted_markets) <= 128 and all(market_key(k) for k in self.shortlisted_markets)))
            for key, points in self.history.items():
                require(market_key(key))
                previous_stamp, previous_slot = 0.0, 0
                for point in points:
                    require(isinstance(point, list) and len(point) == 5)
                    observed, price, slot, liquidity, fee = point
                    require(stamp(observed) and self.last_clock is not None and observed <= self.last_clock)
                    require(observed > previous_stamp and integer(slot, 1) and slot >= previous_slot)
                    require(_number(price) is not None and price > 0 and _number(liquidity) is not None and liquidity > 0)
                    require(_number(fee) is not None and 0 <= fee < 10000)
                    previous_stamp, previous_slot = observed, slot
            for key, deadline in self.blocked_until.items():
                require(digest(key) and stamp(deadline) and self.last_clock is not None and deadline >= self.last_clock)
            for key, sample in self.pending.items():
                require(isinstance(sample, dict) and digest(key) and sample["sample_id"] == key)
                market = _market(sample)
                require(market is not None and sample["market_key"] == _market_key(market))
                require(sample["release_revision"] == self.revision and sample["release_segment"] == self.segment)
                horizon, entry_at = sample["horizon_seconds"], sample["entry_at_epoch"]
                require(type(horizon) is int and horizon in POLICY["horizons_seconds"])
                require(stamp(entry_at) and self.registration_cutoff_epoch <= entry_at <= self.last_clock)
                require(sample["due_at_epoch"] == entry_at + horizon)
                require(sample["deadline_epoch"] == entry_at + horizon + POLICY["endpoint_tolerance_seconds"])
                require(self.last_clock <= sample["deadline_epoch"])
                require(key == _identity(POLICY_VERSION, self.segment, self.revision, market, horizon, entry_at))
                require(self.blocked_until.get(_identity(self.segment, market, horizon)) == sample["deadline_epoch"])
                entry = sample["entry"]
                require(isinstance(entry, dict) and type(entry["notional_usd"]) in (float, int) and entry["notional_usd"] == 100)
                require(_number(entry["effective_price_usd"]) is not None and entry["effective_price_usd"] > 0)
                require(_number(entry["fee_usd"]) is not None and entry["fee_usd"] >= 0)
                entry_row = {"candidate": sample, "quote": {**sample["entry_quote"], "execution_liquidity_supported": True}}
                require(_valid_quote(entry_row, entry_at) is None)
                last_received, last_seen = sample["last_valid_quote_received_at_epoch"], sample["last_seen_at_epoch"]
                require(stamp(last_received) and stamp(last_seen) and entry_at <= last_received <= last_seen <= self.last_clock)
                last_quote = sample["last_observed_quote"]
                require(sample["last_quote_observed_at_epoch"] == last_quote["updated_at_epoch"])
                require(sample["last_quote_slot"] == last_quote["slot"])
                require(last_quote["updated_at_epoch"] >= sample["entry_quote"]["updated_at_epoch"])
                last_row = {"candidate": sample, "quote": {**last_quote, "execution_liquidity_supported": True}}
                require(_valid_quote(last_row, last_received, sample["entry_quote"]["slot"]) is None)
                require(all(_number(sample[name]) is not None and sample[name] >= 0 for name in ("max_observation_gap_seconds", "max_receipt_gap_seconds")))
                lost = sample["shortlist_loss_at_epoch"]
                require(lost is None or (stamp(lost) and entry_at <= lost <= self.last_clock))
                require(sample["last_endpoint_rejection"] is None or isinstance(sample["last_endpoint_rejection"], str))
                features = sample["features"]
                require(isinstance(features, dict) and isinstance(features["cohorts"], list))
                require(features["cohorts"] == ["all_eligible"] + [name for name in COHORTS[1:] if features.get(name) is True])
                require(features["fee_bucket"] == _fee_bucket(sample["entry_quote"]["trade_fee_bps"]))
                require(features["liquidity_bucket"] == _liquidity_bucket(sample["entry_quote"]["liquidity_usd"]))
                require(_fresh_security({"candidate": sample, "security_check": features["security_check_at_entry"]}, entry_at))
                for seconds in POLICY["lookbacks_seconds"]:
                    prefix = f"past_{seconds}s"
                    value = features[prefix + "_return_bps"]
                    span = features[prefix + "_actual_span_seconds"]
                    reference = features[prefix + "_reference_observed_at_epoch"]
                    require(value is None or _number(value) is not None)
                    require((span is None and reference is None and value is None) or
                            (stamp(reference) and _number(span) is not None and seconds <= span <= seconds + POLICY["reference_tolerance_seconds"]
                             and span == sample["entry_quote"]["updated_at_epoch"] - reference))
                    cost = _number(features.get("modeled_flat_cost_bps"))
                    flag = value >= cost if value is not None and cost is not None and cost > 0 else None
                    require(features[prefix + "_above_cost"] is flag)
            fields = ("release_revision", "release_segment", "entry_utc_day_epoch", "pool_address", "token_address",
                      "fee_bucket", "liquidity_bucket", "cohort", "horizon_seconds")
            for key, metric in self.metrics.items():
                require(isinstance(metric, dict) and key == _identity({name: metric[name] for name in fields}))
                require(isinstance(metric["release_revision"], str) and bool(metric["release_revision"]))
                require(integer(metric["release_segment"], 1) and metric["release_segment"] <= self.segment)
                require(integer(metric["entry_utc_day_epoch"]) and metric["entry_utc_day_epoch"] % 86400 == 0)
                require(_market(metric) is not None and metric["cohort"] in COHORTS)
                require(type(metric["horizon_seconds"]) is int and metric["horizon_seconds"] in POLICY["horizons_seconds"])
                require(metric["fee_bucket"] in {"0_to_30_bps", "over_30_to_100_bps", "over_100_bps"})
                require(metric["liquidity_bucket"] in {"under_500k", "500k_to_2m", "2m_or_more"})
                require(all(integer(metric[name]) for name in ("selected", "labeled", "missing", "positive_net")))
                require(metric["selected"] >= metric["labeled"] + metric["missing"] and metric["positive_net"] <= metric["labeled"])
                require(all(_number(metric["sum_" + name]) is not None for name in ("net_pnl_usd", "net_return_bps_on_notional", "mark_return_bps")))
        except (KeyError, TypeError, IndexError, AttributeError) as exc:
            raise ValueError("invalid_policy_panel_checkpoint_invariant") from exc
