//! Prospective fixed-horizon event study for `/api/research` JSONL captures.
//!
//! Usage: cargo run --release --manifest-path rust_core/Cargo.toml \
//!          --bin research_eval -- /path/to/research.jsonl EVALUATOR_REVISION > /path/to/evaluation.json
//!
//! Capture every second without selecting symbols after seeing their returns.
//! Horizons (10/30/60s), endpoint tolerance (2s), and 5-minute chronological blocks
//! are fixed here before evaluation. No parameter search or significance claim is
//! made. Samples are nonoverlapping per revision/market/horizon, but remain
//! dependent across markets and time. This is an opportunity study, not a strategy
//! backtest: it ignores portfolio admission, intervening stops/security exits,
//! capacity competition, and feedback from hypothetical trades into reserves.

use serde::Serialize;
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{BufRead, BufReader};
use web3_quant_core::config::{
    DEFAULT_BASE_BULLET_USD, MAX_10S_IMPULSE_PCT, MAX_TAPE_STALENESS_SECONDS, MIN_10S_IMPULSE_PCT,
    MIN_1H_TREND_CHG_PCT, MIN_1M_BUY_SELL_RATIO, MIN_5M_BUYS_COUNT, MIN_POOL_LIQUIDITY_USD,
};
use web3_quant_core::engine::{DiscoveredTokenCandidate, PoolTapeObservation};
use web3_quant_core::hft_engine::{
    estimate_net_liquidation_value_usd_with_fee, evaluate_hft_slot0_entry, plan_cost_aware_entry,
    CostAwareEntryInput, HftEntryInput,
};
use web3_quant_core::research::{
    ResearchCandidate as CandidateSnapshot, ResearchSnapshot as Snapshot,
};

const HORIZONS_SECONDS: [u64; 3] = [10, 30, 60];
const ENDPOINT_TOLERANCE_SECONDS: f64 = 2.0;
const BLOCK_SECONDS: f64 = 300.0;

fn round2(value: f64) -> f64 {
    (value * 100.0).round() / 100.0
}

#[derive(Clone, Copy)]
struct Entry {
    notional: f64,
    effective_price: f64,
    fee: f64,
}

struct Sample {
    captured_at: f64,
    observed_at: f64,
    slot: u64,
    price: f64,
    liquidity: f64,
    trade_fee_bps: f64,
    entry: Option<Entry>,
}

// A revision can reappear after a rollback. Keep contiguous release runs apart
// so a horizon cannot cross a deployment and borrow its endpoint from a later run.
type Markets = BTreeMap<(String, u64, String, String), Vec<Sample>>;

#[derive(Default, Serialize)]
struct Metrics {
    selected_signal_events: u64,
    labeled_events: u64,
    missing_endpoints: u64,
    positive_net_events: u64,
    mean_mark_return_bps: Option<f64>,
    mean_net_return_bps: Option<f64>,
    mean_modeled_round_trip_cost_bps: Option<f64>,
    mean_hypothetical_pnl_usd: Option<f64>,
    #[serde(skip)]
    mark_sum: f64,
    #[serde(skip)]
    net_sum: f64,
    #[serde(skip)]
    cost_sum: f64,
    #[serde(skip)]
    pnl_sum: f64,
}

impl Metrics {
    fn record(&mut self, result: Option<(f64, f64, f64, f64)>) {
        self.selected_signal_events += 1;
        let Some((mark, net, cost, pnl)) = result else {
            self.missing_endpoints += 1;
            return;
        };
        self.labeled_events += 1;
        self.positive_net_events += u64::from(net > 0.0);
        self.mark_sum += mark;
        self.net_sum += net;
        self.cost_sum += cost;
        self.pnl_sum += pnl;
        let n = self.labeled_events as f64;
        self.mean_mark_return_bps = Some(self.mark_sum / n);
        self.mean_net_return_bps = Some(self.net_sum / n);
        self.mean_modeled_round_trip_cost_bps = Some(self.cost_sum / n);
        self.mean_hypothetical_pnl_usd = Some(self.pnl_sum / n);
    }
}

#[derive(Default, Serialize)]
struct HorizonReport {
    totals: Metrics,
    /// UTC epoch of each fixed 5-minute block; these are descriptive, not IID folds.
    chronological_blocks: BTreeMap<u64, Metrics>,
}

#[derive(Default, Serialize)]
struct Report {
    input_lines: u64,
    valid_snapshots: u64,
    invalid_snapshots: u64,
    duplicate_or_regressed_quotes: u64,
    valid_unique_quotes: u64,
    signal_eligible_quotes: u64,
    newly_eligible_repeated_quotes: u64,
    release_segments: u64,
    snapshot_counts_by_revision: BTreeMap<String, u64>,
    missing_fee_quote_counts_by_revision: BTreeMap<String, u64>,
    signal_rejection_counts: BTreeMap<String, u64>,
    by_revision: BTreeMap<String, BTreeMap<u64, HorizonReport>>,
}

fn reject(report: &mut Report, reason: &str) {
    *report
        .signal_rejection_counts
        .entry(reason.to_owned())
        .or_default() += 1;
}

fn observed_fee(q: &PoolTapeObservation) -> Option<f64> {
    q.trade_fee_bps
        .filter(|fee| fee.is_finite() && (0.0..10_000.0).contains(fee))
}

fn valid_quote(q: &PoolTapeObservation, c: &DiscoveredTokenCandidate, now: f64) -> bool {
    c.chain == "solana"
        && !c.token_address.is_empty()
        && !c.pool_address.is_empty()
        && q.token_address == c.token_address
        && q.pool_address == c.pool_address
        && q.slot > 0
        && q.execution_liquidity_supported
        && observed_fee(q).is_some()
        && matches!(
            q.source.as_str(),
            "YELLOWSTONE_TRANSACTION" | "SOLANA_RPC_SNAPSHOT"
        )
        && q.updated_at_epoch.is_finite()
        && q.updated_at_epoch > 0.0
        && (-0.5..=MAX_TAPE_STALENESS_SECONDS).contains(&(now - q.updated_at_epoch))
        && q.price_usd.is_finite()
        && q.price_usd > 0.0
        && q.liquidity_usd.is_finite()
        && q.liquidity_usd > 0.0
}

fn signal_entry(
    s: &Snapshot,
    c: &CandidateSnapshot,
    q: &PoolTapeObservation,
) -> Result<Entry, &'static str> {
    let trade_fee_bps = observed_fee(q).ok_or("missing_or_invalid_observed_fee")?;
    let sensor = &s.sensor;
    // Mirrors the engine's observation-age bound. Unlike a 0% return,
    // an unknown or excessively old reference window cannot authorize a signal.
    if sensor.updated_at_epoch <= 0.0
        || !(-0.5..=MAX_TAPE_STALENESS_SECONDS)
            .contains(&(s.captured_at_epoch - sensor.updated_at_epoch))
        || !sensor
            .impulse_window_seconds
            .is_some_and(|w| (3.0..=4.0).contains(&w))
        || !sensor.sol_perp_3s_impulse_pct.is_finite()
        || !sensor.sol_perp_l2_obi.is_finite()
        || sensor.sol_perp_l2_obi.abs() > 1.0
    {
        return Err("sensor_unavailable_or_invalid_horizon");
    }
    if !c.security_check.as_ref().is_some_and(|v| {
        v.token_address == c.candidate.token_address
            && v.is_safe
            && v.is_fresh_at(s.captured_at_epoch)
    }) {
        return Err("security_not_currently_approved");
    }
    let impulse_10s_pct = q
        .entry_impulse_10s_pct()
        .ok_or("pool_momentum_horizon_or_flow_unconfirmed")?;
    if q.liquidity_usd < MIN_POOL_LIQUIDITY_USD
        || q.m5_buys < f64::from(MIN_5M_BUYS_COUNT)
        || q.m5_bs_ratio < MIN_1M_BUY_SELL_RATIO
        || !(MIN_10S_IMPULSE_PCT..=MAX_10S_IMPULSE_PCT).contains(&impulse_10s_pct)
        || q.h1_chg_pct < MIN_1H_TREND_CHG_PCT
        || !q.m5_buys.is_finite()
        || !q.h1_chg_pct.is_finite()
    {
        return Err("pool_momentum_flow_or_depth_gate");
    }
    let decision = evaluate_hft_slot0_entry(HftEntryInput {
        spot_px_usd: q.price_usd,
        pool_liquidity_usd: q.liquidity_usd,
        cabal_slots_delta: match s.latest_solana_slot {
            Some(0) => i32::MAX,
            Some(latest) => latest.saturating_sub(q.slot).min(i32::MAX as u64) as i32,
            None => q.cabal_slots_delta,
        },
        buy_sell_ratio_1m: q.m5_bs_ratio,
        price_impulse_10s_pct: impulse_10s_pct,
        sol_perp_3s_impulse_pct: sensor.sol_perp_3s_impulse_pct,
        sol_perp_l2_obi: sensor.sol_perp_l2_obi,
        is_pre_cached_safe: 1,
        base_hft_bullet_usd: DEFAULT_BASE_BULLET_USD,
    });
    if decision.action_code != 1 || decision.impulse_score < 65.0 || decision.bullet_usd < 25.0 {
        return Err("entry_model_veto_or_score");
    }
    let plan = plan_cost_aware_entry(CostAwareEntryInput {
        spot_px_usd: q.price_usd,
        pool_liquidity_usd: q.liquidity_usd,
        trade_fee_bps,
        sol_perp_3s_impulse_pct: sensor.sol_perp_3s_impulse_pct,
        proposed_notional_usd: decision.bullet_usd,
        adaptive_stop_px_usd: decision.hard_scalp_sl_px,
        target_px_usd: decision.target_scalp_tp_px,
    })
    .map_err(|reason| reason.as_str())?;
    Ok(Entry {
        notional: plan.notional_usd,
        effective_price: plan.effective_entry_px_usd,
        fee: plan.entry_fee_usd,
    })
}

fn collect(reader: impl BufRead) -> Result<(Markets, Report), String> {
    let mut markets = Markets::new();
    let mut report = Report::default();
    let mut last_capture = f64::NEG_INFINITY;
    let mut previous_revision = None;
    for line in reader.lines() {
        let line = line.map_err(|e| e.to_string())?;
        if line.trim().is_empty() {
            continue;
        }
        report.input_lines += 1;
        let Ok(snapshot) = serde_json::from_str::<Snapshot>(&line) else {
            report.invalid_snapshots += 1;
            continue;
        };
        if snapshot.schema_version != 1
            || snapshot.mode != "PAPER"
            || snapshot.release_revision.is_empty()
            || snapshot.release_revision == "unknown"
            || !snapshot.captured_at_epoch.is_finite()
            || snapshot.captured_at_epoch <= 0.0
            || snapshot.captured_at_epoch <= last_capture
        {
            report.invalid_snapshots += 1;
            continue;
        }
        last_capture = snapshot.captured_at_epoch;
        report.valid_snapshots += 1;
        *report
            .snapshot_counts_by_revision
            .entry(snapshot.release_revision.clone())
            .or_default() += 1;
        if previous_revision.as_ref() != Some(&snapshot.release_revision) {
            report.release_segments += 1;
            previous_revision = Some(snapshot.release_revision.clone());
        }
        for candidate in &snapshot.candidates {
            let Some(q) = candidate
                .quote
                .as_ref()
                .filter(|q| valid_quote(q, &candidate.candidate, last_capture))
            else {
                let reason = if candidate
                    .quote
                    .as_ref()
                    .is_some_and(|quote| observed_fee(quote).is_none())
                {
                    *report
                        .missing_fee_quote_counts_by_revision
                        .entry(snapshot.release_revision.clone())
                        .or_default() += 1;
                    "missing_or_invalid_observed_fee"
                } else {
                    "missing_stale_invalid_or_wrong_pool_quote"
                };
                reject(&mut report, reason);
                continue;
            };
            let market = markets
                .entry((
                    snapshot.release_revision.clone(),
                    report.release_segments,
                    q.token_address.clone(),
                    q.pool_address.clone(),
                ))
                .or_default();
            if market
                .last()
                .is_some_and(|last| q.slot < last.slot || q.updated_at_epoch < last.observed_at)
            {
                report.duplicate_or_regressed_quotes += 1;
                continue;
            }
            let repeated = market
                .last()
                .is_some_and(|last| q.slot == last.slot && q.updated_at_epoch == last.observed_at);
            if repeated {
                report.duplicate_or_regressed_quotes += 1;
                // Sensor/security can become ready while a reserve quote remains
                // fresh. Admit its first eligible decision at this capture time,
                // preserving the earlier quote as a possible endpoint.
                if market.last().is_some_and(|last| last.entry.is_some()) {
                    continue;
                }
            } else {
                report.valid_unique_quotes += 1;
            }
            let entry = match signal_entry(&snapshot, candidate, q) {
                Ok(entry) => {
                    report.signal_eligible_quotes += 1;
                    Some(entry)
                }
                Err(reason) => {
                    reject(&mut report, reason);
                    None
                }
            };
            if repeated {
                if entry.is_none() {
                    continue;
                }
                report.newly_eligible_repeated_quotes += 1;
            }
            market.push(Sample {
                captured_at: last_capture,
                observed_at: q.updated_at_epoch,
                slot: q.slot,
                price: q.price_usd,
                liquidity: q.liquidity_usd,
                trade_fee_bps: q.trade_fee_bps.expect("validated observed fee"),
                entry,
            });
        }
    }
    Ok((markets, report))
}

fn evaluate(markets: &Markets, report: &mut Report) {
    for ((revision, _, _, _), samples) in markets {
        for horizon in HORIZONS_SECONDS {
            let horizon_report = report
                .by_revision
                .entry(revision.clone())
                .or_default()
                .entry(horizon)
                .or_default();
            let mut next_start = f64::NEG_INFINITY;
            for (i, start) in samples.iter().enumerate() {
                let Some(entry) = start.entry.filter(|_| start.captured_at >= next_start) else {
                    continue;
                };
                let target = start.captured_at + horizon as f64;
                // Selection does not depend on endpoint availability or its return.
                next_start = target + ENDPOINT_TOLERANCE_SECONDS;
                let end = samples[i + 1..]
                    .iter()
                    .take_while(|s| s.captured_at <= next_start)
                    .find(|s| s.captured_at >= target && s.observed_at >= target);
                let result = end.map(|end| {
                    let (proceeds, _) = estimate_net_liquidation_value_usd_with_fee(
                        entry.notional,
                        entry.effective_price,
                        end.price,
                        end.liquidity,
                        end.trade_fee_bps,
                    );
                    let pnl = round2(proceeds - entry.notional - entry.fee);
                    let mark = (end.price / start.price - 1.0) * 10_000.0;
                    let net = pnl / entry.notional * 10_000.0;
                    (mark, net, mark - net, pnl)
                });
                horizon_report.totals.record(result);
                let block =
                    (start.captured_at / BLOCK_SECONDS).floor() as u64 * BLOCK_SECONDS as u64;
                horizon_report
                    .chronological_blocks
                    .entry(block)
                    .or_default()
                    .record(result);
            }
        }
    }
}

fn main() {
    let args: Vec<_> = std::env::args().collect();
    if !(2..=3).contains(&args.len()) {
        eprintln!("Usage: research_eval /path/to/research.jsonl [EVALUATOR_REVISION]");
        std::process::exit(2);
    }
    let result = File::open(&args[1])
        .map_err(|e| e.to_string())
        .and_then(|file| collect(BufReader::new(file)));
    let (markets, mut report) = match result {
        Ok(result) => result,
        Err(error) => {
            eprintln!("Cannot evaluate capture: {error}");
            std::process::exit(1);
        }
    };
    evaluate(&markets, &mut report);
    println!("{}", serde_json::to_string_pretty(&serde_json::json!({
        "method": {
            "evaluator_revision": args.get(2).map(String::as_str).unwrap_or("not-recorded"),
            "name": "prospective_fixed_horizon_opportunity_study",
            "horizons_seconds": HORIZONS_SECONDS,
            "endpoint_tolerance_seconds": ENDPOINT_TOLERANCE_SECONDS,
            "chronological_block_seconds": BLOCK_SECONDS,
            "selection": "First signal-qualified decision per unique quote, including eligibility transitions while a quote stays fresh; nonoverlapping per contiguous release segment/token/pool/horizon. Portfolio admission and cash constraints are excluded.",
            "universe": "Only candidates present in the captured discovery shortlist; upstream security/discovery selection is not reconstructed. This is not an unbiased full-market universe.",
            "model_version": "All captures use the evaluator executable's current entry gates and cost formulas, grouped by capture release revision. Historical policy versions are not replayed.",
            "execution": "Hypothetical full liquidation at next valid endpoint; observed per-pool fee bounds at entry and endpoint, plus shared normal exit-cost model. First-order additive fee/impact/slippage and q*fee entry debit are approximations, not exact swap fills. Net return divides P&L by trade notional, excluding entry fee from that denominator. No intervening stops or security exits modeled.",
            "fee_data": "Missing or invalid observed fee bounds exclude quotes. Earlier capture revisions without fee observations are unusable under this model; no fee rate is retrofitted.",
            "limitations": "Descriptive only. Markets share risk factors; nonoverlap does not imply independence. No fitted parameters, strategy backtest, Sharpe ratio, confidence claim or profitability guarantee. Missing endpoints remain missing. Return means are conditional on observed endpoints; removal from the discovery shortlist and other missingness may be informative. Horizons never cross a captured release change, including rollback to an earlier revision."
        },
        "report": report
    })).expect("serialize finite report"));
}

#[cfg(test)]
mod tests {
    use super::*;

    fn snapshot_json(now: f64, quote_time: f64) -> serde_json::Value {
        serde_json::json!({
            "schema_version": 1, "captured_at_epoch": now,
            "release_revision": "test-revision", "mode": "PAPER",
            "candidate_scope":"test shortlist", "balances":{}, "open_positions":{}, "cooldowns":{},
            "latest_solana_slot": quote_time as u64,
            "sensor": { "updated_at_epoch":now, "sol_perp_3s_impulse_pct":0.1,
                "sol_perp_l2_obi":0.2, "impulse_window_seconds":3.2 },
            "candidates": [{
                "candidate": { "chain":"solana", "token_address":"mint", "pool_address":"pool",
                    "symbol":"TEST", "price_usd":1.0, "liquidity_usd":200000.0,
                    "price_change_5m_pct":2.0, "price_change_1h_pct":5.0, "buys_5m":40, "sells_5m":10 },
                "quote": { "token_address":"mint", "pool_address":"pool", "price_usd":1.0,
                    "liquidity_usd":200000.0, "updated_at_epoch":quote_time, "slot":quote_time as u64,
                    "momentum_10s":{"return_pct":2.0,"reference_observed_at_epoch":quote_time-10.0,"actual_span_seconds":10.0},
                    "entry_flow_confirmed":true,
                    "m5_chg_pct":2.0, "h1_chg_pct":5.0, "m5_buys":40.0, "m5_sells":10.0,
                    "m5_bs_ratio":3.0, "h1_bs_ratio":3.0, "cabal_slots_delta":0,
                    "source":"SOLANA_RPC_SNAPSHOT", "execution_liquidity_supported":true,
                    "trade_fee_bps":30.0 },
                "security_check": { "chain":"solana", "token_address":"mint", "is_safe":true,
                    "mint_authority":null, "freeze_authority":null, "rugcheck_normalised_score":1,
                    "lp_locked_pct":100.0, "verdict":"PASSED_SOLANA_CONTRACT_SHIELD", "checked_at_epoch":now }
            }]
        })
    }

    #[test]
    fn ingestion_excludes_stale_replayed_and_out_of_order_records() {
        let lines = [
            snapshot_json(1000.0, 1000.0),
            snapshot_json(1001.0, 1000.0), // Repeated quote, not a new observation.
            snapshot_json(1002.0, 998.0),  // Four seconds old.
            snapshot_json(1004.0, 1004.0),
            snapshot_json(1003.0, 1003.0), // Capture time regressed.
        ]
        .iter()
        .map(serde_json::Value::to_string)
        .collect::<Vec<_>>()
        .join("\n")
            + "\ninvalid-json\n";
        let (markets, report) = collect(BufReader::new(lines.as_bytes())).unwrap();
        assert_eq!(report.input_lines, 6);
        assert_eq!(report.invalid_snapshots, 2);
        assert_eq!(report.duplicate_or_regressed_quotes, 1);
        assert_eq!(report.valid_unique_quotes, 2);
        assert_eq!(report.signal_eligible_quotes, 2);
        assert_eq!(markets.values().next().unwrap().len(), 2);
        assert_eq!(
            report.signal_rejection_counts["missing_stale_invalid_or_wrong_pool_quote"],
            1
        );
    }

    #[test]
    fn unknown_return_horizon_and_old_chain_slot_do_not_become_signals() {
        let mut value = snapshot_json(1000.0, 1000.0);
        value["sensor"]["impulse_window_seconds"] = serde_json::Value::Null;
        let snapshot: Snapshot = serde_json::from_value(value.clone()).unwrap();
        let candidate = &snapshot.candidates[0];
        assert!(signal_entry(&snapshot, candidate, candidate.quote.as_ref().unwrap()).is_err());
        value["sensor"]["impulse_window_seconds"] = serde_json::json!(3.2);
        value["latest_solana_slot"] = serde_json::json!(1009);
        let snapshot: Snapshot = serde_json::from_value(value).unwrap();
        let candidate = &snapshot.candidates[0];
        assert!(signal_entry(&snapshot, candidate, candidate.quote.as_ref().unwrap()).is_err());
    }

    #[test]
    fn legacy_pool_horizon_is_unknown_for_entry_but_keeps_endpoint_prices() {
        let start = snapshot_json(1000.0, 1000.0);
        let mut endpoint = snapshot_json(1010.0, 1010.0);
        let quote = endpoint["candidates"][0]["quote"].as_object_mut().unwrap();
        quote.remove("momentum_10s");
        quote.remove("entry_flow_confirmed");
        let lines = format!("{start}\n{endpoint}");
        let (markets, mut report) = collect(BufReader::new(lines.as_bytes())).unwrap();
        assert_eq!(report.valid_unique_quotes, 2);
        assert_eq!(report.signal_eligible_quotes, 1);
        assert_eq!(
            report.signal_rejection_counts["pool_momentum_horizon_or_flow_unconfirmed"],
            1
        );
        evaluate(&markets, &mut report);
        assert_eq!(
            report.by_revision["test-revision"][&10]
                .totals
                .labeled_events,
            1
        );
    }

    #[test]
    fn unchanged_quote_can_become_eligible_once_at_the_actual_decision_time() {
        for sensor_warming_up in [true, false] {
            let mut initial = snapshot_json(1000.0, 1000.0);
            if sensor_warming_up {
                initial["sensor"]["impulse_window_seconds"] = serde_json::Value::Null;
            } else {
                initial["candidates"][0]["security_check"] = serde_json::Value::Null;
            }
            let mut early_endpoint = snapshot_json(1010.0, 1010.0);
            early_endpoint["sensor"]["impulse_window_seconds"] = serde_json::Value::Null;
            early_endpoint["candidates"][0]["quote"]["price_usd"] = serde_json::json!(2.0);
            let mut endpoint = snapshot_json(1011.0, 1011.0);
            endpoint["sensor"]["impulse_window_seconds"] = serde_json::Value::Null;
            endpoint["candidates"][0]["quote"]["price_usd"] = serde_json::json!(1.1);
            let lines = [
                initial,
                snapshot_json(1001.0, 1000.0),
                snapshot_json(1002.0, 1000.0),
                early_endpoint,
                endpoint,
            ]
            .iter()
            .map(serde_json::Value::to_string)
            .collect::<Vec<_>>()
            .join("\n");
            let (markets, mut report) = collect(BufReader::new(lines.as_bytes())).unwrap();
            assert_eq!(report.valid_unique_quotes, 3);
            assert_eq!(report.signal_eligible_quotes, 1);
            assert_eq!(report.newly_eligible_repeated_quotes, 1);
            let samples = markets.values().next().unwrap();
            assert!(samples[0].entry.is_none());
            assert_eq!(samples[0].captured_at, 1000.0);
            assert!(samples[1].entry.is_some());
            assert_eq!(samples[1].captured_at, 1001.0);
            assert_eq!(samples[1].observed_at, 1000.0);
            evaluate(&markets, &mut report);
            let metrics = &report.by_revision["test-revision"][&10].totals;
            assert_eq!(metrics.selected_signal_events, 1);
            assert_eq!(metrics.labeled_events, 1);
            assert!((metrics.mean_mark_return_bps.unwrap() - 1000.0).abs() < 1e-9);
        }
    }

    #[test]
    fn slot_zero_is_not_an_executable_quote_even_without_chain_telemetry() {
        for latest in [serde_json::Value::Null, serde_json::json!(1)] {
            let mut snapshot = snapshot_json(1000.0, 1000.0);
            snapshot["latest_solana_slot"] = latest;
            snapshot["candidates"][0]["quote"]["slot"] = serde_json::json!(0);
            let line = snapshot.to_string();
            let (markets, report) = collect(BufReader::new(line.as_bytes())).unwrap();
            assert!(markets.is_empty());
            assert_eq!(report.signal_eligible_quotes, 0);
            assert_eq!(
                report.signal_rejection_counts["missing_stale_invalid_or_wrong_pool_quote"],
                1
            );
        }
    }

    #[test]
    fn rollback_cannot_supply_an_endpoint_across_release_boundaries() {
        let mut intervening = snapshot_json(1005.0, 1005.0);
        intervening["release_revision"] = serde_json::json!("intervening-release");
        intervening["candidates"] = serde_json::json!([]);
        let mut rollback_endpoint = snapshot_json(1010.0, 1010.0);
        rollback_endpoint["sensor"]["impulse_window_seconds"] = serde_json::Value::Null;
        let lines = [
            snapshot_json(1000.0, 1000.0),
            intervening,
            rollback_endpoint,
        ]
        .iter()
        .map(serde_json::Value::to_string)
        .collect::<Vec<_>>()
        .join("\n");
        let (markets, mut report) = collect(BufReader::new(lines.as_bytes())).unwrap();
        assert_eq!(report.release_segments, 3);
        evaluate(&markets, &mut report);
        let metrics = &report.by_revision["test-revision"][&10].totals;
        assert_eq!(metrics.selected_signal_events, 1);
        assert_eq!(metrics.missing_endpoints, 1);
        assert_eq!(metrics.labeled_events, 0);
        assert_eq!(metrics.mean_net_return_bps, None);
    }

    #[test]
    fn missing_or_invalid_observed_fees_are_not_replaced_by_a_default() {
        for fee in [
            serde_json::Value::Null,
            serde_json::json!(-1.0),
            serde_json::json!(10_000.0),
        ] {
            let mut snapshot = snapshot_json(1000.0, 1000.0);
            snapshot["candidates"][0]["quote"]["trade_fee_bps"] = fee;
            let line = snapshot.to_string();
            let (markets, report) = collect(BufReader::new(line.as_bytes())).unwrap();
            assert!(markets.is_empty());
            assert_eq!(report.signal_eligible_quotes, 0);
            assert_eq!(
                report.signal_rejection_counts["missing_or_invalid_observed_fee"],
                1
            );
        }
        // The pre-fee-observation schema remains readable but is unusable for
        // this cost model; there must be no retrospective 30bps substitution.
        let mut legacy = snapshot_json(1000.0, 1000.0);
        legacy["candidates"][0]["quote"]
            .as_object_mut()
            .unwrap()
            .remove("trade_fee_bps");
        let line = legacy.to_string();
        let (markets, report) = collect(BufReader::new(line.as_bytes())).unwrap();
        assert!(markets.is_empty());
        assert_eq!(report.valid_snapshots, 1);
        assert_eq!(
            report.signal_rejection_counts["missing_or_invalid_observed_fee"],
            1
        );
    }

    #[test]
    fn entry_and_endpoint_use_their_own_observed_fee_bounds() {
        let mut start = snapshot_json(1000.0, 1000.0);
        start["candidates"][0]["quote"]["trade_fee_bps"] = serde_json::json!(30.0);
        let mut end = snapshot_json(1010.0, 1010.0);
        end["candidates"][0]["quote"]["trade_fee_bps"] = serde_json::json!(200.0);
        end["sensor"]["impulse_window_seconds"] = serde_json::Value::Null;
        let lines = format!("{start}\n{end}");
        let (markets, mut report) = collect(BufReader::new(lines.as_bytes())).unwrap();
        let entry = markets.values().next().unwrap()[0].entry.unwrap();
        assert_eq!(entry.fee, round2(entry.notional * 0.003 + 0.20));
        evaluate(&markets, &mut report);
        let metrics = &report.by_revision["test-revision"][&10].totals;
        let (proceeds, _) = estimate_net_liquidation_value_usd_with_fee(
            entry.notional,
            entry.effective_price,
            1.0,
            200_000.0,
            200.0,
        );
        assert_eq!(metrics.labeled_events, 1);
        assert_eq!(
            metrics.mean_hypothetical_pnl_usd,
            Some(round2(proceeds - entry.notional - entry.fee))
        );
        // Flat marks still lose over 2.3% from the observed 0.3% entry and
        // 2% exit charges, before impact/slippage and fixed charges.
        assert!(metrics.mean_net_return_bps.unwrap() < -230.0);
    }

    #[test]
    fn current_sol_stress_is_used_in_entry_sizing() {
        let calm: Snapshot = serde_json::from_value(snapshot_json(1000.0, 1000.0)).unwrap();
        let mut stressed = calm.clone();
        stressed.sensor.sol_perp_3s_impulse_pct = -0.2;
        let candidate = &stressed.candidates[0];
        let quote = candidate.quote.as_ref().unwrap();
        let entry = signal_entry(&stressed, candidate, quote).unwrap();
        let calm_entry = signal_entry(&calm, &calm.candidates[0], quote).unwrap();
        assert!(entry.notional < calm_entry.notional);
        let decision = evaluate_hft_slot0_entry(HftEntryInput {
            spot_px_usd: quote.price_usd,
            pool_liquidity_usd: quote.liquidity_usd,
            cabal_slots_delta: quote.cabal_slots_delta,
            buy_sell_ratio_1m: quote.m5_bs_ratio,
            price_impulse_10s_pct: quote.m5_chg_pct,
            sol_perp_3s_impulse_pct: -0.2,
            sol_perp_l2_obi: stressed.sensor.sol_perp_l2_obi,
            is_pre_cached_safe: 1,
            base_hft_bullet_usd: DEFAULT_BASE_BULLET_USD,
        });
        let plan = plan_cost_aware_entry(CostAwareEntryInput {
            spot_px_usd: quote.price_usd,
            pool_liquidity_usd: quote.liquidity_usd,
            trade_fee_bps: quote.trade_fee_bps.unwrap(),
            sol_perp_3s_impulse_pct: -0.2,
            proposed_notional_usd: decision.bullet_usd,
            adaptive_stop_px_usd: decision.hard_scalp_sl_px,
            target_px_usd: decision.target_scalp_tp_px,
        })
        .unwrap();
        assert_eq!(entry.notional, plan.notional_usd);
        assert_eq!(entry.effective_price, plan.effective_entry_px_usd);
        assert_eq!(entry.fee, plan.entry_fee_usd);
    }

    #[test]
    fn high_observed_fees_remain_visible_but_do_not_authorize_signals() {
        for fee_bps in [100.0, 150.0] {
            let mut snapshot = snapshot_json(1000.0, 1000.0);
            snapshot["candidates"][0]["quote"]["trade_fee_bps"] = serde_json::json!(fee_bps);
            let line = snapshot.to_string();
            let (markets, mut report) = collect(BufReader::new(line.as_bytes())).unwrap();
            assert_eq!(report.valid_unique_quotes, 1);
            assert_eq!(report.signal_eligible_quotes, 0);
            assert_eq!(
                report.signal_rejection_counts["costs_exceed_profit_floor"],
                1
            );
            let sample = &markets.values().next().unwrap()[0];
            assert_eq!(sample.trade_fee_bps, fee_bps);
            assert!(sample.entry.is_none());
            evaluate(&markets, &mut report);
            assert!(report
                .by_revision
                .values()
                .all(|horizons| horizons.values().all(|horizon| {
                    horizon.totals.selected_signal_events == 0 && horizon.totals.labeled_events == 0
                })));
        }
    }

    #[test]
    fn unusable_older_revision_stays_visible_in_capture_coverage() {
        let mut legacy = snapshot_json(1000.0, 1000.0);
        legacy["release_revision"] = serde_json::json!("legacy-without-fees");
        legacy["candidates"][0]["quote"]["trade_fee_bps"] = serde_json::Value::Null;
        let current = snapshot_json(1010.0, 1010.0);
        let lines = format!("{legacy}\n{current}");
        let (markets, mut report) = collect(BufReader::new(lines.as_bytes())).unwrap();
        evaluate(&markets, &mut report);
        assert_eq!(report.snapshot_counts_by_revision["legacy-without-fees"], 1);
        assert_eq!(report.snapshot_counts_by_revision["test-revision"], 1);
        assert_eq!(
            report.missing_fee_quote_counts_by_revision["legacy-without-fees"],
            1
        );
        assert!(!report
            .missing_fee_quote_counts_by_revision
            .contains_key("test-revision"));
        assert!(!report.by_revision.contains_key("legacy-without-fees"));
        assert_eq!(
            report.by_revision["test-revision"][&10]
                .totals
                .selected_signal_events,
            1
        );
    }

    fn sample(time: f64, price: f64, entry: bool) -> Sample {
        Sample {
            captured_at: time,
            observed_at: time,
            slot: time as u64,
            price,
            liquidity: 200_000.0,
            trade_fee_bps: 30.0,
            entry: entry.then_some(Entry {
                notional: 100.0,
                effective_price: 1.0028,
                fee: 0.50,
            }),
        }
    }

    #[test]
    fn labels_use_shared_net_cost_model_and_do_not_overlap() {
        let samples = vec![
            sample(1000.0, 1.0, true),
            sample(1001.0, 1.0, true),
            sample(1010.0, 1.01, false),
        ];
        let markets = BTreeMap::from([(("rev".into(), 1, "mint".into(), "pool".into()), samples)]);
        let mut report = Report::default();
        evaluate(&markets, &mut report);
        let m = &report.by_revision["rev"][&10].totals;
        assert_eq!(m.selected_signal_events, 1);
        assert_eq!(m.labeled_events, 1);
        let (proceeds, _) =
            estimate_net_liquidation_value_usd_with_fee(100.0, 1.0028, 1.01, 200_000.0, 30.0);
        assert_eq!(
            m.mean_hypothetical_pnl_usd,
            Some(round2(proceeds - 100.0 - 0.50))
        );
        assert!(m.mean_mark_return_bps.unwrap() > m.mean_net_return_bps.unwrap());
        assert_eq!(report.by_revision["rev"][&30].totals.missing_endpoints, 1);
    }

    #[test]
    fn stale_late_and_other_revision_endpoints_are_not_filled() {
        let mut stale_end = sample(1010.0, 1.10, false);
        stale_end.observed_at = 1009.0;
        let markets = BTreeMap::from([
            (
                ("old".into(), 1, "mint".into(), "pool".into()),
                vec![
                    sample(1000.0, 1.0, true),
                    stale_end,
                    sample(1013.0, 1.2, false),
                ],
            ),
            (
                ("new".into(), 2, "mint".into(), "pool".into()),
                vec![sample(1010.0, 1.1, false)],
            ),
        ]);
        let mut report = Report::default();
        evaluate(&markets, &mut report);
        let m = &report.by_revision["old"][&10].totals;
        assert_eq!(m.labeled_events, 0);
        assert_eq!(m.missing_endpoints, 1);
        assert_eq!(m.mean_net_return_bps, None);
    }
}
