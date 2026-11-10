import copy
import json
import unittest
from unittest.mock import patch

from research.policy_panel.study import POLICY, PolicyPanel
from research.whale_flow.study import WhaleStudy


def row(at, price=1.0, *, pool="pool", token="token", observed=None, slot=None,
        entry=True, fee=30.0, signal=False, safe_at=None):
    observed = at if observed is None else observed
    quote = {"pool_address": pool, "token_address": token, "price_usd": price,
             "liquidity_usd": 500000.0, "trade_fee_bps": fee,
             "updated_at_epoch": observed, "slot": int(observed * 10) if slot is None else slot,
             "source": "SOLANA_RPC_SNAPSHOT", "execution_liquidity_supported": True}
    return {"candidate": {"chain": "solana", "pool_address": pool, "token_address": token},
            "quote": quote, "quote_rejection": None,
            "control_rejection": None if entry else "followup_not_entry", "allow_entry": entry,
            "security_check": {"chain": "solana", "token_address": token, "is_safe": True,
                               "checked_at_epoch": at if safe_at is None else safe_at},
            "entry": WhaleStudy._entry(quote) if entry else None,
            "features": {"current_signal_before_cost_gate": signal, "current_entry": signal,
                         "signal_rejection": None if signal else "pool_momentum_flow_or_depth_gate",
                         "cost_rejection": None, "modeled_flat_cost_bps": 100.0,
                         "modeled_flat_net_pnl_usd": -1.0, "actual_signal_plan": None}}


def decisions(at, *rows, shortlist=None):
    result = {"schema_version": 1, "evaluated_at_epoch": at, "rows": list(rows)}
    if shortlist is not None:
        result["shortlisted_markets"] = shortlist
    return result


def starts(records):
    return [r for r in records if r["kind"] == "policy_panel_start"]


def outcomes(records):
    return [r for r in records if r["kind"] == "policy_panel_outcome"]


class PolicyPanelTests(unittest.TestCase):
    def setUp(self):
        self.panel = PolicyPanel(100)

    def observe(self, at, *rows, revision="rev", shortlist=None):
        return self.panel.observe(decisions(at, *rows, shortlist=shortlist), at, revision)

    def test_registration_cutoff_is_prospective_and_persisted(self):
        self.assertEqual(self.observe(99, row(99)), [])
        self.assertFalse(self.panel.history)
        records = starts(self.observe(100, row(100)))
        self.assertEqual([r["horizon_seconds"] for r in records], [300, 900, 3600])
        self.assertTrue(all(r["id"].startswith("policy-panel:") for r in records))
        restored = PolicyPanel.from_state(self.panel.to_state())
        self.assertEqual(restored.registration_cutoff_epoch, 100)
        self.assertTrue(restored.has_pending())

    def test_asof_endpoint_may_precede_due_when_fresh_at_receipt(self):
        self.observe(100, row(100))
        result = outcomes(self.observe(400, row(400, 1.02, observed=398, entry=False)))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["status"], "labeled")
        self.assertEqual(result[0]["exit_quote"]["updated_at_epoch"], 398)
        self.assertEqual(result[0]["endpoint_delay_seconds"], 0)
        self.assertIsNone(result[0]["last_endpoint_rejection"])

    def test_future_stale_and_late_quotes_do_not_become_endpoints(self):
        self.observe(100, row(100))
        self.assertFalse(outcomes(self.observe(400, row(400, observed=401, entry=False))))
        self.assertFalse(outcomes(self.observe(401, row(401, observed=397, entry=False))))
        result = outcomes(self.observe(402.001, row(402.001, entry=False)))[0]
        self.assertEqual(result["status"], "missing")
        self.assertIsNone(result["result"])
        self.assertEqual(result["last_endpoint_rejection"], "quote_stale")

    def test_exact_endpoint_deadline_is_admissible(self):
        self.observe(100, row(100))
        self.assertEqual(self.panel.advance(402), [])
        self.assertEqual(outcomes(self.observe(402, row(402, entry=False)))[0]["status"], "labeled")

    def test_high_cost_nonmomentum_control_is_still_selected(self):
        candidate = row(100, fee=150)
        candidate["features"].update(cost_rejection="costs_exceed_profit_floor", modeled_flat_cost_bps=380.0)
        records = starts(self.observe(100, candidate))
        self.assertEqual(len(records), 3)
        self.assertEqual(records[0]["features"]["cohorts"], ["all_eligible"])
        self.assertEqual(records[0]["features"]["fee_bucket"], "over_100_bps")

    def test_missing_history_is_unknown_and_prior_reference_never_looks_forward(self):
        self.observe(100, row(100, 1.0, entry=False))
        self.observe(100.1, row(100.1, 4.0, entry=False))
        self.observe(340, row(340, 1.005, entry=False))
        record = starts(self.observe(400, row(400, 1.02)))[0]
        features = record["features"]
        self.assertAlmostEqual(features["past_300s_return_bps"], 200)
        self.assertEqual(features["past_300s_reference_observed_at_epoch"], 100)
        self.assertEqual(features["past_300s_actual_span_seconds"], 300)
        self.assertTrue(features["past_300s_above_cost"])
        self.assertTrue(features["past_60s_above_cost"])
        empty = PolicyPanel(100)
        first = starts(empty.observe(decisions(400, row(400)), 400, "rev"))[0]
        self.assertIsNone(first["features"]["past_300s_above_cost"])
        self.assertIsNone(first["features"]["past_300s_return_bps"])

    def test_reference_tolerance_and_actual_span_are_explicit(self):
        self.observe(100, row(100, entry=False))
        valid = starts(self.observe(403.5, row(403.5, 1.02)))[0]
        self.assertEqual(valid["features"]["past_300s_actual_span_seconds"], 303.5)
        other = PolicyPanel(100)
        other.observe(decisions(100, row(100, entry=False)), 100, "rev")
        invalid = starts(other.observe(decisions(403.5001, row(403.5001, 1.02)), 403.5001, "rev"))[0]
        self.assertIsNone(invalid["features"]["past_300s_above_cost"])

    def test_zero_or_unknown_flat_cost_cannot_define_momentum_cost_ratio(self):
        for cost in (None, 0, -1):
            panel = PolicyPanel(100)
            panel.observe(decisions(100, row(100, entry=False)), 100, "rev")
            candidate = row(400, 1.02)
            candidate["features"]["modeled_flat_cost_bps"] = cost
            selected = starts(panel.observe(decisions(400, candidate), 400, "rev"))[0]
            self.assertIsNone(selected["features"]["past_300s_above_cost"])
            self.assertIsNone(selected["features"]["past_300s_return_to_flat_cost_ratio"])
            self.assertEqual(PolicyPanel.from_state(panel.to_state()).to_state(), panel.to_state())

    def test_all_cohorts_share_one_nonoverlap_clock_and_features_are_frozen(self):
        original = row(100)
        initial = starts(self.observe(100, original))
        self.assertEqual(starts(self.observe(101, row(101, signal=True))), [])
        original["features"]["current_entry"] = True
        self.assertFalse(initial[0]["features"]["current_entry"])
        self.assertTrue(all(not s["features"]["current_entry"] for s in self.panel.pending.values()))
        self.assertEqual(self.panel.counters["selected"], 3)
        self.assertEqual(self.panel.counters["eligible_observations_blocked_by_horizon"], 3)

    def test_helper_row_cannot_authorize_entry_or_overwrite_primary_features(self):
        primary = row(100, signal=True)
        helper = row(100, entry=False)
        selected = starts(self.observe(100, primary, helper))
        self.assertEqual(len(selected), 3)
        self.assertTrue(selected[0]["features"]["current_entry"])
        panel = PolicyPanel(100)
        self.assertFalse(starts(panel.observe(decisions(100, helper), 100, "rev")))
        panel = PolicyPanel(100)
        self.assertFalse(starts(panel.observe(decisions(100.1, primary, row(100.1, entry=False)), 100.1, "rev")))
        self.assertEqual(panel.counters["entry_superseded_by_newer_quote"], 1)

    def test_security_is_rechecked_at_response_receipt(self):
        candidate = row(100, safe_at=40.01)
        self.assertEqual(starts(self.panel.observe(decisions(100, candidate), 100.02, "rev")), [])
        for change in ({"chain": "ethereum"}, {"token_address": "other"}, {"is_safe": False}, {"checked_at_epoch": 101}):
            candidate = row(101)
            candidate["security_check"].update(change)
            panel = PolicyPanel(100)
            receipt = 100 if change == {"checked_at_epoch": 101} else 101
            candidate["quote"]["updated_at_epoch"] = receipt
            self.assertEqual(starts(panel.observe(decisions(receipt, candidate), receipt, "rev")), [])

    def test_classifier_latency_is_recorded_and_future_evaluation_rejected(self):
        selected = starts(self.panel.observe(decisions(100, row(100)), 100.1, "rev"))
        self.assertAlmostEqual(selected[0]["features"]["classifier_latency_seconds"], .1)
        with self.assertRaises(ValueError):
            self.panel.observe(decisions(101, row(101)), 100.5, "rev")

    def test_regression_vs_last_observation_cannot_label_even_after_history_pruning(self):
        self.observe(100, row(100, slot=100))
        self.observe(399, row(399, slot=200, entry=False))
        result = self.observe(400, row(400, observed=398, slot=150, entry=False))
        self.assertFalse(outcomes(result))
        sample = next(s for s in self.panel.pending.values() if s["horizon_seconds"] == 300)
        self.assertEqual(sample["last_endpoint_rejection"], "quote_source_or_slot_regressed")
        self.panel.advance(800)
        self.assertTrue(all(not points for points in self.panel.history.values()))
        result = self.observe(1000, row(1000, slot=150, entry=False))
        self.assertFalse(outcomes(result))
        sample = next(s for s in self.panel.pending.values() if s["horizon_seconds"] == 900)
        self.assertEqual(sample["last_endpoint_rejection"], "quote_source_or_slot_regressed")

    def test_unchanged_quote_is_usable_but_same_identity_price_conflict_is_not(self):
        self.observe(100, row(100, slot=100))
        quote = row(399, slot=200, entry=False)
        self.observe(399, quote)
        result = outcomes(self.observe(400, copy.deepcopy(quote)))
        self.assertEqual(result[0]["status"], "labeled")
        panel = PolicyPanel(100)
        panel.observe(decisions(100, row(100, slot=100)), 100, "rev")
        panel.observe(decisions(399, quote), 399, "rev")
        quote["quote"]["price_usd"] = 2
        self.assertFalse(outcomes(panel.observe(decisions(400, quote), 400, "rev")))

    def test_equal_source_time_newer_slot_is_valid(self):
        self.observe(100, row(100, slot=100))
        self.observe(399, row(399, slot=200, entry=False))
        result = outcomes(self.observe(400, row(400, 1.01, observed=399, slot=201, entry=False)))
        self.assertEqual(result[0]["status"], "labeled")
        self.assertEqual(result[0]["exit_quote"]["slot"], 201)

    def test_missing_outcome_retains_gap_and_shortlist_censoring(self):
        self.observe(100, row(100), shortlist=[["pool", "token"]])
        self.observe(200, row(200, entry=False), shortlist=[])
        result = outcomes(self.panel.advance(403))[0]
        self.assertEqual(result["status"], "missing")
        self.assertEqual(result["shortlist_loss_at_epoch"], 200)
        self.assertEqual(result["last_seen_at_epoch"], 200)
        self.assertEqual(result["max_observation_gap_seconds"], 203)
        metric = next(m for m in self.panel.summary()["metrics"] if m["horizon_seconds"] == 300)
        self.assertIsNone(metric["mean_net_pnl_usd"])
        self.assertEqual((metric["selected"], metric["missing"], metric["labeled"]), (1, 1, 0))

    def test_revision_changes_and_rollback_never_share_history_or_endpoints(self):
        self.observe(100, row(100))
        old = outcomes(self.observe(101, row(101), revision="new"))
        self.assertEqual(len(old), 3)
        self.assertTrue(all(r["missing_reason"] == "release_changed" for r in old))
        selected = starts(self.observe(102, row(102), revision="rev"))
        self.assertEqual(selected[0]["release_segment"], 3)
        self.assertIsNone(selected[0]["features"]["past_60s_return_bps"])

    def test_duplicate_input_is_idempotent_and_checkpoint_continuation_matches(self):
        payload = decisions(100, row(100))
        self.panel.observe(payload, 100, "rev")
        state = self.panel.to_state()
        self.assertEqual(self.panel.observe(payload, 100, "rev"), [])
        self.assertEqual(self.panel.to_state(), state)
        restored = PolicyPanel.from_state(json.loads(json.dumps(state)))
        payload = decisions(400, row(400, 1.03, entry=False))
        self.assertEqual(restored.observe(payload, 400, "rev"), self.panel.observe(payload, 400, "rev"))
        self.assertEqual(restored.to_state(), self.panel.to_state())
        self.assertEqual(restored.advance(3703), self.panel.advance(3703))

    def test_aggregates_group_by_day_pool_fee_and_cohort(self):
        records = starts(self.observe(100, row(100, signal=True), row(100, pool="other", fee=150)))
        self.assertEqual(len(records), 6)
        groups = self.panel.summary()["metrics"]
        self.assertEqual({m["entry_utc_day_epoch"] for m in groups}, {0})
        self.assertEqual({m["pool_address"] for m in groups}, {"pool", "other"})
        self.assertEqual({m["fee_bucket"] for m in groups}, {"0_to_30_bps", "over_100_bps"})

    def test_capacity_does_not_create_terminal_aggregate_without_selected_count(self):
        with patch("research.policy_panel.study.MAX_METRIC_GROUPS", 1):
            self.observe(100, row(100))
            self.panel.metrics.clear()  # Represents pruning before a terminal observation.
            self.observe(400, row(400, entry=False))
        self.assertFalse(self.panel.metrics)
        self.assertGreater(self.panel.counters["aggregate_capacity_skips"], 0)

    def test_history_and_registration_state_are_bounded(self):
        with patch("research.policy_panel.study.MAX_HISTORY_MARKETS", 2):
            self.observe(100, row(100, pool="a"), row(100, pool="b"), row(100, pool="c"))
        self.assertEqual(len(self.panel.history), 2)
        self.assertEqual(len(self.panel.pending), 6)
        self.assertEqual(self.panel.counters["entry_history_capacity_rejections"], 1)

    def test_corrupted_checkpoint_invariants_are_rejected(self):
        self.observe(100, row(100))
        valid = self.panel.to_state()
        mutations = [
            lambda s: s.update(registration_cutoff_epoch=float("nan")),
            lambda s: s.update(last_clock=99),
            lambda s: next(iter(s["history"].values()))[0].__setitem__(1, -1),
            lambda s: next(iter(s["history"].values())).append(copy.deepcopy(next(iter(s["history"].values()))[0])),
            lambda s: next(iter(s["pending"].values())).__setitem__("deadline_epoch", 99999),
            lambda s: next(iter(s["pending"].values()))["entry"].__setitem__("notional_usd", 1),
            lambda s: next(iter(s["pending"].values()))["features"].__setitem__("cohorts", ["current_entry"]),
            lambda s: next(iter(s["pending"].values())).__setitem__("last_quote_slot", 0),
            lambda s: next(iter(s["metrics"].values())).__setitem__("labeled", 2),
            lambda s: s["counters"].__setitem__("selected", -1),
        ]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                altered = copy.deepcopy(valid)
                mutate(altered)
                with self.assertRaises(ValueError):
                    PolicyPanel.from_state(altered)


if __name__ == "__main__":
    unittest.main()
