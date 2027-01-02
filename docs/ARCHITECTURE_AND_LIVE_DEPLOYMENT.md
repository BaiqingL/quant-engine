# Architecture and live deployment · V10.15.0

[Overview](../README.md) · [Research and promotion gates](EXPERIMENT_HISTORY_AND_LEARNINGS.md) · [Onboarding](#agent-wallet-onboarding) · [Emergency response](#emergency-response)

The December audit observed a production PAPER service with live market data. Agent-Wallet support shipped in `92a27dc` and the curve repair in `59ac13a`. This guide describes the [audited local revision](CODEBASE_AUDIT.md) and its additional interlocks. No funded order or remote deployment is necessary to verify the checkout.

## Process and data flow

```text
Hyperliquid /info, l2Book, bbo, allMids
        ↓
streamer.rs ──→ hl_perp.rs ──→ engine.rs ──→ paper fills
                     ↑             │    └──→ hl_exchange.rs → /exchange
              closed rings         │                ↑
                                   │       clearinghouseState
                                   ↓
                schema.rs + io_uring_writer.rs
                        ↓               ↓
              portfolio and log     equity history
                        └───────┬───────┘
                         server.rs
                     /ws and /api/v5
                              ↓
                 frontend/dist/*.js
```

* [main.rs](../rust_core/src/main.rs) loads the ledger, disables new Solana CPMM trades, sets version metadata and gates new signals during warmup. Open-position risk evaluation can run immediately. Live mode attempts asset metadata and account sync at startup, then polls account state on the 15s supervisor loop.
* [streamer.rs](../rust_core/src/streamer.rs) maintains CLOB feeds and candle/context refresh. A BBO patch replaces top size and removes crossed deeper levels. The streaming path rejects invalid or older books. Late REST batches cannot advance the synchronized close clock. A feed restart must warm the closed windows before the next opportunity.
* [hl_perp.rs](../rust_core/src/hl_perp.rs) owns market state and evaluation. [engine.rs](../rust_core/src/engine.rs) serializes portfolio decisions, applies cooldowns, cash and depth constraints, tracks partial and completed trades and publishes snapshots. Strategy code and ledger accounting stay server-side.
* [hl_exchange.rs](../rust_core/src/hl_exchange.rs) derives the public agent identity and signs requests. Only the daemon needs access to agent key material. [server.rs](../rust_core/src/server.rs) serves the authenticated dashboard, status and emergency action. The TypeScript application displays telemetry and cannot enable LIVE.

### Network listings and warmup

At each bar boundary the poller allows two seconds for publication. Up to six HTTP workers collect the listed markets and discard open candles. The poller joins the workers and publishes a batch. At a shared boundary the 15m pass precedes 5m. In LIVE, `[HlCandles]` records the interval, close epoch, count of markets with that close and time from the close to the in-memory update in milliseconds. Exchange setup and order acknowledgments take additional time.

CS18 defines the 18 scanner rows and the research universe. The venue determines which of them can actually stream. An aligned `metaAndAssetCtxs` response replaces the prior catalog as a unit. Missing and delisted markets drop out of candle, funding and book requests. The socket subscribes to `l2Book` and `bbo` for each listed symbol, starting with SOL when available, and reconnects when membership changes. During an initial REST outage the official mainnet socket can still request CS18 quotes for exits. Testnet waits for metadata because an absent symbol can interrupt subsequent subscriptions.

`warmup_ready` marks completion of the initial history pass and startup watermark seeding. Check fresh books, 5m and 15m counts and each market's filters separately. A warm feed alone does not establish trade eligibility. The [public testnet rehearsal](CODEBASE_AUDIT.md#public-testnet-rehearsal) saw 14 listed symbols. All 14 had warm candles and none cleared the $5 million volume floor.

The header compares fresh books with listed markets. **Market data** also reports coverage of the full CS18 universe. NO BOOK means there is no usable two-sided quote. A fresh L2 snapshot with an empty side or a BBO with a null side retires the previous quote immediately. The daemon waits for strictly newer two-sided depth. STALE BOOK means the last quote is outside the freshness window. A missing book can interrupt price-based local exit checks. Verify resting protection at the venue for any held symbol.

### Market data during an order

The [stream reader](../rust_core/src/streamer.rs) requests ordinary `l2Book`, `l2Book` with `fast: true` and `bbo` on one socket. The three streams serve different purposes.

| Observation | How the store uses it |
| --- | --- |
| Ordinary depth | Replace the book with up to 20 levels per side. Start a separate clock for the deeper levels. |
| Fast depth | The observed feed supplies five levels per side. Replace the first five levels completely. Keep at most 15 surviving levels strictly beyond the new fifth price, while the prior full snapshot is fresh. |
| Best bid and offer | Replace L1 and prune crossed levels. This can refresh the executable quote without refreshing either depth clock. |

The venue frame contains no subscription ID. A five-by-five snapshot receives the conservative prefix treatment. Equal-time depth frames update spread and imbalance averages once. A delayed frame cannot roll back the book. If a mixed book outlives its full snapshot, the entry planner can use only the top quote until L2 refreshes. The next five-level update can stand on its own. The [tests](../rust_core/src/hl_perp/depth.rs) check crossings, duplicate timestamps, gaps, withdrawals and both arrival orders.

The dashboard separates fresh quotes from depth. `recent_depth_count` counts markets with an L2 update in the last two seconds. `full_depth_count` measures current full snapshots within 25 seconds. Two seconds is a monitoring interval. The existing 25-second book age check still applies. The streams can sample different spreads at different moments, so two instances can generate different plans despite identical coefficients.

In LIVE the socket keeps consuming data while a single decision worker handles held-position ticks. The queue holds one wake-up. Further frames replace the stored market state, and the worker reads the latest book. A pending SOL sensor update is applied on the next decision if newer. Decisions remain serialized through ledger publication. Quotes can still move between a decision and its acknowledgment.

### Closed-bar and numerical contract

| Input | Bound and treatment |
| --- | --- |
| 15m candle deque | ≤ 1,520 bars. Used for the UTC opening range, ATR, trend, 150h warmup and hourly composites. |
| 5m candle deque | ≤ 380 bars. Lead-lag and T90 ATR use closed prefixes. |
| Settled `fundingHistory` | ≤ 96 rows per rate/premium ring. At lag m take the most recent row with timestamp ≤ `tc − 1 − m × 3600`, subject to the feature’s staleness bound. |
| Live premium | Separate instantaneous samples for crowding checks. Never seed a settled row from an instantaneous observation. |
| Depth | 20 levels per side with quantized size. Entry walk budget A ≤ 7.0 bp, B/C ≤ 5.0 bp. A stale book blocks a fill. |

At :00Z the composite high, low, final close and trade count must match across source frequencies. `HlCandleBar` retains an open for other uses. Open-free features do not read it. A 72-hour difference needs the preceding boundary close. Preserve `round2`, `round4p`, `r4p_flr` and the order of floors, clipping and rounding. The [leg table](EXPERIMENT_HISTORY_AND_LEARNINGS.md#reading-the-14-legs) distinguishes the hold timers from Stage-2 tightening. The scanner reports a current observation. Open positions retain their own entry-time feature values.

### Capital and persistence

The daemon defaults to $50,000 for a **new** state. The $10,000 reference block is used in sizing and legacy migration. At reference scale A uses $2,400 notional / $48 risk, B $1,800 / $33.50, and C starts at 0.45 of B. At $50,000 and 2.50× the scalar is 12.5 before drawdown, session, signal and depth adjustments. A therefore starts at $30,000 / $600. Margin and notional are distinct.

Trading equity sums available cash, invested capital, open PnL and profit reserve. Modeled idle-cash income adds separately to reported equity. Each $1,000 watermark step moves $450 from available cash into reserve without changing trading equity. The drawdown collar uses the trading-equity peak. The exchange daily breaker uses its own UTC-day reference.

| File | Role and recovery |
| --- | --- |
| `data/portfolio_state.json` or `STATE_PATH` | Durable state, balances, trade log, the last 32 LIVE entry attempts, position protections and cooldowns. Startup reuses an existing portfolio. Changing the capital variable does not reset it. |
| `/dev/shm/q5_portfolio_state.json` | Shared mirror where available, otherwise a sibling `.mirror`. Even distinct disk paths can share this name. |
| `equity_history.json` alongside state | Recorded total and, on new samples, `trading_equity_usd`. A backfill uses realized events when the retained log supports an origin. |
| `<STATE_PATH>.live-risk` | Daemon guard for the day anchor, account/network fingerprint, entry hold and kill latch. Contains no signing key. Created on the first anchor, hold or halt. |
| `reports/latest_discovery_report.md` | Regenerated supervisor report. Exclude it from version control. |

[Atomic publication](../rust_core/src/io_uring_writer.rs) uses temporary files and rename with a standard filesystem fallback. File renames are individually atomic. A crash between writes can leave different generations on disk and in the mirror. A failed portfolio publication pauses decisions until a retry succeeds. Preserve the files and compare ledger and venue before resuming.

Use a dedicated directory per ledger. A failed read, malformed state, damaged guard, invalid history or an orphaned guard or history aborts daemon startup. Changing capital in the environment cannot reset an existing ledger. Make a consistent backup of the ledger, history and guard while the writer is stopped. A legacy ledger can lack the guard and trading-equity samples. On first upgrade reconcile exposure and the intended daily-loss reference before running with credentials.

Peak recovery replays entry fees and realized results, anchoring a full 300-event suffix to posted PnL. New marks record trading equity directly. Older marks can only estimate it by subtracting the current sweep balance once. Missing earlier marks, intra-sample highs and history beyond the retained log limit precision. The backfill skips a full log to avoid inventing an inception date.

The original 1,440-point rolling cap obscured the first sixteen days. [Compaction](../rust_core/src/schema.rs) budgets 14,400 points, keeps the latest day at normal raw cadence and initially groups earlier samples in 900-second buckets. The start, extrema and close are retained with wider buckets when necessary. The 125+ day target depends on cadence and compression. The browser samples again for plotting, uses elapsed epoch time for horizontal position and displays recorded equity against the benchmark. Historical unrealized and realized components require evidence at the selected point.

**Live balance history.** A LIVE sample can include an optional `exchange` mark with `epoch` and `value_usd`. The value comes directly from a same-day account snapshot no older than 60 seconds. A missing reading leaves the field absent. The local trading and modeled totals retain their original definitions. Compaction additionally retains the low and high exchange observations in each historical bucket. Older ledgers load without these marks. The UI never fills gaps with local estimates or backfilled paper events.

In LIVE the first card shows the current venue value and available funds. The curve combines recorded exchange marks with the latest fresh observation and deduplicates timestamps. Its change from base includes transfers. The separate ledger PnL represents the strategy's own accounting. A stale current reading blanks the balance card while previously recorded observations remain available.

The [equity chart](../frontend/src/chart.ts) opens on **ALL** with the benchmark visible. **15M, 1H, 6H, 24H and 7D** end at the latest recorded sample. A narrow range automatically fits the equity series when a distant benchmark would compress it below one fifth of the combined scale. Toggle **Benchmark** to change that choice independently for each range until reload. Focus the chart and use the arrow keys to inspect plotted observations, Home or End for the endpoints and Escape to dismiss the tooltip.

## Agent-Wallet onboarding

### Capital tiers

The daemon publishes the configured base on first startup. On restart it recovers the base from the last ratchet watermark less $1,000 per $450 already reserved. The **ledger base** selects the planner tier. The **exchange observation** can only constrain the budget.

| Initial base | Existing V10.15 planner behavior |
| --- | --- |
| $100 to less than $5,000 | Proportional canary with 0.01 minimum equity units, $11 minimum notional and $4.50 minimum planned margin. A partial fill can be smaller. |
| $5,000 to less than $10,000 | Standard tier with a $10,000 drawdown reference and 0.50 minimum units. The collar can be active at inception. |
| $10,000 and above | Standard tier using the ledger base and historical peak. $50,000 remains the research reference portfolio. |

For example, a fresh $500 canary starts at `2.50 × 500 / 10,000 = 0.125` before other adjustments. A $5,000 ledger is outside that branch. The engine caps LIVE sizing inputs at the lesser of ledger trading equity and exchange value, and the lesser of spendable cash and withdrawable margin. A fresh account must cover the selected base. A standard ledger cannot trade on a sub-$5,000 equity observation. A base is a sizing input, never a guaranteed limit on trading losses.

### Proportional depth limit

An equity-scaled risk budget alone cannot scale the quantity available at the venue. A thin book might support the entire small account order and only a fraction of the reference order. The [LIVE service](../rust_core/deploy/quant-engine-live.service) sets `HL_LIVE_DEPTH_REFERENCE_USD=50000` to limit this effect. The setting applies only to new LIVE entries. It leaves the reference PAPER planner and reduce-only exits unchanged.

Let **E** be the lesser of trading equity and observed account value. Let **R** be the reference in USD, **Q** the original quantity in integer lots after risk, cash and depth checks, and **D** the largest visible quantity in lots within the existing VWAP impact limit on that same side of that same book.

```text
share          = min(1, E / R)
submitted lots ≤ min(Q, floor(D × share))
```

The [implementation](../rust_core/src/hl_perp/depth.rs) searches only as far as needed to prove Q fits. For example, at $5,000 constrained equity and $50,000 reference the share is 10%. A 40-lot plan stays 40 lots when eligible capacity is 500 lots. With 300 lots it falls to 30. This scales capacity once. The planner reprices the smaller fill, checks margin, costs, minimum profit and ticket size again, and skips if any check fails. The existing $250 adaptive floor still applies when the original desired notional is at least $250. Smaller plans retain their tier floor.

This limit can reduce or skip both winners and losers. Actual fills can be smaller again. Separate books, timing, compounding and lot rounding prevent exact PAPER replication. The setting neither caps account-wide losses nor replaces the daily breaker.

### 1. Isolate and secure the operator environment

1. Build and test using the [root instructions](../README.md#build-and-verify). Run from the repository root with a dedicated non-root service identity, a private writable state directory, accurate UTC clock and one writer per account and shared-memory namespace.
2. Keep the HTTP listener on loopback. Use an authenticated HTTPS reverse proxy or private tunnel with WebSocket upgrade support. Restrict access to operators. Set a unique dashboard password and review any `.dashboard_credentials` overrides. A logged-in dashboard user can halt the entire configured account.
3. Run PAPER first with no exchange credentials. Confirm the network, base, trading equity, warmup, fresh two-sided coverage of the listed CS18 markets, closed-bar clocks, fee assumptions and persistence. Record a before/after ledger comparison during an isolated restart. Check that the current mode comes from the live executor.

### 2. Prepare a delegated signer

1. In the official Hyperliquid interface select the intended network and a dedicated trading account. Fund only the account intended for the exercise with USDC and confirm the balance and available margin in the venue UI. Record the parent public address. A dedicated account limits the scope of emergency cancellation.
2. In the [API wallets page](https://app.hyperliquid.xyz/API), create a separate named agent for this process. Verify the approval network, address, permissions and expiration. Approve the delegation with the owner wallet in the official interface. Keep the owner key and seed phrase off the server.
3. Provision only the agent key through a secret manager or a service environment file restricted to its service user. Avoid shell history, command-line arguments, screenshots, browser storage, repository files and logs. Use a separate agent for each writer so independent nonce streams cannot collide.
4. Record the agent’s public address for comparison. The agent is delegated trading power and can create losses. The executor has no withdrawal workflow. Revoke an obsolete or compromised delegation at the venue and reconcile all exposure before replacing it.

### Read-only Unified account check

The [account checker](../rust_core/src/bin/hl_account_check.rs) verifies an existing named API wallet and prints a masked JSON report. It does not start the daemon, write state, sign requests or call `/exchange`. Use it only where Hyperliquid permits access. Keep any agent file outside source control.

The checker accepts a private text file containing only `WALLET_ADDR` (the public **agent** address) and `PRIVATE_KEY` (its delegated key). It accepts quoted values, blank lines and comments on separate lines. On Unix use a regular file owned by the invoking user with permissions 0400 or 0600. Linux systemd can also supply the private service credential described below. Never source the file as shell code or pass the key as an argument.

From the repo root, after the release build, run the following with the path to that file.

```sh
./rust_core/target/release/hl_account_check /private/path/to/creds.env
```

The checker discards the signer before the public requests. It resolves the funded parent with `userRole`, checks the named agent and expiry with `extraAgents`, then queries the parent for balances, positions and orders. Review any other active API wallets in the official interface. Revoke exposed keys even after creating a replacement. The report verifies neither order acceptance nor permission to trade from a particular location.

For [Unified accounts](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/account-abstraction-modes), a perps-only summary can show zero even with available USDC. The [account reader](../rust_core/src/hl_exchange/account.rs) verifies `userAbstraction` and takes token 0 USDC from `spotClearinghouseState`. The daily reference uses total USDC. Available funds are capped by both total minus holds and the venue's amount available after maintenance. A hold by itself must not trip the breaker. The validator perp DEX supplies positions and open orders. Other tokens are excluded. This check does not inventory every spot or builder-deployed market.

`fresh_ledger_base_usd` reports the available amount rounded down to cents for a flat account with no outstanding perp orders and at least $100 available. It is informational. Neither an existing ledger nor a service configuration is changed. A new ledger still uses its explicit capital setting. The daemon only reads this format when the operator sets `HL_AGENT_FILE`. The optional `trigger_if_first_observation_usd` shows the threshold if the current total became the daily reference. A read-only check cannot install a reference or override an existing guard.

### 3. Configure the process

The executor reads the **process environment**. A local dotenv file used by dashboard authentication is insufficient to configure the executor.

| Name | Meaning |
| --- | --- |
| `EXECUTION_MODE` | PAPER by default. LIVE requests exchange trading when wallet configuration passes. |
| `HL_ACCOUNT_ADDRESS` | Funded parent Ethereum-style address, 20 bytes. |
| `HL_ACCOUNT_MODE` | `STANDARD` by default. `UNIFIED` reads Unified USDC on a direct account. A mode mismatch, missing collateral data or an unsupported vault combination blocks entries. The durable guard distinguishes the two balance sources. |
| `HL_AGENT_PRIVATE_KEY` | Delegated signing key, 32 bytes encoded as 64 hex characters, optional 0x prefix. Never use the owner key. |
| `HL_AGENT_FILE` | Optional path to a private named agent file in the checker format. Only for LIVE, a direct Unified parent and the official matching HTTP and WebSocket endpoints. Mutually exclusive with `HL_AGENT_PRIVATE_KEY`. The daemon verifies the derived agent, parent, named approval and account mode at startup. Expiry blocks further entries. |
| `HL_VAULT_ADDRESS` | Optional authorized vault address. Leave unset for a direct account. Verify the vault separately since the panel masks the parent identity. |
| `HL_API_BASE_URL` | [Shared base](../rust_core/src/hl_network.rs) for `/info`, candles and `/exchange`. Defaults to `https://api.hyperliquid.xyz`. Use `https://api.hyperliquid-testnet.xyz` for testnet. The signer selects testnet when the base contains `testnet`. |
| `HL_WS_URL` | Leave unset for the corresponding official WebSocket. A conflicting official socket blocks LIVE. Custom sockets use the legacy SOL-only feed. Check any dotenv override. |
| `HL_MAX_DAILY_LOSS_PCT` | Percent, default 2.0. Finite values 0.25 through 20.0 accepted. Invalid values fall back to 2.0. |
| `HL_LIVE_DEPTH_REFERENCE_USD` | Supplied LIVE unit uses 50000. Absent disables the optional participation limit. A blank, nonfinite or sub-$100 value blocks LIVE. PAPER ignores it. |
| `INITIAL_CAPITAL_USD` | Defaults to $50,000 when absent. Explicit invalid, nonfinite or sub-$100 values abort startup. Applied only when creating state. |
| `STATE_PATH`, `FRONTEND_DIR` | Durable ledger location and static asset directory. Defaults are `data/portfolio_state.json` and `frontend`. |
| `DASHBOARD_HOST`, `DASHBOARD_PORT` | Default `127.0.0.1` and `8080`. |
| `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD` | Operator login. Credential files can override these values. An empty password fails authentication. |
| `DASHBOARD_CREDENTIALS_FILE` | Pin one operator login file with `USERNAME` and `PASSWORD`. When specified, a missing file cannot fall back to the old desk or environment. |

#### Isolated systemd service

The [service template](../rust_core/deploy/quant-engine-live.service) runs a single direct Unified account as a dynamic unprivileged user. It uses a private shared-memory mirror, a 0700 state directory and a loopback operator port. The service has no access to the legacy paper installation. It does not install itself or set an account or capital amount.

1. Put the reviewed release binary at `/opt/quant-engine/current/bin/web3_quant_daemon` and its matching HTML and compiled modules under `/opt/quant-engine/current/frontend/`. Keep the directory read-only to the service user. Verify the build manifest before using a release.
2. Provision `/etc/quant-engine/` as root-only. The service expects an operator login file named `dashboard` and an encrypted systemd credential named `agent.cred` bound to the credential ID `hl-agent`. Use a secret manager or systemd-creds with protected input. Keep the agent key out of unit text, command-line arguments and environment files. Host-key encryption still depends on the secrecy of the host key. It cannot protect a compromised root account or a disk image that contains both ciphertext and key.
3. The service manager presents the credential at `%d/hl-agent`. On Linux a root-owned 0440 credential must be in that unit's credential directory with an access control list granting read only to the owner and the service UID. The owning group and everyone else must have zero permissions. [The loader](../rust_core/src/hl_exchange/credentials.rs) checks the opened descriptor. It rejects ordinary group-readable files.
4. Store only non-secret settings in `desk.env`, including the funded `HL_ACCOUNT_ADDRESS`, explicit `INITIAL_CAPITAL_USD` and chosen network. The unit requires explicit `EXECUTION_MODE=LIVE` before it can run. The daemon binds the operator port first and refuses file-managed LIVE startup when authentication or agent verification fails. Keep PAPER on another ledger and port.
5. Verify service state and authenticated readiness on loopback before routing HTTPS traffic. Preserve the original Host and WebSocket upgrade headers. Browser kill-switch calls must be same-origin. A change of upstream does not stop either service. Verify the displayed network, ledger and credentials before using emergency controls. Never allow a second writer for the live account.

### 4. Verify readiness and protection

1. Rehearse on a dedicated testnet account. Confirm venue, agent, account or vault, asset index, lot precision and effective sizing independently. Reconcile local positions, exchange positions and resting orders. A clean start requires resolving any differences.
2. For the legacy environment signer, an invalid LIVE request reports active PAPER plus a blocker and skips entries. The file-managed service stops on invalid setup. A configured wallet alone never establishes spendable funds, order acceptance or correct sizing.
3. Only an operator deliberately enabling execution should set LIVE. There is no separate arming step after startup. Check the network and mode again, then verify a recent clearinghouse sync, withdrawals available, open positions, daily limit and kill latch. If sync fails, treat exposure as unknown.
4. For any authorized test fill, reconcile filled quantity, average price, isolated margin, reduce-only stop ID, maker TP ID and remaining orders directly on Hyperliquid. Rehearse emergency handling on the isolated test account. Resolve every missing protection or partial close before further exposure.

## Exchange lifecycle and signing contract

1. Load `meta` and map each coin to its asset index, leverage limit and `szDecimals`. The native signer uses `rmp-serde` named MsgPack, Keccak256 and `k256`. Preserve `HlOrderWire` order **a, b, p, s, r, t, c** and `HlTriggerWire` order **isMarket, triggerPx, tpsl**. Reordering fields changes the hash.
2. Append the monotone millisecond nonce in big-endian order, vault marker and optional address, then optional expiry marker and timestamp. Hash the bytes into `connectionId`. EIP-712 uses domain Exchange, version 1, chain ID 1337, zero verifying contract and Agent source a for mainnet or b for testnet. Existing SDK vectors check the exact 65-byte signature on both networks.
3. [Verify the opening budget](../rust_core/src/hl_exchange/readiness.rs) against both ledger and venue. The snapshot must be ≤60 seconds old, on the current UTC day, with a matching positive day reference and loss below the limit. A failed account read invalidates it. A live ledger must match every exchange position by coin, side and size, with both local protection IDs. Those IDs alone cannot establish that the orders remain open. A paper ledger with activity cannot be reused for LIVE.
4. [Submit an entry](../rust_core/src/hl_exchange/entry.rs) using isolated `updateLeverage` up to integer leverage 3. For previously traded or attempted Unified markets, the executor can omit the write only when a fresh `activeAssetData` read confirms the owner, coin, isolated mode and exact integer leverage. Recheck quote age, cash and breaker before the IOC. Round the cap toward the permitted side of the bound. A missed IOC expires without a wider replacement. Ambiguous acknowledgment suspends new entries. Submission invalidates the account observation and any account poll already in flight.
5. After a confirmed fill, recompute size, notional, estimated fees and protection levels from executed quantity and price. Place a reduce-only market-trigger stop first. Attempt `updateIsolatedMargin` when the positive top-up toward target leverage is at least $0.50, then post a reduce-only `Alo` target. Failure in this sequence retains the fill and latches an entry hold. Inspect the actual protection and margin immediately.
6. Use `BatchModify` to tighten a known stop on a matching position. A rejected change leaves the existing trigger in place if still working and calls for operator verification. The executor does not blindly cancel or resubmit an unidentified stop.
7. [Close using reduce-only IOCs](../rust_core/src/hl_exchange/exit.rs) after checking each side and size against one fresh position snapshot. Simultaneous decisions share one batch. Verify response cardinality and unique fill IDs, then settle each result separately. Preserve protection through rejected or partial exits. A partial close releases proportional cost and funding and records `HL_PERP_PARTIAL_EXIT`. Count a completed round-trip only on the final sale. Unified cleanup checks `frontendOpenOrders` once for all completed exits, cancels surviving protection IDs and checks again on uncertainty.
8. If the position has disappeared, require complete `userFillsByTime` evidence for the stored order IDs, symbol, direction, time, quantity, unique trade IDs and USDC fees. [Settlement](../rust_core/src/engine/perp_exit.rs) uses the fill-weighted price. A flat snapshot alone produces no realized PnL. Missing evidence or a size mismatch requires reconciliation.

The model applies 4.5 bp to ordinary IOC fills and models funding in the engine. Native close evidence carries the reported fee. Account polling and order acknowledgments do not constitute a complete exchange accounting feed. Compare fills, funding, margin changes, fees and transfers to the venue ledger before relying on realized LIVE figures.

### Several signals on one decision

The [entry queue](../rust_core/src/engine/perp_entry.rs) plans all selected LIVE signals against the decision clock and starting budget before the first exchange call. It submits one order at a time. For a fill it finishes the stop, margin and target sequence and books the confirmed size before considering the next market.

After any submitted IOC, including an explicit miss, another candidate needs a fresh account read. The engine checks the daily breaker, available cash, observed positions and local protection IDs again. A failed read, mismatch or hold prevents another submission on that decision. A newer book is evaluated against the current clock. The order uses the smaller permitted quantity and the tighter directional bound from both plans. A buy takes the lower ceiling, a sell the higher floor. Both quotes must remain fresh at submission. An expired plan is never renewed by the second check. PAPER continues to apply its sequential cash and book checks.

## Dashboard protocol

| Interface | Contract |
| --- | --- |
| `POST /api/login` and `POST /api/logout` | Establish and clear the HTTP-only, SameSite=Lax operator session. |
| `GET /api/v5/status` and `/ws` | Portfolio snapshots include `hl_telemetry` and `hl_live_execution`. The [feed](../frontend/src/feed.ts) verifies a quiet stream over HTTP after 10s and replaces a stalled socket after 30s. |
| `GET /api/v5/live_readiness` | Authenticated, direct telemetry object. Includes `ledger_capital_usd`, `entries_blocked`, reason, active mode, network, configured status, daily loss threshold, sync time and exchange position count. The UI masks account and agent addresses. |
| `GET /api/v5/candles` | Ticker inspection with interval and end timestamp. |
| `POST /api/v5/kill_switch` | Authenticated, no payload. The dashboard requires a separate confirmation and suppresses duplicate submissions while pending. |
| `GET /metrics` | Authenticated processing and persistence telemetry. A LIVE decision can include synchronous exchange time. Historical paper tick measurements are local processing times. |

The [readiness panel](../frontend/src/live.ts) shows the configured threshold, latch reason and optional `daily_loss_pct`. When present, `daily_loss_reference_usd` and `daily_loss_trigger_usd` give the exchange reference and cutoff before display rounding. The reading compares the latest positive exchange value to its matching UTC-day reference and floors gains at zero. Missing, previous-day and stale observations display **No current reading**. A missing or stale account sync prevents LIVE entries. The dashboard never substitutes paper balances for exchange evidence.

| State | Operator interpretation |
| --- | --- |
| **Paper** | The portfolio is simulated. A configured wallet still affects the scope of an emergency halt. |
| **Live blocked** | The operator requested LIVE but configuration could not activate the signer. The engine skips new entries. |
| **Check sync** | Obtain fresh account evidence and verify exposure independently. |
| **Entries paused** | Read the blocker. A persistent reconciliation hold or ledger problem may need intervention. Emergency halt remains available. |
| **Check sizing** | Compatibility warning for an older daemon with no reported base and a balance below $10,000. |
| **Live** | Exchange mode is active. Approval, liquidation risk, margin and protection still require independent checks. |
| **Halted** | New entries are latched off. Exposure may remain. Verify the exchange immediately. |

In **Scanner**, the optional `listing_status` is `ACTIVE`, `UNLISTED` (absent from the catalog) or `DELISTED` (flagged by the venue). Unavailable rows retain any held side and cooldowns. Their cached quotes and features are hidden. READY means the engine's market filters passed for those sleeves. A and B share a cooldown display. C has a separate clock. The selected instrument's 14 fields report current observations and a dash indicates missing data. A market link here opens session VWAP and breakout bands.

Links under **Positions** and **Blotter** show trade levels and recorded exit marks where available. Perpetual `bullet_usd` is margin. `proceeds_usd` is returned cash, including released margin. The blotter uses the recorded exit price and leaves it blank when unavailable.

### Understanding order evidence

The authenticated `hl_live_execution` object includes the optional `depth_reference_usd` and the current `depth_share_pct` when the opening budget is valid. The entry panel lists up to five checks from the newest 32 saved in `hl_entry_attempts`. Older ledgers load with an empty list. The panel tracks selected LIVE candidates reaching order planning. A market that failed the signal filters or lost the slot ranking will have no attempt.

| Outcome | Meaning |
| --- | --- |
| `depth_skipped` / `skipped` | The reduced plan failed a size or cost gate, or the executor stopped before sending an IOC. No position is booked. |
| `no_fill` / `rejected` | The venue explicitly reported that the IOC could not immediately match or returned another order rejection. Confirmed quantity is zero. |
| `unconfirmed` | The acknowledgment was missing or ambiguous. Quantity remains unknown. Check the venue and entry hold before taking action. |
| `partial` / `filled` | The venue acknowledged a positive quantity. Only this quantity sets the ledger position, margin and protection. |

An optional `skip_reason` narrows a local skip to initial book, size or cost checks (`plan`), account or protection checks (`account`), a new book or cash constraint (`recheck`), quote age (`expired`) or other setup and submission checks (`preflight`). Missing timing and fill data on a local skip mean no IOC was sent. A zero initial quantity can mean planning failed before a size was available.

New confirmed IOC trade events also contain `diagnostics.hl_ioc`. Compare planned, post-depth (`depth_qty`), sent and filled base units, decision mid, limit and average execution price. Decision-to-send includes earlier orders on the same tick, checks and setup. Response time includes network and venue processing. Both use local timestamps. Use venue fill history for the actual fill time. Stop overshoot reports the adverse distance from the decision stop in basis points, rounded to the exchange tick for LIVE when precision is known.

## Emergency response

A confirmed manual or automatic stop displays **Kill switch engaged** above the execution panel. The **Execution** link turns red and reads **Halted**. Select it to check the cause and exchange status. A pending request or a temporary entry pause does not light this indicator. If the feed drops, the last confirmed halt stays visible until a fresh readiness response reports the latch clear. A halt alone does not confirm that the account is flat.

1. Open **Execution → Kill switch**. Review the scope. Escape or Cancel sends no request. **Activate kill switch** submits one same-origin POST using the operator session. Authentication failure requires a fresh login. Never treat a browser timeout as proof that the action failed.
2. The [emergency path](../rust_core/src/hl_exchange/emergency.rs) latches immediately, attempts to persist the halt, then waits for an in-flight entry to finish. With no configured wallet it returns without exchange actions. **With a configured wallet, even in PAPER**, it attempts account-wide cancellation and reduce-only IOC closes for observed perpetual positions on the account or vault. The emergency price limit is approximately ±4% from its reference. Partial or rejected IOC fills can leave unprotected residuals.
3. `kill_switch_active: true` acknowledges the latch. `halt_persisted: false` means the halt is process-local. Do not restart in that state. `attempted_cancellations` and `attempted_closes` count requests. `canceled_orders` counts acknowledged cancellations. `flattened_positions` counts full closes confirmed absent on follow-up. Unknown residual counts are `null`. `exchange_clear` requires both follow-up reads to report zero.
4. Verify orders, fills, net size and remaining margin at the venue, including manual trades. Use independent venue controls for residual exposure or an unreachable daemon. Preserve a timestamped copy of the ledger, history, guard, mirror and logs. Compare every local position with exchange evidence. An emergency flatten does not invent ledger exit prices.

### Daily breaker and recovery

The [daily breaker](../rust_core/src/hl_exchange/risk.rs) uses the first positive account observation on the UTC day. A drop from $50,000 to $49,000 meets the default 2.0% threshold. A later zero or negative value also trips the breaker. The same emergency path handles manual and automatic halts. Midnight rolls the reference forward on a positive sample. It never clears a halt. Deposits and withdrawals affect the measurement and missed polls can conceal intervening losses.

The order gate and emergency check both compare the balance with the unrounded trigger. The cutoff includes equality. For example, a $1,842.00 reference at 2% halts at $1,805.16. A reading one micro-USDC higher stays above the threshold. A 15-second supervisor interval, network latency, price movement and incomplete fills can produce larger losses.

The daemon persists the account and network fingerprint, UTC day and value, `entry_hold` and `halt` in the guard. A non-emergency hold prevents additional entries without commanding an account-wide close. A restart restores these interlocks. A different trading account or network cannot reuse a bound guard in LIVE.

There is **no HTTP reset**. Keep the writer isolated and reconcile the cause, remaining orders, fills, ledger and margin before any authorized recovery. Preserve the account binding and same-day loss reference. Never discard or regenerate the guard to resume trading. Clearing a hold or halt is an offline, operator-reviewed state change with the writer stopped and a verified backup. Verify the resulting state in isolation before authorizing any exchange execution. Use a separate uncredentialed PAPER directory for investigation.
