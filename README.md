# Quantum V6.0 — Dual-Engine Upswing/Downswing DeFi Copy-Trading Engine

Institutional low-latency DeFi auto-discovery and copy-trading engine with a native Rust (`cdylib`) + Linux `io_uring` core, 3-chain sub-second WebSockets (`Hyperliquid L1`, `Solana Helius`, `Base L2`), `shadcn/ui` Command Center, Freqtrade/FreqUI execution terminal (`DualityPerpStrategy`), Telegram bot (`@defi_quant_bot`), and Prometheus/Grafana telemetry.

## Architecture (`$10,000` Base Capital — 2 Active Engines + `$0`-Core Sweep Overlay)

| Engine / Pod | Strategy ID | Capital Allocation | Role in Upswing / Downswing Duality |
| :--- | :--- | :---: | :--- |
| **Engine 1 (Downswing & Trend)** | `P8_DOWNSWING_AND_MACRO_TREND_PERP_DUALITY` | **`$6,000` (`60%`)** | Hyperliquid L1 Perpetuals (`3x–6x` inverse-ATR leverage). Copies top 24 verified `$150k+` Whales + 6 Shadow Vaults (`0%` vault fee) and fades top 25 Toxic Losers (`PF <= 0.72`). Short-only on weak altcoins; allows Longs on high-consensus market leaders. |
| **Engine 2 (Upswing & Breakout)** | `S8_UPSWING_CABAL_BREAKOUT_DUALITY` | **`$4,000` (`40%`)** | Solana (`$2,400` / `60%`) & Base (`$1,600` / `40%`) DEX Cabal Spot Sniper. Horizontal zero-MEV scaling (`12` slots @ `$135–$180`). Automatically engages **Downswing Brakes** when Engine 1's Whale Short Ratio `>= 65%`. |
| **Overlay (Cash Sweep & Ratchet)** | `Y2_ZERO_CAPITAL_CASH_SWEEP_AND_DUAL_CHAIN_RATCHET` | **`$0` Core** | Sweeps all uninvested Perp & throttled Spot cash into Kamino USDC (`8.45% APY`), JitoSOL (`4.86% APY`), and HL Carry + locks **45% of every `+$1,000` watermark** into a 50/50 `HLP` & `Cold BTC/Aave` floor. |

## Consolidated Repository Structure (8 Core Python Modules + Native Rust Core)

```text
defi-copy-trader/
├── config.py                   # Centralized ablated hyperparameters, fee models & latency configs (zero magic numbers)
├── quantum_master.py           # Unified systemd supervisor (3-chain WS + Sync Loop + HTTP UI + Freqtrade subprocess)
├── copy_engine.py              # V6.0 Dual-Engine Duality state machine (P8 Perps + S8 Spot + Y2 Sweep) & pod registry
├── discovery.py                # Self-contained 229-pair Hyperliquid & Solana/Base DEX auto-discovery scanner
├── ws_streamer.py              # Sub-second 3-chain WebSocket streamer + /dev/shm RAM orderbook cache
├── production_guards.py        # Keep-Alive HTTP client, Rust FFI + io_uring bridge, Contract Shield & L2/AMM verifier
├── duality_perp_strategy.py    # Freqtrade + FreqUI strategy (`DualityPerpStrategy`, reads /dev/shm L2 books at 0 HTTP cost)
├── dashboard_server.py         # Unified Web UI Command Center (/sleeves), Auth, SVG Charts & Prometheus /metrics exporter
├── telegram_notifier.py        # Non-blocking Telegram trade notifier & interactive command bot (@defi_quant_bot)
├── rust_core/
│   ├── Cargo.toml              # Rust native cdylib manifest
│   └── src/lib.rs              # Native Rust signal gates, L2 OBI micro-price & thread-local Linux io_uring
└── research/
    ├── benchmark_and_ablate.py       # Unified 5-family hyperparameter ablation, 2022–2025 Duality & latency benchmark
    └── provision_grafana_dashboard.py # Grafana multi-dashboard provisioner
```
