use std::{
    fs,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
};
use web3_quant_core::{
    discovery::TokenSecurityVerdict,
    engine::HftExecutionEngine,
    io_uring_writer::write_path_atomic,
    schema::{CrossChainSensor, PortfolioState, TradeDiagnostics, TradeEvent},
};

#[test]
fn historical_diagnostics_keep_exact_float_bits_across_state_publication_and_restarts() {
    let root = std::env::temp_dir().join(format!("float-history-{}", std::process::id()));
    fs::create_dir_all(&root).unwrap();
    let path = root.join("state.json");
    let mirror = root.join("mirror.json");
    let mut original = PortfolioState {
        created_at: Some("2026-11-10T05:53:12Z".into()),
        ..Default::default()
    };
    original.balances.hft_cash_usd = 9_985.98;
    original.balances.realized_pnl_usd = -14.02;
    // These exact observed decimals previously moved by one ULP when the
    // startup migration parsed JSON into Value before restoring PortfolioState.
    original.trade_log.push(TradeEvent {
        timestamp: "2026-11-10T06:30:26Z".into(),
        mode: "PAPER".into(),
        engine: "HFT_ENGINE".into(),
        action: "HFT_SCALP_EXIT".into(),
        token_address: Some("historic-mint".into()),
        fee_paid_usd: Some(10.85),
        realized_pnl_usd: Some(-5.63),
        diagnostics: Some(TradeDiagnostics {
            mark_px_usd: 0.009123035348815707,
            quote_age_seconds: 0.9715878963470459,
            cross_chain_sensor: Some(CrossChainSensor {
                sol_perp_l2_obi: -0.09154899866749171,
                ..Default::default()
            }),
            security_check: Some(TokenSecurityVerdict {
                chain: "solana".into(),
                token_address: "historic-mint".into(),
                is_safe: true,
                mint_authority: None,
                freeze_authority: None,
                rugcheck_normalised_score: 1,
                lp_locked_pct: 100.0,
                verdict: "PASSED_SOLANA_CONTRACT_SHIELD".into(),
                checked_at_epoch: 1794289970.7774925,
                rugcheck_provenance: None,
            }),
            ..Default::default()
        }),
        ..Default::default()
    });
    let diagnostic_bits = |state: &PortfolioState| {
        let diagnostics = state.trade_log[0].diagnostics.as_ref().unwrap();
        [
            diagnostics
                .cross_chain_sensor
                .as_ref()
                .unwrap()
                .sol_perp_l2_obi
                .to_bits(),
            diagnostics.quote_age_seconds.to_bits(),
            diagnostics
                .security_check
                .as_ref()
                .unwrap()
                .checked_at_epoch
                .to_bits(),
            diagnostics.mark_px_usd.to_bits(),
        ]
    };
    write_path_atomic(&path, &serde_json::to_vec(&original).unwrap()).unwrap();
    for restart in 0..3 {
        // The constructor exercises the actual Value migration, typed reload,
        // validation and atomic state/mirror publication used by deployment.
        let engine = HftExecutionEngine::new_with_mirror(&path, &mirror);
        let restored = engine.state.read().unwrap();
        assert_eq!(
            diagnostic_bits(&restored),
            diagnostic_bits(&original),
            "restart {restart}"
        );
        assert_eq!(restored.created_at, original.created_at);
        assert_eq!(restored.balances, original.balances);
        assert_eq!(restored.trade_log, original.trade_log);
        assert_eq!(fs::read(&path).unwrap(), fs::read(&mirror).unwrap());
    }
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn readers_only_observe_complete_replacements() {
    let root = std::env::temp_dir().join(format!("atomic-reader-{}", std::process::id()));
    fs::create_dir_all(&root).unwrap();
    let path = root.join("state.json");
    let a = vec![b'a'; 32_768];
    let b = vec![b'b'; 7];
    write_path_atomic(path.to_str().unwrap(), &a).unwrap();
    let done = Arc::new(AtomicBool::new(false));
    let reader = {
        let path = path.clone();
        let done = done.clone();
        let a = a.clone();
        let b = b.clone();
        std::thread::spawn(move || {
            while !done.load(Ordering::Acquire) {
                let bytes = fs::read(&path).unwrap();
                assert!(bytes == a || bytes == b);
            }
        })
    };
    for i in 0..50 {
        write_path_atomic(path.to_str().unwrap(), if i % 2 == 0 { &b } else { &a }).unwrap();
    }
    done.store(true, Ordering::Release);
    reader.join().unwrap();
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn startup_rejects_corrupt_or_retired_exposure_without_overwriting() {
    let path = std::env::temp_dir().join(format!("invalid-state-{}.json", std::process::id()));
    for bytes in [
        "{",
        "{}",
        r#"{"balances":{}}"#,
        r#"{"balances":{"hft_cash_usd":10,"spot_cash_usd":"bad"}}"#,
        r#"{"spot_positions":{"SOL":{}}}"#,
        r#"{"balances":"bad" , "hft_positions":42}"#,
    ] {
        fs::write(&path, bytes).unwrap();
        assert!(
            std::panic::catch_unwind(|| HftExecutionEngine::load_or_init_state(&path)).is_err()
        );
        assert_eq!(fs::read_to_string(&path).unwrap(), bytes);
    }
    fs::remove_file(path).unwrap();
}

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
#[test]
fn direct_linux_io_uring_write_or_explicit_unavailable_kernel() {
    use std::os::fd::AsRawFd;
    let path = std::env::temp_dir().join(format!("direct-uring-{}", std::process::id()));
    let file = fs::File::create(&path).unwrap();
    match web3_quant_core::io_uring_writer::linux_uring::try_uring_writev(
        file.as_raw_fd(),
        b"native-uring",
    ) {
        Ok(()) => {
            file.sync_all().unwrap();
            assert_eq!(fs::read(&path).unwrap(), b"native-uring");
            eprintln!("io_uring kernel write verified");
        }
        Err(-10) => {
            eprintln!("io_uring_setup unavailable on this host; atomic fallback tested separately");
            assert!(
                std::env::var_os("REQUIRE_IO_URING").is_none(),
                "REQUIRE_IO_URING set but kernel setup unavailable"
            );
        }
        Err(code) => panic!("io_uring failed after setup: {code}"),
    }
    fs::remove_file(path).unwrap();
}
