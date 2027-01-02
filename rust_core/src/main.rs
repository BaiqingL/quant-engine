//! Hyperliquid perpetuals daemon. Restore the ledger and guard, warm the
//! CS18 market rings, then supervise account polling and the operator desk.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use web3_quant_core::engine::HftExecutionEngine;
use web3_quant_core::schema::GLOBAL_TICK_TELEMETRY;
use web3_quant_core::server::{AuthManager, DashboardServer};
use web3_quant_core::streamer::MultiChainPushStreamer;
use web3_quant_core::util::{format_utc_iso, now_epoch_seconds};

const DESK_VERSION: &str = "10.15.0";
// This complete label is part of the dashboard and persisted summary contract.
const DESK_ARCHITECTURE: &str = concat!(
    "Hyperliquid Perp CLOB Tri-Alpha ($50k Base / $100+ Canary Live · 2.5x Iso Margin · C0 30bp ",
    "DD Collar · AP-4TIER + GHM 0.30x Rollover + PS×LMSW×JKL-24h Tilt + ELPO×N91-72h 0.68x + ",
    "JKL×P80×APRM-70h 0.50x + S_V1042_ADD-72h 0.46x Ramp + V10.7.0 Z4-72h Split-Clock FLR ",
    "+ V10.8.0 150h Log-EMA Curvature Shield + V10.9.0 Dual-Orthogonal Gram-Schmidt Z24 Taper & ",
    "SC_DUAL_IGNITION Fade + V10.10.0 Post-w90 Z24 Shave, TR-Weighted 24h Wick-Supply Shield, ",
    "90m-150m Dual-Branch Progressive Stall Trim, Un-Carved SA48 Stage-1 Round-Trip Tightener & ",
    "PSN×SACC×Z24O Stage-2 Ratchet + V10.11.0 Orthogonal VR6 Entry Cushion, Slot-Elapsed ",
    "Progressive Stage-0 Failed-ORB Trim, 3-Way Orthogonal CLV Stage-1/2 Tighteners & Sleeve C ",
    "Climax Profit Lock + V10.12.0 O(1) Rollover Stage-0/2 Tighteners, Sleeve C 45m-120m ",
    "Progressive Stall Trim, Post-w11 Z4 Cushion & Orthogonal VR18/SV72 Stage-2 Profit Locks ",
    "+ V10.13.0 5-Leg Orthogonal O(1) Coupled BCA/BA Stage-0/1/2 Shave & Profit-Lock Stack [C18N ",
    "+ FB1C + KF48P + F_DISP + BRCP] + V10.14.0 4-Leg <=72h Ring-Exact O(1) Coupled BCA/CA ",
    "Stage-0/1/2 Shave & Profit-Lock Stack [FP_RET_DIV + PART18 + F_FLIP72 + VOV72] ",
    "+ V10.15.0 5-Leg <=72h Ring-Exact O(1) Coupled C/CA/BCA Entry-Taper & Multi-Tier ",
    "Shave/Profit-Lock Stack [CLV_ACC12_48 + N_TAIL18_72 + R_AC1_24_72 + N_NT_AC1_72 + ",
    "N_P_IMP12_72] + Native EIP-712 Agent-Wallet Live Execution)",
);

fn write_live_status_markdown(engine: &HftExecutionEngine, report_path: &std::path::Path) {
    let summary = engine.get_portfolio_summary();
    let trading_equity = summary
        .trading_equity_usd
        .map(|value| format!("${value:.2}"))
        .unwrap_or_else(|| "unavailable".into());
    let trading_pnl = summary
        .trading_net_pnl_usd
        .map(|value| format!("${value:+.2}"))
        .unwrap_or_else(|| "unavailable".into());
    let mut lines = vec![
        format!("# Quantum V{} — {}", summary.version, summary.architecture),
        String::new(),
        format!("- **Mode** `{}`", summary.mode),
        format!("- **Trading equity** `{trading_equity}`"),
        format!("- **Trading net PnL** `{trading_pnl}`"),
        format!(
            "- **Modeled carry accrual** `${:+.4}`",
            summary.balances.accrued_yield_usd
        ),
        format!(
            "- **Reported portfolio total including modeled sweep** `${:.2}` (reported net PnL `${:+.2}`, retained fees `${:.2}`)",
            summary.total_equity_usd, summary.net_pnl_usd, summary.total_fees_paid_usd
        ),
        String::new(),
        "## Active Strategy Pods".to_string(),
        String::new(),
    ];
    for p in &summary.strategy_pods {
        lines.push(format!(
            "- **{}** (`{}`) equity `${:.2}` (net `${:+.2}`, retained fees `${:.2}`, open `{}`)",
            p.short_name,
            p.status,
            p.current_equity_usd,
            p.net_pnl_usd,
            p.fees_paid_usd,
            p.open_positions_count
        ));
    }
    if let Some(parent) = report_path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let _ = std::fs::write(report_path, lines.join("\n") + "\n");
}

fn parse_initial_capital(value: &str) -> Result<f64, &'static str> {
    value
        .trim()
        .parse::<f64>()
        .ok()
        .filter(|v| v.is_finite() && *v >= web3_quant_core::hl_perp::HL_CANARY_MIN_CAPITAL_USD)
        .ok_or("expected a finite USD amount of at least 100")
}

fn main() {
    let state_path = std::env::var("STATE_PATH")
        .map(PathBuf::from)
        .unwrap_or_else(|_| {
            PathBuf::from(web3_quant_core::io_uring_writer::DEFAULT_DISK_STATE_PATH)
        });
    let frontend_dir = std::env::var("FRONTEND_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("frontend"));
    let host = std::env::var("DASHBOARD_HOST").unwrap_or_else(|_| "127.0.0.1".to_string());
    let port = std::env::var("DASHBOARD_PORT").unwrap_or_else(|_| "8080".to_string());
    let bind_addr = format!("{host}:{port}");
    // Do not start a second writer or submit exchange actions if the operator
    // port is unavailable. Serve this same listener after initialization.
    let listener = std::net::TcpListener::bind(&bind_addr).expect("cannot bind dashboard");
    if std::env::var_os("HL_AGENT_FILE").is_some()
        && std::env::var("EXECUTION_MODE")
            .is_ok_and(|mode| mode.trim().eq_ignore_ascii_case("LIVE"))
    {
        assert!(
            AuthManager::default().configured(),
            "missing authenticated operator access"
        );
    }

    let initial_capital = match std::env::var("INITIAL_CAPITAL_USD") {
        Ok(value) => parse_initial_capital(&value).expect("invalid INITIAL_CAPITAL_USD"),
        Err(std::env::VarError::NotPresent) => 50_000.0,
        Err(_) => panic!("invalid INITIAL_CAPITAL_USD encoding"),
    };
    let engine = Arc::new(HftExecutionEngine::new_for_daemon(
        &state_path,
        initial_capital,
        DESK_VERSION,
        DESK_ARCHITECTURE,
    ));
    // Retire negative-expectancy 132 bps Solana CPMM memecoin taker entries; run the
    // Hyperliquid perpetual CLOB strategy (sleeves A, B and C).
    engine.set_solana_cpmm_entries_enabled(false);
    // Hold entries through the initial history pass for listed markets
    // and watermark seeding. Open positions can be evaluated immediately.
    engine.hl_perp.set_warmup_ready(false);
    if engine.hl_live.is_live_active() {
        if let Ok(cnt) = engine.hl_live.refresh_asset_universe() {
            println!("[HlLiveExecutor] Loaded {cnt} Hyperliquid perp assets in LIVE mode");
        }
        if let Ok(snap) = engine.hl_live.sync_clearinghouse_state(now_epoch_seconds()) {
            println!(
                "[HlLiveExecutor] Live clearinghouse synced: accountValue=${:.2}, withdrawable=${:.2}, openPos={}",
                snap.account_value_usd,
                snap.withdrawable_usd,
                snap.positions.len()
            );
        }
    }
    let streamer = Arc::new(MultiChainPushStreamer::new(Arc::clone(&engine)));
    let _stream_handles = streamer.start_background_threads();

    // Background 15-second live status report and yield accrual heartbeat
    let engine_hb = Arc::clone(&engine);
    std::thread::Builder::new()
        .name("q5-supervisor-heartbeat".to_string())
        .spawn(move || {
            let report_path = PathBuf::from("reports/latest_discovery_report.md");
            loop {
                let now = now_epoch_seconds();
                if engine_hb.hl_live.is_live_active() {
                    let _ = engine_hb.hl_live.sync_clearinghouse_state(now);
                }
                let now = now_epoch_seconds();
                let outcome = engine_hb.sync_portfolio_on_tick(now);
                write_live_status_markdown(&engine_hb, &report_path);
                let summary = engine_hb.get_portfolio_summary();
                let (cands_cnt, tape_cnt, top_diag) = {
                    let listed = engine_hb.hl_perp.feed_markets().unwrap_or_default();
                    let books = engine_hb.hl_perp.books.read().unwrap();
                    let bars5 = engine_hb.hl_perp.bars_5m.read().unwrap();
                    let fresh_books = listed.iter().filter_map(|&c| books.get(c))
                        .filter(|b| b.is_fresh_at(now)).count();
                    let warmed_5m = listed.iter().filter_map(|&c| bars5.get(c))
                        .filter(|dq| dq.len() >= 292).count();
                    let btc_str = books
                        .get("BTC")
                        .map(|b| format!("BTC=${:.1}({:.2}bp)", b.mid_px, b.spread_bps))
                        .unwrap_or_else(|| "BTC=warming".into());
                    let sol_str = books
                        .get("SOL")
                        .map(|b| format!("SOL=${:.3}({:.2}bp)", b.mid_px, b.spread_bps))
                        .unwrap_or_else(|| "SOL=warming".into());
                    let diag = format!(
                        "HL[{btc_str},{sol_str},warm5m={warmed_5m}/{}]",
                        listed.len()
                    );
                    (listed.len(), fresh_books, diag)
                };
                println!(
                    "[{}] Equity=${:.2} (Net=${:+.2} | uPnL=${:+.2} | rPnL=${:+.2} | Fees=-${:.2}) | HftPos={} | Cands={}/{} | Top={} | RustTick={}ns | Flush={}ns",
                    format_utc_iso(now),
                    summary.total_equity_usd,
                    summary.net_pnl_usd,
                    summary.unrealized_hft_pnl_usd,
                    summary.balances.realized_pnl_usd,
                    summary.total_fees_paid_usd,
                    summary.open_hft_positions_count,
                    tape_cnt,
                    cands_cnt,
                    top_diag,
                    outcome.tick_processing_ns.max(GLOBAL_TICK_TELEMETRY.last_tick_processing_ns()),
                    outcome.flush_ns.max(GLOBAL_TICK_TELEMETRY.io_uring_flush_ns()),
                );
                std::thread::sleep(Duration::from_secs(15));
            }
        })
        .expect("spawn q5-supervisor-heartbeat");

    let server = Arc::new(DashboardServer::new(Arc::clone(&engine), frontend_dir));
    println!("[RustHftDaemon] Listening on http://{bind_addr}");
    if let Err(err) = server.serve_listener(listener) {
        eprintln!("[RustHftDaemon] Server exited: {err}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn invalid_capital_never_falls_back_to_a_larger_account() {
        for value in ["", "0", "99.99", "-100", "NaN", "inf", "500 USDC"] {
            assert!(parse_initial_capital(value).is_err());
        }
        assert_eq!(parse_initial_capital(" 100 "), Ok(100.0));
        assert_eq!(parse_initial_capital("50000"), Ok(50_000.0));
    }

    #[test]
    fn live_status_report_labels_trading_and_modeled_performance() {
        let directory =
            std::env::temp_dir().join(format!("q5-trading-report-{}", std::process::id()));
        std::fs::create_dir_all(&directory).unwrap();
        let engine = HftExecutionEngine::new_with_mirror(
            directory.join("state.json"),
            directory.join("mirror.json"),
        );
        {
            let mut state = engine.state.write().unwrap();
            state.balances.hft_cash_usd = 9850.0;
            state.balances.profit_reserve_usd = 50.0;
            state.balances.realized_pnl_usd = -100.0;
            state.balances.sweep_cash_usd = 150.0;
            state.balances.accrued_yield_usd = 5.0;
        }
        let before = engine.state.read().unwrap().clone();
        let path = directory.join("reports/latest_discovery_report.md");
        write_live_status_markdown(&engine, &path);
        let report = std::fs::read_to_string(&path).unwrap();
        assert!(report.contains("**Mode** `PAPER`"));
        assert!(report.contains("**Trading equity** `$9900.00`"));
        assert!(report.contains("**Trading net PnL** `$-100.00`"));
        assert!(report.contains("**Modeled carry accrual** `$+5.0000`"));
        assert!(report.contains("including modeled sweep** `$10050.00`"));
        assert!(report.contains("Cash Sweep & Reserve** (`MODELED_ONLY`)"));
        assert_eq!(*engine.state.read().unwrap(), before);
        std::fs::remove_dir_all(directory).unwrap();
    }
}
