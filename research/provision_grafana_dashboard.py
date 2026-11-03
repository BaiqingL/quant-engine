"""
Grafana Multi-Pod Provisioner for Quantum V5.2 DeFi Copy-Trading Engine.
Provisions:
  1. Master Ensemble Dashboard (`uid: quantum-v5-master`) with dedicated Pod Rows
  2. 5 Individual Strategy Policy Dashboards (`quantum-pod-1-v4` .. `quantum-pod-5-y2`)
  All linked together via a top 1-click Grafana Dashboard Navigation Bar.
"""

import base64
import json
import urllib.request
from typing import Any, Dict, List

import os
GRAFANA_BASE = os.getenv("GRAFANA_BASE_URL", "http://127.0.0.1:3000")
_GF_USER = os.getenv("GRAFANA_USER", "seed")
_GF_PASS = os.getenv("GRAFANA_PASSWORD", "")
GRAFANA_AUTH = "Basic " + base64.b64encode(f"{_GF_USER}:{_GF_PASS}".encode("utf-8")).decode("ascii")
DS_UID = "prometheus-quantum-v5"

TOP_NAV_LINKS = [
    {
        "title": "Quantum V5.2 Policy Dashboards",
        "type": "dashboards",
        "tags": ["quantum-v5-policy"],
        "asDropdown": False,
        "icon": "apps",
        "includeVars": True,
        "keepTime": True,
        "targetBlank": False,
    },
    {
        "title": "shadcn Command Center (/sleeves)",
        "type": "link",
        "url": "https://algo.baiqinglyu.engineer/sleeves",
        "icon": "external link",
        "targetBlank": True,
    },
    {
        "title": "FreqUI Candlestick Terminal",
        "type": "link",
        "url": "https://algo.baiqinglyu.engineer/",
        "icon": "chart-line",
        "targetBlank": True,
    },
]


def gf_request(method: str, path: str, body: Any = None) -> Any:
    url = f"{GRAFANA_BASE}{path}"
    headers = {
        "Authorization": GRAFANA_AUTH,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def row_header(pid: int, title: str, y: int) -> Dict[str, Any]:
    return {
        "id": pid,
        "type": "row",
        "title": title,
        "collapsed": False,
        "gridPos": {"x": 0, "y": y, "w": 24, "h": 1},
        "panels": [],
    }


def spark_stat_panel(
    pid: int,
    title: str,
    expr: str,
    unit: str,
    x: int,
    y: int,
    w: int = 4,
    h: int = 4,
    thresholds: List[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    steps = thresholds or [
        {"color": "red", "value": None},
        {"color": "green", "value": 0},
    ]
    return {
        "id": pid,
        "type": "stat",
        "title": title,
        "datasource": {"type": "prometheus", "uid": DS_UID},
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": [{"refId": "A", "expr": expr, "instant": False, "range": True}],
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "decimals": 2 if "currency" in unit or "percent" in unit else None,
                "thresholds": {"mode": "absolute", "steps": steps},
            },
            "overrides": [],
        },
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "orientation": "auto",
            "textMode": "value_and_name",
            "colorMode": "value",
            "graphMode": "area",
            "justifyMode": "auto",
        },
    }


def timeseries_panel(
    pid: int,
    title: str,
    targets: List[Dict[str, str]],
    unit: str,
    x: int,
    y: int,
    w: int = 12,
    h: int = 8,
    fill_opacity: int = 16,
) -> Dict[str, Any]:
    t_list = [
        {"refId": chr(65 + idx), "expr": t["expr"], "legendFormat": t.get("legend", ""), "range": True}
        for idx, t in enumerate(targets)
    ]
    return {
        "id": pid,
        "type": "timeseries",
        "title": title,
        "datasource": {"type": "prometheus", "uid": DS_UID},
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": t_list,
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "custom": {
                    "drawStyle": "line",
                    "lineInterpolation": "smooth",
                    "lineWidth": 2,
                    "fillOpacity": fill_opacity,
                    "gradientMode": "opacity",
                    "showPoints": "auto",
                    "pointSize": 4,
                },
            },
            "overrides": [],
        },
        "options": {
            "legend": {
                "displayMode": "table",
                "placement": "bottom",
                "showLegend": True,
                "calcs": ["lastNotNull", "min", "max", "delta"],
            },
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    }


def publish_dashboard(uid: str, title: str, panels: List[Dict[str, Any]]) -> Dict[str, Any]:
    payload = {
        "dashboard": {
            "id": None,
            "uid": uid,
            "title": title,
            "tags": ["quantum-v5-policy", "defi", "rust"],
            "links": TOP_NAV_LINKS,
            "timezone": "browser",
            "schemaVersion": 39,
            "refresh": "5s",
            "time": {"from": "now-30m", "to": "now"},
            "panels": panels,
        },
        "overwrite": True,
    }
    return gf_request("POST", "/api/dashboards/db", payload)


def provision_all_policy_dashboards() -> List[Dict[str, Any]]:
    results = []

    # =========================================================================
    # 1. MASTER MULTI-POD DASHBOARD (`quantum-v5-master`)
    # =========================================================================
    master_panels = [
        row_header(100, "MASTER ENSEMBLE OVERVIEW & 5-POD HEAD-TO-HEAD RACE", 0),
        spark_stat_panel(1, "Total Portfolio Equity ($)", "q5_portfolio_total_equity_usd", "currencyUSD", 0, 1, 4, 4, [{"color": "red", "value": None}, {"color": "green", "value": 10000}]),
        spark_stat_panel(2, "Net Portfolio PnL ($)", "q5_portfolio_net_pnl_usd", "currencyUSD", 4, 1, 4, 4),
        spark_stat_panel(3, "Net Alpha vs. $10k BTC ($)", "q5_portfolio_net_alpha_vs_btc_usd", "currencyUSD", 8, 1, 4, 4),
        spark_stat_panel(4, "Total Trades & Executions", "q5_trades_executed_total", "short", 12, 1, 4, 4, [{"color": "blue", "value": None}, {"color": "green", "value": 1}]),
        spark_stat_panel(5, "Combined Open uPnL ($)", "q5_combined_unrealized_pnl_usd", "currencyUSD", 16, 1, 4, 4),
        spark_stat_panel(6, "WS Push Rate (Ticks/s)", "q5_ws_events_per_second", "ops", 20, 1, 4, 4, [{"color": "yellow", "value": None}, {"color": "green", "value": 2}]),

        timeseries_panel(7, "1. Master Equity ($) vs. Hold $10,000 BTC Benchmark", [
            {"expr": "q5_portfolio_total_equity_usd", "legend": "Quantum V5.2 Total Equity ($)"},
            {"expr": "q5_benchmark_btc_hold_equity_usd", "legend": "Hold $10k BTC Benchmark ($)"},
        ], "currencyUSD", 0, 5, 8, 8, 20),
        timeseries_panel(8, "2. 5 Isolated Strategy Pods — Net PnL ($) & Fees Paid ($) Head-to-Head Race", [
            {"expr": "q5_strategy_pod_net_pnl_usd", "legend": "Net PnL: {{strategy}}"},
            {"expr": "-q5_strategy_pod_fees_paid_usd", "legend": "Fees Paid: {{strategy}}"},
            {"expr": "q5_portfolio_net_alpha_vs_btc_usd", "legend": "Total Net Alpha vs. BTC ($)"},
        ], "currencyUSD", 8, 5, 8, 8, 16),
        timeseries_panel(9, "3. 5 Isolated Strategy Pods — Return (%) & Win Rate (%) by Policy", [
            {"expr": "q5_strategy_pod_roi_pct", "legend": "ROI%: {{strategy}}"},
            {"expr": "q5_strategy_pod_win_rate_pct", "legend": "WinRate%: {{strategy}}"},
        ], "percent", 16, 5, 8, 8, 12),

        # POD 2 ROW: STRATEGY P7 PERP WHALE & 6 SHADOW VAULTS ($4,000)
        row_header(101, "POD 2 · STRATEGY P7 — HYPERLIQUID PERP WHALE & 6 SHADOW VAULTS ($4,000 ALLOCATION, 0% VAULT FEE)", 13),
        timeseries_panel(10, "Pod 2 (P7 Perps) — Individual Coin Unrealized PnL ($) Trajectories", [
            {"expr": "q5_perp_position_upnl_usd", "legend": "{{coin}} ({{side}})"},
        ], "currencyUSD", 0, 14, 8, 8, 14),
        timeseries_panel(11, "Pod 2 (P7 Perps) — Individual Coin Margin ROI (%) Trajectories", [
            {"expr": "q5_perp_position_roi_pct", "legend": "{{coin}} ({{side}})"},
        ], "percent", 8, 14, 8, 8, 14),
        timeseries_panel(12, "Pod 2 (P7 Perps) — Resting Pullback Limit Distance-to-Fill (%)", [
            {"expr": "q5_perp_resting_limit_dist_pct", "legend": "{{coin}} ({{side}} Limit)"},
        ], "percent", 16, 14, 8, 8, 12),

        # POD 3 ROW: STRATEGY S7 SOLANA & BASE CABAL SNIPER ($2,500)
        row_header(102, "POD 3 · STRATEGY S7 — SOLANA & BASE CABAL SPOT SNIPER ($2,500 ALLOCATION)", 22),
        timeseries_panel(13, "Pod 3 (S7 Cabal Spot) — Token Gain (%) & Peak Gain (%) Trajectories", [
            {"expr": "q5_spot_position_gain_pct", "legend": "Live Gain%: {{symbol}} ({{chain}})"},
            {"expr": "q5_spot_position_peak_gain_pct", "legend": "Peak Gain%: {{symbol}}"},
        ], "percent", 0, 23, 8, 8, 16),
        timeseries_panel(14, "Pod 3 (S7 Cabal Spot) — Position Unrealized PnL ($)", [
            {"expr": "q5_spot_position_upnl_usd", "legend": "{{symbol}} uPnL ($)"},
        ], "currencyUSD", 8, 23, 8, 8, 16),
        timeseries_panel(15, "Pod 3 (S7 Cabal Spot) — Hold Hours vs. 3.5h Time-Stop & Pool Liquidity ($)", [
            {"expr": "q5_spot_position_hold_hours", "legend": "Hold Hours: {{symbol}}"},
        ], "h", 16, 23, 8, 8, 14),

        # PODS 1, 4 & 5 ROW: VAULTS (V4), POLYMARKET OFI (PM2) & BASIS CARRY (Y2)
        row_header(103, "PODS 1, 4 & 5 · STRATEGY V4 (HL VAULTS), STRATEGY PM2 (POLYMARKET OFI) & STRATEGY Y2 (72H BASIS CARRY)", 31),
        timeseries_panel(16, "Pod 1 (V4 Open HL Vaults) — Live APR (%) & Open uPnL (% of TVL)", [
            {"expr": "q5_vault_live_apr_pct", "legend": "APR%: {{vault}}"},
            {"expr": "q5_vault_open_upnl_pct_tvl", "legend": "uPnL/TVL%: {{vault}}"},
        ], "percent", 0, 32, 8, 8, 16),
        timeseries_panel(17, "Pod 4 (PM2 Polymarket 15c–85c OFI) — Contract Price (c) & OFI Ratio", [
            {"expr": "q5_poly_position_price_cents", "legend": "Price (c): {{outcome}} ({{market}})"},
        ], "short", 8, 32, 8, 8, 14),
        timeseries_panel(18, "Pod 5 (Y2 Basis Carry & Idle Sweep) — Captured Funding APR (%) & Swept Cash ($)", [
            {"expr": "q5_funding_leg_apr_pct", "legend": "Funding APR%: {{coin}} ({{side}})"},
            {"expr": "q5_accrued_funding_and_carry_usd * 100", "legend": "Accrued Carry (Cents)"},
        ], "percent", 16, 32, 8, 8, 16),

        # INFRASTRUCTURE & LATENCY ROW
        row_header(104, "LOW-LATENCY INFRASTRUCTURE — WEBSOCKETS, HTTP KEEP-ALIVE, RUST FFI & LINUX IO_URING", 40),
        timeseries_panel(19, "Multi-Chain WebSocket Event Rate (Events/sec) & Channel Velocity", [
            {"expr": "rate(q5_ws_events_received_total[1m])", "legend": "Rate/s: {{channel}}"},
            {"expr": "q5_ws_events_per_second", "legend": "Total WS Push Rate (ticks/s)"},
        ], "ops", 0, 41, 8, 8, 20),
        timeseries_panel(20, "DeFi Endpoint Network RTT (ms — Keep-Alive + TCP_NODELAY + BBR)", [
            {"expr": "q5_http_endpoint_last_rtt_ms", "legend": "Last RTT: {{host}}"},
            {"expr": "q5_http_endpoint_ema_rtt_ms", "legend": "EMA RTT: {{host}}"},
        ], "ms", 8, 41, 8, 8, 15),
        timeseries_panel(21, "Linux io_uring Flush Latency (µs), Rust FFI (ns), & Server CPU/RAM", [
            {"expr": "q5_io_uring_flush_latency_ns / 1000", "legend": "io_uring + /dev/shm Flush (µs)"},
            {"expr": "q5_server_cpu_load1", "legend": "CPX22 1m CPU Load"},
            {"expr": "(1 - (node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)) * 100", "legend": "RAM Used (%)"},
        ], "short", 16, 41, 8, 8, 15),
    ]
    r_master = publish_dashboard(
        "quantum-v5-master",
        "00 · Quantum V5.2 Master Portfolio & 5-Pod Ensemble",
        master_panels,
    )
    results.append({"uid": "quantum-v5-master", "url": f"https://grafana.autolycus.media{r_master.get('url')}"})

    # =========================================================================
    # 2. DEDICATED INDIVIDUAL STRATEGY POD DASHBOARDS (`Pod 1` .. `Pod 5`)
    # =========================================================================
    pod_dashboards = [
        (
            "quantum-pod-1-v4",
            "Pod 1 · Strategy V4 — 100%-Maker Grid Vaults ($2,000)",
            [
                spark_stat_panel(1, "Pod 1 Equity ($)", 'q5_strategy_pod_equity_usd{pod_id="STRAT_1_V4_CALMAR_VAULTS"}', "currencyUSD", 0, 0, 6, 4, [{"color": "blue", "value": None}, {"color": "green", "value": 2000}]),
                spark_stat_panel(2, "Pod 1 Net PnL ($)", 'q5_strategy_pod_net_pnl_usd{pod_id="STRAT_1_V4_CALMAR_VAULTS"}', "currencyUSD", 6, 0, 6, 4),
                spark_stat_panel(3, "10% Vault Fees Paid ($)", 'q5_strategy_pod_fees_paid_usd{pod_id="STRAT_1_V4_CALMAR_VAULTS"}', "currencyUSD", 12, 0, 6, 4),
                spark_stat_panel(4, "Active Maker Grid Vaults", 'q5_strategy_pod_open_positions{pod_id="STRAT_1_V4_CALMAR_VAULTS"}', "short", 18, 0, 6, 4),
                timeseries_panel(5, "Vault Live APR (%) Trajectories", [{"expr": "q5_vault_live_apr_pct", "legend": "{{vault}}"}], "percent", 0, 4, 12, 9, 18),
                timeseries_panel(6, "Vault Open Unrealized PnL (% of Vault TVL) & Leader Skin ($)", [{"expr": "q5_vault_open_upnl_pct_tvl", "legend": "uPnL/TVL%: {{vault}}"}], "percent", 12, 4, 12, 9, 18),
            ],
        ),
        (
            "quantum-pod-2-p7",
            "Pod 2 · Strategy P7 — Perp Whale & 6 Shadow Vaults ($4,000, 0% Vault Fee)",
            [
                spark_stat_panel(1, "Pod 2 Equity ($)", 'q5_strategy_pod_equity_usd{pod_id="STRAT_2_P7_PERP_ENSEMBLE"}', "currencyUSD", 0, 0, 6, 4, [{"color": "red", "value": None}, {"color": "green", "value": 4000}]),
                spark_stat_panel(2, "Pod 2 Net PnL ($)", 'q5_strategy_pod_net_pnl_usd{pod_id="STRAT_2_P7_PERP_ENSEMBLE"}', "currencyUSD", 6, 0, 6, 4),
                spark_stat_panel(3, "Pod 2 HL Perp Fees ($)", 'q5_strategy_pod_fees_paid_usd{pod_id="STRAT_2_P7_PERP_ENSEMBLE"}', "currencyUSD", 12, 0, 6, 4),
                spark_stat_panel(4, "Pod 2 Win Rate (%)", 'q5_strategy_pod_win_rate_pct{pod_id="STRAT_2_P7_PERP_ENSEMBLE"}', "percent", 18, 0, 6, 4),
                timeseries_panel(5, "Perp Position Unrealized PnL ($) by Coin", [{"expr": "q5_perp_position_upnl_usd", "legend": "{{coin}} ({{side}})"}], "currencyUSD", 0, 4, 12, 9, 16),
                timeseries_panel(6, "Perp Position Margin ROI (%) by Coin", [{"expr": "q5_perp_position_roi_pct", "legend": "{{coin}} ({{side}})"}], "percent", 12, 4, 12, 9, 16),
                timeseries_panel(7, "Resting Pullback Limit Distance-to-Fill (%)", [{"expr": "q5_perp_resting_limit_dist_pct", "legend": "{{coin}} ({{side}} Limit)"}], "percent", 0, 13, 12, 8, 14),
                timeseries_panel(8, "Perp Position Notional Exposure ($)", [{"expr": "q5_perp_position_notional_usd", "legend": "{{coin}} ({{side}})"}], "currencyUSD", 12, 13, 12, 8, 16),
            ],
        ),
        (
            "quantum-pod-3-s7",
            "Pod 3 · Strategy S7 — Solana & Base Cabal Sniper ($2,500)",
            [
                spark_stat_panel(1, "Pod 3 Equity ($)", 'q5_strategy_pod_equity_usd{pod_id="STRAT_3_S7_CABAL_SPOT"}', "currencyUSD", 0, 0, 6, 4, [{"color": "red", "value": None}, {"color": "green", "value": 2500}]),
                spark_stat_panel(2, "Pod 3 Net PnL ($)", 'q5_strategy_pod_net_pnl_usd{pod_id="STRAT_3_S7_CABAL_SPOT"}', "currencyUSD", 6, 0, 6, 4),
                spark_stat_panel(3, "Pod 3 ROI (%)", 'q5_strategy_pod_roi_pct{pod_id="STRAT_3_S7_CABAL_SPOT"}', "percent", 12, 0, 6, 4),
                spark_stat_panel(4, "Pod 3 Trades Executed", 'q5_strategy_pod_trades_total{pod_id="STRAT_3_S7_CABAL_SPOT"}', "short", 18, 0, 6, 4),
                timeseries_panel(5, "Cabal Spot Token Live Gain (%) & Peak Gain (%)", [
                    {"expr": "q5_spot_position_gain_pct", "legend": "Live Gain%: {{symbol}} ({{chain}})"},
                    {"expr": "q5_spot_position_peak_gain_pct", "legend": "Peak Gain%: {{symbol}}"},
                ], "percent", 0, 4, 12, 9, 16),
                timeseries_panel(6, "Cabal Spot Unrealized PnL ($) & Hold Hours vs. 2.5h/5h Time-Stop", [
                    {"expr": "q5_spot_position_upnl_usd", "legend": "uPnL ($): {{symbol}}"},
                    {"expr": "q5_spot_position_hold_hours", "legend": "Hold Hours: {{symbol}}"},
                ], "short", 12, 4, 12, 9, 16),
            ],
        ),
        (
            "quantum-pod-4-pm2",
            "Pod 4 · Strategy PM2 — Polymarket 15c–85c Conviction OFI ($1,500)",
            [
                spark_stat_panel(1, "Pod 4 Equity ($)", 'q5_strategy_pod_equity_usd{pod_id="STRAT_4_PM2_POLYMARKET_OFI"}', "currencyUSD", 0, 0, 6, 4, [{"color": "blue", "value": None}, {"color": "green", "value": 1500}]),
                spark_stat_panel(2, "Pod 4 Net PnL ($)", 'q5_strategy_pod_net_pnl_usd{pod_id="STRAT_4_PM2_POLYMARKET_OFI"}', "currencyUSD", 6, 0, 6, 4),
                spark_stat_panel(3, "Pod 4 Win Rate (%)", 'q5_strategy_pod_win_rate_pct{pod_id="STRAT_4_PM2_POLYMARKET_OFI"}', "percent", 12, 0, 6, 4),
                spark_stat_panel(4, "Active OFI Markets", 'q5_strategy_pod_open_positions{pod_id="STRAT_4_PM2_POLYMARKET_OFI"}', "short", 18, 0, 6, 4),
                timeseries_panel(5, "Polymarket Contract Probability (Cents, 15c–85c Zone)", [{"expr": "q5_poly_position_price_cents", "legend": "{{outcome}} — {{market}}"}], "short", 0, 4, 12, 9, 16),
                timeseries_panel(6, "Polymarket Whale Conviction Flow ($) & OFI Ratio", [{"expr": "q5_poly_position_whale_flow_usd", "legend": "Whale Flow ($): {{market}}"}], "currencyUSD", 12, 4, 12, 9, 16),
            ],
        ),
        (
            "quantum-pod-5-y2",
            "Pod 5 · Strategy Y2 — Zero-Capital Cash Sweep & 50/50 Dual-Chain Ratchet Overlay",
            [
                spark_stat_panel(1, "Overlay Net Carry ($)", 'q5_strategy_pod_net_pnl_usd{pod_id="STRAT_5_Y2_BASIS_AND_SWEEP"}', "currencyUSD", 0, 0, 6, 4, [{"color": "blue", "value": None}, {"color": "green", "value": 0}]),
                spark_stat_panel(2, "Accrued Funding & Carry ($)", "q5_accrued_funding_and_carry_usd", "currencyUSD", 6, 0, 6, 4),
                spark_stat_panel(3, "Annual Carry Run-Rate ($/yr)", "q5_combined_annual_carry_runrate_usd", "currencyUSD", 12, 0, 6, 4),
                spark_stat_panel(4, "Pod 5 Win Rate (%)", 'q5_strategy_pod_win_rate_pct{pod_id="STRAT_5_Y2_BASIS_AND_SWEEP"}', "percent", 18, 0, 6, 4),
                timeseries_panel(5, "L2-Verified High-OI Funding Leg APRs (%)", [{"expr": "q5_funding_leg_apr_pct", "legend": "{{coin}} ({{side}})"}], "percent", 0, 4, 12, 9, 18),
                timeseries_panel(6, "Idle Cash Swept by Protocol (Kamino USDC, JitoSOL, HL Spot-Perp Carry)", [{"expr": "q5_idle_cash_swept_usd", "legend": "{{protocol}}"}], "currencyUSD", 12, 4, 12, 9, 22),
            ],
        ),
    ]

    for p_uid, p_title, p_panels in pod_dashboards:
        r = publish_dashboard(p_uid, p_title, p_panels)
        results.append({"uid": p_uid, "url": f"https://grafana.autolycus.media{r.get('url')}"})

    return results


if __name__ == "__main__":
    res = provision_all_policy_dashboards()
    print(json.dumps(res, indent=2))
