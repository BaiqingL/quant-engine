# DeFi Auto-Discovery & Copy-Trading Live Report — Version 3.0 (2026-11-02T01:55:07Z)
**Architecture:** `5-Sleeve Quantum Auto-Discovery & Copy-Trading Engine`

## 1. Master V3 Portfolio Status ($10,000 5-Sleeve Allocation)
- **Execution Mode:** `PAPER` | **Engine Version:** `v3.0`
- **Total Portfolio Equity:** `$9,996.62` (Net PnL: `$-3.38`)
- **Sleeve 1 ($3,000 Calmar-Optimized Open HL Vaults):** `$3,000.00` across `5` Anti-Baghold verified vaults
- **Sleeve 2 ($2,800 Strategy P6 Adaptive Perp Ensemble):** `$1,900.00` active margin in `8` positions + `7` resting `-0.15%` pullback limit orders (`$900.00` free margin)
- **Sleeve 3 ($2,200 Strategy S6 Solana/Base Cabal Spot):** `$647.28` invested in `5` tokens + `1` anti-exhaustion `-12%` pullback limits (`$1,552.72` free cash)
- **Sleeve 4 ($1,200 Polymarket Conviction Whale OFI):** `$1,000.00` in `10` `15c–85c` conviction markets (`$200.00` free cash)
- **Sleeve 5 ($800 Core + Dynamic Idle-Cash Yield Sweep):** `$800.00` Core Delta-Neutral Funding Arb & Carry + **`$2,652.72` Swept Idle Cash** (`$345.10/yr` passive carry)

---

## 2. Sleeve 1 ($3,000 USDC): Calmar-Optimized Open Hyperliquid Vaults (V4 Direct + V2 Skin Filter)
| Vault Name | Vault Address | Allocated ($) | Weight | Live APR | Leader Skin-in-Game | Open uPnL/TVL | Archetype |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **[ Systemic Strategies ] ♾️ HyperGrowth ♾️** | `0xd6e56265890b76413d1d527eb9b75e334c0c5b42` | **$1,000.00** | 33.3% | **242.51%** | $784,760 | +33.19% | Factor Long/Short (Long HYPE/BTC vs Short Alt Basket) |
| **Edge & Hedge** | `0x060d01aa996003b3731a992462d7f0ba68bf3b04` | **$800.00** | 26.7% | **84.60%** | $471,483 | +1.21% | Market-Neutral / Multi-Asset L-S Grid |
| **Crypto Trading Channel** | `0x51b62b4bf8df6f2795b3da30cb46aa47f9f230a8` | **$500.00** | 16.7% | **37.56%** | $68,580 | +3.35% | Low-DD Directional Swing Perp |
| **Goon Edging** | `0x2431edfcb662e6ff6deab113cc91878a0b53fb0f` | **$400.00** | 13.3% | **75.14%** | $64,462 | +12.81% | Relative-Value Long/Short Basket |
| **acat.work** | `0x8813dba4eb786d61de01d5a53bdd793fb33dfea1` | **$300.00** | 10.0% | **30.39%** | $59,057 | -0.80% | Ultra-Low-DD Relative-Value Basket (99.8% Leader Skin) |

### Anti-Baghold Rejected Vaults (`alltime_pnl <= 0` or `open_upnl_pct <= -10%` or `leader_skin < $50k`)
| Rejected Vault | Address | Headline APR | All-Time PnL | Rejection Reason |
| :--- | :--- | :---: | :---: | :--- |
| HODL My Perps | `0x13b43faa22d854bf43b4e7581c1b3dfcd416f8c3` | 981.5% | $-318,905 | `MIRAGE_APR_NEGATIVE_ALLTIME_PNL ($-318,905)` |
| HindenShort v0.1 | `0x152a06f737861b04e99691bbadf6166d64acb921` | 157.8% | $-5,576 | `MIRAGE_APR_NEGATIVE_ALLTIME_PNL ($-5,576)` |
| Prosperity protocol | `0x56a1be327c9aa80aff10777c7326c421a0e8a650` | 204.7% | $-19,165 | `MIRAGE_APR_NEGATIVE_ALLTIME_PNL ($-19,165)` |
| Realist Capital | `0x77fee2df7bad4f1db93052fa82bf78eaab771a16` | 220.0% | $-9,403 | `MIRAGE_APR_NEGATIVE_ALLTIME_PNL ($-9,403)` |
| AILAB TEST ULTRA | `0x780825f3f0ad6799e304fb843387934c1fa06e70` | 71.8% | $-560,608 | `MIRAGE_APR_NEGATIVE_ALLTIME_PNL ($-560,608)` |
| alpha-032 | `0x7d97f7cb48ecc966d75a746b811ca93f1fd6e7ef` | 589.2% | $-223,696 | `MIRAGE_APR_NEGATIVE_ALLTIME_PNL ($-223,696)` |

---

## 3. Sleeve 2 ($2,800 USDC): Strategy P6 Adaptive Perp Ensemble
### 3A. Active Open Perp Positions (14H-ATR Leverage 3x–6x + Contrarian Boost + TP1 2.2x ATR Ratchet)
| Coin | Side | Entry Px | Mark Px | Margin ($) | Lev | Notional ($) | uPnL ($) | TP1 (+2.2x ATR) | BE Ratchet (+0.3x ATR) | Boost / Signal Source |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **HYPE** | LONG | $87.8635 | $87.6875 | $200.00 | 6.0x | $1,200.00 | **$-2.40** | $89.4691 | $88.0954 | 1.00x (BASE_CONVICTION) (ShadowVault:Long HYPE & BTC | Short Garbage) |
| **TRUMP** | SHORT | $1.7373 | $1.7372 | $200.00 | 3.0x | $600.00 | **$+0.03** | $1.6529 | $1.7401 | 1.00x (BASE_CONVICTION) ([ Systemic Strategies ] ♾️ HyperGrowth ♾️ (VAULT, PF 11.4x, $101,411 @ 1.7084)) |
| **ONDO** | SHORT | $0.4022 | $0.4020 | $250.00 | 6.0x | $1,500.00 | **$+0.73** | $0.3958 | $0.4021 | 1.25x (POSITIVE_FUNDING_CARRY) (Wonderland (SHADOW_VAULT, PF 3.25x, $24,060 @ 0.380539)) |
| **ZRO** | SHORT | $1.7920 | $1.7922 | $250.00 | 3.0x | $750.00 | **$-0.06** | $1.7305 | $1.7940 | 1.25x (POSITIVE_FUNDING_CARRY) ([ Systemic Strategies ] ♾️ HyperGrowth ♾️ (VAULT, PF 11.4x, $179,433 @ 1.36826)) |
| **BNB** | SHORT | $713.6200 | $713.7550 | $250.00 | 6.0x | $1,500.00 | **$-0.28** | $701.0400 | $712.9048 | 1.25x (POSITIVE_FUNDING_CARRY) (ShadowVault:Long HYPE & BTC | Short Garbage) |
| **GRASS** | SHORT | $0.6008 | $0.6008 | $250.00 | 3.0x | $750.00 | **$+0.04** | $0.5788 | $0.5994 | 1.25x (POSITIVE_FUNDING_CARRY) ([ Systemic Strategies ] ♾️ HyperGrowth ♾️ (VAULT, PF 11.4x, $170,424 @ 0.32635)) |
| **BTC** | SHORT | $78,426.5000 | $78,426.5000 | $250.00 | 5.6x | $1,400.00 | **$-0.00** | $76,959.9245 | $78,226.5124 | 1.25x (V3_SHADOW_POSITIVE_FUNDING) (ShadowVault:Wonderland) |
| **PAXG** | SHORT | $3,917.4500 | $3,918.6000 | $250.00 | 5.6x | $1,400.00 | **$-0.41** | $3,844.1937 | $3,907.4605 | 1.25x (V3_SHADOW_POSITIVE_FUNDING) (ShadowVault:Wonderland) |

### 3B. Resting Pullback Limit Orders (`-0.15%` Better Than Reference Whale Entry)
| Coin | Side | Resting Limit Px | Current Mark Px | Whale VWAP Px | Margin ($) | Lev | Consensus | Source |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **NEAR** | SHORT | **$4.4509** | $4.3070 | $4.4442 | $250.00 | 4.8x | 79% | Whale-0x84b2 (WHALE, PF 5.0x, $128,115 @ 4.47) |
| **OP** | SHORT | **$0.1179** | $0.1134 | $0.1177 | $250.00 | 5.4x | 100% | Whale-0x767f (WHALE, PF 25.0x, $99,400 @ 0.11759) |
| **TRX** | SHORT | **$0.3568** | $0.3134 | $0.3562 | $250.00 | 3.8x | 100% | ShadowVault:Long HYPE & BTC | Short Garbage |
| **WLD** | SHORT | **$0.5165** | $0.3883 | $0.5158 | $250.00 | 4.9x | 100% | ShadowVault:Long HYPE & BTC | Short Garbage |
| **SUI** | SHORT | **$1.2241** | $0.9023 | $1.2223 | $250.00 | 3.8x | 100% | ShadowVault:Long HYPE & BTC | Short Garbage |
| **ARB** | SHORT | **$0.1909** | $0.1627 | $0.1906 | $250.00 | 3.8x | 100% | ShadowVault:Wonderland |
| **XLM** | SHORT | **$0.1890** | $0.1687 | $0.1887 | $250.00 | 6.0x | 100% | ShadowVault:Wonderland |

---

## 4. Sleeve 3 ($2,200 SOL/Base): Strategy S6 Smart-Wallet Cabal Graph Spot Copy-Trading
### 4A. Active Spot Positions (Dynamic Bullet `$90–$175` + S5B Dynamic Exits + `3.5h` Time-Stop)
| Chain | Symbol | Token Address | Bullet ($) | Entry Px | Current Px | Gain % | TP1 (+80%) | TP2 (+200%) | SL (-35%) | Cabal Cluster |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| SOLANA | **Anakin** | `ExxzYBTt3jwU5MUxuw2F4toYbTLdFwThSjyaCn6Xpump` | **$119.17** | $0.003400 | $0.003276 | -3.66% | $0.006121 | $0.010201 | $0.002210 | `SYNC_ACCUMULATION_WINDOW` |
| SOLANA | **GTA6** | `4kjruqGHDsSqkMdFfCjV7Vb62HPFhtXyWc2t6JpQzDnz` | **$137.22** | $0.012490 | $0.012630 | +1.12% | $0.022481 | $0.037469 | $0.008118 | `SOLANA_CABAL_CLUSTER_2` |
| SOLANA | **HI** | `3w2TvVmTrtq4kSkoFVrTFQgz6MX7ThzDVrx9r5c3pump` | **$141.50** | $0.000511 | $0.000513 | +0.56% | $0.000919 | $0.001532 | $0.000332 | `SOLANA_CABAL_CLUSTER_2` |
| BASE | **KTA** | `0xc0634090f2fe6c6d75e61be2b949464abb498973` | **$130.81** | $0.059809 | $0.059809 | +0.00% | $0.107657 | $0.179428 | $0.038876 | `BASE_CABAL_CLUSTER_3` |
| BASE | **LMTS** | `0x9eadbe35f3ee3bf3e28180070c429298a1b02f93` | **$118.58** | $0.031184 | $0.031184 | +0.00% | $0.056130 | $0.093551 | $0.020269 | `BASE_CABAL_CLUSTER_4` |

### 4B. Anti-Exhaustion Resting Pullback Limit Orders (`-12%` Pullback on Overextended Candles)
| Chain | Symbol | Token Address | Current Px | `-12%` Limit Px | Dynamic Bullet ($) | 6H Surge % | Cluster |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| SOLANA | **PEAK** | `APLPiTjBWzwfZ5U1TBeqLF9XJ7dV7XKGe7j4BZhkDray` | $0.001229 | **$0.001081** | $121.92 | +56.9% | `SOLANA_CABAL_CLUSTER_1` |

---

## 5. Sleeve 4 ($1,200 USDC): Polymarket Conviction Whale Orderflow Imbalance (`15c–85c`, `OFI >= 0.65`)
| Market Title | Outcome | Signal Type | Entry Px | Current Px | Shares | Bullet ($) | OFI Ratio | Whale Flow ($) |
| :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Raptors vs. Lakers** | `Lakers` | MULTI_WHALE_OFI_SWEEP | 58.9c | 59.5c | 169.8 | **$100.00** | **0.954** | $59,396 |
| **Spread: Lakers (-3.5)** | `Lakers` | MULTI_WHALE_OFI_SWEEP | 49.8c | 49.8c | 201.0 | **$100.00** | **1.000** | $45,799 |
| **Queretaro: Tatjana Maria vs Bianca Andreescu** | `Bianca Andreescu` | MULTI_WHALE_OFI_SWEEP | 76.2c | 76.2c | 131.2 | **$100.00** | **0.811** | $34,521 |
| **Counter-Strike: Legacy vs TheMongolz (BO3) - IEM Beijing Group A** | `TheMongolz` | MULTI_WHALE_OFI_SWEEP | 51.0c | 51.0c | 196.2 | **$100.00** | **0.916** | $23,848 |
| **Charlottesville: Aidan Mayo vs Duncan Chan AND Will Inter Miami CF win on 2026-11-01?** | `Outcome 1` | MULTI_WHALE_OFI_SWEEP | 50.8c | 50.8c | 196.8 | **$100.00** | **1.000** | $32,207 |
| **Spread: Nets (-7.5)** | `Pacers` | MULTI_WHALE_OFI_SWEEP | 56.0c | 56.0c | 178.6 | **$100.00** | **1.000** | $14,349 |
| **Will Club Always Ready win on 2026-11-01? AND Will Inter Miami CF win on 2026-11-01?** | `Outcome 1` | MULTI_WHALE_OFI_SWEEP | 48.2c | 48.2c | 207.5 | **$100.00** | **1.000** | $14,329 |
| **Spread: Commanders (-17.5)** | `Eagles` | LEADERBOARD_WHALE_MIRROR (UpTheBlues) | 82.5c | 82.5c | 121.2 | **$100.00** | **0.850** | $23,578 |
| **Will KV Kortrijk win on 2026-10-23?** | `No` | LEADERBOARD_WHALE_MIRROR (UpTheBlues) | 63.5c | 63.5c | 157.5 | **$100.00** | **0.850** | $22,657 |
| **Spread: Commanders (-5.5)** | `Eagles` | LEADERBOARD_WHALE_MIRROR (HomeRunHazard) | 49.5c | 49.5c | 202.0 | **$100.00** | **0.850** | $37,255 |

---

## 6. Sleeve 5 ($800 Core + Dynamic Portfolio-Wide Idle-Cash Yield Sweep + HLP Profit Ratchet)
### 6A. $500 Core Delta-Neutral Hyperliquid Extreme Funding Arbitrage Pair
| Coin | Side | Margin ($) | Notional ($) | Mark Px | Captured Funding APR | Arbitrage Role |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **GOAT** | SHORT | $83.33 | $166.66 | $0.0140 | **+105.27% APR** | `LONGS_PAY_SHORTS_POSITIVE_FUNDING_CAPTURE` |
| **USELESS** | SHORT | $83.33 | $166.66 | $0.1308 | **+92.24% APR** | `LONGS_PAY_SHORTS_POSITIVE_FUNDING_CAPTURE` |
| **ZRO** | SHORT | $83.34 | $166.68 | $1.7926 | **+12.05% APR** | `LONGS_PAY_SHORTS_POSITIVE_FUNDING_CAPTURE` |
| **ATOM** | LONG | $125.00 | $250.00 | $1.4595 | **+84.21% APR** | `SHORTS_PAY_LONGS_NEGATIVE_FUNDING_CAPTURE` |
| **LIT** | LONG | $125.00 | $250.00 | $3.1544 | **+6.72% APR** | `SHORTS_PAY_LONGS_NEGATIVE_FUNDING_CAPTURE` |

### 6B. $300 Core Native HL Spot-Perp Carry + Portfolio-Wide Idle-Cash Yield Sweep
- **Core Native HL Spot+Perp Carry (`HYPE/UBTC`):** `$300.00` at **+7.30% APR**
- **Kamino USDC Atomic Lending Sweep (`8.45% APY`):** `$1,210.09` swept
- **JitoSOL Liquid Staking Sweep (`4.86% APY`):** `$342.63` swept
- **HL Unified Spot-Perp Carry Sweep (`7.30% APR`):** `$1,100.00` swept
- **Total Uninvested Cash Swept Across Sleeves 2, 3, 4:** **`$2,652.72`**
- **Combined Sleeve 5 Annualized Yield:** **`$345.10/yr`**
- **HLP Profit Ratchet (`0xdfc24b077bc1425ad1dea75bcb6f8158e10df303`):** Skims `$450.00` at every `+$1,000.00` equity watermark (Current Watermark: `$10,000.00`, Skimmed to HLP: `$0.00`)
