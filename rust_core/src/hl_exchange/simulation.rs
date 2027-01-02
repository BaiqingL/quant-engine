//! Scripted loopback replies. Only actions are retained, never signatures.
//! No external hosts, process wallet or exchange account are used.

use super::*;
use crate::util::now_epoch_seconds;
use std::io::{BufRead, BufReader, Write};
use std::net::{TcpListener, TcpStream};
use std::thread::{spawn, JoinHandle};

mod batches;

pub(crate) struct Venue {
    address: std::net::SocketAddr,
    thread: Option<JoinHandle<Vec<Value>>>,
}

impl Venue {
    pub(crate) fn unified_flat(replies: Vec<Value>) -> (Self, HlLiveExecutor) {
        let mut scripts = vec![
            json!("unifiedAccount"),
            account(0.),
            unified_usdc(500., 0., 500.),
        ];
        scripts.extend(replies);
        let (venue, mut exec) = Self::start(scripts);
        exec.unified = true;
        exec.depth_reference_usd = Some(50_000.);
        exec.asset_map.get_mut().unwrap().insert(
            "HYPE".into(),
            HlAssetMeta {
                asset_index: 17,
                sz_decimals: 2,
                max_leverage: 10,
            },
        );
        exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
        (venue, exec)
    }

    pub(crate) fn start(replies: Vec<Value>) -> (Self, HlLiveExecutor) {
        let server = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = server.local_addr().unwrap();
        let thread = spawn(move || {
            let mut replies = replies.into_iter();
            let mut requests = Vec::new();
            let mut last_nonce = 0;
            for stream in server.incoming() {
                let mut stream = stream.unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                let mut input = BufReader::new(&stream);
                let mut header = String::new();
                if input.read_line(&mut header).unwrap() == 0 {
                    break;
                }
                assert!(header.starts_with("POST /info ") || header.starts_with("POST /exchange "));
                let exchange = header.starts_with("POST /exchange ");
                let mut length = 0;
                loop {
                    header.clear();
                    assert!(input.read_line(&mut header).unwrap() > 0);
                    if header == "\r\n" {
                        break;
                    }
                    if let Some(value) = header.to_lowercase().strip_prefix("content-length:") {
                        length = value.trim().parse().unwrap();
                    }
                }
                let mut body = vec![0; length];
                input.read_exact(&mut body).unwrap();
                let request: Value = serde_json::from_slice(&body).unwrap();
                if exchange {
                    assert!(request["action"].is_object());
                    assert!(request["signature"]["r"].is_string());
                    assert!(request["signature"]["s"].is_string());
                    assert!(request["signature"]["v"].is_u64());
                    let nonce = request["nonce"].as_u64().unwrap();
                    assert!(nonce > last_nonce);
                    last_nonce = nonce;
                } else {
                    assert!(request.get("signature").is_none());
                }
                requests.push(request.get("action").unwrap_or(&request).clone());
                let reply = replies.next().unwrap_or(Value::Null).to_string();
                write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{reply}",
                    reply.len()
                )
                .unwrap();
            }
            requests
        });

        let mut exec = HlLiveExecutor::paper_for_test();
        exec.api_base_url = format!("http://{address}");
        exec.http = ureq::AgentBuilder::new()
            .timeout(Duration::from_secs(2))
            .build();
        exec.is_mainnet = false;
        exec.requested_mode = "LIVE".into();
        exec.account_address = Some(format!("0x{}", "ab".repeat(20)));
        exec.signer = Some(HlAgentSigner::from_hex_key(tests::SDK_TEST_PRIV_KEY).unwrap());
        exec.config_blocker = None;
        exec.asset_map.get_mut().unwrap().insert(
            "SOL".into(),
            HlAssetMeta {
                asset_index: 5,
                sz_decimals: 2,
                max_leverage: 20,
            },
        );
        (
            Self {
                address,
                thread: Some(thread),
            },
            exec,
        )
    }

    pub(crate) fn requests(mut self) -> Vec<Value> {
        drop(TcpStream::connect(self.address).unwrap());
        self.thread.take().unwrap().join().unwrap()
    }
}

impl Drop for Venue {
    fn drop(&mut self) {
        if let Some(thread) = self.thread.take() {
            let _ = TcpStream::connect(self.address);
            let _ = thread.join();
        }
    }
}

pub(crate) fn account(szi: f64) -> Value {
    let positions = if szi == 0.0 {
        json!([])
    } else {
        json!([{"position":{"coin":"SOL","szi":szi,"entryPx":"100","positionValue":szi.abs()*100.0,
            "unrealizedPnl":"0","marginUsed":"40"}}])
    };
    json!({"assetPositions":positions,"marginSummary":{"accountValue":"500","totalMarginUsed":"40"},
           "withdrawable":"460"})
}

pub(crate) fn reply(rows: Value) -> Value {
    json!({"status":"ok","response":{"data":{"statuses":rows}}})
}

fn fill(size: f64) -> Value {
    reply(json!([{"filled":{"oid":900,"totalSz":size,"avgPx":"100"}}]))
}

pub(crate) fn types(requests: &[Value]) -> Vec<&str> {
    requests
        .iter()
        .map(|row| row["type"].as_str().unwrap())
        .collect()
}

#[test]
fn signed_canary_round_trip_replaces_the_stop_then_cancels_only_current_protection() {
    for buy in [true, false] {
        let (szi, stop, tighter, target) = if buy {
            (1., 98., 99., 104.)
        } else {
            (-1., 102., 101., 96.)
        };
        let resting = |oid: u64| reply(json!([{"resting":{"oid":oid}}]));
        let (venue, exec) = Venue::start(vec![
            account(0.0),
            json!({"status":"ok"}),
            fill(1.0),
            resting(901),
            json!({"status":"ok"}),
            resting(902),
            account(szi),
            resting(903),
            account(szi),
            fill(1.0),
            reply(json!(["success", "success"])),
            account(0.0),
        ]);
        exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
        let entry = exec
            .execute_live_entry("SOL", buy, 1., 100., 5., 40., stop, target)
            .unwrap()
            .unwrap();
        assert_eq!(entry.entry_oid, Some(900));
        assert_eq!(entry.sl_oid, Some(901));
        assert_eq!(entry.tp_oid, Some(902));
        assert!(exec
            .check_order_budget("ETH", 10., now_epoch_seconds())
            .is_err());
        let new_stop = exec
            .ratchet_live_stop("SOL", !buy, 1., stop, tighter, entry.sl_oid)
            .unwrap();
        assert_eq!(new_stop, Some(903));
        let close = exec
            .execute_live_exit(
                "SOL",
                !buy,
                1.,
                100.,
                new_stop,
                entry.tp_oid,
                now_epoch_seconds(),
            )
            .unwrap();
        assert_eq!(close.filled_sz, 1.);
        assert!(!close.already_flat_on_exchange);
        let final_state = exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
        assert!(final_state.positions.is_empty());
        assert!(exec
            .check_order_budget("ETH", 10., now_epoch_seconds())
            .is_ok());

        let actions = venue.requests();
        assert_eq!(
            types(&actions),
            [
                "clearinghouseState",
                "updateLeverage",
                "order",
                "order",
                "updateIsolatedMargin",
                "order",
                "clearinghouseState",
                "batchModify",
                "clearinghouseState",
                "order",
                "cancel",
                "clearinghouseState"
            ]
        );
        assert_eq!(actions[1]["isCross"], false);
        assert_eq!(actions[1]["leverage"], 3);
        assert_eq!(actions[2]["orders"][0]["t"]["limit"]["tif"], "Ioc");
        assert_eq!(actions[2]["orders"][0]["b"], buy);
        assert_eq!(actions[2]["orders"][0]["r"], false);
        assert_eq!(
            actions[3]["orders"][0]["t"]["trigger"]["triggerPx"],
            stop.to_string()
        );
        assert_eq!(actions[5]["orders"][0]["t"]["limit"]["tif"], "Alo");
        let change = &actions[7]["modifies"][0];
        assert_eq!(change["oid"], 901);
        assert_eq!(
            change["order"]["t"]["trigger"]["triggerPx"],
            tighter.to_string()
        );
        for order in [
            &actions[3]["orders"][0],
            &actions[5]["orders"][0],
            &change["order"],
            &actions[9]["orders"][0],
        ] {
            assert_eq!(order["b"], !buy);
            assert_eq!(order["r"], true);
            assert_eq!(order["s"], "1");
        }
        assert_eq!(
            actions[10]["cancels"],
            json!([{"a":5,"o":903},{"a":5,"o":902}])
        );
    }
}

#[test]
fn kill_reports_only_confirmed_cancels_and_verified_closes() {
    for filled in [0.0, 0.25, 1.0] {
        let order = if filled == 0.0 {
            reply(json!([{"error":"unfilled"}]))
        } else {
            fill(filled)
        };
        let (venue, exec) = Venue::start(vec![
            json!([{"coin":"SOL","oid":1},{"coin":"SOL","oid":2}]),
            reply(json!(["success",{"error":"cancel rejected"}])),
            account(-1.0),
            json!({"SOL":"100"}),
            order,
            json!([{"coin":"SOL","oid":2}]),
            account(-1.0 + filled),
        ]);
        let result = exec.activate_kill_switch("offline simulation").unwrap();
        assert_eq!(result["attempted_cancellations"], 2);
        assert_eq!(result["canceled_orders"], 1);
        assert_eq!(result["attempted_closes"], 1);
        assert_eq!(result["flattened_positions"], u64::from(filled == 1.0));
        assert_eq!(result["remaining_positions"], u64::from(filled != 1.0));
        assert_eq!(result["remaining_orders"], 1);
        assert_eq!(result["exchange_clear"], false);
        assert!(exec.kill_switch_active());
        let sent = venue.requests();
        assert_eq!(
            types(&sent),
            [
                "openOrders",
                "cancel",
                "clearinghouseState",
                "allMids",
                "order",
                "openOrders",
                "clearinghouseState"
            ]
        );
        assert_eq!(sent[4]["orders"][0]["r"], true);
        assert_eq!(sent[4]["orders"][0]["b"], true);
    }
}

#[test]
fn account_read_in_flight_during_a_fill_cannot_restore_a_spent_budget() {
    let (venue, exec) = Venue::start(vec![account(0.), account(1.)]);
    let now = now_epoch_seconds();
    let version = exec.snapshot_generation.load(Ordering::Acquire);
    let before = exec.sync_clearinghouse_state(now).unwrap();
    exec.invalidate_account();
    assert!(exec
        .publish_account(version, now, Ok(before.clone()))
        .is_err());
    assert!(exec.check_order_budget("SOL", 40., now).is_err());
    exec.sync_clearinghouse_state(now).unwrap();
    assert!(exec.publish_account(version, now, Ok(before)).is_err());
    assert!(exec
        .publish_account(version, now, Err("delayed error".into()))
        .is_err());
    assert_eq!(exec.build_telemetry().exchange_open_positions, Some(1));
    assert!(exec.check_order_budget("SOL", 40., now).is_err());
    assert_eq!(venue.requests().len(), 2);
}

#[test]
fn malformed_snapshot_never_looks_flat_or_leaves_a_stale_entry_permission() {
    let (venue, exec) = Venue::start(vec![account(0.0), json!({})]);
    exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
    assert!(exec
        .check_order_budget("SOL", 40.0, now_epoch_seconds())
        .is_ok());
    assert!(exec.sync_clearinghouse_state(now_epoch_seconds()).is_err());
    assert!(exec
        .check_order_budget("SOL", 40.0, now_epoch_seconds())
        .is_err());
    assert!(exec
        .build_telemetry()
        .last_clearinghouse_sync_epoch
        .is_none());
    assert_eq!(venue.requests().len(), 2);
}

#[test]
fn full_partial_unfilled_and_flat_exits_have_distinct_ledger_evidence() {
    for filled in [0.0, 0.25, 1.0] {
        let order = if filled == 0.0 {
            reply(json!([{"error":"unfilled"}]))
        } else {
            fill(filled)
        };
        let (venue, exec) = Venue::start(vec![
            account(1.0),
            order,
            reply(json!(["success", "success"])),
        ]);
        let result = exec.execute_live_exit(
            "SOL",
            false,
            1.0,
            100.0,
            Some(1),
            Some(2),
            now_epoch_seconds(),
        );
        if filled == 0.0 {
            assert!(result.is_err());
        } else {
            let booked = result.unwrap();
            assert_eq!(booked.filled_sz, filled);
            assert_eq!(booked.avg_px, Some(100.0));
            assert!(!booked.already_flat_on_exchange);
        }
        let sent = venue.requests();
        if filled == 1.0 {
            assert_eq!(types(&sent), ["clearinghouseState", "order", "cancel"]);
        } else {
            assert_eq!(types(&sent), ["clearinghouseState", "order"]);
        }
        assert_eq!(sent[1]["orders"][0]["r"], true);
        assert_eq!(sent[1]["orders"][0]["b"], false);
    }
    for remote in [0.0, -1.0, 2.0] {
        let (venue, exec) = Venue::start(vec![account(remote)]);
        let result = exec.execute_live_exit(
            "SOL",
            false,
            1.0,
            100.0,
            Some(1),
            Some(2),
            now_epoch_seconds(),
        );
        if remote == 0.0 {
            let flat = result.unwrap();
            assert!(flat.already_flat_on_exchange);
            assert_eq!(flat.filled_sz, 0.0);
            assert!(flat.avg_px.is_none());
        } else {
            assert!(result.is_err());
        }
        assert_eq!(types(&venue.requests()), ["clearinghouseState"]);
    }
}

#[test]
fn a_rejected_stop_modification_does_not_cancel_the_working_trigger() {
    let (venue, exec) = Venue::start(vec![
        account(1.0),
        reply(json!([{"error":"modify rejected"}])),
    ]);
    assert!(exec
        .ratchet_live_stop("SOL", false, 1.0, 90.0, 95.0, Some(1))
        .is_err());
    assert_eq!(
        types(&venue.requests()),
        ["clearinghouseState", "batchModify"]
    );
}

#[test]
fn a_stop_change_needs_a_known_order_and_matching_live_position() {
    let (venue, exec) = Venue::start(vec![account(-1.0)]);
    assert!(exec
        .ratchet_live_stop("SOL", false, 1.0, 90.0, 95.0, None)
        .is_err());
    assert!(exec
        .ratchet_live_stop("SOL", false, 1.0, 90.0, 95.0, Some(7))
        .is_err());
    assert!(exec
        .ratchet_live_stop("SOL", true, 0.75, 120.0, 110.0, Some(7))
        .is_err());
    exec.latch_halt("manual");
    assert!(exec
        .ratchet_live_stop("SOL", true, 1.0, 120.0, 110.0, Some(7))
        .is_err());
    assert_eq!(types(&venue.requests()), ["clearinghouseState"]);
}

#[test]
fn unexpected_ioc_lot_requires_reconciliation_before_more_orders() {
    for size in [1.1, 0.001] {
        let (venue, exec) = Venue::start(vec![account(0.0), json!({"status":"ok"}), fill(size)]);
        exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
        assert!(exec
            .execute_live_entry("SOL", true, 1.0, 100.0, 5.0, 40.0, 98.0, 104.0)
            .is_err());
        assert!(exec.entry_hold.read().unwrap().is_some());
        assert_eq!(
            types(&venue.requests()),
            ["clearinghouseState", "updateLeverage", "order"]
        );
    }
}

#[test]
fn order_preflight_requires_an_installed_unbreached_utc_anchor() {
    let (venue, exec) = Venue::start(vec![]);
    let mut state = crate::schema::PortfolioState {
        mode: "LIVE".into(),
        ..Default::default()
    };
    state.balances.hft_cash_usd = 500.0;
    let snapshot = HlClearinghouseSnapshot::parse(&account(0.0), 86401.0).unwrap();
    *exec.last_snapshot.write().unwrap() = Some(snapshot);
    for (anchor, ready) in [
        (None, false),
        (Some((0, 500.0)), false),
        (Some((1, 520.0)), false),
        (Some((1, 500.0)), true),
    ] {
        *exec.day_anchor.lock().unwrap() = anchor;
        assert_eq!(exec.check_order_budget("SOL", 10.0, 86402.0).is_ok(), ready);
        assert_eq!(exec.entry_budget(&state, 500.0, 86402.0).is_ok(), ready);
        assert_eq!(
            exec.readiness_for(&state, 500.0, 86402.0).entries_blocked,
            Some(!ready)
        );
    }
    assert!(venue.requests().is_empty());
}

#[test]
fn a_missing_cancel_ack_checks_remaining_protection_before_reopening() {
    for (orders, held) in [
        (json!([]), false),
        (json!([{"oid":2}]), true),
        (Value::Null, true),
    ] {
        let (venue, exec) = Venue::start(vec![
            account(1.0),
            fill(1.0),
            reply(json!(["success",{"error":"not found"}])),
            orders,
        ]);
        let done = exec
            .execute_live_exit(
                "SOL",
                false,
                1.0,
                100.0,
                Some(1),
                Some(2),
                now_epoch_seconds(),
            )
            .unwrap();
        assert_eq!(done.filled_sz, 1.0);
        assert_eq!(exec.entry_hold.read().unwrap().is_some(), held);
        assert_eq!(
            types(&venue.requests()),
            ["clearinghouseState", "order", "cancel", "openOrders"]
        );
    }
}

#[test]
fn partial_entry_arms_only_its_fill_and_pauses_on_missing_protection() {
    let (venue, exec) = Venue::start(vec![
        account(0.0),
        json!({"status":"ok"}),
        fill(0.5),
        reply(json!([{"error":"no stop"}])),
        json!({"status":"ok"}),
        reply(json!([{"resting":{"oid":15}}])),
    ]);
    let open = || exec.execute_live_entry("SOL", true, 1.0, 100.0, 5.0, 40.0, 98.0, 104.0);
    assert!(open().is_err());
    exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
    let executed = open().unwrap().unwrap();
    assert_eq!(executed.filled_sz, 0.5);
    assert_eq!(executed.sl_oid, None);
    assert_eq!(executed.tp_oid, Some(15));
    assert!(exec.entry_hold.read().unwrap().is_some());
    assert!(!exec.kill_switch_active());
    assert!(open().is_err());
    let sent = venue.requests();
    assert_eq!(
        types(&sent),
        [
            "clearinghouseState",
            "updateLeverage",
            "order",
            "order",
            "updateIsolatedMargin",
            "order"
        ]
    );
    assert_eq!(sent[1]["isCross"], false);
    assert_eq!(sent[2]["orders"][0]["r"], false);
    assert_eq!(sent[4]["ntli"], 3_333_333);
    for i in [3, 5] {
        assert_eq!(sent[i]["orders"][0]["r"], true);
        assert_eq!(sent[i]["orders"][0]["s"], "0.5");
        assert_eq!(sent[i]["orders"][0]["b"], false);
    }
}

#[test]
fn daily_breaker_can_refresh_its_own_account_without_recursing() {
    let mut lower = account(0.0);
    lower["marginSummary"]["accountValue"] = json!("490");
    let (venue, exec) = Venue::start(vec![
        account(0.0),
        lower.clone(),
        json!([]),
        lower.clone(),
        json!([]),
        lower,
    ]);
    exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
    exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
    assert!(exec.kill_switch_active());
    assert_eq!(exec.build_telemetry().daily_loss_pct, Some(2.0));
    assert_eq!(venue.requests().len(), 6);
}

#[test]
fn only_proven_native_closes_reach_the_durable_ledger_once() {
    use crate::engine::HftExecutionEngine;
    use crate::schema::HftPosition;
    use std::sync::Arc;
    let now = 1_800_000_000.0;
    for (quantity, settled) in [(0.5, false), (1.0, true)] {
        let dir = std::env::temp_dir().join(format!("hl-close-{}-{quantity}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let ledger = dir.join("ledger.json");
        let mirror = dir.join("mirror.json");
        let (venue, exec) = Venue::start(vec![
            account(0.0),
            json!([{"dir":"Close Long","side":"A","coin":"SOL","oid":46,"tid":6,
                "sz":quantity,"px":"110","time":1_799_999_900_000_u64,"fee":"0.02","feeToken":"USDC"}]),
            reply(json!(["success", "success"])),
        ]);
        exec.sync_clearinghouse_state(now - 1.0).unwrap();
        let mut engine = HftExecutionEngine::new_with_mirror(&ledger, &mirror);
        engine.hl_live = Arc::new(exec);
        {
            let mut state = engine.state.write().unwrap();
            state.mode = "LIVE".into();
            state.balances.hft_cash_usd = 460.0;
            state.balances.hft_invested_usd = 40.0;
            state.balances.last_ratchet_watermark_usd = 500.0;
            state.hft_positions.insert(
                "HL:SOL".into(),
                HftPosition {
                    execution_mode: "LIVE".into(),
                    chain: "hyperliquid".into(),
                    symbol: "SOL".into(),
                    token_address: "HL:SOL".into(),
                    pool_address: "HL_PERP:SOL".into(),
                    entry_px_usd: 100.0,
                    initial_cost_usd: 40.0,
                    remaining_cost_usd: 40.0,
                    current_px_usd: 100.0,
                    current_value_usd: 40.0,
                    size_coins: Some(1.0),
                    side: Some("LONG".into()),
                    hl_tp_oid: Some(46),
                    hl_sl_oid: Some(45),
                    opened_at_epoch: now - 1000.0,
                    ..Default::default()
                },
            );
            state.validate_financial_state().unwrap();
        }
        assert_eq!(
            engine.sync_portfolio_on_tick(now).closed_or_trimmed.len(),
            usize::from(settled)
        );
        assert!(engine
            .sync_portfolio_on_tick(now + 0.5)
            .closed_or_trimmed
            .is_empty());
        let loaded = HftExecutionEngine::load_or_init_state(&ledger);
        assert_eq!(loaded.hft_positions.is_empty(), settled);
        assert_eq!(
            loaded.balances.hft_cash_usd,
            if settled { 509.98 } else { 460.0 }
        );
        assert_eq!(
            loaded.balances.realized_pnl_usd,
            if settled { 9.98 } else { 0.0 }
        );
        assert_eq!(loaded.trade_log.len(), usize::from(settled));
        let sent = venue.requests();
        if settled {
            assert_eq!(
                types(&sent),
                ["clearinghouseState", "userFillsByTime", "cancel"]
            );
            assert_eq!(loaded.trade_log[0].action, crate::hl_perp::ACTION_HL_EXIT);
        } else {
            assert_eq!(types(&sent), ["clearinghouseState", "userFillsByTime"]);
            assert!(engine
                .hl_live
                .entry_budget(&loaded, 500.0, now + 0.5)
                .is_err());
        }
        std::fs::remove_dir_all(dir).unwrap();
    }
}

#[test]
fn entry_hold_survives_restart_and_cannot_move_to_another_network_or_account() {
    let dir = std::env::temp_dir().join(format!("hl-hold-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("ledger.json");
    let (_venue, mut exec) = Venue::start(vec![account(0.0)]);
    exec.restore_guard(&path).unwrap();
    exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
    exec.hold_entries("check fills");
    let (_venue2, mut restored) = Venue::start(vec![account(0.0)]);
    restored.restore_guard(&path).unwrap();
    assert_eq!(
        restored.entry_hold.read().unwrap().as_deref(),
        Some("check fills")
    );
    restored
        .sync_clearinghouse_state(now_epoch_seconds())
        .unwrap();
    assert!(restored
        .check_order_budget("SOL", 40.0, now_epoch_seconds())
        .is_err());
    assert!(!restored.kill_switch_active());
    restored.is_mainnet = true;
    assert!(restored.restore_guard(&path).is_err());
    restored.is_mainnet = false;
    restored.account_address = Some(format!("0x{}", "01".repeat(20)));
    assert!(restored.restore_guard(&path).is_err());
    std::fs::remove_dir_all(dir).unwrap();
}

pub(crate) fn unified_usdc(total: f64, hold: f64, available: f64) -> Value {
    json!({
        "balances":[{"coin":"USDC","token":0,"total":total.to_string(),"hold":hold.to_string()}],
        "tokenToAvailableAfterMaintenance":[[0,available.to_string()]]
    })
}

#[test]
fn inspection_queries_funded_parent_and_returns_only_masked_identities() {
    let agent = format!("0x{}", "cd".repeat(20));
    let parent = format!("0x{}", "ab".repeat(20));
    let (venue, mut exec) = Venue::start(vec![
        json!({"role":"agent","data":{"user":parent}}),
        json!([{"address":agent,"validUntil":4_102_444_800_000u64}]),
        json!("unifiedAccount"),
        account(0.0),
        unified_usdc(1250.0, 100.0, 1150.0),
        json!([]),
    ]);
    exec.signer = None;
    exec.account_address = None;
    exec.requested_mode = "PAPER".into();
    let report = serde_json::to_value(exec.inspect_agent(&agent).unwrap()).unwrap();
    assert_eq!(report["read_only"], true);
    assert_eq!(report["fresh_ledger_base_usd"], 1150.0);
    assert_eq!(report["total_usdc"], 1250.0);
    assert_eq!(report["trigger_if_first_observation_usd"], 1225.0);
    assert!(!report.to_string().contains(&agent));
    assert!(!report.to_string().contains(&parent));
    assert!(exec.last_snapshot.read().unwrap().is_none());
    assert!(exec.day_anchor.lock().unwrap().is_none());
    let requests = venue.requests();
    assert_eq!(
        types(&requests),
        [
            "userRole",
            "extraAgents",
            "userAbstraction",
            "clearinghouseState",
            "spotClearinghouseState",
            "openOrders"
        ]
    );
    assert_eq!(requests[0]["user"], agent);
    assert!(requests[1..].iter().all(|r| r["user"] == parent));
}

#[test]
fn named_agent_must_match_the_parent_and_remain_current_to_open() {
    let parent = format!("0x{}", "ab".repeat(20));
    let signer = || HlAgentSigner::from_hex_key(tests::SDK_TEST_PRIV_KEY).unwrap();
    let agent = signer().agent_address().to_string();
    let expiry = 4_102_444_800_000u64;
    for valid in [false, true] {
        let (venue, mut exec) = Venue::start(vec![
            json!({"role":"agent","data":{"user":parent}}),
            json!([{"address":agent,"validUntil":expiry}]),
            json!("unifiedAccount"),
        ]);
        exec.signer = None;
        exec.unified = true;
        if !valid {
            exec.account_address = Some(format!("0x{}", "fe".repeat(20)));
        }
        assert_eq!(exec.bind_named_agent(signer()).is_ok(), valid);
        assert_eq!(exec.wallet_configured(), valid);
        if valid {
            let at = expiry as f64 / 1_000.;
            let snap = HlClearinghouseSnapshot::parse(&account(0.), at).unwrap();
            *exec.last_snapshot.write().unwrap() = Some(snap);
            exec.check_daily_loss(at, 500.);
            assert!(exec
                .check_order_budget("SOL", 10., at)
                .unwrap_err()
                .contains("expired"));
        }
        let requests = venue.requests();
        assert_eq!(requests.len(), if valid { 3 } else { 2 });
        assert_eq!(requests[0]["user"], agent);
        assert!(requests[1..].iter().all(|r| r["user"] == parent));
    }
}

#[test]
fn unified_protected_entry_then_exact_limit_cancel_close_and_restart() {
    let root = std::env::temp_dir().join(format!("unified-limit-{}", std::process::id()));
    std::fs::create_dir_all(&root).unwrap();
    for buy in [true, false] {
        let ledger = root.join(if buy { "long.json" } else { "short.json" });
        let (szi, stop, tighter, target) = if buy {
            (1., 98., 99., 104.)
        } else {
            (-1., 102., 101., 96.)
        };
        let mode = json!("unifiedAccount");
        let resting = |oid: u64| reply(json!([{"resting":{"oid":oid}}]));
        let (venue, mut exec) = Venue::start(vec![
            mode.clone(),
            account(0.),
            unified_usdc(1842., 0., 1842.),
            json!({"status":"ok"}),
            fill(1.),
            resting(901),
            json!({"status":"ok"}),
            resting(902),
            account(szi),
            resting(903),
            mode.clone(),
            account(szi),
            unified_usdc(1805.160001, 40., 1765.160001),
            mode.clone(),
            account(szi),
            unified_usdc(1805.16, 40., 1765.16),
            json!([{"coin":"SOL","oid":903},{"coin":"SOL","oid":902}]),
            reply(json!(["success", "success"])),
            account(szi),
            json!({"SOL":"100"}),
            fill(1.),
            json!([]),
            account(0.),
            mode,
            account(0.),
            unified_usdc(1805., 0., 1805.),
        ]);
        exec.unified = true;
        assert!(!exec.restore_guard(&ledger).unwrap());
        let now = now_epoch_seconds();
        exec.sync_clearinghouse_state(now).unwrap();
        assert_eq!(exec.exchange_mark(now).unwrap().value_usd, 1842.);
        assert!(exec.exchange_mark(now + 61.).is_none());
        let entry = exec
            .execute_live_entry("SOL", buy, 1., 100., 5., 40., stop, target)
            .unwrap()
            .unwrap();
        assert_eq!((entry.sl_oid, entry.tp_oid), (Some(901), Some(902)));
        assert_eq!(
            exec.ratchet_live_stop("SOL", !buy, 1., stop, tighter, entry.sl_oid)
                .unwrap(),
            Some(903)
        );
        exec.sync_clearinghouse_state(now).unwrap();
        assert!(!exec.kill_switch_active());
        assert!(exec.check_order_budget("ETH", 10., now).is_ok());
        assert_eq!(exec.build_telemetry().daily_loss_trigger_usd, Some(1805.16));
        exec.sync_clearinghouse_state(now).unwrap();
        assert!(exec.kill_switch_active());
        assert!(exec.check_order_budget("ETH", 10., now).is_err());
        // The reduce-only IOC invalidates the pre-fill balance. Only a full
        // Unified refresh may republish the account and its reference.
        assert_eq!(exec.build_telemetry().daily_loss_trigger_usd, None);
        let flat = exec.sync_clearinghouse_state(now).unwrap();
        assert!(flat.positions.is_empty());
        assert_eq!(exec.build_telemetry().daily_loss_trigger_usd, Some(1805.16));
        let mut restored = HlLiveExecutor::paper_for_test();
        assert!(restored.restore_guard(&ledger).unwrap());
        assert!(restored.kill_switch_active());
        let sent = venue.requests();
        assert_eq!(sent.len(), 26);
        assert_eq!(sent[5]["orders"][0]["t"]["trigger"]["tpsl"], "sl");
        assert_eq!(sent[7]["orders"][0]["t"]["limit"]["tif"], "Alo");
        assert_eq!(sent[9]["modifies"][0]["oid"], 901);
        assert_eq!(
            sent[17]["cancels"],
            json!([{"a":5,"o":903},{"a":5,"o":902}])
        );
        assert_eq!(sent[20]["orders"][0]["b"], !buy);
        assert_eq!(sent[20]["orders"][0]["r"], true);
        assert_eq!(&types(&sent)[21..23], &["openOrders", "clearinghouseState"]);
        assert!(sent
            .iter()
            .filter_map(|r| r["user"].as_str())
            .all(|user| Some(user) == exec.account_address.as_deref()));
    }
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn unified_holds_limit_spend_without_triggering_a_false_drawdown() {
    let mode = json!("unifiedAccount");
    let (venue, mut exec) = Venue::start(vec![
        mode.clone(),
        account(0.0),
        unified_usdc(1500.0, 0.0, 1500.0),
        mode.clone(),
        account(1.0),
        unified_usdc(1500.0, 600.0, 850.0),
        mode,
        account(1.0),
        json!({}),
        json!("portfolioMargin"),
        account(1.0),
    ]);
    exec.unified = true;
    exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
    let held = exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
    assert_eq!(held.positions.len(), 1);
    assert_eq!(held.withdrawable_usd, 850.0);
    assert_eq!(exec.build_telemetry().daily_loss_pct, Some(0.0));
    assert_eq!(
        exec.build_telemetry().account_mode.as_deref(),
        Some("UNIFIED")
    );
    assert!(exec
        .check_order_budget("ETH", 850.0, now_epoch_seconds())
        .is_ok());
    assert!(exec
        .check_order_budget("ETH", 850.01, now_epoch_seconds())
        .is_err());
    assert!(exec.sync_clearinghouse_state(now_epoch_seconds()).is_err());
    assert!(exec
        .check_order_budget("ETH", 10.0, now_epoch_seconds())
        .is_err());
    assert!(exec.sync_clearinghouse_state(now_epoch_seconds()).is_err());
    let position = exec.protection_snapshot(now_epoch_seconds()).unwrap();
    assert!(position.positions.contains_key("SOL"));
    assert!(exec.last_snapshot.read().unwrap().is_none());
    assert!(!exec.kill_switch_active());
    assert_eq!(venue.requests().len(), 11);
}

#[test]
fn unified_breaker_uses_total_usdc_and_still_attempts_emergency_reduction() {
    let mode = json!("unifiedAccount");
    let (venue, mut exec) = Venue::start(vec![
        mode.clone(),
        account(0.0),
        unified_usdc(1000.0, 0.0, 1000.0),
        mode,
        account(-1.0),
        unified_usdc(980.0, 100.0, 880.0),
        json!([]),
        account(-1.0),
        json!({"SOL":"100"}),
        fill(1.0),
        json!([]),
        account(0.0),
    ]);
    exec.unified = true;
    exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
    exec.sync_clearinghouse_state(now_epoch_seconds()).unwrap();
    assert!(exec.kill_switch_active());
    let reqs = venue.requests();
    assert_eq!(
        &types(&reqs)[6..],
        &[
            "openOrders",
            "clearinghouseState",
            "allMids",
            "order",
            "openOrders",
            "clearinghouseState"
        ]
    );
    assert_eq!(reqs[9]["orders"][0]["r"], true);
    assert_eq!(reqs[9]["orders"][0]["b"], true);
}
