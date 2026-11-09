# Web3 Quant — Native Rust Backend + TypeScript Frontend

The runtime and tests are Python-free. `rust_core/` implements the daemon,
strategy decisions, account decoding, persistence, HTTP and WebSocket serving.
`frontend/` contains strict TypeScript compiled to browser ES modules.

Default base capital is $10,000, allocated entirely to Solana DEX HFT. Perp and
Spot Swing allocations are $0. Active scalps may use all available HFT cash,
with no mandatory cash reserve and at most 10 concurrent scalps. Hyperliquid SOL L2 remains a 3-second lead-lag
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
`impact = (1 + size/y)^2 - 1`. The local marginal impact budget is 25% of impulse,
clamped to 40–56 bps (approximately 20–28 bps average fill impact).
The base position size is $260, scaled by depth and impulse with no fixed dollar
ceiling; cent rounding cannot exceed the impact bound. CFMM and
Almgren–Chriss motivate impact/cost control, but this is not a fitted optimal
execution model. The existing five-minute indexed momentum remains a proxy for
short-window pool flow; it is not a measured ten-second impulse.

Security checks require valid score and LP evidence. A low risk score and token
program ID do not prove LP was burned; pools without verified lock/burn evidence
remain excluded. Provider outages block entries but do not alone revoke an open
position's prior approval. Observed hazards always override transient errors.

Security decisions now retain their exact verdict and local verification time.
Approvals and denials expire after 60 seconds; this limits local cache reuse, not
the age of an upstream cached report. Entries require a current passing check.
RugCheck's raw and normalized scores are separate fields; only a valid normalized
0–100 score is compared with the configured threshold. Error-bearing reports and
unknown risk severities fail closed. Transport diagnostics omit URLs/credentials.
Completed hard failures are published and evaluated immediately instead of waiting
for unrelated candidate checks to finish.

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
until reconciled. Existing snapshots with missing cash balances or malformed
legacy amounts are rejected before mutation; only a missing state file starts a
fresh portfolio.

Fresh PAPER portfolios start at $10,000 with no positions or history. Existing
persisted snapshots retain their balances and history; changing defaults does not
reset them. `watchlist.json` and the latest report are generated at runtime;
old backtests, ablations and latency reports have been removed.

Equity is HFT cash + invested cost + unrealized PnL + sweep earnings cash + profit
reserve. The modeled 70/30 Kamino/JitoSOL allocation describes existing idle HFT
cash and is never added to equity a second time. Yield and reserve fields are
`accrued_yield_usd` and `profit_reserve_usd`; breakdown keys do not embed APYs.

HTTP status and `/ws` share one summary: balances, HFT positions,
pod metrics, sensor/telemetry, sweep, one `trade_log` and `equity_history`.
The Prometheus endpoints export pod PnL, ROI and retained trade counts, position
PnL and gains, the quantitative scorecard, SOL sensor readings, network RTT and
retained event count. Retained trade counts are gauges, since log eviction can
reduce them; they are not lifetime counters.

The log retains 300 events; fees cover that retained window, not lifetime totals.
Win rate, profit factor, payoff and Wave TP rate use only complete entry-to-final-exit
histories in that window. Partial exits are combined and entry fees deducted;
orphaned exits, ambiguous legacy symbol matches and still-open trades are excluded.
The legacy API fields `winning_exits` and `losing_exits` now count completed trades.
New exit events include the specific trigger in `reason` alongside their proceeds.
New entry/exit events also retain `diagnostics`: actual mark, quote source/slot,
observation time and age, liquidity, stop thresholds, stop overshoot, sold cost,
cumulative position P&L and the complete security verdict when available. Older
events remain readable without these fields. Dashboard markers prefer the recorded
mark and use the accounting reconstruction only for legacy events.
Position `realized_pnl_usd` accumulates entry fees and partial exits. Cooldowns and
loss strikes use the completed position's net result, once at final closure.
Legacy positions recover this value only from a complete identified history;
unknown outcomes receive a 24-hour cooldown without an invented loss strike.
History retains 1,440 points containing only `epoch`,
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

`/` serves the dashboard; `/login` serves the login page. All compiled modules
(`app.js`, `chart.js`, `types.js`, `html.js`, `trades.js`) are served at `/dist/*` with
`Content-Type: application/javascript; charset=utf-8`. Relative `./chart.js`
imports resolve from `/dist/`. Compile TypeScript before testing
or running the server; HTML is also embedded as a fallback, but JS is served from disk.
Successful login navigates to `/`.

`sync_portfolio_on_tick` measures elapsed nanoseconds after acquiring its state
and cache locks, covering in-memory decisions, allocations and accounting.
It excludes lock acquisition, timestamp formatting, notifications, JSON serialization,
network requests and disk IO. It records last/EMA timings in `GLOBAL_TICK_TELEMETRY`.
Each `CacheAlignedAtomicU64` occupies a separate 64-byte cache line. This uses
Disruptor-style padding; it is not an implementation of a Disruptor queue.
Initial telemetry is zero until measured, with no fabricated latency defaults.

Entry confirmation requires observed on-chain buy flow; indexed momentum alone
cannot authorize the first observation of a pool. Missing, non-positive or
non-finite quote timestamps fail the entry freshness check. Profit-reserve skims
transfer from the post-trade cash balance so simultaneous entries or exits cannot
be overwritten by the pre-trade balance.

Both entries and paper exits require a finite, positive matching-pool price and
execution liquidity, with quote age at most 3.5 seconds (0.5 seconds of future
clock tolerance). Stale positions retain their last valuation, visibly labeled
stale, and pause additional entries. A hard security failure latches a pending
exit in persisted state; a later safe response does not cancel it. The exit books
at the next fresh observed price, with its original security verdict. There is no
fabricated fill during a quote outage and no guaranteed loss cap during a gap.

Pushed vault prices require matching transaction signatures and slots; write
versions prevent older or duplicate same-slot updates from refreshing a quote.
Yellowstone publisher time is retained, and the oldest required component sets
quote age. Unversioned WebSocket account notifications cannot establish coherent
reserve pairs, so they rely on RPC fallback. Each RPC price uses one complete
`getMultipleAccounts` response, keeps each pool inside the 100-account batch cap,
and requests an advancing context slot. RPC and pushed account caches are never
mixed. Request time counts toward quote age. Dedicated RPC workers refresh open
positions and candidates without blocking WebSocket/Geyser readers.

## Trade diagnosis and research — 2026-11-09

The seven completed paper trades recorded through 03:32 UTC after the reset lost
$22.07 net. KMifrk and CBUCKS hard stops contributed $36.07 of losses; their
inferred marks were 5.43% and 6.50% below effective entry before exit charges.
Three security exits contributed +$4.53 net. Exact historical quote inputs and
security verdicts were not retained, so the original causes cannot be established
from those logs. The defects below are independently reproduced, not asserted as
proven causes of particular historical losses.

| Evidence | Applied correction |
| --- | --- |
| [Agave Geyser](https://docs.anza.xyz/validator/geyser/) documents multiple account writes per slot, ordered by write version; [Yellowstone's protocol](https://github.com/rpcpool/yellowstone-grpc/blob/master/yellowstone-grpc-proto/proto/geyser.proto) includes transaction identity and creation time. | Pair vault updates by transaction, preserve ordering and source age. A regression reproduces the former artificial 11.1% intermediate price during a half-updated swap. |
| [Solana RPC](https://solana.com/docs/rpc/http/getmultipleaccounts) supplies response context, a 100-key cap and `minContextSlot`; [account subscriptions](https://solana.com/docs/rpc/websocket/accountsubscribe) report account changes independently. | Keep each pool within a single RPC snapshot, separate snapshots from pushed caches, and poll independently of stream readers. |
| [RugCheck's official schema](https://api.rugcheck.xyz/swagger/doc.json) separates raw/normalized scores and exposes an error field. [Provider documentation](https://fluxrpc.com/docs/rugcheck/getTokenReportSummary) demonstrates raw 1272 versus normalized 24. | Validate the normalized field, expire local decisions, retain exact verdicts and reject incomplete/error responses. The 60-second TTL is an operational bound, not a fitted strategy parameter. |
| [Solana token-account creation](https://solana.com/docs/tokens/basics/create-token-account) requires a refundable storage deposit; [closure](https://solana.com/docs/tokens/basics/close-account) returns the balance. | Remove the fictional $0.37 account-creation charge on every security exit. The old model overcharged these three exits by $1.11. Existing ledger/history is preserved. |
| The [constant-product invariant](https://developers.uniswap.org/docs/get-started/concepts/how-uniswap-works) gives average buy premium `q/y` and sell haircut `q/(y+q)` for quote reserve `y = liquidity/2`. | Separate buy and sell impact formulas. The previous buy underestimate was under 0.08 basis point at the sizing cap and does not explain the losses. |
| [FINRA's stop-order guidance](https://www.finra.org/investors/insights/stop-orders-factors-consider-during-volatile-markets) explains that a trigger price is not an execution guarantee. The same distinction applies to this paper market-exit model. | Retain gap losses and execution costs, record actual trigger/quote data, and do not cap paper fills at the stop or tune thresholds to this seven-trade sample. |

`io_uring_flush_ns` measures publication of both the disk snapshot and mirror,
including sync and rename; it may describe the fallback writer when io_uring is
unavailable. The default mirror is `/dev/shm/q5_portfolio_state.json` when
`/dev/shm` exists; otherwise it is a sibling of the state file with `.mirror`
appended to its name. Explicit mirror destinations remain mandatory and report
write failures. Each file replacement is atomic and its parent directory is synced.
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
