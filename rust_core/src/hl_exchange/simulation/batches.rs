//! Replay simultaneous stop decisions without connecting to the exchange.

use super::*;
use crate::schema::IocOutcome;

fn two_positions() -> Value {
    let mut snap = account(1.);
    let mut eth = account(-1.)["assetPositions"][0].clone();
    eth["position"]["coin"] = json!("ETH");
    snap["assetPositions"].as_array_mut().unwrap().push(eth);
    snap
}

fn batch_venue(rows: Value, cleanup: Vec<Value>) -> (Venue, HlLiveExecutor) {
    let mut script = vec![two_positions(), reply(rows)];
    script.extend(cleanup);
    let (venue, mut exec) = Venue::start(script);
    exec.unified = true;
    exec.asset_map.get_mut().unwrap().insert(
        "ETH".into(),
        HlAssetMeta {
            asset_index: 1,
            sz_decimals: 4,
            max_leverage: 20,
        },
    );
    (venue, exec)
}

fn close(coin: &str, short: bool) -> CloseRequest<'_> {
    CloseRequest {
        coin,
        short,
        size: 1.,
        mid: 100.,
        stop: Some(101),
        target: Some(102),
    }
}

#[test]
fn simultaneous_exits_settle_independently_and_leave_partial_or_failed_protection_intact() {
    for second in [
        json!({"error":"unfilled"}),
        json!({"filled":{"oid":2,"totalSz":"0.5","avgPx":"100.01"}}),
    ] {
        let rows = json!([{"filled":{"oid":1,"totalSz":"1","avgPx":"99.99"}}, second]);
        let (venue, exec) = batch_venue(rows, vec![json!([])]);
        let requests = [close("BTC", false), close("SOL", false), close("ETH", true)];
        let result = exec
            .execute_live_exits(&requests, now_epoch_seconds())
            .unwrap();
        assert_eq!(result.len(), 3);
        assert!(result[0].as_ref().unwrap().already_flat_on_exchange);
        let first = result[1].as_ref().unwrap();
        assert_eq!(first.avg_px, Some(99.99));
        let report = first.ioc.as_ref().unwrap();
        assert_eq!(report.outcome, IocOutcome::Filled);
        assert!(report.ack_epoch >= report.sent_epoch);
        if second.get("filled").is_some() {
            let partial = result[2].as_ref().unwrap().ioc.as_ref().unwrap();
            assert_eq!(partial.filled_qty, Some(0.5));
            assert_eq!(partial.outcome, IocOutcome::Partial);
            assert_eq!(partial.sent_epoch, report.sent_epoch);
        } else {
            assert!(result[2].is_err());
        }
        let sent = venue.requests();
        assert_eq!(
            types(&sent),
            ["clearinghouseState", "order", "frontendOpenOrders"]
        );
        let orders = sent[1]["orders"].as_array().unwrap();
        assert_eq!(orders.len(), 2);
        for (order, asset, buy) in [(&orders[0], 5, false), (&orders[1], 1, true)] {
            assert_eq!(order["a"], asset);
            assert_eq!(order["b"], buy);
            assert_eq!(order["r"], true);
            assert_eq!(order["s"], "1");
            assert_eq!(order["t"]["limit"]["tif"], "Ioc");
        }
    }
}

#[test]
fn ambiguous_or_duplicated_batch_never_cancels_protection() {
    let row = json!({"filled":{"oid":1,"totalSz":"1","avgPx":"99.99"}});
    for rows in [
        json!([]),
        json!([row]),
        json!([row, row]),
        json!([row, row, row]),
    ] {
        let (venue, exec) = batch_venue(rows, vec![]);
        let requests = [close("SOL", false), close("ETH", true)];
        assert!(exec
            .execute_live_exits(&requests, now_epoch_seconds())
            .is_err());
        assert_eq!(types(&venue.requests()), ["clearinghouseState", "order"]);
    }
    let (venue, exec) = batch_venue(json!([]), vec![]);
    assert!(exec
        .execute_live_exits(
            &[close("SOL", false), close("SOL", true)],
            now_epoch_seconds()
        )
        .is_err());
    assert!(venue.requests().is_empty());
}

#[test]
fn mismatch_excluded_before_submit_and_surviving_trigger_requires_cleanup() {
    let row = json!({"filled":{"oid":1,"totalSz":"1","avgPx":"100.02"}});
    let (venue, exec) = batch_venue(
        json!([row]),
        vec![json!([{"coin":"ETH","oid":101}]), reply(json!(["success"]))],
    );
    let results = exec
        .execute_live_exits(
            &[close("SOL", true), close("ETH", true)],
            now_epoch_seconds(),
        )
        .unwrap();
    assert!(results[0].is_err());
    assert_eq!(results[1].as_ref().unwrap().avg_px, Some(100.02));
    let sent = venue.requests();
    assert_eq!(
        types(&sent),
        [
            "clearinghouseState",
            "order",
            "frontendOpenOrders",
            "cancel"
        ]
    );
    assert_eq!(sent[1]["orders"].as_array().unwrap().len(), 1);
    assert_eq!(sent[1]["orders"][0]["a"], 1);
    assert_eq!(sent[3]["cancels"], json!([{"a":1,"o":101}]));
}

#[test]
fn one_tick_books_both_adverse_fills_and_persists_their_individual_stop_gaps() {
    use crate::engine::HftExecutionEngine;
    use crate::hl_perp::{hl_token_key, HlBookSnapshot, STRATEGY_SLEEVE_A};
    use crate::schema::HftPosition;
    use std::sync::Arc;

    let (venue, exec) = batch_venue(
        json!([
            {"filled":{"oid":11,"totalSz":"1","avgPx":"102.51"}},
            {"filled":{"oid":12,"totalSz":"1","avgPx":"97.51"}}
        ]),
        vec![json!([])],
    );
    let now = now_epoch_seconds();
    let dir = std::env::temp_dir().join(format!("simultaneous-stops-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let ledger = dir.join("ledger.json");
    let mut engine = HftExecutionEngine::new_with_mirror(&ledger, dir.join("mirror.json"));
    engine.set_solana_cpmm_entries_enabled(false);
    engine.hl_live = Arc::new(exec);
    {
        let mut state = engine.state.write().unwrap();
        state.mode = "LIVE".into();
        state.balances.hft_cash_usd = 420.;
        state.balances.hft_invested_usd = 80.;
        state.balances.last_ratchet_watermark_usd = 500.;
        for (coin, side, stop, mid, tp, oid) in [
            ("SOL", "LONG", 98., 97.6, 105., 1),
            ("ETH", "SHORT", 102., 102.4, 95., 3),
        ] {
            let key = hl_token_key(coin);
            state.hft_positions.insert(
                key.clone(),
                HftPosition {
                    execution_mode: "LIVE".into(),
                    chain: "hyperliquid".into(),
                    strategy_id: STRATEGY_SLEEVE_A.into(),
                    token_address: key,
                    pool_address: format!("HL_PERP:{coin}"),
                    symbol: coin.into(),
                    entry_px_usd: 100.,
                    current_px_usd: 100.,
                    peak_px_usd: 100.,
                    current_value_usd: 40.,
                    remaining_cost_usd: 40.,
                    initial_cost_usd: 40.,
                    size_coins: Some(1.),
                    side: Some(side.into()),
                    sz_decimals: Some(2),
                    stop_loss_px_usd: stop,
                    target_wave_tp_px_usd: tp,
                    hl_sl_oid: Some(oid),
                    hl_tp_oid: Some(oid + 1),
                    opened_at_epoch: now - 30.,
                    ..Default::default()
                },
            );
            engine.hl_perp.update_book(HlBookSnapshot {
                coin: coin.into(),
                mid_px: mid,
                bids: vec![(mid - 0.01, 4.)],
                asks: vec![(mid + 0.01, 4.)],
                updated_at_epoch: now,
                ..Default::default()
            });
        }
        state.validate_financial_state().unwrap();
    }
    assert_eq!(
        engine.sync_portfolio_on_tick(now).closed_or_trimmed.len(),
        2
    );
    let loaded = HftExecutionEngine::load_or_init_state(&ledger);
    assert!(loaded.hft_positions.is_empty());
    assert_eq!(loaded.balances.hft_invested_usd, 0.);
    assert_eq!(loaded.balances.realized_pnl_usd, -5.09);
    assert_eq!(loaded.balances.hft_cash_usd, 494.91);
    assert_eq!(loaded.trade_log.len(), 2);
    for event in &loaded.trade_log {
        let d = event.diagnostics.as_ref().unwrap();
        let ioc = d.hl_ioc.as_ref().unwrap();
        assert_eq!(ioc.outcome, IocOutcome::Filled);
        assert_eq!(event.symbol.as_ref(), Some(&ioc.coin));
        assert_eq!(d.stop_overshoot_bps, Some(50.));
    }
    let sent = venue.requests();
    assert_eq!(
        types(&sent),
        ["clearinghouseState", "order", "frontendOpenOrders"]
    );
    assert_eq!(sent[1]["orders"].as_array().unwrap().len(), 2);
    std::fs::remove_dir_all(dir).unwrap();
}
