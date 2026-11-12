from fractions import Fraction as F
import json
import unittest

from research.hyperliquid_carry import capture as c, ledger as l, observe as o, risk, source as s
from research.hyperliquid_carry.instruments import instrument, outward_price
from research.hyperliquid_carry.tests import test_hype_observe as hype_fixtures
from research.hyperliquid_carry.tests import test_observe as fixtures
from research.hyperliquid_carry.tests.test_source import candle, funding, perpetual_metadata, receipt, spot_metadata


XMR_TOKEN_ID = "0xbb2057659bd378d17e2e151bb04bdcaa"


def xmr_spot_metadata():
    body = spot_metadata()
    body[0]["tokens"].append({"name": "XMR1", "index": 404, "tokenId": XMR_TOKEN_ID,
                              "szDecimals": 2, "weiDecimals": 8})
    body[0]["universe"].insert(0, {"name": "@260", "index": 260, "tokens": [404, 0]})
    body[1].append({"coin": "@260", "markPx": "100"})
    return body


def xmr_perpetual_metadata():
    body = perpetual_metadata()
    body[0]["universe"].append({"name": "XMR", "szDecimals": 3,
                                "marginTableId": 5, "maxLeverage": 5})
    body[1].append({"markPx": "100", "oraclePx": "100.01", "funding": "-0.00002"})
    return body


def xmr_book(payload, now_ms):
    bid, ask = ("99.99", "100.01") if payload["coin"] == "XMR" else ("99.95", "100.05")
    return {"coin": payload["coin"], "time": now_ms,
            "levels": [[{"px": bid, "sz": "100"}], [{"px": ask, "sz": "100"}]]}


def xmr_funding(payload, now_ms):
    hour = now_ms // s.HOUR_MS * s.HOUR_MS
    return [dict(funding(stamp), coin="XMR") for stamp in (hour - s.HOUR_MS, hour)]


def xmr_candles(payload, now_ms):
    hour = now_ms // s.HOUR_MS * s.HOUR_MS
    return [dict(candle(stamp), s="XMR", o="100", c="100", l="99", h="101")
            for stamp in (hour - s.HOUR_MS, hour)]


def economic_policy():
    return {
        "market": "XMR", "margin_mode": "marked_one_times",
        "capital": {"spot_usdc": "2500", "perpetual_usdc": "7500"},
        "minimum_order_notional_usdc": "10",
        "instruments": {"perpetual_coin": "XMR", "spot_token_id": XMR_TOKEN_ID,
                        "spot_token_name": "XMR1", "spot_quote_token": "USDC",
                        "spot_quote_token_id": s.USDC_TOKEN_ID,
                        "spot_lot": "1/100", "perpetual_lot": "1/1000"},
        "margin": {"maintenance_fraction": "1/10", "first_tier_limit_usdc": None,
                   "mark_eta": "0", "selected_leverage": 1, "margin_table_id": 5},
        "funding": {"oracle_delta": "0", "payment_error_usdc": "0"},
        "costs": {"spot_fee": "7/10000", "perpetual_fee": "9/20000",
                  "adverse_per_fill": {"base": "1/2000"}},
    }


class XmrSourceTests(unittest.TestCase):
    def test_exact_identity_and_coin_join_with_distinct_native_lots(self):
        profile = instrument("XMR")
        parsed = s.parse_spot_metadata(xmr_spot_metadata(), "XMR")
        self.assertEqual(parsed["base"]["tokenId"], XMR_TOKEN_ID)
        self.assertEqual(parsed["pair"]["name"], "@260")
        self.assertEqual(parsed["context"]["coin"], "@260")
        self.assertEqual((profile.spot_lot, profile.perpetual_lot), (F(".01"), F(".001")))
        self.assertEqual(profile.maintenance_fraction, F(".1"))
        self.assertIsNone(profile.first_tier_limit)

    def test_symbol_cannot_substitute_for_wrong_token_id(self):
        body = xmr_spot_metadata()
        body[0]["tokens"][-1]["tokenId"] = "wrong-token"
        with self.assertRaisesRegex(ValueError, "xmr1_identity"):
            s.parse_spot_metadata(body, "XMR")

    def test_implicit_table_uses_documented_id_and_maximum_leverage(self):
        body = xmr_perpetual_metadata()
        self.assertFalse(any(row[0] == 5 for row in body[0]["marginTables"]))
        parsed = s.parse_perpetual_metadata(body, receipt(), "XMR")
        self.assertEqual(parsed["margin_table"]["marginTiers"], [{"lowerBound": "0", "maxLeverage": 5}])
        o.qualify_perpetual(parsed, "XMR")
        self.assertEqual(parsed["oracle"], F("100.01"))

    def test_bad_implicit_ids_and_missing_explicit_table_rejected(self):
        for table_id in (0, -1, True, 5.0, 50, 99):
            body = xmr_perpetual_metadata()
            body[0]["universe"][-1]["marginTableId"] = table_id
            with self.subTest(table_id=table_id), self.assertRaises(ValueError):
                s.parse_perpetual_metadata(body, receipt(), "XMR")
        for maximum in (True, 5.0, 0, 10):
            body = xmr_perpetual_metadata()
            body[0]["universe"][-1]["maxLeverage"] = maximum
            with self.subTest(maximum=maximum), self.assertRaises(ValueError):
                s.parse_perpetual_metadata(body, receipt(), "XMR")

    def test_unbounded_profile_requires_exact_single_tier(self):
        parsed = s.parse_perpetual_metadata(xmr_perpetual_metadata(), receipt(), "XMR")
        parsed["margin_table"]["marginTiers"].append({"lowerBound": "1000000", "maxLeverage": 2})
        with self.assertRaisesRegex(ValueError, "changed_maintenance_schedule"):
            o.qualify_perpetual(parsed, "XMR")
        parsed = s.parse_perpetual_metadata(xmr_perpetual_metadata(), receipt(), "XMR")
        parsed["margin_table"]["marginTiers"][0]["maxLeverage"] = 10
        with self.assertRaisesRegex(ValueError, "changed_maintenance_schedule"):
            o.qualify_perpetual(parsed, "XMR")

    def test_xmr_rejects_other_table_id_and_isolated_only_metadata(self):
        for field, value, message in (("marginTableId", 55, "changed_maintenance_schedule"),
                                      ("onlyIsolated", True, "perpetual_isolated_only")):
            parsed = s.parse_perpetual_metadata(xmr_perpetual_metadata(), receipt(), "XMR")
            parsed["instrument"][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, message):
                o.qualify_perpetual(parsed, "XMR")

    def test_native_per_leg_price_precision(self):
        self.assertEqual(outward_price(F(".123456"), "buy", "spot", "XMR"), F(".12346"))
        self.assertEqual(outward_price(F(".123456"), "buy", "perpetual", "XMR"), F(".124"))
        self.assertEqual(outward_price(F(".123456"), "sell", "perpetual", "XMR"), F(".123"))


class XmrObserveTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ObserveTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.policy.update(schema="hyperliquid-carry-forward-policy-v1", market="XMR",
                                   margin_mode=l.MARKED_MARGIN, spot_cash="2500", derivative_cash="7500",
                                   mark_eta="0")
        path = self.fixture.root / "policy.json"
        path.write_text(json.dumps(self.fixture.policy))
        self.fixture.policy_pin = s.pin(path)
        self.fixture.study = self.fixture.reload()

    def fetcher(self, overrides=None):
        values = {name: xmr_perpetual_metadata() for name in (
            "perpetual_metadata", "perpetual_context_after", "context_before", "context_between")}
        values.update(spot_metadata=xmr_spot_metadata(), spot_book=xmr_book, perpetual_book=xmr_book,
                      first_book=xmr_book, second_book=xmr_book, funding_00=xmr_funding,
                      perpetual_candles=xmr_candles)
        values.update(overrides or {})
        return fixtures.Fetcher(self.fixture.clock, values)

    decision_capture = hype_fixtures.HypeObserveTests.decision_capture
    execution_capture = hype_fixtures.HypeObserveTests.execution_capture
    execute = hype_fixtures.HypeObserveTests.execute
    observe = hype_fixtures.HypeObserveTests.observe

    def prepared(self):
        fixture = self.fixture
        output = fixture.root / "captures/decision"
        manifest = self.decision_capture(output, market="XMR", clock=fixture.clock)
        path = output / "manifest.json"
        o.ingest_history(fixture.study, manifest, path, fixture.clock)
        o.plan(fixture.study, manifest, path, fixture.clock)
        return path

    def test_normal_entry_native_fees_serialization_and_restart(self):
        _, report = self.observe()
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["phases"]["base"], "open")
        ledger = self.fixture.study.models["base"]["ledger"]
        self.assertEqual(ledger.margin_mode, l.MARKED_MARGIN)
        spot, short = ledger.trades
        self.assertEqual((spot.quantity, short.quantity), (F("24.97"), F("24.952")))
        self.assertEqual((spot.price, short.price), (F("100.11"), F("99.94")))
        self.assertEqual(spot.fee_asset, "XMR1")
        self.assertEqual(spot.fee_amount, F(".017479"))
        self.assertEqual(l.balances(ledger).spot_quantity, F("24.952521"))
        value = report["current"]["models"]["base"]
        self.assertEqual(value["maintenance_requirement"], F("249.52"))
        encoded = l.to_dict(ledger)
        self.assertEqual(encoded["schema"], "hyperliquid-carry-ledger-v3")
        self.assertEqual(l.from_dict(encoded), ledger)
        self.fixture.study = self.fixture.reload()
        _, replay = self.observe()
        self.assertEqual(replay["executions"], [])
        self.assertEqual(self.fixture.study.models["base"]["ledger"].trades, ledger.trades)

    def test_partial_hedge_retries_distinct_native_lot_after_restart(self):
        path = self.prepared()

        def shallow(payload, now_ms):
            body = xmr_book(payload, now_ms)
            body["levels"][0][0]["sz"] = "2.001"
            return body

        self.assertEqual(self.execute(path, "partial", {"second_book": shallow})["errors"], [])
        ledger = self.fixture.study.models["base"]["ledger"]
        self.assertEqual(ledger.trades[-1].quantity, F("2.001"))
        self.assertEqual(self.fixture.study.models["base"]["phase"], "hedging")
        self.fixture.study = self.fixture.reload()
        self.assertEqual(self.execute(path, "retry")["errors"], [])
        ledger = self.fixture.study.models["base"]["ledger"]
        self.assertEqual([trade.leg for trade in ledger.trades], ["spot", "perpetual", "perpetual"])
        self.assertEqual(l.balances(ledger).short_quantity, F("24.952"))
        self.assertEqual(self.fixture.reload().models, self.fixture.study.models)

    def test_failed_hedge_and_cover_first_close_recover_with_spot_dust(self):
        path = self.prepared()
        self.assertTrue(self.execute(path, "failed", {"second_book": OSError("missing hedge")})["errors"])
        self.fixture.study = self.fixture.reload()
        self.assertEqual(self.execute(path, "retry")["errors"], [])
        effective = self.fixture.clock.wall_ns + 100_000_000
        self.fixture.study.append("close_amendment", {"effective_at_ns": effective,
                                  "reason": "Prospective XMR fixture close"}, self.fixture.clock)
        self.fixture.clock.advance(200_000_000)
        self.assertTrue(self.execute(path, "partial-close", {"second_book": OSError("missing spot exit")})["errors"])
        self.assertEqual(l.balances(self.fixture.study.models["base"]["ledger"]).short_quantity, 0)
        self.fixture.study = self.fixture.reload()
        self.assertEqual(self.execute(path, "close-retry")["errors"], [])
        ledger = self.fixture.study.models["base"]["ledger"]
        self.assertEqual([trade.quantity for trade in ledger.trades[-2:]], [F("24.952"), F("24.95")])
        self.assertEqual(l.balances(ledger).spot_quantity, F(".002521"))
        self.assertEqual(self.fixture.study.models["base"]["phase"], "closed")
        self.assertEqual(self.fixture.reload().models, self.fixture.study.models)

    def test_unbounded_tier_current_mark_and_whole_path_margin(self):
        self.observe()
        ledger = self.fixture.study.models["base"]["ledger"]
        at = self.fixture.clock.wall_ns
        result = risk.risk_summary(ledger, [], at, at, mark=F(10**12))
        self.assertTrue(result["current_mark_sample"]["first_margin_tier_supported"])
        self.assertEqual(result["margin_tier_qualification_failures"], [])
        self.assertIsNone(result["assumptions"]["current_first_tier_limit_usdc"])
        self.assertLess(result["current_mark_sample"]["maintenance_headroom_lower"], 0)
        self.assertFalse(result["conditional_survival_supported"])

    def test_funding_reconciliation_is_bound_to_xmr(self):
        self.observe()
        self.fixture.clock.advance(l.HOUR_NS)
        original_pin, original = self.observe()
        self.assertFalse(original["current"]["models"]["base"]["funding"]["resolved"])
        self.fixture.clock.advance(l.HOUR_NS)
        _, later = self.observe()
        recovered = next(row["valuation"] for row in later["historical_quote_reconciliations"]
                         if row["original_report"] == original_pin)
        self.assertTrue(recovered["models"]["base"]["funding"]["resolved"])
        self.assertTrue(all(row.market == "XMR" for row in self.fixture.study.models["base"]["ledger"].funding_events))

    def policy_path(self, name, economic=None, changes=None):
        registration = c.write_record(self.fixture.root, name + "-economic.json", economic or economic_policy())
        policy = {**self.fixture.policy, "economic_policy": registration, "code_pins": []}
        policy.update(changes or {})
        return c.write_record(self.fixture.root, name + "-policy.json", policy)["path"]

    def test_v1_explicit_margin_registration_loads_and_absent_mode_defaults_legacy(self):
        policy, _ = o.load_policy(self.policy_path("valid"))
        self.assertEqual(policy["margin_mode"], l.MARKED_MARGIN)
        legacy = dict(self.fixture.policy)
        del legacy["margin_mode"]
        study = o.Study(self.fixture.root, legacy, self.fixture.policy_pin)
        self.assertEqual(study.models["base"]["ledger"].margin_mode, l.LEGACY_MARGIN)
        economic = economic_policy()
        del economic["margin_mode"]
        path = self.policy_path("legacy", economic)
        value = s.read_pin(s.pin(path))
        del value["margin_mode"]
        reference = c.write_record(self.fixture.root, "absent-mode-policy.json", value)
        self.assertNotIn("margin_mode", o.load_policy(reference["path"])[0])

    def test_v1_runtime_mismatches_rejected(self):
        changes = [
            {"market": "BTC"}, {"margin_mode": l.LEGACY_MARGIN}, {"margin_mode": l.MARKED_LEVERAGE},
            {"spot_cash": "5000"}, {"derivative_cash": "5000"}, {"scenarios": {"base": "0"}},
            {"minimum_order_notional": "11"}, {"oracle_delta": ".1"},
            {"payment_error_usdc": ".01"}, {"mark_eta": ".1"},
            {"selected_leverage": True}, {"selected_leverage": 2},
        ]
        for index, mutation in enumerate(changes):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                o.load_policy(self.policy_path("runtime-" + str(index), changes=mutation))

    def test_v1_economic_mismatches_rejected(self):
        changes = [
            ("costs", "spot_fee", "0"), ("costs", "perpetual_fee", "0"),
            ("margin", "maintenance_fraction", "1/20"), ("margin", "first_tier_limit_usdc", "20000000"),
            ("margin", "margin_table_id", 55), ("margin", "margin_table_id", 5.0),
            ("margin", "selected_leverage", True), ("margin", "selected_leverage", 2),
            ("margin", "mark_eta", ".1"), ("funding", "oracle_delta", ".1"),
            ("funding", "payment_error_usdc", ".01"),
            ("instruments", "perpetual_coin", "HYPE"), ("instruments", "spot_token_id", "wrong-token"),
            ("instruments", "spot_token_name", "wrong-name"), ("instruments", "spot_quote_token", "USDT"),
            ("instruments", "spot_quote_token_id", "wrong-quote"),
            ("instruments", "spot_lot", ".001"), ("instruments", "perpetual_lot", ".01"),
        ]
        for index, (section, key, value) in enumerate(changes):
            economic = economic_policy()
            economic[section][key] = value
            with self.subTest(section=section, key=key), self.assertRaises(ValueError):
                o.load_policy(self.policy_path("economic-" + str(index), economic))
        for index, field in enumerate(("margin_mode", "first_tier_limit_usdc")):
            economic = economic_policy()
            if field == "margin_mode":
                del economic[field]
            else:
                del economic["margin"][field]
            with self.assertRaises((ValueError, KeyError)):
                o.load_policy(self.policy_path("missing-" + str(index), economic))


if __name__ == "__main__":
    unittest.main()
