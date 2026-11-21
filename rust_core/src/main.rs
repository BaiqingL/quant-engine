//! Pure-Rust Daemon Entrypoint (`main.rs`):
//!   - Initializes `HftExecutionEngine` (`data/portfolio_state.json`, `/dev/shm/q5_portfolio_state.json`,
//!     `data/equity_history.json`).
//!   - Starts `MultiChainPushStreamer` (Hyperliquid `SOL` `l2Book` WS + Helius Frankfurt Solana WS +
//!     background 15-second pool discovery & security pre-caching).
//!   - Runs multi-threaded HTTP/1.1 + RFC 6455 WebSocket push server (`127.0.0.1:8080`).

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use web3_quant_core::engine::HftExecutionEngine;
use web3_quant_core::schema::GLOBAL_TICK_TELEMETRY;
use web3_quant_core::server::DashboardServer;
use web3_quant_core::streamer::MultiChainPushStreamer;
use web3_quant_core::util::{format_utc_iso, now_epoch_seconds};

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

    let engine = Arc::new(HftExecutionEngine::new(&state_path));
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
                let outcome = engine_hb.sync_portfolio_on_tick(now);
                write_live_status_markdown(&engine_hb, &report_path);
                let summary = engine_hb.get_portfolio_summary();
                let (cands_cnt, tape_cnt, top_diag) = {
                    let cands = engine_hb.candidates.read().unwrap();
                    let tape = engine_hb.live_tape.read().unwrap();
                    let mut best_str = "none".to_string();
                    let mut best_key = (0u8, 0u8, f64::NEG_INFINITY);
                    for c in cands.iter() {
                        if let Some(obs) = tape.get(&c.token_address) {
                            let Some(momentum) = obs.observed_momentum_10s() else {
                                continue;
                            };
                            if obs.liquidity_usd < 120_000.0 {
                                continue;
                            }
                            let fee_ok = obs.execution_liquidity_supported
                                && obs.trade_fee_bps.is_some_and(|f| {
                                    f <= web3_quant_core::config::MAX_ENTRY_POOL_FEE_BPS
                                });
                            let vbounce_near = fee_ok
                                && obs.liquidity_usd
                                    >= web3_quant_core::config::VBOUNCE_MIN_LIQUIDITY_USD
                                && obs
                                    .whale_flow
                                    .is_some_and(|wf| wf.drawdown_5m_pct <= -4.0);
                            let cand_key =
                                (u8::from(fee_ok), u8::from(vbounce_near), momentum.return_pct);
                            if cand_key > best_key {
                                best_key = cand_key;
                                let whale_tag = obs
                                    .whale_flow
                                    .map(|wf| {
                                        format!(
                                            ",dd5m={:+.1}%,whale=${:+.0}/{}b",
                                            wf.drawdown_5m_pct,
                                            wf.whale_net_flow_60s_usd,
                                            wf.whale_buys_60s
                                        )
                                    })
                                    .unwrap_or_default();
                                best_str = format!(
                                    "{}(10s={:+.2}%/{:.2}s,flow={},h1={:+.2}%,bs={:.2}x,b5={:.0},liq=${:.0}k,fee={}bps{},age={:.1}s,dSlot={},source={},slot={})",
                                    c.symbol,
                                    momentum.return_pct,
                                    momentum.actual_span_seconds,
                                    obs.entry_flow_confirmed,
                                    obs.h1_chg_pct,
                                    obs.m5_bs_ratio,
                                    obs.m5_buys,
                                    obs.liquidity_usd / 1000.0,
                                    obs.trade_fee_bps.map(|f| format!("{f:.0}")).unwrap_or_else(|| "-".into()),
                                    whale_tag,
                                    now - obs.updated_at_epoch,
                                    obs.cabal_slots_delta,
                                    obs.source,
                                    obs.slot,
                                );
                            }
                        }
                    }
                    (cands.len(), tape.len(), best_str)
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
    if let Err(err) = server.bind_and_serve(&bind_addr) {
        eprintln!("[RustHftDaemon] Server exited: {err}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
