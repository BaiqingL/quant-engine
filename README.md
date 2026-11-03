# Web3 Quant — Dual-Engine Upswing / Downswing Trading System

Institutional low-latency DeFi auto-discovery and copy-trading engine with a modular native Rust (`cdylib`) + Linux `io_uring` core, 3-chain sub-second WebSockets (`Hyperliquid L1`, `Solana Helius`, `Base L2`), `shadcn/ui` Dashboard, Freqtrade/FreqUI execution terminal (`DualityPerpStrategy`), Telegram bot (`@defi_quant_bot`), and Prometheus/Grafana telemetry.

## Architecture (`$10,000` Base Capital — 2 Active Engines + `$0`-Core Cash Sweep Overlay)

| Engine | Strategy ID | Capital Allocation | Role in Upswing / Downswing Duality |
| :--- | :--- | :---: | :--- |
| **Perps Engine** | `PERP_DUALITY_ENGINE` | **`$6,000` (`60%`)** | Hyperliquid L1 Perpetuals (`3x–6x` inverse-ATR leverage). Copies top 24 verified `$150k+` Whales + 6 Shadow Vaults (`0%` vault fee) and fades top 25 Toxic Losers (`PF <= 0.72`). Short-only on weak altcoins; allows Longs on high-consensus market leaders. |
| **Spot Engine** | `SPOT_DUALITY_ENGINE` | **`$4,000` (`40%`)** | Solana (`$2,400` / `60%`) & Base (`$1,600` / `40%`) DEX Cabal Spot Sniper. Horizontal zero-MEV scaling (`12` slots @ `$135–$180`). Automatically engages **Downswing Brakes** when the Perp Whale Short Ratio `>= 65%`. |
| **Cash Sweep & Reserve** | `CASH_SWEEP_OVERLAY` | **`$0` Core** | Sweeps all uninvested Perp & throttled Spot cash into Kamino USDC (`8.45% APY`), JitoSOL (`4.86% APY`), and HL Carry + locks **45% of every `+$1,000` watermark** into a 50/50 `HLP` & `Cold BTC/Aave` floor. |

## Modular Repository Structure

```text
defi-copy-trader/
├── config.py                      # Centralized ablated hyperparameters, fee models & latency configs
├── web3_quant_master.py           # Unified systemd supervisor (`web3-quant.service`)
├── duality_perp_strategy.py       # Freqtrade + FreqUI strategy (`DualityPerpStrategy`)
├── core/
│   ├── rust_ffi.py                # Python ctypes bindings & structs for `libweb3_quant_core.so`
│   └── guards.py                  # ContractSecurityShield, OrderbookFillVerifier & SharedMemoryOrderbookAdapter
├── network/
│   ├── http_client.py             # Low-latency HTTP/1.1 Keep-Alive + TCP_NODELAY connection pool
│   ├── ws_streamer.py             # Sub-second 3-chain WebSocket streamer + /dev/shm RAM orderbook cache
│   └── telegram_notifier.py       # Non-blocking Telegram trade notifier & command bot (@defi_quant_bot)
├── engines/
│   ├── discovery.py               # Live 229-pair Hyperliquid & Solana/Base DEX auto-discovery scanner
│   ├── pod_registry.py            # Engine registry & explicit fee/PnL attribution
│   └── copy_engine.py             # Dual-Engine Duality orchestrator (Perp + Spot + Cash Sweep)
├── web/
│   ├── auth.py                    # HMAC-SHA256 stateless session cookie & Basic Auth manager
│   ├── metrics.py                 # Prometheus `/metrics` telemetry exporter
│   ├── ui_template.py             # Clean shadcn/ui dark dashboard template
│   └── server.py                  # HTTP server routing `/sleeves`, `/api/v5/status` & `/metrics`
├── rust_core/
│   ├── Cargo.toml                 # Rust native cdylib manifest (`web3_quant_core`)
│   └── src/
│       ├── lib.rs                 # FFI entrypoint & module declarations
│       ├── types.rs               # All `#[repr(C)]` FFI data structures
│       ├── perp_engine.rs         # Perp entry gate, ATR ratchet, TP1, super-runner trail & resting limits
│       ├── spot_engine.rs         # Spot DEX tick, 25% LP-drain front-runner, TP0/TP1/TP2 & time-stops
│       ├── orderbook.rs           # 5-level L2 book VWAP walker, OBI micro-price & AMM pool verifier
│       ├── duality_sweep.rs       # Cross-pod Upswing/Downswing mode switch & idle cash sweep
│       └── io_uring_writer.rs     # Persistent thread-local Linux `io_uring` ring & atomic `/dev/shm` rename
└── research/
    ├── benchmark_and_ablate.py       # Unified 5-family hyperparameter ablation, 2022–2025 Duality & latency audit
    └── provision_grafana_dashboard.py # Grafana multi-dashboard provisioner
```
