from fractions import Fraction as F
import random
import unittest

from research.hyperliquid_carry.instruments import instrument, outward_price


def enumerated_price(value, side, decimals):
    """Enumerate native decimal grids independently of magnitude arithmetic."""
    candidates = {F(0)} if side == "sell" else set()
    for places in range(decimals + 1):
        scale = 10 ** places
        scaled = value * scale
        units = scaled // 1
        if side == "buy" and scaled != units:
            units += 1
        candidate = F(units, scale)
        significant_digits = len(str(units).rstrip("0"))
        if candidate.denominator == 1 or significant_digits <= 5:
            candidates.add(candidate)
    return min(candidates) if side == "buy" else max(candidates)


class InstrumentTests(unittest.TestCase):
    def test_profiles_bind_identity_lots_and_margin(self):
        btc, hype = instrument(), instrument("HYPE")
        self.assertEqual((btc.spot_asset, btc.spot_lot, btc.perpetual_lot),
                         ("UBTC", F("0.00001"), F("0.00001")))
        self.assertEqual((hype.spot_asset, hype.spot_lot, hype.perpetual_lot),
                         ("HYPE", F("0.01"), F("0.01")))
        self.assertEqual(hype.maintenance_fraction, F("0.05"))
        self.assertEqual(hype.first_tier_limit, F(20_000_000))

    def test_native_grid_matches_independent_enumeration(self):
        rng = random.Random(712)
        values = [F("0.0000001"), F("0.0000123456"), F("0.123456"),
                  F("9.999999"), F("70.123456"), F("99999.9999"),
                  F("100000.00001"), F("1234567.89")]
        values += [F(rng.randrange(1, 10 ** 12), 10 ** rng.randrange(1, 13))
                   for _ in range(500)]
        for value in values:
            for leg, decimals in (("spot", 6), ("perpetual", 4)):
                for side in ("buy", "sell"):
                    with self.subTest(value=value, leg=leg, side=side):
                        self.assertEqual(outward_price(value, side, leg, "HYPE"),
                                         enumerated_price(value, side, decimals))

    def test_btc_preserves_integer_outward_prices(self):
        for leg in ("spot", "perpetual"):
            self.assertEqual(outward_price(F("70.123"), "buy", leg), F(71))
            self.assertEqual(outward_price(F("70.123"), "sell", leg), F(70))

    def test_unknown_market_and_invalid_price_inputs_are_rejected(self):
        for market in ("ETH", "hype", None, []):
            with self.subTest(market=market), self.assertRaises(ValueError):
                instrument(market)
        for value in (F(0), F(-1), 1.1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                outward_price(value, "buy", "spot", "HYPE")
        with self.assertRaises(ValueError):
            outward_price(F(1), "bid", "spot", "HYPE")
        with self.assertRaises(ValueError):
            outward_price(F(1), "buy", "future", "HYPE")


if __name__ == "__main__":
    unittest.main()
