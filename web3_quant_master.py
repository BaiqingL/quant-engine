"""
Unified Master Runtime (`web3-quant.service`) for the Dual-Engine Upswing / Downswing Trading System.
Runs the entire stack inside a single managed service:
  1. In-Process HTTP Server Thread (`127.0.0.1:8080`): Serves Web UI (/sleeves),
     /api/v5/status, and Prometheus /metrics exporter.
  2. In-Process uvloop Coroutine 1: 3-Chain Sub-Second Push WebSocket Streamer
     (Hyperliquid L1 + Solana Helius + Base L2 + Telegram @defi_quant_bot command listener).
  3. In-Process uvloop Coroutine 2: Dual-Engine Discovery & Portfolio Sync Loop (every 45s).
  4. Supervised Child Subprocess: Freqtrade + FreqUI Candlestick Terminal (`127.0.0.1:8081`).
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, Optional

try:
    import uvloop
except ImportError:
    uvloop = None  # type: ignore

from config import AppConfig
from engines.copy_engine import CopyTradingEngine
from web.server import run_dashboard
from engines.discovery import AutoDiscoveryEngine
from network.ws_streamer import MultiChainPushStreamer


def write_live_status_markdown(summary: Dict[str, Any], report_path: str) -> None:
    lines = [
        f"# Quantum V{summary.get('version', '6.0')} — {summary.get('architecture', '')}",
        f"- **Total Equity:** `${summary.get('total_equity_usd', 10000.0):,.2f}` (`${summary.get('net_pnl_usd', 0.0):+,.2f}` Net PnL | `-${summary.get('total_fees_paid_usd', 0.0):,.2f}` Fees)",
        f"- **Open Perp Positions (`P8`):** `{summary.get('open_perp_positions_count', 0)}`",
        f"- **Open Spot Positions (`S8`):** `{summary.get('open_spot_positions_count', 0)}`",
        "",
        "## Active Strategy Pods",
    ]
    for p in summary.get("strategy_pods") or []:
        lines.append(
            f"- **{p['short_name']}**: Equity `${p['current_equity_usd']:,.2f}` "
            f"(Net `${p['net_pnl_usd']:+,.2f}` | Fees `-${p['fees_paid_usd']:,.2f}` | Open `{p['open_positions_count']}`)"
        )
    try:
        with open(report_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass


class Web3QuantSupervisor:
    def __init__(self, sync_interval: int = 45) -> None:
        self.sync_interval = sync_interval
        self.cfg = AppConfig()
        self.discovery_engine = AutoDiscoveryEngine(self.cfg)
        self.copy_engine = CopyTradingEngine(state_path="data/portfolio_state.json", config=self.cfg)
        self.ws_streamer = MultiChainPushStreamer(state_path="data/portfolio_state.json")
        self.freqtrade_proc: Optional[subprocess.Popen] = None
        self.stop_event = asyncio.Event()

    def start_dashboard_thread(self) -> None:
        host_addr = os.getenv("DASHBOARD_HOST", "127.0.0.1")
        port_num = int(os.getenv("DASHBOARD_PORT", "8080"))
        t = threading.Thread(
            target=run_dashboard,
            kwargs={"host": host_addr, "port": port_num},
            name="q6-dashboard-http",
            daemon=True,
        )
        t.start()

    def start_freqtrade_subprocess(self) -> None:
        ft_bin = "/opt/freqtrade-venv/bin/freqtrade"
        ft_cfg = "/opt/freqtrade/user_data/config.json"
        if not (os.path.exists(ft_bin) and os.path.exists(ft_cfg)):
            return
        cmd = [
            ft_bin,
            "trade",
            "--config", ft_cfg,
            "--strategy", "DualityPerpStrategy",
            "--strategy-path", "/opt/freqtrade/user_data/strategies",
            "--db-url", "sqlite:////opt/freqtrade/user_data/tradesv3.dryrun.sqlite",
        ]
        self.freqtrade_proc = subprocess.Popen(
            cmd,
            cwd="/opt/freqtrade",
            stdout=sys.stdout,
            stderr=sys.stderr,
        )
        print(f"[QuantumMaster] Started supervised Freqtrade + FreqUI subprocess (PID={self.freqtrade_proc.pid})")

    async def supervise_freqtrade_loop(self) -> None:
        self.start_freqtrade_subprocess()
        while not self.stop_event.is_set():
            if self.freqtrade_proc is not None and self.freqtrade_proc.poll() is not None:
                print("[QuantumMaster] Freqtrade subprocess exited; restarting in 5s...")
                await asyncio.sleep(5.0)
                self.start_freqtrade_subprocess()
            await asyncio.sleep(5.0)

    async def portfolio_sync_loop(self) -> None:
        os.makedirs("data", exist_ok=True)
        os.makedirs("reports", exist_ok=True)
        watchlist_path = "data/watchlist.json"
        report_path = "reports/latest_discovery_report.md"

        print(f"[QuantumMaster] Starting Dual-Engine Duality Sync loop (interval={self.sync_interval}s)...")
        while not self.stop_event.is_set():
            try:
                def _run_sync_tick() -> str:
                    if os.path.exists(watchlist_path) and (time.time() - os.path.getmtime(watchlist_path)) < 600:
                        with open(watchlist_path, "r", encoding="utf-8") as f:
                            data = json.load(f)
                    else:
                        data = self.discovery_engine.run_full_discovery()
                        with open(watchlist_path, "w", encoding="utf-8") as f:
                            json.dump(data, f, indent=2)

                    self.copy_engine.state = self.copy_engine._load_or_init_state()
                    self.copy_engine.sync_all_sleeves(data)
                    summary = self.copy_engine.get_portfolio_summary()
                    write_live_status_markdown(summary, report_path)
                    now_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    return (
                        f"[{now_utc}] Equity=${summary['total_equity_usd']:,.2f} "
                        f"(Net=${summary['net_pnl_usd']:+,.2f} | uPnL=${summary['live_scorecard']['combined_unrealized_pnl_usd']:+,.2f} | "
                        f"rPnL=${summary['live_scorecard']['realized_trading_pnl_usd']:+,.2f} | Fees=-${summary['total_fees_paid_usd']:,.2f}) | "
                        f"PerpPos={summary['open_perp_positions_count']} | SpotPos={summary['open_spot_positions_count']} | "
                        f"HftPos={summary.get('open_hft_positions_count', 0)}"
                    )

                log_line = await asyncio.to_thread(_run_sync_tick)
                print(log_line)
            except Exception as exc:
                print(f"[QuantumMaster] Sync loop error: {exc}", file=sys.stderr)

            await asyncio.sleep(self.sync_interval)

    def shutdown(self) -> None:
        self.stop_event.set()
        if self.freqtrade_proc is not None and self.freqtrade_proc.poll() is None:
            self.freqtrade_proc.terminate()
            try:
                self.freqtrade_proc.wait(timeout=5)
            except Exception:
                self.freqtrade_proc.kill()

    async def run_forever(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.shutdown)
            except Exception:
                pass

        self.start_dashboard_thread()
        await asyncio.gather(
            self.ws_streamer.run_forever(),
            self.portfolio_sync_loop(),
            self.supervise_freqtrade_loop(),
        )


def main() -> None:
    supervisor = Web3QuantSupervisor(sync_interval=45)
    if uvloop is not None:
        uvloop.run(supervisor.run_forever())
    else:
        asyncio.run(supervisor.run_forever())


if __name__ == "__main__":
    main()
