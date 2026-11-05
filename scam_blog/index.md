---
title: "Mint Authorities Are Easy, Liquidity Rugs Are Harder: Unmasking an $8M/Year Solana HFT Wash-Trading Syndicate"
date: 2026-11-05T22:30:00Z
updated: 2026-11-05T23:15:00Z
author: "Quantitative Systems Engineering"
description: "How a single anomalous -$19.05 fill in our native Rust Solana HFT daemon led us down a 28-cycle on-chain rabbit hole—uncovering an automated 1,175-SOL PumpSwap rug-pull state machine netting ~$22,000/day, and how we patched our execution shield in 60 seconds to front-run their very next rug."
slug: "unmasking-600-sol-pumpswap-serial-rug-syndicate"
tags:
  - solana
  - market-microstructure
  - hft
  - rust
  - on-chain-forensics
  - defi
  - mev
categories:
  - Systems Engineering
  - Market Microstructure
readingTime: "14 min read"
draft: false
---

# Mint Authorities Are Easy, Liquidity Rugs Are Harder

*November 5, 2026 · 14 min read*

I started out building our native Rust Solana HFT daemon to capture short-horizon momentum breakouts across decentralized constant-product pools — but today, I ended up spending fifteen hours doing on-chain forensic accounting instead. In this process, I ran headfirst into a market microstructure problem on Solana that people don’t usually talk about with enough quantitative precision: **industrialized, state-machine liquidity rug-pulls disguised as organic breakout volume.**

I was auditing our Rust execution telemetry at `07:40 UTC` this morning when an anomalous `-$19.05` runner fill at `07:39:41 UTC` (`Slot 465,624,150`) caught my eye.

Two minutes earlier, our sub-slot discovery and execution engine had bought **`$56.24`** of a newly trending PumpSwap token called **`ZELDA`** (`Ocarina of Time`, mint [`1wo4sTf7xWmHkJvC7FSd5itwxPzSGcLc4a5c8S4NQvo`](https://solscan.io/token/1wo4sTf7xWmHkJvC7FSd5itwxPzSGcLc4a5c8S4NQvo)). At first, the trade textbook-executed our two-stage wave-scalp state machine:

1. **Entry (`07:35:52 UTC`):** The pool cleared our baseline `$50,000` liquidity gate with `$115,000+` in reserves, zero mint authority, zero freeze authority, and a blistering `1.93x` buy-to-sell ratio (`1,233` buys vs. `640` sells over 5 minutes). Our daemon sized a `$56.24` entry.
2. **Wave Take-Profit (`07:37:18 UTC`):** Price surged past our `+8.5%` first-wave target (`action_code = 1`). The engine unloaded **60% of the inventory** (`$33.74` cost basis) into the bid wave for **`+$2.61` net realized profit** (after Jito Frankfurt tip and 25 bps DEX fees) and ratcheted our protective stop-loss up to `+2.5%` above entry (`safe_entry * 1.025`).
3. **The Single-Slot Cliff (`07:39:41 UTC`, `Slot 465,624,150`):** Without traversing a single intermediate price tick between `+8.5%` and `+2.5%`, the remaining **`$22.50` runner** collapsed **`-84.7%` in a single 400ms Solana slot**, triggering an emergency stress exit (`action_code = 4`) for a `-$19.05` realized loss on the runner (`-$16.44` net on the trade).

On a constant-product automated market maker ($x \cdot y = k$), organic sell-side order flow almost never teleports price down `-84.7%` in one slot on a `$144,000` TVL pool unless a single entity dumps ~60% of the circulating supply in one atomic bundle. Even then, the constant-product curve leaves substantial base-asset reserves in the vault. Here, the pool's WSOL reserve didn't just drop — it evaporated from **`751.3164 SOL` (`$72,021`)** down to **`0.000000001 SOL`** *(literally 1 lamport left behind)*.[1](#user-content-fn-1)

When I pulled the raw Helius RPC transaction trace for `Slot 465,624,150` and walked the funding graph backward and forward, I realized `ZELDA` wasn't a one-off scammer launching a meme coin from their bedroom. We had stumbled onto an **industrialized, fully automated rug-pull syndicate** operating a revolving **`~1,100–1,175 SOL` (`~$105,000–$112,600 USD`) working bankroll** that executed **28 consecutive unlocked-LP rug-pulls in 15.5 hours** (`~1.8 rugs/hour`, or `~40+ rugs/day`) — netting **`+153.44 SOL` (`~$14,270 USD`) in a single day**, or an annualized run-rate of **`~$8.0M/year`**.

---

### No more simple mint-authority rugs?

Every retail trading bot and DEX aggregator on Solana makes the same baseline security promise to its users: *we check the SPL token contract before buying so you don't get rugged.* And almost every naive scanner effectively handles this the same way — by deserializing the 82-byte SPL Token (`TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA`) mint account layout and checking two boolean flags:

1. `mintAuthority == COption::None` (bytes `0..36`) — the creator cannot print infinite tokens and dump them on the pool.
2. `freezeAuthority == COption::None` (bytes `46..82`) — the creator cannot freeze buyer token accounts (honeypot).

While that heuristic held up in 2023 (and still filters out the lowest-effort script kiddies), on-chain predators adapted faster than retail tooling. Once every copy-trading bot, Telegram sniper, and DEX UI started displaying green checkmarks whenever `mintAuthority` and `freezeAuthority` were renounced, adversarial operators simply moved one layer down the stack: **from the token contract to the AMM liquidity pool invariants.**[2](#user-content-fn-2)

When Pump.fun introduced `PumpSwap` (`pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA`), tokens that graduated from the canonical bonding curve had their liquidity permanently locked by burning the LP tokens. However, `PumpSwap` *also* exposes a permissionless `CreatePool` instruction allowing any wallet to manually seed a custom constant-product pool for any arbitrary SPL token — and by default, **the resulting LP tokens are minted directly to the deployer wallet completely unlocked.**

The momentum-bot feedback loop

**On a canonical graduated pool.** The creator renounces mint/freeze authorities *and* the migration program permanently burns 100% of the LP tokens. A `600 SOL` WSOL vault guarantees `600 SOL` of continuous constant-product exit liquidity along $x \cdot y = k$.

**On a manually seeded PumpSwap pool (`lpLockedPct = 0.0%`).** The creator renounces mint/freeze authorities (lighting up green security checkmarks on basic scanners) and seeds `600 SOL` into the vault, *but retains 100% of the unlocked LP tokens*. The apparent `$120,000+` pool depth is an illusion that can be atomically withdrawn in a single `PumpSwap: Withdraw` instruction (`1 lamport` left behind!).

Let’s examine the exact forensic trace of `ZELDA` to see how this breaks the standard momentum-trading lifecycle.

---

### Forensic trace of the `ZELDA` incident (`07:23:12 UTC` – `07:55:49 UTC`)

To understand why our v1 discovery engine bought `ZELDA` in the first place, I reconstructed every slot of Cycle #3 (`ZELDA`) from the moment the syndicate's previous rug swept its capital to the moment `ZELDA`'s loot was forwarded to Cycle #4.

In a typical organic token launch, a developer deploys a token, seeds a modest liquidity pool (`5–50 SOL`), and hopes social media traction drives volume. This syndicate does the exact opposite: they show up with **`1,119.18 SOL` (`~$107,300 USD`)** of their own capital, seed a massive **`600.00 SOL` (`~$57,500` WSOL / `$115,000` total TVL)** pool to bypass institutional `$50k–$100k` minimum-liquidity filters, and use the remaining **`~519 SOL`** across ~80 sybil wallets to manufacture **`$735,761`** of synthetic wash volume in 11 minutes *(because why wait for organic volume when you can rent it for 10 bps?)*.

Here is the exact slot-by-slot ledger trace of the 33-minute `ZELDA` cycle:

| Timestamp (UTC) | Solana Slot | Transaction Signature | On-Chain Action & Exact Balance Flow |
| :--- | :---: | :--- | :--- |
| **`07:23:12`** | `465,620,210` | [`31cg8At4skFd...`](https://solscan.io/tx/31cg8At4skFd) | Cycle #2 collector wallet sweeps **`1,119.1756 SOL`** into fresh Splitter Wallet `HD7eZ9LPHbHthmBdRpNYWQAX3u1TnwdUoAyGqkMFGjGH`. |
| **`07:25:26`** | `465,620,480` | [`3bpngRKs2AWv...`](https://solscan.io/tx/3bpngRKs2AWv) | Splitter dispatches **`533.3436 SOL`** across the fixed wash-wallet swarm and **`585.8320 SOL`** to Hop Wallet `G1YMrbu6KS1qSWmvpEDyWWt1vArWAULaAVAiVy8cQHAC`. |
| **`07:25:56`** | `465,620,290` | [`5ABje14jRzw8...`](https://solscan.io/tx/5ABje14jRzw8) | Hop Wallet forwards **`585.8320 SOL`** to a freshly generated `ZELDA` Deployer Wallet [`Ep3mmATdCbdbf7YYNR7kjPLmWnw45CeVQhXSeqqPjuqC`](https://solscan.io/account/Ep3mmATdCbdbf7YYNR7kjPLmWnw45CeVQhXSeqqPjuqC). |
| **`07:28:08`** | `465,620,905` | [`2EvNyyuV7JYL...`](https://solscan.io/tx/2EvNyyuV7JYLCbrMNkZv5yUm82oejuC7n4nhHUgPG7uFN7Dvm1b8kXLZpaPVkV1DzFwJ4i1s7FQZsjYzEr3dSvsY) | `Ep3mmATd...` invokes `PumpSwap: CreatePool` for `ZELDA` (`1wo4sTf7xWmHkJvC7FSd5itwxPzSGcLc4a5c8S4NQvo`) at pool [`AzFr2jRgcQKabQ4xuGufGBTtaFqHN86LMNHRKR6Bm9gs`](https://solscan.io/account/AzFr2jRgcQKabQ4xuGufGBTtaFqHN86LMNHRKR6Bm9gs), depositing **`600.0000 SOL`** (`580.00 SOL` from `Ep3mmATd...` + `20.00 SOL` from side-wallet `DhWiyZvA...`) and receiving **`240,687.35` unlocked LP tokens** (`2CtEXt...`). |
| **`07:28:10`** | `465,620,913` | [`5tp6PKvCoZMN...`](https://solscan.io/tx/5tp6PKvCoZMN) | Exactly 8 slots (2 seconds) later, `Ep3mmATd...` calls `CreateLookupTable` + `ExtendLookupTable` to compress account metas for the sybil wash-trading swarm. |
| **`07:28–07:39`** | `465,620,914`–`465,624,149` | *(1,873 wash + retail swaps)* | 21 Type-A wash wallets + 60 Type-B micro-wallets execute high-frequency buy/sell loops (`1,233` buys / `640` sells, **`$735,761` volume**). External snipers and momentum bots pile in, expanding the pool's WSOL vault from **`600.0000 SOL` to `751.3164 SOL`** (`+151.3164 SOL`). |
| **`07:39:41`** | `465,624,150` | [`6rZMGDabUmf2...`](https://solscan.io/tx/6rZMGDabUmf2DZx7taecVJnqg7Q2Ao2PAtCv1JQneVRdP7wufDYCY5mw3j1hpkmcvohrdhsqT9yPUem1juSqftM) | **THE RUG:** `Ep3mmATd...` calls `PumpSwap: Withdraw`, burning all `240,687.35` LP tokens and draining **`751.316410718 SOL` (`$72,021 USD`)** from pool `AzFr2j...` down to **`0.000000001 SOL`** (`1 lamport`). `Ep3mmATd...` jumps from `5.7990 SOL` to **`757.1154 SOL`**. |
| **`07:45:53`** | `465,625,892`–`465,625,895` | [`4reG7fgsJq7B...`](https://solscan.io/tx/4reG7fgsJq7B) *(+60 sweeps)* | All ~60 active wash-trading sub-wallets sweep their remaining **`417.5554 SOL`** back into `Ep3mmATd...`, consolidating **`1,174.6708 SOL` (`$112,605 USD`)** in the deployer wallet. |
| **`07:55:49`** | `465,628,692` | [`3neEvJBMcQu2...`](https://solscan.io/tx/3neEvJBMcQu2) | `Ep3mmATd...` sweeps 100% of its **`1,174.6708 SOL`** (`0.0000 SOL` left behind) to Pass-Through Wallet `632brFHPw5AzNKTr3JdbSjMFAbza8WU4ZcHBrUd8BLLX` → Cycle #4 Splitter `GTdoUpFRPvQXwQsh3bUe7nSvH6dREsG2ycLeBgvtWkPp`, locking in **`+55.4952 SOL` (`+$5,320.02 USD`) net profit**. |

Look closely at the accounting between `07:23:12 UTC` and `07:45:53 UTC`:

1. The syndicate entered Cycle #3 with **`1,119.1756 SOL`**.
2. They locked `600.0000 SOL` into the `ZELDA` pool and armed their wash-trading swarm with the remaining **`519.1756 SOL`** (`513.3436 SOL` across the wash wallets after `DhWiyZvA...` contributed `20 SOL` to the pool, plus `5.8320 SOL` kept in `Ep3mmATd...` for gas/ALT creation).
3. Over the next 11 minutes, the wash-trading swarm intentionally net-bought into the pool to manufacture a smooth upward price curve and a `1.93x` buy/sell ratio. In doing so, the wash swarm's combined wallet balance dropped from `519.1756 SOL` down to `423.3544 SOL` (`417.5554 SOL` in the sub-wallets + `5.7990 SOL` in `Ep3mmATd...`) — meaning **`95.8212 SOL`** of the pool's `+151.3164 SOL` WSOL expansion came from the syndicate buying its own pool (minus DEX protocol fees and Jito tips).
4. Where did the remaining **`+55.4952 SOL` (`+$5,320.02 USD`)** in the WSOL vault come from? **External retail traders, Telegram copy-bots, and momentum engines** (including `$16.44` from ours!) that bought the manufactured breakout and were still holding `ZELDA` at `Slot 465,624,150`.

When `Ep3mmATd...` executed `6rZMGDabUmf2DZx7taecVJnqg7Q2Ao2PAtCv1JQneVRdP7wufDYCY5mw3j1hpkmcvohrdhsqT9yPUem1juSqftM` (`PumpSwap: Withdraw`), it simultaneously reclaimed 100% of its `600.0000 SOL` seed capital, 100% of the `95.8212 SOL` its wash-wallets had net-injected into the pool, and 100% of the `55.4952 SOL` deposited by external buyers.

---

### The 5-stage state machine & daisy-chain topology

If `Ep3mmATdCbdbf7YYNR7kjPLmWnw45CeVQhXSeqqPjuqC` had simply sent that `1,174.6708 SOL` to Binance or Kraken, the story would end there. Instead, at `07:55:49 UTC` (`Slot 465,628,692`), `Ep3mmATd...` transferred its entire `1,174.6708 SOL` balance to `632brFHPw5AzNKTr3JdbSjMFAbza8WU4ZcHBrUd8BLLX`, which immediately forwarded the funds to `GTdoUpFRPvQXwQsh3bUe7nSvH6dREsG2ycLeBgvtWkPp` — and 60 seconds later, **the exact same 3-batch dispersion pattern fired again.**

By writing a recursive Helius RPC graph walker that traced 100%-balance transfers (`>1,000 SOL`) backward to `06:10 UTC` and forward to `21:57 UTC`, I discovered that `ZELDA` was merely **Cycle #3 of 28 consecutive rug-pull cycles** executed by a single autonomous state machine over 15.5 hours:

```text
┌───────────────────────────────────────────────────────────────────────────────────┐
│             THE "600-SOL PUMPSWAP" 5-STAGE AUTOMATED STATE MACHINE                │
│         (Revolving Working Bankroll: ~1,100.00 – 1,175.88 SOL / ~$110k USD)       │
└───────────────────────────────────────────────────────────────────────────────────┘
                                         │
                                         ▼
  ┌──────────────────────────────────────────────────────────────────────────────┐
  │ STAGE 1: SPLITTER & HOP DISPERSION (~2–3 mins)                               │
  │ • Fresh Splitter Wallet receives ~1,100–1,175 SOL from Cycle N-1.            │
  │ • IF Bankroll >= ~1,175 SOL:                                                 │
  │     └──► Skims ~75.0 SOL (~$7,000 USD) to Cold Treasury Branch; resets       │
  │          working capital to ~1,100 SOL (observed in Cycles #6 and #22).      │
  │ • Executes 3 Batch Transfers (~534.67 SOL total):                            │
  │     └──► Funds 21 FIXED Type-A Wash Wallets with ~25.0–25.9 SOL each.        │
  │ • Sends remaining ~585–641 SOL ──► [Pass-Through Hop Wallet]                 │
  │     ├──► Disperses ~79 SOL across ~60 Type-B Micro-Wash Wallets              │
  │     └──► Forwards ~560–585 SOL ──► [Fresh Cycle N Deployer Wallet]           │
  └──────────────────────────────────────────────────────────────────────────────┘
                                         │
                                         ▼
  ┌──────────────────────────────────────────────────────────────────────────────┐
  │ STAGE 2: ATOMIC POOL CREATION & ALT SETUP (2 seconds / 8 slots)              │
  │ • Deployer mints 100,000,000,000 (100B) SPL tokens (6 decimals).             │
  │ • Renounces mintAuthority (None) & freezeAuthority (None) to pass v1 checks. │
  │ • Calls PumpSwap: CreatePool (pAMMBay6...):                                  │
  │     └──► Seeds 600.00 SOL (580 SOL from Deployer + 20 SOL from DhWiyZvA...). │
  │     └──► Receives ~240,687 LP tokens — kept 100% UNLOCKED in Deployer.       │
  │ • Calls CreateLookupTable + ExtendLookupTable 8 slots later for swarm.       │
  └──────────────────────────────────────────────────────────────────────────────┘
                                         │
                                         ▼
  ┌──────────────────────────────────────────────────────────────────────────────┐
  │ STAGE 3: SYBIL WASH-TRADING SWARM (5 to 45 mins)                             │
  │ • 21 Type-A Wallets + 60 Type-B Wallets fire 1,200–1,900 rapid swaps.        │
  │ • Generates $500k–$1.2M synthetic volume with a ~1.9x Buy/Sell ratio.        │
  │ • Forces pool onto GeckoTerminal 5m Trending & DexScreener Hot Pairs.        │
  │ • External retail & momentum bots buy in, pushing WSOL vault > 650–755 SOL.  │
  └──────────────────────────────────────────────────────────────────────────────┘
                                         │
                                         ▼
  ┌──────────────────────────────────────────────────────────────────────────────┐
  │ STAGE 4: SINGLE-SLOT LP WITHDRAWAL RUG (1 slot / 400ms)                      │
  │ • Triggered when external net inflows hit target OR max timer expires.       │
  │ • Deployer calls PumpSwap: Withdraw + SPL Burn on 100% of LP tokens.         │
  │ • Atomically drains all 650–755 SOL from pool vault down to 1 lamport.       │
  │ • Token price instantaneously drops -84% to -99.99% in a single block.       │
  └──────────────────────────────────────────────────────────────────────────────┘
                                         │
                                         ▼
  ┌──────────────────────────────────────────────────────────────────────────────┐
  │ STAGE 5: 80-WALLET SWEEP & DAISY-CHAIN HANDOFF (5–10 mins)                   │
  │ • All ~80 wash-trading wallets sweep remaining SOL back into Deployer.       │
  │ • Deployer reconstitutes the full ~1,100–1,175 SOL bankroll (+ cycle PnL).   │
  │ • Deployer sweeps 100% of balance (0.0000 SOL left) ──► New Hop Wallet ──►   │
  │   New Cycle N+1 Splitter Wallet. State machine loops within 60 seconds.      │
  └──────────────────────────────────────────────────────────────────────────────┘
```

What makes this architecture so striking from a systems-engineering perspective is its **automated capital-management watermark**. Notice how the working bankroll fluctuates in a tight band between **`1,099.45 SOL`** and **`1,175.88 SOL`**. Whenever a jackpot cycle pushes the consolidated bankroll up to the **`~1,175 SOL` upper threshold**, the state machine automatically skims **`~75 SOL` (`~$7,000 USD`)** into a cold profit-extraction branch and resets the active working capital back to **`~1,100 SOL`**:

- After Cycle #3 (`ZELDA`) jumped the bankroll from `1,119.18 SOL` to **`1,174.67 SOL`**, the bot ran two flat cycles (`Cycles #4–5`) and then **skimmed `75.22 SOL` (`~$7,190 USD`)** during Cycle #6 (`10:37:19 UTC`), resetting the working balance to **`1,099.45 SOL`**.
- Over the next 15 cycles (`Cycles #7–21`), steady `+0.5` to `+3.9 SOL` grinds plus another massive **`+53.98 SOL` (`+$5,150 USD`)** jackpot in Cycle #21 (`16:09:29 UTC`) pushed the bankroll right back up to **`1,175.88 SOL`**.
- Right on cue, in Cycle #22 (`17:20:22 UTC`), the bot **skimmed another `75.03 SOL` (`~$7,170 USD`)** to cold storage, resetting the working balance to **`1,100.85 SOL`**.

Here is the complete, unbroken 28-cycle ledger chain we reconstructed across 15.5 hours on November 5, 2026 (`06:10 UTC` – `21:57 UTC`):

| Cycle # | End Time (UTC) | Duration | Pool Deployer / Collector Wallet | Cycle Splitter Wallet | Bankroll Swept (SOL) | Net Cycle PnL / Treasury Skim |
| :---: | :---: | :---: | :--- | :--- | :---: | :--- |
| **1** | `06:13:16` | — | `7Bzf9u4Hp2WXNucEaGsQeaNzjzEXBALdpGWXiDggEAug` | `4mGcLLQ6eyPNe7nT8WFF84TsrwAjFnwzttsvnfQ1aXWk` | **`1,115.16 SOL`** | *Baseline observed* |
| **2** | `07:22:56` | `69m` | `7htfEUub11qTzxwLVNskPUmZbsL4JbmR29CTocd8Ynrc` | `HD7eZ9LPHbHthmBdRpNYWQAX3u1TnwdUoAyGqkMFGjGH` | **`1,119.18 SOL`** | **`+4.02 SOL`** |
| **3 (`ZELDA`)** | `07:55:49` | `33m` | `Ep3mmATdCbdbf7YYNR7kjPLmWnw45CeVQhXSeqqPjuqC` | `GTdoUpFRPvQXwQsh3bUe7nSvH6dREsG2ycLeBgvtWkPp` | **`1,174.67 SOL`** | **`+55.49 SOL` (`+$5,320`)** |
| **4** | `08:40:39` | `45m` | `4fFfhS5wCGfoXWNi7oz6vKbd7pTQ2t5Efb9FqNjLNd1K` | `DjJYkEnCgk72jwwuM25kpNBACK6827yPz67BsTeQv3gd` | **`1,174.56 SOL`** | `-0.11 SOL` |
| **5** | `09:44:12` | `64m` | `G1NdAgbHfs1ML2vFuh9JrwuCpby956c1zKcfBGG5jiqP` | `5K8Mb2PCfsgq4aAmVwHULDJZAaVAn4oC9zQRRTEJZ8a9` | **`1,174.67 SOL`** | **`+0.11 SOL`** |
| **6** | `10:37:19` | `53m` | `EfhcHWcgYTLbKghDcEXj6r1r4y7KvXkB8cPmB7pMJhES` | `7JuqAm7erNCfMCPJW6jMwjV3gpc5jgmpxbRL9c27se9K` | **`1,099.45 SOL`** | *(Skimmed `75.22 SOL` to cold treasury)* |
| **7** | `10:43:36` | `6m` | `6RmmAcTxmr9JskZ1g7cJdAd8AycB763kUkDyx9uCfgC1` | `46qpFeFj4dfs2VAjV3MGP2qD2jBipmcnV9749mt85QSW` | **`1,099.91 SOL`** | **`+0.46 SOL`** |
| **8** | `10:51:50` | `8m` | `66DNRD9DGqco4pnDAz7SGzxgXbqU3jNxpidJz2ukPzZa` | `6rCNikwsZgBziU9eEoB2Ryew4k5D26rqSPAB3bbhmHnr` | **`1,101.20 SOL`** | **`+1.29 SOL`** |
| **9** | `11:12:15` | `20m` | `5R7FhpMYUAg1h9wDRPj156NicqwTJdD8pnsUTb6Hvc8E` | `9Sms6m1w5sSLqYFYgNsUpkG2Ym4aBWyFbbKcbHSPQgnz` | **`1,103.19 SOL`** | **`+1.99 SOL`** |
| **10** | `12:35:28` | `83m` | `8hHRtmhtt3zigom4yw9SauQzv91UvPM36c8wgqhsS5QY` | `Fv4CJivQJ6UpbHZXLujSpuTSjJqr8z1i1bn4p49eBYQJ` | **`1,106.93 SOL`** | **`+3.74 SOL`** |
| **11** | `12:50:27` | `15m` | `GJYp2o6u6sUDvRyXMLbNZUxSRS77nYWtT82xgDFnefg9` | `DKnM1NdhpjhRNDiEEpGFAcfPYQYUJFJKQRJRmGjBeAfB` | **`1,108.11 SOL`** | **`+1.18 SOL`** |
| **12** | `13:02:46` | `12m` | `GFfP4Y2Z8q4bUTo1mQCJcRiRbSDxi3ZMicwhk47FSomz` | `DJiMpFU7cDNQcL2pYvdh4ELXPB9qcaQirksfC4XbU4C3` | **`1,108.90 SOL`** | **`+0.79 SOL`** |
| **13** | `13:21:41` | `19m` | `DMNNqNMHxnCiXi8pes8G5CcNCn7hZNwUzWHZsBipH5xy` | `6F6x4ZV4ao2pzkiJfbj5f8Q5Vf3NDLFJbVtL7AYaik49` | **`1,110.48 SOL`** | **`+1.58 SOL`** |
| **14** | `13:49:42` | `28m` | `8VETu6Zhyur3QFkSiBM9NKtUtDbvZAZVF7V43rqGS4b2` | `utgWfFAso4tLEVUbNeLpjg2GUqPYJTWXoh51QjRao3K` | **`1,113.07 SOL`** | **`+2.59 SOL`** |
| **15** | `14:06:55` | `17m` | `HgG6isvwRcMo5sTrCLyzWqmEC6poy9uzoWiXD4gzBKDh` | `3ik4EqtRKsu3SAD2N7pgsQXVKj9wKAyEXahe27b9EJuq` | **`1,114.87 SOL`** | **`+1.80 SOL`** |
| **16** | `14:14:13` | `7m` | `12F8SdPoyPv5VMfbhfDTjQrj5Vjh5zewWKeVGVWZmsv4` | `7k9Hqgt7HWgJRFVusCo3FW4GRVhA6AngAxsidpYRy3jz` | **`1,115.43 SOL`** | **`+0.56 SOL`** |
| **17** | `14:54:04` | `40m` | `8xUzqrsK9hgtEanZVDZvgKvfLdxUh9HGmt3VnkKCJcvX` | `FZk5222tb1mQY8RZvhMEZwE5uRiEMUpLe7TvqnbMCbWt` | **`1,119.32 SOL`** | **`+3.89 SOL`** |
| **18** | `15:06:15` | `12m` | `AH2KN3MevQDtAyrGHo3X1xnBuLse93SDbntV6GYyYfZL` | `9qR9LMnd8EcdeupAuTLDNnEYHpCq9BjqotAszFd1RFRg` | **`1,120.20 SOL`** | **`+0.88 SOL`** |
| **19** | `15:10:57` | `5m` | `F2x9MrgtsK8iHU8eUXtWjA1bUz9frBF9ysXTVCa5gSER` | `AdQcBduSQ1ccfs9HS7ezDT7zSnCwSrEDUfpJgnDmtjF` | **`1,120.40 SOL`** | **`+0.20 SOL`** |
| **20** | `15:30:25` | `19m` | `GhBm2Lh77btr1G7FjEUrBt1cBGgSAeTwRnF6emQFeLgj` | `3FQswdmbfxBfQoiqW7PSkZXQ9UKAKaEpid38U2ongNfo` | **`1,121.90 SOL`** | **`+1.50 SOL`** |
| **21** | `16:09:29` | `39m` | `zCceMEb1yfZXWTty3YQhxqe9rUjA8dJozh1vR5AEiH9` | `7BKLuyHpCMqq2xpaM4CjsvMUxY3P7xGcvKdZTdmzwxdR` | **`1,175.88 SOL`** | **`+53.98 SOL` (`+$5,150`)** |
| **22** | `17:20:22` | `71m` | `38dauBESnyosLirsPmBRVpqFWdhFbAeMsgdCY4u9C1qn` | `8qh9eochQUXMahbXfhdBV4qkiAgZvdTSSdJvP5oJauuw` | **`1,100.85 SOL`** | *(Skimmed `75.03 SOL` to cold treasury)* |
| **23** | `18:21:06` | `61m` | `8XUMnp7zihJ41AXrCnmJHxqyjySDRnV9MbmnWAY82yPQ` | `3NYZeaBSsaZzonmebnnTkUUEYMxGJpRTBy5Bw25Myyk7` | **`1,104.69 SOL`** | **`+3.84 SOL`** |
| **24** | `18:50:00` | `29m` | `8MVs1a3gVeoyrdJoQBfjX2fj292Dh1u3sbU8gQes8Dzi` | `9WniLwLBVUTWrhGBeFmnvhfzvyuqHdb4pMem1VeULKzk` | **`1,107.31 SOL`** | **`+2.62 SOL`** |
| **25** | `20:34:13` | `104m` | `72QPvxAuGowujibKSsPLZ67RAaTnMieWr9HaNcHxBNV2` | `2YSMLXXVJqN9NwzPDX93Ltj4K9uAwgAQzQg9wqti39q5` | **`1,111.14 SOL`** | **`+3.83 SOL`** |
| **26** | `20:46:27` | `12m` | `HwAyidJVbHbmiic98nYoXcXXGNg3SByQoEDFFdBz731D` | `ApXvfX27krS58afHmhH6hZZGbCMTe4TfgSGPbmE8bDwJ` | **`1,111.98 SOL`** | **`+0.84 SOL`** |
| **27** | `21:25:29` | `39m` | `H45qAPdUSBuvY3NhQAV7wB9zFZ1EJSh2S1dnRJmiVSxm` | `AcGg1WZSdrNLQRBtxRprTnZDvkSGQkXoraJno2BdoQH2` | **`1,115.14 SOL`** | **`+3.16 SOL`** |
| **28** | `21:56:58` | `31m` | `5HpYryt6RWGkeCufoWoLUXMd8jfdJ4qGFaKbWoVERHvC` | `EpTgVRdTPPmqQ1QG1NEvyzA7LH3BLJihT5rw5g2KWWMx` | **`1,118.35 SOL`** | **`+3.21 SOL`** |

*(Note: While 18 of the cycles above ran full 15–104 minute wash campaigns, 10 rapid cycles terminated in 5–15 minutes whenever early organic order flow caught on or sniper bots entered immediately — yielding 28 total unbroken cycles in 15.5 hours.)*

---

### Rotating deployers, fixed sybils (because of course they did)

Why did the syndicate go through the trouble of generating 28 fresh Deployer Wallets, 28 fresh Pass-Through Hop Wallets, and 28 fresh Splitter Wallets in a single day?

Because existing blacklist databases (RugCheck creator history, BullX/Photon dev-wallet trackers, and Cielo/Arkham labels) index risk *by deployer address*. When a trader opens a chart on DexScreener or Photon and checks the "Dev Wallet," they see `Ep3mmATd...` — a brand-new address funded 140 seconds ago via an unlabeled hop wallet (`G1YMrbu6...`) with zero prior rugged tokens in its history.

1. Scammer rotates the Splitter Wallet — *fresh address!*
2. Scammer routes through a Pass-Through Hop Wallet — *fresh address!*
3. Scammer deploys the pool from a brand-new Deployer Wallet — *clean creator history!*
4. Scammer funds the **exact same 21 fixed Type-A wash-trading wallets** on every single cycle — *(oops!)*

Why didn't they rotate the 21 Type-A wash-trading wallets too? Laziness is part of it, but the deeper reason is **Solana account rent and Address Lookup Table (ALT) orchestration overhead**. Keeping 21 persistent high-balance (`~25.0–25.9 SOL`) wash-trading keypairs pre-warmed with WSOL Associated Token Accounts (ATAs) and deterministic signing pipelines makes it trivial to pack multi-wallet wash swaps and `ExtendLookupTable` instructions without leaking rent or hitting state-bloat edge cases.

Across every single cycle in our 28-cycle ledger — whether you inspect splitter batch transactions `2n8YqySoj7Dm...`, `5AgT8PBHo43d...`, or `32JHwvypAQfd...` — the syndicate's splitter wallet repeatedly sends **`25.0 to 25.9 SOL`** to the **exact same 21 fixed Type-A sybil wallets**, including:

- [`DhWiyZvAzCGupJHZfyWswjvufQic2MawPVadAQd14QBZ`](https://solscan.io/account/DhWiyZvAzCGupJHZfyWswjvufQic2MawPVadAQd14QBZ) *(the lead accomplice wallet: co-signs `PumpSwap: CreatePool`, contributes `20.00 SOL` of the `600.00 SOL` initial liquidity alongside the `580.00 SOL` deployer deposit, and receives `3,300,000,000` [3.3%] of the token supply at genesis to seed initial sell-side liquidity)*
- [`5YxQFdt3Tr9zJLvkFccqXVUwhdTWJQc1fFg2YPbxvxeD`](https://solscan.io/account/5YxQFdt3Tr9zJLvkFccqXVUwhdTWJQc1fFg2YPbxvxeD) *(Type-A wash worker #2, funded with `~25.4 SOL` every cycle)*
- [`62qc2CNXwrYqQScmEdiZFFAnJR262PxWEuNQtxfafNgV`](https://solscan.io/account/62qc2CNXwrYqQScmEdiZFFAnJR262PxWEuNQtxfafNgV) *(Type-A wash worker #3, funded with `~25.4 SOL` every cycle)*
- [`8N3GDaZ2iwN65oxVatKTLPNooAVUJTbfiVJ1ahyqwjSk`](https://solscan.io/account/8N3GDaZ2iwN65oxVatKTLPNooAVUJTbfiVJ1ahyqwjSk) *(Type-A wash worker #4, funded with `~25.4 SOL` every cycle)*

```text
             THE SYNDICATE'S IMMUTABLE ON-CHAIN FINGERPRINT
             
   Cycle #2 Splitter (HD7eZ9...) ──┐
   Cycle #3 Splitter (GTdoUp...) ──┼──► Batch Dispersions (~534.67 SOL / cycle)
   Cycle #4 Splitter (DjJYkE...) ──┤            │
   ...                             │            ├──► DhWiyZvAzCGupJHZfyWswjvufQic2MawPVadAQd14QBZ (~25.5 SOL + Co-Signs CreatePool)
   Cycle #28 Splitter (EpTgVR...) ─┘            ├──► 5YxQFdt3Tr9zJLvkFccqXVUwhdTWJQc1fFg2YPbxvxeD (~25.4 SOL)
                                                ├──► 62qc2CNXwrYqQScmEdiZFFAnJR262PxWEuNQtxfafNgV (~25.4 SOL)
                                                ├──► 8N3GDaZ2iwN65oxVatKTLPNooAVUJTbfiVJ1ahyqwjSk (~25.4 SOL)
                                                └──► [+17 other invariant Type-A Wash Wallets]
```

In other words, while the syndicate rotates the "front door" (`Deployer Wallet`) every 30 minutes to fool single-hop creator checks, the "engine room" (`DhWiyZvAzCGupJHZfyWswjvufQic2MawPVadAQd14QBZ` and its 20 sibling Type-A wallets) is hardcoded into every single pool creation and wash-trading loop.

---

### Unit economics of an $8.0M/year rug factory

As engineers, it’s easy to look at a rug-pull morally ("scammers are bad") and miss the underlying microeconomic reality: **this syndicate operates like a high-frequency market-making desk with asymmetric downside.**[3](#user-content-fn-3) [4](#user-content-fn-4)

Wait — if the syndicate is executing `$500,000` to `$1,200,000` of synthetic wash volume per cycle on `PumpSwap` (which charges a `25 bps` total swap fee: `20 bps` to Liquidity Providers and `5 bps` to the protocol/creator), why don't they bleed out to swap fees when wash-trading `1,873` times?

Because **they own 100% of the LP tokens!**

When a normal wash trader wash-trades a pool where someone else holds the LP, they lose `25 bps` on every swap. When *this* syndicate wash-trades its own `600 SOL` pool while holding `100%` of the `240,687.35` LP tokens, the `20 bps` LP fee charged on every wash swap accrues *directly inside the pool's WSOL and token reserves* — and is returned 100% to the deployer wallet when `PumpSwap: Withdraw` burns the LP tokens in Stage 4! Their only true friction cost per wash swap is the **`5–10 bps` protocol fee leakage** plus Solana base/priority fees and Jito tips.[5](#user-content-fn-5)

Let’s break down the exact unit economics across all 28 cycles observed today (`06:10 UTC` – `21:57 UTC`, `SOL = ~$95.86 USD`):

| Unit Economic Metric | Per-Cycle Average (28 Cycles) | Jackpot Cycle (`ZELDA`, Cycle #3) | Grinder Cycle (Median, e.g., Cycle #13) | 15.5-Hour Observed Total | Annualized Run-Rate (365d) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Working Capital Deployed** | `1,115.0 SOL` (`$106,880`) | `1,119.18 SOL` (`$107,285`) | `1,108.90 SOL` (`$106,300`) | `~1,115 SOL` *(revolving)* | `~1,115 SOL` *(revolving)* |
| **Initial Pool Seed (`CreatePool`)** | `600.00 SOL` (`$57,516`) | `600.00 SOL` (`$57,516`) | `600.00 SOL` (`$57,516`) | `16,800 SOL` *(cumulative)* | `~9.63M SOL` *(cumulative)* |
| **Synthetic Wash Volume** | `~$680,000` (`1,450 swaps`) | `$735,761` (`1,873 swaps`) | `~$540,000` (`1,210 swaps`) | **`~$19.04M USD`** | **`~$10.9B USD`** |
| **Gross WSOL Drained at `Withdraw`** | `~658.4 SOL` | `751.32 SOL` (`$72,021`) | `~642.1 SOL` (`$61,550`) | `~18,435 SOL` | `~10.57M SOL` |
| **Protocol Fee Burn + Jito/Gas** | `-4.15 SOL` (`-$398`) | `-4.82 SOL` (`-$462`) | `-3.40 SOL` (`-$326`) | `-116.20 SOL` (`-$11,139`) | `-66,640 SOL` (`-$6.39M`) |
| **Gross Retail/Bot SOL Captured** | `+9.63 SOL` (`+$923`) | `+60.32 SOL` (`+$5,782`) | `+4.98 SOL` (`+$477`) | `+269.64 SOL` (`+$25,848`) | `+154,638 SOL` (`+$14.82M`) |
| **Net Realized Profit (`SOL` / `USD`)** | **`+5.48 SOL` (`+$510`)** | **`+55.50 SOL` (`+$5,320`)** | **`+1.58 SOL` (`+$151`)** | **`+153.44 SOL` (`+$14,270`)** | **`+87,998 SOL` (`~$8.0M/yr`)** |

Look at the payoff distribution across those 28 cycles:

- **26 of the 28 cycles (`92.9%`)** are low-variance "grinder" cycles that net between **`+0.20 SOL` and `+4.02 SOL` (`+$20` to `+$385 USD`)** each. Even when almost no external retail traders buy the token, the syndicate easily covers its `~3.5–4.8 SOL` wash-fee burn by harvesting automated sniper bots that blindly buy the `CreatePool` event or the first 5-minute GeckoTerminal trending tick. Notice that across 28 cycles, the syndicate only had **one** slightly negative cycle (`Cycle #4: -0.11 SOL`, or `-$10.54 USD`).
- **2 of the 28 cycles (`7.1%` — Cycle #3 `ZELDA` at `+55.49 SOL` and Cycle #21 at `+53.98 SOL`)** are right-tail jackpots where momentum bots, copy-traders, and retail speculators pile in simultaneously, netting over **`+$5,100 USD` in a single 35-minute window**.
- Combined, the two cold-treasury skims (`75.22 SOL` in Cycle #6 + `75.03 SOL` in Cycle #22 = `150.25 SOL`) plus the `+3.19 SOL` net increase in the active working bankroll (`1,115.16 SOL` → `1,118.35 SOL`) equal **`+153.44 SOL` (`~$14,270 USD`) in 15.5 hours** — a **`~20.9%` daily return on their `$106,880` working bankroll** (`~230.2 SOL` / `~$22,000 USD` per 24-hour day, or **`~$660,000/month` / `~$8.0M/year`**).[6](#user-content-fn-6)

---

### Defense & counter-play: Patching `ContractSecurityShield` (`commit 5b38747`)

Once you understand an adversary's state machine at the instruction level, defeating it is surprisingly straightforward.

Why did this syndicate's pools pass our v1 `ContractSecurityShield`? Because our v1 shield checked SPL binary authorities (`mintAuthority == None`, `freezeAuthority == None`, and Token-2022 `TransferFeeConfig` extensions) and treated RugCheck's summary API as an advisory warning unless explicit honeypot flags fired.

However, because the syndicate's entire business model depends on calling `PumpSwap: Withdraw` (`Instruction: Burn` on the `240,687.35` LP tokens) 10 to 40 minutes after pool creation, **they are structurally incapable of locking or burning their LP tokens.** Every single one of their 28 pools exhibits the exact same invariant signature on RugCheck (`https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary`):

1. **`lpLockedPct = 0.0%`** (100% of the `$115k–$175k` LP sits unlocked in the deployer wallet).
2. **`level == "danger"` flags:** `"Large Amount of LP Unlocked: 100%"`, `"Single holder ownership: 41–50%"`, and `"Top 10 holders high ownership"`.
3. **`score_normalised: 52 to 69`** (well above clean graduated pools, which score `1` to `25`).

We immediately shipped a two-layer defense in our native Rust core (`commit 5b38747`):

#### Layer 1: Hard pre-trade & continuous `ContractSecurityShield` gate (`rust_core/src/discovery.rs`)

First, we upgraded `ContractSecurityShield::build_verdict` to enforce three strict invariants in parallel with our binary SPL/Token-2022 RPC account check: **zero `level == "danger"` risks**, **`rugcheck_score <= 35`**, and **`lp_locked_pct >= 25.0%`**. Furthermore, we added `reverify_solana_token` so active open positions bypass the 512-entry FIFO cache and continuously re-verify on-chain security in parallel worker threads:

```rust
// rust_core/src/discovery.rs (commit 5b38747)
fn build_verdict(
    mint_address: &str,
    mint_auth: Option<String>,
    freeze_auth: Option<String>,
    rpc_err: Option<String>,
    rugcheck_score: i64,
    lp_locked_pct: f64,
    danger_risks: &[String],
) -> TokenSecurityVerdict {
    let mut reasons = Vec::new();
    if let Some(ref m) = mint_auth {
        let short: String = m.chars().take(8).collect();
        reasons.push(format!("ACTIVE_MINT_AUTHORITY ({short}...)"));
    }
    if let Some(ref f) = freeze_auth {
        let short: String = f.chars().take(8).collect();
        reasons.push(format!("ACTIVE_FREEZE_AUTHORITY ({short}...)"));
    }
    if let Some(err) = rpc_err {
        reasons.push(err);
    }
    if !danger_risks.is_empty() {
        reasons.push(format!("RUGCHECK_DANGER ({})", danger_risks.join(", ")));
    }
    if rugcheck_score > 35 {
        reasons.push(format!("HIGH_RUGCHECK_SCORE ({rugcheck_score})"));
    }
    if lp_locked_pct < 25.0 {
        reasons.push(format!("UNLOCKED_LP ({lp_locked_pct:.1}%)"));
    }
    let hard_fail = !reasons.is_empty();

    TokenSecurityVerdict {
        chain: "solana".to_string(),
        token_address: mint_address.to_string(),
        is_safe: !hard_fail,
        mint_authority: mint_auth,
        freeze_authority: freeze_auth,
        rugcheck_normalised_score: rugcheck_score,
        lp_locked_pct: (lp_locked_pct * 100.0).round() / 100.0,
        verdict: if !hard_fail {
            "PASSED_SOLANA_CONTRACT_SHIELD".to_string()
        } else {
            reasons.join("; ")
        },
    }
}
```

#### Layer 2: Sub-slot emergency security & `<$65k` liquidity-drain preemption (`rust_core/src/hft_engine.rs`)

Second, inside our hot-path tick evaluator (`hft_engine.rs`), we wired `security_failed` (triggered whenever continuous re-verification detects unlocked LP or danger flags on an already-open position) and an emergency **`pool_liquidity_usd < 65_000.0` liquidity-drain circuit breaker** directly to `action_code = 4` (`100%` immediate Jito Frankfurt bundle exit):

```rust
// rust_core/src/hft_engine.rs (commit 5b38747)
if security_failed {
    action_code = 4;
    frac = 1.0;
} else if sol_perp_3s_impulse_pct <= -0.80 && sol_perp_l2_obi <= -0.55 {
    action_code = 3;
    frac = 1.0;
} else if wave_tp_triggered == 0 && cur_px >= eff_tp_px && pool_liquidity_usd >= 65_000.0 {
    // Sell 60% at the entry-specific target (+8.5% fallback).
    action_code = 1;
    frac = WAVE_TP_SELL_FRACTION;
    new_sl = new_sl.max(safe_entry * 1.025);
} else if wave_tp_triggered != 0
    && ((new_peak - cur_px) / new_peak.max(1e-12)) >= dyn_runner_trail_pct
{
    // Trail the runner by 3.5%, tightening to 2.2% at a +14% peak.
    action_code = 2;
    frac = 1.0;
} else if pool_liquidity_usd < 65_000.0
    || cur_px <= new_sl
    || gain <= HARD_STOP_LOSS_PCT
    || (hold_seconds >= max_hold_seconds && gain < RATCHET_LOCK_GAIN_PCT)
{
    // Emergency liquidity drain below $65k, Hard SL (-3.8%), or 900s Time-Stop Scratch
    action_code = 4;
    frac = 1.0;
}
```

#### The live test: Front-running the `PREDICT` rug 60 seconds after deployment

The best validation in quantitative systems engineering is a live adversarial test in production — and we didn't have to wait long.

Less than **60 seconds** after we hot-reloaded our Rust daemon with `commit 5b38747`, the syndicate's state machine launched its very next pool: **`PREDICT`** (mint [`3TcatyZ3BffdhzmMmF2AcBbc4myVHUvtE63iUeeyGHC7`](https://solscan.io/token/3TcatyZ3BffdhzmMmF2AcBbc4myVHUvtE63iUeeyGHC7)), seeded with the exact same `600.00 SOL` (`~$115,000` initial TVL, swelling to **`$175,000`** as their 21 Type-A wash wallets ramped synthetic volume).

Here is what happened on the very first tick after `commit 5b38747` went live:

1. **Immediate Live Position Ejection (`+$1.31` net profit):** Our daemon had entered a position in `PREDICT` just prior to the patch reload while the syndicate's wash-swarm was pumping the wave. On the first post-patch tick, `reverify_solana_token("3TcatyZ3BffdhzmMmF2AcBbc4myVHUvtE63iUeeyGHC7")` flagged `RUGCHECK_DANGER (Large Amount of LP Unlocked: 100%); HIGH_RUGCHECK_SCORE (58); UNLOCKED_LP (0.0%)`, setting `security_failed = true` (`action_code = 4, frac = 1.0`). Our engine immediately fired a Jito Frankfurt exit bundle into the syndicate's own wash-buying bids, closing 100% of our position for **`+$1.31` net realized profit** (*turning the scammer's synthetic wash-bids into our exit liquidity!*).
2. **Pre-Trade Shield Rejection:** Over the next 3 minutes, as `PREDICT` climbed to the #1 spot on GeckoTerminal's `trending_pools?duration=5m` with `$175,000` in pool liquidity, `AutoDiscoveryEngine` surfaced `PREDICT` on every 5-second scan — and `ContractSecurityShield` hard-blocked re-entry on every single tick (`0ms` cached rejection).
3. **The `$175,000` → `$0.0096` Rug (3 Minutes Later):** Exactly three minutes after our daemon ejected at `+$1.31`, the syndicate's deployer wallet called `PumpSwap: Withdraw`, burning 100% of `PREDICT`'s LP tokens and draining all **`$175,000` of liquidity down to `$0.0096`** (`1 lamport` of WSOL) in a single slot.

```text
TIMELINE OF THE `PREDICT` (3TcatyZ3BffdhzmMmF2AcBbc4myVHUvtE63iUeeyGHC7) COUNTER-PLAY

[T - 04m 10s] Syndicate seeds 600 SOL into PREDICT pool; 21 Type-A sybils pump TVL toward $175,000.
[T - 03m 12s] We hot-reload `commit 5b38747` (ContractSecurityShield + <$65k drain preemption).
[T - 03m 11s] `reverify_solana_token` flags `UNLOCKED_LP (0.0%)` + `HIGH_RUGCHECK_SCORE`.
[T - 03m 10s] Engine triggers `action_code = 4` (Jito Frankfurt bundle), selling 100% of our position
              into the syndicate's own wash-trading bids for +$1.31 NET REALIZED PROFIT.
[T - 03m..0s] Shield blocks 36 consecutive trending-pool discovery attempts on PREDICT.
[T = 00m 00s] Syndicate executes single-slot `PumpSwap: Withdraw`, draining $175,000 LP -> $0.0096.
              Our exposure at rug slot: $0.00.
```

---

### You don’t have to be exit liquidity

DeFi market microstructure on high-throughput chains like Solana is an evolutionary arms race between automated state machines. When transaction fees cost fractions of a cent and block times are 400 milliseconds, any structural blind spot in retail and algorithmic security filters will eventually be industrialized into a 24/7 capital-extraction loop.[7](#user-content-fn-7)

Existing retail heuristics ("check if mint authority is renounced and liquidity is over `$100k`") are fundamentally broken when an operator with a revolving `1,175 SOL` bankroll can rent `$115,000` of unlocked pool TVL and `$735,000` of synthetic wash volume for 30 minutes at a net protocol fee cost of `~$400`.

The takeaway from our 15.5-hour forensic dive is actually pretty straightforward:

1. **Never trust TVL without verifying LP lock provenance (`lpLockedPct >= 25%`):** An unlocked `$175,000` constant-product pool has the exact same effective downside protection as a `$10` pool — both go to `1 lamport` in a single `Withdraw` instruction.
2. **Track the invariant worker wallets, not the disposable deployers:** Deployer and splitter addresses are free to rotate every 30 minutes, but operational sybil clusters (`DhWiyZvAzCGupJHZfyWswjvufQic2MawPVadAQd14QBZ` and its 20 Type-A siblings) persist across dozens of cycles.
3. **Continuously re-verify security invariants while in a trade:** Static pre-trade checks are necessary, but pairing them with sub-slot continuous re-verification and emergency Jito exits lets you turn an adversary's synthetic wash-bids into your own profitable exit.

---

## Footnotes

1. [Solscan On-Chain Proof — `ZELDA` Single-Slot LP Withdrawal Rug TX (`6rZMGDabUmf2DZx7taecVJnqg7Q2Ao2PAtCv1JQneVRdP7wufDYCY5mw3j1hpkmcvohrdhsqT9yPUem1juSqftM`) at `Slot 465,624,150`](https://solscan.io/tx/6rZMGDabUmf2DZx7taecVJnqg7Q2Ao2PAtCv1JQneVRdP7wufDYCY5mw3j1hpkmcvohrdhsqT9yPUem1juSqftM) — Draining `751.316410718 SOL` (`$72,021 USD`) from pool [`AzFr2jRgcQKabQ4xuGufGBTtaFqHN86LMNHRKR6Bm9gs`](https://solscan.io/account/AzFr2jRgcQKabQ4xuGufGBTtaFqHN86LMNHRKR6Bm9gs) down to `0.000000001 SOL` (`1 lamport`). [↩](#user-content-fnref-1)

2. [Mazorra, B., Adan, V., & Daza, V. (2022). *Do Not Rug On Me: Zero-Dimensional Scam Detection in Decentralized Exchanges.*](https://arxiv.org/abs/2201.07220) — Formal classification of malicious token minting vs. unlocked constant-product LP withdrawal ("liquidity rug-pulls") in automated market makers. [↩](#user-content-fnref-2)

3. [Easley, D., López de Prado, M. M., & O'Hara, M. (2012). *Flow Toxicity and Liquidity in a High-Frequency World.* The Review of Financial Studies, 25(5), 1457–1493.](https://doi.org/10.1093/rfs/hhs053) — Seminal market microstructure analysis of Volume-Synchronized Probability of Informed Trading (VPIN) and how toxic order flow induces sudden liquidity withdrawal. [↩](#user-content-fnref-3)

4. [Cong, L. W., Li, X., Tang, K., & Yang, Y. (2023). *Crypto Wash Trading.* Management Science, 69(11), 6427–6454.](https://doi.org/10.1287/mnsc.2021.02709) — Empirical and game-theoretic characterization of synthetic volume generation and momentum-trapping on decentralized and centralized crypto venues. [↩](#user-content-fnref-4)

5. [Solscan On-Chain Proof — `ZELDA` Atomic Pool Creation TX (`2EvNyyuV7JYLCbrMNkZv5yUm82oejuC7n4nhHUgPG7uFN7Dvm1b8kXLZpaPVkV1DzFwJ4i1s7FQZsjYzEr3dSvsY`) at `Slot 465,620,905`](https://solscan.io/tx/2EvNyyuV7JYLCbrMNkZv5yUm82oejuC7n4nhHUgPG7uFN7Dvm1b8kXLZpaPVkV1DzFwJ4i1s7FQZsjYzEr3dSvsY) — Executed on `PumpSwap` (`pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA`) by deployer [`Ep3mmATdCbdbf7YYNR7kjPLmWnw45CeVQhXSeqqPjuqC`](https://solscan.io/account/Ep3mmATdCbdbf7YYNR7kjPLmWnw45CeVQhXSeqqPjuqC) and fixed co-signer [`DhWiyZvAzCGupJHZfyWswjvufQic2MawPVadAQd14QBZ`](https://solscan.io/account/DhWiyZvAzCGupJHZfyWswjvufQic2MawPVadAQd14QBZ), followed 8 slots later by Address Lookup Table creation TX [`5tp6PKvCoZMN...`](https://solscan.io/tx/5tp6PKvCoZMN). [↩](#user-content-fnref-5)

6. [Internal Forensic Ledger Dataset — `/home/seed/defi-copy-trader/reports/SERIAL_RUGGER_FORENSIC_REPORT.md`](../reports/SERIAL_RUGGER_FORENSIC_REPORT.md) — Complete 28-cycle Helius RPC trace (`06:10 UTC` – `21:57 UTC`, Nov 5, 2026) documenting the revolving `1,100–1,175 SOL` bankroll, the two `~75 SOL` cold-treasury skims at Cycles #6 and #22, and the 21 invariant Type-A wash-trading wallets (`DhWiyZvAzCGupJHZfyWswjvufQic2MawPVadAQd14QBZ`, `5YxQFdt3Tr9zJLvkFccqXVUwhdTWJQc1fFg2YPbxvxeD`, `62qc2CNXwrYqQScmEdiZFFAnJR262PxWEuNQtxfafNgV`, `8N3GDaZ2iwN65oxVatKTLPNooAVUJTbfiVJ1ahyqwjSk`). [↩](#user-content-fnref-6)

7. [Budish, E., Cramton, P., & Shim, J. (2015). *The High-Frequency Trading Arms Race: Frequent Batch Auctions as a Market Design Response.* The Quarterly Journal of Economics, 130(4), 1547–1621.](https://doi.org/10.1093/qje/qjv027) — On how continuous-time / discrete-slot mechanical arbitrages and latency races create structural "sniping" and liquidity-withdrawal rents in electronic markets. [↩](#user-content-fnref-7)
