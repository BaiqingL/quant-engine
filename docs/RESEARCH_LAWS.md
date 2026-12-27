# Research laws · #1–#258

[Desk](../README.md) · [Seven eras](EXPERIMENT_HISTORY_AND_LEARNINGS.md) · [The 14 legs](EXPERIMENT_HISTORY_AND_LEARNINGS.md#reading-the-14-legs) · [Live deployment](ARCHITECTURE_AND_LIVE_DEPLOYMENT.md)

The team used **law** for an empirical finding at a particular strategy revision. A result can describe a rejection, an intermediate lead or a promotion. For example, a second V-reversal window looked useful in Wave 58 and failed replication in #41. The most durable lesson was to ask **which trades change**, then check the path, costs and drawdowns of those trades across conventions. A higher full-period return alone was insufficient.

This register consolidates the OpenCode experiment ledger (`swarm_experiment_results.md`), its checkpoint reports and the release handoff. Wave and batch identifiers refer to those historical records. Some checkpoints report a range jointly. Those ranges stay together here. For the few numbers with no surviving attribution, the register identifies the gap and gives the neighboring evidence. The full sweep, private tapes and source ledger are outside this checkout. For reproducible local checks see the [benchmark notes](EXPERIMENT_HISTORY_AND_LEARNINGS.md#benchmarks). Current constants and execution order live in [hl_perp.rs](../rust_core/src/hl_perp.rs).

## How to read the evidence

- Dollar amounts marked **Δ** measure net PnL change relative to that experiment’s frozen parent. U195 and N195 are the uniform and native 195-day runs. N16, U16 and the 45-day runs are shorter windows. P15 denotes the pure 15-minute run. Results from different parents, clocks and compounding conventions cannot be added.
- A positive ΔDD means **worse** maximum drawdown. One basis point (bp) is 0.01 percentage points. Zero-DD requires no increase relative to the parent, even when a single rounded lot creates a tiny difference. The portfolio itself can draw down.
- 6H or 7H in a gate means six or seven evaluation horizons. DG3 is the ledger’s joint screen across horizons and subwindows. OOS18 triples count nonnegative PnL changes, strictly positive changes and non-worsening DD. M9 pairs report PnL and DD coverage in an additional split test. Thresholds tightened over time. STEP applies an abrupt cut and RAMP spreads it over a transition.
- A full neighborhood requires every tested adjacent coordinate to pass. LOCO removes one coin at a time. Dual and triple tests repeat across fill or clock conventions. A c17 test recomputes predictors on the reduced universe. Cost and capacity stress are separate gates. Denominators count settings, splits or checks as labeled. They do not imply independent market samples.
- `tt` denotes the trailing trigger. Stage 0 protects an unconfirmed trade, Stage 1 covers its initial excursion and Stage 2 ratchets a profitable position. A shave tightens a stop. `kup = 0` prohibits an upward allocation adjustment. HWM is the trading-equity high-water mark. A 0.0001 weight change is one step at four decimals.

## From entry filters to excursion control

**Laws #1–#30 · Waves 41–56 · V10.4.2 to V10.6.0.** The first experiments tested whether to take more breakouts or resize them. Positive conditional expectancy and lot rounding forced the research toward exits. The last rows explain why the small collar and two-tier cushion shipped together.

| Law | Experiment and finding |
| --- | --- |
| #1 | **Wait for BTC alignment.** AAWF–AAWH tested 1,134 cells. Trading through COIL added $2,138 or $5,072 on U195 in promising variants, yet widened split DD by 35–80 bp and lost $19–$320 over the 134h holdout. Keep the macro gate. |
| #2 | **Require one fresh crossing.** AAWI/AAWN tested 864 cells. Allowing a sub-10 bp probe before the 10–120 bp opening-range breakout (ORB) lost $2,220–$4,418 on U195. Shallow probes could reflect absorption. Late macro confirmation could arrive after exhaustion. |
| #3 | **Avoid boosting at peak equity.** AAWK’s 3,240 convention cells included a clean-breakout variant with ΔU195 +$4,581. A larger first losing trade off the HWM added 5–48 bp of DD. |
| #4 | **Recovery depends on the reset.** The joint #2–#4 report (AAWI–AAWT2) found shallow equity-band boosts unstable when subwindows restarted at $50,000. The seven-engine rejection also covered an extra slot after a ratchet and a second leg from a two-hour box. |
| #5 | **A negative slope can still select winners.** In 5,238 convention cells, V-whipsaw correlations ranged from −0.107 to −0.203. The flagged trades still averaged +$35–$60 against +$130.68 across 347 B trades. Entry damping sacrificed positive expectancy. Test a failed ORB after entry. |
| #6 | **Preserve range and cooldown discipline.** In-box VCP/EMA24 probes lost $893–$9,241 on U195. Two-bar climax shorts faded one-hour continuations and lost $1,465–$3,095. Tight overnight carry found no 16–45 day support and shorter cooldowns chased extensions. |
| #7 | **C conviction does not warrant leverage.** Scaling 0.45× to 0.95× gained $3,180–$3,852 on U195 and passed 90/90 LOCO PnL checks, yet only 12–14/18 DD checks. A relaxed extension produced no 16-day trades. |
| #8–#12 | **Sleeve-specific timing.** The post-Wave 48 summary groups ABCQ/ABDA/ABCW, ABCS, ABCZ/ABCT and ABCV/ABCY/ABDC. A typically resolved in 5–25 minutes. Its stall and leader-reversal exits each failed 216 cells. Within B’s −5.2 to +6 bp basis band, expansion could reflect trend demand. An upside V in C could supply the climax. B’s post-entry failed-ORB response beat entry cuts based on whipsaw, wicks and peak giveback. One giveback cut passed 28/28 stresses yet improved just 8/18 splits and cleared 162/180 LOCO. |
| #13–#14 | **Individual attributions unavailable.** Between the #8–#12 report and Wave 49, ABCX tested earlier whipsaw-conditioned profit locks. A +$698.22 U195 variant cut multi-hour runners, while high cuts improved only 9–10/18 splits. ABDI’s longer combined reversal clocks failed 216 cells. These are contemporaneous findings. The records do not assign either number to a test. |
| #15 | **Basis asymmetry.** A contrarian 24h basis lock correlated negatively on six horizons. Damping it at 0.22 lost $1,631.69 on U195 by removing short-squeeze runners. Even tiny cuts moved lot sizes. Oscillation near zero and moderate alignment had positive correlations. |
| #16 | **Keep the 24h whipsaw clock.** Replacing the two 12h halves with 36h or 48h histories clipped trends that had already stabilized. ABDI/ABDF found 0/432 passes. |
| #17 | **Allow EMA retests inside the band.** ABDM/ABDO found 0/432 joint passes. EMA24 crossings often represented ordinary pullbacks already covered by the inner boundary and 45-minute stop. |
| #18 | **Avoid redundant late stops.** A second 90/120-minute failure rule or decay after 19:00 UTC found too little remaining support after the 45-minute filter and EOD exit. ABCR/ABDN gave 0/432. |
| #19 | **Protect fee clearance.** The 60-minute Stage 1 dead zone separated a weak excursion from one worth locking. The tested STEP/RAMP cuts were 20/16 with a 1.34 × ATR15m stop distance. |
| #20 | **Bound the initial trim.** At 0.70 × tt and base 0.068, one U195 split moved from −$0.51 to +$9.60. Increasing the base to 0.085 hurt HYPE/DOGE. Later tests narrowed the cap further. |
| #21 | **Test the notch and lock together.** ABID1’s pure notch plus adaptive minimum cleared 55/56 full neighborhoods. A flat minimum missed ADA on one open-fill branch (179/180 LOCO). Restoring the 7.80 split also damaged neighborhood stability. |
| #22 | **Move the Stage 2 floor with giveback.** The V10.6.0 checkpoint specifies giveback `0.0160 − d_gb × u_gb` and lock floor `0.0025 + 0.65 × d_gb × u_gb`. ABIZ1_B coupled this to a 0.66 cap and passed four conventions, 180/180 LOCO and 28/28 stress. A 0.55 cap cost $44.39 on P15. |
| #23 | **Test four-decimal boundaries.** In the V1b comparison, moving the cushion from 0.0002 to 0.0003 changed dual passes from 0 to 214/216. The M1d LOCO count moved from 162 to 180/180. |
| #24 | **Use a common cap below 0.66 × tt.** Three engines confirmed the upper bound on the whipsaw intervention. In ABJT the count of settings with full LOCO went from 0 to 16/16. |
| #25 | **Smooth the 0.94 equity cliff locally.** A 200 bp transition depressed recovery at 4–5.04% DD. A 15–30 bp collar smoothed the ADA discontinuity while leaving the CS18 path unchanged. |
| #26 | **Locate the safe interval.** A width of 8–30 bp starting at 0.9400 covered ADA’s 0.9405 and stayed below the observed CS18 minimum of 0.9495. The multiplier was `0.75 + 0.25 × clamp((equity/peak − 0.94)/width, 0, 1)`. |
| #27 | **Simplify the lower notch.** Dropping the lower threshold to zero with base 0.070 removed a free parameter. M1d reached 107/108 joint passes and 27/28 complete neighborhoods. A 7.80 lower cut yielded at most 2/8 neighbors. |
| #28 | **Probe the low band separately.** The [0, 7.80) interval needed a 0.0002 reduction. Exempting [7.80, 15) was initially feasible. The final pointwise monotonicity test in #30 settled the production rule. |
| #29 | **Intersect engines.** The sequential RAMP pair (0.00150, 30.5) overlapped at collar widths 28–30 bp. ABNI1 passed 56/56 spot checks including 180/180 LOCO and 28/28 stress. |
| #30 | **Enforce pointwise non-increase.** Eleven engines converged on the two-tier rule. Keep [45, 55.5) unchanged for `vz12 ≤ 0.50`. Use −0.0003 for high whipsaw with `wc72 ≥ 28`, [28, 41.5) or ≥55.5, and −0.0002 elsewhere. The 10,640-point grid checked `w1060 ≤ w1050 ≤ w1042`. |

## Where simple refinements failed

**Laws #31–#80 · Waves 57–64 · V10.6.0 as parent.** A shorter hold can increase fees by converting a passive target into an aggressive exit. An attractive slice can also depend on a single coin. Both problems recur in later waves.

| Law | Experiment and finding |
| --- | --- |
| #31 | **Near-target compression.** At 65–85% of target, tighter giveback substituted 4.5 bp taker stops for 1.5 bp maker exits. ABOM1 lost $1,126–$3,506 on U195 and passed 0/20 seven-horizon tests. |
| #32 | **C stall and ratchet.** The stall rule gave 0/54. A +$59.73 ratchet reached 175/180 LOCO, with DD up 0.000049%. |
| #33 | **A’s small sample.** The observed 16.34-day 5m window had 12 wins from 12. It contained no large-loss cluster on which to justify a new damper. The sample cannot establish a future win rate. |
| #34–#35 | **Calendar and hold time.** Pre-EOD compression gave 0/20, moving close-back gave 0/81. Three- and four-hour compression survived 28/28 stresses in a promising run. One-lot DD drift (+0.000034%) and fewer than 14 improving splits blocked promotion. |
| #36–#39 | **Approaching the cutoff.** Wave 58 rejected a $5M–$17M liquidity collar (0/20), a collar just before the 0.75 EMA ceiling (0/40), premium/funding/ATR collars (0/40), smoothing the −42/−180 bp rollover boundary (zero joint passes), and funding acceleration, relative returns and trade surges (0/288). |
| #40 | **Individual attribution unavailable.** Wave 58 separately reported a promising 24h + 24h V-reversal (ABOY1). It gained $1,334.03 on U195, reduced DD 9.09 bp, reached OOS18 18/14/18 and had maximum absolute correlation 0.1375. The attempt to replicate this lead is explicitly numbered #41. |
| #41 | **Replication reversed the decision.** Four engines ran 96 settings each for VW24_48. Tail support was just 9.8%, only 11–12 splits improved, and one P15 split added 0.00005% DD. No joint pass. |
| #42 | **Shorter V clocks and rejection candles.** Adverse CLV/wicks and 6/12, 8/16 and 12/48-hour reversals failed the respective screens (0/288 joint, 0/144 dual, 0/72 seven-horizon). |
| #43 | **BTC chop.** A coiled BTC range can precede a large move in followers. BTC chop/trend cushions gave 0/100 across six conventions. |
| #44–#55 | **Wave 60 grouped screens.** Efficiency chop, range extremes, funding persistence and flips gave 0/504. Breadth and return dispersion gave 0/324. Altering normalized pierce gave 0/39. Adverse trade counts and return flips gave 0/252. Single-lag V snaps had no joint passes. Stage 0 smoothing and wider DD collars gave 0/286, rollover cushioning 0/75, and funding surge, maxima and adverse share 0/180. |
| #56 | **Two-coin support.** For strictly positive N16 gains after each coin is removed, at least two coins must contribute. Removing a sole contributor leaves zero improvement even if every other gate passes. This is necessary and insufficient on its own. |
| #57 | **Keep the maker target and trigger.** Conditioning either on whipsaw gave 0/300 joint passes in the closing Wave 60 screen. |
| #58–#60 | **V-envelope and C size.** The tested envelope combined 3h/18h whipsaw and 0.75 times its 6h/24h analogue by maximum. Tiny changes still displaced lots. Cutting C globally below 0.45× gave 0/200, conditioning C size gave 0/600 across four conventions and envelope-based Stage 0/1 exits gave 0/300 with only 11/18 improving splits. |
| #61 | **Do not extend B’s two-hour cooldown.** Even 2.5 hours could block re-entry after a shakeout. Five engines rejected 225 settings, with U195 losses of $4,596–$10,337. |
| #62 | **Session tapers.** Smoothing into 08:00 or out of the London/NY overlap before 17:00 reduced exposure during productive hours. 0/128 passed. |
| #63 | **Ranking simultaneous breaks.** Fifty U195 collision bars exposed the cost of sorting by weight, EMA compression or whipsaw. No passes in 230 settings. Keep normalized pierce. |
| #64 | **Whipsaw-band interpolation.** Only 1/480 passed the joint screen in ABSI/ABSJ/ABSQ. LOCO reached 148–158/180 with SOL losses of $404–$788. |
| #65 | **Sparse weak excursions.** A sub-0.55 × tt dead-coil rule passed 15/20 horizon checks in one run but touched at most 10/18 splits. Joint score 0/416. |
| #66 | **Excess-peak giveback.** A quadratic ratchet plus V-envelope could deliver 180/180 positive PnL changes yet miss the DD gate. Eight-engine replication found no robust neighborhood. Two additional runs gave 0/384 four-convention passes and 0/516 with six neighbors. |
| #67 | **Leave room before the trigger.** Pre-trigger collars and extending Stage 1 outside the box gave 0/1,058. Trades between 0.60 and 1.00 × tt still needed room to develop. |
| #68–#70 | **Hazard tails.** JPA/ELPO collars or tails gave 0/874. Stronger whipsaw, trade-count, PS and LMSW damping gave 0/760. Adverse basis, trend extension and streak length gave 0/1,440. |
| #71 | **Peer basis, TR surge and adverse pins.** Eight engines gave 0/1,130. Range expansion could confirm a breakout, and taxing peer-relative basis penalized 45-day leaders. The basis variant reached 231/270 triple LOCO. |
| #72 | **Attribute first.** ABUS1 reported +$53,696.28 at 4.725% DD on V10.6.0 U195. Its A/B/C attribution was +$4,227.14 / +$47,382.23 / +$2,086.91. A alone supplied +$2,636.23 on N16. Gap exhaustion, C target and C extension cuts gave 0/88. |
| #73–#78 | **Wave 64 cross-checks.** Thin BTC trend, synchronization and funding headwinds gave 0/680. Decoupling, trade concentration and volume variation gave 0/1,550. Amihud illiquidity, funding acceleration and adverse range share gave 0/980. Relative volume and multi-clock adverse share gave 0/830. Clean-band hysteresis and alternative AFT windows gave 0/1,630. |
| #79 | **Base giveback and rollover.** Low-volatility caps, high-volatility floors and unlocking rollover stages gave 0/147. Keep the 160 bp base and rollover guard on this parent. |
| #80 | **Uniform rollover cuts.** A +$777.13 U195 result reduced DD 32.39 bp but reached only 13/18 on M9. Seven engines found 0/196 joint passes. A blanket reduction from 0.30× penalized clean signals alongside fragile ones. |

## Testing alternative clocks and liquidity measures

**Laws #81–#114 · Waves 65–69 · Search for V10.7.0.** The batches below used hour-aligned inputs where applicable. The count is the recorded joint pass count unless a different screen is named. Single-wave reports use the number of completed runs at that checkpoint.

| Law | Experiment and finding |
| --- | --- |
| #81 | Rollover caps conditioned on V10.6 weights and whipsaw passed 28/28 stress and improved PnL in all 270 folds. Only 262 met both LOCO criteria. Five splits had no rollovers. None of 2,116 settings met the joint, neighborhood and LOCO criteria together. |
| #82 | An earlier Stage 2 trigger, an extra minimum lock and a high-whipsaw giveback tier scored 0/128 across four conventions. |
| #83 | A third tier of one to five weight steps for chasers, high whipsaw or ELPO/JPA scored 0/316. Extra rounding complexity gave no robust improvement. |
| #84 | The short-hour alternatives `WAH_12`, `CDD_6` and `TID_6_24` scored 0/300 over two engines. |
| #85 | Sloping the Stage 0 base, bridging inactive bands, smoothing thresholds and pairing these with later stages gave 0/902 complete passes. Tied short windows and 0.006 bp of lot drift were enough to fail. |
| #86 | Short 3/6h and 6/12h V-reversals, FRW and TBD gave 0/256. A bounce could supply momentum for the breakout. |
| #87 | Open-free pin ratios, one-hour trade bursts and asymmetric volatility gave 0/192. |
| #88 | Crabel drift over 6, 12 or 24h, alone or with whipsaw, gave 0/256. The existing EMA ceiling already limited drift. |
| #89 | Relative 12/24h lag and narrow-range lag gave 0/192. Slower followers could catch up after breaking out. |
| #90 | Peer averages for VW72, AF24 and PBD24 gave 0/300. No evidence supported an additional market-wide filter beyond the existing peer adjustment. |
| #91 | BTC-only 12/24h extension and 72h/12h whipsaw overlays gave 0/512 across four engines. |
| #92 | Initial stop trims, a 15-minute early intervention, moving the target or interpolating the stalled band separately gave 0/592. |
| #93 | Funding/return dislocation, true-range autocorrelation and CLV sign flips gave 0/384 after four-engine confirmation. |
| #94 | Standalone 24h TR tail kurtosis, adverse versus favorable trade count and carry drag gave 0/288. The later 72h split-clock result has a different horizon and intervention. |
| #95 | Peer premium dispersion, funding variability, TR term slope and decaying body efficiency gave 0/864 across eight engines. |
| #96 | Signed 6/48h funding acceleration, symmetric wick churn and 12/72h trade deceleration gave 0/576. |
| #97 | Multiday V and three-part W reversals gave 0/960. The 12/36h W correlated 0.733–0.765 in magnitude with the existing V. A shorter W reached 244/270 LOCO but deteriorated on 45 days. |
| #98 | Starting the portfolio collar at 0.5–2% DD suppressed trades involved in recovery, costing $18.60–$2,184 on U195. 0/150 passed. Retain the narrow 5.70–6.00% region. |
| #99 | With entries frozen, adding ELPO or JPA to exits changed N16 and P15 by $0. Stronger V terms reached at most 12–13 improving splits. The combined screen gave 0/306. |
| #100 | Overhead trade supply and nearby resistance passed six invariance checks with correlations below 0.25. Many 24h walls had already cleared. Reclaiming a 72h range could be profitable. Final count 0/512. |
| #101 | A trade-weighted wick across the boundary at cut 26 and damping 0.32 preserved PnL and DD in 18/18 splits. Only 9 improved and LOCO reached 156–158/180. Joint count 0/384. |
| #102 | VWAP relative to TWAP as a measure of top-heavy distribution or a hollow rally over 24/72h gave 0/640 across five engines. |
| #103 | Funding spikes weighted by trades or TR and absorption versus CLV gave 0/384 across three engines. |
| #104 | Soft near-ceiling wick scars and surge-wick reversals gave 0/512. Once the wick high was cleared, the same level could propel the breakout. |
| #105 | Sprint from a 72h extreme, double-top retest and expanding-range patterns gave 0/640. The 72h expanding range reached 250/270 strict triple LOCO. |
| #106 | Early ABAAV2 results for 12/24h and combined wick/trap signals were 0/128, with at most 10/18 splits strictly better. |
| #107 | Lo–MacKinlay 4- or 8-period variance ratios, overheating and excess intrabar reversals over 72h gave 0/640. |
| #108 | Peer-relative return outliers, trade-count heat and chop dispersion gave 0/896. |
| #109 | B’s recent 1h or 3h exhaustion, 72h funding reversals and asymmetric TR skew gave 0/640. |
| #110 | Trade exhaustion immediately before the breakout, consecutive bars, persistent funding crowding and a one-hour range climax gave 0/512. |
| #111 | Chronological 24/72h trend drawdown, chop-to-range ratio and funding coefficient of variation gave 0/640. |
| #112 | Reusing the existing history for pairwise ELPO/JPA/whipsaw corners and a three-variable distance to the cutoffs gave 0/768. |
| #113 | Tail-bar share, Wyckoff trade-count elasticity deficit and fitted 72h funding slope gave 0/640. |
| #114 | TR jump skew, peak trade counts and 6/24h span concentration gave 0/1,152. Span concentration reached 258/270 LOCO but failed on 45 days. |

## Finding the split clock

**Laws #115–#147 · Waves 69–77 · V10.7.0.** The return of Sleeve C was only one part of its value. It could also reduce portfolio drawdown. For B, the best timing for risk reduction differed from the best timing for a stop change.

| Law | Experiment and finding |
| --- | --- |
| #115 | C’s negative premium or BTC surge, B’s adverse premium collar and a joint premium shield gave 0/1,280 across ten engines. |
| #116 | Wick-to-body ratios, trade drought and asymmetric wick bias gave 0/1,024 over eight completed engines. |
| #117 | Parkinson volatility acceleration, concentration of favorable returns, top-three TR share and recent normalized funding gave 0/1,280. |
| #118 | Damping C near the existing extension, four-hour rally, wick and volume thresholds failed 1,024 settings. |
| #119 | Range maturity, median absolute deviations in TR and trade count, and adverse funding share gave 0/1,280. |
| #120 | **Measure C at portfolio level.** C’s 0.45× weight contributed $536–$552 on short histories and $2,627–$3,746 in 195-day ablations, while reducing portfolio DD by 20.7–110.9 bp. Five engines found 0/417 passing cuts. This measures interaction with the book and differs from the direct attribution in #72. |
| #121–#126 | **Six batches, ABAAU6–ABAAN8.** Trade surge, CLV deficit, TR quartiles and funding sign changes gave 0/896. Kaufman extension, geometric TR deficit, weighted drift and funding spikes gave 0/1,024. TR deceleration, trade kurtosis, funding skew and adverse bars gave 0/896. Parkinson vs close volatility, streaks, trade/funding correlation and range location gave 0/1,024. Open-free whipsaw, top-two trade share, time above funding average and span ratio gave 0/640. Jump size, trade decay, funding imbalance and midpoint traps gave 0/896. The best documented midpoint lead reached 173/180 LOCO but OOS18 was 17/11/17. |
| #127–#128 | Conditional midpoint traps, drift reversals and half-window asymmetry gave 0/896. Alternative midpoint reversal lengths gave 0/1,408. The 5/20 lead added $375–$416 on U195 and preserved M9 but reached 171/180 LOCO and just 12–13 improving splits. |
| #129 | Range entropy deficit, TR-weighted adverse CLV, adverse-bar trade share and funding drift acceleration gave 0/1,024. |
| #130 | Box-midpoint lags from 4/16 through 12/48h gave 0/896. |
| #131 | Weak adverse envelopes and box margins around the geometric midpoint gave 0/1,408. Moving the sign boundary had no support. |
| #132 | Gentle interior cuts in range position, efficiency, trade counts and adverse midpoint gave 0/1,280. |
| #133–#134 | Peer-relative lag, midpoint and adverse funding excess gave 0/768. Solo extension and deficient breadth gave 0/512 at the four-engine checkpoint. Both laggards and leaders could earn money. |
| #135 | Event 40 prompted tests of earlier C exits and ratchets. Nine engines found 0/1,152. One stopped trade did not justify changing the rule. |
| #136 | Macro swing crowding over 72h gave 0/1,152. |
| #137 | Five-minute A impulse adjustments gave 0/1,024 across eight engines. |
| #138 | Multiplying pairs of B shields gave 0/1,408 across eleven engines. |
| #139 | Serial correlation and geometric slope deceleration over 72h gave 0/896. |
| #140 | Counter-side peer breadth for B and C gave 0/1,024. About 94% of C climax shorts occurred during broad rallies, so a broad-rally veto would remove the setup itself. |
| #141 | Counter-side funding and macro drift gave 0/896. The latter managed 268/270 nonnegative LOCO results on just six hits. |
| #142 | **Entry-time lag and the peak denominator.** A collar beginning at 1.27–1.30% DD missed ENA/HYPE entries above 0.992 of peak. Removing sub-cut stop protection hurt M9. Trimming lots on earlier winners reduced the peak, making the later percentage dip worse. |
| #143 | **Coupling made the solution less brittle.** Tying Stage 0/1 gain to damping near 0.085 while sparing the winner interval produced full eight-neighbor regions on four engines. A V1b lead still missed one of 180 LOCO runs. |
| #144 | A one-step cushion below the protected low-Z4 interval reached 180/180 dual LOCO in four engines. An ETH split missed by $0.01 at a lower bound of 8. The tests narrowed the protected region to [4.50, 17.8). |
| #145 | **Z4 alone could not separate the trades.** ADA and BTC winners scored 30.12 and 30.26 with whipsaw ≤5.24. An XRP loss scored 31.84 with whipsaw 67.98. `z_eff = z4 × min(1, wc72 / 12)` widened the viable cut interval from 4.2% to over 35%. |
| #146 | **Split the clocks.** Keep raw Z4 for `min(1, z4/31)` and the ramp above 17.8. Use effective Z4 for the high-tail entry cut. Using the scaled value everywhere disabled useful 45/60-minute protection. A hand-picked ENA box also cost $4.08 on a ZEC holdout trade. |
| #147 | **Retain nonzero stop gain.** Removing it gave 0/32 joint passes and 0/5 horizon variants. Lowering the base from 0.068 to 0.056 spared ETH/BTC stop-outs. Eight engines supported the KS56 Stage 0/1 combination, with full dual or triple LOCO coverage, 18/18 fixture parity and roughly 94h of holdout checks. |

## Curvature, squeeze risk and coupled exits

**Laws #148–#184 · Waves 78–88 · V10.8.0 and early V10.9.0.** Normalization mattered twice. A price inversion should reverse direction coherently, and changing the denominator of a z-score changes the threshold’s meaning. Several impressive full-grid results below depend on very few distinct trades.

| Law | Experiment and finding |
| --- | --- |
| #148 | Extra Z4 giveback, a Stage 1 ramp and rollover Stage 0/1 changes produced 0/148 joint passes over V10.7.0. |
| #149 | Extending the W60 collar to higher weights gave 0/96. For C, scaling funding 100× exposed fixed premium cuts and fixed standard-deviation floors. Peer RMS or dispersion gave a scale-independent squeeze measure. |
| #150 | A fifth weight step in the low-Z4 W60 region shaved winners before the trough. Relative DD rose 0.000007–0.0003%. Keep the four-step cushion. |
| #151 | **Use hourly log prices.** EMA curvature passed six invariances, including inversion with direction reversed to within 4.4 × 10⁻¹². A C floor of 0.10× kept ENA within the 5 bp depth cap at $150k and enabled 35/35 stress passes. Negative basis also exposed short-covering risk. |
| #152 | **Normalize by lag separation.** Multiply 10h curvature by `48/(H − 24)` for H = 56, 64, 72, 80, 88. A 72h seed retained about 13.4% transience in EMA72. Using 151 hourly closes over 150h yielded about 98.5% convergence without splicing feeds. This older feature has a longer clock than the 14 later additions. |
| #153 | **Use a Boolean C trigger.** Ramping C diluted the ENA intervention and failed $150k stress. Keep the ramp on B. Two SUI/AAVE trades explained the low-whipsaw trough, and a climax cutoff of 7 lay between observed scores 5.59 and 8.71. |
| #154 | A current observation divided by 72h peer RMS distinguished a BNB setup while sparing PUMP/HYPE. Three engines matched to 12 decimals on the short fixture with the same available-history bound. Short input cannot supply 150h of data. |
| #155 | **Inspect the trigger population.** Only five eligible C observations reached 2.95 in the reported 212-day centered comparison. ARB at 3.469 and BNB at 4.536 were 1.067 apart. One-decimal LINK lots could hide a nominal weight change. |
| #156 | **Freeze the denominator.** Uncentered peer RMS gave BNB 3.530 and LINK 2.355, midpoint 2.9425. Centered dispersion gave a midpoint of 4.0025. With the former, cuts 2.80–3.10 all added $349.22 on U195. Eleven engines agreed on the fixture to 12 decimals. |
| #157 | **Flag single-observation sensitivity.** The broad V-whipsaw condition touched 12–13 hourly trades and disturbed splits. Bounding weight, whipsaw, Z4 and acceleration isolated one five-minute ENA observation. The resulting 160/160 grid and 25/25 horizon results share that observation. |
| #158 | Peer-relative curvature taxed lagging early breakouts. 0/160 joint, 17/270 LOCO. |
| #159 | Peer-relative Z4 correlated 0.5924 with effective Z4 and double-counted leaders during calm peer windows. 0/160 joint, 53/270 LOCO. |
| #160 | No B trade with entry deceleration above 16.5 reached the targeted Stage 2 exit. Conditioning giveback there gave 0/32 and 0/270 LOCO. |
| #161 | At whipsaw ≥21.6 the Stage 1 ramp already saturated. The added deceleration term changed four histories by $0 and produced 0/32. |
| #162 | A 12/36h, 5h-lag wedge cost $114.60 on U195. A 48/144h, 20h-lag version correlated 0.5969 with existing curvature and never fired on N16. Keep the 24/72h, 10h-lag version. |
| #163 | Six-hour burst exhaustion against 24h range reached 256/270 LOCO but only 10 improving splits and 15/18 M9. High cuts produced at most one 15m hit. |
| #164 | The 6/72h funding slope had low correlation (0.1715 maximum) yet cost $86.94 on U195. Basis recovery inside the existing bounds could confirm the move. 0/160 joint. |
| #165 | Synchronized 24h breadth overlapped the additive shield (r = 0.5356) and had no 16-day hits. 0/160 joint. |
| #166 | A 72h trade-count Herfindahl index penalized impulse leaders, costing $96.36–$960.85 on U195. 0/32. |
| #167 | B’s settled funding crowding had maximum correlation 0.0785. Cuts ≥1.45 had no N16 or P15 effect within the existing premium guard. 0/32. |
| #168 | Adverse 72h close location could precede a reversal out of compression. At cut 27 the damper cost $5.48 on N16 and $7.94 on P15. Higher cuts lost support. 0/32. |
| #169 | A 45-minute deceleration trim added $35.46–$85.15 on U195 and preserved DD on 18/18 splits but had no 5m triggers. Retain as a component for testing, with 0/32 standalone seven-horizon passes. |
| #170–#178 | **Wave 87 rejections.** Transferring basis, curvature or Z4 gates to A gave 0/32 each. A’s 5m catch-up trade had different reversal polarity and no P15 effect. The same summary rejects BTC curvature (r = 0.4789), moderate C crowding, adverse churn, V traps, overhead density/deficit, prior rejection scars, span exhaustion, a late B stall and deep ORB retreat. |
| #179 | **Test B and C together at 60 minutes.** One B entry-price region contained 43 losses and 13 wins. Pairing protection there with a C failed-climax trim below 0.50 × tt produced 270/270 LOCO and 24/25 horizon variants on M8e. V1b added $209.69 on U195 and reduced DD by 1.82 bp. |
| #180 | A C basis/acceleration squeeze rule added roughly $827–$906 on U195 and $143 on short histories. One variant passed 35/35 stress but only 10/18 splits improved. Coupling remained important. |
| #181 | A 12/72h adverse wick wedge matched 36/36 fixtures. Breakouts above 7 still averaged +$144.50. Damping them produced 0/32. |
| #182 | Extreme effective-Z4 thresholds of 55–98 left N16 unchanged. 0/32 joint and 0/4 holdout passes. |
| #183 | Deep deceleration thresholds of 36–84 overlapped the existing rollover guard, giving 0/32 joint and 0/4 holdout passes. |
| #184 | Combining the B/C trim and C squeeze with a scar-conditioned interpolation of the inner close-back toward the ORB edge produced 160/160 horizon checks, 280/280 stresses, 2,160/2,160 strict triple LOCO checks and 20/20 cluster exclusions on M1d3. The U195 gain varied with EOD fill ($677.59 vs $688.33). |

## Orthogonality and timing

**Laws #185–#205 · Waves 89–97 · V10.9.0 to the V10.10.0 search.** These findings distinguish missing history, mathematical collinearity and fill-convention sensitivity. Each could make a candidate look stronger or weaker than the same rule in the live clock.

| Law | Experiment and finding |
| --- | --- |
| #185 | A stall trim at 30/45 minutes produced 0/64 horizon passes and cost $489.22 on U195. A’s catch-up window could need the full 150 minutes. |
| #186 | A 30-minute underwater trim for B had no matching step on the hourly grid. 0/32. |
| #187 | Immediate scar-based close-back at Z4 cuts ≤19.5 clipped early 15–30 minute retests. P15 fell $410–$571, with 0/32 horizon passes. |
| #188 | Suppressing positive acceleration above 55–115 removed momentum from ordinary 10–120 bp crossings. 0/32, with holdout losses of $12.95–$24.40. |
| #189 | Damping high Z4 at whipsaw below 14 produced 0/32. The multiplicative effective-Z4 gate spared these low-whipsaw signals. |
| #190 | **Wait 3,600 seconds.** Delaying close-back interpolation spared the first three 15m retests. M1d3 reached 158/160 joint, 2,160/2,160 LOCO and 280/280 stress. M5d4’s companion rule passed 32/32 and 270/270 LOCO. |
| #191 | A high-Z4 Stage 2 lock supplied protection where the whipsaw term had been zero. One M1d3 variant gained $743.48 on U195, cut DD 4.3921 bp and passed 270/270 LOCO. |
| #192 | **Check alternatives across conventions.** Dropping the hourly-dominated A1 arm resolved a $150k capacity failure for 12f3. Its A2-only combination reached 96/96 dual, 840/840 stress and 6,480/6,480 LOCO. Other engines used different combinations. |
| #193 | ATR-normalized pierce damping failed five engines. Log extension from EMA24 improved all 44 reported holdout settings on four engines. A cut near 0.63 was more selective than one at 0.52. |
| #194 | The 16-day A sample contained five wins worth $2,614.80. Penalizing counter-moves, Z4 or deceleration risked cutting the lag that generated the trade. |
| #195 | B’s own premium tapered at 1.8–4.9 bp yielded 0/160 on M1d3 and 0/32 six-convention passes on 9f2. |
| #196 | A 72h cross-sectional premium z-score cut at 0.60–1.80 lost $9.45–$57.05 on holdout, with 0/32 passes and only 9–13 improving historical splits. |
| #197 | A six-hour-gated extension passed six numerical invariances, 35/35 stress and 270/270 LOCO on one engine. Open-EOD and spliced conventions had only 3–4/8 neighbors against a six-neighbor requirement. |
| #198 | A low-ATR giveback below 160 bp, an earlier trigger and a 30-minute Stage 0 variant failed. The low-volatility ratchet screen gave 0/32. |
| #199 | **Match startup history.** An 850-bar slice contained only 8–12 of 14 time-of-day observations. Restoring the 1,520-bar bound resolved the apparent zero holdout change. Ten engines then reported positive deltas and lower DD for this revision. |
| #200 | **Project out curvature.** Raw 24h extension correlated 0.52–0.63 with acceleration. Subtracting `β × clamp(s_acc, −80, 80)` for β = 0.0055–0.0075 reduced overlap. The M3d4 trial reached 32/32 joint, 35/35 stress, 270/270 LOCO and ΔU195 +$629.18. Rust uses 0.0075 and the 0.82 cut. |
| #201 | Four-way filters covered roughly 1.3% of trades. Early 15m stop changes also altered slot availability, raising DD by 3.37 bp in a reduced universe. Standalone failures included 0/128 and 0/576. |
| #202 | Broad cuts on 20–50% of selected breakouts reduced gains before the peak more than losses at the trough. The affected parent sample averaged +$158.50 per trade. More than 3,000 settings were examined. |
| #203 | **Combine complementary coverage.** Stage 1 round-trip protection added $104.40 on U195 in two matching runs. Orthogonal wick supply had maximum absolute correlation 0.2719 and 270/270 LOCO. Alone these mechanisms improved only 8 or 12–13 splits in representative tests. |
| #204 | Wick supply, Stage 1 protection and the 60-minute trim combined with no additional DD in three engines (1,296/1,296, 2,160/2,160 and 540/540 LOCO). Tapering ordinary C entries or widening the pre-ceiling cut hurt M9 or peak equity. |
| #205 | Eight engines confirmed the combined DD result. Raising the minimum lock only after a deep favorable excursion passed 32/32 six-convention joint tests, preserving room for shallow pullbacks without reducing base giveback on runners. |

## Cadence, parity and the Track-I census

**Laws #206–#234 · Waves 98–121 · V10.10.0 to V10.12.0.** Track-I entries below report cumulative, gap-free counts, with a family worth 9 × 64 = 576 cells. Do not sum these milestones. The independently evaluated exit combinations were a separate research track. A clock restriction described here concerns what the replay can observe. It does not add a one-hour trigger to Rust.

| Law | Experiment and finding |
| --- | --- |
| #206 | Limit simulated B Stage 0 evaluation to steps ≤900s. A coarse 1h close cannot stand in for a 15m decision. The four-leg comparison matched 54/54 recomputed-universe checks and all fixture weights. Four short weights differed from V10.9.0. |
| #207 | Six engines confirmed the four-leg core. Bounding the added Stage 0 branch to `22 ≤ wc < 56.5` avoided overlap with an existing inner-box rule at 56.5, resolving the kPEPE case. |
| #208 | Proportional excess-excursion locking and orthogonal 12h funding failed replication. Restricting both relevant Stage 0 and Stage 2 replay decisions to ≤900s yielded full 32-cell screens on four engines and 54/54 fixture agreement across eight. |
| #209 | Track-I finished the 7h-window 54h-lag steps 1–7 and 55h-lag steps 1–6. The reported prefix reached 86,589 surfaces, or 5,541,696 cells. |
| #210 | **Ramp width is part of the model.** Using 0.04 instead of 0.40 restored 14/14 double/triple exclusions and two 54/54 recomputed-universe sets. Seven engines supported the combination. |
| #211 | Sum directional log wicks over summed TR. Adjust the long window as `0.24 + √(H/24) × (ws_h − 0.24)`, then subtract it from the 6h ratio. At cut 0.727 only DOGE and SUI differed from the parent’s 54 weights. Continuous dual-branch trims passed 14/14 where a single trim left tiny DD increases. |
| #212 | All 7h windows at 54–60h lags and the first 8h groups through steps 1–2 at lag 56 were complete. The prefix reached 88,731 surfaces, or 5,678,784 cells. |
| #213 | Relative width 0.15 × 0.32 = 0.048 removed leakage from fixed width 0.12. The 0.028/0.056/0.112 proportional stop gains resolved the PUMP maker stress case. Tests reached 40/40 neighbors and 35/35 stress. |
| #214 | Track-I completed the 8h-window lag block and opened 9h tests. Family 10,000 marked 90,000 surfaces and 5,760,000 cells. |
| #215 | **V10.10.0 · `d30fba2`.** Six engines converged on the simplified SA48 condition and 0.00034 Stage 2 gain. Increasing it from 0.00028 moved a 45-day DD residual from +0.00045 to −0.00045 bp. |
| #216 | All 252 families of 9h windows at 54–60h lags were rejected. The 10h search took the contiguous prefix to family 10,275, or 5,918,400 cells. |
| #217 | A Stage 1 CLV cut of 0.07 gained $563 on U195 with 32/32 neighbors, yet reached 239/270 LOCO and lost $68.52 on holdout with +7.82 bp DD. A separate first-bar failure came from treating a single hourly bar as a 45m observation. |
| #218 | Track-I crossed six million cells during 10h windows at lags 56 and 55. Family 10,429 marked 93,861 surfaces and 6,007,104 cells. |
| #219 | **Use elapsed slots and wall time.** The 45/90-minute failed-ORB progression apportioned gain 36%/64%. Combined with orthogonal 6/24h TR burst, three-way CLV for two exit stages and a C lock, this reached 40/40 neighbors, 540/540 LOCO and 35/35 stress. |
| #220 | All 10h windows through lag 54 finished at family 10,505. The 11h run took the prefix to 95,346 surfaces, or 6,102,144 cells. |
| #221 | The 11h-window block, families 10,506–10,757, exhausted another 2,268 surfaces (145,152 cells). |
| #222 | The 12h-window runs at 58/57h lags took the prefix to family 10,842, or 6,244,992 cells. |
| #223 | The 12h-window steps 1–5 at lags 56 and 55 completed. The contiguous prefix passed 6.30 million cells while the next step was still incomplete. |
| #224 | **V10.11.0 · `af5d015`.** Six engines matched 54/54 weights, 40/40 neighbors, 35/35 stress and 14/14 exclusions. Reported gains were $790.92–$795.46 on U195 and $83.44–$87.17 over 119.67h. Track-I finished the 12h block and reached family 11,028 (6,352,128 cells). |
| #225 | Family 11,115 took the 13h search through 100,035 contiguous surfaces and 6,402,240 cells. |
| #226 | All 252 families in the 13h block ended at 11,261. The first six 14h families took the contiguous count to 11,267. |
| #227 | The 14h window exhausted lags 60, 59 and 58 (135 families) and steps 1–4 at lag 57 (36 more). |
| #228 | The contiguous count reached 11,558 families (6,657,408 cells). Results beyond the outstanding family 11,559 stayed outside the prefix. |
| #229 | **Resolve a near miss before counting it.** Family 11,559 S3 failed extended Gate 5 at 14/18 DD, 14/18 M9, 13/14 exclusions and 256/270 LOCO. Closing the gap took the count to family 11,751 (6,768,576 cells). |
| #230 | Through the 52h lag the 14h block covered 648 families and 5,832 surfaces. Overall family 11,910 marked 6,860,160 cells. |
| #231 | Lag 51 and the first seven steps of lag 50 completed. The prefix reached family 12,091 (6,964,416 cells). |
| #232 | **V10.12.0 · `26d06e6`.** The six-leg U2 release coincided with the 48h-lag launch. Family 12,276 crossed seven million cells (7,070,976). |
| #233 | Steps 1–8 at lag 48 added 72 completed families in that block. Overall family 12,357 marked 7,117,632 cells. |
| #234 | All 14h-window lags 60–48 covered 1,152 families and 663,552 cells. With three steps at lag 47, the cumulative prefix reached 12,441 families (7,166,016 cells). |

## Selecting the production stack

**Laws #235–#258 · Waves 122–145 and the release replay · V10.13.0 to V10.15.0.** The D5, D6 and D7 labels identify independent candidate sets. Selection used history through epoch second `1797656400`. The one-shot comparisons used later observations. Letter groups specify eligible sleeves, so CA means C and A. The [leg table](EXPERIMENT_HISTORY_AND_LEARNINGS.md#reading-the-14-legs) gives the final parameters.

| Law | Experiment and finding |
| --- | --- |
| #235 | **Standalone entry saturation.** In a separate 17,500-cell D5b screen, 89 settings passed seven horizons and three families reached 540/540 LOCO. None passed the joint screen with six or more neighbors. Full-size non-rollover B trades averaged +$375.85. |
| #236 | **D5a three legs.** Trade-weighted wicks, settled funding impulse and Kaufman efficiency formed `TUPLE_D5A_1.6x`. M2i/M6d gained $88.10 RAMP and $93.02 STEP over the $52,386.69 parent. Six engines supported the stack, including 35/35 stress and 1,620/1,620 LOCO. |
| #237 | **Add dispersion.** L4 divided mean absolute deviation about the mean by mean absolute funding plus half its RMS, with a denominator floor. Its maximum absolute correlation was 0.1337 against 29 prior variables. It added $10.70–$19.70 on U195. |
| #238 | D5a’s four-leg stack added $106.61/$115.70 on M2i/M6d. It passed 64/64 neighbors, 24/24 drop-one-leg checks, 14/14 exclusions, 35/35 stresses and 1,620/1,620 LOCO. |
| #239 | **Stress before adding a leg.** D5c’s body-chop ratio passed 35/35. Two trade-count alternatives and three six-leg variants each missed one stress. The six-leg U195 improvements of $59.40–$65.66 also lagged the four-leg parent candidate. |
| #240 | **V10.13.0 · `TUPLE_SYNTH_5L`.** Combining the four legs with body chop at a common 2,700s gate gained $115.61/$124.16 on M2i/M6d and reached $52,502.30 RAMP. The reported 60/60 holdout cells improved by $2.52–$4.80 over 132.42h. |
| #241 | **D6c divergence.** Return versus change in settled premium had maximum absolute correlation 0.1581 against 31 predictors. Twenty-four variants passed six engines and all stresses. An early 1,800s variant gained $8.73–$9.32 RAMP. |
| #242 | **D6a/D6c timing.** Entry cuts removed $17–$47 from winners and changed $150k lots. The checkpoint reported 184 six-engine and stress survivors for coupled 1,800/2,700s exits. Participation and divergence provided complementary candidates. |
| #243 | **V10.14.0 · `TUPLE_V1014_4L`.** Removing a coin shifted peer-premium means. An M8h c17 variant passed only 536/540, with +20.10 bp DD on AVAX before tightening. The single-coin four-leg addition avoided that dependence and reached $52,530.08. The 136.17h comparison reported 60/60 passes with incremental gains of $0.58–$1.20 over V10.13.0. |
| #244 | **D7 independence screen.** Ten new axes, each in two directions, had identical 150h and 73h results, exact hourly alignment and maximum absolute correlation ≤0.2849 against 35 active variables. All 45 pairs were checked. |
| #245 | D7a retained 477 single-leg specifications across eight axes with 168/168 Gate 2 checks. The inverted TR autocorrelation example gained $4.43/$4.78 on M2i/M6d with 1,080/1,080 LOCO. |
| #246 | Track-I 14h windows at lag 38, steps 1–8 (families 14,034–14,105), produced isolated q06/q94 boundary strips without an interior neighborhood. |
| #247 | D7a tested 3,840 four- and five-leg combinations on five axes surviving higher slippage. D7c found four additional axes in a finer, split-aware pass. The combined search then covered twelve axes. |
| #248 | All 225 lag-38 families and the first 72 lag-37 families were rejected. Seven more independent axes expanded the D7 search to nineteen. |
| #249 | D7d screened seven axes against 52 features over 27,072 evaluations, covering funding lead, funding/return divergence, autocorrelation, illiquidity, trade efficiency, semivariance and excursion. Lag 37 reached 144/234 families. |
| #250 | Through lag 37, the 14h block covered 3,231 families and 1,861,056 cells. Lag 36 opened with 36 families. Separately, D7c retained 1,302 candidates after the six-engine and stress screen. |
| #251 | The first seven lag-36 steps (63 families, 36,288 cells) again produced isolated endpoint successes at q06/q94. These could not satisfy the neighborhood criterion. |
| #252 | **D7c phase one.** Twenty-three candidates across five axes cleared the full screen, including 1,080/1,080 LOCO. An early CA acceleration cut at 0.672 and weight coefficient 0.24 gained $108.97/$123.30. The final C-only parameters differ. |
| #253 | **D7a five-leg alternative.** The 1,800s exit set gained $8.51/$10.79. It passed 168/168 Gate 2, 480/480 neighbors, 120/120 leg removals, 35/35 stress, 1,080/1,080 LOCO and two 540/540 c17 sets. |
| #254 | Steps 1–23 at lag 36 covered 207/243 families, 1,863 surfaces and 119,232 cells. Three more families in step 24 were complete at the checkpoint. The separate cross-set search continued. |
| #255 | **Complete the 36h lag.** Of 139,968 cells, 122,472 had nonzero damping. No active cell passed Gate 3. The final family had four isolated q94 Gate 2 hits and zero interior neighbors. All 25 lags from 60 through 36h accounted for 2,001,024 cells. The remaining 51 families through 14,786 were the start of lag 35. |
| #256 | **Provisional six-leg combination.** `TUPLE_SUPER_V1015_6L` paired two D7c and four D7a components. It passed all 168 Gate 2 cells, with maximum pairwise correlation 0.1873 and $127.92/$144.31 gains on M2i/M6d. This was an interim leader. |
| #257 | **D7d four-leg alternative.** Of 1,440 tuples, 700 survived the initial gates. The certified set gained $14.87/$17.38 with 384/384 neighbors, 35/35 stress, 1,080/1,080 LOCO and both 540/540 c17 sets. |
| #258 | **V10.15.0 · `TUPLE_D7C_V1015_5L`.** D7c’s C-only weight damper, CA tail shave/lock, two BCA timed shaves and a BCA premium lock gained $188.40/$189.34 on M2i/M6d. The four-leg backup gained $187.85/$188.93. The selected set reached $52,718.48/$52,719.42 with no increased Gate 2 DD. The later 171.50h replay passed 24/24 against each parent by tying them. |

## What the numbers support

The 14,786-family count belongs to Track-I. The alternatives in #235–#258 include separate experiments on different interventions and parents. Their screens overlap in time and data, so a pass rate cannot be treated as a probability of future profit. In particular, the incremental advantage of #258 over its four-leg backup is $0.55 RAMP and $0.41 STEP over 195 simulated days. The final replay measured non-regression on the available path. It supplied no new evidence of an incremental profit on that path.
