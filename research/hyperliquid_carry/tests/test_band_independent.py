"""Independent boundary and sequential-execution checks for allocation bands."""
from copy import deepcopy
from fractions import Fraction as F
import json
from pathlib import Path
import random
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from research.hyperliquid_carry import band, capture, ledger, observe, source
from research.hyperliquid_carry.instruments import instrument
from research.hyperliquid_carry.tests import test_observe as fixtures
from research.hyperliquid_carry.tests.test_hype_source_capture import (
    mixed_perpetual_metadata, mixed_spot_metadata,
)
from research.hyperliquid_carry.tests.test_source import candle, funding
from research.kraken_perpetual_paper.carry import Book


LOT = F(1, 100)
ZERO = F(0)


def independent_price(book, side, quantity, adverse, leg):
    """Enumerate consumed levels and the native decimal grid independently."""
    remaining = quantity
    notional = ZERO
    for price, available in book.asks if side == "buy" else book.bids:
        consumed = min(remaining, available)
        notional += consumed * price
        remaining -= consumed
        if remaining == 0:
            break
    if remaining:
        raise ValueError("insufficient depth")
    value = notional / quantity * (1 + adverse if side == "buy" else 1 - adverse)
    magnitude = 0
    while value >= F(10) ** (magnitude + 1):
        magnitude += 1
    while value < F(10) ** magnitude:
        magnitude -= 1
    decimal_places = min(6 if leg == "spot" else 4, max(0, 4 - magnitude))
    step = F(1, 10 ** decimal_places)
    count = value / step
    lots = count.numerator // count.denominator
    if side == "buy" and count.denominator != 1:
        lots += 1
    return lots * step


def independent_plan(value, target, spot, perpetual, mark, adverse):
    """Exhaust all possible hedge lot counts using direct budget equations."""
    balance = ledger.balances(value)
    desired = max(ZERO, target - balance.short_quantity)
    spot_depth = sum((quantity for _, quantity in spot.asks), ZERO)
    perpetual_depth = sum((quantity for _, quantity in perpetual.bids), ZERO)
    feasible = []
    for count in range(1, int(desired / LOT) + 1):
        extra = count * LOT
        missing = max(ZERO, balance.short_quantity + extra - balance.spot_quantity)
        units = missing / ((1 - F(7, 10000)) * LOT)
        gross = ((units.numerator + units.denominator - 1) // units.denominator) * LOT
        if gross > spot_depth or extra > perpetual_depth:
            continue
        spot_cost = gross * independent_price(spot, "buy", gross, adverse, "spot") if gross else ZERO
        short_price = independent_price(perpetual, "sell", extra, adverse, "perpetual")
        moved = max(ZERO, spot_cost - balance.spot_cash)
        old_equity = balance.derivative_cash_without_funding + balance.short_entry_notional - balance.short_quantity * mark
        if moved and old_equity - moved < balance.short_quantity * mark:
            continue
        new_equity = old_equity - moved + extra * (short_price - mark) - extra * short_price * F(9, 20000)
        if new_equity < (balance.short_quantity + extra) * mark:
            continue
        feasible.append((extra, gross, moved))
    return max(feasible, default=(ZERO, ZERO, ZERO))


class IndependentBandArithmeticTests(unittest.TestCase):
    def funded_ledger(self, *, spot_cash=F(100), derivative_cash=F(100), quantity=F(1), entry_price=F(50), surplus=ZERO):
        start = 799 * ledger.HOUR_NS
        spot = ledger.Trade("owned", "spot", "buy", start + 100,
            quantity + surplus, entry_price, entry_price, ZERO, market="HYPE")
        short = ledger.Trade("short", "perpetual", "sell", start + 200,
            quantity, entry_price, entry_price, ZERO, entry_price, "HYPE")
        event = ledger.FundingEvent(start, ZERO, None, None, start, market="HYPE")
        return ledger.Ledger(spot_cash + (quantity + surplus) * entry_price, derivative_cash,
            (spot, short), (event,), "HYPE", margin_mode=ledger.MARKED_MARGIN)

    def test_increase_planner_matches_exhaustive_lot_budget_enumeration(self):
        randomizer = random.Random(21530)
        for case in range(70):
            value = self.funded_ledger(spot_cash=F(randomizer.randrange(0, 35)),
                derivative_cash=F(randomizer.randrange(35, 160)),
                surplus=F(randomizer.randrange(0, 4), 100))
            mark = F(randomizer.randrange(20, 90))
            spot_price = mark + F(randomizer.randrange(-8, 9), 100)
            short_price = mark + F(randomizer.randrange(-8, 9), 100)
            spot = Book(((spot_price - F(1, 100), F(5)),),
                ((spot_price, F(43, 100)), (spot_price + F(5, 100), F(179, 100))))
            perpetual = Book(((short_price, F(31, 100)), (short_price - F(5, 100), F(151, 100))),
                ((short_price + F(1, 100), F(5)),))
            target = F(1) + F(randomizer.randrange(1, 250), 100)
            adverse = F(1, 2000) if case % 2 else F(1, 400)
            expected = independent_plan(value, target, spot, perpetual, mark, adverse)
            actual = band.plan_increase(value, target, spot, perpetual, mark,
                799 * ledger.HOUR_NS + 1000, adverse)
            with self.subTest(case=case):
                self.assertEqual((actual["additional_short"], actual["gross_spot"], actual["transfer"]), expected)

    def test_signed_derivative_cash_can_fund_an_increase_from_retained_spot_cash(self):
        value = self.funded_ledger(spot_cash=ZERO, derivative_cash=F(5000), quantity=F(100))
        transfer = ledger.Transfer("unrealized-gain", "derivative_to_spot", 799 * ledger.HOUR_NS + 300,
            F(6500), F(10), "HYPE")
        value = ledger.apply_transfer(value, transfer)
        self.assertEqual(ledger.balances(value).derivative_cash_without_funding, F(-1500))
        quote = Book(((F(5), F(1000)),), ((F(501, 100), F(1000)),))
        actual = band.plan_increase(value, F(101), quote, quote, F(5), 799 * ledger.HOUR_NS + 1000, F(1, 2000))
        self.assertEqual(actual["additional_short"], F(1))
        self.assertEqual(actual["transfer"], ZERO)
        self.assertEqual((actual["additional_short"], actual["gross_spot"], actual["transfer"]),
            independent_plan(value, F(101), quote, quote, F(5), F(1, 2000)))

    def test_pending_negative_funding_blocks_new_risk(self):
        value = self.funded_ledger()
        event = ledger.FundingEvent(800 * ledger.HOUR_NS, F(-1, 10000), None, None,
            800 * ledger.HOUR_NS + 1, market="HYPE")
        value = ledger.merge_funding(value, (event,))
        quote = Book(((F(40), F(100)),), ((F(4001, 100), F(100)),))
        with self.assertRaises(ledger.UnresolvedFunding):
            band.plan_increase(value, F(2), quote, quote, F(40), 800 * ledger.HOUR_NS + 1000, ZERO)

    def test_reduction_sale_debt_preserves_accumulated_surplus(self):
        value = self.funded_ledger(surplus=F(3, 100))
        state = {"initial_surplus": "3/100"}
        cover = ledger.Trade("cover", "perpetual", "buy", 799 * ledger.HOUR_NS + 300,
            F(1, 5), F(40), F(40), ZERO, market="HYPE")
        value = ledger.apply_trade(value, cover)
        self.assertEqual(band.sale_debt(value, state), F(1, 5))
        sale = ledger.Trade("sell", "spot", "sell", 799 * ledger.HOUR_NS + 400,
            F(1, 5), F(40), F(40), ZERO, market="HYPE")
        value = ledger.apply_trade(value, sale)
        self.assertEqual(band.sale_debt(value, state), ZERO)
        balance = ledger.balances(value)
        self.assertEqual(balance.spot_quantity - balance.short_quantity, F(3, 100))

    def signal_fixture(self, close):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "manifest.json"
        path.write_text("{}")
        value = self.funded_ledger(spot_cash=ZERO, derivative_cash=F(5000), quantity=F(100))
        study = SimpleNamespace(instrument=instrument("HYPE"),
            policy={"portfolios": {"band": {"strategy": "band50"}, "fixed": {"strategy": "fixed25"}}},
            models={name: {"ledger": value, "phase": "open", "rebalance": None,
                "last_signal_boundary": -1, "insolvent": False} for name in ("band", "fixed")})
        boundary = 800 * ledger.HOUR_NS
        manifest = {"completed": {"wall_ns": boundary + 100}, "records": {
            kind: {"parsed": {"completed_rows": [{"t": 799 * source.HOUR_MS, "c": str(close)}]}}
            for kind in ("spot_candles", "perpetual_candles")}}
        return study, manifest, path, boundary

    def test_exact_band_equalities_hold_and_targets_are_delayed_absolute_quantities(self):
        for close, expected in ((F(100, 3), None), (F(200, 3), None),
                                (F(25), F(200)), (F(75), F(6666, 100))):
            study, manifest, path, boundary = self.signal_fixture(close)
            result = band.signal_decisions(study, manifest, path, boundary + 1000)
            with self.subTest(close=close):
                self.assertEqual(set(result), {"band"})
                self.assertEqual(result["band"]["nav_lower"], F(10000))
                target = result["band"]["target"]
                if expected is None:
                    self.assertIsNone(target)
                else:
                    self.assertEqual(target["target_short"], expected)
                    self.assertEqual(target["due_at_ns"], boundary + ledger.HOUR_NS)

    def test_registered_offset_excludes_early_calls_and_delays_target_to_next_slot(self):
        study, manifest, path, boundary = self.signal_fixture(F(75))
        offset = 27 * 60 * 1_000_000_000
        study.policy["observation_offset_ns"] = offset
        self.assertEqual(band.signal_decisions(study, manifest, path, boundary + offset - 1), {})
        result = band.signal_decisions(study, manifest, path, boundary + offset)
        self.assertEqual(result["band"]["target"]["due_at_ns"], boundary + ledger.HOUR_NS + offset)

    def test_nonpositive_signal_nav_sets_zero_target_and_episode_stop(self):
        study, manifest, path, boundary = self.signal_fixture(F(75))
        manifest["records"]["spot_candles"]["parsed"]["completed_rows"][0]["c"] = "1"
        manifest["records"]["perpetual_candles"]["parsed"]["completed_rows"][0]["c"] = "200"
        result = band.signal_decisions(study, manifest, path, boundary + 1000)["band"]
        self.assertLess(result["nav_lower"], 0)
        self.assertTrue(result["insolvent"])
        self.assertEqual(result["target"]["target_short"], ZERO)
        study.models["band"]["insolvent"] = True
        manifest["records"]["spot_candles"]["parsed"]["completed_rows"][0]["c"] = "200"
        later = band.signal_decisions(study, manifest, path, boundary + 2000)["band"]
        self.assertEqual(later["status"], "insolvent_episode")
        self.assertIsNone(later["target"])

    def test_native_funding_at_boundary_is_excluded_even_when_evidence_exists(self):
        study, manifest, path, boundary = self.signal_fixture(F(75))
        baseline = band.signal_decisions(study, manifest, path, boundary + 1000)
        value = study.models["band"]["ledger"]
        event = ledger.FundingEvent(boundary, F(-1), F(100), F(200), boundary + 10, market="HYPE")
        study.models["band"]["ledger"] = ledger.merge_funding(value, (event,))
        self.assertEqual(band.signal_decisions(study, manifest, path, boundary + 1000), baseline)

    def test_missing_previous_close_and_consumed_slot_cannot_create_targets(self):
        study, manifest, path, boundary = self.signal_fixture(F(75))
        manifest["records"]["spot_candles"]["parsed"]["completed_rows"] = []
        result = band.signal_decisions(study, manifest, path, boundary + 1000)
        self.assertEqual(result["band"]["status"], "source_unavailable")
        self.assertIsNone(result["band"]["target"])
        study.models["band"]["last_signal_boundary"] = boundary
        self.assertEqual(band.signal_decisions(study, manifest, path, boundary + 2000), {})


class IndependentBandObserverTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ObserveTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.price = F(70)
        self.execution_overrides = {}
        self.depth = F(1000)
        self.policy = self.fixture.policy
        self.policy.update(market="HYPE", spot_cash="5000", derivative_cash="5000",
            scenarios={"band_base": "1/2000", "band_stress": "1/400",
                       "fixed_base": "1/2000", "fixed_stress": "1/400"})
        self.policy["portfolios"] = {name: {
            "strategy": "band50" if name.startswith("band") else "fixed25",
            "spot_cash": "5000" if name.startswith("band") else "2500",
            "derivative_cash": "5000" if name.startswith("band") else "7500",
            "margin_mode": "marked_one_times"} for name in self.policy["scenarios"]}
        path = self.fixture.root / "policy.json"
        path.write_text(json.dumps(self.policy))
        self.fixture.policy_pin = source.pin(path)
        self.fixture.study = self.fixture.reload()

    def market_book(self, payload, now_ms):
        return {"coin": payload["coin"], "time": now_ms,
                "levels": [[{"px": str(self.price), "sz": str(self.depth)}],
                           [{"px": str(self.price + F(1, 100)), "sz": str(self.depth)}]]}

    def contexts(self, payload, now_ms):
        result = mixed_perpetual_metadata()
        result[1][-1].update(markPx=str(self.price), oraclePx=str(self.price), funding="0")
        return result

    def candles(self, payload, now_ms):
        request = payload["req"]
        return [dict(candle(stamp), s=request["coin"], o=str(self.price), c=str(self.price),
                     l=str(self.price - F(1)), h=str(self.price + F(1)))
                for stamp in range(request["startTime"], request["endTime"] + 1, source.HOUR_MS)]

    def funding(self, payload, now_ms):
        start = payload["startTime"] // source.HOUR_MS * source.HOUR_MS
        return [dict(funding(stamp), coin="HYPE", fundingRate="0")
                for stamp in range(start, payload["endTime"] + 1, source.HOUR_MS)]

    def fetcher(self, execution=False):
        overrides = {"spot_metadata": mixed_spot_metadata(), "funding_00": self.funding,
                     "spot_candles": self.candles, "perpetual_candles": self.candles}
        for name in ("perpetual_metadata", "perpetual_context_after", "context_before", "context_between"):
            overrides[name] = self.contexts
        for name in ("spot_book", "perpetual_book", "first_book", "second_book"):
            overrides[name] = self.market_book
        if execution:
            overrides.update(self.execution_overrides)
        return fixtures.Fetcher(self.fixture.clock, overrides)

    def decision_capture(self, output, **kwargs):
        return capture.capture_decision(output, fetcher=self.fetcher(), **kwargs)

    def execution_capture(self, output, decision, **kwargs):
        return capture.capture_execution(output, decision, fetcher=self.fetcher(True), **kwargs)

    def observe(self):
        return observe.observe(self.fixture.study, clock=self.fixture.clock,
            decision_capture=self.decision_capture, execution_capture=self.execution_capture)

    def enter_and_signal(self, price):
        _, initial = self.observe()
        self.assertEqual(initial["errors"], [])
        self.assertTrue(all(model["phase"] == "open" for model in self.fixture.study.models.values()))
        self.price = F(price)
        self.fixture.clock.advance(ledger.HOUR_NS)
        _, signal = self.observe()
        self.assertEqual(signal["executions"], [])
        for name in ("band_base", "band_stress"):
            self.assertIsNotNone(self.fixture.study.models[name]["rebalance"])
        return signal

    def test_same_entry_controls_and_restart_preserve_four_distinct_portfolios(self):
        self.observe()
        study = self.fixture.study
        self.assertEqual(len(study.models), 4)
        entry_times = {model["ledger"].trades[0].timestamp_ns for model in study.models.values()}
        hedge_times = {model["ledger"].trades[1].timestamp_ns for model in study.models.values()}
        self.assertEqual(len(entry_times), 1)
        self.assertEqual(len(hedge_times), 1)
        self.assertEqual(self.fixture.reload().models, study.models)
        before = deepcopy(study.models)
        _, repeated = self.observe()
        self.assertEqual(repeated["executions"], [])
        self.assertEqual(study.models, before)

    def test_reduction_failed_sale_restarts_without_duplicate_cover_and_preserves_surplus(self):
        self.enter_and_signal(105)
        study = self.fixture.study
        original = {name: ledger.balances(model["ledger"]) for name, model in study.models.items()}
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.execution_overrides = {"second_book": OSError("spot sale unavailable")}
        self.observe()
        for name in ("band_base", "band_stress"):
            model = study.models[name]
            self.assertEqual(len(model["ledger"].trades), 3)
            self.assertEqual(model["ledger"].trades[-1].side, "buy")
            self.assertGreater(band.sale_debt(model["ledger"], model["rebalance"]), 0)
        self.fixture.study = self.fixture.reload()
        self.execution_overrides = {}
        self.observe()
        for name in ("band_base", "band_stress"):
            model = self.fixture.study.models[name]
            balance = ledger.balances(model["ledger"])
            self.assertEqual(len(model["ledger"].trades), 4)
            self.assertEqual(len(model["ledger"].transfers), 1)
            self.assertEqual(balance.spot_quantity - balance.short_quantity,
                original[name].spot_quantity - original[name].short_quantity)
            self.assertIsNone(model["rebalance"])
        self.assertEqual(self.fixture.reload().models, self.fixture.study.models)
        for name in ("fixed_base", "fixed_stress"):
            self.assertEqual(len(self.fixture.study.models[name]["ledger"].trades), 2)

    def test_increase_failed_hedge_restarts_without_duplicate_transfer_or_spot_buy(self):
        self.enter_and_signal(35)
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.execution_overrides = {"second_book": OSError("hedge unavailable")}
        self.observe()
        for name in ("band_base", "band_stress"):
            model = self.fixture.study.models[name]
            self.assertEqual(len(model["ledger"].trades), 3)
            self.assertEqual(len(model["ledger"].transfers), 1)
            self.assertEqual(model["rebalance"]["stage"], "hedge")
        self.fixture.study = self.fixture.reload()
        self.execution_overrides = {}
        self.observe()
        for name in ("band_base", "band_stress"):
            model = self.fixture.study.models[name]
            self.assertEqual(len(model["ledger"].trades), 4)
            self.assertEqual(len(model["ledger"].transfers), 1)
            self.assertIsNone(model["rebalance"])
        self.assertEqual(self.fixture.reload().models, self.fixture.study.models)

    def test_capital_clamp_below_minimum_does_not_use_depth_partial_exemption(self):
        self.enter_and_signal(35)
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.depth = F(1)
        balance = ledger.balances(self.fixture.study.models["band_base"]["ledger"])
        mark = (balance.derivative_cash_without_funding + balance.short_entry_notional - F(5)) / (2 * balance.short_quantity)

        def constrained_context(payload, now_ms):
            body = self.contexts(payload, now_ms)
            body[1][-1]["markPx"] = str(mark)
            return body

        self.execution_overrides = {"context_before": constrained_context, "context_between": constrained_context}
        self.observe()
        model = self.fixture.study.models["band_base"]
        self.assertEqual(len(model["ledger"].trades), 2)
        self.assertEqual(len(model["ledger"].transfers), 0)
        self.assertIsNone(model["rebalance"])

    def test_subminimum_cover_remainder_retires_with_matched_inventory_retained(self):
        self.enter_and_signal(105)
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.policy["max_execution_attempts"] = 1
        model = self.fixture.study.models["band_base"]
        cover_target = F(model["rebalance"]["target_short"])
        remaining = ledger.balances(model["ledger"]).short_quantity - cover_target

        def partial_cover(payload, now_ms):
            body = self.market_book(payload, now_ms)
            body["levels"][1][0]["sz"] = str(remaining - LOT)
            return body

        self.execution_overrides = {"first_book": partial_cover}
        self.observe()
        model = self.fixture.study.models["band_base"]
        self.assertEqual(ledger.balances(model["ledger"]).short_quantity - F(model["rebalance"]["target_short"]), LOT)
        self.assertEqual(len(model["ledger"].trades), 4)
        self.execution_overrides = {}
        self.fixture.study = self.fixture.reload()
        self.observe()
        model = self.fixture.study.models["band_base"]
        self.assertEqual(len(model["ledger"].trades), 4)
        self.assertIsNone(model["rebalance"])
        self.assertEqual(ledger.balances(model["ledger"]).short_quantity, cover_target + LOT)

    def test_subminimum_paired_sale_retires_with_visible_spot_and_later_signals(self):
        self.enter_and_signal(105)
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.policy["max_execution_attempts"] = 1

        def partial_sale(payload, now_ms):
            model = self.fixture.study.models["band_base"]
            debt = band.sale_debt(model["ledger"], model["rebalance"])
            body = self.market_book(payload, now_ms)
            body["levels"][0][0]["sz"] = str(debt - LOT)
            return body

        self.execution_overrides = {"second_book": partial_sale}
        self.observe()
        model = self.fixture.study.models["band_base"]
        target = F(model["rebalance"]["target_short"])
        original_surplus = F(model["rebalance"]["initial_surplus"])
        self.assertEqual(ledger.balances(model["ledger"]).short_quantity, target)
        self.assertEqual(band.sale_debt(model["ledger"], model["rebalance"]), LOT)
        self.execution_overrides = {}
        self.fixture.study = self.fixture.reload()
        self.observe()
        model = self.fixture.study.models["band_base"]
        balance = ledger.balances(model["ledger"])
        self.assertIsNone(model["rebalance"])
        self.assertEqual(len(model["ledger"].trades), 4)
        self.assertEqual(balance.spot_quantity - balance.short_quantity, original_surplus + LOT)
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.observe()
        model = self.fixture.study.models["band_base"]
        self.assertIsNone(model["rebalance"])
        self.assertEqual(model["last_signal_boundary"], self.fixture.clock.wall_ns // ledger.HOUR_NS * ledger.HOUR_NS)
        self.assertEqual(self.fixture.reload().models, self.fixture.study.models)

    def test_tiny_cover_partial_can_accumulate_a_sellable_pair_on_retry(self):
        self.enter_and_signal(105)
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.policy["max_execution_attempts"] = 1

        def tiny_cover(payload, now_ms):
            body = self.market_book(payload, now_ms)
            body["levels"][1][0]["sz"] = str(LOT)
            return body

        self.execution_overrides = {"first_book": tiny_cover}
        self.observe()
        model = self.fixture.study.models["band_base"]
        target = F(model["rebalance"]["target_short"])
        self.assertEqual(len(model["ledger"].trades), 3)
        self.assertEqual(band.sale_debt(model["ledger"], model["rebalance"]), LOT)
        self.assertGreater(ledger.balances(model["ledger"]).short_quantity - target, F(1))
        self.execution_overrides = {}
        self.fixture.study = self.fixture.reload()
        self.observe()
        model = self.fixture.study.models["band_base"]
        self.assertEqual(ledger.balances(model["ledger"]).short_quantity, target)
        self.assertIsNone(model["rebalance"])
        self.assertEqual(len(model["ledger"].trades), 5)
        self.assertEqual(len(model["ledger"].transfers), 1)
        self.assertEqual(self.fixture.reload().models, self.fixture.study.models)

    def test_subminimum_hedge_remainder_does_not_create_a_new_small_order(self):
        self.enter_and_signal(35)
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.policy["max_execution_attempts"] = 1
        def partial_hedge(payload, now_ms):
            model = self.fixture.study.models["band_base"]
            remaining = F(model["rebalance"]["attempt_target"]) - ledger.balances(model["ledger"]).short_quantity
            body = self.market_book(payload, now_ms)
            body["levels"][0][0]["sz"] = str(remaining - LOT)
            return body

        self.execution_overrides = {"second_book": partial_hedge}
        self.observe()
        model = self.fixture.study.models["band_base"]
        self.assertEqual(F(model["rebalance"]["attempt_target"]) - ledger.balances(model["ledger"]).short_quantity, LOT)
        self.assertEqual(len(model["ledger"].trades), 4)
        self.execution_overrides = {}
        self.fixture.study = self.fixture.reload()
        self.observe()
        self.assertEqual(len(self.fixture.study.models["band_base"]["ledger"].trades), 4)

    def test_rounded_adverse_price_qualifies_the_current_hedge_minimum(self):
        self.enter_and_signal(35)
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.policy["max_execution_attempts"] = 1
        remainder = F(15, 100)

        def partial_hedge(payload, now_ms):
            model = self.fixture.study.models["band_base"]
            remaining = F(model["rebalance"]["attempt_target"]) - ledger.balances(model["ledger"]).short_quantity
            body = self.market_book(payload, now_ms)
            body["levels"][0][0]["sz"] = str(remaining - remainder)
            return body

        self.execution_overrides = {"second_book": partial_hedge}
        self.observe()
        model = self.fixture.study.models["band_base"]
        self.assertEqual(F(model["rebalance"]["attempt_target"]) - ledger.balances(model["ledger"]).short_quantity, remainder)
        self.assertEqual(len(model["ledger"].trades), 4)
        self.price = F(667, 10)

        def low_mark(payload, now_ms):
            body = self.contexts(payload, now_ms)
            body[1][-1]["markPx"] = "35"
            return body

        self.execution_overrides = {"context_between": low_mark}
        self.fixture.study = self.fixture.reload()
        self.observe()
        self.assertEqual(len(self.fixture.study.models["band_base"]["ledger"].trades), 4)

    def test_future_close_supersedes_pending_increase_without_reopening(self):
        self.enter_and_signal(35)
        effective = self.fixture.clock.wall_ns + 100_000_000
        self.fixture.study.append("close_amendment", {"effective_at_ns": effective,
            "reason": "Independent prospective exit fixture"}, self.fixture.clock)
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.observe()
        for model in self.fixture.study.models.values():
            self.assertEqual(model["phase"], "closed")
            self.assertIsNone(model["rebalance"])
            self.assertEqual(len(model["ledger"].transfers), 0)
            self.assertEqual(len(model["ledger"].trades), 4)
        self.assertEqual(self.fixture.reload().models, self.fixture.study.models)

    def test_close_effective_after_transfer_prevents_the_pending_spot_purchase(self):
        self.enter_and_signal(35)
        self.fixture.clock.advance(ledger.HOUR_NS)
        effective = self.fixture.clock.wall_ns + 5_000_000_000
        self.fixture.study.append("close_amendment", {"effective_at_ns": effective,
            "reason": "Close takes effect between transfer and spot purchase"}, self.fixture.clock)
        original_publish = observe.publish

        def move_clock_after_transfer(path, value):
            reference = original_publish(path, value)
            if value.get("kind") == "transfers":
                self.fixture.clock.advance(max(1, effective + 1 - self.fixture.clock.wall_ns))
            return reference

        with mock.patch.object(observe, "publish", side_effect=move_clock_after_transfer):
            self.observe()
        model = self.fixture.study.models["band_base"]
        self.assertEqual(len(model["ledger"].transfers), 1)
        self.assertEqual(len(model["ledger"].trades), 4)
        self.assertEqual(model["phase"], "closed")
        self.assertEqual(self.fixture.reload().models, self.fixture.study.models)

    def test_transfer_only_attempt_uses_a_new_valuation_and_resumes_existing_cash(self):
        self.enter_and_signal(35)
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.policy["max_execution_attempts"] = 1
        original_publish = observe.publish

        def stale_book_after_transfer(path, value):
            reference = original_publish(path, value)
            if value.get("kind") == "transfers":
                self.fixture.clock.advance(10_000_000_000)
            return reference

        with mock.patch.object(observe, "publish", side_effect=stale_book_after_transfer):
            _, report = self.observe()
        model = self.fixture.study.models["band_base"]
        self.assertEqual(len(model["ledger"].transfers), 1)
        self.assertEqual(len(model["ledger"].trades), 2)
        self.assertIn("-valuation", report["valuation_capture"]["path"])
        self.assertGreater(report["current"]["quote_at_ns"], model["ledger"].transfers[0].timestamp_ns)
        self.fixture.study = self.fixture.reload()
        self.observe()
        model = self.fixture.study.models["band_base"]
        self.assertEqual(len(model["ledger"].transfers), 1)
        self.assertEqual(len(model["ledger"].trades), 4)
        self.assertEqual(self.fixture.reload().models, self.fixture.study.models)

    def test_uncertain_transfer_publication_replays_once_before_continuing(self):
        self.enter_and_signal(35)
        self.fixture.clock.advance(ledger.HOUR_NS)
        original_publish = observe.publish

        def fail_after_transfer(path, value):
            reference = original_publish(path, value)
            if value.get("kind") == "transfers":
                raise OSError("published transfer with uncertain directory sync")
            return reference

        with mock.patch.object(observe, "publish", side_effect=fail_after_transfer):
            with self.assertRaises(observe.PersistenceFailure):
                self.observe()
        self.fixture.study = self.fixture.reload()
        self.assertEqual(sum(len(model["ledger"].transfers) for model in self.fixture.study.models.values()), 1)
        self.observe()
        for name in ("band_base", "band_stress"):
            model = self.fixture.study.models[name]
            self.assertEqual(len(model["ledger"].transfers), 1)
            self.assertEqual(len(model["ledger"].trades), 4)
            self.assertIsNone(model["rebalance"])
        self.assertEqual(self.fixture.reload().models, self.fixture.study.models)


if __name__ == "__main__":
    unittest.main()
