# Experiment history and quantitative learnings

[Desk overview](../README.md) · [Architecture and operations](ARCHITECTURE_AND_LIVE_DEPLOYMENT.md) · [Law register](#law-register) · [Benchmarks](#benchmarks)

The central question was how much of an apparent edge survived execution costs, closed-bar timing and removal of individual coins. The team changed venues once, then moved from entry selection to controlling how much risk remained after entry.

The historical sources are the December 26, 2026 OpenCode handoff, the recovered experiment ledger and checkpoints through Wave 177. Commit history, [the Rust engine](../rust_core/src/hl_perp.rs), [golden data](../rust_core/tests/fixtures/cs18_o1.json) and a local replay of the frozen post-PKL capture provide independent checks on the implementation. The 195-day and Track-I totals are historical research results. The repository does not contain the complete sweep or all original research notebooks. One basis point (bp) is 0.01 percentage point. All clocks below are UTC.

## Era 1 · V7.0–V9.13 · Retiring Solana CPMM entries

The first design tried to capture a move inside a slot (under 400 ms) on PumpSwap and Raydium. Yellowstone Geyser and Helius Frankfurt reduced observation lag. RugCheck and binary SPL Token-2022 extension checks filtered contract risk.

| Revision | Intervention | Risk being tested |
| --- | --- | --- |
| V7 | Cross-sectional diffusive whale leader | Whether wallet flow predicted the next price move |
| V8.1 | 248 bp coil breakout | Whether a large expansion could clear the round trip |
| V8.3 | Regime-2 Stage-1 profit shield | Giving back early gains |
| V8.5 | 12-second whale-ignition veto | Buying after the impulse had already occurred |
| V8.6 | Tripartite bipower continuity and 35-minute scratch | Jumps mistaken for diffusion and positions that never moved |
| V8.8 | Kaminski–Lo 185 bp stop | Loss persistence after a failed signal |
| V8.9 | 12-hour quote-exhaustion veto | Stale or depleted liquidity |
| V9.13 | Venue-tier scaling | Pool-specific cost and capacity |

Even slot-zero observation left roughly **132+ bp** of round-trip friction. Pool fees alone cost 2 × 25–30 bp. Constant-product impact, tips and adverse MEV exposure used up much of the remaining move. Long-only cash positions also excluded downside opportunities. A faster feed could reduce delay but could not change the pool curve.

The [daemon](../rust_core/src/main.rs) calls `engine.set_solana_cpmm_entries_enabled(false)`. Legacy snapshots and exits remain readable. The SOL L2 imbalance and three-second impulse survive in `cross_chain_sensor` as a risk input. The venue pivot is recorded in `943a2b5`.

## Era 2 · V10.0–V10.3.4 · Perpetual CLOB and Tri-Alpha

CS18 is BTC, ETH, SOL, HYPE, XRP, DOGE, SUI, NEAR, AVAX, LINK, ADA, AAVE, ENA, ARB, BNB, ZEC, PUMP and kPEPE. The research screen combined rolling 24-hour volume of at least $5 million, a 15-second freshness target and stabilized spread limits. The shipped `is_fresh_at` allows book ages from −1 through **25 seconds**. Use the source bound for deployment checks.

A marketable entry and a resting maker target cost 4.5 + 1.5 = 6 bp before funding and depth walk. Two taker fills cost 9 bp. The model assumes zero order gas. A monotone search sizes against 20 levels, limiting modeled walk to 7 bp for A and 5 bp for B/C. The executor quantizes size to `szDecimals`. At 2.50× isolated margin the handoff estimated liquidation distances near 35–38.75% versus stops around 0.85–4.5%. Maintenance tiers, gaps and failed protection can invalidate that comparison.

### How the sleeves differ

| Sleeve | Entry evidence | Exit and capacity |
| --- | --- | --- |
| A · lead-lag | Every 5m compare synchronized BTC and SOL returns over three bars. Require each absolute z ≥ 1.10, aggregate ≥ 2.20 and ≤ 4.00, relative volume 1.80–9×. Followers need raw R² ≥ 0.55, trimmed beta ≥ 1.08 and 29–150 bp lag. | Two slots. Central 90% trimmed ATR ratchet, passive pre-quote at 8,940s and taker time-stop at 9,000s. |
| B · Zarattini/Crabel | Form the 00:00–00:30 opening range. On 15m closes, compare BTC with EMA24 and EMA72. BULL_ARMED permits longs, BEAR_ARMED shorts, COIL_TRANSITION pauses. Rank by ATR-normalized penetration with spread ≤ 3 bp and compression ceiling tested at 0.60–0.75, shipped at 0.75. | Two slots. Resting maker TP or inner-band close-back. Long exits below min(upper, UTC VWAP), short above max(lower, UTC VWAP). Pre-quote at 23:44, flat target at 23:45. |
| C · shooting-star fade | Short a 15m climax with zUp ≥ 0.85, 4h rally ≥ 4 ATR, volume ≥ 3×, range ≥ 2.2 ATR, upper wick ≥ 35% and bearish close location ≥ 0.62. | One slot, separate `HL_C:` one-hour cooldown, eight-hour maximum hold. |

The handoff describes a 2.5σ A trigger and non-negative C funding. The implementation latches A at 2.20σ **before** G1, so a decaying blow-off cannot fire as a new impulse. C tolerates hourly funding down to −0.000010. G1 checks both leaders for hammer rejection, range and a 3.5% one-hour return cap. G2 filters fake follower rebounds. Signal 2B checks 72-hour funding/basis crowding, and the SOL book supplies a wall veto. The per-sleeve counts are ceilings. C also checks the four-position aggregate planning limit.

### What changed in each iteration

* V10.0.1–.3 fixed wrapped candle prefixes, required fresh books before advancing watermarks and moved synchronous disk flushes off the L2 reader.
* V10.1–.5 added climax, coupling and lag bounds, excluded forming candle stubs, tightened B’s close-back and ratchet, seeded startup watermarks and ranked breakouts by normalized penetration. A restart should never replay an old signal.
* V10.2.0–.4 added G1/G2, parallel candle fetch, trimmed B ATR, recovery of short histories, Crabel compression, maker EOD pre-quote, atomic bar commits and EWMA spread stabilization. V10.2.5–.8 fused BBO and depth, added A’s pre-quote, monotone cooldown and T90 ATR, then repaired the SOL feed.
* V10.3.0 scaled to $50,000 and 2.50× isolation. V10.3.1 introduced session weights. V10.3.2 introduced C and adaptive L2 sizing. V10.3.3 separated the post-London lull and persisted the high-water mark. V10.3.4 introduced a 0.40× rollover factor, later reduced to 0.30×.

The Admati–Pfleiderer AP-4TIER weights follow the **bar close**. Asia through 08:00 gets 0.50×, core through 17:00 gets 1.20×, lull through 20:30 gets 0.30×, then late US gets 0.65× until the entry cutoff near 23:15. At $50,000 the unadjusted B reference of $22,500 therefore ranges from $6,750 to $27,000. GHM detects contraction of the directional EMA spread by more than 42 bp over 40 quarter-hours. The handoff highlights early rollover around 00:30–02:00. The code evaluates the coin’s path.

## Era 3 · V10.3.5–V10.6.0 · Liquidity, fragility and drawdown

V10.3.5–.7 compared signed flow with subsequent returns over 24 closed hourly blocks. Pastor–Stambaugh (PS) measures volume-linked reversal, LMSW uses abnormal volume, and Jones–Kaul–Lipson (JKL) asks whether transaction count agrees. PS and LMSW yield 1.29, 1.02, 0.80 or 0.65 before JKL. For example, the favorable 1.29 branch with the 1.0504 multiplier rounds to 1.3550. This distinguishes sustained participation from churn without treating every volume spike as trend confirmation.

V10.3.8–.9 paired ELPO12 order imbalance with Nison pin bars (N91) over 72h. The joint calibration retained 0.68× on fragility and 0.30× on rollover. V10.4.0 added the 0.50× JKL94 × Parkinson80 × APRM70 settled basis-excess shield. V10.4.2 added the 72h `S_V1042_ADD` ramp down to 0.46× and improved retry, merge and short-ring recovery. Instantaneous five-minute premium and settled hourly history must remain separate. Substitution at startup changes the available information and the backtest.

V10.4.1 spliced roughly 8 Hz BBO onto depth. Replacing level one and pruning crossed levels avoids counting the same liquidity twice. Stop and TP checks can respond between depth updates.

V10.5.0–V10.6.0 introduced the `v_whip_z12` 12h/24h notch, a failed-breakout trim at 45m, fee-clearing Stage 1 and whipsaw-adjusted Stage 2. The C0 collar makes the size change continuous. For trading equity divided by its reconstructed peak, `q`, damping is `0.75 + 0.25 × clamp((q − 0.94) / 0.003, 0, 1)`. At 94.15% the factor is 0.875. The separate daily live breaker uses exchange account value.

## Era 4 · V10.7.0–V10.10.0 · Separating correlated signals

V10.7.0 split the 72-hour fourth-moment clock. A large tail statistic could also identify a clean trend. Scaling `z4` by `min(1, wc72 / 12)` reduced false exhaustion penalties. The effective value controlled entry dampers while the raw tail remained available for exits including the ks56 Stage-0 shave.

V10.8.0 measured 10h price-path deceleration from up to 150h of log-EMA history (`s_acc_72h`). Counter-funding ignition reduced exposure to crowded shorts. V10.9.0 extended this with `SC_DUAL_IGNITION`, a 60m failed-move trim and a Z4 Stage-2 ratchet.

Raw extension and curvature showed absolute correlation above 0.50. Fixed-coefficient Gram–Schmidt residuals removed repeated exposure. One example is `z24_orth = z24_1h − 0.0075 × clamp(s_acc_72h, −80, 80)`. The original V10.9 taper documents a global bound below 0.45. Later screens tightened targets to 0.30–0.35. Low sample correlation does not establish independence.

V10.10.0 added a post-w90 log-z24 shave, TR-weighted wick supply (`ws6_orth`, `ws_adj`), dual 90–150m stall trim, SA48 Stage-1 tightening and a PSN × SACC × Z24O Stage-2 adjustment. Hour-boundary aggregation preserves maximum high, minimum low, final close and summed trade count. Using the previous close instead of a source-specific open makes the feature reproducible across 5m, 15m and hourly inputs.

## Era 5 · V10.11.0–V10.12.0 · Volatility and downside share

V10.11.0 used `vr6_orth = RMS(TR,6h)/RMS(TR,24h) − 0.15 × abs(z6_1h)` to separate range bursts from directional returns. Slot-elapsed tightening reduced failed ORB exposure. The three-way `clv_orth3` residual tightened Stages 1 and 2 and C gained a climax lock. Commit `af5d015` records 40/40 neighborhood checks, 540/540 Tri-LOCO and +$83–$87 blind OOS.

V10.12.0 (`TUPLE_U2`, `26d06e6`) added rollover Stage-0/2 tightening, a progressive C stall trim from 45 to 120 minutes and a post-w11 Z4 cushion. The 18h/72h log-range compression `vr18_72_o1` and directional downside semivariance share `sv72_o1` adjusted Stage 2. Their B thresholds use −vr18 > 0.24 and sv72 > 0.080, with maximum additions of 0.00035 and 0.00040. A small overall range can hide a large share of adverse returns.

## Era 6 · Track-I exhaustive falsification

The campaign asked whether a lagged entry multiplier could improve net PnL without increasing maximum drawdown. The ledger reports contiguous hypothesis families #1–#14,786, nine surfaces each. The arithmetic is independently checkable.

```text
14,786 families × 9 surfaces = 133,074 surfaces
133,074 surfaces × 8 × 8 coordinates = 8,516,736 parameter cells
Accepted under all gates = 0
```

The 14-hour window was the final part of a longer search. The checkpoint totals reconcile as follows.

| Family interval | Search block | Families | Surfaces | Cells |
| --- | --- | ---: | ---: | ---: |
| 1–11,261 | Earlier hypotheses, including the 7h through 13h ratio windows | 11,261 | 101,349 | 6,486,336 |
| 11,262–14,735 | 14h windows at all 25 lags from 60h through 36h | 3,474 | 31,266 | 2,001,024 |
| 14,736–14,786 | Start of lag 35h, steps 1–5 and six of the nine families at step 6 | 51 | 459 | 29,376 |
| **All** | **Zero gaps** | **14,786** | **133,074** | **8,516,736** |

For example, the 36h-lag construction averages a 14h block starting at offset j with another at j + 22. Its 243 families gave 2,187 surfaces. Of 139,968 cells, 122,472 had nonzero damping. In the last family, only four of 504 active cells passed Gate 2. They sat on the q94 boundary and had no interior neighbors. None of the 122,472 passed Gate 3. This is why the total includes rejected coordinates and zero-change controls, even though few required the final stress tests.

The later promotion protocol required agreement across M2i, M6d, M5f, M7e, M8h and M9g, all eight immediate parameter neighbors (INT_NB), 35 stress cases including $150,000 capacity and 1.5× fees/slippage, and 1,080 zero-incremental-drawdown leave-one-coin-out (LOCO) checks. Zero-DD means the change in maximum drawdown could not be positive. The strategy itself still had drawdowns.

**All 8.52 million cells failed** the compound criterion. Common failures were one or two omitted coins and thin q06/q94 boundary strips. Zero promotions means no false positives were promoted under the stated screen. It does not estimate a population false-positive rate. Neighboring coordinates share data, so the cell count cannot be interpreted as independent trials.

A concrete failure mechanism explains the c17 subset-universe test. If the 17 peers of a coin have mean μ, removing peer x changes the mean of the remaining 16 by `(μ − x)/16`. A score near a threshold can flip for every retained instrument. Recomputing the 17-coin universe exposes this dependence even when dropping one coin’s trades from an existing ledger looks harmless. For example, the V10.14 peer-premium candidate scored 536/540 on the M8h subset test, with a 20.10 bp DD increase on AVAX before further tuning.

The design response was to freeze single-coin values at entry, bound their lookbacks, avoid increasing risk (`kup = 0`), and couple timed stop shaves with profit protection. The later Sleeve C taper only removes size down to its floor. Earlier cross-sectional shields remain in the baseline. Their presence matters when interpreting claims of coin independence.

## Era 7 · V10.13.0–V10.15.0 · The coupled stack

| Version | Promotion | New behavior | Reported blind window |
| --- | --- | --- | --- |
| V10.13.0 · `9cb7f37` | `TUPLE_SYNTH_5L` · Law #240 | Five 2,700s legs, two also affect Stage 2 | 60/60 over +132.42h |
| V10.14.0 · `19b2557` | `TUPLE_V1014_4L` · Law #243 | Four legs, 1,800s and 2,700s gates | 60/60 over +136.17h, reported holiday pace +$187–$215/day |
| V10.15.0 · `92a27dc` | `TUPLE_D7C_V1015_5L` · Law #258 | C entry taper, first-bar and one-hour shaves, two profit locks, native live executor | 24/24 over +171.50h |
| V10.15.0 · `59ac13a` | Equity-history repair | Pre-ring reconstruction, multi-resolution retention and six chart windows | Dec 9–26 paper audit |

### Reading the 14 legs

A, B and C are the sleeves above. A row marked ABC applies to any of them. `k` multiplies the gated Stage-0/1 shave coefficient, `d2` is an additive Stage-2 profit-lock adjustment. A dash means the leg has no effect in that column. These are fractions in the implementation, not displayed basis points.

| Leg · telemetry suffix | Signal and economic interpretation | Sleeve | Cut | Hold (s) | k | d2 |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| L1 `c18n_o1` | 18h trade-weighted directional wick supply, residual rejection | ABC | 0.28 | 2700 | 0.00080 | 0.000030 |
| L2 `fb1c_o1` | 12h vs 72h settled funding impulse, adjusted for curvature and CLV | AB | 0.72 | 2700 | 0.00040 | — |
| L3 `kf48p_o1` | Orthogonal 48h Kaufman efficiency, straightness of the price path | ABC | 0.42 | 2700 | 0.00030 | — |
| L4 `f_disp_o1` | 72h funding dispersion, mean absolute deviation over a scale using RMS | ABC | 0.32 | 2700 | 0.00050 | 0.0000125 |
| L5 `brcp_o1` | 72h body chop, displacement relative to range | ABC | 0.125 | 2700 | 0.00040 | — |
| L6 `fp_ret_div_o1` | 0.50 minus correlation of hourly returns and settled premium changes | ABC | 0.378 | 2700 | 0.00030 | 0.000004 |
| L7 `part18_o1` | 18h/72h trade participation versus range activity | ABC | 0.725 | 1800 | 0.00028 | — |
| L8 `f_flip72_o1` | Hourly funding chop adjusted for L4 dispersion | ABC | 0.527 | 1800 | 0.00035 | 0.000012 |
| L9 `vov72_o1` | 72h volatility of volatility after removing related predictors | AC | 0.267 | 1800 | 0.00300 | — |
| L10 `clv_acc12_48_o1` | Directional close-location acceleration, short entry taper | C | 0.680 | Entry | kw 0.50 | — |
| L11 `n_tail18_72_o1` | Inverted maximum 18h true-range tail residual | AC | 0.8085 | 1800 | 0.00120 | 0.000035 |
| L12 `r_ac1_24_72_o1` | 24h vs 72h lag-one return autocorrelation wedge | ABC | 0.365 | 900 | 0.00012 | — |
| L13 `n_nt_ac1_72_o1` | Inverted 72h lag-one trade-count correlation residual | ABC | 0.3427 | 3600 | 0.00005 | — |
| L14 `n_p_imp12_72_o1` | Inverted 12h/24h/72h settled premium impulse | ABC | 1.0145 | Stage 2 | — | 0.0000088 |

### From observations to risk changes

1. At a closed timestamp `tc` form reverse-chronological hourly composites. A 72h return window needs 73 closes. With current and previous closes C and P, `r = ln(C/P)` and `TR = ln(max(H,C,P)/min(L,C,P))`. For settled rows select the last timestamp at or before `tc − 1 − 3600m`. Keep funding in bp/hour and premium in bp.
2. Calculate the pack with `compute_v1014_o1_72h_map`, which also computes V10.15. The shared builder may read 150 hours for older residuals. The strict ≤72h property is tested by comparing 150h and 73h inputs for L6–L14. The whole trading system still uses longer histories. Constant time refers to evaluating a fixed number of stored scalars per position, independent of the length of the trade log.
3. For finite x above cut c, RAMP uses `g = clamp((x − c) / max(rf × abs(c), 1e−9), 0, 1)`. Otherwise g is zero. The STEP comparison sets g to one above threshold for the new legs. L1–L9 retain their original ramps. Default `HlO1StackVersion` is V1015Ramp. Ramp width is 0.15 except L10 at 0.01 and L14 at 0.0001.
4. L10 uses the side-adjusted difference CLV12 − CLV48 after removing exposures to co72, c18n72, sv72, z6l and vwhip. When active it subtracts `0.50g`, applies the 0.12 floor, rounds to four decimal places and caps at the incoming valid weight. At x = 0.6834, g = 0.5 and an incoming 0.45 becomes 0.20.
5. During initial risk (Stage 0) and fee protection (Stage 1), sum `k × g` for eligible legs. Both slot elapsed ≥ hold and wall elapsed ≥ hold − 120s must pass. This prevents a newly filled position near a bar boundary from receiving a full time-based trim. Stage 2 accumulates `d2 × g` to tighten the profit ratchet. Stage-2 eligibility is independent of the shave timer.
6. Preserve the existing distance floors, direction, rounding order and monotone stop rules. Missing optional inputs skip their leg. Recomputing a held trade from a current scanner row would introduce information unavailable at entry.

L11 removes VR18, VR6, volatility-of-volatility and range concentration from the tail ratio. L12 uses `0.50 + (ac24 − ac72) − 0.72ac24 − 0.25(brcp − 0.15)`. L13 adjusts transaction persistence for participation, volatility and relative mean absolute deviation. L14 removes 0.216 of the funding impulse, 0.864 of the 24h premium impulse and a directional 0.251 CLV term before inversion. The five additions had maximum absolute correlation 0.2801 against 35 existing features and 0.1521 internally, each below 0.30.

## Law register

The [research register](RESEARCH_LAWS.md) covers **Laws #1–#258**. These are historical results under specific parents and clocks. Numbering follows the ledger, including joint findings. The original labels for #13, #14 and #40 are absent from the recovered checkpoints. Those rows identify the surrounding experiments without assigning an unverified result.

| Laws | Ledger waves | Research question |
| --- | --- | --- |
| [#1–#30](RESEARCH_LAWS.md#from-entry-filters-to-excursion-control) | 41–56 | From entry filters to excursion control |
| [#31–#80](RESEARCH_LAWS.md#where-simple-refinements-failed) | 57–64 | Where simple refinements failed |
| [#81–#114](RESEARCH_LAWS.md#testing-alternative-clocks-and-liquidity-measures) | 65–69 | Testing alternative clocks and liquidity measures |
| [#115–#147](RESEARCH_LAWS.md#finding-the-split-clock) | 69–77 | Finding the split clock |
| [#148–#184](RESEARCH_LAWS.md#curvature-squeeze-risk-and-coupled-exits) | 78–88 | Curvature, squeeze risk and coupled exits |
| [#185–#205](RESEARCH_LAWS.md#orthogonality-and-timing) | 89–97 | Orthogonality and timing |
| [#206–#234](RESEARCH_LAWS.md#cadence-parity-and-the-track-i-census) | 98–121 | Cadence, parity and the Track-I census |
| [#235–#258](RESEARCH_LAWS.md#selecting-the-production-stack) | 122–145 | Selecting the production stack |

## Benchmarks

### 195-day simulation

| CS18 on $50,000 | Net PnL | Return | Change from V10.14 |
| --- | ---: | ---: | ---: |
| V10.12 RAMP | +$52,386.69 | +104.77% | −$143.39 |
| V10.13 RAMP | +$52,502.30 | +105.00% | −$27.78 |
| V10.14 compounded | +$52,530.08 | +105.06% | — |
| V10.15 RAMP | +$52,718.48 | +105.44% | +$188.40 |
| V10.15 STEP | +$52,719.42 | +105.44% | +$189.34 |

The compounded series uses the M2i/M6d reference comparison. Earlier search variants elsewhere in the ledger used different fill, warm-up and depth assumptions. V10.14 recorded 4.7191% MaxDD and 22.26× return/MaxDD. M8h reported +$52,860.58 at 3.9597% MaxDD. Fixed sizing returned +$37,262.12 (+74.52%). The gap between compounded and fixed sizing is much larger than the last five legs’ incremental gain.

V10.15 reported ΔMaxDD ≤ 0.00 bp on 168/168 Gate-2 cells. The six-engine OOS18 counts were (18,18,18) and M9 counts (18,18), with 480/480 INT_NB, 35/35 stress, 1,080/1,080 Zero-DD LOCO and two 540/540 c17 Tri-LOCO passes. These counts describe the promotion protocol. They do not give a confidence interval for future returns.

### One-Shot Blind Live OOS

The V10.13 comparison used 1,589 five-minute and 529 fifteen-minute bars over 132.42h. Its 60 cells span three engines, five clock/book variants, two sizing choices and STEP/RAMP. Gains versus V10.12 ranged from $2.52 to $4.80. V10.14 extended coverage to 1,634 and 544 bars over 136.17h, using five cost-stress variants in its 60-cell comparison. The ledger reports $0.58–$1.20 improvement over V10.13. The three releases share a cutoff and overlapping market paths. Their pass counts should stay separate.

The V10.15 frozen post-PKL public `/info` capture starts after `1797656400` (Dec 19, 2026 at 05:00 UTC). It spans **171.50h (7.15 days)**, 2,058 aligned 5m bars and 686 aligned 15m bars. Six regimes × two sizing choices × RAMP/STEP give 24 comparisons per predecessor. The local offline replay reproduced the ledger.

| Regime | Compounded net | Fixed net | Compounded MaxDD |
| --- | ---: | ---: | ---: |
| 5m live L2 | +$670.69 | +$679.32 | 2.1526% |
| 5m uniform L2 | +$1,065.24 | +$1,087.50 | 2.2752% |
| 5m spread ×1.50 | +$469.70 | +$480.51 | 2.6849% |
| 5m fees ×1.25 | +$616.95 | +$625.76 | 2.1774% |
| 5m fees ×1.50 | +$563.09 | +$572.22 | 2.2021% |
| 15m live L2 | +$616.76 | +$625.87 | 1.9916% |

The pass rule allows ties within numerical tolerance (PnL ≥ baseline − 1e−9, MaxDD ≤ baseline + 1e−12). **All 24/24 passed against each baseline by tying.** The window shows no observed incremental harm or gain. Uniform depth improved modeled compounded PnL by $394.55 versus live depth. Widening spread cut it by $200.99. Execution assumptions mattered more than the version change in this window. Replaying the capture again cannot create another blind sample.

### Reproducing the checks

The checked-in fixture combines 18 × 31 V10.14 checks and 18 × 22 V10.15 checks for **954/954** Rust comparisons with historical Python reference outputs at absolute error < 1e−12. Both packs use the same CS18 reference time (`tc = 1797656400`), candle history and settled funding inputs. The regular release suite checks 73h truncation, open perturbation, price and count scaling, funding scaling and reflection. No Python runtime is needed.

The full market capture is external. To reproduce the 171.50-hour replay, put the original `post_pkl_live_info.json` in a separate archive directory. Its SHA-256 is `da0541bebf92dfa389b45dbbef5a6963beedaf2e272b4011926b8513a16f6640`. From the repository root run

```sh
HL_RESEARCH_FIXTURES=/path/to/archive RUN_ONESHOT_LIVE_OOS=1 \
  cargo test --release --locked --manifest-path rust_core/Cargo.toml v1015_oneshot -- --nocapture
```

Check for 2,058 five-minute bars, 686 fifteen-minute bars and 24 passes against **each** baseline. This test reads the local file and never requests new market data. Opting in without the file fails explicitly. The archive path defaults to `/tmp/opencode` for compatibility. Older tests have additional optional comparisons when the archive holds `v1042_tc_ref_fixture.json`, `v1011_bars150h_fixture.json`, `v1012_tc_ref_fixture.json` or `v1013_tc_ref_fixture.json`. These files are separate from the 954 required comparisons.

### Production paper audit · December 9–26, 2026

The service observed live books and simulated fills across several revisions. The whole record cannot be attributed to the last promotion. At the Dec 26 10:47:56 UTC checkpoint, Wave 177 reported 46 events and 22 closed round trips.

| Measurement | Audit result |
| --- | --- |
| Net winners | 9 for +$3,005.69, mean +$333.97 |
| Net losers | 13 for −$1,378.83, mean −$106.06 |
| Win rate, payoff and net PF | 40.91%, 3.15× and 2.18× |
| Trading equity | $51,626.86 (+3.2537%) after $214.46 fees |
| Modeled treasury accrual | +$173.23 |
| Total equity | $51,800.09 (+3.6002%) |
| Locked reserve | $900 at the $52,000 watermark |
| Rolling maximum drawdown | −$281.15 (0.544%) |
| Depth walk and Rust tick processing | 0.00–2.15 bp and approximately 3–75 µs |

The reconciliation is $3,005.69 − $1,378.83 = $1,626.86, or about $73.95 per closed trip. Dividing total wins by absolute losses gives the profit factor. The $900 reserve is already in equity. Fees are already deducted. Adding only modeled carry yields $51,800.09. The earlier 09:12:50 checkpoint showed $51,799.42 with the same trading equity and $172.56 carry. The $0.67 increase came entirely from the model.

On Dec 25–26 the ETH hard stop preceded a further $273.24 adverse move. The ENA inner-band scratch reduced the loss by 58.5% versus the hard stop and preceded another $99.91 slide. The NEAR short’s 146.3 bp ratchet secured $144.88 net before a rebound above entry, preserving an estimated $273.26 gross. The three ex-post comparisons sum to $646.41. They depend on the chosen counterfactual horizon and add nothing to realized PnL.

The 17-day ALL chart spans about 16.58 elapsed days. The repaired curve starts at $50,000 five minutes before the first ledger event at Dec 9 21:00:09 UTC. Wave 177 measured a $0.00 jump at the backfill seam. Historical realized events cannot restore intratrade marks that were never recorded.

## Related research retained from the earlier README

The following independent studies used different universes and sample definitions. Keep their denominators separate from CS18. The original protocol notes and research commands remain available with `git show 59ac13a:README.md`.

| Archive | Observation | Implication |
| --- | --- | --- |
| [Whale flow](../research/whale_flow/) and [pool coverage](../research/policy_panel/) | Seven Nov 9 paper trades lost $22.07. Two stops contributed −$36.07. The first full Nov 10 control hour had 11 priced starts and zero qualifying momentum events. | Missing historical verdicts limit attribution. Match using entry facts and retain unknown outcomes. |
| [Delayed replay](../research/event_momentum/) | A false-to-true crossing required a newer executable quote after one second. Intent expired at five seconds. | An observed signal and a fill are separate events. Unknown startup history cannot establish a crossing. |
| [Hyperliquid book](../research/hl_book/) | Top-level and five-level imbalance returned −9.44 and −9.00 bp at one second, −13.87 and −13.14 bp at 60 seconds in the initial Nov 10 prefix. Only 6–12 windows per case had labels. | Standalone imbalance lacked support. The retained SOL veto has a different role. |
| [Weekly momentum](../research/weekly_momentum/) | Base return +9,284.56% in 2021–23 reversed to −58.63% in Jan 2024–Oct 2026, versus −6.61% buy-and-hold in the later period. | Development performance did not persist. |
| [Carry bounds](../research/carry_bounds/) and [forward cohorts](../research/hyperliquid_carry/) | All 92 funding events were included. The upper net bound was −2.02411 USDT under base costs and −22.29346 under stress. | Positive funding did not cover execution costs. |
| [BTC SMA200](../research/btc_trend/) and [cost band](../research/btc_cost_band/) | Jan 2022–Oct 2026 returned +226.26% at base costs with 32.07% sampled hourly drawdown. The strategy lost 13.44% in 2025. | A few trends dominated. Hourly marks cannot bound intrahour losses. |

The [Kraken source](../research/kraken_source/README.md), [paper cohorts](../research/kraken_paper/README.md) and [perpetual studies](../research/kraken_perpetual_paper/README.md) retain their own admission and validation records. No observer supplies production orders.
