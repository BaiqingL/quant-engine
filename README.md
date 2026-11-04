# Web3 Quant — Solana DEX Pools + Jito Frankfurt

Default base capital is $15,000, allocated entirely to Solana DEX HFT. Perp and
Spot Swing allocations are $0. Hyperliquid SOL L2 remains a 3-second lead-lag
crash sensor for Rust entry vetoes and exits. Stale sensors block new entries.

| Pod | Allocation | Role |
| --- | ---: | --- |
| Solana DEX HFT | $15,000 (100%) | Pool observations, depth/impulse sizing, Jito Frankfurt fee model |
| Hyperliquid | $0 | Sensor only; legacy positions retain exit management |
| Spot Swing | $0 | No new entries; legacy positions retain exit management |
| Cash sweep | $0 additional | Idle HFT cash: 70% Kamino USDC / 30% JitoSOL |

Execution remains **PAPER**. The Frankfurt endpoint is
`https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles`;
4.31ms is a supplied reference RTT, not a measured execution guarantee.
Kamino 8.45% and JitoSOL 4.86% are configured annual yield assumptions.
No signed swaps, bundle submissions, or actual yield deposits are implemented.
New HFT positions require supported on-chain pool observations with matching
pool addresses and usable execution liquidity. Existing decoders support Pump,
Raydium CPMM, and Orca Whirlpool observations; Whirlpool has no execution depth
model and is excluded from entries. Other pool layouts need dedicated support.

Existing portfolio cash moves from disabled pods to HFT on its next sync;
positions, P&L, and capital are preserved (no fictitious top-up to $15,000).
Synthetic L2 entries are disabled; historical synthetic positions can still exit.
The sweep is an overlay on idle cash, not additional equity.

Sizing uses symmetric constant-product reserves `y = liquidity / 2` and
`impact = (1 + size/y)^2 - 1`. The local impact budget is 10% of impulse,
capped at 30 bps; cent rounding cannot exceed that bound. CFMM and
Almgren–Chriss motivate impact/cost control, but this is not a fitted optimal
execution model. The existing five-minute indexed momentum remains a proxy for
short-window pool flow; it is not a measured ten-second impulse.

Build and verify:

```sh
cargo build --release --manifest-path rust_core/Cargo.toml
cargo test --manifest-path rust_core/Cargo.toml
python3 -m unittest discover -s tests -v
```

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
│   └── copy_engine.py             # Solana DEX HFT + cash sweep; legacy exit management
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

## Readiness review (2026-11-03)

The default Overview now shows live HFT positions and entry/partial-exit/completed-exit
history for both Solana DEX and Hyperliquid L2 streams. BUY, LONG and SHORT events
are rendered as entries. Overview and the HFT tab use the same rendering functions.
Polling is once per second, with one request in flight, an eight-second abort timeout,
a visible refresh-failure indicator, and chart redraws only when history changes.
This is snapshot polling; it does not guarantee visibility of every transient open
position. Completed fills remain visible in the rolling execution history.

This pass also makes dashboard status reads independent of trading-client startup
and the portfolio writer lock, closes HTTP connections on incomplete/protocol-error
responses, caps websocket L2 sample history, checks malformed book shapes during
entry evaluation, and applies the existing 300-event retention policy to websocket
portfolio publications. The event history is a rolling window, not a durable audit
ledger; older fills are discarded under that existing policy.

Validation: all 8 Rust unit tests and all 33 Python unit tests passed on
2026-11-03. The release shared library build succeeded before the Python FFI tests.
The Python suite includes seven readiness regressions and executed dashboard
JavaScript coverage for HTML escaping, overlapping polling and failure recovery.
Commands (with the existing Rust toolchain added to `PATH`):

```sh
export PATH=/tmp/quant-rustup/toolchains/stable-x86_64-unknown-linux-gnu/bin:$PATH
cargo test --manifest-path rust_core/Cargo.toml
cargo build --release --manifest-path rust_core/Cargo.toml
python3 -m unittest discover -s tests -v
```

The following four findings are now resolved and covered by the 33-test Python
suite:

- **Event-loop and writer-lock latency:** network prefetch runs outside portfolio
  writer transactions. WebSocket ticks run off the event loop with non-blocking,
  non-overlapping scheduling. Regression tests verify lock availability during
  prefetch and responsiveness under slow I/O, burst scheduling and cancellation.
- **Long-running resource growth:** oracle metadata/error maps, security verdicts
  and known-token maps use bounded FIFO caches. Telegram notifications use one
  worker with a bounded queue. Tests verify FIFO eviction, queue limits and worker
  reuse during notification bursts.
- **Service hardening:** the dashboard uses `ThreadingHTTPServer`, limits login
  body sizes and rejects malformed lengths and payloads. External values are
  HTML-escaped across dashboard table renderers. Tests exercise parallel requests
  while a login body stalls, invalid/oversized login requests, and injected HTML
  across HFT and non-HFT tables.
- **Native edge cases:** Rust entry, tick and limit paths, including legacy Solana
  scalp ticks, reject non-finite inputs and non-positive values where required.
  FFI regressions exercise NaN, positive/negative infinity, zero and negative
  inputs, and verify finite outputs for rejected non-finite inputs.

Final sign-off: the four fixes pass local regression verification. Unrestricted
live-trading readiness is **not approved** on this evidence. The separate
**execution reconciliation** finding remains open: L2 HFT entry/exit paths update
local balances from modeled fills. This review did not establish exchange
acknowledgements, idempotent order submission, or restart reconciliation for those
fills. Dashboard execution records must not be treated as proof of an
exchange-confirmed trade.

No exchange orders were placed, services restarted, or deployment performed.
Browser visual testing, sustained concurrency/soak tests, live provider-outage
tests, and measured end-to-end execution latency remain unverified. Offline
slow-I/O scheduling and HTTP concurrency regressions passed as described above.
