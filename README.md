# Hyperliquid Perp Desk · V10.15.0

A native Rust trading daemon and a strict TypeScript dashboard for 18 Hyperliquid perpetual markets. The daemon starts in **PAPER** by default. It tracks a $50,000 reference portfolio, models trading costs and sweep income separately, and supports a trade-only Hyperliquid Agent Wallet. The browser holds no signing key.

| Start here | What it covers |
| --- | --- |
| [Experiment history and learnings](docs/EXPERIMENT_HISTORY_AND_LEARNINGS.md) | Seven eras, 8,516,736 rejected cells, 14 legs and performance evidence |
| [Research laws #1–#258](docs/RESEARCH_LAWS.md) | Decisions, rejected hypotheses, trial counts and the promotion record by wave |
| [Architecture and live deployment](docs/ARCHITECTURE_AND_LIVE_DEPLOYMENT.md) | Data and order flow, persistence, credentials, canary limits, risk controls and recovery |
| [Codebase audit](docs/CODEBASE_AUDIT.md) | Findings, regression coverage, reproducible checks and remaining operational limits |
| [Trading engine](rust_core/src/hl_perp.rs) · [Exchange executor](rust_core/src/hl_exchange.rs) | Closed-bar calculations, order sizing, signing and exchange operations |
| [Dashboard](frontend/index.html) · [Client](frontend/src/app.ts) | Readiness, exposure, equity history, executions and the CS18 scanner |

## What runs

A five-minute BTC/SOL lead-lag strategy, a 15-minute opening-range breakout and a short-only climax fade share the same order book and portfolio. V10.15.0 adds `TUPLE_D7C_V1015_5L` to nine earlier legs. Rust computes features from bounded windows and uses stored values for constant-time stop and profit-lock adjustments. The daemon disables new Solana CPMM entries. Older ledger schemas, spot exits and the SOL sensor remain supported.

The production stack needs no Python or browser runtime packages. The separate `research/` observers and archived `reports/` document other work. Neither is required to build, test or run the daemon.

## Build and verify

Use stable Rust with rustfmt and Clippy, a native linker, pkg-config, OpenSSL development headers, Node.js 22+ and npm. Run from the repository root. Cargo commands inside `rust_core/` use the [x86-64-v3 build profile and CPU extensions](rust_core/.cargo/config.toml). Confirm the deployment CPU supports them before moving a binary across machines.

```sh
(cd frontend && npm ci && npx tsc --noEmit && npm run build && node --test tests/*.test.mjs)
(cd rust_core && cargo fmt --check && cargo clippy --locked --all-targets -- -D warnings && cargo test --release --locked && cargo build --release --locked)
```

Commit the generated ES modules, declarations and source maps in `frontend/dist/` with their sources. The Rust server serves these assets directly. Runtime state, credentials, caches, dependencies and Cargo targets stay outside Git.

**Upgrade precaution for older checkouts.** Git can remove formerly tracked JSON files on checkout. Before updating an installation, stop its writer and back up the ledger, sibling `equity_history.json` and any `.live-risk` file outside the checkout. Verify the restored balances, exposure and halt status before starting a writer.

## Start a local paper desk

Use a separate environment with no real wallet settings, dashboard credential file overrides or notification credentials. Use one daemon per shared-memory namespace. The default mirror is shared even across different disk paths. Set a private `DASHBOARD_PASSWORD` in the process environment first.

```sh
export STATE_PATH="$(mktemp -d)/portfolio_state.json"
unset HL_ACCOUNT_ADDRESS HL_AGENT_PRIVATE_KEY HL_VAULT_ADDRESS
export DASHBOARD_USERNAME=operator
export EXECUTION_MODE=PAPER INITIAL_CAPITAL_USD=50000
export DASHBOARD_HOST=127.0.0.1 DASHBOARD_PORT=8080
./rust_core/target/release/web3_quant_daemon
```

This example creates a fresh temporary paper ledger. For a persistent run choose one private, durable directory and reuse the same path. Sign in at [localhost](http://127.0.0.1:8080/). Wait for warm candles and fresh books. Inspect trading equity separately from recorded equity, which can include modeled accrual. Use **ALL** to inspect the available history and select a coin under **Scanner** for all 14 feature values.

For a [public testnet rehearsal](docs/CODEBASE_AUDIT.md#public-testnet-rehearsal), set `HL_API_BASE_URL=https://api.hyperliquid-testnet.xyz` before starting the daemon and leave `HL_WS_URL` unset. Check the network in **Execution**. The scanner retains all 18 symbols and marks any markets unavailable on that network.

**Before considering LIVE**, read the [canary limits and onboarding procedure](docs/ARCHITECTURE_AND_LIVE_DEPLOYMENT.md#agent-wallet-onboarding). The [read-only Unified account check](docs/ARCHITECTURE_AND_LIVE_DEPLOYMENT.md#read-only-unified-account-check) verifies an agent and available USDC without starting the daemon. The [isolated systemd service](docs/ARCHITECTURE_AND_LIVE_DEPLOYMENT.md#isolated-systemd-service) loads a named delegated credential only in LIVE. The legacy environment signer can submit account-wide kill-switch actions even in PAPER mode. A halt persists across daemon restarts when guard storage succeeds. Always verify residual positions and orders at the venue.

The mainnet balance card and LIVE curve show exchange observations. The strategy ledger tracks trading PnL separately. Deposits and withdrawals affect the venue balance and can affect the [daily circuit breaker](docs/ARCHITECTURE_AND_LIVE_DEPLOYMENT.md#daily-breaker-and-recovery). A stale feed hides the current exchange reading. The chart never substitutes modeled sweep income for missing venue data.

**Comparing PAPER and LIVE.** Use the same UTC interval, remove modeled carry and external transfers, and normalize both returns to starting trading equity. Match entries by market, side and decision time. A smaller account can take a larger fraction of the same order book. The supplied LIVE unit [caps participation](docs/ARCHITECTURE_AND_LIVE_DEPLOYMENT.md#proportional-depth-limit) against a $50,000 reference.

**Reading the execution panel.** Check the cap, depth coverage and five most recent [entry attempts](docs/ARCHITECTURE_AND_LIVE_DEPLOYMENT.md#understanding-order-evidence). Each selected signal can be skipped locally, miss at the venue or fill partially or fully. A miss has no trade PnL but leaves a slot free for later signals. Follow the [comparison method](docs/CODEBASE_AUDIT.md#paper-and-live-execution-comparison) to separate sizing, missed trades and execution costs.

## Evidence at a glance

| Evaluation | Outcome | Interpretation |
| --- | --- | --- |
| 195-day CS18 simulation | RAMP +$52,718.48, STEP +$52,719.42, both +105.44% | Historical compounded results on $50,000 |
| 171.50-hour blind market replay | 24/24 vs each predecessor | All ties under the comparison rule |
| Dec 9–26, 2026 production paper audit | $51,626.86 trading equity, 2.18× net profit factor | 22 closed trips, plus $173.23 modeled carry for $51,800.09 total |

These samples cover different clocks, costs and objectives. They do not establish future profitability or actual mainnet fills.
