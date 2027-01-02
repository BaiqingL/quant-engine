//! Keep attempts outside the trade ledger. A rejected IOC carries no fee,
//! position or strategy PnL. A partial IOC carries exactly its confirmed fill.

use super::HftExecutionEngine;
use crate::hl_exchange::HlLiveEntryExecution;
use crate::hl_perp::{
    HlCandidateSignal, HlEntryFill, HL_SLEEVE_A_ADAPTIVE_L2_CAP_BPS,
    HL_SLEEVE_B_ADAPTIVE_L2_CAP_BPS, STRATEGY_SLEEVE_A,
};
use crate::schema::{HlIocReport, IocOutcome, PortfolioState};

pub(super) struct PerpEntry {
    pub fill: HlEntryFill,
    pub live: Option<HlLiveEntryExecution>,
    pub report: Option<HlIocReport>,
}

impl HftExecutionEngine {
    pub(super) fn open_perp_entry(
        &self,
        state: &mut PortfolioState,
        sig: &HlCandidateSignal,
        cash: f64,
        base: f64,
        equity: f64,
        now: f64,
    ) -> Option<PerpEntry> {
        let mut depth = self.hl_live.depth_limit(equity);
        let plan = self
            .hl_perp
            .plan_entry_with_depth(sig, cash, base, now, depth.as_mut());
        if !self.hl_live.is_live_active() {
            return Some(PerpEntry {
                fill: plan?,
                live: None,
                report: None,
            });
        }
        let mut report = HlIocReport {
            coin: sig.coin.clone(),
            side: sig.side.as_str().into(),
            decision_epoch: now,
            planned_qty: depth.map_or_else(
                || plan.as_ref().map_or(0., |p| p.size_coins),
                |d| d.original_qty,
            ),
            ..Default::default()
        };
        let Some(mut fill) = plan else {
            if depth.is_some_and(|d| d.reduced()) {
                report.outcome = IocOutcome::DepthSkipped;
                eprintln!(
                    "[HlLiveExecutor] {} skipped after proportional depth limit",
                    sig.coin
                );
                state.record_entry_attempt(report);
            }
            return None;
        };
        let cap = if sig.strategy_id == STRATEGY_SLEEVE_A {
            HL_SLEEVE_A_ADAPTIVE_L2_CAP_BPS
        } else {
            HL_SLEEVE_B_ADAPTIVE_L2_CAP_BPS
        };
        let max_slip = (cap + fill.spread_bps * 0.5).max(5.0);
        report.decision_mid_px = Some(fill.mark_mid_px);
        // Previous activity only selects the faster read-before-write path.
        // A fresh exchange response still has to confirm isolated leverage.
        let seen = state
            .hl_entry_attempts
            .iter()
            .any(|r| r.coin == sig.coin && r.sent_epoch.is_some())
            || state
                .trade_log
                .iter()
                .any(|r| r.mode == "LIVE" && r.symbol.as_ref() == Some(&sig.coin));
        let result =
            self.hl_live
                .execute_planned_entry(sig, &mut fill, max_slip, cash, seen, &mut report);
        eprintln!(
            "[HlLiveExecutor] {} {:?} planned={} submitted={} confirmed={:?}",
            sig.coin, report.outcome, report.planned_qty, report.submitted_qty, report.filled_qty
        );
        state.record_entry_attempt(report.clone());
        let live = result
            .inspect_err(|e| {
                eprintln!("[HlLiveExecutor] entry skipped on {}: {e}", sig.coin);
            })
            .ok()??;
        state.mode = "LIVE".to_string();
        Some(PerpEntry {
            fill,
            live: Some(live),
            report: Some(report),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::hl_exchange::simulation::{reply, types, Venue};
    use crate::hl_perp::{HlBookSnapshot, HlCoinCtx, PerpSide, STRATEGY_SLEEVE_B};
    use crate::util::now_epoch_seconds;
    use serde_json::{json, Value};
    use std::sync::Arc;

    fn candidate() -> HlCandidateSignal {
        HlCandidateSignal {
            strategy_id: STRATEGY_SLEEVE_B,
            coin: "SOL".into(),
            side: PerpSide::Long,
            target_notional_usd: 400.,
            max_loss_usd: 15.,
            sl_dist_pct: 0.02,
            tp_dist_pct: 0.04,
            max_hold_seconds: 1000.,
            dynamic_band_px_usd: None,
            sleeve_b_whip_comb: None,
            sleeve_b_z4_72h: None,
            sleeve_b_ps_24h: None,
            sleeve_b_s_acc_72h: None,
            sleeve_b_z24_orth: None,
            sleeve_b_clv_orth3: None,
            sleeve_b_vr18_o1: None,
            sleeve_b_sv72_o1: None,
            v1013_c18n_o1: None,
            v1013_fb1c_o1: None,
            v1013_kf48p_o1: None,
            v1013_f_disp_o1: None,
            v1013_brcp_o1: None,
            v1014_fp_ret_div_o1: None,
            v1014_part18_o1: None,
            v1014_f_flip72_o1: None,
            v1014_vov72_o1: None,
            v1015_clv_acc12_48_o1: None,
            v1015_n_tail18_72_o1: None,
            v1015_r_ac1_24_72_o1: None,
            v1015_n_nt_ac1_72_o1: None,
            v1015_n_p_imp12_72_o1: None,
            sleeve_b_is_rollover: false,
            score: 1.,
            reason: "loopback".into(),
        }
    }

    fn with_venue(
        label: &str,
        replies: Vec<Value>,
        liquidity: f64,
        test: impl FnOnce(&HftExecutionEngine, &mut PortfolioState, f64),
    ) -> Vec<Value> {
        let dir = std::env::temp_dir().join(format!("entry-{label}-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let (venue, exec) = Venue::unified_flat(replies);
        let mut engine =
            HftExecutionEngine::new_with_mirror(dir.join("ledger"), dir.join("mirror"));
        engine.hl_live = Arc::new(exec);
        let now = now_epoch_seconds();
        engine.hl_perp.update_book(HlBookSnapshot {
            coin: "SOL".into(),
            bids: vec![(99.99, liquidity)],
            asks: vec![(100.01, liquidity)],
            updated_at_epoch: now,
            mid_px: 100.,
            spread_bps: 2.,
            ..Default::default()
        });
        engine.hl_perp.update_coin_ctx(HlCoinCtx {
            coin: "SOL".into(),
            sz_decimals: 2,
            max_leverage: 20,
            ..Default::default()
        });
        test(&engine, &mut PortfolioState::default(), now);
        std::fs::remove_dir_all(dir).unwrap();
        venue.requests()
    }

    fn previous_order(state: &mut PortfolioState) {
        state.record_entry_attempt(HlIocReport {
            coin: "SOL".into(),
            sent_epoch: Some(1.),
            ..Default::default()
        });
    }

    #[test]
    fn proportional_cap_precedes_ioc_and_a_partial_fill_alone_sets_protection() {
        let user = format!("0x{}", "AB".repeat(20));
        let sent = with_venue(
            "partial",
            vec![
                json!({"coin":"SOL","user":user,"leverage":{"type":"isolated","value":3}}),
                reply(json!([{"filled":{"oid":1,"totalSz":"1.5","avgPx":"100.02"}}])),
                reply(json!([{"resting":{"oid":2}}])),
                json!({"status":"ok"}),
                reply(json!([{"resting":{"oid":3}}])),
            ],
            300.,
            |engine, state, now| {
                previous_order(state);
                let entry = engine
                    .open_perp_entry(state, &candidate(), 460., 500., 500., now)
                    .unwrap();
                let fill = entry.fill;
                let report = entry.report.unwrap();
                assert_eq!(report.outcome, IocOutcome::Partial);
                assert_eq!(
                    (report.planned_qty, report.submitted_qty, report.filled_qty),
                    (4., 3., Some(1.5))
                );
                assert_eq!(report.avg_px, Some(100.02));
                assert!((100.0..=100.06).contains(&report.limit_px.unwrap()));
                assert!(report.sent_epoch.unwrap() >= report.decision_epoch);
                assert!(report.ack_epoch >= report.sent_epoch);
                assert_eq!(fill.size_coins, 1.5);
                assert_eq!(fill.margin_usd, 60.01);
                assert_eq!(fill.stop_px_usd, 100.02 * 0.98);
                assert_eq!(fill.tp_px_usd, 100.02 * 1.04);
                assert_eq!(state.hl_entry_attempts.last(), Some(&report));
            },
        );
        assert_eq!(
            types(&sent[3..]),
            [
                "activeAssetData",
                "order",
                "order",
                "updateIsolatedMargin",
                "order"
            ]
        );
        assert_eq!(sent[4]["orders"][0]["s"], "3");
        for i in [5, 7] {
            assert_eq!(sent[i]["orders"][0]["s"], "1.5");
            assert_eq!(sent[i]["orders"][0]["r"], true);
        }
    }

    #[test]
    fn wrong_isolation_requires_setup_and_an_ioc_miss_is_never_retried_or_booked() {
        let owner = format!("0x{}", "ab".repeat(20));
        for (coin, user, mode, lev) in [
            ("ETH", &owner[..], "isolated", 3),
            ("SOL", "other", "isolated", 3),
            ("SOL", &owner, "cross", 3),
            ("SOL", &owner, "isolated", 2),
        ] {
            let sent = with_venue(
                "miss",
                vec![
                    json!({"coin":coin,"user":user,"leverage":{"type":mode,"value":lev}}),
                    json!({"status":"ok"}),
                    reply(
                        json!([{"error":"Order could not immediately match against any resting orders."}]),
                    ),
                ],
                500.,
                |engine, state, now| {
                    previous_order(state);
                    let balances = state.balances.clone();
                    assert!(engine
                        .open_perp_entry(state, &candidate(), 460., 500., 500., now)
                        .is_none());
                    let view = engine.hl_live.readiness_for(state, 500., now);
                    let report = &view.recent_entry_attempts[0];
                    assert_eq!(report.outcome, IocOutcome::NoFill);
                    assert_eq!(report.filled_qty, Some(0.));
                    assert_eq!(report.submitted_qty, 4.);
                    assert_eq!(view.depth_reference_usd, Some(50_000.));
                    assert_eq!(state.balances, balances);
                    assert!(state.trade_log.is_empty() && state.hft_positions.is_empty());
                },
            );
            assert_eq!(
                types(&sent[3..]),
                ["activeAssetData", "updateLeverage", "order"]
            );
            assert_eq!(sent[4]["isCross"], false);
            assert_eq!(sent[4]["leverage"], 3);
        }
    }

    #[test]
    fn subminimum_size_survives_restart_only_as_a_bounded_skip_record() {
        for size in [4., 200.] {
            let sent = with_venue("skip", vec![], size, |engine, state, now| {
                for i in 0..40 {
                    assert!(engine
                        .open_perp_entry(state, &candidate(), 460., 500., 500., now)
                        .is_none());
                    state.hl_entry_attempts.last_mut().unwrap().decision_epoch = f64::from(i);
                }
                let revived: PortfolioState = serde_json::from_value(json!(state)).unwrap();
                assert_eq!(revived.hl_entry_attempts.len(), 32);
                let view = engine.hl_live.readiness_for(&revived, 500., now);
                assert_eq!(view.recent_entry_attempts.len(), 5);
                assert_eq!(view.recent_entry_attempts[0].decision_epoch, 39.);
                assert!(view
                    .recent_entry_attempts
                    .iter()
                    .all(|a| a.outcome == IocOutcome::DepthSkipped
                        && a.submitted_qty == 0.
                        && a.sent_epoch.is_none()));
                assert!(revived.trade_log.is_empty());
            });
            assert_eq!(sent.len(), 3);
        }
    }

    #[test]
    fn unclear_ack_is_not_an_explicit_rejection_and_holds_later_entries() {
        for (row, outcome) in [
            (json!({"error":"Invalid price"}), IocOutcome::Rejected),
            (
                json!({"error":"ambiguous","filled":{"oid":99,"totalSz":"1","avgPx":"100"}}),
                IocOutcome::Unconfirmed,
            ),
        ] {
            let sent = with_venue(
                "ack",
                vec![json!({"status":"ok"}), reply(json!([row]))],
                500.,
                |engine, state, now| {
                    assert!(engine
                        .open_perp_entry(state, &candidate(), 460., 500., 500., now)
                        .is_none());
                    let report = state.hl_entry_attempts.last().unwrap();
                    assert_eq!(report.outcome, outcome);
                    let held = outcome == IocOutcome::Unconfirmed;
                    assert_eq!(report.filled_qty.is_none(), held);
                    let reason = engine
                        .hl_live
                        .readiness_for(state, 500., now)
                        .blocker_reason
                        .unwrap();
                    assert_eq!(reason.contains("unconfirmed"), held);
                    assert!(state.trade_log.is_empty());
                },
            );
            assert_eq!(types(&sent[3..]), ["updateLeverage", "order"]);
        }
    }

    #[test]
    fn expired_plan_never_sends_an_order() {
        let sent = with_venue("expired", vec![], 500., |engine, state, now| {
            engine
                .hl_perp
                .books
                .write()
                .unwrap()
                .get_mut("SOL")
                .unwrap()
                .updated_at_epoch = now - 30.;
            assert!(engine
                .open_perp_entry(state, &candidate(), 460., 500., 500., now - 30.)
                .is_none());
            let report = state.hl_entry_attempts.last().unwrap();
            assert_eq!(report.outcome, IocOutcome::Skipped);
            assert!(report.sent_epoch.is_none());
        });
        assert_eq!(sent.len(), 3);
    }
}
