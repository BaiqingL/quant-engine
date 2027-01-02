//! Plan every live candidate before the first venue round trip. Orders
//! remain serial so a fill gets its protection before the next entry.
//! Paper fills keep their original sequential cash and book observations.

use super::HftExecutionEngine;
use crate::config::{MAX_CONCURRENT_SCALPS, MIN_CASH_RESERVE_USD};
use crate::hl_exchange::{EntryBudget, HlLiveEntryExecution};
use crate::hl_perp::{hl_token_key, HlCandidateSignal, HlEntryFill};
use crate::schema::{HlIocReport, IocOutcome, IocSkipReason, PortfolioState};
use crate::util::now_epoch_seconds;

pub(super) struct PerpEntry {
    pub fill: HlEntryFill,
    pub live: Option<HlLiveEntryExecution>,
    pub report: Option<HlIocReport>,
}

struct LivePlan {
    fill: Option<HlEntryFill>,
    report: HlIocReport,
}

enum BatchState {
    Initial,
    Recheck,
    RefreshAccount,
    Blocked,
}

pub(super) struct PerpEntries<'a> {
    engine: &'a HftExecutionEngine,
    pending: std::vec::IntoIter<(HlCandidateSignal, Option<LivePlan>)>,
    stage: BatchState,
    base: f64,
    budget: EntryBudget,
    decision: f64,
}

fn available(cash: f64) -> f64 {
    (cash - MIN_CASH_RESERVE_USD).max(0.0)
}

impl HftExecutionEngine {
    pub(super) fn prepare_perp_entries(
        &self,
        signals: Vec<HlCandidateSignal>,
        base: f64,
        budget: EntryBudget,
        decision: f64,
    ) -> PerpEntries<'_> {
        let live = self.hl_live.is_live_active();
        let pending = signals
            .into_iter()
            .map(|sig| {
                let plan = live.then(|| {
                    let mut depth = self.hl_live.depth_limit(budget.equity);
                    let fill = self.hl_perp.plan_entry_with_depth(
                        &sig,
                        available(budget.cash),
                        base,
                        decision,
                        depth.as_mut(),
                    );
                    let mut report = HlIocReport {
                        coin: sig.coin.clone(),
                        side: sig.side.as_str().into(),
                        decision_epoch: decision,
                        planned_qty: depth.map_or_else(
                            || fill.as_ref().map_or(0., |p| p.size_coins),
                            |d| d.original_qty,
                        ),
                        depth_qty: fill.as_ref().map(|p| p.size_coins),
                        decision_mid_px: fill.as_ref().map(|p| p.mark_mid_px),
                        ..Default::default()
                    };
                    if fill.is_none() {
                        if depth.is_some_and(|d| d.reduced()) {
                            report.outcome = IocOutcome::DepthSkipped;
                        } else {
                            report.skip_reason = Some(IocSkipReason::Plan);
                        }
                    }
                    LivePlan { fill, report }
                });
                (sig, plan)
            })
            .collect::<Vec<_>>()
            .into_iter();
        PerpEntries {
            engine: self,
            pending,
            stage: BatchState::Initial,
            base,
            budget,
            decision,
        }
    }
}

impl PerpEntries<'_> {
    /// The caller books each returned fill into state before asking for the
    /// next one. A failed refresh cancels the rest of this decision only.
    pub(super) fn next(
        &mut self,
        state: &mut PortfolioState,
    ) -> Option<(HlCandidateSignal, PerpEntry)> {
        while let Some((sig, plan)) = self.pending.next() {
            if state.hft_positions.len() >= MAX_CONCURRENT_SCALPS {
                break;
            }
            if state.hft_positions.contains_key(&hl_token_key(&sig.coin)) {
                continue;
            }
            if let Some(LivePlan { fill, mut report }) = plan {
                let result = fill.and_then(|mut fill| {
                    let live = self.open_live(state, &sig, &mut fill, &mut report)?;
                    Some((fill, live))
                });
                eprintln!(
                    "[HlLiveExecutor] {} {:?} planned={} submitted={} confirmed={:?} skip={:?}",
                    sig.coin,
                    report.outcome,
                    report.planned_qty,
                    report.submitted_qty,
                    report.filled_qty,
                    report.skip_reason
                );
                state.record_entry_attempt(report.clone());
                if let Some((fill, live)) = result {
                    state.mode = "LIVE".to_string();
                    return Some((
                        sig,
                        PerpEntry {
                            fill,
                            live: Some(live),
                            report: Some(report),
                        },
                    ));
                }
            } else {
                let cash = available(state.balances.hft_cash_usd.min(self.budget.cash));
                if let Some(fill) = self.engine.hl_perp.plan_hl_entry_for_capital(
                    &sig,
                    cash,
                    self.base,
                    self.decision,
                ) {
                    return Some((
                        sig,
                        PerpEntry {
                            fill,
                            live: None,
                            report: None,
                        },
                    ));
                }
            }
        }
        None
    }

    fn current_budget(&mut self, state: &PortfolioState) -> Option<EntryBudget> {
        let live = &self.engine.hl_live;
        match self.stage {
            BatchState::Initial => return Some(self.budget),
            BatchState::Blocked => return None,
            BatchState::RefreshAccount => {
                let now = now_epoch_seconds();
                live.check_opening_enabled(now).ok()?;
                live.sync_clearinghouse_state(now).ok()?;
                self.stage = BatchState::Recheck;
            }
            BatchState::Recheck => {}
        }
        let fresh = live
            .entry_budget(state, self.base, now_epoch_seconds())
            .ok()?;
        Some(EntryBudget {
            cash: self.budget.cash.min(fresh.cash),
            equity: self.budget.equity.min(fresh.equity),
        })
    }

    fn open_live(
        &mut self,
        state: &PortfolioState,
        sig: &HlCandidateSignal,
        fill: &mut HlEntryFill,
        report: &mut HlIocReport,
    ) -> Option<HlLiveEntryExecution> {
        let Some(budget) = self.current_budget(state) else {
            self.stage = BatchState::Blocked;
            report.skip_reason = Some(IocSkipReason::Account);
            return None;
        };
        let cash = available(budget.cash);
        let live = &self.engine.hl_live;
        let recheck = if matches!(self.stage, BatchState::Initial) {
            None
        } else {
            // Never look up the current book using the earlier decision
            // clock. Require both plans and intersect their IOC bounds.
            let mut depth = live.depth_limit(budget.equity);
            let Some(plan) = self.engine.hl_perp.plan_entry_with_depth(
                sig,
                cash,
                self.base,
                now_epoch_seconds(),
                depth.as_mut(),
            ) else {
                report.skip_reason = Some(IocSkipReason::Recheck);
                return None;
            };
            Some(plan)
        };
        // A fresh exchange response must still confirm isolated leverage.
        let seen = state
            .hl_entry_attempts
            .iter()
            .any(|r| r.coin == sig.coin && r.sent_epoch.is_some())
            || state
                .trade_log
                .iter()
                .any(|r| r.mode == "LIVE" && r.symbol.as_ref() == Some(&sig.coin));
        let result = live.execute_planned_entry(sig, fill, recheck.as_ref(), cash, seen, report);
        self.stage = if report.sent_epoch.is_some() {
            BatchState::RefreshAccount
        } else {
            report.skip_reason.get_or_insert(IocSkipReason::Preflight);
            BatchState::Recheck
        };
        result
            .inspect_err(|e| {
                eprintln!("[HlLiveExecutor] entry skipped on {}: {e}", sig.coin);
            })
            .ok()?
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::hl_exchange::simulation::{account, reply, types, unified_usdc, Venue};
    use crate::hl_perp::{HlBookSnapshot, HlCoinCtx, PerpSide, STRATEGY_SLEEVE_B};
    use serde_json::{json, Value};
    use std::sync::Arc;

    fn open_one(
        engine: &HftExecutionEngine,
        state: &mut PortfolioState,
        now: f64,
    ) -> Option<PerpEntry> {
        engine
            .prepare_perp_entries(
                vec![candidate()],
                500.,
                EntryBudget {
                    cash: 460.,
                    equity: 500.,
                },
                now,
            )
            .next(state)
            .map(|(_, entry)| entry)
    }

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
                let entry = open_one(engine, state, now).unwrap();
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
                    assert!(open_one(engine, state, now).is_none());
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
                    assert!(open_one(engine, state, now).is_none());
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
                    assert!(open_one(engine, state, now).is_none());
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

    fn second_book(engine: &HftExecutionEngine, at: f64, mid: f64, qty: f64) {
        engine.hl_perp.update_book(HlBookSnapshot {
            coin: "HYPE".into(),
            bids: vec![(mid - 0.01, qty)],
            asks: vec![(mid + 0.01, qty)],
            updated_at_epoch: at,
            mid_px: mid,
            spread_bps: 2.0,
            ..Default::default()
        });
    }

    fn pair<'a>(
        engine: &'a HftExecutionEngine,
        state: &mut PortfolioState,
        at: f64,
        side: PerpSide,
    ) -> PerpEntries<'a> {
        state.balances.hft_cash_usd = 500.;
        engine
            .hl_perp
            .books
            .write()
            .unwrap()
            .get_mut("SOL")
            .unwrap()
            .updated_at_epoch = at;
        second_book(engine, at, 100., 350.);
        engine.hl_perp.update_coin_ctx(HlCoinCtx {
            coin: "HYPE".into(),
            sz_decimals: 2,
            max_leverage: 10,
            ..Default::default()
        });
        let other = HlCandidateSignal {
            coin: "HYPE".into(),
            side,
            ..candidate()
        };
        engine.prepare_perp_entries(
            vec![candidate(), other],
            500.,
            EntryBudget {
                cash: 500.,
                equity: 500.,
            },
            at,
        )
    }

    fn miss() -> Value {
        reply(json!([{"error":"Order could not immediately match against any resting orders."}]))
    }

    #[test]
    fn second_signal_after_a_miss_checks_fresh_cash_and_never_widens_either_limit() {
        for (side, mid, qty) in [
            (PerpSide::Long, 100.04, 300.),
            (PerpSide::Short, 99.96, 300.),
            (PerpSide::Long, 99.96, 500.),
            (PerpSide::Short, 100.04, 500.),
        ] {
            let sent = with_venue(
                "second",
                vec![
                    json!({"status":"ok"}),
                    miss(),
                    json!("unifiedAccount"),
                    account(0.),
                    unified_usdc(500., 0., 500.),
                    json!({"status":"ok"}),
                    miss(),
                ],
                500.,
                |engine, state, now| {
                    let at = now - 3.;
                    let mut entries = pair(engine, state, at, side);
                    // A BBO that arrives while awaiting the first IOC is too
                    // far in the future for the original decision clock.
                    second_book(engine, now, mid, qty);
                    assert!(!engine.hl_perp.books.read().unwrap()["HYPE"].is_fresh_at(at));
                    assert!(entries.next(state).is_none());
                    let [first, second] = state.hl_entry_attempts.as_slice() else {
                        panic!("missing attempt")
                    };
                    assert_eq!(first.outcome, IocOutcome::NoFill);
                    assert_eq!(second.outcome, IocOutcome::NoFill);
                    assert_eq!(second.coin, "HYPE");
                    assert_eq!(second.decision_epoch, at);
                    assert_eq!(second.decision_mid_px, Some(100.));
                    assert_eq!(second.depth_qty, Some(3.5));
                    assert_eq!(second.submitted_qty, (qty / 100.).min(3.5));
                    let px = second.limit_px.unwrap();
                    if side == PerpSide::Long {
                        assert!(px <= 100.06 && px <= mid * 1.0006);
                    } else {
                        assert!(px >= 99.94 && px >= mid * 0.9994);
                    }
                    assert!(state.trade_log.is_empty() && state.hft_positions.is_empty());
                    assert_eq!(state.balances.hft_cash_usd, 500.);
                },
            );
            assert_eq!(
                types(&sent[3..]),
                [
                    "updateLeverage",
                    "order",
                    "userAbstraction",
                    "clearinghouseState",
                    "spotClearinghouseState",
                    "updateLeverage",
                    "order"
                ]
            );
            assert_eq!(sent[4]["orders"][0]["a"], 5);
            assert_eq!(sent[9]["orders"][0]["a"], 17);
            assert_eq!(sent[9]["orders"][0]["b"], side == PerpSide::Long);
        }
    }

    #[test]
    fn second_signal_needs_an_unambiguous_first_result_and_a_matching_account() {
        for (row, refresh) in [
            (reply(json!([])), vec![]),
            (miss(), vec![json!("unexpected")]),
            (
                miss(),
                vec![
                    json!("unifiedAccount"),
                    account(1.),
                    unified_usdc(500., 0., 500.),
                ],
            ),
            (
                miss(),
                vec![
                    json!("unifiedAccount"),
                    account(0.),
                    unified_usdc(500., 500., 0.),
                ],
            ),
        ] {
            let mut script = vec![json!({"status":"ok"}), row];
            let expected_requests = 5 + refresh.len();
            script.extend(refresh);
            let sent = with_venue("blocked", script, 500., |engine, state, now| {
                let mut entries = pair(engine, state, now, PerpSide::Short);
                assert!(entries.next(state).is_none());
                let second = &state.hl_entry_attempts[1];
                assert_eq!(second.skip_reason, Some(IocSkipReason::Account));
                assert!(second.sent_epoch.is_none() && second.filled_qty.is_none());
            });
            assert_eq!(sent.len(), expected_requests);
        }
    }

    #[test]
    fn book_deterioration_or_insufficient_free_cash_skips_the_queued_order() {
        for free in [500., 1.] {
            let sent = with_venue(
                "recheck",
                vec![
                    json!({"status":"ok"}),
                    miss(),
                    json!("unifiedAccount"),
                    account(0.),
                    unified_usdc(500., 0., free),
                ],
                500.,
                |engine, state, now| {
                    let mut entries = pair(engine, state, now - 3., PerpSide::Long);
                    if free == 500. {
                        second_book(engine, now, 100., 20.);
                    }
                    assert!(entries.next(state).is_none());
                    assert_eq!(
                        state.hl_entry_attempts[1].skip_reason,
                        Some(IocSkipReason::Recheck)
                    );
                },
            );
            assert_eq!(sent.len(), 8);
        }
    }

    #[test]
    fn a_fill_is_protected_and_reconciled_before_the_next_entry() {
        for protected in [true, false] {
            let mut script = vec![
                json!({"status":"ok"}),
                reply(json!([{"filled":{"oid":1,"totalSz":"1.5","avgPx":"100"}}])),
                if protected {
                    reply(json!([{"resting":{"oid":2}}]))
                } else {
                    reply(json!([{"error":"stop rejected"}]))
                },
                json!({"status":"ok"}),
                reply(json!([{"resting":{"oid":3}}])),
            ];
            if protected {
                script.extend([
                    json!("unifiedAccount"),
                    account(1.5),
                    unified_usdc(500., 60., 440.),
                    json!({"status":"ok"}),
                    miss(),
                ]);
            }
            let sent = with_venue("protected", script, 500., |engine, state, now| {
                let mut entries = pair(engine, state, now, PerpSide::Short);
                let (sig, first) = entries.next(state).unwrap();
                assert_eq!(sig.coin, "SOL");
                let live = first.live.unwrap();
                assert_eq!(live.sl_oid.is_some(), protected);
                state.balances.hft_cash_usd -= first.fill.margin_usd + first.fill.entry_fee_usd;
                state.balances.hft_invested_usd += first.fill.margin_usd;
                state.hft_positions.insert(
                    hl_token_key("SOL"),
                    crate::schema::HftPosition {
                        chain: "hyperliquid".into(),
                        execution_mode: "LIVE".into(),
                        symbol: sig.coin,
                        side: Some("LONG".into()),
                        size_coins: Some(first.fill.size_coins),
                        hl_sl_oid: live.sl_oid,
                        hl_tp_oid: live.tp_oid,
                        ..Default::default()
                    },
                );
                assert!(entries.next(state).is_none());
                let second = &state.hl_entry_attempts[1];
                if protected {
                    // The entry fee reduces equity and therefore the depth share.
                    assert_eq!(second.submitted_qty, 3.49);
                    assert_eq!(second.outcome, IocOutcome::NoFill);
                } else {
                    assert_eq!(second.skip_reason, Some(IocSkipReason::Account));
                }
            });
            assert_eq!(
                types(&sent[3..8]),
                [
                    "updateLeverage",
                    "order",
                    "order",
                    "updateIsolatedMargin",
                    "order"
                ]
            );
            assert_eq!(sent.len(), if protected { 13 } else { 8 });
        }
    }

    #[test]
    fn an_unplannable_candidate_has_a_local_reason_and_no_order_or_fee() {
        let sent = with_venue("missing", vec![], 500., |engine, state, now| {
            engine.hl_perp.books.write().unwrap().clear();
            assert!(open_one(engine, state, now).is_none());
            let attempt = &state.hl_entry_attempts[0];
            assert_eq!(attempt.skip_reason, Some(IocSkipReason::Plan));
            assert!(attempt.sent_epoch.is_none() && attempt.filled_qty.is_none());
            assert!(state.trade_log.is_empty());
        });
        assert_eq!(sent.len(), 3);
    }

    #[test]
    fn a_breaker_trip_between_signals_suppresses_the_next_order() {
        let sent = with_venue(
            "breaker",
            vec![
                json!({"status":"ok"}),
                miss(),
                json!("unifiedAccount"),
                account(0.),
                unified_usdc(490., 0., 490.),
                json!([]),
                account(0.),
                json!([]),
                account(0.),
            ],
            500.,
            |engine, state, now| {
                let mut entries = pair(engine, state, now, PerpSide::Short);
                assert!(entries.next(state).is_none());
                assert!(engine.hl_live.kill_switch_active());
                let second = &state.hl_entry_attempts[1];
                assert_eq!(second.skip_reason, Some(IocSkipReason::Account));
                assert!(second.sent_epoch.is_none());
            },
        );
        assert_eq!(
            types(&sent[8..]),
            [
                "openOrders",
                "clearinghouseState",
                "openOrders",
                "clearinghouseState"
            ]
        );
    }

    #[test]
    fn a_newer_book_cannot_renew_an_expired_second_decision() {
        let sent = with_venue("expired-pair", vec![], 500., |engine, state, now| {
            let mut entries = pair(engine, state, now - 30., PerpSide::Short);
            second_book(engine, now, 100., 500.);
            assert!(entries.next(state).is_none());
            assert_eq!(state.hl_entry_attempts.len(), 2);
            for report in &state.hl_entry_attempts {
                assert_eq!(report.skip_reason, Some(IocSkipReason::Expired));
                assert!(report.sent_epoch.is_none());
            }
        });
        assert_eq!(sent.len(), 3);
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
            assert!(open_one(engine, state, now - 30.).is_none());
            let report = state.hl_entry_attempts.last().unwrap();
            assert_eq!(report.outcome, IocOutcome::Skipped);
            assert!(report.sent_epoch.is_none());
        });
        assert_eq!(sent.len(), 3);
    }
}
