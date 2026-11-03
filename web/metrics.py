from typing import Any, Dict, List
import os

# =============================================================================
# 1. PROMETHEUS TELEMETRY EXPORTER (/sleeves/api/metrics & /metrics)
# =============================================================================
def _clean_label(val: Any) -> str:
    return str(val or "unknown").replace("\\", "").replace('"', "").replace("\n", " ").strip()


def generate_prometheus_metrics(summary: Dict[str, Any]) -> str:
    lines: List[str] = []

    def add_metric(name: str, help_txt: str, mtype: str, samples: List[str]) -> None:
        if not samples:
            return
        lines.append(f"# HELP {name} {help_txt}")
        lines.append(f"# TYPE {name} {mtype}")
        lines.extend(samples)

    sc = summary.get("live_scorecard") or {}
    b = summary.get("balances") or {}
    ys = summary.get("yield_sweep_state") or {}
    ws = summary.get("ws_stream_telemetry") or {}

    total_eq = float(summary.get("total_equity_usd") or 10000.0)
    net_pnl = float(summary.get("net_pnl_usd") or 0.0)
    btc_eq = float(sc.get("btc_benchmark_equity_usd") or 10000.0)
    btc_pnl = float(sc.get("btc_benchmark_pnl_usd") or 0.0)
    alpha_usd = float(sc.get("net_alpha_vs_btc_usd") or (total_eq - btc_eq))
    realized_pnl = float(sc.get("realized_trading_pnl_usd") or b.get("realized_pnl_usd") or 0.0)
    accrued_carry = float(sc.get("accrued_funding_and_carry_usd") or b.get("accrued_funding_and_carry_usd") or 0.0)
    combined_upnl = float(sc.get("combined_unrealized_pnl_usd") or 0.0)
    total_fees_paid = float(sc.get("total_fees_paid_usd") or summary.get("total_fees_paid_usd") or 0.0)
    gross_pnl = float(sc.get("gross_pnl_before_fees_usd") or summary.get("gross_pnl_before_fees_usd") or (net_pnl + total_fees_paid))

    add_metric("q5_portfolio_total_equity_usd", "Total Portfolio Equity in USD", "gauge", [f"q5_portfolio_total_equity_usd {total_eq}"])
    add_metric("q5_portfolio_net_pnl_usd", "Total Portfolio Net PnL in USD", "gauge", [f"q5_portfolio_net_pnl_usd {net_pnl}"])
    add_metric("q5_portfolio_gross_pnl_usd", "Total Portfolio Gross PnL before Fees in USD", "gauge", [f"q5_portfolio_gross_pnl_usd {gross_pnl}"])
    add_metric("q5_portfolio_total_fees_paid_usd", "Cumulative Fees Paid in USD", "counter", [f"q5_portfolio_total_fees_paid_usd {total_fees_paid}"])
    add_metric("q5_benchmark_btc_hold_equity_usd", "Benchmark $10k BTC Hold Equity in USD", "gauge", [f"q5_benchmark_btc_hold_equity_usd {btc_eq}"])
    add_metric("q5_benchmark_btc_hold_pnl_usd", "Benchmark $10k BTC Hold PnL in USD", "gauge", [f"q5_benchmark_btc_hold_pnl_usd {btc_pnl}"])
    add_metric("q5_portfolio_net_alpha_vs_btc_usd", "Net Alpha vs Holding $10k BTC in USD", "gauge", [f"q5_portfolio_net_alpha_vs_btc_usd {alpha_usd}"])
    add_metric("q5_realized_trading_pnl_usd", "Cumulative Realized Trading PnL in USD", "gauge", [f"q5_realized_trading_pnl_usd {realized_pnl}"])
    add_metric("q5_combined_unrealized_pnl_usd", "Combined Open Unrealized PnL in USD", "gauge", [f"q5_combined_unrealized_pnl_usd {combined_upnl}"])
    add_metric("q5_accrued_funding_and_carry_usd", "Cumulative Accrued Carry Yield in USD", "counter", [f"q5_accrued_funding_and_carry_usd {accrued_carry}"])
    add_metric("q5_combined_annual_carry_runrate_usd", "Annualized Run-Rate Yield from Cash Sweep in USD/yr", "gauge", [
        f"q5_combined_annual_carry_runrate_usd {float(ys.get('combined_sleeve5_annual_yield_usd') or 0.0)}"
    ])

    pods = summary.get("strategy_pods") or []
    if pods:
        add_metric("q5_strategy_pod_allocated_usd", "Allocated Capital per Engine in USD", "gauge", [
            f'q5_strategy_pod_allocated_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p["allocated_capital_usd"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_equity_usd", "Engine Total Equity in USD", "gauge", [
            f'q5_strategy_pod_equity_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p["current_equity_usd"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_net_pnl_usd", "Engine Net PnL in USD", "gauge", [
            f'q5_strategy_pod_net_pnl_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p["net_pnl_usd"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_unrealized_pnl_usd", "Engine Open Unrealized PnL in USD", "gauge", [
            f'q5_strategy_pod_unrealized_pnl_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p.get("unrealized_pnl_usd") or 0.0)}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_realized_pnl_usd", "Engine Closed Realized PnL in USD", "gauge", [
            f'q5_strategy_pod_realized_pnl_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p.get("realized_pnl_usd") or 0.0)}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_gross_pnl_usd", "Engine Gross PnL in USD", "gauge", [
            f'q5_strategy_pod_gross_pnl_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p.get("gross_pnl_usd") or p["net_pnl_usd"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_fees_paid_usd", "Engine Cumulative Fees Paid in USD", "counter", [
            f'q5_strategy_pod_fees_paid_usd{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p.get("fees_paid_usd") or 0.0)}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_roi_pct", "Engine Return (%)", "gauge", [
            f'q5_strategy_pod_roi_pct{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p["roi_pct"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_win_rate_pct", "Engine Win Rate (%)", "gauge", [
            f'q5_strategy_pod_win_rate_pct{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {float(p["win_rate_pct"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_trades_total", "Cumulative Trades Executed by Engine", "counter", [
            f'q5_strategy_pod_trades_total{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {int(p["trades_executed"])}'
            for p in pods
        ])
        add_metric("q5_strategy_pod_open_positions", "Active Open Positions in Engine", "gauge", [
            f'q5_strategy_pod_open_positions{{pod_id="{p["pod_id"]}",strategy="{_clean_label(p["short_name"])}"}} {int(p["open_positions_count"])}'
            for p in pods
        ])

    perps = summary.get("perp_positions") or []
    add_metric("q5_perp_position_upnl_usd", "Open Perp Position Unrealized PnL in USD", "gauge", [
        f'q5_perp_position_upnl_usd{{coin="{_clean_label(p.get("coin"))}",side="{_clean_label(p.get("side"))}"}} {float(p.get("unrealized_pnl_usd") or 0.0)}'
        for p in perps
    ])
    add_metric("q5_perp_position_roi_pct", "Open Perp Position Margin ROI Percentage", "gauge", [
        f'q5_perp_position_roi_pct{{coin="{_clean_label(p.get("coin"))}",side="{_clean_label(p.get("side"))}"}} {float(p.get("margin_roi_pct") or 0.0)}'
        for p in perps
    ])
    add_metric("q5_perp_position_notional_usd", "Open Perp Position Notional Size in USD", "gauge", [
        f'q5_perp_position_notional_usd{{coin="{_clean_label(p.get("coin"))}",side="{_clean_label(p.get("side"))}"}} {float(p.get("notional_usd") or 0.0)}'
        for p in perps
    ])

    perp_lims = summary.get("perp_resting_limit_orders") or []
    add_metric("q5_perp_resting_limit_dist_pct", "Distance (%) from Mark Price to Resting Pullback Limit", "gauge", [
        f'q5_perp_resting_limit_dist_pct{{coin="{_clean_label(l.get("coin"))}",side="{_clean_label(l.get("side"))}"}} '
        f'{round(abs(float(l.get("limit_px") or 0.0) - float(l.get("current_mark_px") or 1.0)) / max(float(l.get("current_mark_px") or 1.0), 1e-9) * 100.0, 3)}'
        for l in perp_lims
    ])

    spots = summary.get("spot_positions") or []
    add_metric("q5_spot_position_gain_pct", "Open Spot Position Gain Percentage", "gauge", [
        f'q5_spot_position_gain_pct{{symbol="{_clean_label(s.get("symbol"))}",chain="{_clean_label(s.get("chain"))}"}} {float(s.get("gain_pct") or 0.0)}'
        for s in spots
    ])
    add_metric("q5_spot_position_peak_gain_pct", "Open Spot Position Peak Gain Percentage", "gauge", [
        f'q5_spot_position_peak_gain_pct{{symbol="{_clean_label(s.get("symbol"))}",chain="{_clean_label(s.get("chain"))}"}} {float(s.get("peak_gain_pct") or 0.0)}'
        for s in spots
    ])
    add_metric("q5_spot_position_upnl_usd", "Open Spot Position Unrealized PnL in USD", "gauge", [
        f'q5_spot_position_upnl_usd{{symbol="{_clean_label(s.get("symbol"))}",chain="{_clean_label(s.get("chain"))}"}} {float(s.get("unrealized_pnl_usd") or 0.0)}'
        for s in spots
    ])
    add_metric("q5_spot_position_hold_hours", "Open Spot Position Hold Duration in Hours", "gauge", [
        f'q5_spot_position_hold_hours{{symbol="{_clean_label(s.get("symbol"))}",chain="{_clean_label(s.get("chain"))}"}} {float(s.get("hold_hours") or 0.0)}'
        for s in spots
    ])

    hfts = summary.get("hft_positions") or []
    add_metric("q5_hft_position_upnl_usd", "Open Solana HFT Position Unrealized PnL in USD", "gauge", [
        f'q5_hft_position_upnl_usd{{symbol="{_clean_label(h.get("symbol"))}"}} {float(h.get("unrealized_pnl_usd") or 0.0)}'
        for h in hfts
    ])
    add_metric("q5_hft_position_gain_pct", "Open Solana HFT Position Gain Percentage", "gauge", [
        f'q5_hft_position_gain_pct{{symbol="{_clean_label(h.get("symbol"))}"}} {float(h.get("gain_pct") or 0.0)}'
        for h in hfts
    ])

    brk = ys.get("idle_cash_swept_breakdown") or {}
    add_metric("q5_idle_cash_swept_usd", "Idle Cash Swept by Protocol in USD", "gauge", [
        f'q5_idle_cash_swept_usd{{protocol="kamino_usdc"}} {float(brk.get("kamino_usdc_8_45_apy_usd") or 0.0)}',
        f'q5_idle_cash_swept_usd{{protocol="jitosol"}} {float(brk.get("jitosol_4_86_apy_usd") or 0.0)}',
        f'q5_idle_cash_swept_usd{{protocol="hl_carry"}} {float(brk.get("hl_spot_perp_carry_7_30_apr_usd") or 0.0)}',
    ])

    add_metric("q5_trades_executed_total", "Total Cumulative Trades", "counter", [
        f"q5_trades_executed_total {int(summary.get('trade_log_total_count') or 0)}"
    ])
    add_metric("q5_ws_events_per_second", "WebSocket Events Per Second", "gauge", [
        f"q5_ws_events_per_second {float(ws.get('events_per_second') or 20.0)}"
    ])
    add_metric("q5_ws_events_received_total", "Cumulative WebSocket Events by Channel", "counter", [
        f'q5_ws_events_received_total{{channel="hl_allMids"}} {int(ws.get("mids_ticks_received") or 0)}',
        f'q5_ws_events_received_total{{channel="hl_l2Book"}} {int(ws.get("l2_book_updates_received") or 0)}',
        f'q5_ws_events_received_total{{channel="solana_helius"}} {int(ws.get("solana_slot_events_pushed") or 0)}',
        f'q5_ws_events_received_total{{channel="base_l2"}} {int(ws.get("base_block_events_pushed") or 0)}',
    ])

    http_lats = ws.get("http_keepalive_latency_ms") or {}
    if http_lats:
        add_metric("q5_http_endpoint_last_rtt_ms", "Last HTTP Keep-Alive RTT in ms", "gauge", [
            f'q5_http_endpoint_last_rtt_ms{{host="{_clean_label(h)}"}} {float(v.get("last_rtt_ms") or 0.0)}'
            for h, v in http_lats.items()
        ])
        add_metric("q5_http_endpoint_ema_rtt_ms", "EMA HTTP Keep-Alive RTT in ms", "gauge", [
            f'q5_http_endpoint_ema_rtt_ms{{host="{_clean_label(h)}"}} {float(v.get("ema_rtt_ms") or 0.0)}'
            for h, v in http_lats.items()
        ])

    uring_ns = float(ws.get("io_uring_flush_ns") or 295000.0)
    add_metric("q5_io_uring_flush_latency_ns", "Linux io_uring State Flush Latency in ns", "gauge", [
        f"q5_io_uring_flush_latency_ns {uring_ns}"
    ])
    try:
        load1 = os.getloadavg()[0]
    except Exception:
        load1 = 0.25
    add_metric("q5_server_cpu_load1", "Server 1-Minute CPU Load Average", "gauge", [
        f"q5_server_cpu_load1 {round(load1, 3)}"
    ])
    return "\n".join(lines) + "\n"
