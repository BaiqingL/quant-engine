# Web3 Quant — Solana DEX Pools + Jito Frankfurt

Default base capital is $15,000, allocated entirely to Solana DEX HFT. Perp and
Spot Swing allocations are $0. Hyperliquid SOL L2 remains a 3-second lead-lag
crash sensor for Rust entry vetoes and exits. Stale sensors block new entries.

| Pod | Allocation | Role |
| --- | ---: | --- |
| Solana DEX HFT | $15,000 (100%) | Pool observations, depth/impulse sizing, Jito Frankfurt fee model |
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
cargo build --release --manifest-path rust_core/Cargo.toml
cargo test --manifest-path rust_core/Cargo.toml
python3 -m unittest discover -s tests -v
```

## Data model

`core/schema.py` defines the persisted Solana state. It contains HFT balances and
positions, token cooldowns/strikes, a bounded trade log, modeled sweep state, the
SOL crash sensor and stream telemetry. Retired wallet, vault, perp, spot and
prediction-market metadata is removed on reads/publication. Cash-only migration
is idempotent; retired positions, resting orders and invested capital are rejected
until reconciled.

The checked-in PAPER snapshot is a fresh $15,000 baseline with no positions or
history. It replaces the obsolete multi-strategy paper sample, not a migration of
its performance. `watchlist.json` and the latest report are generated at runtime;
old backtests, ablations and latency reports have been removed.

Equity is HFT cash + invested cost + unrealized PnL + sweep earnings cash + profit
reserve. The modeled 70/30 Kamino/JitoSOL allocation describes existing idle HFT
cash and is never added to equity a second time. Yield and reserve fields are
`accrued_yield_usd` and `profit_reserve_usd`; breakdown keys do not embed APYs.

HTTP status and `/ws` / `/sleeves/ws` share one summary: balances, HFT positions,
pod metrics, sensor/telemetry, sweep, one `trade_log` and `equity_history`.
The log retains 300 events; fees and trade statistics cover that retained window,
not lifetime totals. History retains 1,440 points containing only `epoch`,
`total_equity_usd` and `net_pnl_usd`. The interactive SVG chart uses actual samples,
UTC timestamps derived from epoch and initial capital as its flat benchmark.
Overview and HFT tabs share the live position and fill renderers. WebSocket
updates poll at 250ms with a 1s tick and HTTP fallback.

## Repository

- `engines/`: Solana pool discovery, HFT execution model, sweep and pod metrics.
- `core/`: atomic state publication, schema migration, guards and Rust FFI.
- `network/`: Solana oracle, SOL sensor stream, HTTP and notifications.
- `web/`: authentication, HTTP/WebSocket serving, dashboard and Prometheus metrics.
- `rust_core/`: HFT decisions, pool/orderbook calculations and state writer.
- `tests/`: offline regression and integration tests.

Live signed execution, browser visual testing and sustained production load
validation remain outside the offline test evidence.
