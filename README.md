# Web3 Quant — Native Rust Backend + TypeScript Frontend

The runtime and tests are Python-free. `rust_core/` implements the daemon,
strategy decisions, account decoding, persistence, HTTP and WebSocket serving.
`frontend/` contains strict TypeScript compiled to browser ES modules.

Default base capital is $10,000, allocated entirely to Solana DEX HFT. Perp and
Spot Swing allocations are $0. Active scalps may deploy at most $8,000 (80%),
leaving a $2,000 minimum cash reserve, with at most 10 concurrent scalps. Hyperliquid SOL L2 remains a 3-second lead-lag
crash sensor for Rust entry vetoes and exits. New entries also require SOL
3-second impulse > -0.35% and L2 OBI >= -0.10. Stale sensors block new entries.

| Pod | Allocation | Role |
| --- | ---: | --- |
| Solana DEX HFT | $10,000 (100%) | Pool observations, depth/impulse sizing, Jito Frankfurt fee model |
| Hyperliquid | $0 | Sensor only |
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

Existing portfolios support cash-only migration to HFT. Retired exposure must
be reconciled before startup. The sweep is an overlay on idle cash, not additional equity.

Sizing uses symmetric constant-product reserves `y = liquidity / 2` and
`impact = (1 + size/y)^2 - 1`. The local impact budget is 10% of impulse,
capped at 30 bps; cent rounding cannot exceed that bound. CFMM and
Almgren–Chriss motivate impact/cost control, but this is not a fitted optimal
execution model. The existing five-minute indexed momentum remains a proxy for
short-window pool flow; it is not a measured ten-second impulse.

Build and verify:

```sh
(cd frontend && npm ci && npx tsc)
/home/seed/.cargo/bin/cargo test --manifest-path rust_core/Cargo.toml
/home/seed/.cargo/bin/cargo build --release --manifest-path rust_core/Cargo.toml
find . -name '*.py' # no results
```

## Data model

`rust_core/src/schema.rs` defines the persisted Solana state. It contains HFT balances and
positions, token cooldowns/strikes, a bounded trade log, modeled sweep state, the
SOL crash sensor and stream telemetry. Retired wallet, vault, perp, spot and
prediction-market metadata is removed on reads/publication. Cash-only migration
is idempotent; retired positions, resting orders and invested capital are rejected
until reconciled.

Fresh PAPER portfolios start at $10,000 with no positions or history. Existing
persisted snapshots retain their balances and history; changing defaults does not
reset them. `watchlist.json` and the latest report are generated at runtime;
old backtests, ablations and latency reports have been removed.

Equity is HFT cash + invested cost + unrealized PnL + sweep earnings cash + profit
reserve. The modeled 70/30 Kamino/JitoSOL allocation describes existing idle HFT
cash and is never added to equity a second time. Yield and reserve fields are
`accrued_yield_usd` and `profit_reserve_usd`; breakdown keys do not embed APYs.

HTTP status and `/ws` / `/sleeves/ws` share one summary: balances, HFT positions,
pod metrics, sensor/telemetry, sweep, one `trade_log` and `equity_history`.
The Prometheus endpoints export pod PnL, ROI and retained trade counts, position
PnL and gains, the quantitative scorecard, SOL sensor readings, network RTT and
retained event count. Retained trade counts are gauges, since log eviction can
reduce them; they are not lifetime counters.

The log retains 300 events; fees and trade statistics cover that retained window,
not lifetime totals. History retains 1,440 points containing only `epoch`,
`total_equity_usd` and `net_pnl_usd`. The interactive SVG chart uses actual samples,
UTC timestamps derived from epoch and initial capital as its flat benchmark.
Overview and HFT tabs share the live position and fill renderers. WebSocket
updates poll at 250ms with a 1s tick and HTTP fallback.

## Run

From the repository root, configure `DASHBOARD_USERNAME` and a nonempty
`DASHBOARD_PASSWORD` (or the existing dashboard credentials file), then run:

```sh
./rust_core/target/release/web3_quant_daemon
```

The default listener is `127.0.0.1:8080`. Overrides: `DASHBOARD_HOST`,
`DASHBOARD_PORT`, `STATE_PATH`, and `FRONTEND_DIR`. Starting the daemon
connects to configured market data services. It performs paper accounting only.
Malformed snapshots and unreconciled retired exposure fail startup without
silently replacing the portfolio with fresh capital.

## Repository and contracts

- `rust_core/src/schema.rs`: canonical portfolio state, migration and telemetry.
- `engine.rs` and `hft_engine.rs`: portfolio accounting and native entry/exit decisions.
- `oracle.rs` and `solana_oracle.rs`: canonical oracle types, Base58 and binary account decoders.
- `discovery.rs`: canonical discovery/security types; `streamer.rs` consumes these modules
  and re-exports shared oracle definitions/constants for compatibility.
- `io_uring_writer.rs`: Linux x86-64 io_uring writes with synchronous atomic fallback.
- `server.rs`: authenticated HTTP/1.1 and RFC 6455 server push.
- `frontend/src/{app,chart,types}.ts`: dashboard, chart and API types.
- `rust_core/tests/`: offline integration tests; module unit tests live beside Rust code.

Both `/` and `/sleeves` serve the dashboard; login pages are `/login` and
`/sleeves/login`. All three compiled modules (`app.js`, `chart.js`, `types.js`)
are served at `/dist/*` and `/sleeves/dist/*` with
`Content-Type: application/javascript; charset=utf-8`. Relative `./chart.js`
imports resolve from either module directory. Compile TypeScript before testing
or running the server; HTML is also embedded as a fallback, but JS is served from disk.
Successful login navigates to the dashboard for the current URL prefix.

`sync_portfolio_on_tick` measures elapsed nanoseconds after acquiring its state
and cache locks, covering in-memory decisions, allocations and accounting.
It excludes lock acquisition, timestamp formatting, notifications, JSON serialization,
network requests and disk IO. It records last/EMA timings in `GLOBAL_TICK_TELEMETRY`.
Each `CacheAlignedAtomicU64` occupies a separate 64-byte cache line. This uses
Disruptor-style padding; it is not an implementation of a Disruptor queue.
Initial telemetry is zero until measured, with no fabricated latency defaults.

`io_uring_flush_ns` measures publication of both the disk snapshot and mirror,
including sync and rename; it may describe the fallback writer when io_uring is
unavailable. Each file replacement is atomic and its parent directory is synced.
The pair is not a cross-filesystem transaction. Mirror failures are reported,
and engine publication is serialized to prevent older serialized snapshots from
replacing newer ones. Persisted telemetry contains the previous completed flush
measurement; the in-memory value is updated after the current flush completes.

## Audit verification — 2026-11-04

Verified: **29 Rust tests passed**, release build passed, and `cd frontend && npx tsc`
passed. `find . -name '*.py'` returned zero files. A measured debug integration run
recorded entry **17,532 ns**, partial exit **10,238 ns**, and disk + mirror publication
**30,502 ns**. These are observed samples, not fixed operating characteristics.

The offline suite covers entry/exit decisions and nanosecond telemetry, 64-byte
alignment, concurrent atomic snapshot readers, disk and /dev/shm parity, startup
migration/rejection, PumpSwap/Raydium CPMM/Orca Whirlpool layouts and prices,
Token-2022 TLV validation, Base58 roundtrips, discovery/security guards, HTTP login,
status, metrics, both module URL prefixes, and WebSocket push/ping/pong/close.
Integration tests use temporary files and local sockets; notifications are disabled.
The direct kernel io_uring write test succeeded on this audit host. On restricted
hosts it explicitly reports unavailable setup; set `REQUIRE_IO_URING=1` to make
that condition fail verification.

The latency regression limit is **50,000 ns = 50 µs**, not sub-microsecond.
Representative warmed entry and partial-exit ticks are asserted below that limit.
These checks measure this host and fixture, not a worst-case latency guarantee.
The end-to-end tick also performs synchronous persistence and can take longer.

Audit sign-off is limited to the native build and offline functional evidence.
Execution remains PAPER. Signed trading, live RPC compatibility, browser visual
validation, sustained load and production security certification are not established
by these tests.
