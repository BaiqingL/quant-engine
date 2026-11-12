from copy import deepcopy
from dataclasses import replace
from fractions import Fraction as F
import json
import unittest

from research.hyperliquid_carry import ledger as l
from research.hyperliquid_carry.instruments import instrument
from research.kraken_perpetual_paper.carry import Book


HOUR = l.HOUR_NS
LOT = instrument("HYPE").spot_lot
SPOT = Book(((F("70.121"), F(100)),), ((F("70.123"), F(100)),))
PERP = Book(((F("70.131"), F(100)),), ((F("70.133"), F(100)),))


def entered():
    ledger = l.Ledger(F(2500), F(7500), market="HYPE")
    plan = l.plan_entry(ledger, SPOT, PERP, F("70.132"), HOUR + 1, F("0.0005"))
    spot = l.spot_buy_trade(ledger, SPOT, plan["gross_spot_quantity"],
                          HOUR + 2, "spot", F("0.0005"))
    ledger = l.apply_trade(ledger, spot)
    short = l.hedge_trade(ledger, PERP, F("70.132"),
                         HOUR + 3, "short", F("0.0005"))
    ledger = l.apply_trade(ledger, short)
    event = l.FundingEvent(HOUR, F(0), None, None, HOUR + 4, market="HYPE")
    return l.merge_funding(ledger, (event,))


class HypeLedgerTests(unittest.TestCase):
    def test_entry_preserves_market_fees_dust_and_funded_wallets(self):
        ledger = entered()
        spot, short = ledger.trades
        balance = l.balances(ledger)
        self.assertEqual((spot.market, short.market), ("HYPE", "HYPE"))
        self.assertEqual((spot.fee_asset, short.fee_asset), ("HYPE", "USDC"))
        self.assertEqual(spot.price, F("70.159"))
        self.assertEqual(short.price, F("70.095"))
        self.assertEqual(spot.quantity, F("35.63"))
        self.assertEqual(short.quantity, F("35.60"))
        self.assertEqual(spot.fee_amount, F("0.024941"))
        self.assertEqual(balance.spot_quantity - balance.short_quantity, F("0.005059"))
        self.assertGreaterEqual(balance.spot_cash, 0)
        self.assertEqual(balance.derivative_cash_without_funding,
                         F(7500) - short.notional * l.PERPETUAL_FEE)
        with self.assertRaisesRegex(ValueError, "funded cash"):
            l.apply_trade(l.Ledger(F(2500), F(7500), market="HYPE"),
                          replace(spot, quantity=spot.quantity + LOT))

    def test_native_lot_and_zero_execution_price_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "instrument lot"):
            l.quote_trade(SPOT, "spot", "buy", F("0.001"), 1, "tiny", market="HYPE")
        tiny = Book(((F("0.00001"), F(1)),), ((F("0.00002"), F(1)),))
        with self.assertRaises(ValueError):
            l.quote_trade(tiny, "perpetual", "sell", LOT, 1, "zero", market="HYPE")

    def test_hedge_is_clamped_by_current_mark_and_retries_are_idempotent(self):
        ledger = entered()
        spot_only = replace(ledger, trades=ledger.trades[:1])
        short = l.hedge_trade(spot_only, PERP, F(200), HOUR + 5, "dearer-short")
        hedged = l.apply_trade(spot_only, short)
        self.assertLess(short.quantity, ledger.trades[-1].quantity)
        with self.assertRaisesRegex(ValueError, "one-times"):
            l.apply_trade(spot_only, replace(short, quantity=short.quantity + LOT))
        self.assertIs(l.apply_trade(hedged, short), hedged)

    def test_plan_greatest_size_matches_exhaustive_legal_quantities(self):
        for spot_cash, derivative_cash, mark in (
            (F(30), F(30), F(70)), (F(30), F(10), F(70)),
            (F(30), F(10), F(110)), (F(10), F(30), F(60)),
        ):
            ledger = l.Ledger(spot_cash, derivative_cash, market="HYPE")
            plan = l.plan_entry(ledger, SPOT, PERP, mark, 1, F("0.0025"))
            feasible = []
            upper = int((spot_cash / SPOT.asks[0][0]) // LOT)
            for lots in range(1, upper + 1):
                spot = l.quote_trade(SPOT, "spot", "buy", lots * LOT, 1,
                                     "spot", F("0.0025"), market="HYPE")
                quantity = ((spot.quantity - spot.fee_amount) // LOT) * LOT
                try:
                    after_spot = l.apply_trade(ledger, spot)
                    if quantity:
                        short = l.quote_trade(PERP, "perpetual", "sell", quantity,
                                              2, "short", F("0.0025"),
                                              mark=mark, market="HYPE")
                        l.apply_trade(after_spot, short)
                except ValueError:
                    continue
                feasible.append(spot.quantity)
            self.assertEqual(plan["gross_spot_quantity"], max(feasible, default=F(0)))

    def test_funding_market_is_bound_and_negative_rate_bounds_are_ordered(self):
        ledger = entered()
        event = l.FundingEvent(2 * HOUR, F("-0.0001"), F(69), F(71),
                               2 * HOUR + 1, market="HYPE")
        ledger = l.merge_funding(ledger, (event,))
        funding = l.funding_summary(ledger, 2 * HOUR + 2)
        self.assertTrue(funding["resolved"])
        self.assertEqual(funding["cash_lower"], F("35.60") * F("-0.0001") * 71)
        self.assertEqual(funding["cash_upper"], F("35.60") * F("-0.0001") * 69)
        with self.assertRaisesRegex(ValueError, "ledger market"):
            l.merge_funding(ledger, (replace(event, market="BTC"),))

    def test_cross_market_trade_and_direct_ledger_entries_are_rejected(self):
        ledger = entered()
        with self.assertRaisesRegex(ValueError, "ledger market"):
            l.apply_trade(ledger, replace(ledger.trades[0], market="BTC"))
        with self.assertRaisesRegex(ValueError, "ledger market"):
            replace(ledger, market="BTC")
        with self.assertRaisesRegex(ValueError, "ledger market"):
            replace(ledger, funding_events=(replace(ledger.funding_events[0], market="BTC"),))

    def test_hype_v2_restart_roundtrip_preserves_explicit_markets(self):
        ledger = entered()
        encoded = l.to_dict(ledger)
        self.assertEqual(encoded["schema"], "hyperliquid-carry-ledger-v2")
        self.assertEqual(encoded["market"], "HYPE")
        self.assertTrue(all(row["market"] == "HYPE"
                            for row in encoded["trades"] + encoded["funding_events"]))
        self.assertEqual(l.from_dict(json.loads(json.dumps(encoded))), ledger)
        for key in ("market", "trade", "funding"):
            changed = deepcopy(encoded)
            if key == "market":
                del changed["market"]
            else:
                collection = "trades" if key == "trade" else "funding_events"
                del changed[collection][0]["market"]
            with self.subTest(missing=key), self.assertRaises(ValueError):
                l.from_dict(changed)

    def test_btc_v1_serialization_retains_the_legacy_shape(self):
        ledger = l.Ledger()
        trade = l.quote_trade(SPOT, "spot", "buy", F(1), 1, "legacy")
        ledger = l.apply_trade(ledger, trade)
        event = l.FundingEvent(1, F(0), None, None, 2)
        ledger = l.merge_funding(ledger, (event,))
        encoded = l.to_dict(ledger)
        self.assertEqual(encoded["schema"], "hyperliquid-carry-ledger-v1")
        self.assertNotIn("market", encoded)
        self.assertTrue(all("market" not in row
                            for row in encoded["trades"] + encoded["funding_events"]))
        self.assertEqual(l.from_dict(encoded), ledger)
        encoded["market"] = "HYPE"
        with self.assertRaisesRegex(ValueError, "BTC market"):
            l.from_dict(encoded)

    def test_v2_mixed_market_serialized_entries_are_rejected(self):
        for collection in ("trades", "funding_events"):
            encoded = l.to_dict(entered())
            encoded[collection][0]["market"] = "BTC"
            with self.subTest(collection=collection), self.assertRaisesRegex(ValueError, "ledger market"):
                l.from_dict(encoded)

    def test_liquidation_uses_hype_grid_margin_and_total_initial_capital(self):
        ledger = entered()
        value = l.liquidation_value(ledger, SPOT, PERP, F(71), HOUR + 10)
        self.assertEqual(value["maintenance_requirement"], F("35.60") * 71 / 20)
        self.assertEqual(value["cash_pnl_lower"], value["cash_lower"] - 10000)
        self.assertEqual(value["spot_exit"].price, F("70.121"))
        self.assertEqual(value["perpetual_cover"].price, F("70.133"))
        self.assertEqual(value["dust_quantity"], F("0.005059"))
        overridden = l.liquidation_value(ledger, SPOT, PERP, F(71), HOUR + 10,
                                         maintenance_fraction=F("0.1"))
        self.assertEqual(overridden["maintenance_requirement"], value["maintenance_requirement"] * 2)

    def test_extra_collateral_changes_headroom_without_creating_profit(self):
        ledger = entered()
        added = replace(ledger, initial_derivative_cash=F(10000))
        first = l.liquidation_value(ledger, SPOT, PERP, F(71), HOUR + 10)
        second = l.liquidation_value(added, SPOT, PERP, F(71), HOUR + 10)
        self.assertEqual(second["cash_pnl_lower"], first["cash_pnl_lower"])
        self.assertEqual(second["maintenance_headroom_lower"], first["maintenance_headroom_lower"] + 2500)


if __name__ == "__main__":
    unittest.main()
