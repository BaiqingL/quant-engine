"""
Grafana Dashboard Provisioner for Web3 Quant Dual-Engine Trading System.
Provisions:
  1. Master Duality Dashboard (`uid: quantum-v5-master`)
  2. Perps Engine ($6,000) Dashboard (`uid: quantum-pod-2-p7`)
  3. Spot Engine ($4,000) Dashboard (`uid: quantum-pod-3-s7`)
  4. Cash Sweep & Infrastructure Dashboard (`uid: quantum-pod-5-y2`)
And removes obsolete Vault/Polymarket dashboards (`quantum-pod-1-v4`, `quantum-pod-4-pm2`).
"""

import base64
import json
import os
import urllib.request
from typing import Any, Dict, List

GRAFANA_BASE = os.getenv("GRAFANA_BASE_URL", "http://127.0.0.1:3000")
_GF_USER = os.getenv("GRAFANA_USER", "seed")
_GF_PASS = os.getenv("GRAFANA_PASSWORD", "")
GRAFANA_AUTH = "Basic " + base64.b64encode(f"{_GF_USER}:{_GF_PASS}".encode("utf-8")).decode("ascii")
DS_UID = "prometheus-quantum-v5"

TOP_NAV_LINKS = [
    {
        "title": "Web3 Quant Dashboards",
        "type": "dashboards",
        "tags": ["web3-quant"],
        "asDropdown": False,
        "icon": "apps",
        "includeVars": True,
        "keepTime": True,
        "targetBlank": False,
    },
    {
        "title": "Duality Web UI (/sleeves)",
        "type": "link",
        "url": "https://algo.baiqinglyu.engineer/sleeves",
        "icon": "external link",
        "targetBlank": True,
    },
    {
        "title": "Candlestick Terminal",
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
            "tags": ["web3-quant", "defi"],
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


def provision_all_dashboards() -> List[Dict[str, Any]]:
    # Remove obsolete pruned dashboards
    for old_uid in ("quantum-pod-1-v4",):
        try:
            gf_request("DELETE", f"/api/dashboards/uid/{old_uid}")
        except Exception:
            pass

    results = []

    # 1. MASTER DUALITY DASHBOARD (`quantum-v5-master`)
    master_panels = [
        row_header(100, "PORTFOLIO OVERVIEW & DUAL-ENGINE HEAD-TO-HEAD", 0),
        spark_stat_panel(1, "Total Portfolio Equity ($)", "q5_portfolio_total_equity_usd", "currencyUSD", 0, 1, 4, 4, [{"color": "red", "value": None}, {"color": "green", "value": 15000}]),
        spark_stat_panel(2, "Net Portfolio PnL ($)", "q5_portfolio_net_pnl_usd", "currencyUSD", 4, 1, 4, 4),
        spark_stat_panel(3, "Net Alpha vs. $10k BTC ($)", "q5_portfolio_net_alpha_vs_btc_usd", "currencyUSD", 8, 1, 4, 4),
        spark_stat_panel(4, "Total Fees Paid ($)", "q5_portfolio_total_fees_paid_usd", "currencyUSD", 12, 1, 4, 4, [{"color": "blue", "value": None}, {"color": "orange", "value": 1}]),
        spark_stat_panel(5, "Combined Open uPnL ($)", "q5_combined_unrealized_pnl_usd", "currencyUSD", 16, 1, 4, 4),
        spark_stat_panel(6, "WS Push Rate (Ticks/s)", "q5_ws_events_per_second", "ops", 20, 1, 4, 4, [{"color": "yellow", "value": None}, {"color": "green", "value": 2}]),

        timeseries_panel(7, "1. Portfolio Equity ($) vs. Hold $10,000 BTC Benchmark", [
            {"expr": "q5_portfolio_total_equity_usd", "legend": "Portfolio Equity ($)"},
            {"expr": "q5_benchmark_btc_hold_equity_usd", "legend": "Hold $10k BTC Benchmark ($)"},
        ], "currencyUSD", 0, 5, 8, 8, 20),
        timeseries_panel(8, "2. Perps ($5k) vs. Spot Swing ($2.5k) vs. Solana HFT ($2.5k) — Net PnL ($)", [
            {"expr": 'q5_strategy_pod_net_pnl_usd{pod_id=~"PERP_ENGINE|SPOT_ENGINE|HFT_ENGINE|CASH_SWEEP_OVERLAY"}', "legend": "Net PnL: {{strategy}}"},
            {"expr": '-q5_strategy_pod_fees_paid_usd{pod_id=~"PERP_ENGINE|SPOT_ENGINE|HFT_ENGINE"}', "legend": "Fees Paid: {{strategy}}"},
        ], "currencyUSD", 8, 5, 8, 8, 16),
        timeseries_panel(9, "3. Engine Return (%) & Win Rate (%)", [
            {"expr": 'q5_strategy_pod_roi_pct{pod_id=~"PERP_ENGINE|SPOT_ENGINE|HFT_ENGINE"}', "legend": "ROI%: {{strategy}}"},
            {"expr": 'q5_strategy_pod_win_rate_pct{pod_id=~"PERP_ENGINE|SPOT_ENGINE|HFT_ENGINE"}', "legend": "WinRate%: {{strategy}}"},
        ], "percent", 16, 5, 8, 8, 12),

        # PERPS ENGINE ROW ($6,000)
        row_header(101, "PERPS ENGINE ($6,000 ALLOCATION — DOWNSWING & MACRO TREND)", 13),
        timeseries_panel(10, "Perps Engine — Individual Coin Unrealized PnL ($)", [
            {"expr": "q5_perp_position_upnl_usd", "legend": "{{coin}} ({{side}})"},
        ], "currencyUSD", 0, 14, 8, 8, 14),
        timeseries_panel(11, "Perps Engine — Individual Coin Margin ROI (%)", [
            {"expr": "q5_perp_position_roi_pct", "legend": "{{coin}} ({{side}})"},
        ], "percent", 8, 14, 8, 8, 14),
        timeseries_panel(12, "Perps Engine — Position Notional Exposure ($)", [
            {"expr": "q5_perp_position_notional_usd", "legend": "{{coin}} ({{side}})"},
        ], "currencyUSD", 16, 14, 8, 8, 12),

        # SPOT ENGINE ROW ($4,000)
        row_header(102, "SPOT ENGINE ($4,000 ALLOCATION — UPSWING DEX BREAKOUTS)", 22),
        timeseries_panel(13, "Spot Engine — Token Gain (%) & Peak Gain (%)", [
            {"expr": "q5_spot_position_gain_pct", "legend": "Live Gain%: {{symbol}} ({{chain}})"},
            {"expr": "q5_spot_position_peak_gain_pct", "legend": "Peak Gain%: {{symbol}}"},
        ], "percent", 0, 23, 8, 8, 16),
        timeseries_panel(14, "Spot Engine — Position Unrealized PnL ($)", [
            {"expr": "q5_spot_position_upnl_usd", "legend": "{{symbol}} uPnL ($)"},
        ], "currencyUSD", 8, 23, 8, 8, 16),
        timeseries_panel(15, "Spot Engine — Hold Hours vs. Time-Stop", [
            {"expr": "q5_spot_position_hold_hours", "legend": "Hold Hours: {{symbol}}"},
        ], "h", 16, 23, 8, 8, 14),

        # CASH SWEEP & INFRASTRUCTURE ROW
        row_header(103, "CASH SWEEP OVERLAY & LOW-LATENCY INFRASTRUCTURE", 31),
        timeseries_panel(16, "Idle Cash Swept by Protocol (Kamino USDC, JitoSOL, HL Carry)", [
            {"expr": "q5_idle_cash_swept_usd", "legend": "{{protocol}}"},
        ], "currencyUSD", 0, 32, 8, 8, 18),
        timeseries_panel(17, "DeFi Endpoint Network RTT (ms — Keep-Alive + TCP_NODELAY)", [
            {"expr": "q5_http_endpoint_last_rtt_ms", "legend": "Last RTT: {{host}}"},
            {"expr": "q5_http_endpoint_ema_rtt_ms", "legend": "EMA RTT: {{host}}"},
        ], "ms", 8, 32, 8, 8, 15),
        timeseries_panel(18, "Multi-Chain WebSocket Event Rate & Server CPU Load", [
            {"expr": "q5_ws_events_per_second", "legend": "Total WS Push Rate (ticks/s)"},
            {"expr": "q5_server_cpu_load1", "legend": "Server 1m CPU Load"},
        ], "short", 16, 32, 8, 8, 15),
    ]
    r_master = publish_dashboard(
        "quantum-v5-master",
        "00 · Web3 Quant — Master Duality Dashboard",
        master_panels,
    )
    results.append({"uid": "quantum-v5-master", "url": f"https://grafana.autolycus.media{r_master.get('url')}"})

    # 2. DEDICATED ENGINE DASHBOARDS
    pod_dashboards = [
        (
            "quantum-pod-2-p7",
            "01 · Perps Engine ($5,000 — Downswing & Macro Trend)",
            [
                spark_stat_panel(1, "Perps Engine Equity ($)", 'q5_strategy_pod_equity_usd{pod_id="PERP_ENGINE"}', "currencyUSD", 0, 0, 6, 4, [{"color": "red", "value": None}, {"color": "green", "value": 5000}]),
                spark_stat_panel(2, "Perps Net PnL ($)", 'q5_strategy_pod_net_pnl_usd{pod_id="PERP_ENGINE"}', "currencyUSD", 6, 0, 6, 4),
                spark_stat_panel(3, "Perps Fees Paid ($)", 'q5_strategy_pod_fees_paid_usd{pod_id="PERP_ENGINE"}', "currencyUSD", 12, 0, 6, 4),
                spark_stat_panel(4, "Open Perp Positions", 'q5_strategy_pod_open_positions{pod_id="PERP_ENGINE"}', "short", 18, 0, 6, 4),
                timeseries_panel(5, "Perp Position Unrealized PnL ($) by Coin", [{"expr": "q5_perp_position_upnl_usd", "legend": "{{coin}} ({{side}})"}], "currencyUSD", 0, 4, 12, 9, 16),
                timeseries_panel(6, "Perp Position Margin ROI (%) by Coin", [{"expr": "q5_perp_position_roi_pct", "legend": "{{coin}} ({{side}})"}], "percent", 12, 4, 12, 9, 16),
                timeseries_panel(7, "Resting Pullback Limit Distance-to-Fill (%)", [{"expr": "q5_perp_resting_limit_dist_pct", "legend": "{{coin}} ({{side}} Limit)"}], "percent", 0, 13, 12, 8, 14),
                timeseries_panel(8, "Perp Position Notional Exposure ($)", [{"expr": "q5_perp_position_notional_usd", "legend": "{{coin}} ({{side}})"}], "currencyUSD", 12, 13, 12, 8, 16),
            ],
        ),
        (
            "quantum-pod-3-s7",
            "02 · Spot Swing Engine ($5,000 — Upswing DEX Breakouts)",
            [
                spark_stat_panel(1, "Spot Engine Equity ($)", 'q5_strategy_pod_equity_usd{pod_id="SPOT_ENGINE"}', "currencyUSD", 0, 0, 6, 4, [{"color": "red", "value": None}, {"color": "green", "value": 5000}]),
                spark_stat_panel(2, "Spot Net PnL ($)", 'q5_strategy_pod_net_pnl_usd{pod_id="SPOT_ENGINE"}', "currencyUSD", 6, 0, 6, 4),
                spark_stat_panel(3, "Spot Fees Paid ($)", 'q5_strategy_pod_fees_paid_usd{pod_id="SPOT_ENGINE"}', "currencyUSD", 12, 0, 6, 4),
                spark_stat_panel(4, "Open Spot Positions", 'q5_strategy_pod_open_positions{pod_id="SPOT_ENGINE"}', "short", 18, 0, 6, 4),
                timeseries_panel(5, "Spot Token Live Gain (%) & Peak Gain (%)", [
                    {"expr": "q5_spot_position_gain_pct", "legend": "Live Gain%: {{symbol}} ({{chain}})"},
                    {"expr": "q5_spot_position_peak_gain_pct", "legend": "Peak Gain%: {{symbol}}"},
                ], "percent", 0, 4, 12, 9, 16),
                timeseries_panel(6, "Spot Unrealized PnL ($) & Hold Hours", [
                    {"expr": "q5_spot_position_upnl_usd", "legend": "uPnL ($): {{symbol}}"},
                    {"expr": "q5_spot_position_hold_hours", "legend": "Hold Hours: {{symbol}}"},
                ], "short", 12, 4, 12, 9, 16),
            ],
        ),
        (
            "quantum-pod-4-pm2",
            "03 · Solana HFT Engine ($5,000 — Jito Frankfurt <400ms Wave Scalper)",
            [
                spark_stat_panel(1, "HFT Engine Equity ($)", 'q5_strategy_pod_equity_usd{pod_id="HFT_ENGINE"}', "currencyUSD", 0, 0, 6, 4, [{"color": "red", "value": None}, {"color": "green", "value": 5000}]),
                spark_stat_panel(2, "HFT Net PnL ($)", 'q5_strategy_pod_net_pnl_usd{pod_id="HFT_ENGINE"}', "currencyUSD", 6, 0, 6, 4),
                spark_stat_panel(3, "HFT Fees & Jito Tips ($)", 'q5_strategy_pod_fees_paid_usd{pod_id="HFT_ENGINE"}', "currencyUSD", 12, 0, 6, 4),
                spark_stat_panel(4, "Active HFT Scalps", 'q5_strategy_pod_open_positions{pod_id="HFT_ENGINE"}', "short", 18, 0, 6, 4),
                timeseries_panel(5, "HFT Engine Net PnL ($) vs. Gross PnL ($)", [
                    {"expr": 'q5_strategy_pod_net_pnl_usd{pod_id="HFT_ENGINE"}', "legend": "HFT Net PnL ($)"},
                    {"expr": 'q5_strategy_pod_gross_pnl_usd{pod_id="HFT_ENGINE"}', "legend": "HFT Gross PnL ($)"},
                ], "currencyUSD", 0, 4, 12, 9, 18),
                timeseries_panel(6, "Jito Frankfurt & Helius EU Edge Latency (ms)", [
                    {"expr": 'q5_http_endpoint_ema_rtt_ms{host=~"frankfurt.*|mainnet.helius.*|api.dexscreener.*"}', "legend": "EMA RTT: {{host}}"},
                ], "ms", 12, 4, 12, 9, 16),
            ],
        ),
        (
            "quantum-pod-5-y2",
            "04 · Cash Sweep Overlay & Infrastructure Telemetry",
            [
                spark_stat_panel(1, "Accrued Carry Yield ($)", "q5_accrued_funding_and_carry_usd", "currencyUSD", 0, 0, 6, 4),
                spark_stat_panel(2, "Annual Carry Run-Rate ($/yr)", "q5_combined_annual_carry_runrate_usd", "currencyUSD", 6, 0, 6, 4),
                spark_stat_panel(3, "WS Push Rate (Ticks/s)", "q5_ws_events_per_second", "ops", 12, 0, 6, 4),
                spark_stat_panel(4, "io_uring Flush Latency (µs)", "q5_io_uring_flush_latency_ns / 1000", "µs", 18, 0, 6, 4),
                timeseries_panel(5, "Idle Cash Swept by Protocol (Kamino USDC, JitoSOL, HL Carry)", [{"expr": "q5_idle_cash_swept_usd", "legend": "{{protocol}}"}], "currencyUSD", 0, 4, 12, 9, 22),
                timeseries_panel(6, "DeFi Endpoint Network RTT (ms)", [
                    {"expr": "q5_http_endpoint_last_rtt_ms", "legend": "Last RTT: {{host}}"},
                    {"expr": "q5_http_endpoint_ema_rtt_ms", "legend": "EMA RTT: {{host}}"},
                ], "ms", 12, 4, 12, 9, 16),
            ],
        ),
    ]

    for p_uid, p_title, p_panels in pod_dashboards:
        r = publish_dashboard(p_uid, p_title, p_panels)
        results.append({"uid": p_uid, "url": f"https://grafana.autolycus.media{r.get('url')}"})

    return results


if __name__ == "__main__":
    res = provision_all_dashboards()
    print(json.dumps(res, indent=2))
