from dataclasses import replace
from fractions import Fraction as F
import unittest

from research.hyperliquid_carry import capture as c, ledger as l, observe as o, source as s
from research.hyperliquid_carry.tests import test_xmr as xmr
from research.hyperliquid_carry.tests.test_hype_source_capture import mixed_perpetual_metadata
from research.hyperliquid_carry.tests.test_ledger import book
from research.hyperliquid_carry.tests.test_source import perpetual_metadata, receipt


class EntryQualificationTests(unittest.TestCase):
    def fixture(self):
        case = xmr.XmrObserveTests(methodName="runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def test_current_and_deprecated_isolated_flags_apply_to_all_profiles(self):
        for market, metadata in (("BTC", perpetual_metadata), ("HYPE", mixed_perpetual_metadata),
                                 ("XMR", xmr.xmr_perpetual_metadata)):
            for fields in ({"onlyIsolated": True}, {"marginMode": "strictIsolated"}, {"marginMode": "noCross"}):
                with self.subTest(market=market, fields=fields):
                    parsed = s.parse_perpetual_metadata(metadata(), receipt(), market)
                    parsed["instrument"].update(fields)
                    with self.assertRaisesRegex(ValueError, "perpetual_isolated_only"):
                        o.qualify_perpetual(parsed, market)

    def test_refreshed_ineligible_context_preserves_cash_and_retries_once_after_restart(self):
        changes = (
            ({"isDelisted": True}, "perpetual_delisted"),
            ({"onlyIsolated": True}, "perpetual_isolated_only"),
            ({"marginMode": "strictIsolated"}, "perpetual_isolated_only"),
            ({"marginMode": "noCross"}, "perpetual_isolated_only"),
            ({"marginTableId": 10, "maxLeverage": 10}, "changed_maintenance_schedule"),
        )
        for fields, error in changes:
            with self.subTest(fields=fields):
                case = self.fixture()
                path = case.prepared()
                model = case.fixture.study.models["base"]
                initial, intent = model["ledger"], model["intent"]
                body = xmr.xmr_perpetual_metadata()
                body[0]["universe"][-1].update(fields)
                result = case.execute(path, "ineligible", {"context_before": body})
                self.assertIn(error, " ".join(result["errors"]))
                self.assertEqual(model["ledger"], initial)
                self.assertEqual(model["intent"], intent)
                self.assertEqual(model["phase"], "unentered")
                case.fixture.study = case.fixture.reload()
                self.assertEqual(case.execute(path, "valid-retry")["errors"], [])
                ledger = case.fixture.study.models["base"]["ledger"]
                self.assertEqual([trade.leg for trade in ledger.trades], ["spot", "perpetual"])
                self.assertEqual(case.fixture.study.models["base"]["phase"], "open")
                case.fixture.study = case.fixture.reload()
                _, report = case.observe()
                self.assertEqual(report["executions"], [])
                self.assertEqual(case.fixture.study.models["base"]["ledger"].trades, ledger.trades)

    def test_unavailable_prebuy_context_preserves_intent_without_fills(self):
        case = self.fixture()
        path = case.prepared()
        body = xmr.xmr_perpetual_metadata()
        body[1][-1]["markPx"] = "0"
        result = case.execute(path, "unavailable", {"context_before": body})
        self.assertIn("unavailable_reference", " ".join(result["errors"]))
        model = case.fixture.reload().models["base"]
        self.assertEqual(model["ledger"].trades, ())
        self.assertIsNotNone(model["intent"])
        self.assertEqual(model["phase"], "unentered")

    def test_aged_prebuy_context_rejected_even_when_spot_book_is_fresh(self):
        case = self.fixture()
        path = case.prepared()

        def delayed_book(payload, now_ms):
            case.fixture.clock.advance(6_000_000_000)
            now_ms = case.fixture.clock.wall_ns // s.MILLISECOND_NS
            return xmr.xmr_book(payload, now_ms)

        result = case.execute(path, "aged", {"first_book": delayed_book})
        self.assertIn("stale_or_regressed_reference", " ".join(result["errors"]))
        model = case.fixture.reload().models["base"]
        self.assertEqual(model["ledger"].trades, ())
        self.assertIsNotNone(model["intent"])

    def test_native_margin_modes_reject_the_normal_decision_entry(self):
        for mode in ("strictIsolated", "noCross"):
            with self.subTest(mode=mode):
                case = self.fixture()
                body = xmr.xmr_perpetual_metadata()
                body[0]["universe"][-1]["marginMode"] = mode

                def capture(output, **kwargs):
                    return c.capture_decision(output, fetcher=case.fetcher({
                        "perpetual_metadata": body, "perpetual_context_after": body}), **kwargs)

                _, report = o.observe(case.fixture.study, clock=case.fixture.clock,
                                      decision_capture=capture, execution_capture=case.execution_capture)
                self.assertEqual(report["current_metadata_qualification_error"], "perpetual_isolated_only")
                self.assertEqual(report["executions"], [])
                self.assertEqual(case.fixture.study.models["base"]["ledger"].trades, ())
                self.assertIsNone(case.fixture.study.models["base"]["intent"])

    def test_partial_hedge_recovers_without_reusing_prebuy_context(self):
        case = self.fixture()
        path = case.prepared()

        def shallow(payload, now_ms):
            body = xmr.xmr_book(payload, now_ms)
            body["levels"][0][0]["sz"] = "2.001"
            return body

        self.assertEqual(case.execute(path, "partial", {"second_book": shallow})["errors"], [])
        initial = case.fixture.study.models["base"]["ledger"]
        self.assertEqual(initial.trades[-1].quantity, F("2.001"))
        case.fixture.study = case.fixture.reload()
        invalid = xmr.xmr_perpetual_metadata()
        invalid[1][-1]["markPx"] = "0"
        result = case.execute(path, "hedge-retry", {"context_before": invalid})
        self.assertEqual(result["errors"], [])
        ledger = case.fixture.study.models["base"]["ledger"]
        self.assertEqual(ledger.trades[:2], initial.trades)
        self.assertEqual([trade.leg for trade in ledger.trades], ["spot", "perpetual", "perpetual"])
        self.assertEqual(l.balances(ledger).short_quantity, F("24.952"))
        self.assertEqual(case.fixture.reload().models, case.fixture.study.models)

    def test_hedge_source_failure_and_close_recover_after_restart(self):
        case = self.fixture()
        path = case.prepared()
        self.assertTrue(case.execute(path, "missing-hedge", {"second_book": OSError("offline")})["errors"])
        spot = case.fixture.study.models["base"]["ledger"].trades
        self.assertEqual(len(spot), 1)
        case.fixture.study = case.fixture.reload()
        self.assertEqual(case.execute(path, "retry")["errors"], [])
        self.assertEqual(case.fixture.study.models["base"]["ledger"].trades[:1], spot)
        effective = case.fixture.clock.wall_ns + 100_000_000
        case.fixture.study.append("close_amendment", {
            "effective_at_ns": effective, "reason": "Prospective qualification fixture close"}, case.fixture.clock)
        case.fixture.clock.advance(200_000_000)
        restricted = xmr.xmr_perpetual_metadata()
        restricted[0]["universe"][-1].update(isDelisted=True, marginMode="noCross")
        result = case.execute(path, "partial-close", {
            "context_before": restricted, "second_book": OSError("offline")})
        self.assertTrue(result["errors"])
        self.assertEqual(l.balances(case.fixture.study.models["base"]["ledger"]).short_quantity, 0)
        case.fixture.study = case.fixture.reload()
        invalid = xmr.xmr_perpetual_metadata()
        invalid[1][-1]["markPx"] = "0"
        result = case.execute(path, "close-retry", {"context_before": invalid, "context_between": invalid})
        self.assertEqual(result["errors"], [])
        self.assertEqual(case.fixture.study.models["base"]["phase"], "closed")
        self.assertEqual(l.balances(case.fixture.study.models["base"]["ledger"]).spot_quantity, F(".002521"))
        self.assertEqual(case.fixture.reload().models, case.fixture.study.models)

    def test_observer_and_prior_quote_reconciliation_bind_policy_minimum(self):
        case = self.fixture()
        case.observe()
        case.fixture.clock.advance(l.HOUR_NS)
        original_pin, original = case.observe()
        quote = original["current"]["models"]["base"]
        self.assertFalse(quote["funding"]["resolved"])
        self.assertEqual(quote["closing_order_qualification"]["minimum_order_notional"], F(10))
        case.fixture.clock.advance(l.HOUR_NS)
        _, later = case.observe()
        recovered = next(row["valuation"] for row in later["historical_quote_reconciliations"]
                         if row["original_report"] == original_pin)["models"]["base"]
        self.assertTrue(recovered["funding"]["resolved"])
        self.assertEqual(recovered["closing_order_qualification"], quote["closing_order_qualification"])
        self.assertEqual(recovered["spot_exit"], quote["spot_exit"])
        self.assertEqual(recovered["perpetual_cover"], quote["perpetual_cover"])

    def test_normal_partial_close_retains_and_qualifies_subminimum_spot(self):
        case = self.fixture()
        path = case.prepared()
        case.execute(path, "entry")
        effective = case.fixture.clock.wall_ns + 100_000_000
        case.fixture.study.append("close_amendment", {
            "effective_at_ns": effective, "reason": "Prospective residual fixture close"}, case.fixture.clock)
        case.fixture.clock.advance(200_000_000)

        def shallow(payload, now_ms):
            body = xmr.xmr_book(payload, now_ms)
            body["levels"][0][0]["sz"] = "24.94"
            return body

        self.assertEqual(case.execute(path, "partial-close", {"second_book": shallow})["errors"], [])
        case.fixture.study = case.fixture.reload()
        initial = case.fixture.study.models["base"]["ledger"]
        self.assertEqual(l.balances(initial).spot_quantity, F(".012521"))
        self.assertEqual(case.execute(path, "close-retry")["errors"], ["base:spot_residual_below_order_minimum"])
        _, report = case.observe()
        quote = report["current"]["models"]["base"]
        qualification = quote["closing_order_qualification"]
        self.assertEqual(report["phases"]["base"], "closing")
        self.assertEqual(case.fixture.study.models["base"]["ledger"].trades, initial.trades)
        self.assertEqual(qualification["unsupported_closing_legs"], ["spot"])
        self.assertEqual(qualification["required_closing_notionals"]["spot"], F(".999"))
        self.assertEqual(qualification["retained_inventory_if_close_unexecuted"], {
            "spot_quantity": F(".012521"), "short_quantity": F(0)})
        self.assertEqual(quote["dust_quantity"], F(".002521"))
        self.assertTrue(quote["funding"]["resolved"])


class ClosingMinimumTests(unittest.TestCase):
    def entered(self, spot=".1", short=".1"):
        ledger = l.Ledger(F(2500), F(7500), market="XMR", margin_mode=l.MARKED_MARGIN)
        ledger = l.apply_trade(ledger, l.Trade("spot", "spot", "buy", l.HOUR_NS + 10,
            F(spot), F(100), F(100), F(0), market="XMR"))
        if F(short):
            ledger = l.apply_trade(ledger, l.Trade("short", "perpetual", "sell", l.HOUR_NS + 11,
                F(short), F(100), F(100), F(0), F(100), "XMR"))
        return l.merge_funding(ledger, (l.FundingEvent(l.HOUR_NS + 1, F(0), None, None,
                                                      l.HOUR_NS + 2, market="XMR"),))

    def quote(self, ledger, spot_book=None, perpetual_book=None, **kwargs):
        return l.liquidation_value(ledger, spot_book or book("100", "101"),
            perpetual_book or book("99", "100"), F(100), l.HOUR_NS + 20, **kwargs)

    def test_minimum_requires_a_strictly_positive_exact_fraction(self):
        for invalid in (F(0), F(-1), 10, 10.0, "10", True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.quote(self.entered(), minimum_order_notional=invalid)

    def test_exact_minimum_qualifies_both_legs_and_preserves_all_legacy_fields(self):
        ledger = self.entered()
        legacy = self.quote(ledger)
        qualified = self.quote(ledger, minimum_order_notional=F(10))
        qualification = qualified.pop("closing_order_qualification")
        self.assertEqual(qualified, legacy)
        self.assertEqual(qualification["required_closing_notionals"], {"spot": F(10), "perpetual": F(10)})
        self.assertEqual(qualification["unsupported_closing_legs"], [])
        self.assertTrue(qualification["native_closing_supported_under_declared_minimum"])
        self.assertIsNone(qualification["retained_inventory_if_close_unexecuted"])

    def test_each_below_minimum_leg_and_both_legs_are_explicit(self):
        cases = (
            (".05", ".05", book("299", "300"), ["spot"]),
            (".2", ".05", book("99", "100"), ["perpetual"]),
            (".05", ".05", book("99", "100"), ["spot", "perpetual"]),
        )
        for spot, short, perpetual_book, unsupported in cases:
            with self.subTest(unsupported=unsupported):
                ledger = self.entered(spot, short)
                qualified = self.quote(ledger, perpetual_book=perpetual_book, minimum_order_notional=F(10))
                qualification = qualified.pop("closing_order_qualification")
                self.assertEqual(qualified, self.quote(ledger, perpetual_book=perpetual_book))
                self.assertEqual(qualification["unsupported_closing_legs"], unsupported)
                self.assertFalse(qualification["native_closing_supported_under_declared_minimum"])
                self.assertEqual(qualification["classification"], "hypothetical_unsupported_close")
                self.assertEqual(qualification["retained_inventory_if_close_unexecuted"], {
                    "spot_quantity": F(spot), "short_quantity": F(short)})

    def test_spot_only_and_absent_cover_use_only_the_required_intent(self):
        quote = self.quote(self.entered(".05", "0"), minimum_order_notional=F(10))
        qualification = quote["closing_order_qualification"]
        self.assertEqual(qualification["required_closing_notionals"], {"spot": F(5), "perpetual": F(0)})
        self.assertEqual(qualification["unsupported_closing_legs"], ["spot"])
        self.assertIsNone(quote["perpetual_cover"])

    def test_flat_and_fee_dust_only_need_no_closing_orders(self):
        flat = l.Ledger(market="XMR")
        closed = self.entered()
        closed = l.apply_trade(closed, l.Trade("cover", "perpetual", "buy", l.HOUR_NS + 12,
            F(".1"), F(100), F(100), F(0), market="XMR"))
        closed = l.apply_trade(closed, l.Trade("exit", "spot", "sell", l.HOUR_NS + 13,
            F(".1"), F(100), F(100), F(0), market="XMR"))
        dust = self.entered(".01", "0")
        dust = replace(dust, trades=(replace(dust.trades[0], fee_rate=l.SPOT_FEE),))
        for ledger in (flat, closed, dust):
            with self.subTest(ledger=ledger):
                quote = l.liquidation_value(ledger, None, None, None, l.HOUR_NS + 20,
                                            minimum_order_notional=F(10))
                qualification = quote["closing_order_qualification"]
                self.assertEqual(qualification["required_closing_notionals"], {"spot": F(0), "perpetual": F(0)})
                self.assertEqual(qualification["unsupported_closing_legs"], [])
                self.assertTrue(qualification["native_closing_supported_under_declared_minimum"])
                self.assertIsNone(quote["spot_exit"])
                self.assertEqual(quote["dust_quantity"], l.balances(ledger).spot_quantity)

    def test_pending_signed_funding_and_native_membership_survive_minimum_qualification(self):
        for rate in (F(".0001"), F("-.0001")):
            with self.subTest(rate=rate):
                ledger = self.entered(".05", ".05")
                native_stamp = 2 * l.HOUR_NS + 17
                event = l.FundingEvent(native_stamp, rate, None, None, native_stamp + 1, market="XMR")
                ledger = l.merge_funding(ledger, (event,))
                arguments = (ledger, book("100", "101"), book("99", "100"), F(100), native_stamp + 2)
                legacy = l.liquidation_value(*arguments)
                qualified = l.liquidation_value(*arguments, minimum_order_notional=F(10))
                qualification = qualified.pop("closing_order_qualification")
                self.assertEqual(qualified, legacy)
                self.assertEqual(qualification["unsupported_closing_legs"], ["spot", "perpetual"])
                summary = qualified["funding"]
                self.assertEqual(summary["unknown_hours"], [{
                    "hour_ns": 2 * l.HOUR_NS, "reason": "missing_oracle", "quantity": F(".05")}])
                self.assertIsNone(summary["cash_upper"] if rate > 0 else summary["cash_lower"])
                self.assertEqual(summary["cash_lower"] if rate > 0 else summary["cash_upper"], F(0))
                resolved = replace(event, oracle_lower=F(99), oracle_upper=F(101),
                                   available_at_ns=native_stamp + 3)
                ledger = l.merge_funding(ledger, (resolved,))
                matured = l.liquidation_value(ledger, *arguments[1:], evidence_at_ns=native_stamp + 3,
                                              minimum_order_notional=F(10))
                self.assertEqual(matured["closing_order_qualification"], qualification)
                self.assertEqual(matured["funding"]["payments"][0]["timestamp_ns"], native_stamp)
                self.assertEqual(matured["funding"]["payments"][0]["quantity"], F(".05"))
                self.assertTrue(matured["funding"]["resolved"])
