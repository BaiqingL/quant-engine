//! Read-only prospective observations. This is not a strategy backtest: the
//! universe is the current discovery shortlist, including blocked opportunities.

use crate::discovery::TokenSecurityVerdict;
use crate::engine::{DiscoveredTokenCandidate, HftExecutionEngine, PoolTapeObservation};
use crate::schema::{Balances, CrossChainSensor, HftPosition};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ResearchCandidate {
    pub candidate: DiscoveredTokenCandidate,
    pub quote: Option<PoolTapeObservation>,
    pub security_check: Option<TokenSecurityVerdict>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ResearchSnapshot {
    pub schema_version: u32,
    pub captured_at_epoch: f64,
    pub release_revision: String,
    pub candidate_scope: String,
    pub mode: String,
    pub latest_solana_slot: Option<u64>,
    pub sensor: CrossChainSensor,
    pub candidates: Vec<ResearchCandidate>,
    pub balances: Balances,
    pub open_positions: BTreeMap<String, HftPosition>,
    pub cooldowns: BTreeMap<String, f64>,
}

pub fn snapshot(engine: &HftExecutionEngine, revision: String) -> Result<ResearchSnapshot, String> {
    // Same acquisition order as the decision loop. Clone once while locked;
    // serialization and network I/O happen after release.
    let state = engine.state.read().expect("state lock poisoned");
    state.validate_financial_state()?;
    if state.persistence_error.is_some() {
        return Err("Portfolio persistence is pending".into());
    }
    let tape = engine.live_tape.read().expect("tape lock poisoned");
    let candidates = engine.candidates.read().expect("candidate lock poisoned");
    let security = engine
        .security_cache
        .read()
        .expect("security lock poisoned");
    Ok(ResearchSnapshot {
        schema_version: 1,
        captured_at_epoch: crate::util::now_epoch_seconds(),
        release_revision: revision,
        candidate_scope: "security-approved discovery shortlist; not the full market universe"
            .into(),
        mode: state.mode.clone(),
        latest_solana_slot: state.ws_stream_telemetry.latest_solana_slot,
        sensor: state.cross_chain_sensor.clone(),
        candidates: candidates
            .iter()
            .map(|candidate| ResearchCandidate {
                quote: tape
                    .get(&candidate.token_address)
                    .filter(|quote| quote.pool_address == candidate.pool_address)
                    .cloned(),
                security_check: security
                    .get(&candidate.token_address)
                    .and_then(|status| status.check.clone()),
                candidate: candidate.clone(),
            })
            .collect(),
        balances: state.balances.clone(),
        open_positions: state.hft_positions.clone(),
        cooldowns: state.hft_token_cooldowns.clone(),
    })
}
