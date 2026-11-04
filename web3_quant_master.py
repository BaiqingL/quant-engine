"""Solana DEX HFT supervisor: discovery, pool execution, push streaming and dashboard."""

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
    def __init__(self, sync_interval: int = 15) -> None:
        self.sync_interval = sync_interval
        self.cfg = AppConfig()
        self.discovery_engine = AutoDiscoveryEngine(self.cfg)
        self.copy_engine = CopyTradingEngine(state_path="data/portfolio_state.json", config=self.cfg)
        self.ws_streamer = MultiChainPushStreamer(state_path="data/portfolio_state.json")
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



    async def portfolio_sync_loop(self) -> None:
        os.makedirs("data", exist_ok=True)
        os.makedirs("reports", exist_ok=True)
        watchlist_path = "data/watchlist.json"
        report_path = "reports/latest_discovery_report.md"

        print(f"[QuantumMaster] Starting Solana HFT Sync loop (interval={self.sync_interval}s)...")
        while not self.stop_event.is_set():
            try:
                def _run_sync_tick() -> str:
                    if os.path.exists(watchlist_path) and (time.time() - os.path.getmtime(watchlist_path)) < 60:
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
                        f"HftPos={summary.get('open_hft_positions_count', 0)}"
                    )

                log_line = await asyncio.to_thread(_run_sync_tick)
                print(log_line)
            except Exception as exc:
                print(f"[QuantumMaster] Sync loop error: {exc}", file=sys.stderr)

            await asyncio.sleep(self.sync_interval)

    def shutdown(self) -> None:
        self.stop_event.set()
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
        )


def main() -> None:
    supervisor = Web3QuantSupervisor(sync_interval=15)
    if uvloop is not None:
        uvloop.run(supervisor.run_forever())
    else:
        asyncio.run(supervisor.run_forever())


if __name__ == "__main__":
    main()
