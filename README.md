# Web3 Quant — Native Rust Backend + TypeScript Frontend

The trading daemon runs without Python. `rust_core/` implements the daemon,
strategy decisions, account decoding, persistence, HTTP and WebSocket serving.
`frontend/` contains strict TypeScript compiled to browser ES modules.
The separate read-only research observer and its tests use Python's standard library.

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
Pump prices include signed virtual quote reserves and exclude accrued protocol/
creator fees from spendable depth. Standard graduated Pump pools whose spendable
quote vault backs at least 97.0% of effective curve quote reserves (`<= 300 bps`
graduation boost) are supported; pools with larger virtual boosts remain excluded.
All Pump quotes include current mutable pool
state with both vaults in one transaction or RPC response. Execution also requires
a verified pool fee (`<= 80 bps` per leg for new entries). Raydium CP-Swap fees come from the pool and its `AmmConfig`
in the same RPC response as both vaults. The model uses trade plus enabled creator
fee as a conservative per-leg rate; protocol/fund fees are shares of the trade fee,
not extra charges. PumpSwap pools compute verified per-leg fees from
`Pool`, `GlobalConfig`, `FeeConfig` (`pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ`)
and `base_mint` supply in the coherent RPC snapshot, and reuse recently verified
fee inputs (`<= 20s`) on Slot-0 `YELLOWSTONE_TRANSACTION` updates so sub-slot
whale sweeps and multi-buy whale accumulation (`WhaleFlowMetrics`) can trigger
entries without waiting for the next HTTP RPC poll, while active whale distribution
vetoes entries and triggers early exits. Unknown fees never fall back to 30 bps
for new fills. The 30 bps compatibility default applies only to legacy valuations.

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
0–100 score is compared with the configured threshold. When a known pool's token
summary reports `< 25%` LP lock with a low score and zero danger risks (for example,
when dust secondary DLMM pools skew the token-wide summary), verification checks that
exact pool's `markets[].lp.lpLockedPct` in the full token report. Error-bearing reports and
unknown risk severities fail closed. Transport diagnostics omit URLs/credentials.
Completed hard failures are published and evaluated immediately instead of waiting
for unrelated candidate checks to finish.

Build and verify:

```sh
(cd frontend && npm ci && npx tsc)
/home/seed/.cargo/bin/cargo test --manifest-path rust_core/Cargo.toml
/home/seed/.cargo/bin/cargo build --release --manifest-path rust_core/Cargo.toml
python3 -m unittest discover -s research/whale_flow/tests
python3 -m unittest discover -s research/policy_panel/tests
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
Yield accrual retains fractional precision across ticks and persisted snapshots.
Displayed currency totals apply rounding at presentation.

The dashboard's trading performance uses `trading_net_pnl_usd`, the HFT ledger's
fee-net realized PnL plus marked open PnL. `trading_equity_usd` includes HFT cash,
marked inventory and transferred profit reserve. Reserve transfers preserve this
equity. Modeled carry accrual is displayed separately. Legacy funding and balance
migrations can make trading equity minus the initial capital differ from trading
PnL, so the latter comes directly from the HFT ledger.

Existing reported total equity, total PnL, friction drag and drawdown retain their
accounting conventions, including modeled sweep in the current total. Historical
equity points are displayed as recorded with their accounting basis unreconstructed.
Historical realized/open PnL appears only when stored on that point. New derived
summary fields are optional when reading older API snapshots. The same trading
metrics are available as `q5_trading_equity_usd` and `q5_trading_net_pnl_usd`.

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
Cross-chain crash exits also remain pending through a quote outage and restart;
the original trigger is retained separately from current cost-model inputs.
The held pool takes precedence over another discovery pool for the same token.
Malformed open positions fail startup without replacing the state; invalid
in-memory state blocks trading and preserves the last valid durable snapshot.
The same guard rejects nonfinite or invalid portfolio balances. Status displays
the last known valid portfolio with a blocking reason; research snapshots return
an error until state is valid rather than publishing null financial amounts.
Publication failures retain pending changes in memory and pause subsequent
financial decisions until an idempotent retry succeeds. Status exposes the
failure alongside the last durable portfolio. A primary-disk failure and a
mirror-only failure are distinguished; notifications wait for primary publication.
This is not a crash-durable notification outbox or a cross-filesystem transaction.

The SOL sensor uses the documented five-level `fast` subscription. Measured
book imbalance is not transformed optimistically by recent returns. A three-second
impulse needs an actual preceding sample 3–4 seconds old; warmup or coverage gaps
are unknown and block entries. Signal transport age uses the same 3.5-second
bound as pool quotes. WSOL-converted quotes carry the older of the reserve and
SOL/USD timestamps, so fresh vault traffic cannot revive an old exchange rate.
Entry slot lag is measured against the actual pool quote, not unrelated account
activity; the compatibility field name `cabal_slots_delta` does not establish
wallet attribution.

Pushed vault prices require matching transaction signatures and slots; write
versions prevent older or duplicate same-slot updates from refreshing a quote.
Yellowstone publisher time is retained, and the oldest required component sets
quote age. Unversioned WebSocket account notifications cannot establish coherent
reserve pairs, so they rely on RPC fallback. Each RPC price uses one complete
`getMultipleAccounts` response, keeps each pool inside the 100-account batch cap,
and requests an advancing context slot. RPC and pushed account caches are never
mixed. The successful endpoint's request time counts toward quote age; failed
attempts do not backdate a later independent snapshot. Dedicated RPC workers refresh open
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

## Prospective research and continued audit

`GET /api/research` uses the same authentication as status and returns a coherent,
read-only snapshot of the current discovery shortlist, quotes, security checks,
sensor, portfolio constraints, timestamp and deployed `RELEASE_REVISION`. It does
not expose credentials. The shortlist is already filtered by discovery/security;
it is not the full market universe. Capture every second without selecting tokens
after seeing their outcomes.

```sh
cargo run --release --manifest-path rust_core/Cargo.toml --bin research_eval -- \
  /path/to/research.jsonl EVALUATOR_REVISION > /path/to/evaluation.json
```

The evaluator fixes horizons at 10/30/60 seconds, requires fresh coherent start
and end quotes, permits at most two seconds of endpoint sampling delay, reports
missing endpoints, and groups results by code revision and five-minute blocks.
Events do not overlap within a market/horizon; different markets and blocks can
still be dependent. Entry/exit impact and costs use the same shared functions as
the paper engine, using each observation's verified fee. Older captures without
fee metadata remain readable but cannot become new modeled opportunities.
This is a hypothetical opportunity study, not a strategy
backtest: portfolio capacity, intervening stops/security exits and market impact
feedback are omitted. Missing labels are not zero-return trades. Mean returns are
conditional on observed endpoints; disappearance from the discovery shortlist
can make missingness informative. No Sharpe,
significance, optimal threshold or profitability claim follows from a short run.
USD returns also contain their conversion currency's movement. The current quote
schema combines reserve/FX age and does not separately identify each component;
it cannot establish SOL-to-token predictive lead/lag. That research needs native
pair returns, separate conversion observations and common-factor controls.

The continued audit corrected these independently reproducible issues:

| Evidence | Decision |
| --- | --- |
| [Pump's reserve documentation](https://github.com/pump-fun/pump-public-docs/blob/8cda1fa30ea658b20909d8aedf002047119388d2/docs/VIRTUAL_QUOTE_RESERVES_FEE_ADJUSTMENT.md) specifies signed effective quote reserves and spendable fees; a coherent on-chain fixture at slot 467179372 contains nonzero adjustments in CBUCKS, KMifrk and DESSA. | Decode signed reserves/fees, require mutable pool-state coherence, and exclude unsupported boosted execution. At that snapshot, effective prices exceeded raw-vault prices by 2.46%, 1.70% and 0.48%; these are current observations, not historical trade attribution. |
| [Hyperliquid's subscription specification](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions) offers a five-level fast book. During the audit, the old subscription delivered 59 updates in 315 seconds, about 5.34 seconds per update. | Request the fast feed and record the actual impulse horizon. Use a shared freshness bound and retain raw imbalance; do not silently relabel a five-second return as three seconds. |
| [Cont, Kukanov and Stoikov](https://arxiv.org/abs/1011.6402) study order-book event imbalance; [Gould and Bonart](https://arxiv.org/abs/1512.03492) study queue imbalance. | Distinguish measured book depth, reserve-change counts and indexed trade counts. These papers do not calibrate our AMM thresholds or support replacing measured −0.90 imbalance with −0.05 when SOL is flat. |
| [Bailey et al.](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf) analyze selection from repeated strategy trials. | Fix evaluation horizons before capture, preserve missing data and chronological blocks, and avoid choosing thresholds from a handful of losses. Existing threshold values remain uncalibrated local policy. |
| Positive-price ratios should be invariant to changing price units. | Remove artificial `1e-12` entry/peak floors; regression tests cover 1e-15 through 1e9 without changing dollar P&L or decisions. |
| [Raydium's pinned swap calculator](https://github.com/raydium-io/raydium-cp-swap/blob/b3187ae53a1b95a201f855a59024a12ca8f5b51a/programs/cp-swap/src/curve/calculator.rs) distinguishes trader fees from protocol/fund shares. A coherent FLOAT snapshot at slot 467183855 has 0.5 bps trade fee and 149.5 bps enabled creator fee. | Replace the universal 30 bps assumption with verified pool fees in entry affordability, fills, marks, persisted valuation, diagnostics and research. Missing or unmodeled fee schedules block execution. This snapshot does not establish the earlier trade's fee configuration. |
| Prospective capture found consistently fresh SOL data but many stale pool quotes; the conversion value was sampled before metadata and reserve requests. | Read the latest timestamped SOL conversion after each RPC group. Preserve the reserve request's start time in quote age; do not relax freshness or relabel old reserves as new. |

Fees change the required economics before any predictive signal is considered.
For a fixed illustrative case (liquidity $600,000, buy/sell proxy 2.5, momentum
1.5%, SOL return 0.1%, OBI 0.2), the rules before the November 10 cost gate selected $390 and gross spot
barriers of +6.0% / -2.6%. Using the shared cost functions and full liquidation
at either barrier gives:

| Modeled pool fee per leg | Net target payoff | Net stop payoff | Net reward/risk | Break-even win rate |
| --- | ---: | ---: | ---: | ---: |
| 30 bps | +$18.01 | -$15.71 | 1.15 | 46.59% |
| 150 bps | +$8.38 | -$24.93 | 0.34 | 74.84% |

The break-even rate is `loss / (win + loss)`. This is a deterministic illustration,
not a backtest or estimated win rate: actual partial profit-taking, trailing exits,
gaps and security exits change the distribution. No thresholds were selected from
this example. The fill model still adds proportional fees, impact and assumed
slippage; it does not reproduce exact instruction-level fee/curve interactions or
integer rounding. For example, at a 1.5% input fee, charging `q*f` instead of
`q*f/(1-f)` understates the fee debit by about 2.28 bps of `q`. Net proceeds also
retain a zero floor in the extreme case where fixed charges exceed sale receipts;
none of the eight retained completed trades encountered that edge case.

One remaining execution-state gap is explicit pause/freeze invalidation: when a
decoder positively observes an unexecutable pool or frozen vault, the previous
quote currently remains eligible until its existing 3.5-second freshness limit.
A future typed rejection path should immediately block that token/pool while
retaining its last displayed mark, and clear the block only after a newer valid
coherent snapshot. Transport errors must remain distinct from positive rejections.
No live pause/freeze was observed during this audit. One shared RTT metric cannot
attribute a particular quote's delay. The later bounded native endpoint probes
and authorization-error retry change are documented under quote availability.

Research citations in configuration describe only implemented behavior and its
limits. Retired leverage/Kelly/regime claims and guaranteed net reward/risk or
millisecond execution claims are not validation of this engine.

### Cost-aware paper entries — 2026-11-10

The retained FLOAT round trip entered at 05:53:12 UTC and exited at 06:30:26 UTC
with verified 150 bps pool fees. Its effective-entry price gain contributed $5.22,
while recorded fees and modeled exit costs totaled $19.24: net P&L was -$14.02.
The stop was the existing 15-minute price ratchet at +1.7%, and the observed exit
was 74.33 bps below that trigger. At the entry size of $546, even a static modeled
fill exactly at the trigger loses about $10.05 after costs. No complete intervening
path was retained, so this is cost attribution, not a counterfactual backtest.

New entries use the existing signal and exit rules with a conservative cost check:

- Choose the largest cent-sized notional at or below the proposed, affordable
  size whose full-position modeled loss at the binding initial stop is at most
  $9.88. This policy budget is the $260 base bullet times the existing 3.8% hard
  stop; it is not a fitted optimum. The binding stop is the higher of the adaptive
  stop and the global 3.8% stop, and is now also the displayed/persisted stop.
- Require at least $0.01 modeled full-position net P&L at the smallest existing
  raised-price floor (+1.7%), including the entry fee, pool fee, estimated impact,
  24 bps ratchet-exit slippage and fixed costs. Initial stop risk uses 32 bps
  stress slippage plus the existing surcharge for a negative observed SOL impulse.
  The full target must also be net positive using 18 bps slippage.
  Minimum notional remains $25. Eligibility uses the observed fee and depth;
  neither costs nor future liquidity are assumed constant after entry.
- Persist entry economics in trade diagnostics. The opportunity evaluator uses
  the same planner and reports its rejection reasons. Its full-target diagnostic
  assumes full liquidation; actual execution retains the 60% trim and runner.
  Stops retain their existing thresholds and sell at the observed quote.

The +1.7% check establishes a modeled cost margin only if that price is reached
and filled under those assumptions. It does not establish positive expected value.
It can exclude profitable high-fee opportunities; that opportunity cost needs
prospective measurement. Gaps, disappearing liquidity, fee or SOL impulse changes and security
exits can exceed the $9.88 budget. [FINRA's stop-order explanation](https://www.finra.org/investors/insights/stop-orders-factors-consider-during-volatile-markets)
describes the general trigger/execution distinction for equities; it does not
calibrate this AMM model. [Bailey et al.](https://scholarworks.wmich.edu/math_pubs/42/)
motivate caution about selecting a strategy from repeated trials.
[Gârleanu and Pedersen](https://www.nber.org/papers/w15205) model the interaction of
transaction costs and signal persistence. That motivates measuring net returns
and detection delay, but their commodity-futures study does not validate this
AMM strategy. These constants are explicit local risk policy, not values
established by these sources.

The exit label is now "Price-ratchet stop" because a positive gross trigger does
not promise a net profit. Fee drag is undefined when gross P&L is nonpositive;
the API returns null, the dashboard shows N/A, and metrics export NaN.
JSON decoding enables `serde_json`'s `float_roundtrip` feature so saved diagnostic
prices, timestamps and sensor values retain their exact floating-point value
through reload. Regression fixtures use the observed values that previously
shifted by one binary floating-point unit; cent-denominated trade cash flows
were unaffected.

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

## Whale-flow observation and prospective study

`research/whale_flow` runs as a separate, read-only observer. It detects completed
PumpSwap and Raydium CPMM buys and sells, measures their size relative to observed
pool depth, and studies subsequent returns. It does not observe pending orders,
front-run transactions, sign swaps, or change the paper engine's entry policy.

The transaction parser authenticates the swap program and instruction layout,
reconciles pool vault balance changes against SPL transfers, and rejects failed,
non-swap, multi-swap, and otherwise ambiguous transactions. Wallet attribution
requires a signer who owns the token account and whose net token change matches
the swap; an aggregator or fee payer is not automatically a whale. Exact atomic
amounts are retained. Quote-vault flow is explicitly not the trader's total SOL
cash expenditure, which can include fees and account rent. The public FLOAT
fixture is a real version-1 transaction with a routed Raydium swap.

The registered study compares all observed buys with two overlapping cohorts:
buys at least 1% of the observed quote reserve, and at least two attributed buys
with positive net accumulation of at least 1% over the preceding 60 seconds of
observer time. These thresholds are research choices, not validated trading rules
or evidence about a wallet's wealth. Sells reduce accumulation; unavailable wallet
identity remains unknown. Classification uses the first subsequent eligible
quote's liquidity and FX, not reconstructed historical USD execution value.

Each hypothetical $100 purchase waits up to five seconds for a fresh, supported
matching-pool quote with verified fees, an observation time at or after detection,
and a slot at least as recent as the swap. Its 10/30/60-second holding periods start
when that quote is received. Endpoints allow two seconds of sampling delay;
missing endpoints are recorded as missing, never zero-return wins/losses. Both
legs include the current paper model's pool fees, impact, 18 bps slippage and
$0.20 fixed costs. Samples do not overlap within a pool and horizon; cohorts,
markets and horizons remain dependent. Security and portfolio admission, stop
exits, and feedback into pool reserves are not simulated. This is an opportunity
study, not a portfolio backtest or a profitability forecast.

The observer polls a deterministic cohort of up to eight security-shortlisted
markets with matching, execution-supported quotes and verified fees at admission.
This avoids spending the collection budget on unrecognized addresses and
non-swap activity that cannot be priced. It skips existing history on first discovery and keeps market
cursors across restarts. Signature pages are capped at 50 and pending transaction
fetches at 256; truncation, queue saturation, failed requests and expired fetches
are recorded. RPC requests are serial and limited to at most one per second by
default. Confirmation and polling delays are included in detection latency; the
sample is incomplete and does not represent all Solana activity. The Rust
`research_quote` helper refreshes active study markets and keeps removed shortlist members under observation for up
to 120 seconds, or until their pending study finishes, using the existing coherent
oracle and genuine FX timestamps. Follow-up reads can add one bounded RPC batch
every two seconds plus metadata/fallback requests. Missing quotes remain missing.

The November 10 collection audit through 07:17 UTC had 29 observed swaps and 21 selected horizons:
20 were missing and the sole labeled outcome lost $1.34 net on $100. No large-buy
or repeated-accumulation cohort qualified. Median block-to-detection delay was
8.74 seconds. These data do not support enabling a whale-following entry signal.
The one-second local polling phase missed some fresh endpoint deliveries just
after the two-second window. While study observations are pending, local polling
now runs every 250 ms; idle polling remains one second. Public RPC and quote-helper
rate limits, the two-second endpoint window and the 3.5-second quote freshness
limit are unchanged. Completed helper responses can be recorded through a
transient local HTTP 503 using a recent, revision-matched primary capture; original
source/FX timestamps remain unchanged and the 503 remains recorded. Old missing
labels are retained. Overlap skips now retain cohort features so selection loss
can be measured per cohort without changing sample selection.

JSONL inputs and outputs are fsynced before checkpointing, with stable IDs for
crash replay and deduplication. Checkpoints are published every 30 seconds while
active and at shutdown. Large public input payloads are losslessly compressed
inside the JSONL envelope; `unpack_input` restores them for replay. Only
observer-owned files are pruned: seven UTC dates are retained by default, with
a 4 GiB storage ceiling. At the ceiling the observer
stops rather than silently dropping current evidence. These limits do not delete
portfolio/trade files. The service has separate memory/CPU limits and never needs
to restart the trading daemon.

All primary snapshots are now journaled before updating observer state, including
idle snapshots. The previous once-per-minute idle optimization could miss a pool
becoming executable while shortlist membership stayed unchanged. A full replay
then bootstrapped that pool late and lost subsequent flows. The November 10 audit
reproduced 30 omitted flows and nine omitted outcomes from this gap. Existing
journals and checkpoints are preserved; the omitted inputs cannot be recovered,
so full replay equivalence is not claimed for that earlier period. Extra idle
records increase disk use; the existing retention and hard storage cap still apply.
The study also now rounds realized P&L before reconstructing proceeds, matching
the paper ledger at half-cent ties. A new release segment separates the changed
formula and collection behavior; prior published labels are not recomputed.

```sh
python3 -m unittest discover -s research/whale_flow/tests -v
cargo build --release --manifest-path rust_core/Cargo.toml --bin research_quote
python3 -m research.whale_flow.collector --root "$PWD" --duration 120
python3 -m research.whale_flow.report --data-dir data/whale-research
```

Credentials are read from `.dashboard_credentials` and `.env` in memory. An
optional `WHALE_RPC_URL` overrides the read endpoint; otherwise the observer uses
the configured Helius endpoint/key, then the generic RPC configuration. Provider
errors persist only types/codes, never credential-bearing URLs. Rate limits and
transport errors trigger bounded per-provider backoff (including `Retry-After`),
with the existing official mainnet/PublicNode read endpoints as fallbacks.
The local snapshot API's transient 503 publication boundary gets two short
retries; unavailable or blocked data is never replaced with a stale snapshot.
The source
revision is recorded separately in `WHALE_RELEASE_REVISION`; the trading daemon's
`RELEASE_REVISION` retains its actual deployed version. The provided
`research/whale_flow/whale-research.service` runs the observer on the existing host;
create its data directory before starting the unit. The report exposes collection
coverage, missing observations, delayed/stale data, and net hypothetical returns.

Source rationale:

- [Solana getSignaturesForAddress](https://solana.com/docs/rpc/http/getsignaturesforaddress)
  returns confirmed signatures newest-first; this is not a pending-order feed.
- [Solana getTransaction](https://solana.com/docs/rpc/http/gettransaction) and
  [versioned transactions](https://solana.com/docs/core/transactions/versioned-transactions)
  specify confirmed metadata and version-1 compatibility. Requests use
  `maxSupportedTransactionVersion: 1`, verified against the mainnet fixture.
- [Pump's pinned IDL](https://github.com/pump-fun/pump-public-docs/blob/8cda1fa30ea658b20909d8aedf002047119388d2/idl/pump_amm.json)
  and [Raydium's pinned swap implementation](https://github.com/raydium-io/raydium-cp-swap/tree/b3187ae53a1b95a201f855a59024a12ca8f5b51a/programs/cp-swap/src/instructions)
  define program-specific instruction identities and account roles.
- [Bailey et al., The Probability of Backtest Overfitting](https://scholarworks.wmich.edu/math_pubs/42/)
  motivates registering a small set of hypotheses and preserving later evaluation
  periods rather than searching thresholds on the recent losses. The observer
  does not calculate PBO or claim that this paper validates whale-following.

## Prospective cost-normalized momentum panel

The profitability investigation on November 10 found no demonstrated cheaper
supported alternative route among the returned public pool metadata. Only two
observed shortlist pools had verified executable fees, and neither met the
existing signal gates during the inspected window. The first eight labeled
post-release whale outcomes were net negative; their measured price moves were
small compared with approximately 136–383 bps of modeled round-trip costs.
This evidence does not justify relaxing production entry gates or declaring a
whale signal profitable.

`research/policy_panel/registration.json` fixes a separate experiment before
collection: does genuine trailing 300-second USD momentum greater than the
current modeled round-trip cost predict positive **900-second** future net
returns? The 300/3600-second forward horizons and 60-second momentum feature are
diagnostics. The panel uses the first broadly eligible observation on a common
pool/token/horizon clock, a fixed hypothetical $100 purchase, verified fees,
fresh affirmative security and the existing execution-cost assumptions. Native
`research_policy` classifications also record current signal eligibility before
and after the cost gate, separately from the actual-size planner output. Broad
controls do not need to pass momentum or profit-floor gates; otherwise rejected
opportunities and the cost gate's opportunity cost would disappear from the data.

Only observations after the persisted registration cutoff create history or
samples. Missing lookback history stays unknown. Lookbacks use genuine source
times and record their actual span. Endpoints use the first fresh executable
quote received from the nominal horizon through two seconds later. A source
timestamp may precede the horizon if the quote is still at most 3.5 seconds old;
future or regressed observations are rejected. This is a distinct available-quote
estimand: the original whale study's stricter endpoint labels are unchanged.
Missing exits, shortlist removal, source gaps and release boundaries remain
explicit. Cohorts and horizons overlap and cannot be counted as independent tests.

The optional `--policy-panel` flag runs a bounded native arithmetic helper with
no network or trading functions. Its outputs and executable hash are journaled
before application, then replayed without rerunning historical classifications
through a newer model. The panel reuses existing quotes and does not request
additional RPC reads, extend market followups or speed up the polling loop.
Helper-only quotes can mark existing samples but cannot authorize new entries.
All prior portfolio history and whale results are retained. A separate atomic
panel checkpoint preserves its registration and counts if older observer code
drops the new fields during rollback. Recovery stops explicitly if retention
has removed the anchor's replay cursor; it never silently starts a new trial.
The deployed service has a 40 GiB research storage ceiling with seven-day daily
file retention. Initial measured collection rates projected about 10.5–28.3 GiB
per week, above the CLI's unchanged 4 GiB default; the deployment host had about
70 GB free. This budget includes both checkpoints and publication temporaries.
Rates can change, so hitting the ceiling still stops collection explicitly;
the collector never prunes extra observations merely to fit the byte budget.
The service's 2 GiB memory ceiling covers the measured journal-ID index load:
at a sustained 14 records/second, a seven-day index plus conservative pruning
overhead was estimated at roughly 1.55–1.65 GiB. This is a workload estimate,
not a bound for a larger candidate universe. Disk, memory and record rates need
continued monitoring. Resource-only rollouts preserve `WHALE_RELEASE_REVISION`
when all runtime files match, and record the unit revision separately in
`WHALE_CONFIG_REVISION`, so changing a budget does not restart the experiment.

These fixed-horizon outcomes are **not** a replay of stops, security exits,
partial sales, runners, cash limits or cooldowns. The engine's 900-second setting
is a ratchet age, not a compulsory exit. A profitable portfolio strategy still
requires a realizable policy and untouched future paper validation. Pilot results
may guide further research but cannot establish profitability. Confirmatory
matching, dependence-aware uncertainty, execution stresses, missingness
sensitivity and an analysis date must be locked before examining a holdout.
The registration preserves failed trials instead of stopping at the first
positive-looking result.

[Gârleanu–Pedersen](https://www.nber.org/papers/w15205) model costs together with
signal persistence; [Novy-Marx–Velikov](https://mysimon.rochester.edu/novy-marx/research/ToAatTC.pdf)
show how transaction costs and turnover change apparent anomaly profits.
[Bailey et al.](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf) explain
the danger of repeated strategy selection. These are reasons for the experiment's
design, not proof of Solana alpha or calibration of its chosen horizons.

```sh
cargo build --release --manifest-path rust_core/Cargo.toml --bin research_policy
python3 -m unittest discover -s research/policy_panel/tests -v
python3 -m research.whale_flow.collector --root "$PWD" --policy-panel
python3 -m research.policy_panel.report --data-dir data/whale-research
```

## Universe coverage and observable entry features

A November 10 read-only scan of Raydium's official top-100 Standard pools by
liquidity and 24-hour volume found eligible CPMM identities absent from the
successful existing discovery responses. Security checks excluded several of
these tokens. PURPE passed the existing checks at the observation time, and the
native oracle verified a 25 bps fee and about $347,259 of execution liquidity.
Its indexed five-minute activity was zero, so this was evidence of missing
universe coverage, not a trading recommendation or demonstrated signal.

Discovery now adds those two bounded Raydium pages, retains at most 30 exact
CPMM pool identities with a WSOL/USDC counter-mint, and retrieves their actual
five-minute/hourly fields through one DexScreener pair lookup. Both pool and
mint identities must agree between sources. The existing $120,000–$2.5 million
liquidity bounds, token deduplication, security verification, observed-fee
requirements and entry gates remain in force. Raydium's 24-hour volume ranks
metadata candidates only; it never substitutes for five-minute activity or an
hourly return. Provider responses are limited to 2 MiB. The official
[Raydium API types](https://github.com/raydium-io/raydium-sdk-V2/blob/master/src/api/type.ts)
and [DexScreener API reference](https://docs.dexscreener.com/api/reference)
define the separate metadata and market-data roles.

Unindexed Geyser account-write hits prioritize pools for observation. They no
longer manufacture a +4% hourly trend, five-minute buy/sell counts, USD price or
liquidity. These unavailable candidate fields remain zero and cannot satisfy the
positive activity/trend gates. Coherent on-chain observations can supply actual
marks and depth, while later indexed data can supply the missing activity and
trend. A financial regression verifies both the initial veto and admission once
valid indexed observations arrive.

Token-2022 decoding now uses an explicit extension policy. Valid mint
MetadataPointer/TokenMetadata and vault ImmutableOwner are supported; metadata
has strict Borsh length, UTF-8, count and trailing-byte validation. Hooks,
nontransferable tokens, permanent delegates, pausable tokens, unknown extensions
and other unmodeled transfer behavior cannot authorize execution, even if an
external security summary passes. A metadata update authority remains permitted
because it is not a mint or freeze authority. These rules follow pinned
[Token-2022 extension definitions](https://github.com/solana-program/token-2022/tree/f803823e3b4807b1387d67fba3185678eda4dd07/interface/src/extension)
and the [TokenMetadata layout](https://github.com/solana-program/token-metadata/blob/c6fa3f8ff6ba90d27697039f6ea6a199cbfa5b2b/interface/src/state.rs).
The guard changes execution eligibility, not modeled fees or signal thresholds.

## Offline matched-control analysis

`research.policy_panel.analysis` applies the existing registration's primary
900-second matching rule to immutable start/outcome events. Qualifying starts
are paired chronologically with the nearest unused nonqualifying start from the
same pool/token, UTC entry hour, exact observed fee and 25 bps flat-cost bucket.
Assignments use entry information only. Unknown histories, unmatched starts,
missing endpoints, open/overdue samples and orphan outcomes remain visible;
missing controls are never replaced using their subsequent returns. Releases
and registration cutoffs are analyzed separately. Open matching hours are
provisional because later starts may change the nearest available control.

The November 10 review of segment 4's first full UTC entry hour (12:00–13:00)
found eleven primary 900-second starts with eleven priced endpoints. None
qualified for the registered 300-second momentum signal. Ten nonqualifying
starts averaged -$3.076 in modeled net P&L per $100; the one with unknown
history returned -$1.39. All were negative, and no matched pair existed. An
independent calculation reproduced all 47 entry/flat-cost calculations and 43
priced outcomes across the three horizons in the exported snapshot. This checks
the recorded arithmetic, not completeness of the filtered export or original
lookback/first-quote selection. The 300-second diagnostic had 32 priced endpoints
and one missing endpoint. A follow-up restricted to the three previously pending
3600-second comparisons closed at -$3.22, -$4.47 and -$1.80 per $100. An independent
calculation reproduced each result and verified the original starts and outcomes
were unchanged. All 46 priced outcomes were negative; one endpoint remains
missing and none are pending. These are opportunity comparisons, not funded
trading returns.

The reader freezes file byte ranges without locking, repairing or pruning the
live journal. It rejects conflicting duplicates, changed entry facts and input
limit overruns; an incomplete final JSONL line is counted explicitly. Supplied
files can still omit entire samples, so no-orphan output is not proof of complete
coverage. Results are descriptive pilot evidence, not significance tests or a
portfolio backtest. Use an export's original capture time when analyzing it:

```sh
python3 -m research.policy_panel.analysis --data-dir data/whale-research
python3 -m research.policy_panel.analysis --journal /path/to/frozen-events.jsonl --as-of-epoch CAPTURE_EPOCH
```

## Measured signal horizons and quote availability

The November 10 availability audit initially observed a 3.145-second warm mixed
batch versus 78 milliseconds for one cached pool. That comparison did not isolate
metadata cost. A subsequent cached-only shadow probe still took a median 3.102
seconds per cycle and produced no valid 10–11-second momentum measurements. A
native per-endpoint probe identified the delay: the configured endpoint returned
HTTP403 after 3.068 seconds on both attempts, while the existing fallback returned
the same coherent 38-account requests in 43–46 milliseconds, including an
advancing `minContextSlot`. Local FX snapshot reads took a median 1.27 milliseconds.
The configured `SOLANA_RPC_URL` took precedence over the available API key; no
credentials or provider URLs were published by the probes.

Native RPC routing now applies a shared 300-second cooldown to explicit HTTP401
or HTTP403 responses, matching the observer's authorization-error policy. The
last endpoint that passed the existing response/context/account-count validation
becomes preferred. A healthy fallback can remain preferred after the primary's
cooldown expires; the primary becomes eligible when that fallback fails. Unknown
or recovering endpoints have one probe in flight across workers, and no routing
lock spans HTTP. There are no extra health-check requests, and other failures do
not acquire an authorization cooldown. Sanitized timing distinguishes the total
snapshot call from its accepted endpoint's request. The successful request's
actual start time still determines reserve age.

A repeat read-only shadow run used the full current 16-candidate set and
completed all 30 cycles. Median cycle time was 40.30 milliseconds, with starts
1.50027 seconds apart; each cached snapshot used one accepted fallback attempt.
CYBERLEEK, FLOAT and PURPE each returned 29 fresh quotes out of 30 cycles, with
median age 0.764 seconds and maximum 1.602 seconds. One unavailable or invalid
local FX snapshot suppressed WSOL quotes; the USDC quote remained independent.
Valid 10–11-second momentum appeared on 17 of 22 post-warmup deliveries per WSOL
pool, versus zero of 21 in the earlier cached-only run. The remaining gaps stayed
unknown. The probe preserved legacy candidate provenance, service PIDs, trading
balances and history. This measures data availability, not trading profitability.

The deployed one-minute audit still saw quote gaps up to 12.33 seconds. A
separate 18-request native probe isolated a plausible cause: the same 38-account
batch succeeded on all six unconstrained reads and all six reads requiring a
newer slot than the published quote, but failed on all six reads requiring a
slot newer than the live WebSocket slot. Those failures were RPC `-32016`
(minimum context slot not reached), not another three-second authorization
delay. The probe's WebSocket slot was a diagnostic stress constraint; it did not
observe the daemon's private account watermark or establish the cause of every
earlier gap. The [official RPC contract](https://solana.com/docs/rpc/http/getmultipleaccounts)
and [Agave bank-selection implementation](https://github.com/anza-xyz/agave/blob/v3.1.8/rpc/src/rpc.rs)
explain this response without implying finality for processed data.

RPC batches now request the minimum of their pools' individual slot requirements
and validate each pool against its own frozen requirement. An advanced update
in one pool cannot suppress an otherwise valid quieter pool. Both vaults, the
pool and any CPMM fee config remain in one coherent response, within the same
100-key request limit; no additional requests or immediate retries are added.
At commit, the RPC quote must also strictly exceed the current rolling and
required-account slots. Those checks and the state update share one critical
section, closing preexisting races with concurrent same-slot RPCs and newly
received partial pushes. Push observations retain their transaction-based
same-slot behavior. A genuinely newer shared config still blocks every
dependent pool, and a hot pool can remain unavailable until the RPC catches up.
RPC telemetry reports fixed failure categories and numeric protocol/slot fields,
never provider messages or credentials. A successful batch response does not
mean every pool passed its individual checks; quote coverage is measured
separately.

Metadata hydration also runs in the existing discovery cycle; the candidate
quote worker snapshots cached identities independently. This removes an
independent source of blocking; the endpoint probe attributed the measured delay
to HTTP403.
Unsupported or transiently unavailable metadata remains retryable on later
discovery passes. Held positions and standalone research helpers keep immediate
metadata bootstrap. Coherent account groups, verified fees, actual request/FX
timestamps and the 3.5-second admission bound are preserved.

Candidate refresh uses its existing 1.5-second period from start to start when
work fits; an overrun waits a full additional period without catch-up requests.
Held-position refresh retains its completion-plus-400ms schedule. This timing
also matters for measured returns: regular 1.58-second observations cannot supply
a reference 10–11 seconds old, whereas a 1.5-second cadence supplies a 10.5-second
reference. Actual network/FX gaps can still make the measurement unavailable.

The old entry impulse mixed an up-to-five-minute drift with a variable short
return. New entries require an explicit `momentum_10s` observation, recording
its return, reference timestamp and actual 10–11-second span. The one-second
reference tolerance is a measurement convention, not calibrated alpha. Price
history uses the older reserve/FX observation time; missing, regressed or sparse
history remains unknown. Separate `entry_flow_confirmed` preserves the existing
flow/reversal veto. Unknown momentum cannot open a trade but does not prevent a
priced exit or a broad research control. The legacy `m5_chg_pct` is diagnostic
only. Entry diagnostics retain the validated measurement.

Candidates carry explicit `discovery_source` provenance. An indexed zero return
no longer incorrectly selects the unindexed Geyser flow branch. Unknown legacy
provenance uses conservative unindexed handling. Signal thresholds and costs
remain unchanged. The existing security pass renews safe approvals after 30
seconds of reuse, ahead of their unchanged 60-second admission expiry. A failed
renewal blocks entry; hard-denial cache behavior is unchanged. A sufficiently
slow whole discovery/provider cycle can still exhaust this renewal headroom.

## Exploratory delayed-execution replay

`research.event_momentum.replay` evaluates a declared historical alternative
using frozen native policy inputs. It verifies that the original panel's start
identities and entry facts replay exactly, and leaves that experiment untouched.
The alternative requires an observed false-to-true cost-normalized 300-second
crossing, then a one-second delay and a newer executable quote. Its first
eligible revalidation cancels if momentum is false or unknown; an unfilled
intent expires after five seconds. These delays are assumptions, not measured
transaction latency. Startup/unknown-to-true observations are not crossings.

The model starts with $10,000 cash, books $100 plus fees per entry, reserves
pending-order cash/capacity, allows at most three orders/positions and prevents
overlapping exposure to the same token across pools. Full exits are requested
after 900 seconds or an observed fresh security failure, then wait at least one
second and for a newer executable quote. Missing exits retain positions and
occupied cash; stale terminal equity remains unknown. Security exits use the
existing cost formula with a declared 65bps modeled stress because the native
input capture lacks contemporaneous SOL sensor data. This is not a bound on
actual slippage. Zero-proceeds floor cases remain unresolved. A release change
halts new activity and retains open exposure instead of resetting capital.

The report separates closed-trade net P&L from realized entry fees on open
positions and hypothetical terminal liquidation value. It does not interpolate
stops/runners, establish complete security coverage after delisting, or simulate
reserve feedback from its own fills. On the immutable 09:40 UTC capture, all 29
original starts replayed exactly across 7,124 native batches; the 50 qualifying
receipts were unarmed, with no observed crossing or executed trade. This is a
feasibility diagnostic, not untouched validation or proof of profitability.
A prospective comparison still requires persistent quote/security coverage for
its held positions and controls with the same delayed execution policy.

```sh
python3 -m unittest discover -s research/event_momentum/tests -v
python3 -m research.event_momentum.replay /path/to/frozen-native-input-capture.jsonl
```

## Existing Hyperliquid order-book research

`research.hl_book.recorder` optionally journals the SOL L2 mirror already
written by the streamer at `/dev/shm/q5_live_l2_books.json`. It reads a local
file and creates a new private output file. It opens no network connection and
sends no orders. Neither service starts this recorder automatically. Collection
is bounded to one hour and 64MiB, with a reserved final integrity record. Decimal
prices/sizes, aggregate order counts, source timestamps, local mirror timestamps
and collector clocks are retained. Repeated books reference their original hash;
gaps, stale data, clock regressions and invalid input remain visible. Polling an
overwritten mirror cannot recover every publisher update.
Recorder v2 tracks collector clocks even when a read fails, keeps malformed
deeply nested input as a sanitized error observation, and distinguishes written
polls from an attempted final poll rejected by the output-size limit. The
original v1 capture remains unchanged and is supported by the offline reader.

```sh
python3 -m research.hl_book.recorder --output /path/to/new-book-capture.jsonl \
  --duration-seconds 3600 --poll-seconds 0.25
python3 -m research.hl_book.analyzer /path/to/completed-book-capture.jsonl \
  --output /path/to/new-quote-report.json
python3 -m unittest discover -s research/hl_book/tests -v
```

The offline analyzer checks an immutable regular file, record sequence, raw book
hashes and final integrity/counter record. An unfinished frozen prefix requires
`--allow-incomplete`; a corrupt final record is never treated as a valid prefix.
Inputs, run length and analysis work are bounded. The report identifies its
input, method and source hashes, and never overwrites an earlier result.

The first exploratory method uses a 60-second common clock, holding horizons of
1/5/30/60 seconds, the signs of top-level and five-level quantity imbalance, and
always-long/always-short baselines. Every case is retained. Entry and exit quote
comparisons each wait an assumed one-second outbound delay; timestamps remain
causal and the first invalid endpoint cannot be replaced by a later favorable
quote. Failed/invalid polls between a grid time and its first distinct decision
book invalidate that decision; good duplicate polls are not new decisions. This
conservative eligibility interpretation was documented separately before return
inspection. Missing coverage, insufficient displayed depth and unknown funding
across an hourly boundary remain excluded with explicit counts. Reported means
condition on labeled windows, so these exclusions cannot be treated as zero
losses. Shared observations and overlapping horizons are dependent.

In the first frozen 10:47–11:00 UTC prefix on November 10, all eight imbalance
scenario/horizon means were negative after modeled taker fees. The 1-second
means were -9.44bps and -9.00bps; the 60-second means were -13.87bps and -13.14bps
for top-level and five-level imbalance respectively. Each case had only 6–12
labeled windows from 14 scheduled decisions. These small, conditional quote
comparisons provide no reason to activate either signal or tune a winning
horizon on the same data. They are not executed trades or portfolio P&L.

The proposed whale strategy first needs an economic test. A large aggregated
price level does not identify one trader, a pending private order or our queue
position. At a one-tick spread, improving the best bid by one tick reaches the
ask; a passive order cannot acquire that price without crossing. A deeper wall
can still leave better-priced orders ahead. Hyperliquid documents
[price-time priority](https://hyperliquid.gitbook.io/hyperliquid-docs/hypercore/order-book)
and asset-dependent [tick/lot constraints](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/tick-and-lot-size).
Current [priority-fee rules](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/priority-fees)
qualify a simple FIFO model: ALO priority can reorder the newest 400ms of a price
level's queue, and its fee is charged on placement even if the order never fills.
The official order-book server uses `RawBookDiff::New.insertBefore` to preserve
that order. Existing taker quote benchmarks assume no purchased priority and do
not infer any associated latency benefit. A future passive replay must model
these insertion rules and costs explicitly.

The [ordinary perpetual base fee schedule](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees)
lists 4.5bps taker and 1.5bps maker per fill. A taker round trip therefore starts
with approximately 9bps in fees before spread, movement during execution and
funding. No account discounts or rebates are assumed. Costs need subcent
precision here; the Solana CPMM/Jito model and its cent rounding do not apply.
[Gould and Bonart](https://arxiv.org/abs/1512.03492) motivate testing queue
imbalance as a next-price-move predictor in their Nasdaq sample; they do not
establish profitable SOL trades. Passive fill probabilities and adverse
selection require richer order-event data and a separately validated execution
model. A quote-price benchmark must not label book touches or disappearing
liquidity as fills.

`research.hl_book.momentum` is a separate exploratory test of the previously
declared long-only 300-second cost-normalized momentum hypothesis with a
900-second holding horizon. Its full frozen proposal is embedded with hash
`9585420ae93680d26c2a78f992252cc0ef981b07fbaa4be5efdd6d33d921b5b2`.
The report retains that proposal verbatim and separately states implementation
status. A fixed minute clock begins after five minutes of warmup. Prior returns
use actual source references 300–301.5 seconds old; the cost threshold includes
the displayed spread and both base taker fees. The first post-delay entry quote
must still qualify or the entry is cancelled. The broad long control has the
same quote, depth, delay, holding-period and fee rules, without the momentum gate.
Common eligible sets and identical same-clock quote outcomes are reported as
correctness checks, never incremental alpha.

Ordinary gaps inside a lookback or fixed holding interval can preserve an
endpoint-only comparison. Their counts, maximum observed intervals and missing
tails remain visible. Clock, identity and opaque invalid-payload faults keep
affected results unknown. No intraperiod stop, drawdown, liquidation or continuous
fill availability is inferred. An unresolved exit retains its entry quantity and
fee in the report; it is not a zero loss or released portfolio capital. Crossing
an hourly funding boundary leaves the total net return unknown. Overlapping
minute-grid alternatives cannot be added into a portfolio return.

The lower fee hurdle makes this a testable hypothesis, not an established edge.
Even a full hour permits at most three nonoverlapping 15-minute holding periods
after warmup, before exclusions. Neither this screen nor a positive conditional
mean would establish a profitable strategy. It remains offline and opens no
position or network connection.

```sh
python3 -m research.hl_book.momentum /path/to/completed-book-capture.jsonl \
  --output /path/to/new-momentum-report.json
```

`research.hl_book.followup` resolves only the original study's unmatured
endpoints from a second completed capture. It preserves all original decisions,
entries and reports, includes all 14 eligible control tails and four candidate
tails, and writes a separate supplemental report. The frozen design, original
report, launch record and both completed captures must match their pinned
identities. Capture gaps, invalid first endpoints, insufficient depth and unknown
funding remain explicit. Follow-up observations and the second standalone study
share data and cannot be counted as independent trades.

The second fixed capture (November 10, 11:47:33–12:47:33 UTC) again produced
negative mean returns for all eight imbalance configurations, ranging from
-8.28 to -9.32bps after modeled fees. Its slower momentum screen had four
labeled outcomes averaging -20.22bps and one unmatured tail. All four labeled
intervals overlap, so their count must not be interpreted as four independent
trades. Independent arithmetic checks covered every labeled selected endpoint.

The separately registered first-capture follow-up included all 14 control tails
and four candidate tails. All four new candidate labels were positive, improving
that capture's mean from -28.97bps across seven labels to -14.40bps across eleven.
Two original funding-unknown candidates remain excluded. First-capture controls
increased from 23 to 33 labels, averaging -2.31bps; five unresolved endpoints and
eight funding-unknown outcomes remain explicit. An independent raw-record audit
verified preserved starts, first-candidate selection, fees and denominators.
Neither experiment establishes a profitable strategy or activates trading.

`research.hl_book.followup_bc` closes the second capture's separately frozen
inventory using a final 15-minute capture. It preserves all 55 original starts
and considers only 11 control tails plus the single candidate tail. Its own
plan and launch hashes are checked without rewriting the first follow-up's
provenance. Four exit windows fall in the gap between captures and cannot be
recovered by choosing a later quote. This finite follow-up creates no new
strategy starts.

The final follow-up resolved candidate 57 at +9.75bps, leaving five second-capture
candidate labels with a mean of -14.23bps. Controls have 31 labels averaging
-3.65bps, ten funding-unknown outcomes and six unresolved exits (four capture
gaps and two depth failures). The first shallow exit for control 55 was retained
without retry. Independent raw-JSON reconstruction checked all 12 follow-up
endpoints, and a separate cohort calculation checked every reported denominator.
These results remain overlapping quote comparisons, not portfolio returns.
Mean gross quote returns also remained negative: -5.40bps for the first capture
and -5.23bps for the second. Removing fees alone would not repair these observed
candidate results. Further threshold tuning on these samples is not justified.
A future execution study would need separately registered measurement of net
markouts at measured receipt/decision/execution latency, verified fees and funding,
and adequate order/trade-event coverage across distinct chronological sessions.
Passive execution additionally needs independently validated queue and fill evidence.

## Weekly spot momentum pilot

`research.weekly_momentum` is a separate offline study of lower turnover. The
[frozen registration](research/weekly_momentum/registration.json) selects one
SOLUSDT spot rule before retrieving historical prices: a positive prior weekly
return targets long, otherwise cash. Monday 00:00 UTC decisions use only the
completed week's hourly closes; modeled execution occurs at Monday 01:00's open.
Positions retain their units across consecutive long targets. A single funded
ledger pays fees on transitions and on predetermined terminal liquidation.

[Liu and Tsyvinski](https://www.nber.org/papers/w24877) motivate testing weekly
crypto momentum; their assets and sample do not validate this SOL sign rule.
Official [Binance public archives](https://github.com/binance/binance-public-data)
provide the hourly spot candles, raw checksum files and the documented 2025
timestamp-unit change. Downloading these public research files creates no account
or exchange connection for trading. The downloader preserves all 71 monthly
archives from December 2020 through October 2026, or reports an explicit failure;
the evaluator requires the complete hourly grid and validates prices and volumes.

Separate hypothetical 10,000 USDT ledgers cover 2021–2023 and January 2024–October
2026. Cash and buy-and-hold use identical clocks, capital and costs. Both a base
scenario (10bps fee plus 5bps adverse price adjustment per fill) and a stress
scenario (10bps plus 25bps) are reported without parameter selection. These are
declared cost scenarios, not reconstructed historical fees or guaranteed slippage
bounds. Final liquidation uses the predetermined final included hour's open,
never its later closing price. Reports retain every decision, modeled transition,
annual subdivision, complete/partial weekly interval and sampled drawdown.

The later period is historical validation, not untouched prospective evidence.
Today's surviving asset selection, missing historical depth/lot rules and assumed
execution limit its interpretation. USDT is the accounting unit, not guaranteed
USD. No perpetual funding, AMM execution, leverage or actual fills are inferred.
Neither service runs this study or activates its strategy automatically.

```sh
python3 -m research.weekly_momentum.download \
  --registration research/weekly_momentum/registration.json \
  --output-dir /path/to/new-archive-directory
python3 -m research.weekly_momentum.backtest /path/to/archive-directory/manifest.json \
  --registration research/weekly_momentum/registration.json \
  --output /path/to/new-weekly-report.json
python3 -m unittest discover -s research/weekly_momentum/tests -v
```

The original strict archive check failed before producing returns: 18 hourly
rows were missing and six had noncanonical closing timestamps. Matching official
daily archives recovered none of the missing hours. The original registration,
raw archives and failed validation remain preserved. A separately frozen
[coverage amendment](research/weekly_momentum/coverage_amendment.json), declared
before performance inspection, permits only this exact missing/quarantined
inventory against the original manifest hash. It changes no signal, date, cost,
position or terminal rule. Strict full-grid validation remains the default.

In amended mode all potential signal references, trade times and daily calendar
marks must still exist, regardless of whether a later signal targets cash. The
six malformed rows are discarded whole; no timestamp or price is repaired.
Units and exposure continue through missing interior hours. Cash equity remains
known, while held-position equity is explicitly unknown. Hourly drawdown uses
observed marks and is only a lower bound on full-path loss magnitude. Period and
weekly/yearly reports retain path-completeness flags. Use the explicit amendment
only for this pinned study:

```sh
python3 -m research.weekly_momentum.backtest /path/to/original-archive-directory/manifest.json \
  --registration research/weekly_momentum/registration.json \
  --coverage-amendment research/weekly_momentum/coverage_amendment.json \
  --output /path/to/new-amended-weekly-report.json
```

The November 10 historical pilot **failed its promotion rule**. In the later
January 2024–October 2026 period, the weekly rule returned -58.63% under base
costs and -64.89% under stress costs, versus -6.61% and -6.98% for buy-and-hold.
The rule completed 41 hypothetical round trips; its base daily sampled maximum
drawdown was 73.51%. This period has no missing hourly marks. An independent
CSV reader and funded-ledger calculation reproduced all twelve period/cost/policy
cases and 96,136 field comparisons.

| Historical period | Weekly base | Weekly stress | Buy-and-hold base | Buy-and-hold stress |
| --- | ---: | ---: | ---: | ---: |
| 2021–2023 development | +9,284.56% | +8,124.07% | +4,412.98% | +4,394.97% |
| January 2024–October 2026 later history | -58.63% | -64.89% | -6.61% | -6.98% |

The development result is dominated by SOL's early market episode and did not
persist: its base 2022 subdivision lost 49.21%, and development has 17 unknown
held-equity hourly marks. No strategy activation, threshold change or reinterpretation
of these historical partitions as prospective proof follows from the results.
The failed original data check and the amended analysis are both retained.

## Conditional spot/perpetual carry study

`research.carry_bounds.evaluator` tests one frozen October 2026 SOL spot-long,
equal-quantity perpetual-short hypothesis offline. Its [registration](research/carry_bounds/registration.json)
and [pilot summary](research/carry_bounds/pilot_summary.json) retain the assumptions
and result identities. [BIS research on BTC/ETH
carry](https://www.bis.org/publications/working-paper-1087-crypto-carry) motivates
examining the price difference while accounting for margin and liquidation risk;
it does not establish a SOL edge. The pilot reserves 2,500 of 10,000 USDT for
spot and 7,500 for a separate perpetual wallet, with constant matched quantity,
four actual-notional fees and adverse execution prices. Spot gains cannot rescue
the short wallet, and short notional is never treated as cash proceeds.

Exact funding-history and instrument-identity requests returned HTTP 451.
The retained official funding archive has no settlement mark price, unlike the
documented [funding-history response](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data#get-funding-rate-history).
The separate conditional study assumes the archive's charge semantics and bounds
each payment with every intersecting hourly mark range. Negative rates reverse
the range endpoints. Boundary ambiguity, cadence failures and missing required
mark coverage prevent total bounds; they are never assigned zero. Margin bounds
credit positive funding only after its latest possible settlement and debit
negative funding as soon as it could occur.

Source and synthetic-test hashes are frozen before actual-data evaluation.
All raw hashes, failed responses and unverified assumptions remain in the output.
Even a positive conditional interval would not verify fills, historical fees,
instrument identity or liquidation survival. The evaluator sends no requests or
orders and cannot activate trading. It is specific to the pinned local pilot
artifacts and requires the separate reviewed freeze receipt:

```sh
python3 -m unittest discover -s research/carry_bounds/tests -v
python3 -m research.carry_bounds.evaluator validate --freeze /path/to/reviewed-freeze.json
python3 -m research.carry_bounds.evaluator evaluate --freeze /path/to/reviewed-freeze.json
```

The frozen October pilot failed even the optimistic conditional bound:

| Cost scenario | Funding interval (USDT) | Net interval (USDT) | Return on full 10,000 USDT |
| --- | ---: | ---: | ---: |
| Base | +8.07357 to +8.20551 | -2.15605 to -2.02411 | -0.02156% to -0.02024% |
| Stress | +8.05746 to +8.18914 | -22.42513 to -22.29346 | -0.22425% to -0.22293% |

Base raw basis P&L was +1.05747 USDT, against 4.51443 adverse-price drag and
6.77266 fees. All 92 held funding records were included. The 743 required holding
mark hours are complete; the unused hourly trade corroboration archive lacks
October 28's 24 hours. Exact endpoint minute prices and funding/margin mark
ranges do not use that missing dataset. The next post-exit funding event remains
an explicit assumed continuation of the last interval, not an observed record.
Neither scenario breached the declared margin stress, which does not certify
historical liquidation survival. Both negative upper bounds reject this fixed
pilot's economics under its stated conditions; no trading is activated.
An independent raw-archive reader reproduced all exact components and funding
events, and all 1,486 scenario-hour margin records, without importing the evaluator.

The uncertainty in the base funding interval is only 0.13194 USDT, versus a
2.02411 USDT optimistic loss; recovering an exact mark inside that interval
cannot change the pilot's rejection. The already declared 12-month replication
could characterize the unchanged policy across all months, but cannot resolve
archive semantics or verify execution. Source feasibility is therefore the next
research priority. This does not advance the failed pilot into prospective
strategy confirmation, reduce costs after seeing results, or authorize trades.

## BTC daily SMA200 historical study

`research.btc_trend` tests one separate unlevered BTCUSDT spot rule with a
[frozen registration](research/btc_trend/registration.json). At each UTC midnight,
it compares the just-completed daily close with the arithmetic mean of the last
200 daily closes. The target is long only when the close is strictly above that
mean; equality selects cash. A target change executes at the following 01:00
hourly-open proxy with adverse costs. Consecutive long targets retain units.

[Gerritsen et al.](https://dirkgerritsen.nl/uploads/gerritsen_et_al_2020_bitcoin_trading_rules.pdf)
document this conventional rule and a long-only variant. Their reported
MA1–200 Sharpe advantage over buy-and-hold was not statistically significant,
and their results omitted transaction costs. This motivates a fixed test, not
a claim of net alpha. BTC and this rule were selected after the earlier SOL
failures; known history and survivor selection remain limitations.

The 2019–2021 and January 2022–October 2026 periods each start with 10,000 USDT
and have identically costed cash and buy-and-hold controls. Base costs are 10bps
fees plus 5bps adverse prices per fill; stress uses 10bps plus 25bps. The study
reports all twelve cases, all calendar subdivisions, turnover, exposure and
sampled drawdown. It neither fits the lookback nor chooses dates from outcomes.

All possible signal, execution and reporting references must validate before
any signals or returns are calculated, even on days that would select cash.
Noncritical missing intraday marks retain occupied capital and unknown held
equity. Terminal liquidation uses the predetermined final 23:00 OPEN, never its
later close. Archive checksums, bounded reads, source freezes and independent
ledger reconciliation support reproducibility. Historical commissions, lot
filters, executable quotes and fills remain unverified.

Positive later-period net P&L under both cost scenarios is a historical screening
criterion. It permits consideration of a separately registered prospective
paper study and does not establish future profit, benchmark superiority or goal
completion. No strategy activation follows automatically from this module.

The original v2 coverage check failed before any return calculation: 101
verified monthly archives contained 87 missing hours and ten noncanonical close
timestamps. Only the 2021-08-13 01:00 execution hour was mandatory and unusable;
its close timestamp is 999ms early. The later period passes coverage, but the
registered joint veto blocks both periods. A separately frozen daily-archive
recovery attempt returned the same timestamp and failed. The original inputs,
failed [coverage summary](research/btc_trend/coverage_summary.json), and unchanged
economic rules are retained. This is a data failure, not evidence of a losing
BTC strategy.

A [separate amendment](research/btc_trend/execution_reference_amendment.json),
frozen before fetching additional data or calculating any returns, verified the
same scheduled OPEN against the canonical 01:00 one-minute record. The prices
agree exactly. This reference can supply that execution only; the original hour
remains quarantined for valuation. All 87 missing hours and ten quarantines
remain in the evidence. The default original path still fails coverage; only the
explicit amendment enables the jointly validated study.

The amended [results summary](research/btc_trend/results_summary.json) passes the
registered historical screen. Values below are cumulative net returns from
separate 10,000 USDT portfolios, not annualized returns:

| Period | SMA200 base | SMA200 stress | Buy-and-hold base | Buy-and-hold stress |
| --- | ---: | ---: | ---: | ---: |
| 2019–2021 | +225.95% | +208.20% | +1,147.64% | +1,142.66% |
| January 2022–October 2026 | +226.26% | +204.81% | +65.71% | +65.05% |

Cash returns zero in all cases. The later SMA200 portfolio has 17 round trips,
only six profitable, and 52.52% exposure. Base sampled hourly drawdown is 32.07%
(33.42% stress); the 2019–2021 drawdown is 65.89% (67.10% stress). The later base
calendar returns are 0% in 2022, +87.19% in 2023, +80.79% in 2024, -13.44% in
2025 and +11.37% through the fixed October 2026 terminal. The stress loss in 2025
is 16.33%. A few large trends drive the aggregate result; the earlier period
substantially trails buy-and-hold. There are still 47 unknown held-equity hours
in development and two in the later period, so sampled drawdown understates any
larger loss hidden in missing or intrahour observations.

All 65 synthetic tests passed. An independently written raw reader and ledger
saved its actual results before reading the main report, then reconciled all
twelve cases across 293,106 field comparisons. The summary links the frozen
inputs, complete results and audit receipts. This is a costed historical
candidate for prospective paper testing, with no production activation or
claim of future profit. The rule and costs remain unchanged after evaluation.

Prospective execution remains a separate step. Binance's [archive
documentation](https://github.com/binance/binance-public-data) publishes daily
files the following day and monthly files on the first Monday, with no promised
delivery before this rule's decision or execution times. Files may also be
corrected later. These archives can support a frozen future-period evaluation
after publication, but cannot establish contemporaneous decisions or executable
bid/ask quotes. The next paper harness must retain actual receipt times,
decision deadlines, quote size, missing events and occupied capital. Live-feed
access, applicable fees and quantity filters need verification before connecting
it. No denied API route has been retried or bypassed for this study.

The proposed next observation is 90 days, with an operational report after 30
days and all six strategy/control/cost ledgers retained. These are reporting
checkpoints, not guarantees of enough trades or profitability thresholds. Start
and end times must be frozen after source feasibility is established and before
collecting outcomes. A short pilot may contain few position changes. No new
lookback, buffer, cost reduction or exit rule is justified by these results.

## Offline preparation for BTC paper testing

`research.btc_paper` implements a separate deterministic replay and durable
event journal under a [fixed offline protocol](research/btc_paper/protocol.json).
It preserves the SMA200 signal, independent 10,000 USDT portfolios, and the six
strategy/control/cost combinations. Its reference is the first observed trade
in a fixed window, which is not proof of the exchange's first trade, an hourly
OPEN or our fill. The historical module and results remain unchanged.

The harness makes the operational assumptions explicit:

- Only an explicit tick in the first minute after UTC midnight can freeze a
  decision, after all 200 required closes have arrived. Missing closes remain
  pending until that deadline; late startup cannot reconstruct an earlier
  decision.
- A tick in the minute before 01:00 arms each observation. The first observed
  trade in the next minute is selected independently of price and target. An
  invalid first candidate consumes the window; a later favorable price cannot
  replace it. Terminal liquidation uses a separate predetermined window.
- Missing evidence for a needed transition makes that model's subsequent
  portfolio state indeterminate. Last known cash and units remain visible;
  missing exits never manufacture cash proceeds or zero-loss outcomes.
- A later close revision flags source quality and prevents future use of that
  close. It preserves decisions and modeled fills already determined from the
  information available at their asserted times.
- Best-bid/ask observations audit displayed size against each scenario's modeled
  quantity. They never replace the model price. Missing exchange timestamps
  remain unknown; local receipt time is not exchange freshness.

The journal binds the study start, source mode and protocol hash. It uses
exclusive creation, hash chaining, locks and fsync before acknowledgment.
Corrupt/truncated journals fail without repair, and records have separate
storage-owned append clocks and caller-asserted market clocks. Limits are 64 KiB
per line, 64 MiB per file and 100,000 events. A hash chain checks consistency of
retained records; it does not authenticate the source or prove historical timing.

The CLI accepts only `synthetic` or `unverified_external` inputs. For example,
with an existing parent directory and a supplied synthetic event JSON file:

```sh
python3 -m research.btc_paper init --journal /tmp/btc-paper-events.jsonl \
  --start-utc 2030-01-01 --source-mode synthetic
python3 -m research.btc_paper append --journal /tmp/btc-paper-events.jsonl \
  --event-json /path/to/synthetic-event.json
python3 -m research.btc_paper report --journal /tmp/btc-paper-events.jsonl \
  --output /tmp/btc-paper-report.json
python3 -m research.btc_paper report --journal /tmp/btc-paper-events.jsonl \
  --with-valuations --output /tmp/btc-paper-valuation-report.json
```

Every report says `contemporaneous_validation=false`. There is no network
collector, order interface or production activation in this package. The optional
`--with-valuations` wrapper retains the v1 `core_replay` and adds a separately
versioned `valuation` report. Inventory is reconstructed at each source close
using the recorded observation time of fills. Late prices may reveal a prior
value; they never repair a missed decision. Conflicting prices retain their
first observation and make affected valuations unknown. Missing marks or
uncertain holdings produce null returns, and adjacent returns never bridge gaps.
Known cash stays valued without a price. The 90-day grid has an initial sample,
89 ordinary daily samples and the core's fixed terminal cash observation.

Weekly/yearly endpoint returns include coverage counts. Sampled drawdown retains
known peaks across missing samples; it is a conditional lower bound on loss
magnitude, not proof of a complete or intraday path. Future samples are not yet
missing, and full-period return remains unknown until terminal cash is known.
The default v1 report still has no daily valuation fields. The [source status
record](research/btc_paper/source_status.json) lists the remaining work before a
complete prospective study, including permitted feed access and applicable
fees/quantity rules. The prior SOLUSDT spot metadata request returned HTTP 451;
this work did not retry or bypass it.

The initial 56 harness tests passed. An independently written Fraction/Decimal oracle
checked 17 fabricated 90-day scenarios across 102 model cases and 4,448 fields.
Review caught and fixed an outage-ordering bug that recorded a later failure
before an earlier missed execution, and a quote-size audit that initially used
ask-priced sizing rather than each model's actual hypothetical quantity. These
are accounting and timing checks, not evidence of profitable live trading.
Two of those fixtures also passed through the durable journal and CLI, with all
twelve model outputs reconciled against the independent expectations. The
[validation summary](research/btc_paper/validation_summary.json) links the source
pins and review artifacts for that initial milestone.

With the valuation add-on, all 76 tests pass. An independent valuation oracle
checked 27 fabricated scenarios across 162 model cases and 176,493 fields. Two
existing synthetic journals also passed 13,110 comparisons through the optional
CLI, with their original financial results and journal bytes preserved. The
review retained an initial oracle failure and its correction: first-observed
equity must use the first price, not a later conflicting revision. The
[valuation validation summary](research/btc_paper/valuation_validation_summary.json)
records this separate milestone. These are engineering checks; no prospective
profit has been established.

### Independent Kraken source research

The isolated [Kraken research package](research/kraken_source/README.md) examines
BTC/USD and USD cash. Its single bounded public-data probe reached all four REST
endpoints but **failed at the WebSocket hard deadline**, leaving a possible
unrecorded message. The offline validator rejects it; no retry or paper study
was started. Independent inspection of the retained prefix found 200 required
daily candles, 48 recent hourly candles and 3,355 matching book checksums. These
facts do not repair the capture failure or establish execution quality.

The [next-experiment proposal](research/kraken_source/next_experiment_proposal.json)
keeps the existing SMA200 hypothesis and six control/cost portfolios, with a
separately registered 90-day paper study and Kraken's published 0.80% base taker
fee assumption. That proposal records the earlier pre-launch design. The
[dated November 11 study](research/kraken_studies/20261111/README.md) now collects
public observations with `source_admission=false`. This venue,
cash asset, fee assumption and native-daily quality rule differ from the Binance
historical study; its returns cannot be transferred. The research review keeps
the earlier failures and substantial BTC drawdowns visible. No production
strategy, funds or orders were changed.

The separate [Kraken paper components](research/kraken_paper/README.md) now provide
an absolute-cutoff connection lifecycle and exact native-daily signal candidates.
52 synthetic tests and 120,200 independent comparison checks passed. The
review fixed interruption-related socket ownership gaps. Delayed handshakes
cannot extend the supplied observation cutoff. The dated study integrates these
components with durable scheduling, evidence storage and paper accounting.
Its first execution window exhausted its metadata allowance. Versioned storage and
accounting amendments address the failure and recover the previously selected
reference with failed-coverage status. The fixed cost-band comparison begins
November 12, with daily reporting thereafter. Forward profitability remains
unverified.
