# V10.15.0 codebase audit

[Project](../README.md) · [Operations and recovery](ARCHITECTURE_AND_LIVE_DEPLOYMENT.md) · [Quantitative evidence](EXPERIMENT_HISTORY_AND_LEARNINGS.md)

This review compares the local revision with `59ac13a`. It covers the daemon, exchange adapter, ledger, market data, dashboard, repository contents, Rust research binaries and separately archived studies. A [paper rehearsal](#public-testnet-rehearsal) also read public Hyperliquid testnet data. The Unified balance check used public mainnet account queries without signing. All signed order tests used a loopback simulator. No external orders were sent during verification. These checks do not authorize live deployment.

## Findings and changes

| Area | Failure observed or reproduced | Change and regression evidence |
| --- | --- | --- |
| Startup | A small ledger could inherit a $10,000 base and an artificial peak before startup metadata was applied. Invalid explicit capital could silently select $50,000. | [Startup and ledger](../rust_core/src/engine.rs) publish the real base first. Tests cover $100 through $50,000, both sides of the $5,000 boundary, restart and reserve transfers. Invalid input stops startup. The standard-tier drawdown reference stays at least $10,000. |
| Data loss | Read failures could look like a missing ledger. A fresh ledger could be combined with the previous history. | [Snapshot reads](../rust_core/src/util.rs) distinguish absence from errors. Malformed, out-of-order and orphaned input fails closed. Disk and mirror paths must be distinct from the history. |
| Attempt history | The compatibility filter removed `hl_entry_attempts` during restart even though a direct JSON round trip preserved it. | [Migration](../rust_core/src/schema.rs) retains the newest 32 attempts. A [restart test](../rust_core/src/engine.rs) reopens the disk snapshot and verifies both copies, unchanged cash and newest-first dashboard order. A missing history remains valid for legacy ledgers. |
| Drawdown and history | Subtracting modeled carry twice depressed reconstructed peaks. A truncated log could imply a false origin. | [History](../rust_core/src/schema.rs) records trading equity on new samples, retains extrema and limits the series to 14,400 points. Recovery anchors a retained suffix to posted PnL. Legacy data stays readable. |
| Market consistency | Selecting testnet for orders could leave other feeds and links on mainnet. Older book frames could displace a fresher top. | [Network selection](../rust_core/src/hl_network.rs) routes official feeds and account requests together. [Streaming](../rust_core/src/streamer.rs) rejects regressing quotes and avoids treating lagging REST data as a fresh close. |
| Market availability | Testnet delivered four fresh books even though 14 CS18 markets had candles. Missing or delisted markets also kept triggering historical funding requests. | [Venue metadata](../rust_core/src/hl_perp.rs) now determines subscription and backfill membership. Tests decode the WebSocket messages and check listing removal, stale quotes, retained exposure and restoration. The [scanner](../frontend/src/scanner.ts) still shows all 18 symbols. |
| One-sided books | An explicit withdrawal of bids or asks could leave the previous two-sided quote usable for up to 25s. | The [stream handler](../rust_core/src/streamer.rs) now retires that quote immediately. A regression test withdraws a side over both L2 and BBO, rejects delayed depth and recovers only on a newer two-sided snapshot. |
| Unified balances | A Unified account could report positive spendable USDC while the standard perp summary showed zero. | The [Unified reader](../rust_core/src/hl_exchange/account.rs) verifies the account mode and separates total USDC from available funds. Tests check holds, loss limits, conflicting balances, invalid approvals and position checks during a spot outage. |
| Live admission | A configured signer could appear ready without usable balances or matching exposure. | [One admission check](../rust_core/src/hl_exchange/readiness.rs) backs the engine and panel. LIVE requires current UTC-day evidence, available funds, matching positions and recorded protection. Tests include a balance published just before the breaker check. |
| Entry | Partial fills could inherit the requested margin or protection. A later request failure could hide exposure. | [Entry](../rust_core/src/hl_exchange/entry.rs) sizes protection from actual fills, places the stop first and holds entries on ambiguous responses. Tests check directional IOC caps, lot validation and rejected stops. |
| Simultaneous signals | After the first IOC the account snapshot was invalid. The next plan could also reject a newer book as a future quote against the old clock. Some pre-order skips had no record. | The [entry queue](../rust_core/src/engine/perp_entry.rs) captures plans before network I/O. A subsequent order requires fresh exposure, funds and a new plan within the first price and size bounds. The [execution panel](../frontend/src/ioc.ts) separates local skips, depth limits, rechecks and venue results. |
| Exit | A flat snapshot could lead to a modeled close, or a partial IOC could clear a whole position. Cancelling protection before an unsuccessful exit left a gap. | [Exchange close](../rust_core/src/hl_exchange/exit.rs) and [ledger settlement](../rust_core/src/engine/perp_exit.rs) require fill evidence, retain residual lots and allocate margin and funding proportionally. Tests reload a completed native close and reject incomplete evidence. |
| File-managed credentials | An environment-only signer put the agent key in process settings. A regular file check could also reject the service manager's private user grant. | The [credential reader](../rust_core/src/hl_exchange/credentials.rs) accepts an owner-private file or the specific read-only Linux service grant. It verifies the derived identity. Startup checks the funding parent and named approval before installing the signer. |
| Daily threshold | A $1,842 to $1,805.16 drop was represented as 1.9999999999999956% and missed an inclusive 2% threshold. | The order gate and emergency check now compare the unrounded dollar cutoff with one floating-point step of tolerance. Exact equality halts. One additional micro-USDC stays above the boundary. |
| Exchange history | A modeled portfolio total could be mistaken for a venue balance. | [Live chart data](../frontend/src/live.ts) only uses timestamped exchange marks. History tests retain independent venue and ledger extrema. The UI suppresses stale headlines and separates balance changes from trading PnL. |
| Emergency controls | Attempt counts could be mistaken for confirmed cancellations or fills. A restart lost the daily reference and halt state. | [Guard](../rust_core/src/hl_exchange/risk.rs) and [emergency handling](../rust_core/src/hl_exchange/emergency.rs) separate entry holds, manual halts, daily loss, confirmed actions and residual exposure. Tests include restart, account changes, zero equity and a failed or partial flatten. |
| Frontend | A quiet socket could suppress polling indefinitely. Late replies, mode changes, unmatched exits and reserve transfers could misstate the desk. | [Feed](../frontend/src/feed.ts), [readiness](../frontend/src/live.ts), [accounting](../frontend/src/positions.ts) and [blotter](../frontend/src/trades.ts) handle stream silence, stale responses and missing evidence. The UTC calculation uses a nearby prior trading mark or labels a reconstructible fallback as estimated. |
| Repository | Generated state and old deployment assumptions were mixed with source. | Runtime JSON files were removed from the index. [Ignore rules](../.gitignore) cover state, guards, credentials, caches and build outputs. The browser's compiled assets remain tracked. Production needs no Python. |

## PAPER and LIVE execution comparison

Start both series at the same UTC instant. Compare trading equity excluding modeled carry. Reconcile deposits, withdrawals, transfers, funding and fees to venue records and identify open risk at both boundaries. A profitable all-time paper ledger can have a losing subperiod. A green scanner cell describes eligibility, while an entry requires a signal, budget, price and actual match.

For a flat-to-flat window let `s` be initial live equity divided by initial paper trading equity. Match trades by market, direction, sleeve and decision time. Link the venue order IDs to individual fills and aggregate partial quantities before pairing closes. For paper round-trip net `P`, paper base quantity `q`, requested quantity `r`, live filled quantity `f` and actual live round-trip net `L`, use this attribution.

| Component | Shared trade | Paper trade missed live |
| --- | ---: | ---: |
| Scaled paper contribution | `s × P` | `s × P` |
| Miss | 0 | `−s × P` |
| Requested size | `(r/q − s) × P` | 0 |
| Partial fill | `(f − r) × P / q` | 0 |
| Prices, fees, funding and rounding | `L − f × P / q` | 0 |

Sum across matched trades and add any LIVE-only trades separately. The total should reconcile to net live trading PnL. If quantity was reconstructed from a rounded notional, the split between components is approximate. The identity measures historical differences. It cannot predict fills or the effect of a sizing rule on future returns.

Trace the first divergence before interpreting later mismatches. For example, if both PAPER breakout slots are occupied while LIVE missed an earlier order, LIVE may take a later breakout that PAPER cannot. A rejected IOC costs no trading fee but can change future exposure. Replaying candles with a later funding observation can test sensitivity. It cannot recover the exact instantaneous premium, depth, candidate ranking or counterfactual fill.

### Public order book replay · January 2, 2027 UTC

One public connection acknowledged 54 subscriptions across CS18. A three-minute sample contained 180 ordinary 20-level frames, 5,977 fast five-level frames and 8,602 best-price updates. The two replays processed the same price events in arrival order. The comparison measures age since the last accepted L2 timestamp at each BBO, excluding network delivery time. It does not measure age of every deep level.

| Replay | Median L2 age | 95th percentile | Maximum |
| --- | ---: | ---: | ---: |
| Ordinary depth and BBO | 8.919 s | 17.250 s | 18.602 s |
| Ordinary and fast depth with BBO | 0.304 s | 0.542 s | 0.613 s |

The [depth tests](../rust_core/src/hl_perp/depth.rs) check lot floors, VWAP repricing, both trade directions, collisions, crossed levels and expiration. In the public sample, buy and sell probes at every BBO produced 17,204 comparisons per replay. The participation limit never increased quantity relative to the uncapped planner on the **same book**. Different book observations can change the uncapped plan in either direction. These probes used representative sizes and lot increments, with no signed network actions. Neither stream cadence nor profitability is guaranteed. The recording and private account records are outside the repository.

The [concurrency test](../rust_core/src/streamer.rs) holds the ledger lock while processing live book and sensor frames. [Loopback entry tests](../rust_core/src/engine/perp_entry.rs) cover reduced tickets, partial protection, expiry, explicit misses and unconfirmed orders. [Batch exit tests](../rust_core/src/hl_exchange/simulation/batches.rs) exercise mixed results, malformed acknowledgments and two stops on a single engine tick. After a fill, an account read begun before the order cannot restore the prior position snapshot.

### Concurrent signal and candle checks

The paired-entry simulator advances the second book three seconds beyond the original decision. The old clock then rejects that book. The queue tests require exactly one order per eligible market, fresh account evidence after a miss, both long and short price bounds and a non-increasing size. Other cases cover new cash constraints, an expired original quote, ambiguous acknowledgment, a missing stop, mismatched venue inventory and a 2% breaker trip between orders. All signed requests in those checks go to loopback.

Four local public-data runs fetched the same six closed 15m candles per CS18 market, ending at 15:30 UTC on January 2, 2027. Worker counts of 3, 6, 6 and 3 took 946, 502, 515 and 912 ms respectively. All 108 closed rows matched for timestamp, high, low, close and trade count. Each pass requested each market once. These timings include the local network and connection pool. They exclude the publication delay, order checks and venue execution.

## Verification record

The [build commands](../README.md#build-and-verify) cover the core checks. For a clean review, export the Git index to a temporary directory, install from lockfiles, compile the frontend with an empty `dist/` and compare all generated files. Run Rust commands from `rust_core/` so Cargo loads the intended target flags.

| Check | Evidence |
| --- | --- |
| Rust | 368 tests in both development and release. Formatting, all-target Clippy with warnings denied, documentation with warnings denied and the release build passed. The original native timing bound remains in place. |
| Numerical parity | The required [CS18 fixture](../rust_core/tests/fixtures/cs18_o1.json) covers 954 comparisons at absolute error below 1e−12. EIP-712 SDK vectors pass. The action declarations and encoding region match the baseline byte for byte. |
| Execution | [Scripted loopback scenarios](../rust_core/src/hl_exchange/simulation.rs) exercise account reads, signed actions, partial and rejected results, native fills, interlocks and recovery. They use the existing public SDK fixture. |
| Browser code | Strict TypeScript, production build and 65 Node tests passed. The HTTP test serves the compiled modules from disk. Local Chromium verified the entry panel at 320, 375, 390, 414, 768, 1,024, 1,366 and 1,920 px. Cancel sent no halt request. |
| Browser behavior | Local Chromium checks at 320, 390, 540, 820, 1,061, 1,280 and 1,440 px exercised chart ranges, benchmark controls, scanner filters and 14-leg inspection. The frozen curve showed $50,000.00 and $51,800.09 at its endpoints. |
| Operator controls | A local Rust server required authentication, exposed PAPER and blocked LIVE states and accepted a single confirmed halt per scenario. Escape and Cancel submitted nothing. Both the refreshed page and the socket reflected the halt. Chromium also verified the manual and daily halt banner, sticky navigation marker and disconnect behavior in a simulated desk at all seven widths. |
| Frozen replay | The [171.50h replay](EXPERIMENT_HISTORY_AND_LEARNINGS.md#reproducing-the-checks) covered 2,058 five-minute and 686 fifteen-minute bars. All 24 comparisons tied each predecessor. |
| Archived studies | 1,329 local tests passed, including 22 using the frozen validator described below. |

### Public testnet rehearsal

On **December 27, 2026 UTC** the release daemon used a new $500 PAPER ledger, a private shared-memory mount and an authenticated loopback dashboard. Its only venue inputs were the public testnet `/info` endpoint and WebSocket. The venue listed 14 of the 18 reference markets. XRP, LINK and ENA were absent. ZEC was marked delisted. Listings and volumes can change between runs.

| Observation | Before, at `2b7a1af` | After filtering feed requests by listing |
| --- | --- | --- |
| Fresh books at the first 5s observation | 4, through HYPE | All 14 listed markets |
| Warm 5m and 15m histories | 14 each at 35s | 14 each at 25s |
| Scanner | No explanation for absent markets | 18 rows, 3 marked NOT LISTED and 1 DELISTED |

These timings describe two runs. The regression check is coverage of the listed markets. A longer run kept **14 fresh books in all 35 post-warmup observations** from 03:58:13 through 04:00:45 UTC. The lead return and BTC 15m EMA both advanced by 04:00:05 UTC. No market cleared the $5 million trailing volume floor at the observation point. No paper trades occurred.

A later run at 04:09 UTC had 14 warm histories and **13 fresh books**. HYPE was still listed. A public depth check at 04:09:46 showed 13 bid levels and no asks. This is a different condition from the subscription failure above. Chromium displayed both captures at seven widths each. The second shows a partial feed and NO BOOK for HYPE.

An authenticated local halt reported zero attempted closes and cancellations, persisted the guard and blocked entries again after restart. Separately, the simulator exercised both long and short entries, stop placement, isolated margin adjustment, post-only target, stop replacement, reduce-only exit, cancellation of the current protection IDs and a final flat account snapshot. **This public testnet rehearsal did not verify an approved testnet agent, order acceptance or real fills.**

To repeat the public-data check, use the [isolated PAPER setup](ARCHITECTURE_AND_LIVE_DEPLOYMENT.md#1-isolate-and-secure-the-operator-environment) with a fresh private state directory and shared-memory namespace. Set `HL_API_BASE_URL=https://api.hyperliquid-testnet.xyz`, `EXECUTION_MODE=PAPER` and `INITIAL_CAPITAL_USD=500`. Omit wallet, notification and socket overrides, including any dotenv file. Verify Testnet, PAPER, $500 and no configured wallet in readiness before testing the local halt. Compare fresh books and both candle counts with current listings across a quarter-hour boundary. Repeat the separate signed simulations offline from `rust_core/` with `cargo test --locked --offline --release --lib hl_exchange::simulation` after caching dependencies.

### Mainnet data and service isolation

A second PAPER rehearsal on December 27 used official mainnet market data, an unprivileged dynamic Linux account and isolated temporary state. It reached 18/18 fresh, warm markets on both clocks. The authenticated readiness endpoint reported the expected $500.25 trial ledger and no wallet. An anonymous request returned HTTP 401. An authenticated emergency halt persisted, blocked further entries and reported zero attempted cancellations and closes. The historical paper service retained its 46 events in a different directory and shared-memory mount.

Separately, the read-only checker verified a named Unified delegation from an encrypted systemd credential. The CLI reported the same masked owner, expiry, available USDC and absence of open validator-perp exposure as the local check. No account values, addresses or secrets are needed in this repository. The simulator exercised both directions through isolated entries, native stops, passive targets, stop replacement and emergency close at the exact daily threshold. A fresh Unified balance was required after the reduce-only fill. The saved halt survived a restart.

The testnet exercise used public data only. Signed responses in these tests came from the scripted venue. An authenticated market fill, native protective order acceptance and actual exit slippage require separate exchange evidence.

### A sizing boundary worth checking

`paper_ledger_applies_the_correct_capital_tier_before_and_after_restart` feeds the same synthetic SUI short to seven fresh ledgers. Each test saves a position, reloads it with a different startup capital setting and crosses the maker target. The original ledger base, margin and cent-level net result must survive. These are regression inputs and outputs, independent of the historical return estimates.

| Starting cash | Margin on entry | Net after close |
| ---: | ---: | ---: |
| $100.00 | $23.97 | $1.00 |
| $500.00 | $119.91 | $5.02 |
| $4,999.99 | $1,199.84 | $50.15 |
| $5,000.00 | $899.90 | $37.61 |
| $7,500.00 | $1,349.82 | $56.41 |
| $10,000.00 | $2,399.61 | $100.29 |
| $50,000.00 | $5,610.48 | $234.48 |

**A one-cent increase at $5,000 reduces this order.** The standard tier uses the $10,000 reference, so the existing 0.75 drawdown multiplier applies at that boundary. At $50,000 the synthetic book limits executable size. These effects explain why scaling a small fill linearly can overstate the margin on a larger account.

### Reproducing the observer checks

The archived observers have their own environment and no role in production. The Linux helper uses Bash, Git history, Bubblewrap, GNU utilities and a virtual environment based on the system Python under `/usr`. The reported run used Python 3.14.4. For example, from the repository root with `uv` installed, run

```sh
work=$(mktemp -d)
uv venv --python /usr/bin/python3 "$work/observer"
uv pip install --python "$work/observer/bin/python" -r research/kraken_source/requirements.txt
./research/verify_offline.sh "$work/observer"
```

The [runner](../research/verify_offline.sh) mounts the research tree read-only with networking disabled. The November 11 fee study rejects a later revision of its input validator by design. For that test file alone, the runner reads the original validator from `08c09ac4abc0213c79c744d0524c5aa9685d0b39`, verifies its pinned SHA-256 and mounts it in the isolated process. The other 1,307 tests run against the current research tree. No archived manifest or test expectation was changed.

## Operational limits

- A **halt** stops new entries. It cannot guarantee cancellation, complete fills or an exchange-flat account. A configured wallet extends the halt to the whole trading account or vault even in PAPER. An entry hold requires reconciliation and leaves the emergency action available. Follow the [recovery procedure](ARCHITECTURE_AND_LIVE_DEPLOYMENT.md#emergency-response).
- The daemon uses one writer and a shared mirror. Ledger, mirror, history and guard writes are separate. Back up all durable files before upgrading a checkout that still tracks state. Legacy daily anchors, missing positions and unrecorded intraday marks cannot be reconstructed from an aggregate balance.
- LIVE order calls can wait on the exchange during a decision. Stop and target IDs alone do not prove protection remains active. Compare account transfers, partial fills, funding and fees to the actual venue history. The production paper audit supplies no evidence of agent approval or funded execution.
- The native test measures one local entry and exit. A cold development run exceeded 50 µs during the audit. The test profile optimizes the core crate while retaining assertions. Repeated local runs passed with the same limit. Host load, architecture and exchange latency still matter.
- The historical 195-day campaign and 8,516,736-cell rejection tally are sourced results. Their full research inputs are outside this repository. The [law register](RESEARCH_LAWS.md) preserves joint reports and identifies missing individual attributions for #13, #14 and #40. The $450 reserve per $1,000 watermark step remains part of the existing accounting policy.
