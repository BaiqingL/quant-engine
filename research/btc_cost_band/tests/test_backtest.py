import copy
from decimal import Decimal, localcontext
from fractions import Fraction
import itertools
import unittest

from research.btc_cost_band import backtest as candidate
from research.btc_trend import backtest as original
from research.btc_trend.tests.test_backtest import START, bars


def evidence(latest, total="200000"):
    return {"latest_daily_close": str(latest), "sum_daily_closes": total,
            "reference_count": 200}


def synthetic_path():
    data = bars(days=5)
    for day, close in enumerate(("102", "100", "99", "100", "102")):
        data[START + day * original.DAY - original.HOUR]["close"] = Decimal(close)
    return data


class BandTests(unittest.TestCase):
    def test_exact_boundaries_and_microscopic_neighbors_against_fraction(self):
        with localcontext() as context:
            context.prec = 200
            epsilon = Decimal("1e-60")
            for boundary in (Decimal(992), Decimal(1008)):
                for close in (boundary - epsilon, boundary, boundary + epsilon):
                    for held in (False, True):
                        scaled = 200000 * Fraction(close)
                        expected = scaled >= 992 * 200000 if held else scaled > 1008 * 200000
                        self.assertEqual(candidate.band_target(evidence(close), held), expected)

    def test_inside_band_and_equalities_retain_actual_state(self):
        for held in (False, True):
            for close in ("992", "1000", "1008"):
                self.assertEqual(candidate.band_target(evidence(close), held), held)

    def test_initial_inside_band_stays_cash(self):
        result = candidate.simulate(bars(), START, START + original.DAY, Decimal("0.0005"))
        self.assertEqual(result["fill_assumptions"], 0)
        self.assertEqual(result["final_quote_units"], "10000")

    def test_actual_state_retained_and_same_targets_across_cost_scenarios(self):
        outputs = [candidate.simulate(synthetic_path(), START, START + 5 * original.DAY, slip)
                   for slip in original.SLIPPAGE.values()]
        for result in outputs:
            self.assertEqual([r["target_long"] for r in result["signals"]],
                             [True, True, False, False, True])
            self.assertEqual(result["signals"][0]["units_after"], result["signals"][1]["units_after"])
            self.assertEqual(result["fill_assumptions"], 4)
            self.assertEqual(result["policy"], candidate.POLICY)
            self.assertEqual(result["band_fraction"], "0.008")
            self.assertEqual(result["fee_bps_each_fill"], "80")
            for fill in result["ledger"]:
                self.assertLess(abs(Fraction(fill["fee"]) - Fraction(fill["notional"]) * Fraction(8, 1000)), Fraction(1, 10**40))

    def test_independent_fraction_roundtrip_accounting(self):
        data = bars()
        data[START - original.HOUR]["close"] = Decimal(102)
        data[START + original.HOUR]["open"] = Decimal(125)
        data[START + original.DAY - original.HOUR]["open"] = Decimal(150)
        for slip in original.SLIPPAGE.values():
            result = candidate.simulate(data, START, START + original.DAY, slip)
            s, fee = Fraction(slip), Fraction(8, 1000)
            quantity = Fraction(10000) / (125 * (1 + s) * (1 + fee))
            cash = quantity * 150 * (1 - s) * (1 - fee)
            fees = quantity * (125 * (1 + s) + 150 * (1 - s)) * fee
            for actual, expected in ((result["final_quote_units"], cash),
                                     (result["fees_quote_units"], fees),
                                     (result["ledger"][0]["quantity"], quantity)):
                self.assertLess(abs(Fraction(actual) - expected), Fraction(1, 10**40))

    def test_gap_inventory_and_terminal_open_remain_original(self):
        data = synthetic_path()
        del data[START + 2 * original.HOUR]
        del data[START + 2 * original.DAY + 2 * original.HOUR]
        terminal = START + 5 * original.DAY - original.HOUR
        data[terminal]["close"] = Decimal("999999")
        result = candidate.simulate(data, START, START + 5 * original.DAY, Decimal("0.0005"))
        self.assertEqual(result["unknown_equity_hours"], 1)
        self.assertEqual(result["known_cash_gap_hours"], 1)
        self.assertEqual(result["ledger"][-1]["reference_open"], "100")
        self.assertEqual(result["terminal_units"], "0")

    def test_signals_ignore_future_execution_price_and_intraday_close(self):
        data = synthetic_path()
        changed = copy.deepcopy(data)
        changed[START + original.HOUR]["open"] = Decimal(123)
        changed[START + original.HOUR]["close"] = Decimal(9000)
        outputs = [candidate.simulate(item, START, START + 5 * original.DAY, Decimal("0.0005"))
                   for item in (data, changed)]
        for key in ("target_long", "latest_daily_close", "sum_daily_closes"):
            self.assertEqual([r[key] for r in outputs[0]["signals"]],
                             [r[key] for r in outputs[1]["signals"]])

    def test_band_flip_count_never_exceeds_center_crossings(self):
        for prices in itertools.product((990, 996, 1000, 1004, 1010), repeat=5):
            band, plain, band_flips, plain_flips = False, False, 0, 0
            for price in prices:
                next_band = candidate.band_target(evidence(price), band)
                next_plain = price > 1000
                band_flips += next_band != band
                plain_flips += next_plain != plain
                band, plain = next_band, next_plain
            self.assertLessEqual(band_flips + band, plain_flips + plain)


class HookTests(unittest.TestCase):
    def simulate_hook(self, hook, **kwargs):
        return original.simulate(bars(), START, START + original.DAY, "sma200", Decimal(0),
                                 signal_policy=hook, signal_policy_label=candidate.POLICY, **kwargs)

    def test_hook_is_detached_and_receives_only_causal_fields(self):
        received = []
        def hook(item, held):
            received.append((dict(item), held))
            item["latest_daily_close"] = "999999"
            return False
        result = self.simulate_hook(hook)
        self.assertEqual(set(received[0][0]), {"latest_reference_hour_epoch", "oldest_reference_hour_epoch",
                         "reference_count", "latest_daily_close", "sum_daily_closes"})
        self.assertFalse(received[0][1])
        self.assertEqual(result["signals"][0]["latest_daily_close"], "100")
        self.assertIn("unbuffered_signal_target_long", result["signals"][0])

    def test_nonboolean_targets_rejected(self):
        for target in (None, 0, 1, "false", Decimal(1)):
            with self.assertRaisesRegex(ValueError, "nonboolean_signal_policy_target"):
                self.simulate_hook(lambda item, held: target)

    def test_unsupported_or_mislabeled_hooks_rejected(self):
        for policy, hook, label in (("cash", candidate.band_target, candidate.POLICY),
                                    ("buy_hold", candidate.band_target, candidate.POLICY),
                                    ("sma200", True, candidate.POLICY),
                                    ("sma200", candidate.band_target, "sma200"),
                                    ("sma200", candidate.band_target, " "),
                                    ("sma200", None, candidate.POLICY)):
            with self.assertRaises(ValueError):
                original.simulate(bars(), START, START + original.DAY, policy, Decimal(0),
                                  signal_policy=hook, signal_policy_label=label)

    def test_required_coverage_precedes_callback_for_all_targets(self):
        for missing in (START - original.HOUR, START + original.HOUR):
            data = bars()
            del data[missing]
            def forbidden(*args):
                self.fail("callback invoked before mandatory coverage")
            with self.assertRaisesRegex(ValueError, "required_coverage_failed"):
                original.simulate(data, START, START + original.DAY, "sma200", Decimal(0),
                                  signal_policy=forbidden, signal_policy_label=candidate.POLICY)

    def test_default_none_hook_has_identical_output_for_all_policies(self):
        for policy in ("sma200", "buy_hold", "cash"):
            for slip in original.SLIPPAGE.values():
                args = (synthetic_path(), START, START + 5 * original.DAY, policy, slip)
                self.assertEqual(original.simulate(*args), original.simulate(*args, signal_policy=None))


if __name__ == "__main__":
    unittest.main()
