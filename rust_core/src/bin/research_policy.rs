//! Read-only JSONL policy/cost bridge for the prospective candidate panel.
//!
//! Request: {received_at_epoch, latest_solana_slot, sensor,
//!           rows:[{candidate,quote,security_check,allow_entry?}]} (1 MiB, 128 rows).
//! Response: {schema_version:1,rows:[{candidate,quote,control_rejection,entry,features}]}.
//! A control entry is a fixed $100 hypothetical purchase. Current-policy flags
//! exclude portfolio capacity, cash, cooldowns and previous purchases. Broad
//! controls require verified executable quotes and security, but do not require
//! momentum, SOL alignment or a positive modeled profit floor. No network,
//! portfolio construction, file writes, clock reads or trading occur here.

use serde::{Deserialize, Serialize};
use std::io::{self, BufRead, BufReader, Write};
use web3_quant_core::config::{
    DEFAULT_BASE_BULLET_USD, HFT_COPY_WAVE_SLIPPAGE_BPS, JITO_FRANKFURT_TIP_USD,
    MAX_10S_IMPULSE_PCT, MAX_TAPE_STALENESS_SECONDS, MIN_10S_IMPULSE_PCT, MIN_1H_TREND_CHG_PCT,
    MIN_1M_BUY_SELL_RATIO, MIN_5M_BUYS_COUNT, MIN_POOL_LIQUIDITY_USD, SOLANA_BASE_AND_CU_FEE_USD,
};
use web3_quant_core::discovery::TokenSecurityVerdict;
use web3_quant_core::engine::{DiscoveredTokenCandidate, PoolTapeObservation};
use web3_quant_core::hft_engine::{
    cpmm_average_buy_price_premium, estimate_net_liquidation_value_usd_with_fee,
    evaluate_hft_slot0_entry, plan_cost_aware_entry, CostAwareEntryInput, CostAwareEntryPlan,
    HftEntryInput, HftSignalDecision,
};
use web3_quant_core::schema::CrossChainSensor;

const MAX_LINE_BYTES: usize = 1024 * 1024;
const MAX_ROWS: usize = 128;
const NOTIONAL_USD: f64 = 100.0;

fn round2(value: f64) -> f64 {
    (value * 100.0).round() / 100.0
}
fn allow_entry_default() -> bool {
    true
}

#[derive(Clone, Debug, Deserialize)]
struct InputRow {
    candidate: DiscoveredTokenCandidate,
    quote: Option<PoolTapeObservation>,
    security_check: Option<TokenSecurityVerdict>,
    #[serde(default = "allow_entry_default")]
    allow_entry: bool,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    received_at_epoch: f64,
    latest_solana_slot: Option<u64>,
    sensor: CrossChainSensor,
    rows: Vec<InputRow>,
}

#[derive(Clone, Copy, Debug, Serialize)]
struct Entry {
    notional_usd: f64,
    effective_price_usd: f64,
    fee_usd: f64,
}

#[derive(Debug, Default, Serialize)]
struct Features {
    current_signal_before_cost_gate: bool,
    current_entry: bool,
    signal_rejection: Option<&'static str>,
    cost_rejection: Option<&'static str>,
    modeled_flat_net_pnl_usd: Option<f64>,
    modeled_flat_cost_bps: Option<f64>,
    actual_signal_plan: Option<CostAwareEntryPlan>,
}

#[derive(Debug, Serialize)]
struct Row {
    candidate: DiscoveredTokenCandidate,
    quote: Option<PoolTapeObservation>,
    security_check: Option<TokenSecurityVerdict>,
    allow_entry: bool,
    quote_rejection: Option<&'static str>,
    control_rejection: Option<&'static str>,
    entry: Option<Entry>,
    features: Features,
}

#[derive(Debug, Serialize)]
struct Response {
    schema_version: u32,
    requested_rows: usize,
    evaluated_at_epoch: Option<f64>,
    rows: Vec<Row>,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<&'static str>,
}

impl Response {
    fn error(error: &'static str) -> Self {
        Self {
            schema_version: 1,
            requested_rows: 0,
            evaluated_at_epoch: None,
            rows: vec![],
            error: Some(error),
        }
    }
}

fn quote_rejection(row: &InputRow, now: f64) -> Option<&'static str> {
    let candidate = &row.candidate;
    if candidate.chain != "solana"
        || candidate.pool_address.trim().is_empty()
        || candidate.token_address.trim().is_empty()
    {
        return Some("invalid_candidate_identity");
    }
    let Some(quote) = &row.quote else {
        return Some("quote_unavailable");
    };
    if quote.pool_address != candidate.pool_address
        || quote.token_address != candidate.token_address
    {
        return Some("quote_identity_mismatch");
    }
    if !quote.execution_liquidity_supported {
        return Some("unsupported_execution_liquidity");
    }
    if !quote
        .trade_fee_bps
        .is_some_and(|fee| fee.is_finite() && (0.0..10_000.0).contains(&fee))
    {
        return Some("missing_or_invalid_fee");
    }
    if !matches!(
        quote.source.as_str(),
        "PROCESSED_POOL_OBSERVATION" | "YELLOWSTONE_TRANSACTION" | "SOLANA_RPC_SNAPSHOT"
    ) {
        return Some("quote_source_unsupported");
    }
    if quote.slot == 0 {
        return Some("quote_slot_invalid");
    }
    if !quote.updated_at_epoch.is_finite()
        || quote.updated_at_epoch <= 0.0
        || quote.updated_at_epoch > now
    {
        return Some("quote_time_invalid_or_future");
    }
    if now - quote.updated_at_epoch > MAX_TAPE_STALENESS_SECONDS {
        return Some("quote_stale");
    }
    if !quote.price_usd.is_finite()
        || quote.price_usd <= 0.0
        || !quote.liquidity_usd.is_finite()
        || quote.liquidity_usd <= 0.0
    {
        return Some("quote_price_or_liquidity_invalid");
    }
    None
}

fn control_rejection(row: &InputRow, now: f64) -> Option<&'static str> {
    if let Some(reason) = quote_rejection(row, now) {
        return Some(reason);
    }
    if !row.allow_entry {
        return Some("followup_not_entry");
    }
    if row.quote.as_ref().expect("validated quote").liquidity_usd < MIN_POOL_LIQUIDITY_USD {
        return Some("insufficient_pool_depth");
    }
    if !row.security_check.as_ref().is_some_and(|security| {
        security.chain == "solana"
            && security.token_address == row.candidate.token_address
            && security.is_safe
            && security.is_fresh_at(now)
    }) {
        return Some("security_not_currently_approved");
    }
    None
}

fn fixed_entry(quote: &PoolTapeObservation) -> Option<(Entry, f64)> {
    let fee = quote.trade_fee_bps?;
    let entry = Entry {
        notional_usd: NOTIONAL_USD,
        effective_price_usd: quote.price_usd
            * (1.0
                + cpmm_average_buy_price_premium(NOTIONAL_USD, quote.liquidity_usd)
                + HFT_COPY_WAVE_SLIPPAGE_BPS / 10_000.0),
        // Preserve the planner's exact arithmetic order at half-cent ties.
        fee_usd: round2(
            NOTIONAL_USD * fee / 10_000.0 + JITO_FRANKFURT_TIP_USD + SOLANA_BASE_AND_CU_FEE_USD,
        ),
    };
    if !entry.effective_price_usd.is_finite()
        || entry.effective_price_usd <= 0.0
        || !entry.fee_usd.is_finite()
    {
        return None;
    }
    let (_, pnl) = estimate_net_liquidation_value_usd_with_fee(
        NOTIONAL_USD,
        entry.effective_price_usd,
        quote.price_usd,
        quote.liquidity_usd,
        fee,
    );
    let net = round2(pnl - entry.fee_usd);
    net.is_finite().then_some((entry, net))
}

fn current_signal(
    quote: &PoolTapeObservation,
    request: &Request,
) -> Result<HftSignalDecision, &'static str> {
    let sensor = &request.sensor;
    if !sensor.updated_at_epoch.is_finite()
        || sensor.updated_at_epoch <= 0.0
        || !(-0.5..=MAX_TAPE_STALENESS_SECONDS)
            .contains(&(request.received_at_epoch - sensor.updated_at_epoch))
        || !sensor
            .impulse_window_seconds
            .is_some_and(|window| window.is_finite() && (3.0..=4.0).contains(&window))
        || !sensor.sol_perp_3s_impulse_pct.is_finite()
        || !sensor.sol_perp_l2_obi.is_finite()
        || sensor.sol_perp_l2_obi.abs() > 1.0
    {
        return Err("sensor_unavailable_or_invalid_horizon");
    }
    let impulse_10s_pct = quote
        .entry_impulse_10s_pct()
        .ok_or("pool_momentum_horizon_or_flow_unconfirmed")?;
    if quote.m5_buys < f64::from(MIN_5M_BUYS_COUNT)
        || quote.m5_bs_ratio < MIN_1M_BUY_SELL_RATIO
        || !(MIN_10S_IMPULSE_PCT..=MAX_10S_IMPULSE_PCT).contains(&impulse_10s_pct)
        || quote.h1_chg_pct < MIN_1H_TREND_CHG_PCT
        || !quote.m5_buys.is_finite()
        || !quote.h1_chg_pct.is_finite()
    {
        return Err("pool_momentum_flow_or_depth_gate");
    }
    let decision = evaluate_hft_slot0_entry(HftEntryInput {
        spot_px_usd: quote.price_usd,
        pool_liquidity_usd: quote.liquidity_usd,
        cabal_slots_delta: match request.latest_solana_slot {
            Some(0) => return Err("slot_telemetry_unavailable"),
            Some(latest) => latest.saturating_sub(quote.slot).min(i32::MAX as u64) as i32,
            None => quote.cabal_slots_delta,
        },
        buy_sell_ratio_1m: quote.m5_bs_ratio,
        price_impulse_10s_pct: impulse_10s_pct,
        sol_perp_3s_impulse_pct: sensor.sol_perp_3s_impulse_pct,
        sol_perp_l2_obi: sensor.sol_perp_l2_obi,
        is_pre_cached_safe: 1,
        base_hft_bullet_usd: DEFAULT_BASE_BULLET_USD,
    });
    if decision.action_code != 1 || decision.impulse_score < 65.0 || decision.bullet_usd < 25.0 {
        return Err("entry_model_veto_or_score");
    }
    Ok(decision)
}

fn evaluate_row(row: &InputRow, request: &Request) -> Row {
    let mut output = Row {
        candidate: row.candidate.clone(),
        quote: row.quote.clone(),
        security_check: row.security_check.clone(),
        allow_entry: row.allow_entry,
        quote_rejection: quote_rejection(row, request.received_at_epoch),
        control_rejection: control_rejection(row, request.received_at_epoch),
        entry: None,
        features: Features::default(),
    };
    if let Some(reason) = output.control_rejection {
        output.features.signal_rejection = Some(reason);
        return output;
    }
    let quote = row.quote.as_ref().expect("control validated quote");
    let Some((entry, flat_pnl)) = fixed_entry(quote) else {
        output.control_rejection = Some("nonfinite_cost_calculation");
        output.features.signal_rejection = Some("nonfinite_cost_calculation");
        return output;
    };
    output.entry = Some(entry);
    output.features.modeled_flat_net_pnl_usd = Some(flat_pnl);
    output.features.modeled_flat_cost_bps = Some(-flat_pnl / NOTIONAL_USD * 10_000.0);
    let decision = match current_signal(quote, request) {
        Ok(decision) => decision,
        Err(reason) => {
            output.features.signal_rejection = Some(reason);
            return output;
        }
    };
    output.features.current_signal_before_cost_gate = true;
    match plan_cost_aware_entry(CostAwareEntryInput {
        spot_px_usd: quote.price_usd,
        pool_liquidity_usd: quote.liquidity_usd,
        trade_fee_bps: quote.trade_fee_bps.expect("control validated fee"),
        sol_perp_3s_impulse_pct: request.sensor.sol_perp_3s_impulse_pct,
        proposed_notional_usd: decision.bullet_usd,
        adaptive_stop_px_usd: decision.hard_scalp_sl_px,
        target_px_usd: decision.target_scalp_tp_px,
    }) {
        Ok(plan) => {
            output.features.current_entry = true;
            output.features.actual_signal_plan = Some(plan);
        }
        Err(reason) => output.features.cost_rejection = Some(reason.as_str()),
    }
    output
}

fn evaluate(raw: &[u8]) -> Response {
    if raw.len() > MAX_LINE_BYTES {
        return Response::error("request_too_large");
    }
    let request: Request = match serde_json::from_slice(raw) {
        Ok(request) => request,
        Err(_) => return Response::error("invalid_json_request"),
    };
    if !request.received_at_epoch.is_finite() || request.received_at_epoch <= 0.0 {
        return Response::error("invalid_received_at_epoch");
    }
    if request.rows.len() > MAX_ROWS {
        return Response::error("too_many_rows");
    }
    Response {
        schema_version: 1,
        requested_rows: request.rows.len(),
        evaluated_at_epoch: Some(request.received_at_epoch),
        rows: request
            .rows
            .iter()
            .map(|row| evaluate_row(row, &request))
            .collect(),
        error: None,
    }
}

enum Line {
    Data(Vec<u8>),
    TooLong,
}

fn read_line_bounded(reader: &mut impl BufRead) -> io::Result<Option<Line>> {
    let (mut output, mut too_long, mut saw_bytes) = (Vec::new(), false, false);
    loop {
        let available = reader.fill_buf()?;
        if available.is_empty() {
            return Ok(if !saw_bytes {
                None
            } else if too_long {
                Some(Line::TooLong)
            } else {
                Some(Line::Data(output))
            });
        }
        saw_bytes = true;
        let newline = available.iter().position(|byte| *byte == b'\n');
        let count = newline.unwrap_or(available.len());
        if !too_long {
            if output.len().saturating_add(count) > MAX_LINE_BYTES {
                output.clear();
                too_long = true;
            } else {
                output.extend_from_slice(&available[..count]);
            }
        }
        reader.consume(count + usize::from(newline.is_some()));
        if newline.is_some() {
            return Ok(Some(if too_long {
                Line::TooLong
            } else {
                Line::Data(output)
            }));
        }
    }
}

fn run(reader: &mut impl BufRead, writer: &mut impl Write) -> io::Result<()> {
    while let Some(line) = read_line_bounded(reader)? {
        let response = match line {
            Line::Data(raw) => evaluate(&raw),
            Line::TooLong => Response::error("request_too_large"),
        };
        serde_json::to_writer(&mut *writer, &response).map_err(io::Error::other)?;
        writer.write_all(b"\n")?;
        writer.flush()?;
    }
    Ok(())
}

fn main() -> io::Result<()> {
    run(
        &mut BufReader::new(io::stdin().lock()),
        &mut io::stdout().lock(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};

    fn fixture() -> Value {
        json!({
            "received_at_epoch":1000.0,"latest_solana_slot":100,
            "sensor":{"updated_at_epoch":1000.0,"sol_perp_3s_impulse_pct":0.45,
                "sol_perp_l2_obi":0.35,"impulse_window_seconds":3.2},
            "rows":[{
                "candidate":{"chain":"solana","pool_address":"pool","token_address":"mint",
                    "symbol":"TEST","price_usd":1.0,"liquidity_usd":500000.0,
                    "price_change_5m_pct":2.4,"price_change_1h_pct":5.0,"buys_5m":40,"sells_5m":12},
                "quote":{"token_address":"mint","pool_address":"pool","price_usd":1.0,
                    "liquidity_usd":500000.0,"updated_at_epoch":1000.0,"slot":100,
                    "momentum_10s":{"return_pct":2.4,"reference_observed_at_epoch":990.0,"actual_span_seconds":10.0},
                    "entry_flow_confirmed":true,
                    "m5_chg_pct":2.4,"h1_chg_pct":5.0,"m5_buys":40.0,"m5_sells":12.0,
                    "m5_bs_ratio":3.15,"h1_bs_ratio":2.2,"cabal_slots_delta":0,
                    "source":"PROCESSED_POOL_OBSERVATION","execution_liquidity_supported":true,
                    "trade_fee_bps":25.0},
                "security_check":{"chain":"solana","token_address":"mint","is_safe":true,
                    "mint_authority":null,"freeze_authority":null,"rugcheck_normalised_score":1,
                    "lp_locked_pct":100.0,"verdict":"PASSED_SOLANA_CONTRACT_SHIELD","checked_at_epoch":1000.0}
            }]
        })
    }

    fn response(value: &Value) -> Response {
        evaluate(&serde_json::to_vec(value).unwrap())
    }

    #[test]
    fn fixed_control_and_actual_size_plan_match_shared_native_math() {
        let value = fixture();
        let request: Request = serde_json::from_value(value.clone()).unwrap();
        let output = response(&value);
        assert!(output.error.is_none());
        assert_eq!(output.requested_rows, 1);
        assert_eq!(output.evaluated_at_epoch, Some(1000.0));
        let row = &output.rows[0];
        assert_eq!(row.security_check, request.rows[0].security_check);
        assert!(row.allow_entry);
        assert!(row.quote_rejection.is_none() && row.control_rejection.is_none());
        let entry = row.entry.unwrap();
        assert_eq!(entry.notional_usd, 100.0);
        assert_eq!(entry.effective_price_usd, 1.0022);
        assert_eq!(entry.fee_usd, 0.45);
        assert_eq!(row.features.modeled_flat_net_pnl_usd, Some(-1.34));
        assert_eq!(row.features.modeled_flat_cost_bps, Some(134.0));
        assert!(row.features.current_signal_before_cost_gate && row.features.current_entry);
        let quote = request.rows[0].quote.as_ref().unwrap();
        let decision = current_signal(quote, &request).unwrap();
        let expected = plan_cost_aware_entry(CostAwareEntryInput {
            spot_px_usd: quote.price_usd,
            pool_liquidity_usd: quote.liquidity_usd,
            trade_fee_bps: 25.0,
            sol_perp_3s_impulse_pct: 0.45,
            proposed_notional_usd: decision.bullet_usd,
            adaptive_stop_px_usd: decision.hard_scalp_sl_px,
            target_px_usd: decision.target_scalp_tp_px,
        })
        .unwrap();
        assert_eq!(row.features.actual_signal_plan, Some(expected));
        assert_ne!(expected.notional_usd, entry.notional_usd);
    }

    #[test]
    fn high_cost_controls_survive_current_entry_rejection() {
        for fee in [100.0, 150.0] {
            let mut value = fixture();
            value["rows"][0]["quote"]["trade_fee_bps"] = json!(fee);
            let output = response(&value);
            let row = &output.rows[0];
            assert!(row.control_rejection.is_none());
            assert_eq!(row.entry.unwrap().notional_usd, 100.0);
            assert!(row.features.current_signal_before_cost_gate);
            assert!(!row.features.current_entry);
            assert_eq!(row.features.signal_rejection, None);
            assert_eq!(
                row.features.cost_rejection,
                Some("costs_exceed_profit_floor")
            );
            assert!(row.features.modeled_flat_cost_bps.unwrap() > 200.0);
            assert!(row.features.actual_signal_plan.is_none());
        }
    }

    #[test]
    fn broad_controls_do_not_require_momentum_or_sol_alignment() {
        for (pointer, value, reason) in [
            (
                "/rows/0/quote/momentum_10s/return_pct",
                json!(-1.0),
                "pool_momentum_flow_or_depth_gate",
            ),
            (
                "/rows/0/quote/h1_chg_pct",
                json!(0.0),
                "pool_momentum_flow_or_depth_gate",
            ),
            (
                "/rows/0/quote/m5_buys",
                json!(0.0),
                "pool_momentum_flow_or_depth_gate",
            ),
            (
                "/sensor/sol_perp_l2_obi",
                json!(-0.2),
                "entry_model_veto_or_score",
            ),
            (
                "/sensor/sol_perp_3s_impulse_pct",
                json!(-0.4),
                "entry_model_veto_or_score",
            ),
            (
                "/sensor/impulse_window_seconds",
                Value::Null,
                "sensor_unavailable_or_invalid_horizon",
            ),
            (
                "/sensor/updated_at_epoch",
                json!(990.0),
                "sensor_unavailable_or_invalid_horizon",
            ),
            (
                "/sensor/updated_at_epoch",
                json!(1000.6),
                "sensor_unavailable_or_invalid_horizon",
            ),
            (
                "/latest_solana_slot",
                json!(0),
                "slot_telemetry_unavailable",
            ),
            (
                "/latest_solana_slot",
                json!(200),
                "entry_model_veto_or_score",
            ),
        ] {
            let mut input = fixture();
            *input.pointer_mut(pointer).unwrap() = value;
            let output = response(&input);
            let row = &output.rows[0];
            assert!(row.control_rejection.is_none(), "{pointer}");
            assert!(row.entry.is_some() && row.features.modeled_flat_cost_bps.is_some());
            assert_eq!(row.features.signal_rejection, Some(reason), "{pointer}");
            assert!(!row.features.current_signal_before_cost_gate && !row.features.current_entry);
        }
    }

    #[test]
    fn unknown_or_inconsistent_pool_horizon_preserves_control_but_blocks_signal() {
        for (pointer, value) in [
            ("/rows/0/quote/momentum_10s", Value::Null),
            ("/rows/0/quote/entry_flow_confirmed", json!(false)),
            (
                "/rows/0/quote/momentum_10s/actual_span_seconds",
                json!(10.5),
            ),
            (
                "/rows/0/quote/momentum_10s/reference_observed_at_epoch",
                json!(989.0),
            ),
        ] {
            let mut input = fixture();
            *input.pointer_mut(pointer).unwrap() = value;
            let output = response(&input);
            let row = &output.rows[0];
            assert!(row.control_rejection.is_none());
            assert!(row.entry.is_some());
            assert!(!row.features.current_signal_before_cost_gate);
            assert!(!row.features.current_entry);
            assert_eq!(
                row.features.signal_rejection,
                Some("pool_momentum_horizon_or_flow_unconfirmed")
            );
        }
        let mut legacy = fixture();
        let quote = legacy["rows"][0]["quote"].as_object_mut().unwrap();
        quote.remove("momentum_10s");
        quote.remove("entry_flow_confirmed");
        let output = response(&legacy);
        assert!(output.rows[0].entry.is_some());
        assert!(!output.rows[0].features.current_entry);
        let mut changed_alias = fixture();
        changed_alias["rows"][0]["quote"]["m5_chg_pct"] = json!(-99.0);
        assert!(response(&changed_alias).rows[0].features.current_entry);
    }

    #[test]
    fn quotes_fail_closed_for_time_identity_fee_source_and_execution() {
        for (pointer, value, reason) in [
            (
                "/rows/0/quote/updated_at_epoch",
                json!(996.49),
                "quote_stale",
            ),
            (
                "/rows/0/quote/updated_at_epoch",
                json!(1000.001),
                "quote_time_invalid_or_future",
            ),
            (
                "/rows/0/quote/updated_at_epoch",
                json!(0.0),
                "quote_time_invalid_or_future",
            ),
            (
                "/rows/0/quote/pool_address",
                json!("wrong"),
                "quote_identity_mismatch",
            ),
            (
                "/rows/0/quote/token_address",
                json!("wrong"),
                "quote_identity_mismatch",
            ),
            (
                "/rows/0/quote/trade_fee_bps",
                Value::Null,
                "missing_or_invalid_fee",
            ),
            (
                "/rows/0/quote/trade_fee_bps",
                json!(-1.0),
                "missing_or_invalid_fee",
            ),
            (
                "/rows/0/quote/trade_fee_bps",
                json!(10000.0),
                "missing_or_invalid_fee",
            ),
            (
                "/rows/0/quote/source",
                json!("INDEXED_PRICE"),
                "quote_source_unsupported",
            ),
            ("/rows/0/quote/slot", json!(0), "quote_slot_invalid"),
            (
                "/rows/0/quote/price_usd",
                json!(0.0),
                "quote_price_or_liquidity_invalid",
            ),
            (
                "/rows/0/quote/liquidity_usd",
                json!(0.0),
                "quote_price_or_liquidity_invalid",
            ),
            (
                "/rows/0/quote/execution_liquidity_supported",
                json!(false),
                "unsupported_execution_liquidity",
            ),
            (
                "/rows/0/candidate/chain",
                json!("ethereum"),
                "invalid_candidate_identity",
            ),
            ("/rows/0/quote", Value::Null, "quote_unavailable"),
        ] {
            let mut input = fixture();
            *input.pointer_mut(pointer).unwrap() = value;
            let output = response(&input);
            let row = &output.rows[0];
            assert_eq!(row.quote_rejection, Some(reason), "{pointer}");
            assert_eq!(row.control_rejection, Some(reason));
            assert!(row.entry.is_none());
            assert!(!row.features.current_entry);
        }
        for source in [
            "PROCESSED_POOL_OBSERVATION",
            "SOLANA_RPC_SNAPSHOT",
            "YELLOWSTONE_TRANSACTION",
        ] {
            let mut input = fixture();
            input["rows"][0]["quote"]["source"] = json!(source);
            input["rows"][0]["quote"]["updated_at_epoch"] = json!(996.5);
            assert!(response(&input).rows[0].control_rejection.is_none());
        }
    }

    #[test]
    fn invalid_security_blocks_entry_but_preserves_endpoint_quote() {
        for (pointer, value) in [
            ("/rows/0/security_check", Value::Null),
            ("/rows/0/security_check/is_safe", json!(false)),
            ("/rows/0/security_check/token_address", json!("wrong")),
            ("/rows/0/security_check/chain", json!("ethereum")),
            ("/rows/0/security_check/checked_at_epoch", json!(940.0)),
            ("/rows/0/security_check/checked_at_epoch", json!(1000.001)),
        ] {
            let mut input = fixture();
            *input.pointer_mut(pointer).unwrap() = value;
            let output = response(&input);
            let row = &output.rows[0];
            assert_eq!(
                row.control_rejection,
                Some("security_not_currently_approved"),
                "{pointer}"
            );
            assert!(row.quote_rejection.is_none() && row.quote.is_some());
            assert!(row.entry.is_none() && !row.features.current_entry);
        }
    }

    #[test]
    fn security_echo_preserves_original_time_for_response_receipt_revalidation() {
        let mut input = fixture();
        input["rows"][0]["security_check"]["checked_at_epoch"] = json!(940.01);
        let output = response(&input);
        assert!(output.rows[0].entry.is_some());
        let security = output.rows[0].security_check.as_ref().unwrap();
        assert_eq!(security.checked_at_epoch, 940.01);
        assert!(security.is_fresh_at(1000.0));
        assert!(!security.is_fresh_at(1000.02));
        input["received_at_epoch"] = json!(1000.02);
        let expired = response(&input);
        assert_eq!(
            expired.rows[0].control_rejection,
            Some("security_not_currently_approved")
        );
        assert_eq!(
            expired.rows[0].security_check,
            output.rows[0].security_check
        );
        assert!(expired.rows[0].quote_rejection.is_none());
    }

    #[test]
    fn duplicate_followups_preserve_endpoints_without_authorizing_entries() {
        let mut input = fixture();
        let mut helper = input["rows"][0].clone();
        helper["allow_entry"] = json!(false);
        helper["security_check"] = Value::Null;
        helper["quote"]["price_usd"] = json!(0.99);
        input["rows"].as_array_mut().unwrap().push(helper);
        let output = response(&input);
        assert_eq!(output.rows.len(), 2);
        assert!(output.rows[0].entry.is_some());
        assert_eq!(output.rows[1].control_rejection, Some("followup_not_entry"));
        assert!(!output.rows[1].allow_entry);
        assert!(output.rows[1].security_check.is_none());
        assert!(output.rows[1].quote_rejection.is_none());
        assert_eq!(output.rows[1].quote.as_ref().unwrap().price_usd, 0.99);
        assert!(output.rows[1].entry.is_none() && !output.rows[1].features.current_entry);
        input["rows"][0]["quote"]["liquidity_usd"] = json!(100_000.0);
        let output = response(&input);
        assert_eq!(
            output.rows[0].control_rejection,
            Some("insufficient_pool_depth")
        );
        assert!(output.rows[0].quote_rejection.is_none());
    }

    #[test]
    fn fixed_entry_preserves_half_cent_fee_order_and_rejects_overflow() {
        let mut input = fixture();
        input["rows"][0]["quote"]["liquidity_usd"] = json!(1_000_000.0);
        input["rows"][0]["quote"]["trade_fee_bps"] = json!(2.5);
        assert_eq!(response(&input).rows[0].entry.unwrap().fee_usd, 0.22);
        input["rows"][0]["quote"]["price_usd"] = json!(f64::MAX);
        let output = response(&input);
        assert_eq!(
            output.rows[0].control_rejection,
            Some("nonfinite_cost_calculation")
        );
        assert!(output.rows[0].entry.is_none());
    }

    #[test]
    fn bounded_framing_recovers_after_oversized_and_invalid_requests() {
        let valid = serde_json::to_vec(&fixture()).unwrap();
        let mut input = vec![b'x'; MAX_LINE_BYTES + 1];
        input.extend_from_slice(b"\n{\n");
        input.extend_from_slice(&valid);
        input.push(b'\n');
        input.extend_from_slice(&valid);
        let mut output = Vec::new();
        run(
            &mut BufReader::with_capacity(31, input.as_slice()),
            &mut output,
        )
        .unwrap();
        let lines: Vec<Value> = output
            .split(|byte| *byte == b'\n')
            .filter(|line| !line.is_empty())
            .map(|line| serde_json::from_slice(line).unwrap())
            .collect();
        assert_eq!(lines.len(), 4);
        assert_eq!(lines[0]["error"], "request_too_large");
        assert_eq!(lines[1]["error"], "invalid_json_request");
        assert_eq!(lines[2], lines[3]);
        assert_eq!(lines[2]["rows"][0]["entry"]["notional_usd"], 100.0);
        assert_eq!(lines[2]["evaluated_at_epoch"], 1000.0);
    }

    #[test]
    fn request_bounds_reject_bad_clocks_and_excess_rows() {
        let mut input = fixture();
        input["received_at_epoch"] = json!(0.0);
        assert_eq!(response(&input).error, Some("invalid_received_at_epoch"));
        input = fixture();
        input["rows"] = json!(vec![input["rows"][0].clone(); MAX_ROWS]);
        let output = response(&input);
        assert_eq!(output.requested_rows, MAX_ROWS);
        assert_eq!(output.rows.len(), MAX_ROWS);
        let row = input["rows"][0].clone();
        input["rows"].as_array_mut().unwrap().push(row);
        assert_eq!(response(&input).error, Some("too_many_rows"));
        assert_eq!(
            evaluate(b"{\"received_at_epoch\":NaN}").error,
            Some("invalid_json_request")
        );
        assert_eq!(evaluate(b"").error, Some("invalid_json_request"));
    }
}
