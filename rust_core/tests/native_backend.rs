use std::{collections::HashMap, fs, sync::atomic::Ordering};
use web3_quant_core::{
    engine::{DiscoveredTokenCandidate, HftExecutionEngine, PoolTapeObservation},
    io_uring_writer::write_state_pair_atomic,
    schema::{CacheAlignedAtomicU64, GLOBAL_TICK_TELEMETRY},
};

#[test]
fn native_entry_exit_telemetry_and_atomic_mirror() {
    assert_eq!(std::mem::align_of::<CacheAlignedAtomicU64>(), 64);
    let root = std::env::temp_dir().join(format!("native-audit-{}", std::process::id()));
    fs::create_dir_all(&root).unwrap();
    let disk = root.join("portfolio.json");
    let mirror =
        std::path::PathBuf::from(format!("/dev/shm/native-audit-{}.json", std::process::id()));
    let mut engine = HftExecutionEngine::new_with_mirror(&disk, &mirror);
    engine.telegram = std::sync::Arc::new(web3_quant_core::engine::TelegramNotifier::disabled());
    // No external credentials/notifications are used by this test.
    let now = 1_760_000_000.0;
    let candidate = DiscoveredTokenCandidate {
        discovery_source: web3_quant_core::engine::DiscoverySource::DexScreener,
        chain: "solana".into(),
        token_address: "mint".into(),
        pool_address: "pool".into(),
        symbol: "TEST".into(),
        price_usd: 1.0,
        liquidity_usd: 220_000.0,
        price_change_5m_pct: 2.4,
        price_change_1h_pct: 5.0,
        price_change_6h_pct: None,
        buys_5m: 40,
        sells_5m: 12,
    };
    engine.update_discovery_and_security(vec![candidate], HashMap::from([("mint".into(), true)]));
    let mut observation = PoolTapeObservation {
        updated_at_epoch: now,
        momentum_10s: Some(web3_quant_core::engine::ObservedMomentum10s {
            return_pct: 2.4,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        }),
        entry_flow_confirmed: true,
        whale_flow: None,
        token_address: "mint".into(),
        pool_address: "pool".into(),
        price_usd: 1.0,
        liquidity_usd: 220_000.0,
        m5_chg_pct: 2.4,
        h1_chg_pct: 5.0,
        m5_buys: 40.0,
        m5_sells: 12.0,
        m5_bs_ratio: 3.15,
        h1_bs_ratio: 2.2,
        slot: 1,
        cabal_slots_delta: 2,
        source: "PROCESSED_POOL_OBSERVATION".into(),
        execution_liquidity_supported: true,
        trade_fee_bps: Some(web3_quant_core::config::DEX_LP_FEE_BPS),
    };
    // Warm allocator/code paths; then measure representative entry and exit decisions.
    engine.sync_portfolio_on_tick(now);
    engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
    engine.update_live_tape(HashMap::from([("mint".into(), observation.clone())]));
    let before = GLOBAL_TICK_TELEMETRY
        .total_ticks_processed
        .load(Ordering::Relaxed);
    let entry = engine.sync_portfolio_on_tick(now + 1.0);
    assert_eq!(entry.opened, ["mint"]);
    assert!(
        (1..50_000).contains(&entry.tick_processing_ns),
        "entry: {} ns",
        entry.tick_processing_ns
    );
    assert_eq!(
        GLOBAL_TICK_TELEMETRY.last_tick_processing_ns(),
        entry.tick_processing_ns
    );
    let entry_ema = GLOBAL_TICK_TELEMETRY.ema_tick_processing_ns();
    observation.price_usd = 1.10;
    engine.update_live_tape(HashMap::from([("mint".into(), observation)]));
    let exit = engine.sync_portfolio_on_tick(now + 2.0);
    eprintln!(
        "in-memory entry={} ns, exit={} ns; persistence={} ns",
        entry.tick_processing_ns, exit.tick_processing_ns, exit.flush_ns
    );
    assert_eq!(exit.closed_or_trimmed, ["mint"]);
    assert!(
        (1..50_000).contains(&exit.tick_processing_ns),
        "exit: {} ns",
        exit.tick_processing_ns
    );
    assert_eq!(
        GLOBAL_TICK_TELEMETRY.last_tick_processing_ns(),
        exit.tick_processing_ns
    );
    assert_eq!(
        GLOBAL_TICK_TELEMETRY.ema_tick_processing_ns(),
        (entry_ema * 7 + exit.tick_processing_ns * 3) / 10
    );
    assert_eq!(
        GLOBAL_TICK_TELEMETRY
            .total_ticks_processed
            .load(Ordering::Relaxed),
        before + 2
    );
    assert_eq!(GLOBAL_TICK_TELEMETRY.io_uring_flush_ns(), exit.flush_ns);
    assert!(exit.flush_ns > 0);
    assert_eq!(fs::read(&disk).unwrap(), fs::read(&mirror).unwrap());
    // Replacements of different lengths must never leave trailing data.
    for bytes in [vec![b'x'; 8192], b"{}".to_vec(), vec![]] {
        write_state_pair_atomic(&disk, &mirror, &bytes).unwrap();
        assert_eq!(fs::read(&disk).unwrap(), bytes);
        assert_eq!(fs::read(&mirror).unwrap(), bytes);
    }
    assert_eq!(
        fs::read_dir(&root)
            .unwrap()
            .filter_map(Result::ok)
            .filter(|e| e.path().extension().is_some_and(|x| x == "tmp"))
            .count(),
        0
    );
    fs::remove_dir_all(root).unwrap();
    fs::remove_file(mirror).unwrap();
}
