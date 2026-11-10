import copy
import json
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from research.whale_flow.study import POLICY, USDC_MINT, WSOL_MINT, WhaleStudy, round2


def event(signature="sig1", direction="buy", amount=600, trader="wallet1", **fields):
    return {
        "signature": signature, "pool_address": "pool1", "token_address": "token1",
        "slot": 100, "direction": direction, "trader": trader,
        "pool_quote_amount": amount, "token_amount": 5000,
        "quote_mint": USDC_MINT, "block_time": 90,
        **fields,
    }


def snapshot(at, price=1.0, liquidity=100000, fee=100.0, slot=101,
             revision="rev1", observed=None, **quote_fields):
    quote = {
        "pool_address": "pool1", "token_address": "token1", "slot": slot,
        "price_usd": price, "liquidity_usd": liquidity, "trade_fee_bps": fee,
        "execution_liquidity_supported": True, "source": "SOLANA_RPC_SNAPSHOT",
        "updated_at_epoch": at if observed is None else observed,
        **quote_fields,
    }
    return {
        "mode": "PAPER", "captured_at_epoch": at, "release_revision": revision,
        "sensor": {"updated_at_epoch": at, "sol_mid_px_usd": 100},
        "candidates": [{
            "candidate": {"pool_address": "pool1", "token_address": "token1"},
            "quote": quote, "security_check": {"is_safe": True},
        }],
    }


def starts(records):
    return [record for record in records if record["kind"] == "study_start"]


def outcomes(records):
    return [record for record in records if record["kind"] == "study_outcome"]


class WhaleStudyTests(unittest.TestCase):
    def test_horizon_starts_after_detection_and_quote_receipt_not_block_time(self):
        study = WhaleStudy()
        study.observe_event(event(block_time=1), 100, "rev1")
        self.assertEqual(study.observe_snapshot(snapshot(100.5, observed=99.9)), [])
        entry = starts(study.observe_snapshot(snapshot(101), 101.25))
        self.assertEqual([row["horizon_seconds"] for row in entry], [10, 30, 60])
        self.assertEqual(entry[0]["entry_at_epoch"], 101.25)
        self.assertEqual(entry[0]["due_at_epoch"], 111.25)
        self.assertEqual(entry[0]["detection_to_entry_seconds"], 1.25)
        self.assertEqual(study.observe_snapshot(snapshot(111.25, observed=111.0)), [])
        result = outcomes(study.observe_snapshot(snapshot(111.5, price=1.01)))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["endpoint_delay_seconds"], 0.25)

    def test_positive_mark_return_can_have_negative_net_return(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        starts(study.observe_snapshot(snapshot(101, fee=100)))
        result = outcomes(study.observe_snapshot(snapshot(111, price=1.01, fee=100)))[0]
        self.assertAlmostEqual(result["result"]["mark_return_bps"], 100)
        self.assertLess(result["result"]["net_pnl_usd"], 0)
        self.assertEqual(result["result"]["entry_recorded_cost_usd"], 1.20)
        entry = 1.0 * (1.0 + 2 * 100 / 100000 + .0018)
        gross = 100 * 1.01 / entry
        cost = round2(gross * (.01 + 2 * gross / (100000 + 2 * gross) + .0018) + .2)
        proceeds = round2(gross - cost)
        self.assertEqual(result["result"]["net_pnl_usd"], round2(proceeds - 100 - 1.20))

    def test_liquidation_matches_ledger_realized_pnl_first_cent_tie(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        entry = starts(study.observe_snapshot(snapshot(101, liquidity=500000, fee=30)))[0]
        self.assertEqual(entry["entry"]["effective_price_usd"], 1.0022)
        result = outcomes(study.observe_snapshot(snapshot(111, price=0.85192011, liquidity=500000, fee=30)))[0]["result"]
        # Same fixture as the Rust paper ledger; proceeds-first rounding would
        # report -16.13 for this exact binary floating-point cent boundary.
        self.assertEqual(result["exit_proceeds_usd"], 84.36)
        self.assertEqual(result["entry_recorded_cost_usd"], 0.50)
        self.assertEqual(result["exit_recorded_cost_usd"], 0.64)
        self.assertEqual(result["net_pnl_usd"], -16.14)

    def test_fixed_fee_components_keep_ledger_addition_order_at_cent_ties(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        entry = starts(study.observe_snapshot(snapshot(101, liquidity=1000000, fee=2.5)))[0]
        self.assertEqual(entry["entry"]["fee_usd"], 0.22)
        # The exit variable cost evaluates to the float 1.815.
        # Separate +0.18,+0.02 rounds to 2.01; grouped +0.20 rounds to 2.02.
        result = outcomes(study.observe_snapshot(snapshot(
            111, price=entry["entry"]["effective_price_usd"],
            liquidity=1000000, fee=161.500399920016,
        )))[0]["result"]
        self.assertEqual(result["exit_recorded_cost_usd"], 2.01)
        self.assertEqual(result["exit_proceeds_usd"], 97.99)
        self.assertEqual(result["net_pnl_usd"], -2.23)

    def test_missing_endpoint_is_not_a_zero_return(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        study.observe_snapshot(snapshot(101))
        self.assertEqual(study.advance(113), [])  # exact deadline remains admissible
        result = outcomes(study.advance(113.0001))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["status"], "missing")
        self.assertIsNone(result[0]["result"])
        metric = next(row for row in study.summary()["metrics"]
                      if row["horizon_seconds"] == 10 and row["cohort"] == "all_buys"
                      and row["chronological_block_epoch"] is None)
        self.assertEqual((metric["selected"], metric["labeled"], metric["missing"]), (1, 0, 1))
        self.assertIsNone(metric["mean_net_pnl_usd"])

    def test_late_response_cannot_backdate_endpoint(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        study.observe_snapshot(snapshot(101))
        result = outcomes(study.observe_snapshot(snapshot(112), 113.1))
        self.assertEqual(result[0]["status"], "missing")

    def test_unknown_fee_blocks_entry_and_reports_reason(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        self.assertEqual(study.observe_snapshot(snapshot(101, fee=None)), [])
        result = study.advance(105.1)
        self.assertEqual(result[0]["kind"], "study_entry_missing")
        self.assertEqual(result[0]["last_entry_rejection"], "missing_or_invalid_fee")
        self.assertIsNone(result[0]["result"])

    def test_invalid_quotes_never_start(self):
        variants = [
            {"fee": float("nan")}, {"fee": -1}, {"fee": 10000},
            {"liquidity": 0}, {"liquidity": float("inf")}, {"price": -1},
            {"slot": 99}, {"slot": True}, {"observed": 102},
            {"observed": 96}, {"execution_liquidity_supported": False},
            {"pool_address": "other"}, {"token_address": "other"},
            {"source": "DEX_SCREENER"},
        ]
        for fields in variants:
            with self.subTest(fields=fields):
                study = WhaleStudy()
                study.observe_event(event(), 100, "rev1")
                self.assertEqual(starts(study.observe_snapshot(snapshot(101, **fields))), [])

    def test_invalid_endpoint_reasons_and_no_retroactive_fee(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        study.observe_snapshot(snapshot(101))
        self.assertEqual(study.observe_snapshot(snapshot(111, fee=None)), [])
        self.assertEqual(study.observe_snapshot(snapshot(112, observed=110.9, fee=100)), [])
        result = outcomes(study.advance(113.1))[0]
        self.assertEqual(result["last_endpoint_rejection"], "quote_precedes_horizon")

    def test_no_overlap_per_pool_and_horizon(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        study.observe_snapshot(snapshot(101))
        study.observe_event(event("sig2"), 112, "rev1")
        records = study.observe_snapshot(snapshot(113))
        self.assertEqual([row["horizon_seconds"] for row in starts(records)], [10])
        skipped = [row for row in records if row["kind"] == "study_skipped"]
        self.assertEqual([row["horizon_seconds"] for row in skipped], [30, 60])

    def test_small_buy_censorship_of_later_large_buy_is_visible_without_reselection(self):
        study = WhaleStudy()
        study.observe_event(event(amount=10), 100, "rev1")
        study.observe_snapshot(snapshot(101))
        selected_before = copy.deepcopy(study.metrics)
        study.observe_event(event("later-whale", amount=600), 102, "rev1")
        records = study.observe_snapshot(snapshot(103))
        self.assertEqual(starts(records), [])
        skipped = [row for row in records if row["kind"] == "study_skipped"]
        self.assertEqual([row["horizon_seconds"] for row in skipped], [10, 30, 60])
        self.assertTrue(all(row["features"]["large_buy"] for row in skipped))
        self.assertEqual([row["detection_to_observation_seconds"] for row in skipped], [1, 1, 1])
        self.assertEqual(study.counters["overlapping_all_buys_starts_skipped"], 3)
        self.assertEqual(study.counters["overlapping_large_buy_starts_skipped"], 3)
        self.assertEqual(study.metrics, selected_before)
        restored = WhaleStudy.from_state(json.loads(json.dumps(study.to_state())))
        self.assertEqual(restored.to_state(), study.to_state())
        self.assertEqual(restored.advance(163.1), study.advance(163.1))

    def test_deduplication_by_signature_and_pool(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        self.assertEqual(study.observe_event(event(), 100.1, "rev1"), [])
        self.assertEqual(study.summary()["counters"]["duplicate_events"], 1)
        self.assertEqual(len(study.waiting), 1)
        changed_pool = event(pool_address="pool2")
        self.assertEqual(len(study.observe_event(changed_pool, 100.2, "rev1")), 1)

    def test_accumulation_nets_sells_and_freezes_at_detection(self):
        study = WhaleStudy()
        study.observe_event(event("b1", amount=400), 100, "rev1")
        study.advance(106)
        study.observe_event(event("s1", direction="sell", amount=350), 107, "rev1")
        study.observe_event(event("b2", amount=400), 108, "rev1")
        # This later event must not be used to classify b2, even though its
        # entry quote has not arrived yet.
        study.observe_event(event("b3", amount=1000), 108.1, "rev1")
        entry = starts(study.observe_snapshot(snapshot(109)))[0]
        features = entry["features"]
        self.assertEqual(features["observed_buy_count_60s_including_current"], 2)
        self.assertEqual(features["observed_sell_count_60s"], 1)
        self.assertEqual(features["observed_net_quote_amount_60s"], 450)
        self.assertFalse(features["repeated_accumulation"])

    def test_repeated_accumulation_positive_and_expiry(self):
        study = WhaleStudy()
        study.observe_event(event("b1", amount=300), 100, "rev1")
        study.advance(106)
        study.observe_event(event("b2", amount=300), 110, "rev1")
        feature = starts(study.observe_snapshot(snapshot(111)))[0]["features"]
        self.assertFalse(feature["large_buy"])
        self.assertTrue(feature["repeated_accumulation"])
        self.assertIn("repeated_accumulation", feature["cohorts"])
        study.advance(180)
        study.observe_event(event("b3", amount=300), 181, "rev1")
        feature = starts(study.observe_snapshot(snapshot(182)))[0]["features"]
        self.assertFalse(feature["repeated_accumulation"])
        self.assertEqual(feature["observed_buy_count_60s_including_current"], 1)

    def test_unknown_trader_is_not_a_shared_whale(self):
        study = WhaleStudy()
        study.observe_event(event("b1", trader=None), 100, "rev1")
        study.advance(106)
        study.observe_event(event("b2", trader=None), 107, "rev1")
        features = starts(study.observe_snapshot(snapshot(108)))[0]["features"]
        self.assertTrue(features["large_buy"])
        self.assertIsNone(features["repeated_accumulation"])
        self.assertIsNone(features["observed_net_quote_amount_60s"])

    def test_fresh_sol_conversion_and_unknown_fx(self):
        for sensor_time, expected in [(101, True), (96, None), (102, None)]:
            with self.subTest(sensor_time=sensor_time):
                study = WhaleStudy()
                study.observe_event(event(amount=6, quote_mint=WSOL_MINT), 100, "rev1")
                snap = snapshot(101)
                snap["sensor"]["updated_at_epoch"] = sensor_time
                features = starts(study.observe_snapshot(snap))[0]["features"]
                self.assertEqual(features["large_buy"], expected)
                self.assertEqual(features["cohorts"][0], "all_buys")

    def test_cohort_rows_allow_followup_after_shortlist_disappearance(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        study.observe_snapshot(snapshot(101))
        self.assertEqual(study.pending_markets(), {("pool1", "token1")})
        snap = snapshot(111)
        snap["research_cohort"] = snap.pop("candidates")
        self.assertEqual(len(outcomes(study.observe_snapshot(snap))), 1)

    def test_newest_duplicate_pool_quote_is_used(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        snap = snapshot(101, observed=99)
        snap["research_cohort"] = snapshot(101)["candidates"]
        self.assertEqual(len(starts(study.observe_snapshot(snap))), 3)

    def test_security_metadata_does_not_claim_stale_or_malformed_approval(self):
        for security, expected in [
            ("malformed", False),
            ({"is_safe": True, "token_address": "token1", "checked_at_epoch": 101}, True),
            ({"is_safe": True, "token_address": "token1", "checked_at_epoch": 1}, False),
            ({"is_safe": True, "token_address": "other", "checked_at_epoch": 101}, False),
        ]:
            with self.subTest(security=security):
                study = WhaleStudy()
                study.observe_event(event(), 100, "rev1")
                snap = snapshot(101)
                snap["candidates"][0]["security_check"] = security
                result = starts(study.observe_snapshot(snap))[0]
                self.assertEqual(result["security_approved_at_entry"], expected)

    def test_revision_change_closes_samples_without_labels_even_on_rollback(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        study.observe_snapshot(snapshot(101))
        result = outcomes(study.observe_snapshot(snapshot(102, revision="rev2")))
        self.assertEqual(len(result), 3)
        self.assertTrue(all(row["missing_reason"] == "release_changed" for row in result))
        study.observe_snapshot(snapshot(103, revision="rev1"))
        self.assertEqual(study.segment, 3)
        self.assertEqual(study.pending_markets(), set())

    def test_checkpoint_roundtrip_matches_uninterrupted_results_and_ids(self):
        uninterrupted = WhaleStudy()
        uninterrupted.observe_event(event(), 100, "rev1")
        uninterrupted.observe_snapshot(snapshot(101))
        state = json.loads(json.dumps(uninterrupted.to_state(), allow_nan=False))
        restored = WhaleStudy.from_state(state)
        actual = restored.observe_snapshot(snapshot(111, price=1.05))
        expected = uninterrupted.observe_snapshot(snapshot(111, price=1.05))
        self.assertEqual(actual, expected)
        self.assertEqual(restored.summary(), uninterrupted.summary())
        self.assertEqual(restored.to_state(), uninterrupted.to_state())

    def test_runtime_metric_retention_bounds_blocks_and_release_segments(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        study.observe_snapshot(snapshot(101))
        study.advance(164)
        self.assertTrue(any(row["chronological_block_epoch"] is not None
                            for row in study.summary(include_blocks=True)["metrics"]))
        self.assertTrue(all(row["chronological_block_epoch"] is None
                            for row in study.summary()["metrics"]))
        later = POLICY["chronological_block_retention_seconds"] + 301
        study.advance(later)
        self.assertTrue(study.summary()["metrics"])
        self.assertTrue(all(row["chronological_block_epoch"] is None
                            for row in study.summary(include_blocks=True)["metrics"]))
        for index in range(POLICY["retained_release_segments"]):
            study.observe_snapshot(snapshot(later + index + 1, revision=f"new-{index}"))
        self.assertEqual(study.summary()["metrics"], [])
        self.assertGreater(study.counters["pruned_revision_metric_groups"], 0)

    def test_checkpoint_waiting_entry_and_dedup_survive_restart(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        restored = WhaleStudy.from_state(study.to_state())
        self.assertEqual(restored.observe_event(event(), 100, "rev1"), [])
        self.assertEqual(len(starts(restored.observe_snapshot(snapshot(101)))), 3)

    def test_corrupt_or_incompatible_checkpoint_rejected(self):
        study = WhaleStudy()
        state = study.to_state()
        for mutate in [lambda x: x.update(state_version=99),
                       lambda x: x["policy"].update(notional_usd=999),
                       lambda x: x.update(last_clock=float("nan")),
                       lambda x: x.update(waiting=[]),
                       lambda x: x.update(counters={"x": -1})]:
            altered = copy.deepcopy(state)
            mutate(altered)
            with self.assertRaises(ValueError):
                WhaleStudy.from_state(altered)

    def test_corrupt_nested_checkpoint_rejected_before_resuming(self):
        study = WhaleStudy()
        study.observe_event(event(), 100, "rev1")
        study.observe_snapshot(snapshot(101))
        state = study.to_state()
        for mutate in [lambda x: x.update(due_at_epoch=99),
                       lambda x: x["entry_quote"].update(price_usd=-1),
                       lambda x: x["features"].update(cohorts=[{}]),
                       lambda x: x["entry"].update(fee_usd=-1)]:
            altered = copy.deepcopy(state)
            mutate(next(iter(altered["pending"].values())))
            with self.assertRaises(ValueError):
                WhaleStudy.from_state(altered)

    def test_invalid_event_and_clock_do_not_create_opportunities(self):
        variants = [{"pool_quote_amount": float("nan")}, {"token_amount": 0},
                    {"slot": True}, {"slot": -1}, {"direction": "transfer"},
                    {"trader": ""}, {"block_time": 101},
                    {"pool_quote_amount": 1e308}, {"signature": ""}]
        for fields in variants:
            with self.subTest(fields=fields):
                study = WhaleStudy()
                self.assertEqual(study.observe_event(event(**fields), 100, "rev1"), [])
                self.assertEqual(study.pending_markets(), set())
                json.dumps(study.to_state(), allow_nan=False)
        study = WhaleStudy()
        study.advance(100)
        self.assertEqual(study.observe_event(event(), 99, "rev1"), [])
        self.assertEqual(study.observe_event(event(), float("inf"), "rev1"), [])

    def test_rust_rounding_ties(self):
        self.assertEqual(round2(1.125), 1.13)
        self.assertEqual(round2(-1.125), -1.13)
        self.assertEqual(round2(1e308), 1e308)


if __name__ == "__main__":
    unittest.main()
