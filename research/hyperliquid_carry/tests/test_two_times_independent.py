"""Independent selected-margin arithmetic and public-entrypoint checks."""
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction as F
import json
import random
from types import SimpleNamespace
import unittest

from research.hyperliquid_carry import band, ledger, observe, risk, source
from research.hyperliquid_carry.tests.test_band_independent import independent_price
from research.hyperliquid_carry.tests import test_band_recovery as recovery
from research.kraken_perpetual_paper.carry import Book


LOT = F(1, 100)
ZERO = F(0)


def settings():
    portfolios, scenarios = {}, {}
    for strategy, cash, leverage, target, lower, upper in (
        ("band_two_thirds", ("6666.66", "3333.34"), 2, "2/3", "1/2", "3/4"),
        ("band50", ("5000", "5000"), 1, "1/2", "1/3", "2/3"),
    ):
        for cost, adverse in (("base", "1/2000"), ("stress", "1/400")):
            name = strategy + "_" + cost
            portfolios[name] = {"strategy": strategy, "spot_cash": cash[0],
                "derivative_cash": cash[1], "margin_mode": "marked_leverage",
                "selected_leverage": leverage, "target_fraction": target,
                "lower_fraction": lower, "upper_fraction": upper}
            scenarios[name] = adverse
    return portfolios, scenarios


def exhaustive_increase(value, target, spot, perpetual, mark, adverse):
    """Enumerate the full lot set with independent prices and margin equations."""
    balance = ledger.balances(value)
    desired = max(ZERO, target - balance.short_quantity)
    spot_depth = sum((quantity for _, quantity in spot.asks), ZERO)
    perpetual_depth = sum((quantity for _, quantity in perpetual.bids), ZERO)
    initial_fraction = F(1, value.selected_leverage)
    withdrawal_fraction = max(initial_fraction, F(1, 10))
    best = (ZERO, ZERO, ZERO)
    for count in range(1, int(desired / LOT) + 1):
        hedge = count * LOT
        missing = max(ZERO, balance.short_quantity + hedge - balance.spot_quantity)
        count_needed = missing / ((1 - F(7, 10000)) * LOT)
        gross = ((count_needed.numerator + count_needed.denominator - 1) // count_needed.denominator) * LOT
        if gross > spot_depth or hedge > perpetual_depth:
            continue
        cost = gross * independent_price(spot, "buy", gross, adverse, "spot") if gross else ZERO
        price = independent_price(perpetual, "sell", hedge, adverse, "perpetual")
        transfer = max(ZERO, cost - balance.spot_cash)
        equity = balance.derivative_cash_without_funding + balance.short_entry_notional - balance.short_quantity * mark
        if transfer and equity - transfer < balance.short_quantity * mark * withdrawal_fraction:
            continue
        new_equity = equity - transfer + hedge * (price - mark) - hedge * price * F(9, 20000)
        if new_equity >= (balance.short_quantity + hedge) * mark * initial_fraction:
            best = hedge, gross, transfer
    return best


class TwoTimesIndependentArithmeticTests(unittest.TestCase):
    def funded(self, *, spot_cash=F(20), derivative_cash=F(60), quantity=F(1), surplus=ZERO,
               leverage=2, market="HYPE"):
        start = 799 * ledger.HOUR_NS
        price = F(50)
        trades = (
            ledger.Trade("spot", "spot", "buy", start + 1, quantity + surplus,
                price, price, ZERO, market=market),
            ledger.Trade("short", "perpetual", "sell", start + 2, quantity,
                price, price, ZERO, price, market),
        )
        funding = ledger.FundingEvent(start, ZERO, None, None, start, market=market)
        return ledger.Ledger(spot_cash + (quantity + surplus) * price, derivative_cash,
            trades, (funding,), market, margin_mode=ledger.MARKED_LEVERAGE,
            selected_leverage=leverage)

    def test_joint_two_times_plan_matches_full_independent_lot_enumeration(self):
        randomizer = random.Random(672137)
        for case in range(96):
            value = self.funded(spot_cash=F(randomizer.randrange(0, 45)),
                derivative_cash=F(randomizer.randrange(15, 100)),
                surplus=F(randomizer.randrange(0, 5), 100), leverage=1 if case % 4 == 0 else 2)
            mark = F(randomizer.randrange(20, 100))
            spot_price = mark + F(randomizer.randrange(-8, 9), 100)
            sell_price = mark + F(randomizer.randrange(-8, 9), 100)
            spot = Book(((spot_price - LOT, F(5)),),
                ((spot_price, F(31, 100)), (spot_price + F(7, 100), F(169, 100))))
            perpetual = Book(((sell_price, F(29, 100)), (sell_price - F(7, 100), F(157, 100))),
                ((sell_price + LOT, F(5)),))
            target = F(1) + F(randomizer.randrange(1, 250), 100)
            adverse = F(1, 2000) if case % 2 else F(1, 400)
            expected = exhaustive_increase(value, target, spot, perpetual, mark, adverse)
            actual = band.plan_increase(value, target, spot, perpetual, mark,
                799 * ledger.HOUR_NS + 100, adverse)
            with self.subTest(case=case):
                self.assertEqual((actual["additional_short"], actual["gross_spot"], actual["transfer"]), expected)

    def test_btc_high_selected_leverage_keeps_ten_percent_withdrawal_floor(self):
        value = self.funded(spot_cash=ZERO, derivative_cash=F(20), leverage=20, market="BTC")
        stamp = 799 * ledger.HOUR_NS + 100
        allowed = ledger.Transfer("withdraw", "derivative_to_spot", stamp, F(15), F(50), "BTC")
        result = ledger.apply_transfer(value, allowed)
        self.assertEqual(ledger.balances(result).derivative_cash_without_funding, F(5))
        self.assertEqual(result.initial_margin_fraction, F(1, 20))
        self.assertEqual(result.transfer_margin_fraction, F(1, 10))
        with self.assertRaises(ValueError):
            ledger.apply_transfer(value, replace(allowed, amount=F(1501, 100)))

    def test_two_times_gain_backed_withdrawal_allows_signed_cash(self):
        value = self.funded(spot_cash=ZERO, derivative_cash=F(3000), quantity=F(100))
        moved = ledger.apply_transfer(value, ledger.Transfer("gain-backed", "derivative_to_spot",
            799 * ledger.HOUR_NS + 100, F(4250), F(25), "HYPE"))
        balance = ledger.balances(moved)
        self.assertEqual(balance.derivative_cash_without_funding, F(-1250))
        equity = balance.derivative_cash_without_funding + balance.short_entry_notional - balance.short_quantity * 25
        self.assertEqual(equity, balance.short_quantity * 25 / 2)
        self.assertEqual(ledger.from_dict(ledger.to_dict(moved)), moved)

    def test_future_negative_funding_cannot_fund_a_new_short(self):
        value = self.funded()
        stamp = 800 * ledger.HOUR_NS
        value = ledger.merge_funding(value, (ledger.FundingEvent(stamp, F(-1, 10000), None, None,
            stamp + 1, market="HYPE"),))
        book = Book(((F(30), F(10)),), ((F(3001, 100), F(10)),))
        with self.assertRaises(ledger.UnresolvedFunding):
            band.plan_increase(value, F(2), book, book, F(30), stamp + 100, ZERO)

    def test_selected_leverage_does_not_change_maintenance_for_equal_inventory(self):
        value = self.funded(derivative_cash=F(100))
        one = replace(value, selected_leverage=1)
        stamp = 799 * ledger.HOUR_NS + 1000
        actual = risk.risk_summary(value, [], stamp, stamp, mark=F(40))
        expected = risk.risk_summary(one, [], stamp, stamp, mark=F(40))
        for result in (actual, expected):
            for key in ("selected_leverage", "initial_margin_fraction", "transfer_margin_fraction"):
                result["assumptions"].pop(key)
        self.assertEqual(actual, expected)


class TwoTimesIndependentObserverTests(unittest.TestCase):
    def setUp(self):
        self.helper = recovery.BandRecoveryTests(methodName="runTest")
        self.helper.setUp()
        self.addCleanup(self.helper.doCleanups)
        self.fixture = self.helper.fixture
        portfolios, scenarios = settings()
        self.fixture.policy.update(schema=band.SELECTED_LEVERAGE_POLICY, portfolios=portfolios,
            scenarios=scenarios, observation_offset_ns=37 * 60 * 1_000_000_000)
        self.fixture.clock.advance(self.fixture.policy["observation_offset_ns"])
        path = self.fixture.root / "policy.json"
        path.write_text(json.dumps(self.fixture.policy))
        self.fixture.policy_pin = source.pin(path)
        self.fixture.study = self.fixture.reload()

    def test_real_entry_has_separate_margins_and_same_execution_references(self):
        self.helper.entered()
        values = self.fixture.study.models
        for name, model in values.items():
            ledger_value = model["ledger"]
            balance = ledger.balances(ledger_value)
            expected_leverage = 2 if name.startswith("band_two_thirds") else 1
            self.assertEqual(ledger_value.selected_leverage, expected_leverage)
            self.assertEqual(ledger.to_dict(ledger_value)["schema"], "hyperliquid-carry-ledger-v4")
            self.assertLessEqual(balance.short_quantity, balance.spot_quantity)
            equity = balance.derivative_cash_without_funding + balance.short_entry_notional - balance.short_quantity * 70
            self.assertGreaterEqual(equity, balance.short_quantity * 70 / expected_leverage)
        self.assertGreater(ledger.balances(values["band_two_thirds_base"]["ledger"]).short_quantity,
                           ledger.balances(values["band50_base"]["ledger"]).short_quantity)
        before = deepcopy(values)
        self.helper.restart()
        self.assertEqual(self.fixture.study.models, before)
        self.assertEqual(self.helper.observe()["executions"], [])

    def test_delayed_two_times_increase_recovers_after_failed_second_leg(self):
        self.helper.entered()
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.helper.price = F(30)
        signal = self.helper.observe()
        self.assertEqual(signal["executions"], [])
        target = self.fixture.study.models["band_two_thirds_base"]["rebalance"]
        self.assertEqual(target["direction"], "increase")
        due = target["due_at_ns"]
        self.assertGreaterEqual(due, self.fixture.clock.wall_ns // ledger.HOUR_NS * ledger.HOUR_NS
                                + ledger.HOUR_NS + self.fixture.policy["observation_offset_ns"])
        self.fixture.clock.advance(ledger.HOUR_NS)
        failed = self.helper.observe({"second_book": OSError("delayed hedge source")})
        self.assertTrue(failed["executions"][0]["errors"])
        value = self.fixture.study.models["band_two_thirds_base"]["ledger"]
        self.assertEqual(len(value.transfers), 1)
        self.assertEqual([trade.leg for trade in value.trades], ["spot", "perpetual", "spot"])
        self.assertTrue(all(item.timestamp_ns >= due for item in value.transfers))
        self.helper.restart()
        self.helper.observe()
        updated = self.fixture.study.models["band_two_thirds_base"]
        self.assertEqual(len(updated["ledger"].transfers), 1)
        self.assertEqual([trade.leg for trade in updated["ledger"].trades], ["spot", "perpetual", "spot", "perpetual"])
        self.assertIsNone(updated["rebalance"])
        self.assertEqual(self.fixture.reload().models, self.fixture.study.models)

    def test_two_times_reduction_preserves_initial_surplus_through_sale_failure(self):
        self.helper.entered()
        before = ledger.balances(self.fixture.study.models["band_two_thirds_base"]["ledger"])
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.helper.price = F(100)
        self.helper.observe()
        state = self.fixture.study.models["band_two_thirds_base"]["rebalance"]
        self.assertEqual(state["direction"], "reduce")
        target = F(state["target_short"])
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.helper.observe({"second_book": OSError("sale source missing")})
        model = self.fixture.study.models["band_two_thirds_base"]
        balance = ledger.balances(model["ledger"])
        self.assertEqual(balance.short_quantity, target)
        self.assertEqual(balance.spot_quantity, before.spot_quantity)
        self.helper.restart()
        self.helper.observe()
        model = self.fixture.study.models["band_two_thirds_base"]
        balance = ledger.balances(model["ledger"])
        self.assertEqual(balance.spot_quantity - balance.short_quantity, before.spot_quantity - before.short_quantity)
        self.assertIsNone(model["rebalance"])
        self.assertEqual(len(model["ledger"].trades), 4)
        self.assertEqual(len(model["ledger"].transfers), 1)

    def test_policy_binds_both_selected_leverage_and_exact_band_fractions(self):
        policy = deepcopy(self.fixture.policy)
        economic = {"portfolios": deepcopy(policy["portfolios"]),
                    "observation_offset_ns": policy["observation_offset_ns"],
                    "allocation_rules": {"band_two_thirds": {"target": "2/3", "lower": "1/2", "upper": "3/4", "delay_hours": 1},
                                         "band50": {"target": "1/2", "lower": "1/3", "upper": "2/3", "delay_hours": 1}}}
        observe.validate_band_policy(policy, economic)
        for field, value in (("selected_leverage", 3), ("selected_leverage", True),
                             ("upper_fraction", "4/5"), ("spot_cash", "6666.67")):
            changed = deepcopy(policy)
            changed["portfolios"]["band_two_thirds_base"][field] = value
            declared = {**economic, "portfolios": deepcopy(changed["portfolios"])}
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                observe.validate_band_policy(changed, declared)

    def test_two_thirds_signal_holds_at_equalities_and_renews_insolvent_zero_target(self):
        arithmetic = TwoTimesIndependentArithmeticTests(methodName="runTest")
        value = arithmetic.funded(spot_cash=ZERO, derivative_cash=F(5000), quantity=F(100))
        boundary = 800 * ledger.HOUR_NS
        observed = boundary + self.fixture.policy["observation_offset_ns"]
        model = {"ledger": value, "phase": "open", "rebalance": None,
                 "last_signal_boundary": -1, "insolvent": False}
        study = SimpleNamespace(policy=self.fixture.policy, instrument=self.fixture.study.instrument,
                                models={"band_two_thirds_base": model})
        path = self.fixture.root / "signal-source.json"
        path.write_text("{}")
        for close, expected in ((F(50), None), (F(75), None), (F(25), F(26666, 100)), (F(80), F(8333, 100))):
            manifest = {"completed": {"wall_ns": observed}, "records": {
                name: {"parsed": {"completed_rows": [{"t": 799 * source.HOUR_MS, "c": str(close)}]}}
                for name in ("spot_candles", "perpetual_candles")}}
            decision = band.signal_decisions(study, manifest, path, observed)["band_two_thirds_base"]
            self.assertEqual(decision["nav_lower"], F(10000))
            with self.subTest(close=close):
                if expected is None:
                    self.assertIsNone(decision["target"])
                else:
                    self.assertEqual(decision["target"]["target_short"], expected)
                    self.assertEqual(decision["target"]["due_at_ns"], observed + ledger.HOUR_NS)
        model["insolvent"] = True
        manifest["records"] = {}
        renewed = band.signal_decisions(study, manifest, path, observed)["band_two_thirds_base"]
        self.assertEqual(renewed["target"]["target_short"], ZERO)
        self.assertTrue(renewed["target"]["insolvent"])
        model["ledger"] = ledger.Ledger(market="HYPE", margin_mode=ledger.MARKED_LEVERAGE, selected_leverage=2)
        closed = band.signal_decisions(study, manifest, path, observed)["band_two_thirds_base"]
        self.assertEqual(closed["status"], "insolvent_episode")
        self.assertIsNone(closed["target"])

    def test_stressed_partial_hedge_remainder_uses_rounded_price_minimum(self):
        self.helper.entered()
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.helper.price = F(30)
        self.helper.observe()
        self.fixture.clock.advance(ledger.HOUR_NS)

        def partial(payload, now_ms):
            model = self.fixture.study.models["band_two_thirds_stress"]
            remaining = F(model["rebalance"]["attempt_target"]) - ledger.balances(model["ledger"]).short_quantity
            body = self.helper.book(payload, now_ms)
            body["levels"][0][0]["sz"] = str(remaining - F(1, 5))
            return body

        self.helper.observe({"second_book": partial})
        model = self.fixture.study.models["band_two_thirds_stress"]
        self.assertEqual(F(model["rebalance"]["attempt_target"]) - ledger.balances(model["ledger"]).short_quantity, F(1, 5))
        trade_count = len(model["ledger"].trades)

        def threshold_book(payload, now_ms):
            body = self.helper.book(payload, now_ms)
            body["levels"][0][0]["px"] = "50.01"
            body["levels"][1][0]["px"] = "50.02"
            return body

        self.helper.restart()
        self.helper.observe({"second_book": threshold_book})
        model = self.fixture.study.models["band_two_thirds_stress"]
        self.assertEqual(len(model["ledger"].trades), trade_count)
        self.assertIsNone(model["rebalance"])
        self.assertEqual(model["last_rebalance_outcome"]["reason"], "remaining_hedge_below_order_minimum")

    def test_pending_negative_funding_defers_two_times_transfer_and_retains_target(self):
        self.helper.entered()
        self.fixture.clock.advance(ledger.HOUR_NS)
        self.helper.price = F(30)
        self.helper.observe()
        self.fixture.clock.advance(ledger.HOUR_NS)
        before = self.fixture.study.models["band_two_thirds_base"]["ledger"]

        original = self.helper.funding

        def negative(payload, now_ms):
            rows = original(payload, now_ms)
            rows[-1]["fundingRate"] = "-0.001"
            return rows

        self.helper.funding = negative
        report = self.helper.observe()
        after = self.fixture.study.models["band_two_thirds_base"]
        self.assertTrue(report["executions"][0]["errors"])
        self.assertEqual(after["ledger"].trades, before.trades)
        self.assertEqual(after["ledger"].transfers, ())
        self.assertIsNotNone(after["rebalance"])


if __name__ == "__main__":
    unittest.main()
