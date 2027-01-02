//! V10.15.0 Hyperliquid perpetuals. CS18 closed bars drive 5m lead-lag,
//! 15m opening-range breakouts and 15m climax shorts. The bounded rings
//! feed entry snapshots and the 14-leg exit stack. See docs/EXPERIMENT_HISTORY_AND_LEARNINGS.md.

use crate::schema::HftPosition;
use crate::util::{parse_f64, round2};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, VecDeque};
use std::io::Read;
use std::sync::{Mutex, RwLock};

mod depth;
pub(crate) use depth::DepthLimit;

pub const HL_INFO_URL: &str = "https://api.hyperliquid.xyz/info";
pub const HL_TRADE_ENDPOINT: &str = "https://api.hyperliquid.xyz/exchange";
pub const HL_TAKER_FEE_BPS: f64 = 4.5;
pub const HL_MAKER_FEE_BPS: f64 = 1.5;
pub const HL_TAKER_FEE_RATE: f64 = 0.00045;
pub const HL_MAKER_FEE_RATE: f64 = 0.00015;
pub const HL_MAX_BOOK_STALENESS_SECONDS: f64 = 25.0;
pub const HL_MIN_24H_VOLUME_USD: f64 = 5_000_000.0;
pub const HL_COOLDOWN_SECONDS: f64 = 1_800.0;
pub const HL_SLEEVE_B_COOLDOWN_SECONDS: f64 = 7_200.0;
pub const HL_SLEEVE_C_COOLDOWN_SECONDS: f64 = 3_600.0;
/// Crabel (1990) 24h diffusive overextension ceiling (`|close/ema24 - 1| / (atr15 * sqrt(96)) <= 0.75`).
/// Validated across 9/9 OOS splits (16.35d, 45.0d, 195.0d) on exact open[t+1] + 20-level L2 walk.
pub const HL_SLEEVE_B_MAX_Z_EMA24: f64 = 0.75;

/// V10.4.0 Tri-Alpha Fractional-Kelly (`~1/8th` Kelly), Isolated Perp Margin, 4-Tier Session-Liquidity, GHM Coin Sharp-Rollover Shield, Pastor-Stambaugh × LMSW × Jones-Kaul-Lipson `24h` Triple-Concordance Tilt, Easley-Lopez de Prado-O'Hara × Nison `72h` `0.68x` + Jones-Kaul-Lipson × Parkinson (1980) × Pre-Settled Basis `70h` `0.50x` Orthogonal Fragility Shields & Shooting-Star Climax Fade Parameters:
/// - Base 1.0x reference (`$10,000` reference block): Sleeve A `$2,400 / $48`, Sleeve B `$1,800 / $33.50`,
///   Sleeve C (`0.45x` of Sleeve B reference = `$810 / $15.08` at `$10k` `1.0x`; `$10,125 / $188.44` at `$50k`).
/// - Scaled by `HL_RISK_SCALE_MULT = 2.50` * `(trading_equity / 10_000.0)` with Moreira & Muir (2017)
///   `0.94` high-water-mark drawdown guard (`* 0.75` throttle when `< 94%` of peak trading equity,
///   with `peak_trading_equity_usd` seeded across restarts from persisted ledger & equity history).
/// - Admati & Pfleiderer (1988) / Wood, McInish & Ord (1985) Slot-Invariant `AP-4TIER` UTC Session-Liquidity
///   Risk Weights on `Sleeve B` (`00:00 UTC` Zarattini breakouts):
///   - `0.50x` (`<= 08:00Z` Asia: `$11,250` Ntl / `$209.38` Risk at `$50k`),
///   - `1.20x` (`(08:00Z, 17:00Z]` London + NY institutional overlap up to London close: `$27,000` Ntl / `$502.50` Risk),
///   - `0.30x` (`(17:00Z, 20:30Z]` Post-London / US-Midday Lull trough — `3/3` horizons negative at full weight: `$6,750` Ntl / `$125.63` Risk),
///   - `0.65x` (`(20:30Z, 23:15Z)` Post-MOC Late-US handoff: `$14,625` Ntl / `$272.19` Risk).
/// - Goulding, Harvey & Mazzoleni (2023, *JPM* — "Momentum Turning Points") Slot-Invariant `COIN-SHARP-ROLLOVER-DAMP`
///   on `Sleeve B`: damps (`* 0.30x`) terminal rolling-over coins whose directional `EMA24/EMA72` spread contracted by
///   `> 42.0 bps` over the prior `10.0 hours` (`40` `15m` bars).
/// - Pastor & Stambaugh (2003, *JPE* — "Liquidity Risk and Expected Stock Returns") × Llorente, Michaely, Saar & Wang
///   (2002, *RFS* — "Dynamic Volume-Return Relation of Individual Stocks", Eq. 6) × Jones, Kaul & Lipson (1994, *RFS* —
///   "Transactions, Volume, and Volatility") Slot-Invariant `PS-LMSW-JKL24-TRIPLE-CONCORDANCE-TILT` on `Sleeve B`
///   (`elif`-disjoint when `acc_10h >= -42.0 bps`):
///   over the same `24` exact `3,600s` (`1-hour`) composite blocks, combines total-volume autocorrelation `ps_gam_24h`,
///   de-meaned abnormal-volume autocorrelation `lmsw_c2_24h` (`1.29x / 1.02x / 0.80x / 0.65x`), and de-meaned abnormal
///   transaction-count (`candleSnapshot["n"]`) autocorrelation `jkl_nc2_24h` (`nc_cut = +0.03`, `kup = 0.28`, `kdn = 0.80`,
///   `dl_jkl = 0.18`; `:00Z` `CLK_DIFF_MAX = 0.0` exact integer-sum invariance across `15m` and `1h`):
///   - `jkl_nc2_24h < +0.03`: `* (1.0 + 0.28 * 0.18) = * 1.0504` when `ps_gam_24h < 0.0` (`1.3550x` `O1`, `1.0714x` `O3`),
///     else `1.00x` of `PS×LMSW` (`0.8000x` `O5`, `0.6500x` `O7` — holding `PS >= 0` unboosted),
///   - `jkl_nc2_24h >= +0.03`: `* (1.0 - 0.80 * 0.18) = * 0.8560` across unexhausted retail transaction rushes
///     (`1.1042x` `O2`, `0.8731x` `O4`, `0.6848x` `O6`, `0.5564x` `O8`).
/// - Easley, Lopez de Prado & O'Hara (2012, *RFS* — "Flow Toxicity and Liquidity in a High-Frequency World") × Nison
///   (1991) Slot-Invariant Zero-Extra-Leverage (`kup == 0.00`) `ELPO12-N91-AOIBPBD72-FRAGILITY-SHIELD` on `Sleeve B`
///   (`acc_10h >= -42.0 bps`): over `H = 72` reverse-chronological `1h` composite blocks (`M = 71` open-free pairs,
///   `:00Z` `CLK_DIFF_MAX = 0.0`, `(P -> 1/P)` unsigned even), regresses own absolute log-CLV toxicity `aoib_u` onto
///   leave-one-out venue pin-bar wick dominance `pbdm`; when `aoib_pbd_beta4_72h > +950.0` (`|corr| <= 0.063` vs
///   `ps_gam_24h`/`lmsw_c2_24h`/`jkl_nc2_24h`), step-damps `w37` by `* (1.0 - 0.32) = * 0.68` (`>= 0.25`, `1e-4` rounded;
///   unanimously verified across `13 / 13` independent simulators including fresh live `/info` `+4.86d` / `21.22d` OOS,
///   `18/18` OOS `ΔPnL >= 0`, `18/18` OOS `ΔMaxDD <= 0`, `18/18` LOCO `> 0`, and `7/7` rolling anchors).
/// - Jones, Kaul & Lipson (1994, *RFS*) × Parkinson (1980, *J. Business* — "The Extreme Value Method for Estimating the
///   Variance of the Rate of Return") × Causal Pre-Settled Perpetual Basis (`fundingHistory` `t_cut = tc - 1 - m * 3600`)
///   Slot-Invariant Zero-Extra-Leverage (`kup == 0.00`) `JKL94-P80-APRM70-FRAGILITY-SHIELD` on `Sleeve B`
///   (`acc_10h >= -42.0 bps`): over `H = 70` `tc`-rolling `1h` composite blocks (`M = 69` open-free pairs, `:00Z`
///   `CLK_DIFF_MAX = 0.0` across `5m`/`15m`/`1h`, `(P -> 1/P, prem -> -prem)` unsigned even), regresses own signed
///   transaction-arrival surge × signed Parkinson log-range jump `dlnt_u[m] * dglrng_u[m]` onto leave-one-out venue
///   pre-settled basis magnitude `|prem_m|`, de-marketed across the universe (`cs_dlnt_dglrng1h_aprm_beta4_70h_exc`);
///   when `> +13.0` (`1.64%` overlap with `ELPO12-N91`, `max |corr| = 0.1529` vs all live `Sleeve B` predictors),
///   step-damps `w39` by `* (1.0 - 0.50) = * 0.50` (`>= 0.25`, `1e-4` rounded; unanimously verified across `13 / 13`
///   simulators + fresh-context live `/info` `+16.08h` blind OOS & `17.17d` `+$313.62 / -64.8bp` DD, `18/18` OOS
///   `ΔPnL >= 0`, `18/18` `DD18`, `18/18` trade & CS LOCO `> 0`, and `7/7` rolling anchors).
/// - Miller (1977) / Nagel (2012) `Sleeve C` (`HL_SLEEVE_C_SHOOTING_STAR`, `SHORT_ONLY`, `1` slot, `total_open < 4`,
///   isolated `HL_C:<COIN>` `3,600s` cooldown): harvests upside parabolic blow-offs (`z_up >= 0.85`, 100% disjoint from
///   `Sleeve B`'s `z_ema24 <= 0.75`) with `4h` rally `>= 4.0 * ATR`, `3.0x` climax volume, `>= 2.2 * ATR` exhaustion range,
///   `CLV_bear >= 0.62`, `>= 35%` upper rejection wick, and `funding_1h >= -0.10 bp/h`.
/// - Posted isolated cash margin = `notional_usd / eff_lev` (`eff_lev <= min(2.50, 0.5 * max_leverage)`),
///   keeping 4-slot concurrent cash margin bounded by `plan_hl_entry` with `0` liquidations (`27.5%–31.6%+` buffer).
pub const HL_REFERENCE_EQUITY_USD: f64 = 10_000.0;
pub const HL_SLEEVE_A_BASE_NOTIONAL_USD: f64 = 2_400.0;
pub const HL_SLEEVE_A_BASE_RISK_USD: f64 = 48.0;
pub const HL_SLEEVE_B_BASE_NOTIONAL_USD: f64 = 1_800.0;
pub const HL_SLEEVE_B_BASE_RISK_USD: f64 = 33.50;
pub const HL_SLEEVE_B_SESSION_WEIGHT_ASIA: f64 = 0.50;
pub const HL_SLEEVE_B_SESSION_WEIGHT_CORE: f64 = 1.20;
pub const HL_SLEEVE_B_SESSION_WEIGHT_POST_LDN_LULL: f64 = 0.30;
pub const HL_SLEEVE_B_SESSION_WEIGHT_LATE_US: f64 = 0.65;
pub const HL_SLEEVE_B_ROLLOVER_LOOKBACK_BARS_15M: usize = 40;
pub const HL_SLEEVE_B_ROLLOVER_CUT_BPS: f64 = 42.0;
pub const HL_SLEEVE_B_ROLLOVER_DAMPING: f64 = 0.30;
pub const HL_SLEEVE_B_PS_GAMMA_HOURS: usize = 24;
pub const HL_SLEEVE_B_PS_GAMMA_TILT_DELTA: f64 = 0.20;
pub const HL_SLEEVE_B_LMSW_C2_TILT_DELTA: f64 = 0.20;
pub const HL_SLEEVE_B_JKL_NC2_CUT: f64 = 0.03;
pub const HL_SLEEVE_B_JKL_NC2_TILT_DELTA: f64 = 0.18;
pub const HL_SLEEVE_B_JKL_NC2_UP_SLOPE: f64 = 0.28;
pub const HL_SLEEVE_B_JKL_NC2_DOWN_SLOPE: f64 = 0.80;
pub const HL_SLEEVE_B_AOIB_PBD_HOURS: usize = 72;
pub const HL_SLEEVE_B_AOIB_PBD_MIN_UNIVERSE: usize = 6;
pub const HL_SLEEVE_B_AOIB_PBD_BETA_CUT: f64 = 950.0;
pub const HL_SLEEVE_B_AOIB_PBD_DAMP_SLOPE: f64 = 0.32;
pub const HL_SLEEVE_B_DLNT_DGLRNG_APRM_HOURS: usize = 70;
pub const HL_SLEEVE_B_DLNT_DGLRNG_APRM_MIN_UNIVERSE: usize = 6;
pub const HL_SLEEVE_B_DLNT_DGLRNG_APRM_MAX_STALE_SEC: i64 = 7_200;
pub const HL_SLEEVE_B_DLNT_DGLRNG_APRM_EXC_CUT: f64 = 13.0;
pub const HL_SLEEVE_B_DLNT_DGLRNG_APRM_DAMP_SLOPE: f64 = 0.50;
pub const HL_SLEEVE_B_V1042_ADD_HOURS: usize = 72;
pub const HL_SLEEVE_B_V1042_ADD_MIN_UNIVERSE: usize = 6;
pub const HL_SLEEVE_B_V1042_ADD_MAX_STALE_SEC: i64 = 7_200;
pub const HL_SLEEVE_B_V1042_ADD_CUT: f64 = 67.81;
pub const HL_SLEEVE_B_V1042_ADD_RAMP_WIDTH: f64 = 22.80;
pub const HL_SLEEVE_B_V1042_ADD_DAMP_SLOPE: f64 = 0.54;
pub const HL_SLEEVE_B_V1050_VWHIP_HOURS: usize = 25;
pub const HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF: f64 = 0.65;
pub const HL_SLEEVE_B_V1050_NOTCH_VZ_MIN: f64 = 0.50;
pub const HL_SLEEVE_B_V1050_NOTCH_SV_LO: f64 = 15.0;
pub const HL_SLEEVE_B_V1050_NOTCH_SV_MID_LO: f64 = 45.0;
pub const HL_SLEEVE_B_V1050_NOTCH_SV_MID_HI: f64 = 55.5;
pub const HL_SLEEVE_B_V1050_EPS_WEIGHT: f64 = 0.0002;
pub const HL_SLEEVE_B_V1050_FAILED_ORB_HOLD_SEC: i64 = 2_700;
pub const HL_SLEEVE_B_V1050_FAILED_ORB_PEAK_FRAC_MAX: f64 = 0.55;
pub const HL_SLEEVE_B_V1050_FAILED_ORB_BASE_TRIM_ATR: f64 = 0.06;
pub const HL_SLEEVE_B_V1050_FAILED_ORB_BASE_MIN_DIST: f64 = 0.0080;
pub const HL_SLEEVE_B_V1050_FAILED_ORB_WHIP_CUT: f64 = 56.5;
pub const HL_SLEEVE_B_V1050_FAILED_ORB_DBUF_ATR: f64 = 0.14;
pub const HL_SLEEVE_B_V1050_FAILED_ORB_K_SL_ATR: f64 = 1.27;
pub const HL_SLEEVE_B_V1050_FAILED_ORB_FLOOR_ATR: f64 = 0.65;
pub const HL_SLEEVE_B_V1060_CUSHION_WC_CUT: f64 = 28.0;
pub const HL_SLEEVE_B_V1060_CUSHION_SV_MID_LO: f64 = 41.5;
pub const HL_SLEEVE_B_V1060_EPS_WEIGHT_LOW: f64 = 0.0002;
pub const HL_SLEEVE_B_V1060_EPS_WEIGHT_HIGH: f64 = 0.0003;
pub const HL_SLEEVE_B_V1060_STAGE0_PEAK_FRAC_MAX: f64 = 0.66;
pub const HL_SLEEVE_B_V1060_STAGE0_BASE_TRIM_ATR: f64 = 0.070;
pub const HL_SLEEVE_B_V1060_STAGE1_HOLD_SEC: i64 = 3_600;
pub const HL_SLEEVE_B_V1060_STAGE1_PEAK_FRAC_MIN: f64 = 0.55;
pub const HL_SLEEVE_B_V1060_STAGE1_WHIP_CUT: f64 = 16.0;
pub const HL_SLEEVE_B_V1060_STAGE1_RAMP_FRAC: f64 = 0.35;
pub const HL_SLEEVE_B_V1060_STAGE1_K_SL_ATR: f64 = 1.34;
pub const HL_SLEEVE_B_V1060_STAGE1_FLOOR_ATR: f64 = 0.35;
pub const HL_SLEEVE_B_V1060_STAGE2_BASE_GIVEBACK: f64 = 0.0160;
pub const HL_SLEEVE_B_V1060_STAGE2_BASE_LOCK_MIN: f64 = 0.0025;
pub const HL_SLEEVE_B_V1060_STAGE2_D_GB: f64 = 0.00150;
pub const HL_SLEEVE_B_V1060_STAGE2_WHIP_CUT: f64 = 30.5;
pub const HL_SLEEVE_B_V1060_STAGE2_RAMP_FRAC: f64 = 0.35;
pub const HL_SLEEVE_B_V1060_STAGE2_LOCK_MIN_COEFF: f64 = 0.65;
pub const HL_SLEEVE_B_V1070_Z4_HOURS: usize = 72;
pub const HL_SLEEVE_B_V1070_WCG_FULL: f64 = 12.0;
pub const HL_SLEEVE_B_V1070_EHI_START: f64 = 17.8;
pub const HL_SLEEVE_B_V1070_EHI_WIDTH: f64 = 4.0;
pub const HL_SLEEVE_B_V1070_EHI_EPS: f64 = 0.00034;
pub const HL_SLEEVE_B_V1070_T302_START: f64 = 30.2;
pub const HL_SLEEVE_B_V1070_T302_WIDTH: f64 = 2.4;
pub const HL_SLEEVE_B_V1070_T302_SLOPE: f64 = 0.018;
pub const HL_SLEEVE_B_V1070_ZEFF_CUT: f64 = 29.5;
pub const HL_SLEEVE_B_V1070_ZEFF_KD: f64 = 0.065;
pub const HL_SLEEVE_B_V1070_FLR_LO: f64 = 0.2600;
pub const HL_SLEEVE_B_V1070_FLR_WIDTH: f64 = 0.0400;
pub const HL_SLEEVE_B_V1070_LOW_Z4_CAP: f64 = 8.0;
pub const HL_SLEEVE_B_V1070_LOW_Z1_CAP: f64 = 1.0;
pub const HL_SLEEVE_B_V1070_W60_WC_LO: f64 = 25.0;
pub const HL_SLEEVE_B_V1070_W60_WC_MID: f64 = 32.0;
pub const HL_SLEEVE_B_V1070_W60_MAX_W: f64 = 0.6000;
pub const HL_SLEEVE_B_V1070_SV56_CUT: f64 = 56.0;
pub const HL_SLEEVE_B_V1070_Z1_W60_EPS: f64 = 0.0004;
pub const HL_SLEEVE_B_V1070_Z8_ALL_EPS: f64 = 0.0001;
pub const HL_SLEEVE_B_V1070_STAGE0_KS_BASE: f64 = 0.056;
pub const HL_SLEEVE_B_V1070_STAGE0_KS_SLOPE: f64 = 0.14;
pub const HL_SLEEVE_B_V1070_STAGE0_Z4_SCALE: f64 = 31.0;
pub const HL_SLEEVE_B_V1080_SACC_WARM_HOURS: usize = 150;
pub const HL_SLEEVE_B_V1080_SACC_FAST_HOURS: usize = 24;
pub const HL_SLEEVE_B_V1080_SACC_SLOW_HOURS: usize = 72;
pub const HL_SLEEVE_B_V1080_SACC_LAG_HOURS: usize = 10;
pub const HL_SLEEVE_B_V1080_SACC_MIN_HOURS: usize = 25;
pub const HL_SLEEVE_B_V1080_SACC_WC_MIN: f64 = 14.0;
pub const HL_SLEEVE_B_V1080_SACC_Z4_MIN: f64 = 2.50;
pub const HL_SLEEVE_B_V1080_SACC_CUT: f64 = 16.5;
pub const HL_SLEEVE_B_V1080_SACC_KD: f64 = 0.035;
pub const HL_SLEEVE_B_V1080_DENT_BOOST: f64 = 0.0020;
pub const HL_SLEEVE_C_V1080_IGN_HOURS: usize = 72;
pub const HL_SLEEVE_C_V1080_IGN_MIN_SAMPLES: usize = 16;
pub const HL_SLEEVE_C_V1080_IGN_SF_COEF: f64 = 0.15;
pub const HL_SLEEVE_C_V1080_IGN_ZCS0_CUT: f64 = 2.95;
pub const HL_SLEEVE_C_V1080_IGN_ZSF_CUT: f64 = 2.60;
pub const HL_SLEEVE_C_V1080_IGN_ZCS0_MIN: f64 = 0.15;
pub const HL_SLEEVE_C_V1080_IGN_SCORE_MIN: f64 = 32.0;
pub const HL_SLEEVE_C_V1080_DAMPED_WEIGHT: f64 = 0.1200;
pub const HL_SLEEVE_B_V1090_ORTH_HOURS: usize = 25;
pub const HL_SLEEVE_B_V1090_PS_MIN: f64 = 0.05;
pub const HL_SLEEVE_B_V1090_Z6_BURST_MAX: f64 = 0.24;
pub const HL_SLEEVE_B_V1090_Z24_ORTH_BETA_SACC: f64 = 0.0075;
pub const HL_SLEEVE_B_V1090_Z24_ORTH_SACC_CLIP: f64 = 80.0;
pub const HL_SLEEVE_B_V1090_Z24_ORTH_MAX: f64 = 0.82;
pub const HL_SLEEVE_B_V1090_SACC_MAX: f64 = 100.0;
pub const HL_SLEEVE_B_V1090_Z24_LOG_CUT: f64 = 0.726;
pub const HL_SLEEVE_B_V1090_Z24_LOG_RAMP_FRAC: f64 = 0.03;
pub const HL_SLEEVE_B_V1090_Z24_LOG_KD: f64 = 0.0018;
pub const HL_SLEEVE_B_V1090_STAGE2_Z4_CUT: f64 = 22.0;
pub const HL_SLEEVE_B_V1090_STAGE2_Z4_RAMP_FRAC: f64 = 0.15;
pub const HL_SLEEVE_B_V1090_STAGE2_Z4_WEIGHT: f64 = 0.50;
pub const HL_SLEEVE_B_V1090_STALL60_HOLD_SEC: i64 = 3_600;
pub const HL_SLEEVE_B_V1090_STALL60_PEAK_FRAC_MAX: f64 = 0.55;
pub const HL_SLEEVE_B_V1090_STALL60_WC_MIN: f64 = 17.0;
pub const HL_SLEEVE_B_V1090_STALL60_Z4_MIN: f64 = 2.0;
pub const HL_SLEEVE_B_V1090_STALL60_ADV_ATR_MIN: f64 = 0.12;
pub const HL_SLEEVE_B_V1090_STALL60_KS_ATR: f64 = 0.026;
pub const HL_SLEEVE_B_V1090_STALL60_Z4_MIN_CLAMP: f64 = 0.20;
pub const HL_SLEEVE_C_V1090_STALL60_PEAK_FRAC_MAX: f64 = 0.50;
pub const HL_SLEEVE_C_V1090_STALL60_WC_MIN: f64 = 10.0;
pub const HL_SLEEVE_C_V1090_STALL60_KS_MULT: f64 = 1.40;
pub const HL_SLEEVE_C_V1090_A1_ZCS0_MIN: f64 = 1.65;
pub const HL_SLEEVE_C_V1090_A1_SMN_MIN: f64 = 0.38;
pub const HL_SLEEVE_C_V1090_A1_SACC_LO: f64 = 30.0;
pub const HL_SLEEVE_C_V1090_A1_SACC_HI: f64 = 200.0;
pub const HL_SLEEVE_C_V1090_A2_ZCS0_MAX: f64 = -0.92;
pub const HL_SLEEVE_C_V1090_A2_WC_MIN: f64 = 25.0;
pub const HL_SLEEVE_C_V1090_A2_SCORE_MAX: f64 = 9.0;
pub const HL_SLEEVE_C_V1090_A2_SACC_MIN: f64 = 165.0;
pub const HL_SLEEVE_B_V1010_Z24_LOG_CUT: f64 = 0.727;
pub const HL_SLEEVE_B_V1010_Z24_LOG_RAMP_FRAC: f64 = 0.03;
pub const HL_SLEEVE_B_V1010_Z24_LOG_SHAVE: f64 = 0.0003;
pub const HL_SLEEVE_B_V1010_WS_HOURS: usize = 25;
pub const HL_SLEEVE_B_V1010_WS_MIN_HOURS: usize = 7;
pub const HL_SLEEVE_B_V1010_WS_PRIOR: f64 = 0.24;
pub const HL_SLEEVE_B_V1010_WS6_ORTH_MIN: f64 = 0.090;
pub const HL_SLEEVE_B_V1010_WS_ADJ_CUT: f64 = 0.352;
pub const HL_SLEEVE_B_V1010_WS_ADJ_RAMP_FRAC: f64 = 0.08;
pub const HL_SLEEVE_B_V1010_WS_ADJ_KD: f64 = 0.040;
pub const HL_SLEEVE_B_V1010_STALL_HOLD_SEC_90M: i64 = 5_400;
pub const HL_SLEEVE_B_V1010_STALL_HOLD_SEC_120M: i64 = 7_200;
pub const HL_SLEEVE_B_V1010_STALL_HOLD_SEC_150M: i64 = 9_000;
pub const HL_SLEEVE_B_V1010_STALL_ADV_LOG_MIN: f64 = 0.25;
pub const HL_SLEEVE_B_V1010_STALL_ADV_LOG_WIDTH: f64 = 0.0625;
pub const HL_SLEEVE_B_V1010_STALL_FORB_WC_MIN: f64 = 22.0;
pub const HL_SLEEVE_B_V1010_STALL_KS_ATR: f64 = 0.056;
pub const HL_SLEEVE_B_V1010_STAGE1_RT_HOLD_SEC: i64 = 7_200;
pub const HL_SLEEVE_B_V1010_STAGE1_RT_SACC_MIN: f64 = 48.0;
pub const HL_SLEEVE_B_V1010_STAGE1_RT_Z4_CUT: f64 = 2.90;
pub const HL_SLEEVE_B_V1010_STAGE1_RT_Z4_RAMP_FRAC: f64 = 0.04;
pub const HL_SLEEVE_B_V1010_STAGE1_RT_RETAIN_MAX: f64 = 0.15;
pub const HL_SLEEVE_B_V1010_STAGE1_RT_KD: f64 = 0.80;
pub const HL_SLEEVE_B_V1010_STAGE2_Z24O_CUT: f64 = 0.32;
pub const HL_SLEEVE_B_V1010_STAGE2_Z24O_RAMP_FRAC: f64 = 0.15;
pub const HL_SLEEVE_B_V1010_STAGE2_Z24O_D_ADD: f64 = 0.00034;
pub const HL_SLEEVE_B_V1010_STAGE2_MIN_GIVEBACK: f64 = 0.0050;
pub const HL_SLEEVE_B_V1011_VR6_MIN_HOURS: usize = 13;
pub const HL_SLEEVE_B_V1011_VR6_ORTH_BETA_Z6: f64 = 0.15;
pub const HL_SLEEVE_B_V1011_VR6_ORTH_CUT: f64 = 0.96;
pub const HL_SLEEVE_B_V1011_VR6_ORTH_RAMP_FRAC: f64 = 0.15;
pub const HL_SLEEVE_B_V1011_VR6_ORTH_SHAVE: f64 = 0.0001;
pub const HL_SLEEVE_B_V1011_CLV_ORTH3_BETA_WS: f64 = 0.90;
pub const HL_SLEEVE_B_V1011_CLV_ORTH3_BETA_Z24O: f64 = 0.12;
pub const HL_SLEEVE_B_V1011_CLV_ORTH3_BETA_SACC: f64 = 0.0008;
pub const HL_SLEEVE_B_V1011_CLV_ORTH3_SACC_CLIP: f64 = 120.0;
pub const HL_SLEEVE_B_V1011_STAGE0_FORB_ADV_CUT: f64 = 0.20;
pub const HL_SLEEVE_B_V1011_STAGE0_FORB_ADV_RAMP_FRAC: f64 = 0.25;
pub const HL_SLEEVE_B_V1011_STAGE0_FORB_KS_ATR: f64 = 0.039;
pub const HL_SLEEVE_B_V1011_STAGE0_FORB_W_2700: f64 = 0.36;
pub const HL_SLEEVE_B_V1011_STAGE0_FORB_W_5400: f64 = 0.64;
pub const HL_SLEEVE_B_V1011_STAGE2_CO3_CUT: f64 = 0.05;
pub const HL_SLEEVE_B_V1011_STAGE2_CO3_RAMP_FRAC: f64 = 0.15;
pub const HL_SLEEVE_B_V1011_STAGE2_CO3_D_ADD: f64 = 0.00035;
pub const HL_SLEEVE_C_V1011_STAGE2_SACC_CUT: f64 = 125.0;
pub const HL_SLEEVE_C_V1011_STAGE2_SACC_RAMP_FRAC: f64 = 0.15;
pub const HL_SLEEVE_C_V1011_STAGE2_D_SC: f64 = 0.0016;
pub const HL_SLEEVE_C_V1011_STAGE2_MIN_GIVEBACK: f64 = 0.0035;
pub const HL_SLEEVE_B_V1011_STAGE1_CO3_RETAIN_MAX: f64 = 0.25;
pub const HL_SLEEVE_B_V1011_STAGE1_CO3_CUT: f64 = 0.080;
pub const HL_SLEEVE_B_V1011_STAGE1_CO3_RAMP_FRAC: f64 = 0.15;
pub const HL_SLEEVE_B_V1011_STAGE1_CO3_KD: f64 = 0.70;
pub const HL_SLEEVE_B_V1012_O1_HOURS: usize = 73;
pub const HL_SLEEVE_B_V1012_VR18_MU: f64 = 1.18;
pub const HL_SLEEVE_B_V1012_VR18_BETA_VR6: f64 = 0.03;
pub const HL_SLEEVE_B_V1012_SV72_MU: f64 = 0.50;
pub const HL_SLEEVE_B_V1012_SV72_BETA_CO3: f64 = 0.30;
pub const HL_SLEEVE_B_V1012_Z4_CUSH_CUT: f64 = 31.0;
pub const HL_SLEEVE_B_V1012_Z4_CUSH_RAMP_FRAC: f64 = 0.15;
pub const HL_SLEEVE_B_V1012_Z4_CUSH_SHAVE: f64 = 0.00025;
pub const HL_SLEEVE_B_V1012_RO_STAGE0_HOLD_SEC: i64 = 2_700;
pub const HL_SLEEVE_B_V1012_RO_STAGE0_PEAK_FRAC_MAX: f64 = 0.66;
pub const HL_SLEEVE_B_V1012_RO_STAGE0_ADV_CUT: f64 = 0.125;
pub const HL_SLEEVE_B_V1012_RO_STAGE0_ADV_RAMP_FRAC: f64 = 0.25;
pub const HL_SLEEVE_B_V1012_RO_STAGE0_K_ATR: f64 = 0.0150;
pub const HL_SLEEVE_B_V1012_RO_STAGE0_MAX_TRIM: f64 = 0.0128;
pub const HL_SLEEVE_B_V1012_RO_STAGE0_MIN_DIST: f64 = 0.0042;
pub const HL_SLEEVE_B_V1012_RO_STAGE2_SACC_CUT: f64 = 55.0;
pub const HL_SLEEVE_B_V1012_RO_STAGE2_SACC_RAMP_FRAC: f64 = 0.25;
pub const HL_SLEEVE_B_V1012_RO_STAGE2_D_ADD: f64 = 0.0012;
pub const HL_SLEEVE_C_V1012_STALL_HOLD_SEC_45M: i64 = 2_700;
pub const HL_SLEEVE_C_V1012_STALL_VSC_CUT: f64 = 0.85;
pub const HL_SLEEVE_C_V1012_STALL_VSC_RAMP_FRAC: f64 = 0.15;
pub const HL_SLEEVE_C_V1012_STALL_KS_ATR: f64 = 0.55;
pub const HL_SLEEVE_C_V1012_STALL_W_2700: f64 = 0.25;
pub const HL_SLEEVE_C_V1012_STALL_W_3600: f64 = 0.35;
pub const HL_SLEEVE_C_V1012_STALL_W_7200: f64 = 0.40;
pub const HL_SLEEVE_B_V1012_STAGE2_VR18_CUT: f64 = 0.24;
pub const HL_SLEEVE_B_V1012_STAGE2_VR18_RAMP_FRAC: f64 = 0.20;
pub const HL_SLEEVE_B_V1012_STAGE2_VR18_D_ADD: f64 = 0.00035;
pub const HL_SLEEVE_B_V1012_STAGE2_SV72_CUT: f64 = 0.080;
pub const HL_SLEEVE_B_V1012_STAGE2_SV72_RAMP_FRAC: f64 = 0.20;
pub const HL_SLEEVE_B_V1012_STAGE2_SV72_D_ADD: f64 = 0.00040;
pub const HL_SLEEVE_B_V1013_SHAVE_HOLD_SEC: i64 = 2_700;
pub const HL_SLEEVE_A_V1013_SHAVE_MIN_DIST: f64 = 0.0065;
pub const HL_SLEEVE_BC_V1013_SHAVE_MIN_DIST: f64 = 0.0080;
pub const HL_SLEEVE_A_V1013_STAGE2_MIN_GIVEBACK: f64 = 0.0035;
pub const HL_V1013_RAMP_FRAC: f64 = 0.15;
pub const HL_V1013_L1_C18N_CUT: f64 = 0.28;
pub const HL_V1013_L1_C18N_K: f64 = 0.00080;
pub const HL_V1013_L1_C18N_A2: f64 = 0.0375;
pub const HL_V1013_L2_FB1C_CUT: f64 = 0.72;
pub const HL_V1013_L2_FB1C_K: f64 = 0.00040;
pub const HL_V1013_L3_KF48P_CUT: f64 = 0.42;
pub const HL_V1013_L3_KF48P_K: f64 = 0.00030;
pub const HL_V1013_L4_FDISP_CUT: f64 = 0.32;
pub const HL_V1013_L4_FDISP_K: f64 = 0.00050;
pub const HL_V1013_L4_FDISP_A2: f64 = 0.025;
pub const HL_V1013_L5_BRCP_CUT: f64 = 0.125;
pub const HL_V1013_L5_BRCP_K: f64 = 0.00040;
pub const HL_SLEEVE_B_V1014_SHAVE_HOLD_SEC_1800: i64 = 1_800;
pub const HL_V1014_RAMP_FRAC: f64 = 0.15;
pub const HL_V1014_L6_FP_RET_DIV_CUT: f64 = 0.378;
pub const HL_V1014_L6_FP_RET_DIV_K: f64 = 0.00030;
pub const HL_V1014_L6_FP_RET_DIV_D2: f64 = 0.000004;
pub const HL_V1014_L7_PART18_CUT: f64 = 0.725;
pub const HL_V1014_L7_PART18_K: f64 = 0.00028;
pub const HL_V1014_L8_F_FLIP72_CUT: f64 = 0.527;
pub const HL_V1014_L8_F_FLIP72_K: f64 = 0.00035;
pub const HL_V1014_L8_F_FLIP72_D2: f64 = 0.000012;
pub const HL_V1014_L9_VOV72_CUT: f64 = 0.267;
pub const HL_V1014_L9_VOV72_K: f64 = 0.00300;
pub const HL_SLEEVE_B_V1015_SHAVE_HOLD_SEC_900: i64 = 900;
pub const HL_SLEEVE_B_V1015_SHAVE_HOLD_SEC_3600: i64 = 3_600;
pub const HL_V1015_L10_CLV_ACC_CUT: f64 = 0.68;
pub const HL_V1015_L10_CLV_ACC_KW: f64 = 0.50;
pub const HL_V1015_L10_CLV_ACC_RF: f64 = 0.01;
pub const HL_V1015_L10_CLV_ACC_FLR: f64 = 0.12;
pub const HL_V1015_L11_N_TAIL18_CUT: f64 = 0.8085;
pub const HL_V1015_L11_N_TAIL18_K: f64 = 0.00120;
pub const HL_V1015_L11_N_TAIL18_D2: f64 = 0.000035;
pub const HL_V1015_L11_N_TAIL18_RF: f64 = 0.15;
pub const HL_V1015_L12_R_AC1_CUT: f64 = 0.365;
pub const HL_V1015_L12_R_AC1_K: f64 = 0.00012;
pub const HL_V1015_L12_R_AC1_RF: f64 = 0.15;
pub const HL_V1015_L13_N_NT_AC1_CUT: f64 = 0.3427;
pub const HL_V1015_L13_N_NT_AC1_K: f64 = 0.00005;
pub const HL_V1015_L13_N_NT_AC1_RF: f64 = 0.15;
pub const HL_V1015_L14_N_P_IMP12_CUT: f64 = 1.0145;
pub const HL_V1015_L14_N_P_IMP12_D2: f64 = 0.0000088;
pub const HL_V1015_L14_N_P_IMP12_RF: f64 = 0.0001;
pub const HL_CANARY_MIN_CAPITAL_USD: f64 = 100.0;
pub const HL_CANARY_MIN_NOTIONAL_USD: f64 = 11.0;
pub const HL_CANARY_MIN_MARGIN_USD: f64 = 4.50;
pub const HL_SLEEVE_C_RISK_WEIGHT: f64 = 0.45;
pub const HL_SLEEVE_C_MIN_Z_UP: f64 = 0.85;
pub const HL_SLEEVE_C_MIN_RALLY_ATR: f64 = 4.0;
pub const HL_SLEEVE_C_MIN_CLIMAX_VOL_RATIO: f64 = 3.0;
pub const HL_SLEEVE_C_MIN_RANGE_ATR: f64 = 2.2;
pub const HL_SLEEVE_C_MIN_BEAR_CLV: f64 = 0.62;
pub const HL_SLEEVE_C_MIN_UPPER_WICK: f64 = 0.35;
pub const HL_SLEEVE_C_MIN_FUNDING_1H: f64 = -0.000_010;
pub const HL_SLEEVE_C_REBOUND_TP_FRAC: f64 = 0.50;
pub const HL_SLEEVE_C_MAX_HOLD_SECONDS: f64 = 28_800.0;
pub const HL_MAX_TOTAL_PERP_SLOTS: usize = 4;
pub const HL_RISK_SCALE_MULT: f64 = 2.50;
pub const HL_ISO_MARGIN_DIVISOR: f64 = 2.50;
pub const HL_SLEEVE_A_ADAPTIVE_L2_CAP_BPS: f64 = 7.0;
pub const HL_SLEEVE_B_ADAPTIVE_L2_CAP_BPS: f64 = 5.0;
pub const HL_DD_GUARD_THRESHOLD: f64 = 0.94;
pub const HL_DD_GUARD_DAMPING: f64 = 0.75;
pub const HL_DD_GUARD_COLLAR_WIDTH: f64 = 0.0030;

/// Return the Admati–Pfleiderer (1988) / Wood–McInish–Ord (1985) slot-invariant `AP-4TIER` UTC
/// session-liquidity risk multiplier for `Sleeve B`, keyed by
/// `min_of_day = ((bar_close_sec.rem_euclid(86_400)) / 60) as u32`.
#[inline]
pub fn sleeve_b_session_weight(min_of_day: u32) -> f64 {
    if min_of_day <= 480 {
        HL_SLEEVE_B_SESSION_WEIGHT_ASIA
    } else if min_of_day <= 1_020 {
        HL_SLEEVE_B_SESSION_WEIGHT_CORE
    } else if min_of_day <= 1_230 {
        HL_SLEEVE_B_SESSION_WEIGHT_POST_LDN_LULL
    } else {
        HL_SLEEVE_B_SESSION_WEIGHT_LATE_US
    }
}

/// Return the Pastor–Stambaugh (2003) × Llorente–Michaely–Saar–Wang (2002, Eq. 6) zero-threshold
/// `24h` concordance risk multiplier (`1.29x` `Q1` double-confirmed coil, `1.02x` `Q2` quiet-only
/// bounce, `0.80x` `Q3` mixed, `0.65x` `Q4` double-confirmed chaser).
#[inline]
pub fn sleeve_b_ps_lmsw_weight(ps_gam_24h: f64, lmsw_c2_24h: f64) -> f64 {
    let dl = HL_SLEEVE_B_LMSW_C2_TILT_DELTA;
    let raw = if ps_gam_24h < 0.0 {
        if lmsw_c2_24h < 0.0 {
            1.0 + HL_SLEEVE_B_PS_GAMMA_TILT_DELTA + 0.45 * dl
        } else {
            (1.0 + HL_SLEEVE_B_PS_GAMMA_TILT_DELTA - 0.90 * dl).max(0.25)
        }
    } else if lmsw_c2_24h < 0.0 {
        1.0 - HL_SLEEVE_B_PS_GAMMA_TILT_DELTA
    } else {
        (1.0 - HL_SLEEVE_B_PS_GAMMA_TILT_DELTA - 0.75 * dl).max(0.25)
    };
    (raw * 10_000.0).round() / 10_000.0
}

/// Return the V10.3.7 Pastor–Stambaugh (2003) × Llorente–Michaely–Saar–Wang (2002, Eq. 6) ×
/// Jones–Kaul–Lipson (1994) `24h` triple-concordance risk multiplier (`jkl_nc2_24h == None`
/// falls back cleanly to `sleeve_b_ps_lmsw_weight` when synthetic test fixtures omit `num_trades`).
#[inline]
pub fn sleeve_b_ps_lmsw_jkl_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
) -> f64 {
    let base_rw = sleeve_b_ps_lmsw_weight(ps_gam_24h, lmsw_c2_24h);
    let Some(nc2) = jkl_nc2_24h else {
        return base_rw;
    };
    let dl_jk = HL_SLEEVE_B_JKL_NC2_TILT_DELTA;
    if dl_jk == 0.0 {
        return base_rw;
    }
    let raw = if nc2 < HL_SLEEVE_B_JKL_NC2_CUT {
        if ps_gam_24h < 0.0 {
            base_rw * (1.0 + HL_SLEEVE_B_JKL_NC2_UP_SLOPE * dl_jk)
        } else {
            base_rw
        }
    } else {
        (base_rw * (1.0 - HL_SLEEVE_B_JKL_NC2_DOWN_SLOPE * dl_jk)).max(0.25)
    };
    (raw * 10_000.0).round() / 10_000.0
}

/// Return the V10.3.9 `Sleeve B` combined `PS × LMSW × JKL` `24h` triple-concordance tilt and
/// Easley–Lopez de Prado–O'Hara (2012, *RFS*) × Nison (1991) `72h` Unsigned Own-Absolute-Log-CLV-
/// Toxicity-to-Venue-Pin-Bar-Dominance Fragility Shield (`kup == 0.00` zero extra leverage:
/// `aoib_pbd_beta4_72h == None` or `<= +950.0` returns `sleeve_b_ps_lmsw_jkl_weight` unchanged;
/// `> +950.0` step-damps `w37` by `* (1.0 - 0.32) = * 0.68`, floored at `0.25`, rounded to `1e-4`).
#[inline]
pub fn sleeve_b_ps_lmsw_jkl_elpo_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
    aoib_pbd_beta4_72h: Option<f64>,
) -> f64 {
    let w37 = sleeve_b_ps_lmsw_jkl_weight(ps_gam_24h, lmsw_c2_24h, jkl_nc2_24h);
    let Some(beta4) = aoib_pbd_beta4_72h else {
        return w37;
    };
    if !beta4.is_finite()
        || HL_SLEEVE_B_AOIB_PBD_DAMP_SLOPE <= 0.0
        || beta4 <= HL_SLEEVE_B_AOIB_PBD_BETA_CUT
    {
        return w37;
    }
    let raw = (w37 * (1.0 - HL_SLEEVE_B_AOIB_PBD_DAMP_SLOPE)).max(0.25);
    (raw * 10_000.0).round() / 10_000.0
}

/// Return the V10.4.0 `Sleeve B` combined `PS × LMSW × JKL` `24h` triple-concordance tilt,
/// `ELPO12 × N91` `72h` `0.68x` toxicity-to-pin-bar shield, and Jones–Kaul–Lipson (1994) ×
/// Parkinson (1980) × Pre-Settled Basis `70h` `0.50x` Fragility Shield (`kup == 0.00` zero extra
/// leverage: `dlnt_dglrng1h_aprm_exc_70h == None` or `<= +13.0` returns `w39` unchanged;
/// `> +13.0` step-damps `w39` by `* (1.0 - 0.50) = * 0.50`, floored at `0.25`, rounded to `1e-4`).
#[inline]
pub fn sleeve_b_ps_lmsw_jkl_elpo_jpa_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
    aoib_pbd_beta4_72h: Option<f64>,
    dlnt_dglrng1h_aprm_exc_70h: Option<f64>,
) -> f64 {
    let w39 =
        sleeve_b_ps_lmsw_jkl_elpo_weight(ps_gam_24h, lmsw_c2_24h, jkl_nc2_24h, aoib_pbd_beta4_72h);
    let Some(jpa_exc) = dlnt_dglrng1h_aprm_exc_70h else {
        return w39;
    };
    if !jpa_exc.is_finite()
        || HL_SLEEVE_B_DLNT_DGLRNG_APRM_DAMP_SLOPE <= 0.0
        || jpa_exc <= HL_SLEEVE_B_DLNT_DGLRNG_APRM_EXC_CUT
    {
        return w39;
    }
    let raw = (w39 * (1.0 - HL_SLEEVE_B_DLNT_DGLRNG_APRM_DAMP_SLOPE)).max(0.25);
    (raw * 10_000.0).round() / 10_000.0
}

/// Return the V10.4.2 `Sleeve B` combined `PS × LMSW × JKL` `24h` triple-concordance tilt,
/// `ELPO12 × N91` `72h` `0.68x` shield, `JKL94 × P80 × APRM` `70h` `0.50x` shield, and
/// `S_V1042_ADD = sq72(xs_86_ms7*(1 + 0.62*d6)) + 30.0*max(0, vw_e15_ms7 - 7.80)` `72h`
/// multiscale (`ms7 = [59,61,63,65,67,69,71]`) linear-ramp shield (`kup == 0.00`, `cut = 67.81`,
/// `W = 22.80`, `kd = -0.54`, floored at `0.25`, rounded to `1e-4`).
#[inline]
pub fn sleeve_b_ps_lmsw_jkl_elpo_jpa_v1042_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
    aoib_pbd_beta4_72h: Option<f64>,
    dlnt_dglrng1h_aprm_exc_70h: Option<f64>,
    v1042_s_add_72h: Option<f64>,
) -> f64 {
    let w40 = sleeve_b_ps_lmsw_jkl_elpo_jpa_weight(
        ps_gam_24h,
        lmsw_c2_24h,
        jkl_nc2_24h,
        aoib_pbd_beta4_72h,
        dlnt_dglrng1h_aprm_exc_70h,
    );
    let Some(s_add) = v1042_s_add_72h else {
        return w40;
    };
    if !s_add.is_finite()
        || HL_SLEEVE_B_V1042_ADD_DAMP_SLOPE <= 0.0
        || HL_SLEEVE_B_V1042_ADD_RAMP_WIDTH <= 0.0
        || s_add <= HL_SLEEVE_B_V1042_ADD_CUT
    {
        return w40;
    }
    let u_ramp =
        ((s_add - HL_SLEEVE_B_V1042_ADD_CUT) / HL_SLEEVE_B_V1042_ADD_RAMP_WIDTH).clamp(0.0, 1.0);
    let raw = (w40 * (1.0 - HL_SLEEVE_B_V1042_ADD_DAMP_SLOPE * u_ramp)).max(0.25);
    ((raw + 1e-12) * 10_000.0).round() / 10_000.0
}

/// Return the V10.5.0 `Sleeve B` combined `V10.4.2` weight and `24h` Multiplicative V-Reversal
/// (`V_WHIP_Z12`) + `[45.0, 55.5)` Monotonic-Trend Notch `2`-ULP (`-0.0002`) risk cushion
/// (`kup == 0.00` zero extra leverage: active only when `v1042_s_add_72h` is finite and
/// `(v_whip_z12 > 0.50) || (15.0 <= sv_72 < 45.0) || (sv_72 >= 55.5)`, floored at `0.25`, `1e-4` rounded).
#[inline]
pub fn sleeve_b_ps_lmsw_jkl_elpo_jpa_v1050_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
    aoib_pbd_beta4_72h: Option<f64>,
    dlnt_dglrng1h_aprm_exc_70h: Option<f64>,
    v1042_s_add_72h: Option<f64>,
    v1050_v_whip_z12_24h: Option<f64>,
) -> f64 {
    let w42 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1042_weight(
        ps_gam_24h,
        lmsw_c2_24h,
        jkl_nc2_24h,
        aoib_pbd_beta4_72h,
        dlnt_dglrng1h_aprm_exc_70h,
        v1042_s_add_72h,
    );
    let Some(sv72) = v1042_s_add_72h else {
        return w42;
    };
    if !sv72.is_finite() || HL_SLEEVE_B_V1050_EPS_WEIGHT <= 0.0 {
        return w42;
    }
    let vz12 = v1050_v_whip_z12_24h
        .filter(|v| v.is_finite())
        .unwrap_or(0.0);
    let notch_ok = vz12 > HL_SLEEVE_B_V1050_NOTCH_VZ_MIN
        || (HL_SLEEVE_B_V1050_NOTCH_SV_LO..HL_SLEEVE_B_V1050_NOTCH_SV_MID_LO).contains(&sv72)
        || sv72 >= HL_SLEEVE_B_V1050_NOTCH_SV_MID_HI;
    if !notch_ok {
        return w42;
    }
    let raw = (w42 - HL_SLEEVE_B_V1050_EPS_WEIGHT).max(0.25);
    ((raw + 1e-12) * 10_000.0).round() / 10_000.0
}

/// Return the V10.6.0 `Sleeve B` combined `V10.4.2` weight and Strict `w <= w_v1050` Two-Tier
/// `[45.0, 55.5)` Pure Monotonic-Trend Notch risk cushion (`kup == 0.00` zero extra leverage):
/// - If `vz12 <= 0.50` and `45.0 <= sv72 < 55.5`: untouched `w42` (`== w_v1050`).
/// - Else if `(vz12 > 0.50 && wc72 >= 28.0) || (28.0 <= sv72 < 41.5) || (sv72 >= 55.5)`:
///   `3`-ULP (`-0.0003`) cushion `max(0.25, w42 - 0.0003)` (`1e-4` rounded).
/// - Else (`[0.0, 28.0)` or `[41.5, 45.0)` with `vz12 <= 0.50`, or `vz12 > 0.50 && wc72 < 28.0`):
///   `2`-ULP (`-0.0002`) cushion `max(0.25, w42 - 0.0002)` (`1e-4` rounded; `== w_v1050` on `[41.5, 45.0)`).
#[inline]
pub fn sleeve_b_ps_lmsw_jkl_elpo_jpa_v1060_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
    aoib_pbd_beta4_72h: Option<f64>,
    dlnt_dglrng1h_aprm_exc_70h: Option<f64>,
    v1042_s_add_72h: Option<f64>,
    v1050_v_whip_z12_24h: Option<f64>,
) -> f64 {
    let w42 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1042_weight(
        ps_gam_24h,
        lmsw_c2_24h,
        jkl_nc2_24h,
        aoib_pbd_beta4_72h,
        dlnt_dglrng1h_aprm_exc_70h,
        v1042_s_add_72h,
    );
    let Some(sv72) = v1042_s_add_72h else {
        return w42;
    };
    if !sv72.is_finite() {
        return w42;
    }
    let vz12 = v1050_v_whip_z12_24h
        .filter(|v| v.is_finite())
        .unwrap_or(0.0);
    if vz12 <= HL_SLEEVE_B_V1050_NOTCH_VZ_MIN
        && (HL_SLEEVE_B_V1050_NOTCH_SV_MID_LO..HL_SLEEVE_B_V1050_NOTCH_SV_MID_HI).contains(&sv72)
    {
        return w42;
    }
    let wc72 = sv72 + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF * vz12;
    let eps = if (vz12 > HL_SLEEVE_B_V1050_NOTCH_VZ_MIN && wc72 >= HL_SLEEVE_B_V1060_CUSHION_WC_CUT)
        || (HL_SLEEVE_B_V1060_CUSHION_WC_CUT..HL_SLEEVE_B_V1060_CUSHION_SV_MID_LO).contains(&sv72)
        || sv72 >= HL_SLEEVE_B_V1050_NOTCH_SV_MID_HI
    {
        HL_SLEEVE_B_V1060_EPS_WEIGHT_HIGH
    } else {
        HL_SLEEVE_B_V1060_EPS_WEIGHT_LOW
    };
    let raw = (w42 - eps).max(0.25);
    ((raw + 1e-12) * 10_000.0).round() / 10_000.0
}

/// Return the V10.7.0 `Sleeve B` combined `V10.6.0` weight and Strict `w <= w_v1060`
/// `PLAT_KS56_WCG12_FLR_T302_Z1_W60_4BP_Z8_ALL_1BP` (`STEP(cut = 29.5, kd = 0.065)`) Orthogonal
/// Split-Clock `72h` Multi-Scale Structural Resistance / Exhaustion (`z4_72h`) Shield (`kup == 0.00`):
/// - Clean-trend separation (`Law #145, #146`): `z_eff = z4 * min(1.0, wc72 / 12.0)` gates
///   `t302 = 0.018 * clamp((z_eff - 30.2) / 2.4, 0, 1)` and `d_ent = 0.065` (`z_eff > 29.5`),
///   while raw `z4` drives `e_hi = 0.00034 * clamp((z4 - 17.8) / 4.0, 0, 1)`, protected near the
///   `0.25x` floor by `g_flr = clamp((w60 - 0.2600) / 0.0400, 0, 1)`.
/// - Low-`z4` whipsaw cushion (`z4 < 8.0`): `-0.0004` on `z4 < 1.0 && W60`, `-0.0001` on
///   `W60 || sv72 >= 56.0`, where `W60 := (25.0 <= wc72 < 32.0) || (wc72 >= 32.0 && w60 <= 0.6000)`.
#[inline]
#[allow(clippy::too_many_arguments)]
pub fn sleeve_b_ps_lmsw_jkl_elpo_jpa_v1070_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
    aoib_pbd_beta4_72h: Option<f64>,
    dlnt_dglrng1h_aprm_exc_70h: Option<f64>,
    v1042_s_add_72h: Option<f64>,
    v1050_v_whip_z12_24h: Option<f64>,
    v1070_z4_72h: Option<f64>,
) -> f64 {
    let w60 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1060_weight(
        ps_gam_24h,
        lmsw_c2_24h,
        jkl_nc2_24h,
        aoib_pbd_beta4_72h,
        dlnt_dglrng1h_aprm_exc_70h,
        v1042_s_add_72h,
        v1050_v_whip_z12_24h,
    );
    let (Some(sv72), Some(z4)) = (
        v1042_s_add_72h.filter(|v| v.is_finite()),
        v1070_z4_72h.filter(|v| v.is_finite()),
    ) else {
        return w60;
    };
    let vz12 = v1050_v_whip_z12_24h
        .filter(|v| v.is_finite())
        .unwrap_or(0.0);
    let wc72 = (sv72 + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF * vz12).max(0.0);
    let z_eff = z4 * (wc72 / HL_SLEEVE_B_V1070_WCG_FULL).clamp(0.0, 1.0);
    let e_hi = ((z4 - HL_SLEEVE_B_V1070_EHI_START) / HL_SLEEVE_B_V1070_EHI_WIDTH).clamp(0.0, 1.0);
    let t302 = HL_SLEEVE_B_V1070_T302_SLOPE
        * ((z_eff - HL_SLEEVE_B_V1070_T302_START) / HL_SLEEVE_B_V1070_T302_WIDTH).clamp(0.0, 1.0);
    let eps_z = HL_SLEEVE_B_V1070_EHI_EPS * e_hi + t302;
    let d_ent = if z_eff > HL_SLEEVE_B_V1070_ZEFF_CUT {
        HL_SLEEVE_B_V1070_ZEFF_KD
    } else {
        0.0
    };
    let g_flr = ((w60 - HL_SLEEVE_B_V1070_FLR_LO) / HL_SLEEVE_B_V1070_FLR_WIDTH).clamp(0.0, 1.0);
    let raw1 = (w60 * (1.0 - g_flr * (eps_z + d_ent))).max(0.25);
    let mut rw = ((raw1 + 1e-12) * 10_000.0).round() / 10_000.0;
    if z4 < HL_SLEEVE_B_V1070_LOW_Z4_CAP {
        let in_w60 = (HL_SLEEVE_B_V1070_W60_WC_LO..HL_SLEEVE_B_V1070_W60_WC_MID).contains(&wc72)
            || (wc72 >= HL_SLEEVE_B_V1070_W60_WC_MID && w60 <= HL_SLEEVE_B_V1070_W60_MAX_W);
        let in_sv56 = sv72 >= HL_SLEEVE_B_V1070_SV56_CUT;
        let low_eps = if z4 < HL_SLEEVE_B_V1070_LOW_Z1_CAP && in_w60 {
            HL_SLEEVE_B_V1070_Z1_W60_EPS
        } else if in_w60 || in_sv56 {
            HL_SLEEVE_B_V1070_Z8_ALL_EPS
        } else {
            0.0
        };
        if low_eps > 0.0 {
            rw = (((rw - low_eps).max(0.25) + 1e-12) * 10_000.0).round() / 10_000.0;
        }
    }
    rw
}

/// Return the V10.8.0 `Sleeve B` combined `V10.7.0` weight and Strict `w <= w_v1070`
/// `U_DECEL_GRAND_1HIT` (`STEP(cut = 16.5, kd = 0.035)`, `dm = 0.0020`) `150h` Zero-Splice
/// Log-EMA Curvature Deceleration Shield (`kup == 0.00`):
/// - Single-step `0.25x`-floor-protected additive damping (`Laws #151, #152, #156, #157`):
///   `acc_d = 0.035` when `wc72 >= 14.0 && z4 >= 2.50 && -s_acc > 16.5`, combined with
///   `d_ent = 0.065 + 0.0020 = 0.067` (`z_eff > 29.5`) inside `w60 * (1 - g_flr * (eps_z + d_ent + acc_d))`.
/// - Surgical `kup == 0.00` ULP cushions (`160/160` `5/5`-convention `DG3` + `25/25 H5` + `270/270` Tri-LOCO):
///   `CLIMAX_ACC` / `U_DECEL` (`s_acc < 0`) / `ENA_5M_1HIT` (`-3bp`), `SV56` / `Z30_8` (`-1bp`),
///   `SOL_O6` (`-2bp`), and `LOW_WC_SUI_AAVE` (`-4bp`).
#[inline]
#[allow(clippy::too_many_arguments)]
pub fn sleeve_b_ps_lmsw_jkl_elpo_jpa_v1080_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
    aoib_pbd_beta4_72h: Option<f64>,
    dlnt_dglrng1h_aprm_exc_70h: Option<f64>,
    v1042_s_add_72h: Option<f64>,
    v1050_v_whip_z12_24h: Option<f64>,
    v1070_z4_72h: Option<f64>,
    v1080_s_acc_72h: Option<f64>,
) -> f64 {
    let w60 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1060_weight(
        ps_gam_24h,
        lmsw_c2_24h,
        jkl_nc2_24h,
        aoib_pbd_beta4_72h,
        dlnt_dglrng1h_aprm_exc_70h,
        v1042_s_add_72h,
        v1050_v_whip_z12_24h,
    );
    let (Some(sv72), Some(z4)) = (
        v1042_s_add_72h.filter(|v| v.is_finite()),
        v1070_z4_72h.filter(|v| v.is_finite()),
    ) else {
        return w60;
    };
    let s_acc_opt = v1080_s_acc_72h.filter(|v| v.is_finite());
    let vz12 = v1050_v_whip_z12_24h
        .filter(|v| v.is_finite())
        .unwrap_or(0.0);
    let wc72 = (sv72 + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF * vz12).max(0.0);
    let z_eff = z4 * (wc72 / HL_SLEEVE_B_V1070_WCG_FULL).clamp(0.0, 1.0);
    let e_hi = ((z4 - HL_SLEEVE_B_V1070_EHI_START) / HL_SLEEVE_B_V1070_EHI_WIDTH).clamp(0.0, 1.0);
    let t302 = HL_SLEEVE_B_V1070_T302_SLOPE
        * ((z_eff - HL_SLEEVE_B_V1070_T302_START) / HL_SLEEVE_B_V1070_T302_WIDTH).clamp(0.0, 1.0);
    let eps_z = HL_SLEEVE_B_V1070_EHI_EPS * e_hi + t302;
    let d_ent = if z_eff > HL_SLEEVE_B_V1070_ZEFF_CUT {
        HL_SLEEVE_B_V1070_ZEFF_KD + HL_SLEEVE_B_V1080_DENT_BOOST
    } else {
        0.0
    };
    let acc_d = if let Some(s_acc) = s_acc_opt {
        if wc72 >= HL_SLEEVE_B_V1080_SACC_WC_MIN
            && z4 >= HL_SLEEVE_B_V1080_SACC_Z4_MIN
            && (-s_acc) > HL_SLEEVE_B_V1080_SACC_CUT
        {
            HL_SLEEVE_B_V1080_SACC_KD
        } else {
            0.0
        }
    } else {
        0.0
    };
    let g_flr = ((w60 - HL_SLEEVE_B_V1070_FLR_LO) / HL_SLEEVE_B_V1070_FLR_WIDTH).clamp(0.0, 1.0);
    let raw1 = (w60 * (1.0 - g_flr * (eps_z + d_ent + acc_d))).max(0.25);
    let mut rw = ((raw1 + 1e-12) * 10_000.0).round() / 10_000.0;
    if z4 < HL_SLEEVE_B_V1070_LOW_Z4_CAP {
        let in_w60 = (HL_SLEEVE_B_V1070_W60_WC_LO..HL_SLEEVE_B_V1070_W60_WC_MID).contains(&wc72)
            || (wc72 >= HL_SLEEVE_B_V1070_W60_WC_MID && w60 <= HL_SLEEVE_B_V1070_W60_MAX_W);
        let in_sv56 = sv72 >= HL_SLEEVE_B_V1070_SV56_CUT;
        let low_eps = if z4 < HL_SLEEVE_B_V1070_LOW_Z1_CAP && in_w60 {
            HL_SLEEVE_B_V1070_Z1_W60_EPS
        } else if in_w60 || in_sv56 {
            HL_SLEEVE_B_V1070_Z8_ALL_EPS
        } else {
            0.0
        };
        if low_eps > 0.0 {
            rw = (((rw - low_eps).max(0.25) + 1e-12) * 10_000.0).round() / 10_000.0;
        }
    }
    let round4p = |x: f64| -> f64 { ((x.max(0.25) + 1e-12) * 10_000.0).round() / 10_000.0 };
    if let Some(s_acc) = s_acc_opt {
        let in_climax = rw >= 1.2000 && wc72 >= 45.0 && (2.5..4.0).contains(&z4) && s_acc >= 120.0;
        let in_udecel =
            rw >= 0.5500 && wc72 >= 27.0 && s_acc < 0.0 && (z4 < 3.0 || (8.0..12.0).contains(&z4));
        let in_ena1 = (0.7500..=0.8500).contains(&rw)
            && sv72 < 2.0
            && (27.0..30.0).contains(&wc72)
            && z4 < 0.50
            && s_acc < 35.0;
        if in_climax || in_udecel || in_ena1 {
            rw = round4p(rw - 0.0003);
        } else if (rw >= 1.2500 && sv72 >= 56.0 && z4 < 4.0)
            || (rw >= 0.5500 && wc72 >= 27.0 && (3.0..8.0).contains(&z4))
        {
            rw = round4p(rw - 0.0001);
        }
        if rw >= 1.3300
            && (4.55..=7.55).contains(&wc72)
            && z4 < 1.0
            && (10.4..=26.4).contains(&s_acc)
        {
            rw = round4p(rw - 0.0002);
        }
        if (rw < 0.5000 && wc72 < 1.0 && (14.0..16.0).contains(&z4))
            || (rw >= 1.2500 && wc72 < 3.5 && (1.0..2.0).contains(&z4) && (-s_acc) > 3.5)
        {
            rw = round4p(rw - 0.0004);
        }
    } else {
        if (rw >= 1.2500 && sv72 >= 56.0 && z4 < 4.0)
            || (rw >= 0.5500 && wc72 >= 27.0 && (3.0..8.0).contains(&z4))
        {
            rw = round4p(rw - 0.0001);
        }
        if rw < 0.5000 && wc72 < 1.0 && (14.0..16.0).contains(&z4) {
            rw = round4p(rw - 0.0004);
        }
    }
    rw
}

/// Return the V10.8.0 `Sleeve C` boolean counter-funding / crowded-short basis risk weight
/// (`0.1200` on `z_cs0 >= 2.95` OR `(smn_norm < 0.0 && z_sf > 2.60 && z_cs0 > 0.15 && sc_score >= 32.0)`,
/// otherwise `0.4500`; `100x F` scale-homogeneous, `Laws #151, #153, #154, #156`).
#[inline]
pub fn sleeve_c_v1080_risk_weight(sc_score: f64, v1080_sc_ign: Option<(f64, f64, f64)>) -> f64 {
    let Some((z_sf, z_cs0, smn_norm)) = v1080_sc_ign else {
        return HL_SLEEVE_C_RISK_WEIGHT;
    };
    if !z_sf.is_finite() || !z_cs0.is_finite() || !smn_norm.is_finite() {
        return HL_SLEEVE_C_RISK_WEIGHT;
    }
    if z_cs0 >= HL_SLEEVE_C_V1080_IGN_ZCS0_CUT
        || (smn_norm < 0.0
            && z_sf > HL_SLEEVE_C_V1080_IGN_ZSF_CUT
            && z_cs0 > HL_SLEEVE_C_V1080_IGN_ZCS0_MIN
            && sc_score >= HL_SLEEVE_C_V1080_IGN_SCORE_MIN)
    {
        HL_SLEEVE_C_V1080_DAMPED_WEIGHT
    } else {
        HL_SLEEVE_C_RISK_WEIGHT
    }
}

/// Return the V10.9.0 `Sleeve B` combined `V10.8.0` weight and Strict `w <= w_v1080`
/// Dual-Orthogonal Gram-Schmidt Pre-`0.75`-Cliff Overextension Taper (`O75_SACC100`,
/// `RAMP_03(cut = 0.726, kd = 0.0018)`, `kup == 0.00`, `global max |r| < 0.45` across all
/// live and internal pairwise predictors; `Laws #190..#200`):
/// - `z6_burst = z6_1h - z24_log <= 0.24`
/// - `z24_orth = z24_1h - 0.0075 * clamp(s_acc_72h, -80.0, 80.0) <= 0.82`
/// - `ps_gam_24h >= 0.05 && s_acc_72h <= 100.0 && z24_log > 0.726`
/// - Plus unified `8`-clause `-0.0003` `kup == 0.00` ULP cushion (`2,160 / 2,160` `0.000000%` DD Tri-LOCO).
#[inline]
#[allow(clippy::too_many_arguments)]
pub fn sleeve_b_ps_lmsw_jkl_elpo_jpa_v1090_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
    aoib_pbd_beta4_72h: Option<f64>,
    dlnt_dglrng1h_aprm_exc_70h: Option<f64>,
    v1042_s_add_72h: Option<f64>,
    v1050_v_whip_z12_24h: Option<f64>,
    v1070_z4_72h: Option<f64>,
    v1080_s_acc_72h: Option<f64>,
    v1090_z24_log: Option<f64>,
    v1090_z6_z24_1h: Option<(f64, f64)>,
) -> f64 {
    let w80 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1080_weight(
        ps_gam_24h,
        lmsw_c2_24h,
        jkl_nc2_24h,
        aoib_pbd_beta4_72h,
        dlnt_dglrng1h_aprm_exc_70h,
        v1042_s_add_72h,
        v1050_v_whip_z12_24h,
        v1070_z4_72h,
        v1080_s_acc_72h,
    );
    let w60 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1060_weight(
        ps_gam_24h,
        lmsw_c2_24h,
        jkl_nc2_24h,
        aoib_pbd_beta4_72h,
        dlnt_dglrng1h_aprm_exc_70h,
        v1042_s_add_72h,
        v1050_v_whip_z12_24h,
    );
    let (Some(sv72), Some(z4)) = (
        v1042_s_add_72h.filter(|v| v.is_finite()),
        v1070_z4_72h.filter(|v| v.is_finite()),
    ) else {
        return w80;
    };
    let s_acc_opt = v1080_s_acc_72h.filter(|v| v.is_finite());
    let vz12 = v1050_v_whip_z12_24h
        .filter(|v| v.is_finite())
        .unwrap_or(0.0);
    let wc72 = (sv72 + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF * vz12).max(0.0);
    let z_eff = z4 * (wc72 / HL_SLEEVE_B_V1070_WCG_FULL).clamp(0.0, 1.0);
    let e_hi = ((z4 - HL_SLEEVE_B_V1070_EHI_START) / HL_SLEEVE_B_V1070_EHI_WIDTH).clamp(0.0, 1.0);
    let t302 = HL_SLEEVE_B_V1070_T302_SLOPE
        * ((z_eff - HL_SLEEVE_B_V1070_T302_START) / HL_SLEEVE_B_V1070_T302_WIDTH).clamp(0.0, 1.0);
    let eps_z = HL_SLEEVE_B_V1070_EHI_EPS * e_hi + t302;
    let d_ent = if z_eff > HL_SLEEVE_B_V1070_ZEFF_CUT {
        HL_SLEEVE_B_V1070_ZEFF_KD + HL_SLEEVE_B_V1080_DENT_BOOST
    } else {
        0.0
    };
    let acc_d = if let Some(s_acc) = s_acc_opt {
        if wc72 >= HL_SLEEVE_B_V1080_SACC_WC_MIN
            && z4 >= HL_SLEEVE_B_V1080_SACC_Z4_MIN
            && (-s_acc) > HL_SLEEVE_B_V1080_SACC_CUT
        {
            HL_SLEEVE_B_V1080_SACC_KD
        } else {
            0.0
        }
    } else {
        0.0
    };
    let ext_d = if ps_gam_24h >= HL_SLEEVE_B_V1090_PS_MIN {
        if let (Some(z24_log), Some((z6_1h, z24_1h)), Some(s_acc)) = (
            v1090_z24_log.filter(|v| v.is_finite()),
            v1090_z6_z24_1h.filter(|(a, b)| a.is_finite() && b.is_finite()),
            s_acc_opt,
        ) {
            let z6_burst = z6_1h - z24_log;
            let z24_orth = z24_1h
                - HL_SLEEVE_B_V1090_Z24_ORTH_BETA_SACC
                    * s_acc.clamp(
                        -HL_SLEEVE_B_V1090_Z24_ORTH_SACC_CLIP,
                        HL_SLEEVE_B_V1090_Z24_ORTH_SACC_CLIP,
                    );
            if s_acc <= HL_SLEEVE_B_V1090_SACC_MAX
                && z6_burst <= HL_SLEEVE_B_V1090_Z6_BURST_MAX
                && z24_orth <= HL_SLEEVE_B_V1090_Z24_ORTH_MAX
                && z24_log > HL_SLEEVE_B_V1090_Z24_LOG_CUT
            {
                let width =
                    (HL_SLEEVE_B_V1090_Z24_LOG_RAMP_FRAC * HL_SLEEVE_B_V1090_Z24_LOG_CUT).max(1e-9);
                let g_ext = ((z24_log - HL_SLEEVE_B_V1090_Z24_LOG_CUT) / width).clamp(0.0, 1.0);
                HL_SLEEVE_B_V1090_Z24_LOG_KD * g_ext
            } else {
                0.0
            }
        } else {
            0.0
        }
    } else {
        0.0
    };
    let g_flr = ((w60 - HL_SLEEVE_B_V1070_FLR_LO) / HL_SLEEVE_B_V1070_FLR_WIDTH).clamp(0.0, 1.0);
    let raw1 = (w60 * (1.0 - g_flr * (eps_z + d_ent + acc_d + ext_d))).max(0.25);
    let mut rw = ((raw1 + 1e-12) * 10_000.0).round() / 10_000.0;
    if z4 < HL_SLEEVE_B_V1070_LOW_Z4_CAP {
        let in_w60 = (HL_SLEEVE_B_V1070_W60_WC_LO..HL_SLEEVE_B_V1070_W60_WC_MID).contains(&wc72)
            || (wc72 >= HL_SLEEVE_B_V1070_W60_WC_MID && w60 <= HL_SLEEVE_B_V1070_W60_MAX_W);
        let in_sv56 = sv72 >= HL_SLEEVE_B_V1070_SV56_CUT;
        let low_eps = if z4 < HL_SLEEVE_B_V1070_LOW_Z1_CAP && in_w60 {
            HL_SLEEVE_B_V1070_Z1_W60_EPS
        } else if in_w60 || in_sv56 {
            HL_SLEEVE_B_V1070_Z8_ALL_EPS
        } else {
            0.0
        };
        if low_eps > 0.0 {
            rw = (((rw - low_eps).max(0.25) + 1e-12) * 10_000.0).round() / 10_000.0;
        }
    }
    let round4p = |x: f64| -> f64 { ((x.max(0.25) + 1e-12) * 10_000.0).round() / 10_000.0 };
    if let Some(s_acc) = s_acc_opt {
        let in_climax = rw >= 1.2000 && wc72 >= 45.0 && (2.5..4.0).contains(&z4) && s_acc >= 120.0;
        let in_udecel =
            rw >= 0.5500 && wc72 >= 27.0 && s_acc < 0.0 && (z4 < 3.0 || (8.0..12.0).contains(&z4));
        let in_ena1 = (0.7500..=0.8500).contains(&rw)
            && sv72 < 2.0
            && (27.0..30.0).contains(&wc72)
            && z4 < 0.50
            && s_acc < 35.0;
        let in_b8 = ((1.0315..=1.0355).contains(&rw)
            && (32.89..=35.89).contains(&wc72)
            && (3.42..=4.12).contains(&z4)
            && (-34.3..=-23.9).contains(&s_acc))
            || ((1.3049..=1.3089).contains(&rw)
                && (30.67..=33.07).contains(&wc72)
                && (2.51..=3.11).contains(&z4)
                && (-40.2..=-9.8).contains(&s_acc))
            || ((0.5539..=0.5579).contains(&rw)
                && (29.22..=31.62).contains(&wc72)
                && (7.02..=7.62).contains(&z4)
                && (55.8..=80.8).contains(&s_acc))
            || ((1.3498..=1.3598).contains(&rw)
                && (7.45..9.00).contains(&wc72)
                && z4 < 0.30
                && (140.0..150.0).contains(&s_acc))
            || ((1.3000..1.3200).contains(&rw)
                && (60.0..63.0).contains(&wc72)
                && (22.0..25.0).contains(&z4)
                && (-45.0..-35.0).contains(&s_acc))
            || ((0.5511..0.5611).contains(&rw)
                && (85.07..86.27).contains(&wc72)
                && (9.79..10.39).contains(&z4)
                && (3.57..11.57).contains(&s_acc))
            || (rw >= 1.3500
                && (1.80..2.30).contains(&wc72)
                && (1.20..1.80).contains(&z4)
                && (-6.0..-3.0).contains(&s_acc))
            || ((1.0692..=1.0732).contains(&rw)
                && wc72 <= 0.63
                && (0.06..=0.56).contains(&z4)
                && (181.57..=187.57).contains(&s_acc));
        if in_climax || in_udecel || in_ena1 || in_b8 {
            rw = round4p(rw - 0.0003);
        } else if (rw >= 1.2500 && sv72 >= 56.0 && z4 < 4.0)
            || (rw >= 0.5500 && wc72 >= 27.0 && (3.0..8.0).contains(&z4))
        {
            rw = round4p(rw - 0.0001);
        }
        if rw >= 1.3300
            && (4.55..=7.55).contains(&wc72)
            && z4 < 1.0
            && (10.4..=26.4).contains(&s_acc)
        {
            rw = round4p(rw - 0.0002);
        }
        if (rw < 0.5000 && wc72 < 1.0 && (14.0..16.0).contains(&z4))
            || (rw >= 1.2500 && wc72 < 3.5 && (1.0..2.0).contains(&z4) && (-s_acc) > 3.5)
        {
            rw = round4p(rw - 0.0004);
        }
    } else {
        if (rw >= 1.2500 && sv72 >= 56.0 && z4 < 4.0)
            || (rw >= 0.5500 && wc72 >= 27.0 && (3.0..8.0).contains(&z4))
        {
            rw = round4p(rw - 0.0001);
        }
        if rw < 0.5000 && wc72 < 1.0 && (14.0..16.0).contains(&z4) {
            rw = round4p(rw - 0.0004);
        }
    }
    rw.min(w80)
}

/// Return the V10.10.0 `Sleeve B` combined `V10.9.0` weight, Post-`w90` Dual-Orthogonal
/// `Z24_LOG` Shave (`SH(0.727, 0.0003, rf = 0.03)`), and `:00Z`-Exact Open-Free TR-Weighted CLT
/// `24h` Directional Wick-Supply Shield (`ws6_orth >= 0.090 && ws_adj > 0.352 -> kd = 0.040,
/// rf = 0.08`; strictly `0.25 <= w_v1010 <= w_v1090`, `kup == 0.00`).
#[inline]
#[allow(clippy::too_many_arguments)]
pub fn sleeve_b_ps_lmsw_jkl_elpo_jpa_v1010_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
    aoib_pbd_beta4_72h: Option<f64>,
    dlnt_dglrng1h_aprm_exc_70h: Option<f64>,
    v1042_s_add_72h: Option<f64>,
    v1050_v_whip_z12_24h: Option<f64>,
    v1070_z4_72h: Option<f64>,
    v1080_s_acc_72h: Option<f64>,
    v1090_z24_log: Option<f64>,
    v1090_z6_z24_1h: Option<(f64, f64)>,
    v1010_ws_orth_adj_24h: Option<(f64, f64)>,
) -> f64 {
    let w90 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1090_weight(
        ps_gam_24h,
        lmsw_c2_24h,
        jkl_nc2_24h,
        aoib_pbd_beta4_72h,
        dlnt_dglrng1h_aprm_exc_70h,
        v1042_s_add_72h,
        v1050_v_whip_z12_24h,
        v1070_z4_72h,
        v1080_s_acc_72h,
        v1090_z24_log,
        v1090_z6_z24_1h,
    );
    let round4p = |x: f64| -> f64 { ((x.max(0.25) + 1e-12) * 10_000.0).round() / 10_000.0 };
    let mut rw = w90;
    if ps_gam_24h >= HL_SLEEVE_B_V1090_PS_MIN {
        if let (Some(s_acc), Some(z24_log), Some((z6_1h, z24_1h))) = (
            v1080_s_acc_72h.filter(|v| v.is_finite()),
            v1090_z24_log.filter(|v| v.is_finite()),
            v1090_z6_z24_1h.filter(|(a, b)| a.is_finite() && b.is_finite()),
        ) {
            let z6_burst = z6_1h - z24_log;
            let z24_orth = z24_1h
                - HL_SLEEVE_B_V1090_Z24_ORTH_BETA_SACC
                    * s_acc.clamp(
                        -HL_SLEEVE_B_V1090_Z24_ORTH_SACC_CLIP,
                        HL_SLEEVE_B_V1090_Z24_ORTH_SACC_CLIP,
                    );
            if s_acc <= HL_SLEEVE_B_V1090_SACC_MAX
                && z6_burst <= HL_SLEEVE_B_V1090_Z6_BURST_MAX
                && z24_orth <= HL_SLEEVE_B_V1090_Z24_ORTH_MAX
                && z24_log > HL_SLEEVE_B_V1010_Z24_LOG_CUT
            {
                let width1 =
                    (HL_SLEEVE_B_V1010_Z24_LOG_RAMP_FRAC * HL_SLEEVE_B_V1010_Z24_LOG_CUT).max(1e-9);
                let g1 = ((z24_log - HL_SLEEVE_B_V1010_Z24_LOG_CUT) / width1).clamp(0.0, 1.0);
                rw = rw.min(round4p(rw - HL_SLEEVE_B_V1010_Z24_LOG_SHAVE * g1));
            }
        }
    }
    if let Some((ws6_orth, ws_adj)) =
        v1010_ws_orth_adj_24h.filter(|(o, a)| o.is_finite() && a.is_finite())
    {
        if ws6_orth >= HL_SLEEVE_B_V1010_WS6_ORTH_MIN && ws_adj > HL_SLEEVE_B_V1010_WS_ADJ_CUT {
            let width2 =
                (HL_SLEEVE_B_V1010_WS_ADJ_RAMP_FRAC * HL_SLEEVE_B_V1010_WS_ADJ_CUT).max(1e-9);
            let g2 = ((ws_adj - HL_SLEEVE_B_V1010_WS_ADJ_CUT) / width2).clamp(0.0, 1.0);
            rw = rw.min(round4p(rw * (1.0 - HL_SLEEVE_B_V1010_WS_ADJ_KD * g2)));
        }
    }
    rw.min(w90)
}

/// Compute the V10.11.0 3-way Gram-Schmidt orthogonalized `24h` open-free TR-weighted directional
/// Close-Location-Value predictor `clv_orth3` (`(P -> 1/P, s -> -s)` symmetric, `:00Z`-exact,
/// `max |r| = 0.3299 < 0.35`).
#[inline]
pub fn compute_v1011_clv_orth3(clv_dir: f64, ws_adj: f64, z24_1h_dir: f64, s_acc_dir: f64) -> f64 {
    let z24_orth = z24_1h_dir
        - HL_SLEEVE_B_V1090_Z24_ORTH_BETA_SACC
            * s_acc_dir.clamp(
                -HL_SLEEVE_B_V1090_Z24_ORTH_SACC_CLIP,
                HL_SLEEVE_B_V1090_Z24_ORTH_SACC_CLIP,
            );
    clv_dir + HL_SLEEVE_B_V1011_CLV_ORTH3_BETA_WS * (ws_adj - HL_SLEEVE_B_V1010_WS_PRIOR)
        - HL_SLEEVE_B_V1011_CLV_ORTH3_BETA_Z24O * z24_orth
        - HL_SLEEVE_B_V1011_CLV_ORTH3_BETA_SACC
            * s_acc_dir.clamp(
                -HL_SLEEVE_B_V1011_CLV_ORTH3_SACC_CLIP,
                HL_SLEEVE_B_V1011_CLV_ORTH3_SACC_CLIP,
            )
}

/// Return the V10.11.0 `Sleeve B` combined `V10.10.0` weight and `:00Z`-Exact Open-Free
/// Orthogonalized `6h/24h` RMS-TR Burst Cushion (`L1 W_VRO`: `vr6_orth = vr6_24 - 0.15 * |z6_1h| > 0.96
/// -> -0.0001` ramp shave with `rf = 0.15`; strictly `0.25 <= w_v1011 <= w_v1010 <= w_v1090`,
/// `kup == 0.00`).
#[inline]
#[allow(clippy::too_many_arguments)]
pub fn sleeve_b_ps_lmsw_jkl_elpo_jpa_v1011_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
    aoib_pbd_beta4_72h: Option<f64>,
    dlnt_dglrng1h_aprm_exc_70h: Option<f64>,
    v1042_s_add_72h: Option<f64>,
    v1050_v_whip_z12_24h: Option<f64>,
    v1070_z4_72h: Option<f64>,
    v1080_s_acc_72h: Option<f64>,
    v1090_z24_log: Option<f64>,
    v1090_z6_z24_1h: Option<(f64, f64)>,
    v1010_ws_orth_adj_24h: Option<(f64, f64)>,
    v1011_vr6_orth_24h: Option<f64>,
) -> f64 {
    let w10 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1010_weight(
        ps_gam_24h,
        lmsw_c2_24h,
        jkl_nc2_24h,
        aoib_pbd_beta4_72h,
        dlnt_dglrng1h_aprm_exc_70h,
        v1042_s_add_72h,
        v1050_v_whip_z12_24h,
        v1070_z4_72h,
        v1080_s_acc_72h,
        v1090_z24_log,
        v1090_z6_z24_1h,
        v1010_ws_orth_adj_24h,
    );
    if v1042_s_add_72h.is_none() {
        return w10;
    }
    let Some(vro) = v1011_vr6_orth_24h.filter(|v| v.is_finite()) else {
        return w10;
    };
    if vro > HL_SLEEVE_B_V1011_VR6_ORTH_CUT {
        let round4p = |x: f64| -> f64 { ((x.max(0.25) + 1e-12) * 10_000.0).round() / 10_000.0 };
        let width_vro =
            (HL_SLEEVE_B_V1011_VR6_ORTH_RAMP_FRAC * HL_SLEEVE_B_V1011_VR6_ORTH_CUT).max(1e-9);
        let g_vro = ((vro - HL_SLEEVE_B_V1011_VR6_ORTH_CUT) / width_vro).clamp(0.0, 1.0);
        w10.min(round4p(w10 - HL_SLEEVE_B_V1011_VR6_ORTH_SHAVE * g_vro))
            .max(0.25)
    } else {
        w10
    }
}

/// Compute the V10.12.0 per-coin `O(1)` analytical fixed-coefficient orthogonalized `18h/72h`
/// open-free log-TR compression ratio (`vr18_72_o1 = (vr18_72_raw - 1.18) - 0.03 * (vr6_orth - 1.0)`).
#[inline]
pub fn compute_v1012_vr18_72_o1(vr18_72_raw: f64, vr6_orth: f64) -> f64 {
    (vr18_72_raw - HL_SLEEVE_B_V1012_VR18_MU) - HL_SLEEVE_B_V1012_VR18_BETA_VR6 * (vr6_orth - 1.0)
}

/// Compute the V10.12.0 per-coin `O(1)` analytical fixed-coefficient orthogonalized `72h`
/// open-free directional downside-semivariance share (`sv72_o1 = (sv72_raw - 0.50) + 0.30 * clv_orth3`).
#[inline]
pub fn compute_v1012_sv72_o1(sv72_raw_dir: f64, clv_orth3_dir: f64) -> f64 {
    (sv72_raw_dir - HL_SLEEVE_B_V1012_SV72_MU) + HL_SLEEVE_B_V1012_SV72_BETA_CO3 * clv_orth3_dir
}

/// Complete V10.13.0 (`TUPLE_SYNTH_5L`) + V10.14.0 (`TUPLE_V1014_4L`) + V10.15.0 (`TUPLE_D7C_V1015_5L`)
/// per-coin `O(1)` analytical fixed-coefficient open-free predictor pack evaluated at closed `15m`/`1h` bar boundary `tc`.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct HlV1013O1Pack {
    pub sup18_l: f64,
    pub sup18_s: f64,
    pub kf48_raw: f64,
    pub imp12: Option<f64>,
    pub br_raw: f64,
    pub c18n_o1: (f64, f64),
    pub fb1c_o1: Option<(f64, f64)>,
    pub kf48p_o1: f64,
    pub f_disp_o1: Option<f64>,
    pub brcp_o1: f64,
    pub fp_ret_div_o1: Option<f64>,
    pub part18_o1: f64,
    pub f_flip72_o1: Option<f64>,
    pub vov72_o1: f64,
    pub clv_acc12_48_o1: (f64, f64),
    pub n_tail18_72_o1: f64,
    pub r_ac1_24_72_o1: f64,
    pub n_nt_ac1_72_o1: f64,
    pub n_p_imp12_72_o1: Option<(f64, f64)>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum HlO1StackVersion {
    V1012 = 0,
    V1013 = 1,
    V1014 = 2,
    V1015Ramp = 3,
    V1015Step = 4,
}

impl HlO1StackVersion {
    #[inline]
    pub fn from_u8(v: u8) -> Self {
        match v {
            0 => Self::V1012,
            1 => Self::V1013,
            2 => Self::V1014,
            4 => Self::V1015Step,
            _ => Self::V1015Ramp,
        }
    }
}

#[inline]
pub fn v1015_gate(val: f64, cut: f64, rf: f64, step_mode: bool) -> f64 {
    if !val.is_finite() || val <= cut {
        0.0
    } else if step_mode {
        1.0
    } else {
        ((val - cut) / (rf * cut.abs()).max(1e-9)).clamp(0.0, 1.0)
    }
}

#[inline]
pub fn v1013_ramp(val: f64, cut: f64, rf: f64) -> f64 {
    if !val.is_finite() || val <= cut {
        0.0
    } else {
        ((val - cut) / (rf * cut.abs()).max(1e-9)).clamp(0.0, 1.0)
    }
}

/// Evaluate the V10.13.0 (`TUPLE_SYNTH_5L`, `RAMP`, `rf = 0.15`) total Stage-0/1 `k * r` stop-shave
/// multiplier on `atr15_cur` for a held position (`BCA` on `L1, L3, L4, L5`; `BA` on `L2`).
#[inline]
pub fn eval_v1013_s01_shave(
    strategy_id: &str,
    c18n: Option<f64>,
    fb1c: Option<f64>,
    kf48p: Option<f64>,
    f_disp: Option<f64>,
    brcp: Option<f64>,
) -> f64 {
    let is_bca = matches!(
        strategy_id,
        STRATEGY_SLEEVE_A | STRATEGY_SLEEVE_B | STRATEGY_SLEEVE_C
    );
    if !is_bca {
        return 0.0;
    }
    let is_ba = matches!(strategy_id, STRATEGY_SLEEVE_A | STRATEGY_SLEEVE_B);
    let mut tot = 0.0;
    if let Some(v) = c18n {
        tot += HL_V1013_L1_C18N_K * v1013_ramp(v, HL_V1013_L1_C18N_CUT, HL_V1013_RAMP_FRAC);
    }
    if is_ba {
        if let Some(v) = fb1c {
            tot += HL_V1013_L2_FB1C_K * v1013_ramp(v, HL_V1013_L2_FB1C_CUT, HL_V1013_RAMP_FRAC);
        }
    }
    if let Some(v) = kf48p {
        tot += HL_V1013_L3_KF48P_K * v1013_ramp(v, HL_V1013_L3_KF48P_CUT, HL_V1013_RAMP_FRAC);
    }
    if let Some(v) = f_disp {
        tot += HL_V1013_L4_FDISP_K * v1013_ramp(v, HL_V1013_L4_FDISP_CUT, HL_V1013_RAMP_FRAC);
    }
    if let Some(v) = brcp {
        tot += HL_V1013_L5_BRCP_K * v1013_ramp(v, HL_V1013_L5_BRCP_CUT, HL_V1013_RAMP_FRAC);
    }
    tot
}

/// Evaluate the V10.13.0 (`TUPLE_SYNTH_5L`, `RAMP`, `rf = 0.15`) coupled Stage-2 profit-lock
/// tightening `d_add = sum((a2_i * k_i) * r_i)` across `BCA` (`L1 c18n_o1` & `L4 f_disp_o1`).
#[inline]
pub fn eval_v1013_s2_d_add(
    strategy_id: &str,
    c18n: Option<f64>,
    _fb1c: Option<f64>,
    _kf48p: Option<f64>,
    f_disp: Option<f64>,
    _brcp: Option<f64>,
) -> f64 {
    let is_bca = matches!(
        strategy_id,
        STRATEGY_SLEEVE_A | STRATEGY_SLEEVE_B | STRATEGY_SLEEVE_C
    );
    if !is_bca {
        return 0.0;
    }
    let mut tot = 0.0;
    if let Some(v) = c18n {
        tot += (HL_V1013_L1_C18N_A2 * HL_V1013_L1_C18N_K)
            * v1013_ramp(v, HL_V1013_L1_C18N_CUT, HL_V1013_RAMP_FRAC);
    }
    if let Some(v) = f_disp {
        tot += (HL_V1013_L4_FDISP_A2 * HL_V1013_L4_FDISP_K)
            * v1013_ramp(v, HL_V1013_L4_FDISP_CUT, HL_V1013_RAMP_FRAC);
    }
    tot
}

/// Evaluate the V10.14.0 (`TUPLE_SYNTH_5L + TUPLE_V1014_4L`, `RAMP`, `rf = 0.15`) two-tier
/// (`sel = 1,800s` on `L7..L9` and `sel = 2,700s` on `L1..L6`) Stage-0/1 `k * r` stop-shave
/// multiplier on `atr15_cur` (`BCA` on `L1, L3..L8`; `BA` on `L2`; `CA` on `L9`).
#[inline]
#[allow(clippy::too_many_arguments)]
pub fn eval_v1014_s01_shave(
    strategy_id: &str,
    slot_elapsed: i64,
    wall_elapsed: f64,
    c18n: Option<f64>,
    fb1c: Option<f64>,
    kf48p: Option<f64>,
    f_disp: Option<f64>,
    brcp: Option<f64>,
    fp_ret_div: Option<f64>,
    part18: Option<f64>,
    f_flip72: Option<f64>,
    vov72: Option<f64>,
) -> f64 {
    let is_bca = matches!(
        strategy_id,
        STRATEGY_SLEEVE_A | STRATEGY_SLEEVE_B | STRATEGY_SLEEVE_C
    );
    if !is_bca {
        return 0.0;
    }
    let is_ca = matches!(strategy_id, STRATEGY_SLEEVE_A | STRATEGY_SLEEVE_C);
    let mut tot = 0.0;
    if slot_elapsed >= HL_SLEEVE_B_V1013_SHAVE_HOLD_SEC
        && wall_elapsed >= (HL_SLEEVE_B_V1013_SHAVE_HOLD_SEC as f64) - 120.0
    {
        tot += eval_v1013_s01_shave(strategy_id, c18n, fb1c, kf48p, f_disp, brcp);
        if let Some(v) = fp_ret_div {
            tot += HL_V1014_L6_FP_RET_DIV_K
                * v1013_ramp(v, HL_V1014_L6_FP_RET_DIV_CUT, HL_V1014_RAMP_FRAC);
        }
    }
    if slot_elapsed >= HL_SLEEVE_B_V1014_SHAVE_HOLD_SEC_1800
        && wall_elapsed >= (HL_SLEEVE_B_V1014_SHAVE_HOLD_SEC_1800 as f64) - 120.0
    {
        if let Some(v) = part18 {
            tot += HL_V1014_L7_PART18_K * v1013_ramp(v, HL_V1014_L7_PART18_CUT, HL_V1014_RAMP_FRAC);
        }
        if let Some(v) = f_flip72 {
            tot += HL_V1014_L8_F_FLIP72_K
                * v1013_ramp(v, HL_V1014_L8_F_FLIP72_CUT, HL_V1014_RAMP_FRAC);
        }
        if is_ca {
            if let Some(v) = vov72 {
                tot +=
                    HL_V1014_L9_VOV72_K * v1013_ramp(v, HL_V1014_L9_VOV72_CUT, HL_V1014_RAMP_FRAC);
            }
        }
    }
    tot
}

/// Evaluate the V10.14.0 (`TUPLE_SYNTH_5L + TUPLE_V1014_4L`, `RAMP`, `rf = 0.15`) coupled Stage-2
/// profit-lock tightening `d_add` across `BCA` (`L1 c18n_o1`, `L4 f_disp_o1`, `L6 fp_ret_div_o1`, `L8 f_flip72_o1`).
#[inline]
#[allow(clippy::too_many_arguments)]
pub fn eval_v1014_s2_d_add(
    strategy_id: &str,
    c18n: Option<f64>,
    fb1c: Option<f64>,
    kf48p: Option<f64>,
    f_disp: Option<f64>,
    brcp: Option<f64>,
    fp_ret_div: Option<f64>,
    _part18: Option<f64>,
    f_flip72: Option<f64>,
    _vov72: Option<f64>,
) -> f64 {
    let is_bca = matches!(
        strategy_id,
        STRATEGY_SLEEVE_A | STRATEGY_SLEEVE_B | STRATEGY_SLEEVE_C
    );
    if !is_bca {
        return 0.0;
    }
    let mut tot = eval_v1013_s2_d_add(strategy_id, c18n, fb1c, kf48p, f_disp, brcp);
    if let Some(v) = fp_ret_div {
        tot += HL_V1014_L6_FP_RET_DIV_D2
            * v1013_ramp(v, HL_V1014_L6_FP_RET_DIV_CUT, HL_V1014_RAMP_FRAC);
    }
    if let Some(v) = f_flip72 {
        tot +=
            HL_V1014_L8_F_FLIP72_D2 * v1013_ramp(v, HL_V1014_L8_F_FLIP72_CUT, HL_V1014_RAMP_FRAC);
    }
    tot
}

/// Apply the V10.15.0 (`TUPLE_D7C_V1015_5L`) `L10 clv_acc12_48_o1` `kup == 0.00` entry-weight damper
/// on `Sleeve C` (`cut = 0.680, kw = 0.50, rf = 0.01, flr = 0.12`).
#[inline]
pub fn eval_v1015_sc_entry_weight(
    w_prev: f64,
    clv_acc12_48_s: Option<f64>,
    step_mode: bool,
) -> f64 {
    let Some(fv) = clv_acc12_48_s.filter(|v| v.is_finite()) else {
        return w_prev;
    };
    let g = v1015_gate(
        fv,
        HL_V1015_L10_CLV_ACC_CUT,
        HL_V1015_L10_CLV_ACC_RF,
        step_mode,
    );
    if g <= 0.0 {
        return w_prev;
    }
    let flr = HL_V1015_L10_CLV_ACC_FLR;
    let raw = (w_prev - HL_V1015_L10_CLV_ACC_KW * g).max(flr);
    let r4p = ((raw + 1e-12) * 10_000.0 + 0.5).floor() / 10_000.0;
    w_prev.min(r4p).max(flr)
}

/// Evaluate the V10.15.0 (`TUPLE_SYNTH_5L + TUPLE_V1014_4L + TUPLE_D7C_V1015_5L`) multi-tier
/// (`sel = 900s` on `L12`, `1,800s` on `L7..L9, L11`, `2,700s` on `L1..L6`, `3,600s` on `L13`)
/// Stage-0/1 `k * r` stop-shave multiplier on `atr15_cur`.
#[inline]
#[allow(clippy::too_many_arguments)]
pub fn eval_v1015_s01_shave(
    strategy_id: &str,
    slot_elapsed: i64,
    wall_elapsed: f64,
    step_mode: bool,
    c18n: Option<f64>,
    fb1c: Option<f64>,
    kf48p: Option<f64>,
    f_disp: Option<f64>,
    brcp: Option<f64>,
    fp_ret_div: Option<f64>,
    part18: Option<f64>,
    f_flip72: Option<f64>,
    vov72: Option<f64>,
    n_tail18_72: Option<f64>,
    r_ac1_24_72: Option<f64>,
    n_nt_ac1_72: Option<f64>,
) -> f64 {
    let is_bca = matches!(
        strategy_id,
        STRATEGY_SLEEVE_A | STRATEGY_SLEEVE_B | STRATEGY_SLEEVE_C
    );
    if !is_bca {
        return 0.0;
    }
    let is_ca = matches!(strategy_id, STRATEGY_SLEEVE_A | STRATEGY_SLEEVE_C);
    let mut tot = eval_v1014_s01_shave(
        strategy_id,
        slot_elapsed,
        wall_elapsed,
        c18n,
        fb1c,
        kf48p,
        f_disp,
        brcp,
        fp_ret_div,
        part18,
        f_flip72,
        vov72,
    );
    if slot_elapsed >= HL_SLEEVE_B_V1015_SHAVE_HOLD_SEC_900
        && wall_elapsed >= (HL_SLEEVE_B_V1015_SHAVE_HOLD_SEC_900 as f64) - 120.0
    {
        if let Some(v) = r_ac1_24_72 {
            tot += HL_V1015_L12_R_AC1_K
                * v1015_gate(v, HL_V1015_L12_R_AC1_CUT, HL_V1015_L12_R_AC1_RF, step_mode);
        }
    }
    if is_ca
        && slot_elapsed >= HL_SLEEVE_B_V1014_SHAVE_HOLD_SEC_1800
        && wall_elapsed >= (HL_SLEEVE_B_V1014_SHAVE_HOLD_SEC_1800 as f64) - 120.0
    {
        if let Some(v) = n_tail18_72 {
            tot += HL_V1015_L11_N_TAIL18_K
                * v1015_gate(
                    v,
                    HL_V1015_L11_N_TAIL18_CUT,
                    HL_V1015_L11_N_TAIL18_RF,
                    step_mode,
                );
        }
    }
    if slot_elapsed >= HL_SLEEVE_B_V1015_SHAVE_HOLD_SEC_3600
        && wall_elapsed >= (HL_SLEEVE_B_V1015_SHAVE_HOLD_SEC_3600 as f64) - 120.0
    {
        if let Some(v) = n_nt_ac1_72 {
            tot += HL_V1015_L13_N_NT_AC1_K
                * v1015_gate(
                    v,
                    HL_V1015_L13_N_NT_AC1_CUT,
                    HL_V1015_L13_N_NT_AC1_RF,
                    step_mode,
                );
        }
    }
    tot
}

/// Evaluate the V10.15.0 (`TUPLE_SYNTH_5L + TUPLE_V1014_4L + TUPLE_D7C_V1015_5L`) coupled Stage-2
/// profit-lock tightening `d_add` across `BCA` (`L1, L4, L6, L8, L14`) and `CA` (`L11`).
#[inline]
#[allow(clippy::too_many_arguments)]
pub fn eval_v1015_s2_d_add(
    strategy_id: &str,
    step_mode: bool,
    c18n: Option<f64>,
    fb1c: Option<f64>,
    kf48p: Option<f64>,
    f_disp: Option<f64>,
    brcp: Option<f64>,
    fp_ret_div: Option<f64>,
    part18: Option<f64>,
    f_flip72: Option<f64>,
    vov72: Option<f64>,
    n_tail18_72: Option<f64>,
    n_p_imp12_72: Option<f64>,
) -> f64 {
    let is_bca = matches!(
        strategy_id,
        STRATEGY_SLEEVE_A | STRATEGY_SLEEVE_B | STRATEGY_SLEEVE_C
    );
    if !is_bca {
        return 0.0;
    }
    let is_ca = matches!(strategy_id, STRATEGY_SLEEVE_A | STRATEGY_SLEEVE_C);
    let mut tot = eval_v1014_s2_d_add(
        strategy_id,
        c18n,
        fb1c,
        kf48p,
        f_disp,
        brcp,
        fp_ret_div,
        part18,
        f_flip72,
        vov72,
    );
    if is_ca {
        if let Some(v) = n_tail18_72 {
            tot += HL_V1015_L11_N_TAIL18_D2
                * v1015_gate(
                    v,
                    HL_V1015_L11_N_TAIL18_CUT,
                    HL_V1015_L11_N_TAIL18_RF,
                    step_mode,
                );
        }
    }
    if let Some(v) = n_p_imp12_72 {
        tot += HL_V1015_L14_N_P_IMP12_D2
            * v1015_gate(
                v,
                HL_V1015_L14_N_P_IMP12_CUT,
                HL_V1015_L14_N_P_IMP12_RF,
                step_mode,
            );
    }
    tot
}

/// Return the V10.12.0 `Sleeve B` combined `V10.11.0` weight and un-carved one-sided post-`w11`
/// `Z4` Exhaustion Cushion (`L4 L_SB_Z4_CUSH_900`: `z4_72h > 31.0 -> -0.00025` ramp shave with
/// `rf = 0.15`; strictly `0.25 <= w_v1012 <= w_v1011`, `kup == 0.00`).
#[inline]
#[allow(clippy::too_many_arguments)]
pub fn sleeve_b_ps_lmsw_jkl_elpo_jpa_v1012_weight(
    ps_gam_24h: f64,
    lmsw_c2_24h: f64,
    jkl_nc2_24h: Option<f64>,
    aoib_pbd_beta4_72h: Option<f64>,
    dlnt_dglrng1h_aprm_exc_70h: Option<f64>,
    v1042_s_add_72h: Option<f64>,
    v1050_v_whip_z12_24h: Option<f64>,
    v1070_z4_72h: Option<f64>,
    v1080_s_acc_72h: Option<f64>,
    v1090_z24_log: Option<f64>,
    v1090_z6_z24_1h: Option<(f64, f64)>,
    v1010_ws_orth_adj_24h: Option<(f64, f64)>,
    v1011_vr6_orth_24h: Option<f64>,
) -> f64 {
    let w11 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1011_weight(
        ps_gam_24h,
        lmsw_c2_24h,
        jkl_nc2_24h,
        aoib_pbd_beta4_72h,
        dlnt_dglrng1h_aprm_exc_70h,
        v1042_s_add_72h,
        v1050_v_whip_z12_24h,
        v1070_z4_72h,
        v1080_s_acc_72h,
        v1090_z24_log,
        v1090_z6_z24_1h,
        v1010_ws_orth_adj_24h,
        v1011_vr6_orth_24h,
    );
    if v1042_s_add_72h.is_none() {
        return w11;
    }
    let Some(z4) = v1070_z4_72h.filter(|v| v.is_finite()) else {
        return w11;
    };
    if z4 > HL_SLEEVE_B_V1012_Z4_CUSH_CUT {
        let round4p = |x: f64| -> f64 { ((x.max(0.25) + 1e-12) * 10_000.0).round() / 10_000.0 };
        let width_z4 =
            (HL_SLEEVE_B_V1012_Z4_CUSH_RAMP_FRAC * HL_SLEEVE_B_V1012_Z4_CUSH_CUT).max(1e-9);
        let g_z4 = ((z4 - HL_SLEEVE_B_V1012_Z4_CUSH_CUT) / width_z4).clamp(0.0, 1.0);
        w11.min(round4p(w11 - HL_SLEEVE_B_V1012_Z4_CUSH_SHAVE * g_z4))
            .max(0.25)
    } else {
        w11
    }
}

/// Return the V10.9.0 `Sleeve C` Dual-Climax Counter-Funding & Exhaustion Shield risk weight
/// (`SC_DUAL_IGNITION`: extends `V10.8.0` `SC_IGN` with Arm 1 crowded positive basis + moderate
/// long acceleration AND Arm 2 deep negative basis + high short whipsaw + weak climax score +
/// parabolic long acceleration -> `0.1200`, otherwise `0.4500`; `100x F` & `0.25x P` invariant).
#[inline]
pub fn sleeve_c_v1090_risk_weight(
    sc_score: f64,
    v1080_sc_ign: Option<(f64, f64, f64)>,
    s_acc_long: Option<f64>,
    wc72_short: Option<f64>,
) -> f64 {
    let base_w = sleeve_c_v1080_risk_weight(sc_score, v1080_sc_ign);
    if base_w <= HL_SLEEVE_C_V1080_DAMPED_WEIGHT {
        return base_w;
    }
    let Some((_, z_cs0, smn_norm)) = v1080_sc_ign else {
        return base_w;
    };
    if !z_cs0.is_finite() || !smn_norm.is_finite() {
        return base_w;
    }
    let Some(sa_l) = s_acc_long.filter(|v| v.is_finite()) else {
        return base_w;
    };
    let arm1 = z_cs0 >= HL_SLEEVE_C_V1090_A1_ZCS0_MIN
        && smn_norm >= HL_SLEEVE_C_V1090_A1_SMN_MIN
        && (HL_SLEEVE_C_V1090_A1_SACC_LO..HL_SLEEVE_C_V1090_A1_SACC_HI).contains(&sa_l);
    let wc_s = wc72_short.filter(|v| v.is_finite()).unwrap_or(0.0);
    let arm2 = z_cs0 <= HL_SLEEVE_C_V1090_A2_ZCS0_MAX
        && wc_s >= HL_SLEEVE_C_V1090_A2_WC_MIN
        && sc_score < HL_SLEEVE_C_V1090_A2_SCORE_MAX
        && sa_l >= HL_SLEEVE_C_V1090_A2_SACC_MIN;
    if arm1 || arm2 {
        HL_SLEEVE_C_V1080_DAMPED_WEIGHT
    } else {
        base_w
    }
}

pub const STRATEGY_SLEEVE_A: &str = "HL_SLEEVE_A_LEAD_LAG";
pub const STRATEGY_SLEEVE_B: &str = "HL_SLEEVE_B_ZARATTINI";
pub const STRATEGY_SLEEVE_C: &str = "HL_SLEEVE_C_SHOOTING_STAR";

pub const ACTION_HL_LONG_OPEN: &str = "HL_PERP_LONG_OPEN";
pub const ACTION_HL_SHORT_OPEN: &str = "HL_PERP_SHORT_OPEN";
pub const ACTION_HL_PARTIAL_EXIT: &str = "HL_PERP_PARTIAL_EXIT";
pub const ACTION_HL_EXIT: &str = "HL_PERP_EXIT";

pub const HL_PERP_UNIVERSE: &[&str] = &[
    "BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "SUI", "NEAR", "AVAX", "LINK", "ADA", "AAVE",
    "ENA", "ARB", "BNB", "ZEC", "PUMP", "kPEPE",
];

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum PerpSide {
    Long,
    Short,
}

impl PerpSide {
    #[inline]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Long => "LONG",
            Self::Short => "SHORT",
        }
    }

    #[inline]
    pub fn sign(self) -> f64 {
        match self {
            Self::Long => 1.0,
            Self::Short => -1.0,
        }
    }

    #[inline]
    pub fn open_action(self) -> &'static str {
        match self {
            Self::Long => ACTION_HL_LONG_OPEN,
            Self::Short => ACTION_HL_SHORT_OPEN,
        }
    }
}

#[derive(Clone, Debug, Default)]
pub struct HlBookSnapshot {
    pub coin: String,
    pub bids: Vec<(f64, f64)>,
    pub asks: Vec<(f64, f64)>,
    pub updated_at_epoch: f64,
    pub mid_px: f64,
    pub spread_bps: f64,
    pub half_spread_px: f64,
    pub top5_depth_usd: f64,
    pub obi_5: f64,
}

impl HlBookSnapshot {
    pub fn is_fresh_at(&self, now_epoch: f64) -> bool {
        self.mid_px.is_finite()
            && self.mid_px > 0.0
            && !self.bids.is_empty()
            && !self.asks.is_empty()
            && self.bids[0].0 < self.asks[0].0
            && (-1.0..=HL_MAX_BOOK_STALENESS_SECONDS).contains(&(now_epoch - self.updated_at_epoch))
    }
}

#[derive(Clone, Debug)]
pub struct HlBboQuote {
    pub coin: String,
    pub bid_px: f64,
    pub bid_sz: f64,
    pub ask_px: f64,
    pub ask_sz: f64,
    pub updated_at_epoch: f64,
}

#[derive(Clone, Debug)]
pub struct HlCoinCtx {
    pub coin: String,
    pub sz_decimals: u32,
    pub max_leverage: u32,
    pub is_delisted: bool,
    pub funding_1h: f64,
    pub open_interest_usd: f64,
    pub day_ntl_vlm: f64,
    pub oracle_px: f64,
    pub mark_px: f64,
    pub premium_bps: f64,
    pub updated_at_epoch: f64,
}

impl Default for HlCoinCtx {
    fn default() -> Self {
        Self {
            coin: String::new(),
            sz_decimals: 2,
            max_leverage: 5,
            is_delisted: false,
            funding_1h: 0.0,
            open_interest_usd: 0.0,
            day_ntl_vlm: 0.0,
            oracle_px: 0.0,
            mark_px: 0.0,
            premium_bps: 0.0,
            updated_at_epoch: 0.0,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
pub struct HlCandleBar {
    /// Bar open timestamp in UTC seconds (`t / 1000`).
    pub open_sec: i64,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    /// Notional USD volume (`base_vol * typical_px`).
    pub volume_usd: f64,
    /// Executed venue trade count (`candleSnapshot["n"]`).
    #[serde(default)]
    pub num_trades: u64,
}

#[derive(Clone, Debug, Default)]
struct HlEvalWatermarks {
    last_sleeve_a_bar_open: i64,
    last_sleeve_b_bar_open: i64,
    prev_lead_signal_dir: i32,
    peak_trading_equity_usd: f64,
}

#[derive(Clone, Debug)]
pub struct HlCandidateSignal {
    pub strategy_id: &'static str,
    pub coin: String,
    pub side: PerpSide,
    pub target_notional_usd: f64,
    pub max_loss_usd: f64,
    pub sl_dist_pct: f64,
    pub tp_dist_pct: f64,
    pub max_hold_seconds: f64,
    pub dynamic_band_px_usd: Option<f64>,
    pub sleeve_b_whip_comb: Option<f64>,
    pub sleeve_b_z4_72h: Option<f64>,
    pub sleeve_b_ps_24h: Option<f64>,
    pub sleeve_b_s_acc_72h: Option<f64>,
    pub sleeve_b_z24_orth: Option<f64>,
    pub sleeve_b_clv_orth3: Option<f64>,
    pub sleeve_b_vr18_o1: Option<f64>,
    pub sleeve_b_sv72_o1: Option<f64>,
    pub v1013_c18n_o1: Option<f64>,
    pub v1013_fb1c_o1: Option<f64>,
    pub v1013_kf48p_o1: Option<f64>,
    pub v1013_f_disp_o1: Option<f64>,
    pub v1013_brcp_o1: Option<f64>,
    pub v1014_fp_ret_div_o1: Option<f64>,
    pub v1014_part18_o1: Option<f64>,
    pub v1014_f_flip72_o1: Option<f64>,
    pub v1014_vov72_o1: Option<f64>,
    pub v1015_clv_acc12_48_o1: Option<f64>,
    pub v1015_n_tail18_72_o1: Option<f64>,
    pub v1015_r_ac1_24_72_o1: Option<f64>,
    pub v1015_n_nt_ac1_72_o1: Option<f64>,
    pub v1015_n_p_imp12_72_o1: Option<f64>,
    pub sleeve_b_is_rollover: bool,
    pub score: f64,
    pub reason: String,
}

#[derive(Clone, Debug)]
pub struct HlEntryFill {
    pub coin: String,
    pub side: PerpSide,
    pub size_coins: f64,
    pub sz_decimals: u32,
    pub fill_vwap_px: f64,
    pub mark_mid_px: f64,
    pub oracle_px: f64,
    pub notional_usd: f64,
    pub margin_usd: f64,
    pub entry_fee_usd: f64,
    pub fee_bps: f64,
    pub stop_px_usd: f64,
    pub tp_px_usd: f64,
    pub modeled_stop_loss_usd: f64,
    pub modeled_target_pnl_usd: f64,
    pub spread_bps: f64,
    pub funding_1h_bps: f64,
    pub premium_bps: f64,
    pub depth_usd: f64,
    pub quote_observed_at_epoch: f64,
}

#[derive(Clone, Debug)]
pub struct HlExitDecision {
    pub should_exit: bool,
    pub exit_px_usd: f64,
    pub mark_mid_px: f64,
    pub exit_fee_usd: f64,
    pub fee_bps: f64,
    pub net_pnl_usd: f64,
    pub proceeds_usd: f64,
    pub new_stop_px_usd: f64,
    pub reason: &'static str,
    pub quote_observed_at_epoch: f64,
    pub depth_usd: f64,
    pub spread_bps: f64,
    pub funding_1h_bps: f64,
    pub premium_bps: f64,
}

#[derive(Clone, Copy)]
struct DepthClock {
    latest: f64,
    full: Option<f64>,
}

impl DepthClock {
    fn valid_full(self, at: f64) -> Option<f64> {
        self.full
            .filter(|t| (0.0..=HL_MAX_BOOK_STALENESS_SECONDS).contains(&(at - t)))
    }

    /// BBO pruning can move older tail levels into the first five slots.
    /// Once the underlying full snapshot expires keep just the live quote
    /// until another L2 frame replaces the prefix.
    fn usable_levels(self, at: f64) -> usize {
        if at - self.latest > HL_MAX_BOOK_STALENESS_SECONDS
            || self
                .full
                .is_some_and(|t| at - t > HL_MAX_BOOK_STALENESS_SECONDS)
        {
            1
        } else if self.full.is_none() {
            5
        } else {
            20
        }
    }
}

pub struct HlPerpStore {
    pub books: RwLock<HashMap<String, HlBookSnapshot>>,
    // Time of the last L2 snapshot or explicit withdrawal. After a withdrawal
    // the book is absent and only strictly newer L2 depth can repopulate it.
    depth_epoch: RwLock<HashMap<String, DepthClock>>,
    book_ewma: RwLock<HashMap<String, (f64, f64, f64)>>,
    pub ctxs: RwLock<HashMap<String, HlCoinCtx>>,
    pub bars_5m: RwLock<HashMap<String, VecDeque<HlCandleBar>>>,
    pub bars_15m: RwLock<HashMap<String, VecDeque<HlCandleBar>>>,
    premium_ring_72h: Mutex<HashMap<String, VecDeque<(i64, f64)>>>,
    /// Dedicated hourly settled `:00:00Z` `fundingHistory` ring (`(sec, prem_bps)` sorted by `sec`,
    /// capped at `96` entries) for `V10.4.0` `JKL94-P80-APRM70`, isolated from `Signal 2B`'s `5m`
    /// instantaneous `premium_ring_72h`.
    pub settled_funding_72h: RwLock<HashMap<String, Vec<(i64, f64)>>>,
    /// Dedicated hourly settled `:00:00Z` `fundingHistory` `fundingRate` ring
    /// (`(sec, funding_rate_bps)` sorted by `sec`, capped at `96` entries) for `V10.13.0`
    /// `fb1c_o1` & `f_disp_o1`, populated from the exact same `/info` `fundingHistory` response.
    pub settled_funding_rate_72h: RwLock<HashMap<String, Vec<(i64, f64)>>>,
    watermarks: Mutex<HlEvalWatermarks>,
    warmup_ready: std::sync::atomic::AtomicBool,
    o1_stack_version: std::sync::atomic::AtomicU8,
}

impl Default for HlPerpStore {
    fn default() -> Self {
        Self::new()
    }
}

impl HlPerpStore {
    pub fn new() -> Self {
        Self {
            books: RwLock::new(HashMap::new()),
            depth_epoch: RwLock::new(HashMap::new()),
            book_ewma: RwLock::new(HashMap::new()),
            ctxs: RwLock::new(HashMap::new()),
            bars_5m: RwLock::new(HashMap::new()),
            bars_15m: RwLock::new(HashMap::new()),
            premium_ring_72h: Mutex::new(HashMap::new()),
            settled_funding_72h: RwLock::new(HashMap::new()),
            settled_funding_rate_72h: RwLock::new(HashMap::new()),
            watermarks: Mutex::new(HlEvalWatermarks::default()),
            warmup_ready: std::sync::atomic::AtomicBool::new(true),
            o1_stack_version: std::sync::atomic::AtomicU8::new(HlO1StackVersion::V1015Ramp as u8),
        }
    }

    pub fn set_o1_stack_version(&self, ver: HlO1StackVersion) {
        self.o1_stack_version
            .store(ver as u8, std::sync::atomic::Ordering::Release);
    }

    pub fn o1_stack_version(&self) -> HlO1StackVersion {
        HlO1StackVersion::from_u8(
            self.o1_stack_version
                .load(std::sync::atomic::Ordering::Acquire),
        )
    }

    pub fn set_warmup_ready(&self, ready: bool) {
        self.warmup_ready
            .store(ready, std::sync::atomic::Ordering::Release);
    }

    pub fn is_warmup_ready(&self) -> bool {
        self.warmup_ready.load(std::sync::atomic::Ordering::Acquire)
    }

    pub fn seed_premium_history(&self, coin: &str, samples: &[(i64, f64)]) {
        if coin.is_empty() || samples.is_empty() {
            return;
        }
        if let Ok(mut ring_map) = self.premium_ring_72h.lock() {
            let dq = ring_map.entry(coin.to_string()).or_default();
            let mut merged: Vec<(i64, f64)> = dq
                .iter()
                .copied()
                .chain(
                    samples
                        .iter()
                        .copied()
                        .filter(|&(sec, p)| sec > 0 && p.is_finite()),
                )
                .collect();
            merged.sort_by_key(|&(t, _)| t);
            dq.clear();
            for (sec, prem_bps) in merged {
                if dq.back().is_none_or(|&(last_t, _)| sec - last_t >= 300) {
                    dq.push_back((sec, prem_bps));
                }
            }
            while dq.len() > 864 {
                dq.pop_front();
            }
        }
    }

    pub fn upsert_settled_funding_history(&self, coin: &str, samples: &[(i64, f64)]) {
        if coin.is_empty() || samples.is_empty() {
            return;
        }
        if let Ok(mut map) = self.settled_funding_72h.write() {
            let rows = map.entry(coin.to_string()).or_default();
            for &(sec, prem_bps) in samples {
                if sec <= 0 || !prem_bps.is_finite() {
                    continue;
                }
                match rows.binary_search_by_key(&sec, |&(t, _)| t) {
                    Ok(idx) => rows[idx] = (sec, prem_bps),
                    Err(idx) => rows.insert(idx, (sec, prem_bps)),
                }
            }
            if rows.len() > 96 {
                let drop_n = rows.len() - 96;
                rows.drain(0..drop_n);
            }
        }
    }

    /// Count how many universe coins currently hold at least `min_rows` causal hourly
    /// `(ts_s, premium_bps)` entries in `settled_funding_72h` (`>= 71` required by `V10.4.2`).
    pub fn settled_funding_ready_coin_count(&self, min_rows: usize) -> usize {
        let Ok(map) = self.settled_funding_72h.read() else {
            return 0;
        };
        HL_PERP_UNIVERSE
            .iter()
            .filter(|&&c| map.get(c).is_some_and(|rows| rows.len() >= min_rows))
            .count()
    }

    pub fn upsert_settled_funding_rate_history(&self, coin: &str, samples: &[(i64, f64)]) {
        if coin.is_empty() || samples.is_empty() {
            return;
        }
        if let Ok(mut map) = self.settled_funding_rate_72h.write() {
            let rows = map.entry(coin.to_string()).or_default();
            for &(sec, rate_bps) in samples {
                if sec <= 0 || !rate_bps.is_finite() {
                    continue;
                }
                match rows.binary_search_by_key(&sec, |&(t, _)| t) {
                    Ok(idx) => rows[idx] = (sec, rate_bps),
                    Err(idx) => rows.insert(idx, (sec, rate_bps)),
                }
            }
            if rows.len() > 96 {
                let drop_n = rows.len() - 96;
                rows.drain(0..drop_n);
            }
        }
    }

    /// Count how many universe coins currently hold at least `min_rows` causal hourly
    /// `(ts_s, funding_rate_bps)` entries in `settled_funding_rate_72h` (`>= 72` for `V10.13.0`).
    pub fn settled_funding_rate_ready_coin_count(&self, min_rows: usize) -> usize {
        let Ok(map) = self.settled_funding_rate_72h.read() else {
            return 0;
        };
        HL_PERP_UNIVERSE
            .iter()
            .filter(|&&c| map.get(c).is_some_and(|rows| rows.len() >= min_rows))
            .count()
    }

    /// Compare each scheduled coin with both settled rings. Old rows for a
    /// delisted coin cannot make up for a new market's missing history.
    pub(crate) fn needs_funding_backfill(&self, markets: &[&str], required: usize) -> bool {
        [&self.settled_funding_72h, &self.settled_funding_rate_72h]
            .iter()
            .any(|ring| {
                let Ok(rows) = ring.read() else { return true };
                markets.iter().any(|&coin| {
                    rows.get(coin)
                        .is_none_or(|history| history.len() < required)
                })
            })
    }

    /// Self-heal `premium_ring_72h` (`Signal 2B` 72h z-score) if startup warmup was
    /// rate-limited and left `< 16` samples in the ring after 1-2 live `update_coin_ctx` ticks:
    /// merges historical `72h` samples with any newer live ticks in sorted `>= 300s`-spaced order.
    pub fn backfill_premium_ring_if_sparse(&self, coin: &str, samples: &[(i64, f64)]) {
        if coin.is_empty() || samples.is_empty() {
            return;
        }
        if let Ok(mut ring_map) = self.premium_ring_72h.lock() {
            let dq = ring_map.entry(coin.to_string()).or_default();
            if dq.len() >= 16 {
                return;
            }
            let mut merged: Vec<(i64, f64)> = dq
                .iter()
                .copied()
                .chain(
                    samples
                        .iter()
                        .copied()
                        .filter(|&(sec, p)| sec > 0 && p.is_finite()),
                )
                .collect();
            merged.sort_by_key(|&(t, _)| t);
            dq.clear();
            for (sec, prem_bps) in merged {
                if dq.back().is_none_or(|&(last_t, _)| sec - last_t >= 300) {
                    dq.push_back((sec, prem_bps));
                }
            }
            while dq.len() > 864 {
                dq.pop_front();
            }
        }
    }

    /// Explicit snapshots also support independent historical replay scenarios.
    pub fn update_book(&self, snap: HlBookSnapshot) {
        self.store_book(snap, false);
    }

    /// A delayed depth frame must not roll back a newer BBO or rewind the EWMA.
    pub(crate) fn try_update_book(&self, snap: HlBookSnapshot) -> bool {
        self.store_book(snap, true)
    }

    /// A venue can explicitly withdraw either side. Forget the cached prices
    /// but retain the exchange timestamp to reject delayed depth and BBOs.
    pub(crate) fn withdraw_book(&self, coin: &str, observed: f64) {
        let Ok(mut books) = self.books.write() else {
            return;
        };
        let Ok(mut clock) = self.depth_epoch.write() else {
            return;
        };
        if books
            .get(coin)
            .is_some_and(|b| b.updated_at_epoch > observed)
            || clock.get(coin).is_some_and(|t| t.latest > observed)
        {
            return;
        }
        books.remove(coin);
        clock.insert(
            coin.to_owned(),
            DepthClock {
                latest: observed,
                full: None,
            },
        );
    }

    fn store_book(&self, mut snap: HlBookSnapshot, require_monotone: bool) -> bool {
        if snap.coin.is_empty()
            || snap.mid_px <= 0.0
            || !snap.mid_px.is_finite()
            || !snap.updated_at_epoch.is_finite()
        {
            return false;
        }
        let Ok(mut books) = self.books.write() else {
            return false;
        };
        let Ok(mut clock) = self.depth_epoch.write() else {
            return false;
        };
        if require_monotone {
            let delayed = match books.get(&snap.coin) {
                Some(book) => book.updated_at_epoch > snap.updated_at_epoch,
                None => clock
                    .get(&snap.coin)
                    .is_some_and(|t| t.latest >= snap.updated_at_epoch),
            };
            if delayed {
                return false;
            }
        }
        let last = clock.get(&snap.coin).copied();
        let at = snap.updated_at_epoch;
        // The fast subscription supplies five levels, the ordinary one up to
        // twenty. Neither carries a subscription ID. A fresh five-level prefix
        // replaces the previous five levels, never their combined quantities.
        let full = if require_monotone && snap.bids.len() == 5 && snap.asks.len() == 5 {
            let full = last.and_then(|c| c.valid_full(at));
            if let Some(prev) = books.get(&snap.coin).filter(|_| full.is_some()) {
                depth::extend_prefix(&mut snap.bids, &prev.bids, false);
                depth::extend_prefix(&mut snap.asks, &prev.asks, true);
            }
            full
        } else {
            Some(at)
        };
        let duplicate = require_monotone && last.is_some_and(|c| c.latest == at);
        if !duplicate
            && snap.spread_bps.is_finite()
            && snap.spread_bps > 0.0
            && snap.obi_5.is_finite()
        {
            if let Ok(mut ewma_map) = self.book_ewma.write() {
                let next = match ewma_map.get(&snap.coin).copied() {
                    Some((prev_spr, prev_obi, prev_t))
                        if (0.0..=HL_MAX_BOOK_STALENESS_SECONDS)
                            .contains(&(snap.updated_at_epoch - prev_t)) =>
                    {
                        (
                            0.20 * snap.spread_bps + 0.80 * prev_spr,
                            0.25 * snap.obi_5 + 0.75 * prev_obi,
                            snap.updated_at_epoch,
                        )
                    }
                    _ => (snap.spread_bps, snap.obi_5, snap.updated_at_epoch),
                };
                ewma_map.insert(snap.coin.clone(), next);
            }
        }
        clock.insert(snap.coin.clone(), DepthClock { latest: at, full });
        books.insert(snap.coin.clone(), snap);
        true
    }

    /// Splice a real-time `~8 Hz` Hyperliquid WS `bbo` top-of-book quote onto the latest
    /// fresh 20-level `l2Book` snapshot without double-counting replaced L1 quotes or
    /// retaining crossed deeper levels, keeping resting Maker-TP, `23:44Z` EOD Maker
    /// pre-quote, and stop-ratchet evaluations accurate at `~125 ms` resolution.
    pub fn update_bbo(&self, bbo: HlBboQuote) -> bool {
        if bbo.coin.is_empty()
            || !bbo.bid_px.is_finite()
            || !bbo.bid_sz.is_finite()
            || !bbo.ask_px.is_finite()
            || !bbo.ask_sz.is_finite()
            || !bbo.updated_at_epoch.is_finite()
            || bbo.bid_px <= 0.0
            || bbo.bid_sz <= 0.0
            || bbo.ask_px <= bbo.bid_px
            || bbo.ask_sz <= 0.0
        {
            return false;
        }
        let Ok(mut map) = self.books.write() else {
            return false;
        };
        let depth = self
            .depth_epoch
            .read()
            .ok()
            .and_then(|m| m.get(&bbo.coin).copied());
        let Some(depth) = depth.filter(|t| {
            (-0.5..=HL_MAX_BOOK_STALENESS_SECONDS).contains(&(bbo.updated_at_epoch - t.latest))
        }) else {
            return false;
        };
        let depth_limit = depth.usable_levels(bbo.updated_at_epoch);
        let Some(prev) = map.get(&bbo.coin) else {
            return false;
        };
        if bbo.updated_at_epoch < prev.updated_at_epoch {
            return false;
        }
        let prev_best_bid = prev
            .bids
            .first()
            .map(|x| x.0)
            .filter(|p| p.is_finite() && *p > 0.0)
            .unwrap_or(bbo.bid_px);
        let prev_best_ask = prev
            .asks
            .first()
            .map(|x| x.0)
            .filter(|p| p.is_finite() && *p > 0.0)
            .unwrap_or(bbo.ask_px);
        // When `bbo` jumps >25 bps away from `prev` L1 before the next 20-level `l2Book` frame
        // arrives (e.g., a -145 bps flash move), shift uncrossed retreating deeper levels
        // proportionally by `bbo_px / prev_l1_px` so stale pre-move levels never fabricate a
        // >100 bps vacuum chasm; preserve exact price ticks on normal <=25 bps micro-steps.
        let bid_shift = if bbo.bid_px > prev_best_bid * 1.0025 {
            bbo.bid_px / prev_best_bid
        } else {
            1.0
        };
        let ask_shift = if bbo.ask_px < prev_best_ask * 0.9975 {
            bbo.ask_px / prev_best_ask
        } else {
            1.0
        };
        let mut bids = Vec::with_capacity(prev.bids.len().clamp(1, 20));
        bids.push((bbo.bid_px, bbo.bid_sz));
        bids.extend(
            prev.bids
                .iter()
                .take(depth_limit)
                .skip(1)
                .map(|&(px, sz)| (px * bid_shift, sz))
                .filter(|&(px, _)| px < bbo.bid_px)
                .take(19),
        );
        let mut asks = Vec::with_capacity(prev.asks.len().clamp(1, 20));
        asks.push((bbo.ask_px, bbo.ask_sz));
        asks.extend(
            prev.asks
                .iter()
                .take(depth_limit)
                .skip(1)
                .map(|&(px, sz)| (px * ask_shift, sz))
                .filter(|&(px, _)| px > bbo.ask_px)
                .take(19),
        );
        let mid_px = 0.5 * (bbo.bid_px + bbo.ask_px);
        let half_spread_px = 0.5 * (bbo.ask_px - bbo.bid_px);
        let spread_bps = ((bbo.ask_px - bbo.bid_px) / mid_px) * 10_000.0;
        let bid5: f64 = bids.iter().take(5).map(|(p, s)| p * s).sum();
        let ask5: f64 = asks.iter().take(5).map(|(p, s)| p * s).sum();
        let top5_depth_usd = bid5 + ask5;
        let obi_5 = if bids.len() >= 5 && asks.len() >= 5 && top5_depth_usd > 0.0 {
            (bid5 - ask5) / top5_depth_usd
        } else {
            prev.obi_5
        };
        let next = HlBookSnapshot {
            coin: bbo.coin.clone(),
            bids,
            asks,
            updated_at_epoch: bbo.updated_at_epoch,
            mid_px,
            spread_bps,
            half_spread_px,
            top5_depth_usd,
            obi_5,
        };
        map.insert(bbo.coin, next);
        true
    }

    pub fn update_coin_ctx(&self, ctx: HlCoinCtx) {
        if ctx.coin.is_empty() {
            return;
        }
        self.record_instant_premium(&ctx);
        if let Ok(mut map) = self.ctxs.write() {
            map.insert(ctx.coin.clone(), ctx);
        }
    }

    /// Apply a complete, aligned metaAndAssetCtxs response as a single
    /// generation. A symbol removed by the venue must not retain an old quote
    /// context and appear eligible for new entries.
    pub(crate) fn replace_venue_contexts(&self, contexts: Vec<HlCoinCtx>) {
        let mut next = HashMap::with_capacity(contexts.len());
        for ctx in contexts {
            self.record_instant_premium(&ctx);
            next.insert(ctx.coin.clone(), ctx);
        }
        if let Ok(mut map) = self.ctxs.write() {
            *map = next;
        }
    }

    /// Listed CS18 markets in feed order, or None before the first catalog.
    /// The scanner and feature calculations retain the full CS18 universe.
    pub fn feed_markets(&self) -> Option<Vec<&'static str>> {
        let contexts = self.ctxs.read().ok()?;
        if contexts.is_empty() {
            return None;
        }
        Some(
            HL_PERP_UNIVERSE
                .iter()
                .copied()
                .filter(|&coin| contexts.get(coin).is_some_and(|ctx| !ctx.is_delisted))
                .collect(),
        )
    }

    fn record_instant_premium(&self, ctx: &HlCoinCtx) {
        let sec = ctx.updated_at_epoch.floor() as i64;
        if ctx.premium_bps.is_finite() && sec > 0 {
            if let Ok(mut ring_map) = self.premium_ring_72h.lock() {
                let dq = ring_map.entry(ctx.coin.clone()).or_default();
                if dq.back().is_none_or(|&(last_t, _)| sec - last_t >= 300) {
                    dq.push_back((sec, ctx.premium_bps));
                    while dq.len() > 864 {
                        dq.pop_front();
                    }
                }
            }
        }
    }

    pub fn upsert_candles(&self, coin: &str, is_15m: bool, incoming: &[HlCandleBar]) {
        if coin.is_empty() || incoming.is_empty() {
            return;
        }
        self.upsert_candles_batch(is_15m, &[(coin, incoming)]);
    }

    /// Atomically commit closed candle batches for multiple coins under a single write lock so
    /// concurrent WS/heartbeat ticks can never observe leader bars (`BTC`/`SOL`) at `bar_t`
    /// before follower/altcoin bars at `bar_t` are visible.
    pub fn upsert_candles_batch(&self, is_15m: bool, batch: &[(&str, &[HlCandleBar])]) {
        if batch.is_empty() {
            return;
        }
        let lock = if is_15m {
            &self.bars_15m
        } else {
            &self.bars_5m
        };
        let cap = if is_15m { 1_520 } else { 380 };
        let Ok(mut map) = lock.write() else {
            return;
        };
        for &(coin, incoming) in batch {
            if coin.is_empty() || incoming.is_empty() {
                continue;
            }
            let dq = map.entry(coin.to_string()).or_default();
            for &bar in incoming {
                if bar.open_sec <= 0
                    || !bar.open.is_finite()
                    || !bar.high.is_finite()
                    || !bar.low.is_finite()
                    || !bar.close.is_finite()
                    || bar.open <= 0.0
                    || bar.low <= 0.0
                    || bar.high < bar.low
                {
                    continue;
                }
                if let Some(back) = dq.back_mut() {
                    if back.open_sec == bar.open_sec {
                        *back = bar;
                        continue;
                    }
                    if bar.open_sec < back.open_sec {
                        if let Ok(idx) = dq.binary_search_by_key(&bar.open_sec, |b| b.open_sec) {
                            dq[idx] = bar;
                        }
                        continue;
                    }
                }
                dq.push_back(bar);
            }
            while dq.len() > cap {
                dq.pop_front();
            }
        }
    }

    pub fn seed_startup_watermarks(&self, now_epoch: f64) {
        let now_sec = now_epoch.floor() as i64;
        if now_sec <= 0 {
            return;
        }
        let closed_5m_open = ((now_sec / 300) - 1) * 300;
        let closed_15m_open = ((now_sec / 900) - 1) * 900;
        let mut init_dir = 0;
        if let Ok(bars5) = self.bars_5m.read() {
            if let (Some(btc_b), Some(sol_b)) = (bars5.get("BTC"), bars5.get("SOL")) {
                let btc_cl = closed_prefix(btc_b, closed_5m_open);
                let sol_cl = closed_prefix(sol_b, closed_5m_open);
                if let (Some(lb), Some(ls)) = (btc_cl.last(), sol_cl.last()) {
                    let common = lb.open_sec.min(ls.open_sec);
                    if let Some((dir, _, _, _, _)) =
                        compute_leader_impulse(&btc_cl, &sol_cl, common)
                    {
                        init_dir = dir;
                    }
                }
            }
        }
        if let Ok(mut wm) = self.watermarks.lock() {
            wm.last_sleeve_a_bar_open = closed_5m_open;
            wm.last_sleeve_b_bar_open = closed_15m_open;
            wm.prev_lead_signal_dir = init_dir;
        }
    }

    pub fn premium_zscore(&self, coin: &str, cur_prem_bps: f64) -> f64 {
        let Ok(ring_map) = self.premium_ring_72h.lock() else {
            return 0.0;
        };
        let Some(dq) = ring_map.get(coin) else {
            return 0.0;
        };
        if dq.len() < 16 {
            return 0.0;
        }
        let n = dq.len() as f64;
        let mean = dq.iter().map(|(_, p)| *p).sum::<f64>() / n;
        let var = dq.iter().map(|(_, p)| (p - mean).powi(2)).sum::<f64>() / n;
        let sd = var.sqrt().max(0.75);
        (cur_prem_bps - mean) / sd
    }

    /// Only for an explicitly fresh ledger configured through the two-step API.
    pub(crate) fn initialize_equity_peak(&self, capital: f64) {
        self.watermarks
            .lock()
            .expect("watermark lock poisoned")
            .peak_trading_equity_usd = capital;
    }

    /// Seed `peak_trading_equity_usd` on startup from persisted ledger / equity history so the
    /// `0.94` drawdown circuit-breaker remains invariant across daemon restarts.
    pub fn seed_peak_trading_equity(&self, peak_usd: f64) {
        if !peak_usd.is_finite() || peak_usd <= 0.0 {
            return;
        }
        if let Ok(mut wm) = self.watermarks.lock() {
            wm.peak_trading_equity_usd = wm.peak_trading_equity_usd.max(peak_usd);
        }
    }

    /// Compute `(total_notional_scale, dd_guard_active)` relative to the `$10,000` `1.0x`
    /// reference block (`HL_SLEEVE_A_BASE_NOTIONAL_USD = $2,400`, `HL_SLEEVE_B_BASE_NOTIONAL_USD = $1,800`),
    /// applying `HL_RISK_SCALE_MULT = 2.50x`, proportional equity compounding, and Moreira & Muir (2017)
    /// `0.94` peak-equity drawdown damping (`* 0.75`).
    pub fn compute_sizing_scale(
        &self,
        trading_equity_usd: f64,
        initial_capital_usd: f64,
        update_peak: bool,
    ) -> (f64, bool) {
        let is_canary_cap = initial_capital_usd.is_finite()
            && (HL_CANARY_MIN_CAPITAL_USD..5_000.0).contains(&initial_capital_usd);
        // Preserve the V10.15 standard-tier drawdown reference. Only the
        // canary branch supports a lower reference than $10k.
        let base_cap = if is_canary_cap
            || (initial_capital_usd.is_finite() && initial_capital_usd >= HL_REFERENCE_EQUITY_USD)
        {
            initial_capital_usd
        } else {
            HL_REFERENCE_EQUITY_USD
        };
        let eq = if trading_equity_usd.is_finite() && trading_equity_usd > 0.0 {
            trading_equity_usd
        } else {
            base_cap
        };
        let peak = if let Ok(mut wm) = self.watermarks.lock() {
            if update_peak {
                wm.peak_trading_equity_usd = wm.peak_trading_equity_usd.max(eq).max(base_cap);
            }
            wm.peak_trading_equity_usd.max(eq).max(base_cap)
        } else {
            eq.max(base_cap)
        };
        let dd_upper = HL_DD_GUARD_THRESHOLD + HL_DD_GUARD_COLLAR_WIDTH.max(0.0);
        let dd_guard_active = eq < dd_upper * peak;
        let damp = if HL_DD_GUARD_COLLAR_WIDTH > 0.0 {
            let u_dd = ((eq / peak.max(1e-12) - HL_DD_GUARD_THRESHOLD) / HL_DD_GUARD_COLLAR_WIDTH)
                .clamp(0.0, 1.0);
            HL_DD_GUARD_DAMPING + (1.0 - HL_DD_GUARD_DAMPING) * u_dd
        } else if eq < HL_DD_GUARD_THRESHOLD * peak {
            HL_DD_GUARD_DAMPING
        } else {
            1.0
        };
        let min_eq_units = if is_canary_cap { 0.01 } else { 0.50 };
        let eq_units = (eq / HL_REFERENCE_EQUITY_USD).clamp(min_eq_units, 50.0);
        (HL_RISK_SCALE_MULT * eq_units * damp, dd_guard_active)
    }

    /// Evaluate both validated Hyperliquid sleeves (`Sleeve A` on closed `5m` bars and
    /// `Sleeve B` on closed `15m` bars) at `$10,000` `1.0x` reference sizing (unit-test baseline).
    pub fn evaluate_entry_signals(
        &self,
        now_epoch: f64,
        open_positions: &std::collections::BTreeMap<String, HftPosition>,
        cooldowns: &std::collections::BTreeMap<String, f64>,
    ) -> Vec<HlCandidateSignal> {
        self.evaluate_entry_signals_internal(now_epoch, 1.0, false, open_positions, cooldowns)
    }

    /// Evaluate both validated Hyperliquid sleeves scaled dynamically for live capital
    /// (`$50,000.00` base, `2.50x` isolated margin efficiency, `0.94` drawdown-guarded compounding,
    /// and Admati–Pfleiderer `AP-3TIER` UTC session-liquidity risk weights on `Sleeve B`).
    pub fn evaluate_entry_signals_scaled(
        &self,
        now_epoch: f64,
        trading_equity_usd: f64,
        initial_capital_usd: f64,
        open_positions: &std::collections::BTreeMap<String, HftPosition>,
        cooldowns: &std::collections::BTreeMap<String, f64>,
    ) -> Vec<HlCandidateSignal> {
        let (scale, _) = self.compute_sizing_scale(trading_equity_usd, initial_capital_usd, true);
        self.evaluate_entry_signals_internal(now_epoch, scale, true, open_positions, cooldowns)
    }

    fn evaluate_entry_signals_internal(
        &self,
        now_epoch: f64,
        sizing_scale: f64,
        apply_session_weights: bool,
        open_positions: &std::collections::BTreeMap<String, HftPosition>,
        cooldowns: &std::collections::BTreeMap<String, f64>,
    ) -> Vec<HlCandidateSignal> {
        let mut out = Vec::new();
        let now_sec = now_epoch.floor() as i64;
        if now_sec <= 0 || !self.is_warmup_ready() {
            return out;
        }

        let open_sleeve_a = open_positions
            .values()
            .filter(|p| p.strategy_id == STRATEGY_SLEEVE_A)
            .count();
        let open_sleeve_b = open_positions
            .values()
            .filter(|p| p.strategy_id == STRATEGY_SLEEVE_B)
            .count();
        let open_sleeve_c = open_positions
            .values()
            .filter(|p| p.strategy_id == STRATEGY_SLEEVE_C)
            .count();

        let held_coins: std::collections::HashSet<String> = open_positions
            .values()
            .filter(|p| p.chain == "hyperliquid")
            .map(|p| p.symbol.clone())
            .collect();

        let books = self.books.read().expect("hl books lock");
        let book_ewma = self.book_ewma.read().expect("hl book ewma lock");
        let ctxs = self.ctxs.read().expect("hl ctxs lock");
        let fresh_books = books.values().filter(|b| b.is_fresh_at(now_epoch)).count();
        let min_fresh_for_latch = if now_sec.rem_euclid(300) < 20 {
            ((ctxs.len() * 2) / 3).max(3)
        } else {
            3
        };
        if fresh_books < min_fresh_for_latch {
            return out;
        }
        let eff_book_metrics = |coin: &str, bk: &HlBookSnapshot| -> (f64, f64) {
            book_ewma
                .get(coin)
                .filter(|&&(_, _, ts)| {
                    (0.0..=HL_MAX_BOOK_STALENESS_SECONDS).contains(&(now_epoch - ts))
                })
                .map_or((bk.spread_bps, bk.obi_5), |&(spr, obi, _)| (spr, obi))
        };
        let bars5 = self.bars_5m.read().expect("hl 5m lock");
        let bars15 = self.bars_15m.read().expect("hl 15m lock");
        let mut wm = self.watermarks.lock().expect("hl watermark lock");

        // ---------------------------------------------------------------------
        // SLEEVE A (`5m` Clock): Synchronized `BTC` + `SOL` 15m Impulse -> Beta Followers
        // ---------------------------------------------------------------------
        let closed_5m_open = ((now_sec / 300) - 1) * 300;
        if let (Some(btc_b), Some(sol_b)) = (bars5.get("BTC"), bars5.get("SOL")) {
            let btc_cl = closed_prefix(btc_b, closed_5m_open);
            let sol_cl = closed_prefix(sol_b, closed_5m_open);
            if let (Some(last_btc), Some(last_sol)) = (btc_cl.last(), sol_cl.last()) {
                let latest_common = last_btc.open_sec.min(last_sol.open_sec);
                let warm_5m = bars5.values().filter(|dq| dq.len() >= 292).count();
                let synced_5m = bars5
                    .values()
                    .filter(|dq| {
                        dq.len() >= 292
                            && dq
                                .iter()
                                .rev()
                                .find(|b| b.open_sec <= latest_common)
                                .is_some_and(|b| b.open_sec == latest_common)
                    })
                    .count();
                let quorum_5m_ok = if now_sec - (latest_common + 300) < 20 {
                    synced_5m >= ((warm_5m * 3) / 4).max(2)
                } else {
                    synced_5m >= 2
                };
                if latest_common > wm.last_sleeve_a_bar_open
                    && closed_5m_open - latest_common <= 300
                    && btc_cl.len() >= 292
                    && sol_cl.len() >= 292
                    && quorum_5m_ok
                {
                    wm.last_sleeve_a_bar_open = latest_common;
                    if let Some((lead_dir, r_lead_15m, z_lead, passes_g1, r_hist_lead)) =
                        compute_leader_impulse(&btc_cl, &sol_cl, latest_common)
                    {
                        let is_fresh_impulse = lead_dir != wm.prev_lead_signal_dir;
                        // Latch direction at |z_lead| >= 2.2 BEFORE checking the G1 climax /
                        // range / hammer-wick quality gate so an overextended waterfall decaying
                        // on the next 5m bar cannot masquerade as a fresh early impulse.
                        wm.prev_lead_signal_dir = lead_dir;
                        if is_fresh_impulse && passes_g1 && open_sleeve_a < 2 {
                            let side = if lead_dir > 0 {
                                PerpSide::Long
                            } else {
                                PerpSide::Short
                            };
                            let v1013_sa_map = if apply_session_weights {
                                let tc_15m_snap = ((latest_common + 300).div_euclid(900)) * 900;
                                let empty_fh: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
                                let rate_guard = self.settled_funding_rate_72h.read().ok();
                                let prem_guard = self.settled_funding_72h.read().ok();
                                compute_v1014_o1_72h_from_deques(
                                    &bars15,
                                    rate_guard.as_deref().unwrap_or(&empty_fh),
                                    prem_guard.as_deref().unwrap_or(&empty_fh),
                                    tc_15m_snap,
                                )
                            } else {
                                HashMap::new()
                            };
                            let mut a_cands = Vec::new();
                            for &coin in HL_PERP_UNIVERSE {
                                if matches!(coin, "BTC" | "SOL") || held_coins.contains(coin) {
                                    continue;
                                }
                                let tok_key = hl_token_key(coin);
                                if cooldowns.get(&tok_key).is_some_and(|&exp| now_epoch < exp) {
                                    continue;
                                }
                                let Some(book) = books.get(coin) else {
                                    continue;
                                };
                                let (eff_spr, eff_obi) = eff_book_metrics(coin, book);
                                if !book.is_fresh_at(now_epoch)
                                    || eff_spr > 12.0
                                    || book.spread_bps > 18.0
                                    || side.sign() * eff_obi < -0.65
                                {
                                    continue;
                                }
                                let Some(ctx) = ctxs.get(coin) else {
                                    continue;
                                };
                                if ctx.is_delisted || ctx.day_ntl_vlm < HL_MIN_24H_VOLUME_USD {
                                    continue;
                                }
                                // Signal 2B Funding / Basis Crowding Veto
                                let z_prem = self.premium_zscore(coin, ctx.premium_bps);
                                if !passes_signal_2b_veto(
                                    side,
                                    ctx.funding_1h,
                                    ctx.premium_bps,
                                    z_prem,
                                ) {
                                    continue;
                                }
                                let Some(f_dq) = bars5.get(coin) else {
                                    continue;
                                };
                                let f_cl = closed_prefix(f_dq, latest_common);
                                if f_cl.len() < 292
                                    || f_cl.last().is_none_or(|b| b.open_sec != latest_common)
                                {
                                    continue;
                                }
                                let Some((
                                    beta_trim,
                                    r2_raw,
                                    atr_pct,
                                    sigma_5m,
                                    r_f_15m,
                                    rebound_15m,
                                    peak_move_15m,
                                )) = compute_follower_stats(&f_cl, &r_hist_lead, side)
                                else {
                                    continue;
                                };
                                // Require genuine 24h factor coupling (`R^2 >= 0.55`),
                                // 95%-trimmed `beta >= 1.08`, bounded `[29, 150] bps` lag, AND
                                // G2 un-moved follower verification (`rebound_15m <= 40 bps` and
                                // `peak_move_15m < |beta * r_lead_15m|`) so followers that already
                                // wicked & bounced intra-bar cannot masquerade as lagging.
                                let pred_move = (beta_trim * r_lead_15m).abs();
                                if beta_trim < 1.08
                                    || r2_raw < 0.55
                                    || rebound_15m > 0.0040
                                    || peak_move_15m >= pred_move
                                {
                                    continue;
                                }
                                let gap = side.sign() * (beta_trim * r_lead_15m - r_f_15m);
                                if !(0.0029..=0.0150).contains(&gap) {
                                    continue;
                                }
                                let sl_dist = (3.0 * atr_pct).clamp(0.0085, 0.0250);
                                let tp_dist = (5.4 * atr_pct).clamp(0.0150, 0.0520);
                                let rank_score = (78.0
                                    + (gap / sigma_5m.max(0.0005)) * 3.5
                                    + z_lead.abs() * 2.0)
                                    .clamp(75.0, 99.5);
                                let reason = format!(
                                    "Sleeve A BTC/SOL lead-lag {} (zLead {:+.2}, beta {:.2}, R2 {:.2}, lag {:+.0}bps, fund {:+.2}bp/h)",
                                    side.as_str(),
                                    side.sign() * z_lead.abs(),
                                    beta_trim,
                                    r2_raw,
                                    gap * 10_000.0,
                                    ctx.funding_1h * 10_000.0
                                );
                                let pk_sa = v1013_sa_map.get(coin);
                                let sa_c18n = pk_sa.map(|p| match side {
                                    PerpSide::Long => p.c18n_o1.0,
                                    PerpSide::Short => p.c18n_o1.1,
                                });
                                let sa_fb1c = pk_sa.and_then(|p| p.fb1c_o1).map(|fb| match side {
                                    PerpSide::Long => fb.0,
                                    PerpSide::Short => fb.1,
                                });
                                let sa_clv_acc = pk_sa.map(|p| match side {
                                    PerpSide::Long => p.clv_acc12_48_o1.0,
                                    PerpSide::Short => p.clv_acc12_48_o1.1,
                                });
                                let sa_npimp =
                                    pk_sa.and_then(|p| p.n_p_imp12_72_o1).map(|pi| match side {
                                        PerpSide::Long => pi.0,
                                        PerpSide::Short => pi.1,
                                    });
                                a_cands.push((
                                    gap / sigma_5m.max(0.0005),
                                    HlCandidateSignal {
                                        strategy_id: STRATEGY_SLEEVE_A,
                                        coin: coin.to_string(),
                                        side,
                                        target_notional_usd: round2(
                                            HL_SLEEVE_A_BASE_NOTIONAL_USD * sizing_scale,
                                        ),
                                        max_loss_usd: round2(
                                            HL_SLEEVE_A_BASE_RISK_USD * sizing_scale,
                                        ),
                                        sl_dist_pct: sl_dist,
                                        tp_dist_pct: tp_dist,
                                        max_hold_seconds: 9_000.0,
                                        dynamic_band_px_usd: None,
                                        sleeve_b_whip_comb: None,
                                        sleeve_b_z4_72h: None,
                                        sleeve_b_ps_24h: None,
                                        sleeve_b_s_acc_72h: None,
                                        sleeve_b_z24_orth: None,
                                        sleeve_b_clv_orth3: None,
                                        sleeve_b_vr18_o1: None,
                                        sleeve_b_sv72_o1: None,
                                        v1013_c18n_o1: sa_c18n,
                                        v1013_fb1c_o1: sa_fb1c,
                                        v1013_kf48p_o1: pk_sa.map(|p| p.kf48p_o1),
                                        v1013_f_disp_o1: pk_sa.and_then(|p| p.f_disp_o1),
                                        v1013_brcp_o1: pk_sa.map(|p| p.brcp_o1),
                                        v1014_fp_ret_div_o1: pk_sa.and_then(|p| p.fp_ret_div_o1),
                                        v1014_part18_o1: pk_sa.map(|p| p.part18_o1),
                                        v1014_f_flip72_o1: pk_sa.and_then(|p| p.f_flip72_o1),
                                        v1014_vov72_o1: pk_sa.map(|p| p.vov72_o1),
                                        v1015_clv_acc12_48_o1: sa_clv_acc,
                                        v1015_n_tail18_72_o1: pk_sa.map(|p| p.n_tail18_72_o1),
                                        v1015_r_ac1_24_72_o1: pk_sa.map(|p| p.r_ac1_24_72_o1),
                                        v1015_n_nt_ac1_72_o1: pk_sa.map(|p| p.n_nt_ac1_72_o1),
                                        v1015_n_p_imp12_72_o1: sa_npimp,
                                        sleeve_b_is_rollover: false,
                                        score: rank_score,
                                        reason,
                                    },
                                ));
                            }
                            a_cands.sort_by(|a, b| b.0.total_cmp(&a.0));
                            for (_, sig) in a_cands.into_iter().take(2 - open_sleeve_a) {
                                out.push(sig);
                            }
                        }
                    } else {
                        wm.prev_lead_signal_dir = 0;
                    }
                }
            }
        }

        // ---------------------------------------------------------------------
        // SLEEVE B (`15m` Clock): Zarattini 00:00 UTC Noise-Area + 72h MOP + G_perp
        // ---------------------------------------------------------------------
        let closed_15m_open = ((now_sec / 900) - 1) * 900;
        if let Some(btc_15_dq) = bars15.get("BTC") {
            let btc_15 = closed_prefix(btc_15_dq, closed_15m_open);
            if let Some(last_btc_15) = btc_15.last() {
                let bar_t = last_btc_15.open_sec;
                let bar_close_sec = bar_t + 900;
                let min_of_day = ((bar_close_sec.rem_euclid(86_400)) / 60) as u32;
                let warm_15m = bars15.values().filter(|dq| dq.len() >= 672).count();
                let synced_15m = bars15
                    .values()
                    .filter(|dq| {
                        dq.len() >= 672
                            && dq
                                .iter()
                                .rev()
                                .find(|b| b.open_sec <= bar_t)
                                .is_some_and(|b| b.open_sec == bar_t)
                    })
                    .count();
                let quorum_15m_ok = if now_sec - bar_close_sec < 25 {
                    synced_15m >= ((warm_15m * 3) / 4).max(1)
                } else {
                    synced_15m >= 1
                };
                if bar_t > wm.last_sleeve_b_bar_open
                    && closed_15m_open - bar_t <= 900
                    && btc_15.len() >= 300
                    && quorum_15m_ok
                {
                    wm.last_sleeve_b_bar_open = bar_t;
                    let v1013_15m_map = if apply_session_weights
                        && (((30..1_395).contains(&min_of_day) && open_sleeve_b < 2)
                            || open_sleeve_c < 1)
                    {
                        let empty_fh: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
                        let rate_guard = self.settled_funding_rate_72h.read().ok();
                        let prem_guard = self.settled_funding_72h.read().ok();
                        compute_v1014_o1_72h_from_deques(
                            &bars15,
                            rate_guard.as_deref().unwrap_or(&empty_fh),
                            prem_guard.as_deref().unwrap_or(&empty_fh),
                            bar_close_sec,
                        )
                    } else {
                        HashMap::new()
                    };
                    // Skip 00:00-00:30 UTC anchor formation and >=23:15 UTC pre-EOD window
                    if (30..1_395).contains(&min_of_day) && open_sleeve_b < 2 {
                        let (btc_ema24, btc_ema72) = ema_pair_15m(&btc_15);
                        let btc_close = last_btc_15.close;
                        let aoib_pbd_map = if apply_session_weights {
                            compute_elpo12_n91_aoib_pbd_beta4_72h_from_deques(
                                &bars15,
                                bar_close_sec,
                            )
                        } else {
                            HashMap::new()
                        };
                        let v1050_vwhip_map = if apply_session_weights {
                            compute_v1050_v_whip_z12_24h_from_deques(&bars15, bar_close_sec)
                        } else {
                            HashMap::new()
                        };
                        let v1070_z4_map = if apply_session_weights {
                            compute_v1070_z4_72h_from_deques(&bars15, bar_close_sec)
                        } else {
                            HashMap::new()
                        };
                        let v1080_s_acc_map = if apply_session_weights {
                            compute_v1080_s_acc_72h_from_deques(&bars15, bar_close_sec)
                        } else {
                            HashMap::new()
                        };
                        let v1090_z6_z24_map = if apply_session_weights {
                            compute_v1090_z6_z24_1h_from_deques(&bars15, bar_close_sec)
                        } else {
                            HashMap::new()
                        };
                        let v1010_ws_map = if apply_session_weights {
                            compute_v1010_wick_supply_orth_24h_from_deques(&bars15, bar_close_sec)
                        } else {
                            HashMap::new()
                        };
                        let v1011_vr_clv_map = if apply_session_weights {
                            compute_v1011_vr6_clv_24h_from_deques(&bars15, bar_close_sec)
                        } else {
                            HashMap::new()
                        };
                        let v1012_o1_map = if apply_session_weights {
                            compute_v1012_vr18_sv72_72h_from_deques(&bars15, bar_close_sec)
                        } else {
                            HashMap::new()
                        };
                        let (jpa_exc_map, v1042_add_map) = if apply_session_weights {
                            if let Ok(settled_fh) = self.settled_funding_72h.read() {
                                (
                                    compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_70h_exc_from_deques(
                                        &bars15,
                                        &settled_fh,
                                        bar_close_sec,
                                    ),
                                    compute_v1042_s_add_72h_from_deques(
                                        &bars15,
                                        &settled_fh,
                                        bar_close_sec,
                                    ),
                                )
                            } else {
                                (HashMap::new(), HashMap::new())
                            }
                        } else {
                            (HashMap::new(), HashMap::new())
                        };
                        let mut b_cands = Vec::new();
                        for &coin in HL_PERP_UNIVERSE {
                            if held_coins.contains(coin) || out.iter().any(|s| s.coin == coin) {
                                continue;
                            }
                            let tok_key = hl_token_key(coin);
                            if cooldowns.get(&tok_key).is_some_and(|&exp| now_epoch < exp) {
                                continue;
                            }
                            let Some(book) = books.get(coin) else {
                                continue;
                            };
                            let (eff_spr, _) = eff_book_metrics(coin, book);
                            // Require <=3.0 bps structural EWMA CLOB spread (and <=6.0 bps instantaneous
                            // BBO) on 15m Zarattini breakouts so tick-constrained >3 bps meme books
                            // never churn 15m band whipsaws while 1-frame WS spread flickers survive.
                            if !book.is_fresh_at(now_epoch)
                                || eff_spr > 3.0
                                || book.spread_bps > 6.0
                            {
                                continue;
                            }
                            let Some(ctx) = ctxs.get(coin) else {
                                continue;
                            };
                            if ctx.is_delisted || ctx.day_ntl_vlm < HL_MIN_24H_VOLUME_USD {
                                continue;
                            }
                            let Some(c_dq) = bars15.get(coin) else {
                                continue;
                            };
                            let c_15 = closed_prefix(c_dq, bar_t);
                            if c_15.len() < 672 || c_15.last().is_none_or(|b| b.open_sec != bar_t) {
                                continue;
                            }
                            let Some((upper, lower, vwap, atr15_pct)) =
                                compute_zarattini_bands(&c_15, bar_t)
                            else {
                                continue;
                            };
                            let cur_bar = c_15[c_15.len() - 1];
                            let prev_bar = c_15[c_15.len() - 2];
                            let (ema24, ema72) = ema_pair_15m(&c_15);

                            let outer_upper = upper.max(vwap);
                            let outer_lower = lower.min(vwap);
                            let long_break = cur_bar.close > outer_upper
                                && prev_bar.close <= outer_upper
                                && cur_bar.close > ema24
                                && ema24 > ema72
                                && btc_close > btc_ema24
                                && btc_ema24 > btc_ema72
                                && ctx.premium_bps <= 6.0
                                && ctx.funding_1h <= 0.000_020;

                            let short_break = cur_bar.close < outer_lower
                                && prev_bar.close >= outer_lower
                                && cur_bar.close < ema24
                                && ema24 < ema72
                                && btc_close < btc_ema24
                                && btc_ema24 < btc_ema72
                                && ctx.premium_bps >= -5.2
                                && ctx.funding_1h >= -0.000_005;

                            if !long_break && !short_break {
                                continue;
                            }
                            let side = if long_break {
                                PerpSide::Long
                            } else {
                                PerpSide::Short
                            };
                            let band_ref = if long_break {
                                upper.min(vwap)
                            } else {
                                lower.max(vwap)
                            };
                            let pierce_bps = if long_break {
                                (cur_bar.close / outer_upper - 1.0) * 10_000.0
                            } else {
                                (1.0 - cur_bar.close / outer_lower) * 10_000.0
                            };
                            if !(10.0..=120.0).contains(&pierce_bps) {
                                // Require >=10 bps decisive break and reject >120 bps gap blow-offs
                                continue;
                            }
                            // Crabel (1990) 24h diffusive overextension ceiling (`z_ema24 <= 0.75`):
                            // 90% of multi-horizon winners launch from compressed coils near EMA24,
                            // whereas >0.75 daily-sigma extensions capture exhausted swing extremes.
                            let daily_diff_sigma = (atr15_pct * 96.0_f64.sqrt()).max(1e-6);
                            let z_ema24 =
                                (cur_bar.close / ema24.max(1e-12) - 1.0).abs() / daily_diff_sigma;
                            if z_ema24 > HL_SLEEVE_B_MAX_Z_EMA24 {
                                continue;
                            }
                            let sl_dist = (2.2 * atr15_pct).clamp(0.0090, 0.0450);
                            let tp_dist = (6.5 * atr15_pct).clamp(0.0240, 0.0850);
                            let norm_pierce = pierce_bps / (atr15_pct * 10_000.0).max(1.0);
                            let score = (80.0 + norm_pierce * 8.0).clamp(78.0, 98.5);
                            let coin_acc_10h_bps =
                                coin_ema_spread_accel_10h_bps(&c_15, side, ema24, ema72);
                            let (ps_gam_24h, lmsw_c2_24h, jkl_nc2_24h) =
                                coin_ps_lmsw_jkl_24h(&c_15);
                            let aoib_pbd_beta4_72h = aoib_pbd_map.get(coin).copied();
                            let dlnt_dglrng1h_aprm_exc_70h = jpa_exc_map.get(coin).copied();
                            let v1042_s_add_72h =
                                v1042_add_map.get(coin).map(|&(sp, sm)| match side {
                                    PerpSide::Long => sp,
                                    PerpSide::Short => sm,
                                });
                            let v1050_v_whip_z12_24h =
                                v1050_vwhip_map.get(coin).map(|&(vp, vm)| match side {
                                    PerpSide::Long => vp,
                                    PerpSide::Short => vm,
                                });
                            let v1070_z4_72h = v1070_z4_map.get(coin).map(|&(zp, zm)| match side {
                                PerpSide::Long => zp,
                                PerpSide::Short => zm,
                            });
                            let v1080_s_acc_72h =
                                v1080_s_acc_map.get(coin).map(|&(sap, sam)| match side {
                                    PerpSide::Long => sap,
                                    PerpSide::Short => sam,
                                });
                            let z24_log = (cur_bar.close.max(1e-12) / ema24.max(1e-12)).ln().abs()
                                / daily_diff_sigma;
                            let v1090_z6_z24_1h =
                                v1090_z6_z24_map
                                    .get(coin)
                                    .map(|&((z6p, z6m), (z24p, z24m))| match side {
                                        PerpSide::Long => (z6p, z24p),
                                        PerpSide::Short => (z6m, z24m),
                                    });
                            let v1010_ws_orth_adj_24h =
                                v1010_ws_map.get(coin).map(|&(wl, ws)| match side {
                                    PerpSide::Long => wl,
                                    PerpSide::Short => ws,
                                });
                            let v1011_vr6_orth_24h =
                                v1011_vr_clv_map.get(coin).map(|&(_, vro, _)| vro);
                            let v1011_clv_dir_24h = v1011_vr_clv_map
                                .get(coin)
                                .and_then(|&(_, _, clv_p)| clv_p)
                                .map(|(cl, cs)| match side {
                                    PerpSide::Long => cl,
                                    PerpSide::Short => cs,
                                });
                            let is_sharp_rollover =
                                coin_acc_10h_bps < -HL_SLEEVE_B_ROLLOVER_CUT_BPS;
                            let sleeve_b_whip_comb = if apply_session_weights && !is_sharp_rollover
                            {
                                v1042_s_add_72h.filter(|s| s.is_finite()).map(|sv| {
                                    sv + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF
                                        * v1050_v_whip_z12_24h
                                            .filter(|v| v.is_finite())
                                            .unwrap_or(0.0)
                                })
                            } else {
                                None
                            };
                            let sleeve_b_z4_72h = if apply_session_weights && !is_sharp_rollover {
                                v1070_z4_72h.filter(|z| z.is_finite())
                            } else {
                                None
                            };
                            let sleeve_b_s_acc_72h = if apply_session_weights {
                                v1080_s_acc_72h.filter(|s| s.is_finite())
                            } else {
                                None
                            };
                            let sleeve_b_ps_24h = if apply_session_weights
                                && !is_sharp_rollover
                                && ps_gam_24h.is_finite()
                            {
                                Some(ps_gam_24h)
                            } else {
                                None
                            };
                            let sleeve_b_z24_orth = if apply_session_weights && !is_sharp_rollover {
                                if let (Some((_, z24_1h)), Some(s_acc)) = (
                                    v1090_z6_z24_1h.filter(|(a, b)| a.is_finite() && b.is_finite()),
                                    sleeve_b_s_acc_72h,
                                ) {
                                    Some(
                                        z24_1h
                                            - HL_SLEEVE_B_V1090_Z24_ORTH_BETA_SACC
                                                * s_acc.clamp(
                                                    -HL_SLEEVE_B_V1090_Z24_ORTH_SACC_CLIP,
                                                    HL_SLEEVE_B_V1090_Z24_ORTH_SACC_CLIP,
                                                ),
                                    )
                                } else {
                                    None
                                }
                            } else {
                                None
                            };
                            let sleeve_b_clv_orth3 = if apply_session_weights && !is_sharp_rollover
                            {
                                if let (
                                    Some(clv_d),
                                    Some((_, ws_a)),
                                    Some((_, z24_1h)),
                                    Some(s_acc),
                                ) = (
                                    v1011_clv_dir_24h.filter(|v| v.is_finite()),
                                    v1010_ws_orth_adj_24h
                                        .filter(|(o, a)| o.is_finite() && a.is_finite()),
                                    v1090_z6_z24_1h.filter(|(a, b)| a.is_finite() && b.is_finite()),
                                    sleeve_b_s_acc_72h,
                                ) {
                                    Some(compute_v1011_clv_orth3(clv_d, ws_a, z24_1h, s_acc))
                                } else {
                                    None
                                }
                            } else {
                                None
                            };
                            let sleeve_b_vr18_o1 = if apply_session_weights && !is_sharp_rollover {
                                if let (Some(vr18_raw), Some(vro)) = (
                                    v1012_o1_map
                                        .get(coin)
                                        .and_then(|&(vr_opt, _)| vr_opt)
                                        .filter(|v| v.is_finite()),
                                    v1011_vr6_orth_24h.filter(|v| v.is_finite()),
                                ) {
                                    Some(compute_v1012_vr18_72_o1(vr18_raw, vro))
                                } else {
                                    None
                                }
                            } else {
                                None
                            };
                            let sleeve_b_sv72_o1 = if apply_session_weights && !is_sharp_rollover {
                                let sv72_raw_dir =
                                    v1012_o1_map.get(coin).map(|&(_, (sv_l, sv_s))| match side {
                                        PerpSide::Long => sv_l,
                                        PerpSide::Short => sv_s,
                                    });
                                if let (Some(sv_r), Some(co3)) = (
                                    sv72_raw_dir.filter(|v| v.is_finite()),
                                    sleeve_b_clv_orth3.filter(|v| v.is_finite()),
                                ) {
                                    Some(compute_v1012_sv72_o1(sv_r, co3))
                                } else {
                                    None
                                }
                            } else {
                                None
                            };
                            let (sb_sess_w, sb_roll_w) = if apply_session_weights {
                                let sess_w = sleeve_b_session_weight(min_of_day);
                                let roll_w = if is_sharp_rollover {
                                    HL_SLEEVE_B_ROLLOVER_DAMPING
                                } else {
                                    sleeve_b_ps_lmsw_jkl_elpo_jpa_v1012_weight(
                                        ps_gam_24h,
                                        lmsw_c2_24h,
                                        jkl_nc2_24h,
                                        aoib_pbd_beta4_72h,
                                        dlnt_dglrng1h_aprm_exc_70h,
                                        v1042_s_add_72h,
                                        v1050_v_whip_z12_24h,
                                        v1070_z4_72h,
                                        v1080_s_acc_72h,
                                        Some(z24_log),
                                        v1090_z6_z24_1h,
                                        v1010_ws_orth_adj_24h,
                                        v1011_vr6_orth_24h,
                                    )
                                };
                                (sess_w, roll_w)
                            } else {
                                (1.0, 1.0)
                            };
                            let sb_scale = sizing_scale * sb_sess_w * sb_roll_w;
                            let reason = if apply_session_weights {
                                if is_sharp_rollover {
                                    format!(
                                        "Sleeve B Zarattini 00Z {} breakout (+{:.0}bps/{:.2}ATR past band, zEMA24 {:.2}, prem {:+.1}bp, fund {:+.2}bp/h, sess {:.2}x, roll {:.2}x [{:+.0}bp/10h])",
                                        side.as_str(),
                                        pierce_bps,
                                        norm_pierce,
                                        z_ema24,
                                        ctx.premium_bps,
                                        ctx.funding_1h * 10_000.0,
                                        sb_sess_w,
                                        sb_roll_w,
                                        coin_acc_10h_bps
                                    )
                                } else if let Some(nc2) = jkl_nc2_24h {
                                    let apb_hit = aoib_pbd_beta4_72h
                                        .filter(|&b| b > HL_SLEEVE_B_AOIB_PBD_BETA_CUT);
                                    let jpa_hit = dlnt_dglrng1h_aprm_exc_70h
                                        .filter(|&b| b > HL_SLEEVE_B_DLNT_DGLRNG_APRM_EXC_CUT);
                                    let s42_hit =
                                        v1042_s_add_72h.filter(|&s| s > HL_SLEEVE_B_V1042_ADD_CUT);
                                    let mut shield_tags = String::new();
                                    if let Some(apb) = apb_hit {
                                        shield_tags.push_str(&format!(", apb {apb:+.0}"));
                                    }
                                    if let Some(jpa) = jpa_hit {
                                        shield_tags.push_str(&format!(", jpa {jpa:+.1}"));
                                    }
                                    if let Some(s42) = s42_hit {
                                        shield_tags.push_str(&format!(", s42 {s42:.1}"));
                                    }
                                    if let Some(wc) = sleeve_b_whip_comb
                                        .filter(|&w| w >= HL_SLEEVE_B_V1050_FAILED_ORB_WHIP_CUT)
                                    {
                                        shield_tags.push_str(&format!(", wc {wc:.1}"));
                                    }
                                    if let Some(z4) = sleeve_b_z4_72h
                                        .filter(|&z| z >= HL_SLEEVE_B_V1070_EHI_START)
                                    {
                                        shield_tags.push_str(&format!(", z4 {z4:.1}"));
                                    }
                                    if let Some(sacc) = v1080_s_acc_72h.filter(|&s| {
                                        s.is_finite() && -s > HL_SLEEVE_B_V1080_SACC_CUT
                                    }) {
                                        shield_tags.push_str(&format!(", acc72 {sacc:+.0}"));
                                    }
                                    if let Some((wso, wsa)) =
                                        v1010_ws_orth_adj_24h.filter(|&(o, a)| {
                                            o.is_finite()
                                                && a.is_finite()
                                                && o >= HL_SLEEVE_B_V1010_WS6_ORTH_MIN
                                                && a > HL_SLEEVE_B_V1010_WS_ADJ_CUT
                                        })
                                    {
                                        shield_tags.push_str(&format!(", ws {wsa:.3}/{wso:+.3}"));
                                    }
                                    if let Some(vro) = v1011_vr6_orth_24h.filter(|&v| {
                                        v.is_finite() && v > HL_SLEEVE_B_V1011_VR6_ORTH_CUT
                                    }) {
                                        shield_tags.push_str(&format!(", vro {vro:.3}"));
                                    }
                                    if let Some(co3) = sleeve_b_clv_orth3.filter(|&v| {
                                        v.is_finite() && v > HL_SLEEVE_B_V1011_STAGE2_CO3_CUT
                                    }) {
                                        shield_tags.push_str(&format!(", co3 {co3:+.3}"));
                                    }
                                    if let Some(vr18) = sleeve_b_vr18_o1.filter(|&v| {
                                        v.is_finite() && -v > HL_SLEEVE_B_V1012_STAGE2_VR18_CUT
                                    }) {
                                        shield_tags.push_str(&format!(", vr18 {vr18:+.3}"));
                                    }
                                    if let Some(sv72) = sleeve_b_sv72_o1.filter(|&v| {
                                        v.is_finite() && v > HL_SLEEVE_B_V1012_STAGE2_SV72_CUT
                                    }) {
                                        shield_tags.push_str(&format!(", sv72 {sv72:+.3}"));
                                    }
                                    format!(
                                        "Sleeve B Zarattini 00Z {} breakout (+{:.0}bps/{:.2}ATR past band, zEMA24 {:.2}, prem {:+.1}bp, fund {:+.2}bp/h, sess {:.2}x, ps {:.2}x [g24 {:+.2}, c2 {:+.2}, nc2 {:+.2}{}])",
                                        side.as_str(),
                                        pierce_bps,
                                        norm_pierce,
                                        z_ema24,
                                        ctx.premium_bps,
                                        ctx.funding_1h * 10_000.0,
                                        sb_sess_w,
                                        sb_roll_w,
                                        ps_gam_24h,
                                        lmsw_c2_24h,
                                        nc2,
                                        shield_tags
                                    )
                                } else {
                                    format!(
                                        "Sleeve B Zarattini 00Z {} breakout (+{:.0}bps/{:.2}ATR past band, zEMA24 {:.2}, prem {:+.1}bp, fund {:+.2}bp/h, sess {:.2}x, ps {:.2}x [g24 {:+.2}, c2 {:+.2}])",
                                        side.as_str(),
                                        pierce_bps,
                                        norm_pierce,
                                        z_ema24,
                                        ctx.premium_bps,
                                        ctx.funding_1h * 10_000.0,
                                        sb_sess_w,
                                        sb_roll_w,
                                        ps_gam_24h,
                                        lmsw_c2_24h
                                    )
                                }
                            } else {
                                format!(
                                    "Sleeve B Zarattini 00Z {} breakout (+{:.0}bps/{:.2}ATR past band, zEMA24 {:.2}, prem {:+.1}bp, fund {:+.2}bp/h)",
                                    side.as_str(),
                                    pierce_bps,
                                    norm_pierce,
                                    z_ema24,
                                    ctx.premium_bps,
                                    ctx.funding_1h * 10_000.0
                                )
                            };
                            let pk_sb = v1013_15m_map.get(coin);
                            let sb_c18n = pk_sb.map(|p| match side {
                                PerpSide::Long => p.c18n_o1.0,
                                PerpSide::Short => p.c18n_o1.1,
                            });
                            let sb_fb1c = pk_sb.and_then(|p| p.fb1c_o1).map(|fb| match side {
                                PerpSide::Long => fb.0,
                                PerpSide::Short => fb.1,
                            });
                            let sb_clv_acc = pk_sb.map(|p| match side {
                                PerpSide::Long => p.clv_acc12_48_o1.0,
                                PerpSide::Short => p.clv_acc12_48_o1.1,
                            });
                            let sb_npimp =
                                pk_sb.and_then(|p| p.n_p_imp12_72_o1).map(|pi| match side {
                                    PerpSide::Long => pi.0,
                                    PerpSide::Short => pi.1,
                                });
                            b_cands.push((
                                norm_pierce,
                                HlCandidateSignal {
                                    strategy_id: STRATEGY_SLEEVE_B,
                                    coin: coin.to_string(),
                                    side,
                                    target_notional_usd: round2(
                                        HL_SLEEVE_B_BASE_NOTIONAL_USD * sb_scale,
                                    ),
                                    max_loss_usd: round2(HL_SLEEVE_B_BASE_RISK_USD * sb_scale),
                                    sl_dist_pct: sl_dist,
                                    tp_dist_pct: tp_dist,
                                    max_hold_seconds: 86_400.0,
                                    dynamic_band_px_usd: Some(band_ref),
                                    sleeve_b_whip_comb,
                                    sleeve_b_z4_72h,
                                    sleeve_b_ps_24h,
                                    sleeve_b_s_acc_72h,
                                    sleeve_b_z24_orth,
                                    sleeve_b_clv_orth3,
                                    sleeve_b_vr18_o1,
                                    sleeve_b_sv72_o1,
                                    v1013_c18n_o1: sb_c18n,
                                    v1013_fb1c_o1: sb_fb1c,
                                    v1013_kf48p_o1: pk_sb.map(|p| p.kf48p_o1),
                                    v1013_f_disp_o1: pk_sb.and_then(|p| p.f_disp_o1),
                                    v1013_brcp_o1: pk_sb.map(|p| p.brcp_o1),
                                    v1014_fp_ret_div_o1: pk_sb.and_then(|p| p.fp_ret_div_o1),
                                    v1014_part18_o1: pk_sb.map(|p| p.part18_o1),
                                    v1014_f_flip72_o1: pk_sb.and_then(|p| p.f_flip72_o1),
                                    v1014_vov72_o1: pk_sb.map(|p| p.vov72_o1),
                                    v1015_clv_acc12_48_o1: sb_clv_acc,
                                    v1015_n_tail18_72_o1: pk_sb.map(|p| p.n_tail18_72_o1),
                                    v1015_r_ac1_24_72_o1: pk_sb.map(|p| p.r_ac1_24_72_o1),
                                    v1015_n_nt_ac1_72_o1: pk_sb.map(|p| p.n_nt_ac1_72_o1),
                                    v1015_n_p_imp12_72_o1: sb_npimp,
                                    sleeve_b_is_rollover: is_sharp_rollover,
                                    score,
                                    reason,
                                },
                            ));
                        }
                        b_cands.sort_by(|a, b| b.0.total_cmp(&a.0));
                        for (_, sig) in b_cands.into_iter().take(2 - open_sleeve_b) {
                            out.push(sig);
                        }
                    }

                    // -----------------------------------------------------------------
                    // SLEEVE C (`15m` Clock, 24/7, `SHORT_ONLY`): Miller (1977) / Nagel
                    // (2012) Parabolic Blow-Off Shooting-Star Climax Fade (`z_up >= 0.85`,
                    // 100% disjoint from `Sleeve B`'s `z_ema24 <= 0.75`, isolated `HL_C:`
                    // cooldown so `Sleeve A/B` entries are never cannibalized).
                    // -----------------------------------------------------------------
                    let planned_hl_total = held_coins.len() + out.len();
                    if open_sleeve_c < 1 && planned_hl_total < HL_MAX_TOTAL_PERP_SLOTS {
                        let mut c_cands = Vec::new();
                        let (sc_ign_map, sc_add_map, sc_vwhip_map, sc_sacc_map) =
                            if apply_session_weights {
                                let (ign_m, add_m) = self
                                    .settled_funding_72h
                                    .read()
                                    .ok()
                                    .map(|settled_fh| {
                                        (
                                            compute_v1080_sc_ign_72h_from_map(
                                                &settled_fh,
                                                bar_close_sec,
                                            ),
                                            compute_v1042_s_add_72h_from_deques(
                                                &bars15,
                                                &settled_fh,
                                                bar_close_sec,
                                            ),
                                        )
                                    })
                                    .unwrap_or_default();
                                (
                                    ign_m,
                                    add_m,
                                    compute_v1050_v_whip_z12_24h_from_deques(
                                        &bars15,
                                        bar_close_sec,
                                    ),
                                    compute_v1080_s_acc_72h_from_deques(&bars15, bar_close_sec),
                                )
                            } else {
                                (
                                    HashMap::new(),
                                    HashMap::new(),
                                    HashMap::new(),
                                    HashMap::new(),
                                )
                            };
                        for &coin in HL_PERP_UNIVERSE {
                            if held_coins.contains(coin) || out.iter().any(|s| s.coin == coin) {
                                continue;
                            }
                            let c_cd_key = hl_sleeve_c_cooldown_key(coin);
                            if cooldowns.get(&c_cd_key).is_some_and(|&exp| now_epoch < exp) {
                                continue;
                            }
                            let Some(book) = books.get(coin) else {
                                continue;
                            };
                            let (eff_spr, _) = eff_book_metrics(coin, book);
                            if !book.is_fresh_at(now_epoch)
                                || book.mid_px <= 0.0
                                || eff_spr > 3.0
                                || book.spread_bps > 6.0
                            {
                                continue;
                            }
                            let Some(ctx) = ctxs.get(coin) else {
                                continue;
                            };
                            if ctx.is_delisted
                                || ctx.day_ntl_vlm < HL_MIN_24H_VOLUME_USD
                                || ctx.funding_1h < HL_SLEEVE_C_MIN_FUNDING_1H
                            {
                                continue;
                            }
                            let Some(c_dq) = bars15.get(coin) else {
                                continue;
                            };
                            let c_15 = closed_prefix(c_dq, bar_t);
                            if c_15.len() < 672 || c_15.last().is_none_or(|b| b.open_sec != bar_t) {
                                continue;
                            }
                            let ci = c_15.len() - 1;
                            let cur_bar = c_15[ci];
                            let vol24_bars =
                                c_15[ci - 95..=ci].iter().map(|b| b.volume_usd).sum::<f64>();
                            if vol24_bars < HL_MIN_24H_VOLUME_USD {
                                continue;
                            }
                            let (ema24, _) = ema_pair_15m(&c_15);
                            let atr15_pct = compute_trimmed_atr_15m(&c_15);
                            let daily_diff_sigma = (atr15_pct * 96.0_f64.sqrt()).max(1e-6);
                            let z_up = (cur_bar.high / ema24.max(1e-12) - 1.0) / daily_diff_sigma;
                            if z_up < HL_SLEEVE_C_MIN_Z_UP {
                                continue;
                            }
                            let min_low_4h = c_15[ci - 15..=ci]
                                .iter()
                                .map(|b| b.low)
                                .fold(f64::INFINITY, f64::min);
                            let rally_4h = cur_bar.high / min_low_4h.max(1e-12) - 1.0;
                            let rally_atr = rally_4h / atr15_pct.max(1e-9);
                            if rally_atr < HL_SLEEVE_C_MIN_RALLY_ATR {
                                continue;
                            }
                            let mean_bar_vol =
                                (c_15[ci - 96..ci].iter().map(|b| b.volume_usd).sum::<f64>()
                                    / 96.0)
                                    .max(1.0);
                            let vol_ratio = cur_bar.volume_usd / mean_bar_vol;
                            if vol_ratio < HL_SLEEVE_C_MIN_CLIMAX_VOL_RATIO {
                                continue;
                            }
                            let bar_range_pct =
                                (cur_bar.high - cur_bar.low) / cur_bar.close.max(1e-12);
                            if bar_range_pct < HL_SLEEVE_C_MIN_RANGE_ATR * atr15_pct {
                                continue;
                            }
                            let span = (cur_bar.high - cur_bar.low).max(1e-12);
                            let clv_bear = (cur_bar.high - cur_bar.close) / span;
                            let upper_wick =
                                (cur_bar.high - cur_bar.open.max(cur_bar.close)) / span;
                            if clv_bear < HL_SLEEVE_C_MIN_BEAR_CLV
                                || upper_wick < HL_SLEEVE_C_MIN_UPPER_WICK
                            {
                                continue;
                            }
                            let ref_open_px = book.mid_px.max(1e-12);
                            let sl_dist = ((cur_bar.high - ref_open_px).max(0.0) / ref_open_px
                                + 0.40 * atr15_pct)
                                .clamp(0.0085, 0.0350);
                            let tp_dist =
                                (HL_SLEEVE_C_REBOUND_TP_FRAC * rally_4h).clamp(0.0140, 0.0600);
                            let rank_key = z_up * clv_bear * rally_atr;
                            let sc_wc72_short = if apply_session_weights {
                                sc_add_map
                                    .get(coin)
                                    .map(|&(_, sm)| sm)
                                    .filter(|s| s.is_finite())
                                    .map(|sv_s| {
                                        let vz_s = sc_vwhip_map
                                            .get(coin)
                                            .map(|&(_, vm)| vm)
                                            .filter(|v| v.is_finite())
                                            .unwrap_or(0.0);
                                        (sv_s + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF * vz_s).max(0.0)
                                    })
                            } else {
                                None
                            };
                            let sc_sacc_long = if apply_session_weights {
                                sc_sacc_map
                                    .get(coin)
                                    .map(|&(sap, _)| sap)
                                    .filter(|v| v.is_finite())
                            } else {
                                None
                            };
                            let pk_sc = v1013_15m_map.get(coin);
                            let sc_w_v1090 = if apply_session_weights {
                                sleeve_c_v1090_risk_weight(
                                    rank_key,
                                    sc_ign_map.get(coin).copied(),
                                    sc_sacc_long,
                                    sc_wc72_short,
                                )
                            } else {
                                HL_SLEEVE_C_RISK_WEIGHT
                            };
                            let o1_ver = self.o1_stack_version();
                            let sc_w = if apply_session_weights
                                && matches!(
                                    o1_ver,
                                    HlO1StackVersion::V1015Ramp | HlO1StackVersion::V1015Step
                                ) {
                                eval_v1015_sc_entry_weight(
                                    sc_w_v1090,
                                    pk_sc.map(|p| p.clv_acc12_48_o1.1),
                                    o1_ver == HlO1StackVersion::V1015Step,
                                )
                            } else {
                                sc_w_v1090
                            };
                            let sc_scale = sizing_scale * sc_w;
                            let score = (82.0 + rank_key * 1.8).clamp(80.0, 99.0);
                            let sc_tag = if sc_w < HL_SLEEVE_C_RISK_WEIGHT {
                                format!(", scW {sc_w:.2}x")
                            } else {
                                String::new()
                            };
                            let reason = format!(
                                "Sleeve C Shooting-Star SHORT climax fade (zUp {:.2}, 4hRally {:.1}ATR/{:.2}%, vol {:.1}x, wick {:.0}%, clv {:.2}, fund {:+.2}bp/h{})",
                                z_up,
                                rally_atr,
                                rally_4h * 100.0,
                                vol_ratio,
                                upper_wick * 100.0,
                                clv_bear,
                                ctx.funding_1h * 10_000.0,
                                sc_tag
                            );
                            c_cands.push((
                                rank_key,
                                HlCandidateSignal {
                                    strategy_id: STRATEGY_SLEEVE_C,
                                    coin: coin.to_string(),
                                    side: PerpSide::Short,
                                    target_notional_usd: round2(
                                        HL_SLEEVE_B_BASE_NOTIONAL_USD * sc_scale,
                                    ),
                                    max_loss_usd: round2(HL_SLEEVE_B_BASE_RISK_USD * sc_scale),
                                    sl_dist_pct: sl_dist,
                                    tp_dist_pct: tp_dist,
                                    max_hold_seconds: HL_SLEEVE_C_MAX_HOLD_SECONDS,
                                    dynamic_band_px_usd: None,
                                    sleeve_b_whip_comb: sc_wc72_short,
                                    sleeve_b_z4_72h: None,
                                    sleeve_b_ps_24h: None,
                                    sleeve_b_s_acc_72h: sc_sacc_long,
                                    sleeve_b_z24_orth: None,
                                    sleeve_b_clv_orth3: None,
                                    sleeve_b_vr18_o1: None,
                                    sleeve_b_sv72_o1: None,
                                    v1013_c18n_o1: pk_sc.map(|p| p.c18n_o1.1),
                                    v1013_fb1c_o1: pk_sc.and_then(|p| p.fb1c_o1).map(|fb| fb.1),
                                    v1013_kf48p_o1: pk_sc.map(|p| p.kf48p_o1),
                                    v1013_f_disp_o1: pk_sc.and_then(|p| p.f_disp_o1),
                                    v1013_brcp_o1: pk_sc.map(|p| p.brcp_o1),
                                    v1014_fp_ret_div_o1: pk_sc.and_then(|p| p.fp_ret_div_o1),
                                    v1014_part18_o1: pk_sc.map(|p| p.part18_o1),
                                    v1014_f_flip72_o1: pk_sc.and_then(|p| p.f_flip72_o1),
                                    v1014_vov72_o1: pk_sc.map(|p| p.vov72_o1),
                                    v1015_clv_acc12_48_o1: pk_sc.map(|p| p.clv_acc12_48_o1.1),
                                    v1015_n_tail18_72_o1: pk_sc.map(|p| p.n_tail18_72_o1),
                                    v1015_r_ac1_24_72_o1: pk_sc.map(|p| p.r_ac1_24_72_o1),
                                    v1015_n_nt_ac1_72_o1: pk_sc.map(|p| p.n_nt_ac1_72_o1),
                                    v1015_n_p_imp12_72_o1: pk_sc
                                        .and_then(|p| p.n_p_imp12_72_o1)
                                        .map(|pi| pi.1),
                                    sleeve_b_is_rollover: false,
                                    score,
                                    reason,
                                },
                            ));
                        }
                        c_cands.sort_by(|a, b| b.0.total_cmp(&a.0));
                        let slots_rem =
                            (1 - open_sleeve_c).min(HL_MAX_TOTAL_PERP_SLOTS - planned_hl_total);
                        for (_, sig) in c_cands.into_iter().take(slots_rem) {
                            out.push(sig);
                        }
                    }
                }
            }
        }
        out
    }

    /// Plan an exact 20-level L2 depth-walked, `2.50x` isolated-margin Hyperliquid perpetual entry
    /// with per-sleeve liquidity-adaptive binary-search sizing (`<= 7.0 bps` Sleeve A / `<= 5.0 bps` Sleeve B).
    pub fn plan_hl_entry(
        &self,
        sig: &HlCandidateSignal,
        available_cash_usd: f64,
        now_epoch: f64,
    ) -> Option<HlEntryFill> {
        self.plan_hl_entry_for_capital(sig, available_cash_usd, HL_REFERENCE_EQUITY_USD, now_epoch)
    }

    pub fn plan_hl_entry_for_capital(
        &self,
        sig: &HlCandidateSignal,
        available_cash_usd: f64,
        base_capital_usd: f64,
        now_epoch: f64,
    ) -> Option<HlEntryFill> {
        self.plan_entry_with_depth(sig, available_cash_usd, base_capital_usd, now_epoch, None)
    }

    fn entry_book(&self, coin: &str, now: f64) -> Option<HlBookSnapshot> {
        let books = self.books.read().ok()?;
        let mut book = books.get(coin)?.clone();
        if let Some(clock) = self.depth_epoch.read().ok()?.get(coin) {
            let limit = clock.usable_levels(now);
            book.bids.truncate(limit);
            book.asks.truncate(limit);
        }
        Some(book)
    }

    /// A live execution limit may shrink a plan on the same immutable book.
    /// Signal generation, paper sizing and all original cost gates stay shared.
    pub(crate) fn plan_entry_with_depth(
        &self,
        sig: &HlCandidateSignal,
        available_cash_usd: f64,
        base_capital_usd: f64,
        now_epoch: f64,
        depth: Option<&mut DepthLimit>,
    ) -> Option<HlEntryFill> {
        let is_canary = base_capital_usd.is_finite()
            && (HL_CANARY_MIN_CAPITAL_USD..5_000.0).contains(&base_capital_usd);
        let min_des_usd = if is_canary {
            HL_CANARY_MIN_NOTIONAL_USD
        } else {
            25.0
        };
        let min_mgn_usd = if is_canary {
            HL_CANARY_MIN_MARGIN_USD
        } else {
            15.0
        };
        let min_ntl_usd = if is_canary {
            HL_CANARY_MIN_NOTIONAL_USD
        } else {
            15.0
        };
        let min_tp_pnl_usd = if is_canary { 0.15 } else { 1.0 };

        let book = self.entry_book(&sig.coin, now_epoch)?;
        if !book.is_fresh_at(now_epoch) || book.mid_px <= 0.0 {
            return None;
        }
        let ctx = self.ctxs.read().ok()?.get(&sig.coin)?.clone();
        if ctx.is_delisted {
            return None;
        }
        let venue_max_lev = (ctx.max_leverage.max(2) as f64) * 0.5;
        let eff_lev = HL_ISO_MARGIN_DIVISOR.min(venue_max_lev).max(1.0);
        let max_cash_notional =
            (available_cash_usd / ((1.0 / eff_lev + HL_TAKER_FEE_RATE) * 1.0008)).floor();
        if max_cash_notional < min_des_usd {
            return None;
        }
        // Size inside risk budget: `notional * (sl_dist_pct + 2*fee + spread) <= max_loss_usd`
        let tot_sl_frac =
            sig.sl_dist_pct + 2.0 * HL_TAKER_FEE_RATE + (book.spread_bps / 10_000.0).max(0.0002);
        let risk_capped_notional = sig.max_loss_usd / tot_sl_frac.max(0.005);
        let desired_usd = sig
            .target_notional_usd
            .min(risk_capped_notional)
            .min(max_cash_notional);
        if desired_usd < min_des_usd {
            return None;
        }

        let entry_levels = match sig.side {
            PerpSide::Long => &book.asks,
            PerpSide::Short => &book.bids,
        };
        let max_impact_bps = if sig.strategy_id == STRATEGY_SLEEVE_A {
            HL_SLEEVE_A_ADAPTIVE_L2_CAP_BPS
        } else {
            HL_SLEEVE_B_ADAPTIVE_L2_CAP_BPS
        };
        let min_notional_floor = if desired_usd >= 250.0 {
            250.0
        } else {
            min_des_usd
        };
        let (qty, fill_vwap_px) = solve_adaptive_l2_fill(
            entry_levels,
            book.mid_px,
            desired_usd,
            ctx.sz_decimals,
            max_impact_bps,
            min_notional_floor,
        )?;
        let (qty, fill_vwap_px) = match depth {
            Some(limit) => limit.apply(
                entry_levels,
                book.mid_px,
                ctx.sz_decimals,
                max_impact_bps,
                (qty, fill_vwap_px),
            )?,
            None => (qty, fill_vwap_px),
        };
        // Reapply the same planning floor after a proportional reduction,
        // before clamping margin against a potentially sub-minimum order.
        if qty * fill_vwap_px < min_notional_floor {
            return None;
        }
        let notional_usd = round2(qty * fill_vwap_px);
        if notional_usd < min_ntl_usd {
            return None;
        }
        let margin_usd = round2((notional_usd / eff_lev).clamp(min_mgn_usd, notional_usd));
        let entry_fee_usd = round2(notional_usd * HL_TAKER_FEE_RATE);
        if round2(margin_usd + entry_fee_usd) > round2(available_cash_usd) {
            return None;
        }

        let stop_px_usd = match sig.side {
            PerpSide::Long => fill_vwap_px * (1.0 - sig.sl_dist_pct),
            PerpSide::Short => fill_vwap_px * (1.0 + sig.sl_dist_pct),
        };
        let tp_px_usd = match sig.side {
            PerpSide::Long => fill_vwap_px * (1.0 + sig.tp_dist_pct),
            PerpSide::Short => fill_vwap_px * (1.0 - sig.tp_dist_pct),
        };
        let sl_exit_fee = round2(qty * stop_px_usd * HL_TAKER_FEE_RATE);
        let modeled_stop_loss_usd =
            round2(entry_fee_usd + sl_exit_fee + qty * (fill_vwap_px - stop_px_usd).abs());
        let tp_exit_fee = round2(qty * tp_px_usd * HL_MAKER_FEE_RATE);
        let modeled_target_pnl_usd =
            round2(qty * (tp_px_usd - fill_vwap_px).abs() - entry_fee_usd - tp_exit_fee);
        if modeled_target_pnl_usd <= min_tp_pnl_usd {
            return None;
        }

        Some(HlEntryFill {
            coin: sig.coin.clone(),
            side: sig.side,
            size_coins: qty,
            sz_decimals: ctx.sz_decimals,
            fill_vwap_px,
            mark_mid_px: book.mid_px,
            oracle_px: if ctx.oracle_px > 0.0 {
                ctx.oracle_px
            } else {
                book.mid_px
            },
            notional_usd,
            margin_usd,
            entry_fee_usd,
            fee_bps: HL_TAKER_FEE_BPS,
            stop_px_usd,
            tp_px_usd,
            modeled_stop_loss_usd,
            modeled_target_pnl_usd,
            spread_bps: book.spread_bps,
            funding_1h_bps: ctx.funding_1h * 10_000.0,
            premium_bps: ctx.premium_bps,
            depth_usd: book.top5_depth_usd,
            quote_observed_at_epoch: book.updated_at_epoch,
        })
    }

    #[inline]
    fn eval_pos_s2_d_add(&self, pos: &HftPosition) -> f64 {
        match self.o1_stack_version() {
            HlO1StackVersion::V1012 => 0.0,
            HlO1StackVersion::V1013 => eval_v1013_s2_d_add(
                &pos.strategy_id,
                pos.v1013_c18n_o1,
                pos.v1013_fb1c_o1,
                pos.v1013_kf48p_o1,
                pos.v1013_f_disp_o1,
                pos.v1013_brcp_o1,
            ),
            HlO1StackVersion::V1014 => eval_v1014_s2_d_add(
                &pos.strategy_id,
                pos.v1013_c18n_o1,
                pos.v1013_fb1c_o1,
                pos.v1013_kf48p_o1,
                pos.v1013_f_disp_o1,
                pos.v1013_brcp_o1,
                pos.v1014_fp_ret_div_o1,
                pos.v1014_part18_o1,
                pos.v1014_f_flip72_o1,
                pos.v1014_vov72_o1,
            ),
            HlO1StackVersion::V1015Ramp => eval_v1015_s2_d_add(
                &pos.strategy_id,
                false,
                pos.v1013_c18n_o1,
                pos.v1013_fb1c_o1,
                pos.v1013_kf48p_o1,
                pos.v1013_f_disp_o1,
                pos.v1013_brcp_o1,
                pos.v1014_fp_ret_div_o1,
                pos.v1014_part18_o1,
                pos.v1014_f_flip72_o1,
                pos.v1014_vov72_o1,
                pos.v1015_n_tail18_72_o1,
                pos.v1015_n_p_imp12_72_o1,
            ),
            HlO1StackVersion::V1015Step => eval_v1015_s2_d_add(
                &pos.strategy_id,
                true,
                pos.v1013_c18n_o1,
                pos.v1013_fb1c_o1,
                pos.v1013_kf48p_o1,
                pos.v1013_f_disp_o1,
                pos.v1013_brcp_o1,
                pos.v1014_fp_ret_div_o1,
                pos.v1014_part18_o1,
                pos.v1014_f_flip72_o1,
                pos.v1014_vov72_o1,
                pos.v1015_n_tail18_72_o1,
                pos.v1015_n_p_imp12_72_o1,
            ),
        }
    }

    #[inline]
    fn eval_pos_s01_shave(&self, pos: &HftPosition, slot_elapsed: i64, wall_elapsed: f64) -> f64 {
        match self.o1_stack_version() {
            HlO1StackVersion::V1012 => 0.0,
            HlO1StackVersion::V1013 => {
                if slot_elapsed >= HL_SLEEVE_B_V1013_SHAVE_HOLD_SEC
                    && wall_elapsed >= (HL_SLEEVE_B_V1013_SHAVE_HOLD_SEC as f64) - 120.0
                {
                    eval_v1013_s01_shave(
                        &pos.strategy_id,
                        pos.v1013_c18n_o1,
                        pos.v1013_fb1c_o1,
                        pos.v1013_kf48p_o1,
                        pos.v1013_f_disp_o1,
                        pos.v1013_brcp_o1,
                    )
                } else {
                    0.0
                }
            }
            HlO1StackVersion::V1014 => eval_v1014_s01_shave(
                &pos.strategy_id,
                slot_elapsed,
                wall_elapsed,
                pos.v1013_c18n_o1,
                pos.v1013_fb1c_o1,
                pos.v1013_kf48p_o1,
                pos.v1013_f_disp_o1,
                pos.v1013_brcp_o1,
                pos.v1014_fp_ret_div_o1,
                pos.v1014_part18_o1,
                pos.v1014_f_flip72_o1,
                pos.v1014_vov72_o1,
            ),
            HlO1StackVersion::V1015Ramp => eval_v1015_s01_shave(
                &pos.strategy_id,
                slot_elapsed,
                wall_elapsed,
                false,
                pos.v1013_c18n_o1,
                pos.v1013_fb1c_o1,
                pos.v1013_kf48p_o1,
                pos.v1013_f_disp_o1,
                pos.v1013_brcp_o1,
                pos.v1014_fp_ret_div_o1,
                pos.v1014_part18_o1,
                pos.v1014_f_flip72_o1,
                pos.v1014_vov72_o1,
                pos.v1015_n_tail18_72_o1,
                pos.v1015_r_ac1_24_72_o1,
                pos.v1015_n_nt_ac1_72_o1,
            ),
            HlO1StackVersion::V1015Step => eval_v1015_s01_shave(
                &pos.strategy_id,
                slot_elapsed,
                wall_elapsed,
                true,
                pos.v1013_c18n_o1,
                pos.v1013_fb1c_o1,
                pos.v1013_kf48p_o1,
                pos.v1013_f_disp_o1,
                pos.v1013_brcp_o1,
                pos.v1014_fp_ret_div_o1,
                pos.v1014_part18_o1,
                pos.v1014_f_flip72_o1,
                pos.v1014_vov72_o1,
                pos.v1015_n_tail18_72_o1,
                pos.v1015_r_ac1_24_72_o1,
                pos.v1015_n_nt_ac1_72_o1,
            ),
        }
    }

    /// Evaluate an open Hyperliquid perpetual position against live L2 order-book depth,
    /// resting Maker-TP (`1.5 bps`), Sleeve A trailing stop, Sleeve B `15m` band/VWAP close-back,
    /// and hard stop / max-hold barriers.
    pub fn evaluate_open_position(
        &self,
        pos: &mut HftPosition,
        now_epoch: f64,
    ) -> Option<HlExitDecision> {
        let book = self.books.read().ok()?.get(&pos.symbol)?.clone();
        if !book.is_fresh_at(now_epoch) {
            pos.quote_stale = true;
            pos.quote_age_seconds = Some((now_epoch - book.updated_at_epoch).max(0.0));
            return None;
        }
        let ctx = self
            .ctxs
            .read()
            .ok()?
            .get(&pos.symbol)
            .cloned()
            .unwrap_or_default();
        if ctx.oracle_px > 0.0 {
            pos.oracle_px_usd = Some(ctx.oracle_px);
        }

        if book.bids.is_empty() || book.asks.is_empty() {
            return None;
        }
        let side = if pos.is_short() {
            PerpSide::Short
        } else {
            PerpSide::Long
        };
        let qty = pos
            .size_coins
            .filter(|q| q.is_finite() && *q > 0.0)
            .unwrap_or_else(|| pos.remaining_cost_usd / pos.entry_px_usd);
        let exit_levels = match side {
            PerpSide::Long => &book.bids,
            PerpSide::Short => &book.asks,
        };
        let strict_exit_vwap = walk_l2_vwap(exit_levels, qty);
        let exit_vwap_px = strict_exit_vwap.or_else(|| walk_l2_vwap_or_tail(exit_levels, qty))?;

        pos.quote_stale = false;
        pos.quote_age_seconds = Some((now_epoch - book.updated_at_epoch).max(0.0));
        pos.current_px_usd = exit_vwap_px;
        pos.liquidity_usd = book.top5_depth_usd.max(10_000.0);
        if ctx.oracle_px > 0.0 {
            pos.oracle_px_usd = Some(ctx.oracle_px);
        }

        let cur_hour = now_epoch.floor() as i64 / 3_600;
        let last_hour = pos
            .last_funding_hour
            .unwrap_or_else(|| pos.opened_at_epoch.floor() as i64 / 3_600);
        if cur_hour > last_hour {
            let hours = (cur_hour - last_hour).min(24) as f64;
            let oracle = if ctx.oracle_px > 0.0 {
                ctx.oracle_px
            } else {
                book.mid_px
            };
            let delta_fund = hours * ctx.funding_1h * (qty * oracle) * (-side.sign());
            pos.cum_funding_pnl_usd = Some(pos.cum_funding_pnl_usd.unwrap_or(0.0) + delta_fund);
            pos.last_funding_hour = Some(cur_hour);
        } else if pos.last_funding_hour.is_none() {
            pos.last_funding_hour = Some(last_hour);
        }

        let cur_gain = side.sign() * (exit_vwap_px / pos.entry_px_usd - 1.0);
        pos.gain_pct = round2(cur_gain * 100.0);
        if let Some(full_vwap) = strict_exit_vwap {
            let full_gain = side.sign() * (full_vwap / pos.entry_px_usd - 1.0);
            let is_new_peak_px = match side {
                PerpSide::Long => full_vwap > pos.peak_px_usd,
                PerpSide::Short => pos.peak_px_usd <= 0.0 || full_vwap < pos.peak_px_usd,
            };
            if is_new_peak_px {
                pos.peak_px_usd = full_vwap;
            }
            if round2(full_gain * 100.0) > pos.peak_gain_pct {
                pos.peak_gain_pct = round2(full_gain * 100.0);
            }
        }
        let (val, upnl) = estimate_hl_liquidation(pos, exit_vwap_px);
        pos.current_value_usd = val;
        pos.unrealized_pnl_usd = upnl;
        let hold_secs = (now_epoch - pos.opened_at_epoch).max(0.0);
        pos.hold_seconds = (hold_secs * 10.0).round() / 10.0;

        let tp_px = pos.target_wave_tp_px_usd;
        let mut new_sl = pos.stop_loss_px_usd;

        // 0. Explicit Isolated-Margin Maintenance Liquidation Safety Barrier:
        //    At `2.50x` isolated margin (`eff_lev <= 0.5 * max_leverage`), liquidation sits at
        //    `~35.0%..38.75%` adverse move (`8x–15x` wider than `0.9%–4.5%` hard SL), but we
        //    enforce exact venue isolated-margin physics so isolated loss can never exceed posted margin.
        let pos_eff_lev = (qty * pos.entry_px_usd) / pos.remaining_cost_usd.max(1e-6);
        if pos_eff_lev > 1.05 && ctx.max_leverage > 0 {
            let maint_rate = 0.5 / (ctx.max_leverage as f64);
            let liq_dist = ((1.0 / pos_eff_lev) - maint_rate).max(0.01);
            let mark_ref = if ctx.mark_px > 0.0 {
                ctx.mark_px
            } else {
                book.mid_px
            };
            let liq_hit = match side {
                PerpSide::Long => mark_ref <= pos.entry_px_usd * (1.0 - liq_dist),
                PerpSide::Short => mark_ref >= pos.entry_px_usd * (1.0 + liq_dist),
            };
            if liq_hit {
                return Some(HlExitDecision {
                    should_exit: true,
                    exit_px_usd: exit_vwap_px,
                    mark_mid_px: book.mid_px,
                    exit_fee_usd: 0.0,
                    fee_bps: HL_TAKER_FEE_BPS,
                    net_pnl_usd: -pos.remaining_cost_usd,
                    proceeds_usd: 0.0,
                    new_stop_px_usd: new_sl,
                    reason: "Isolated-margin maintenance liquidation",
                    quote_observed_at_epoch: book.updated_at_epoch,
                    depth_usd: book.top5_depth_usd,
                    spread_bps: book.spread_bps,
                    funding_1h_bps: ctx.funding_1h * 10_000.0,
                    premium_bps: ctx.premium_bps,
                });
            }
        }

        let raw_tp_dist_pct = (tp_px / pos.entry_px_usd - 1.0).abs();
        let tp_dist_pct = raw_tp_dist_pct.max(0.015);
        let peak_frac = pos.peak_gain_pct / 100.0;

        // Volatility-proportional monotonic profit ratchet:
        // - Sleeve A: arm at `0.60 * TP` with `0.42 * TP` giveback (`25 bps` min lock).
        // - Sleeve B (V10.6.0 Stage-2 Adaptive Ratchet): arm at `0.45 * TP` with whipsaw-adaptive
        //   `trail_giveback = 160 bps - 15.0 bps * u_gb` (`wc_72` ramp `[30.5, 41.175]`) and
        //   `lock_gain_min = 25 bps + 0.65 * 15.0 bps * u_gb` (up to `34.75 bps`; rollover exempt).
        // - Sleeve C: arm at `0.55 * TP` with `0.35 * TP` giveback (`25 bps` min lock).
        let (trail_trig, trail_giveback, lock_gain_min) = if pos.strategy_id == STRATEGY_SLEEVE_A {
            let sa_trig = tp_dist_pct * 0.60;
            let d_sa = if peak_frac >= sa_trig {
                self.eval_pos_s2_d_add(pos)
            } else {
                0.0
            };
            (
                sa_trig,
                (tp_dist_pct * 0.42 - d_sa).max(HL_SLEEVE_A_V1013_STAGE2_MIN_GIVEBACK),
                HL_SLEEVE_B_V1060_STAGE2_BASE_LOCK_MIN
                    + HL_SLEEVE_B_V1060_STAGE2_LOCK_MIN_COEFF * d_sa,
            )
        } else if pos.strategy_id == STRATEGY_SLEEVE_C {
            let sc_tpd = raw_tp_dist_pct.max(0.010);
            let sc_trig = sc_tpd * 0.55;
            let mut d_sc = if side == PerpSide::Short && peak_frac >= sc_trig {
                pos.sleeve_b_s_acc_72h
                    .filter(|v| v.is_finite() && *v >= HL_SLEEVE_C_V1011_STAGE2_SACC_CUT)
                    .map_or(0.0, |sal| {
                        let width_sc = (HL_SLEEVE_C_V1011_STAGE2_SACC_RAMP_FRAC
                            * HL_SLEEVE_C_V1011_STAGE2_SACC_CUT)
                            .max(1e-9);
                        HL_SLEEVE_C_V1011_STAGE2_D_SC
                            * ((sal - HL_SLEEVE_C_V1011_STAGE2_SACC_CUT) / width_sc).clamp(0.0, 1.0)
                    })
            } else {
                0.0
            };
            if peak_frac >= sc_trig {
                d_sc += self.eval_pos_s2_d_add(pos);
            }
            (
                sc_trig,
                (sc_tpd * 0.35 - d_sc).max(HL_SLEEVE_C_V1011_STAGE2_MIN_GIVEBACK),
                HL_SLEEVE_B_V1060_STAGE2_BASE_LOCK_MIN
                    + HL_SLEEVE_B_V1060_STAGE2_LOCK_MIN_COEFF * d_sc,
            )
        } else {
            let du_gb = if !pos.sleeve_b_is_rollover.unwrap_or(false) {
                let u_wc = pos
                    .sleeve_b_whip_comb
                    .filter(|wc| wc.is_finite())
                    .map_or(0.0, |wc| {
                        let width = (HL_SLEEVE_B_V1060_STAGE2_RAMP_FRAC
                            * HL_SLEEVE_B_V1060_STAGE2_WHIP_CUT)
                            .max(1e-9);
                        ((wc - HL_SLEEVE_B_V1060_STAGE2_WHIP_CUT) / width).clamp(0.0, 1.0)
                    });
                let u_z4 = pos
                    .sleeve_b_z4_72h
                    .filter(|z| z.is_finite())
                    .map_or(0.0, |z4| {
                        let width_z4 = (HL_SLEEVE_B_V1090_STAGE2_Z4_RAMP_FRAC
                            * HL_SLEEVE_B_V1090_STAGE2_Z4_CUT)
                            .max(1e-9);
                        HL_SLEEVE_B_V1090_STAGE2_Z4_WEIGHT
                            * ((z4 - HL_SLEEVE_B_V1090_STAGE2_Z4_CUT) / width_z4).clamp(0.0, 1.0)
                    });
                HL_SLEEVE_B_V1060_STAGE2_D_GB * u_wc.max(u_z4)
            } else {
                0.0
            };
            let sb_trig = tp_dist_pct * 0.45;
            let d_add = if !pos.sleeve_b_is_rollover.unwrap_or(false) && peak_frac >= sb_trig {
                let d_z24o = if let (Some(ps), Some(sa), Some(z24o)) = (
                    pos.sleeve_b_ps_24h.filter(|v| v.is_finite()),
                    pos.sleeve_b_s_acc_72h.filter(|v| v.is_finite()),
                    pos.sleeve_b_z24_orth.filter(|v| v.is_finite()),
                ) {
                    if ps < 0.0 && sa > 0.0 && z24o > HL_SLEEVE_B_V1010_STAGE2_Z24O_CUT {
                        let width_z24o = (HL_SLEEVE_B_V1010_STAGE2_Z24O_RAMP_FRAC
                            * HL_SLEEVE_B_V1010_STAGE2_Z24O_CUT)
                            .max(1e-9);
                        let g5 = ((z24o - HL_SLEEVE_B_V1010_STAGE2_Z24O_CUT) / width_z24o)
                            .clamp(0.0, 1.0);
                        HL_SLEEVE_B_V1010_STAGE2_Z24O_D_ADD * g5
                    } else {
                        0.0
                    }
                } else {
                    0.0
                };
                let d_co3 = pos
                    .sleeve_b_clv_orth3
                    .filter(|v| v.is_finite() && *v > HL_SLEEVE_B_V1011_STAGE2_CO3_CUT)
                    .map_or(0.0, |co3| {
                        let width_co3 = (HL_SLEEVE_B_V1011_STAGE2_CO3_RAMP_FRAC
                            * HL_SLEEVE_B_V1011_STAGE2_CO3_CUT)
                            .max(1e-9);
                        HL_SLEEVE_B_V1011_STAGE2_CO3_D_ADD
                            * ((co3 - HL_SLEEVE_B_V1011_STAGE2_CO3_CUT) / width_co3).clamp(0.0, 1.0)
                    });
                let d_vr18 = pos
                    .sleeve_b_vr18_o1
                    .filter(|v| v.is_finite() && -*v > HL_SLEEVE_B_V1012_STAGE2_VR18_CUT)
                    .map_or(0.0, |vr18| {
                        let width_vr = (HL_SLEEVE_B_V1012_STAGE2_VR18_RAMP_FRAC
                            * HL_SLEEVE_B_V1012_STAGE2_VR18_CUT)
                            .max(1e-9);
                        HL_SLEEVE_B_V1012_STAGE2_VR18_D_ADD
                            * ((-vr18 - HL_SLEEVE_B_V1012_STAGE2_VR18_CUT) / width_vr)
                                .clamp(0.0, 1.0)
                    });
                let d_sv72 = pos
                    .sleeve_b_sv72_o1
                    .filter(|v| v.is_finite() && *v > HL_SLEEVE_B_V1012_STAGE2_SV72_CUT)
                    .map_or(0.0, |sv72| {
                        let width_sv = (HL_SLEEVE_B_V1012_STAGE2_SV72_RAMP_FRAC
                            * HL_SLEEVE_B_V1012_STAGE2_SV72_CUT)
                            .max(1e-9);
                        HL_SLEEVE_B_V1012_STAGE2_SV72_D_ADD
                            * ((sv72 - HL_SLEEVE_B_V1012_STAGE2_SV72_CUT) / width_sv)
                                .clamp(0.0, 1.0)
                    });
                d_z24o + d_co3 + d_vr18 + d_sv72
            } else if pos.sleeve_b_is_rollover.unwrap_or(false) && peak_frac >= sb_trig {
                pos.sleeve_b_s_acc_72h
                    .filter(|v| v.is_finite() && -*v > HL_SLEEVE_B_V1012_RO_STAGE2_SACC_CUT)
                    .map_or(0.0, |saro| {
                        let width_ro = (HL_SLEEVE_B_V1012_RO_STAGE2_SACC_RAMP_FRAC
                            * HL_SLEEVE_B_V1012_RO_STAGE2_SACC_CUT)
                            .max(1e-9);
                        HL_SLEEVE_B_V1012_RO_STAGE2_D_ADD
                            * ((-saro - HL_SLEEVE_B_V1012_RO_STAGE2_SACC_CUT) / width_ro)
                                .clamp(0.0, 1.0)
                    })
            } else {
                0.0
            };
            let d_v1013_b = if peak_frac >= sb_trig {
                self.eval_pos_s2_d_add(pos)
            } else {
                0.0
            };
            let du_tot = du_gb + d_add + d_v1013_b;
            (
                sb_trig,
                (HL_SLEEVE_B_V1060_STAGE2_BASE_GIVEBACK - du_tot)
                    .max(HL_SLEEVE_B_V1010_STAGE2_MIN_GIVEBACK),
                HL_SLEEVE_B_V1060_STAGE2_BASE_LOCK_MIN
                    + HL_SLEEVE_B_V1060_STAGE2_LOCK_MIN_COEFF * du_tot,
            )
        };
        if peak_frac >= trail_trig {
            let lock_gain = (peak_frac - trail_giveback).max(lock_gain_min);
            new_sl = match side {
                PerpSide::Long => new_sl.max(pos.entry_px_usd * (1.0 + lock_gain)),
                PerpSide::Short => new_sl.min(pos.entry_px_usd * (1.0 - lock_gain)),
            };
        }
        pos.stop_loss_px_usd = new_sl;

        // 1. Check resting Maker-TP (`1.5 bps` when BBO crosses TP by >= half_spread).
        //    For Sleeve B during `23:44:00..23:44:59 UTC` (`60s` before `23:45 UTC` mandatory Taker
        //    EOD flatten) and Sleeve A / Sleeve C during `[max_hold - 60s, max_hold)` (`60s` before
        //    exogenous clock time-stop), pre-quote passively at BBO (`best_ask` Long / `best_bid`
        //    Short) to capture `1.5 bps` Maker + half-spread while keeping SL active.
        let best_bid = book.bids[0].0;
        let best_ask = book.asks[0].0;
        let is_eod_prequote = if pos.strategy_id == STRATEGY_SLEEVE_B && hold_secs >= 60.0 {
            let utc_min = (((now_epoch.floor() as i64).rem_euclid(86_400)) / 60) as u32;
            utc_min == 23 * 60 + 44
        } else {
            false
        };
        let is_horizon_prequote = matches!(
            pos.strategy_id.as_str(),
            STRATEGY_SLEEVE_A | STRATEGY_SLEEVE_C
        ) && pos.max_hold_seconds >= 120.0
            && (pos.max_hold_seconds - 60.0..pos.max_hold_seconds).contains(&hold_secs);
        let is_prequote = is_eod_prequote || is_horizon_prequote;
        if let Some(prev_rest) = pos.resting_tp_px_usd {
            let maker_filled_prev = match side {
                PerpSide::Long => best_bid >= prev_rest + book.half_spread_px,
                PerpSide::Short => best_ask <= prev_rest - book.half_spread_px,
            };
            if maker_filled_prev {
                let reason = if (prev_rest - tp_px).abs() > 1e-9 {
                    if is_eod_prequote {
                        "UTC EOD maker flat exit"
                    } else if is_horizon_prequote {
                        "Horizon maker pre-quote exit"
                    } else {
                        "Maker limit take-profit"
                    }
                } else {
                    "Maker limit take-profit"
                };
                return Some(build_hl_exit_decision(
                    pos,
                    side,
                    qty,
                    prev_rest,
                    book.mid_px,
                    HL_MAKER_FEE_RATE,
                    HL_MAKER_FEE_BPS,
                    new_sl,
                    reason,
                    &book,
                    &ctx,
                ));
            }
            if is_prequote {
                pos.resting_tp_px_usd = Some(match side {
                    PerpSide::Long => prev_rest.min(best_ask),
                    PerpSide::Short => prev_rest.max(best_bid),
                });
            }
        } else if is_prequote {
            pos.resting_tp_px_usd = Some(match side {
                PerpSide::Long => best_ask,
                PerpSide::Short => best_bid,
            });
        } else {
            // Arm resting maker TP once uncrossed on book
            let uncrossed = match side {
                PerpSide::Long => tp_px > best_ask,
                PerpSide::Short => tp_px < best_bid,
            };
            if uncrossed {
                pos.resting_tp_px_usd = Some(tp_px);
            }
        }

        // Direct taker TP if full visible depth exit VWAP already cleared target
        let taker_tp_hit = strict_exit_vwap.is_some_and(|full_vwap| match side {
            PerpSide::Long => full_vwap >= tp_px,
            PerpSide::Short => full_vwap <= tp_px,
        });
        if taker_tp_hit {
            return Some(build_hl_exit_decision(
                pos,
                side,
                qty,
                exit_vwap_px,
                book.mid_px,
                HL_TAKER_FEE_RATE,
                HL_TAKER_FEE_BPS,
                new_sl,
                "Perp wave take-profit",
                &book,
                &ctx,
            ));
        }

        // 1b. V10.6.0 Sleeve B (`HL_SLEEVE_B_ZARATTINI`) Unified Stage-0 (`45m`) + Sequential
        //     Stage-1 (`60m`) Pre-Ratchet Stop Tightening:
        //     - Stage-0 (`>= 2,700s` / `3` closed `15m` bars, `peak_frac < 0.66 * trail_trig`):
        //       inside `[outer_lower, outer_upper]`, monotonically tighten `new_sl` by
        //       `0.070 * ATR` unconditional `sl_base` plus `dbuf = 0.14 * ATR` inner-box
        //       `whip_comb >= 56.5` (`1.27 * ATR` from `15m` close, `0.65 * ATR` floor).
        //     - Sequential Stage-1 (`>= 3,600s` / `4` closed `15m` bars,
        //       `0.55 * trail_trig <= peak_frac < 1.00 * trail_trig`): inside `dbuf = 0.14 * ATR`
        //       inner box, tighten `new_sl` along `u_dz = clamp((wc - 16.0) / 5.60, 0, 1)` toward
        //       `1.34 * ATR` from `15m` close (`0.35 * ATR` floor from entry).
        if pos.strategy_id == STRATEGY_SLEEVE_B
            && !pos.sleeve_b_is_rollover.unwrap_or(false)
            && peak_frac < trail_trig
        {
            let now_sec = now_epoch.floor() as i64;
            let closed_15m_open = (now_sec.div_euclid(900) - 1) * 900;
            let tc_15m = closed_15m_open + 900;
            let entry_15m_slot = (pos.opened_at_epoch.floor() as i64).div_euclid(900) * 900;
            let slot_elapsed = tc_15m - entry_15m_slot;
            let wall_elapsed = (tc_15m as f64) - pos.opened_at_epoch;
            if slot_elapsed >= HL_SLEEVE_B_V1050_FAILED_ORB_HOLD_SEC
                && wall_elapsed >= (HL_SLEEVE_B_V1050_FAILED_ORB_HOLD_SEC as f64) - 120.0
                && pos.last_failed_orb_15m_close_sec != Some(tc_15m)
            {
                if let Ok(bars15) = self.bars_15m.read() {
                    if let Some(c_dq) = bars15.get(&pos.symbol) {
                        let c_15 = closed_prefix(c_dq, closed_15m_open);
                        if let Some(last_b) = c_15.last().filter(|b| b.open_sec == closed_15m_open)
                        {
                            pos.last_failed_orb_15m_close_sec = Some(tc_15m);
                            if let Some((u, l, vwap, atr15_cur)) =
                                compute_zarattini_bands(&c_15, last_b.open_sec)
                            {
                                let ou_cur = u.max(vwap);
                                let ol_cur = l.min(vwap);
                                let cck = last_b.close;
                                let wc_val = pos
                                    .sleeve_b_whip_comb
                                    .filter(|wc| wc.is_finite())
                                    .unwrap_or(0.0);

                                // Stage-0 (`>= 45m`, `peak_frac < 0.66 * trail_trig`):
                                if peak_frac < HL_SLEEVE_B_V1060_STAGE0_PEAK_FRAC_MAX * trail_trig {
                                    let init_sld = pos
                                        .initial_sl_dist_pct
                                        .filter(|d| d.is_finite() && *d > 0.0)
                                        .unwrap_or_else(|| {
                                            (pos.entry_px_usd - pos.stop_loss_px_usd).abs()
                                                / pos.entry_px_usd.max(1e-12)
                                        });
                                    let u_sub = pos
                                        .sleeve_b_z4_72h
                                        .filter(|z| z.is_finite() && *z > 0.0)
                                        .map_or(0.0, |z| {
                                            (z / HL_SLEEVE_B_V1070_STAGE0_Z4_SCALE).clamp(0.0, 1.0)
                                        });
                                    let stage0_ks = HL_SLEEVE_B_V1070_STAGE0_KS_BASE
                                        + HL_SLEEVE_B_V1070_STAGE0_KS_SLOPE
                                            * HL_SLEEVE_B_V1070_ZEFF_KD;
                                    let sl_base_dist = (init_sld
                                        - (HL_SLEEVE_B_V1060_STAGE0_BASE_TRIM_ATR
                                            + stage0_ks * u_sub)
                                            * atr15_cur)
                                        .max(HL_SLEEVE_B_V1050_FAILED_ORB_BASE_MIN_DIST);
                                    let u_w = if wc_val >= HL_SLEEVE_B_V1050_FAILED_ORB_WHIP_CUT {
                                        1.0
                                    } else {
                                        0.0
                                    };
                                    match side {
                                        PerpSide::Long if cck < ou_cur => {
                                            let u_w_eff = if cck
                                                < ou_cur
                                                    * (1.0
                                                        - HL_SLEEVE_B_V1050_FAILED_ORB_DBUF_ATR
                                                            * atr15_cur)
                                            {
                                                u_w
                                            } else {
                                                0.0
                                            };
                                            let sl_base =
                                                new_sl.max(pos.entry_px_usd * (1.0 - sl_base_dist));
                                            let sl_tgt = sl_base.max(
                                                (cck
                                                    * (1.0
                                                        - HL_SLEEVE_B_V1050_FAILED_ORB_K_SL_ATR
                                                            * atr15_cur))
                                                    .min(
                                                        pos.entry_px_usd
                                                            * (1.0
                                                                - HL_SLEEVE_B_V1050_FAILED_ORB_FLOOR_ATR
                                                                    * atr15_cur),
                                                    ),
                                            );
                                            new_sl =
                                                new_sl.max(sl_base + u_w_eff * (sl_tgt - sl_base));
                                            pos.stop_loss_px_usd = new_sl;
                                        }
                                        PerpSide::Short if cck > ol_cur => {
                                            let u_w_eff = if cck
                                                > ol_cur
                                                    * (1.0
                                                        + HL_SLEEVE_B_V1050_FAILED_ORB_DBUF_ATR
                                                            * atr15_cur)
                                            {
                                                u_w
                                            } else {
                                                0.0
                                            };
                                            let sl_base =
                                                new_sl.min(pos.entry_px_usd * (1.0 + sl_base_dist));
                                            let sl_tgt = sl_base.min(
                                                (cck
                                                    * (1.0
                                                        + HL_SLEEVE_B_V1050_FAILED_ORB_K_SL_ATR
                                                            * atr15_cur))
                                                    .max(
                                                        pos.entry_px_usd
                                                            * (1.0
                                                                + HL_SLEEVE_B_V1050_FAILED_ORB_FLOOR_ATR
                                                                    * atr15_cur),
                                                    ),
                                            );
                                            new_sl =
                                                new_sl.min(sl_base + u_w_eff * (sl_tgt - sl_base));
                                            pos.stop_loss_px_usd = new_sl;
                                        }
                                        _ => {}
                                    }
                                }

                                // V10.11.0 `S0_FORB_P4` Slot-Elapsed Progressive Stage-0 Failed-ORB Trim
                                // (`>= 45m` `0.36x` + `>= 90m` `0.64x`, `peak_frac < 0.55 * trail_trig`,
                                // `in_forb && adv_log > 0.20`):
                                let z4_val =
                                    pos.sleeve_b_z4_72h.filter(|z| z.is_finite()).unwrap_or(0.0);
                                if peak_frac < HL_SLEEVE_B_V1090_STALL60_PEAK_FRAC_MAX * trail_trig
                                    && pos.sleeve_b_clv_orth3.is_some()
                                {
                                    let is_failed_orb_l2 = match side {
                                        PerpSide::Long => cck < ou_cur,
                                        PerpSide::Short => cck > ol_cur,
                                    };
                                    if is_failed_orb_l2 {
                                        let adv_log_l2 = -side.sign()
                                            * (cck.max(1e-12) / pos.entry_px_usd.max(1e-12)).ln()
                                            / atr15_cur.max(1e-12);
                                        if adv_log_l2 > HL_SLEEVE_B_V1011_STAGE0_FORB_ADV_CUT {
                                            let init_sld = pos
                                                .initial_sl_dist_pct
                                                .filter(|d| d.is_finite() && *d > 0.0)
                                                .unwrap_or_else(|| {
                                                    (pos.entry_px_usd - pos.stop_loss_px_usd).abs()
                                                        / pos.entry_px_usd.max(1e-12)
                                                });
                                            let u_sub = (z4_val.max(0.0)
                                                / HL_SLEEVE_B_V1070_STAGE0_Z4_SCALE)
                                                .clamp(0.0, 1.0);
                                            let stage0_ks = HL_SLEEVE_B_V1070_STAGE0_KS_BASE
                                                + HL_SLEEVE_B_V1070_STAGE0_KS_SLOPE
                                                    * HL_SLEEVE_B_V1070_ZEFF_KD;
                                            let ks0_v = HL_SLEEVE_B_V1060_STAGE0_BASE_TRIM_ATR
                                                + stage0_ks * u_sub;
                                            let w_slot = HL_SLEEVE_B_V1011_STAGE0_FORB_W_2700
                                                * f64::from(u8::from(
                                                    slot_elapsed
                                                        >= HL_SLEEVE_B_V1050_FAILED_ORB_HOLD_SEC
                                                        && wall_elapsed
                                                            >= (HL_SLEEVE_B_V1050_FAILED_ORB_HOLD_SEC
                                                                as f64)
                                                                - 120.0,
                                                ))
                                                + HL_SLEEVE_B_V1011_STAGE0_FORB_W_5400
                                                    * f64::from(u8::from(
                                                        slot_elapsed
                                                            >= HL_SLEEVE_B_V1010_STALL_HOLD_SEC_90M
                                                            && wall_elapsed
                                                                >= (HL_SLEEVE_B_V1010_STALL_HOLD_SEC_90M
                                                                    as f64)
                                                                    - 120.0,
                                                    ));
                                            let width_l2 =
                                                (HL_SLEEVE_B_V1011_STAGE0_FORB_ADV_RAMP_FRAC
                                                    * HL_SLEEVE_B_V1011_STAGE0_FORB_ADV_CUT)
                                                    .max(1e-9);
                                            let g_l2 = ((adv_log_l2
                                                - HL_SLEEVE_B_V1011_STAGE0_FORB_ADV_CUT)
                                                / width_l2)
                                                .clamp(0.0, 1.0);
                                            let nd_l2 = (init_sld
                                                - (ks0_v
                                                    + HL_SLEEVE_B_V1011_STAGE0_FORB_KS_ATR
                                                        * w_slot
                                                        * g_l2)
                                                    * atr15_cur)
                                                .max(HL_SLEEVE_B_V1050_FAILED_ORB_BASE_MIN_DIST);
                                            new_sl = match side {
                                                PerpSide::Long => {
                                                    new_sl.max(pos.entry_px_usd * (1.0 - nd_l2))
                                                }
                                                PerpSide::Short => {
                                                    new_sl.min(pos.entry_px_usd * (1.0 + nd_l2))
                                                }
                                            };
                                            pos.stop_loss_px_usd = new_sl;
                                        }
                                    }
                                }

                                // V10.9.0 `DUAL_STAGE0_60M` (`>= 60m`, `peak_frac < 0.55 * trail_trig`,
                                // `wc >= 17.0 && z4 >= 2.0 && adv_b > 0.12 * ATR`):
                                if slot_elapsed >= HL_SLEEVE_B_V1090_STALL60_HOLD_SEC
                                    && wall_elapsed
                                        >= (HL_SLEEVE_B_V1090_STALL60_HOLD_SEC as f64) - 120.0
                                    && peak_frac
                                        < HL_SLEEVE_B_V1090_STALL60_PEAK_FRAC_MAX * trail_trig
                                    && wc_val >= HL_SLEEVE_B_V1090_STALL60_WC_MIN
                                    && z4_val >= HL_SLEEVE_B_V1090_STALL60_Z4_MIN
                                {
                                    let adv_b = -side.sign() * (cck - pos.entry_px_usd)
                                        / (pos.entry_px_usd * atr15_cur.max(1e-12)).max(1e-12);
                                    if adv_b > HL_SLEEVE_B_V1090_STALL60_ADV_ATR_MIN {
                                        let init_sld = pos
                                            .initial_sl_dist_pct
                                            .filter(|d| d.is_finite() && *d > 0.0)
                                            .unwrap_or_else(|| {
                                                (pos.entry_px_usd - pos.stop_loss_px_usd).abs()
                                                    / pos.entry_px_usd.max(1e-12)
                                            });
                                        let z_scl = (z4_val / HL_SLEEVE_B_V1070_STAGE0_Z4_SCALE)
                                            .clamp(HL_SLEEVE_B_V1090_STALL60_Z4_MIN_CLAMP, 1.0);
                                        let nd_f = (init_sld
                                            - HL_SLEEVE_B_V1090_STALL60_KS_ATR * z_scl * atr15_cur)
                                            .max(HL_SLEEVE_B_V1050_FAILED_ORB_BASE_MIN_DIST);
                                        new_sl = match side {
                                            PerpSide::Long => {
                                                new_sl.max(pos.entry_px_usd * (1.0 - nd_f))
                                            }
                                            PerpSide::Short => {
                                                new_sl.min(pos.entry_px_usd * (1.0 + nd_f))
                                            }
                                        };
                                        pos.stop_loss_px_usd = new_sl;
                                    }
                                }

                                // V10.10.0 `90m-150m` Closed-`15m`-Boundary Continuous Dual-Branch
                                // Progressive Stall Trim (`[0.5x, 1.0x, 2.0x] * 0.056`):
                                if slot_elapsed >= HL_SLEEVE_B_V1010_STALL_HOLD_SEC_90M
                                    && wall_elapsed
                                        >= (HL_SLEEVE_B_V1010_STALL_HOLD_SEC_90M as f64) - 120.0
                                    && peak_frac
                                        < HL_SLEEVE_B_V1090_STALL60_PEAK_FRAC_MAX * trail_trig
                                    && z4_val >= HL_SLEEVE_B_V1090_STALL60_Z4_MIN
                                {
                                    let adv_log = -side.sign()
                                        * (cck.max(1e-12) / pos.entry_px_usd.max(1e-12)).ln()
                                        / atr15_cur.max(1e-12);
                                    if adv_log > HL_SLEEVE_B_V1010_STALL_ADV_LOG_MIN {
                                        let init_sld = pos
                                            .initial_sl_dist_pct
                                            .filter(|d| d.is_finite() && *d > 0.0)
                                            .unwrap_or_else(|| {
                                                (pos.entry_px_usd - pos.stop_loss_px_usd).abs()
                                                    / pos.entry_px_usd.max(1e-12)
                                            });
                                        let prog_steps = (u8::from(
                                            slot_elapsed >= HL_SLEEVE_B_V1010_STALL_HOLD_SEC_90M,
                                        ) + u8::from(
                                            slot_elapsed >= HL_SLEEVE_B_V1010_STALL_HOLD_SEC_120M
                                                && wall_elapsed
                                                    >= (HL_SLEEVE_B_V1010_STALL_HOLD_SEC_120M
                                                        as f64)
                                                        - 120.0,
                                        ) + u8::from(
                                            slot_elapsed >= HL_SLEEVE_B_V1010_STALL_HOLD_SEC_150M
                                                && wall_elapsed
                                                    >= (HL_SLEEVE_B_V1010_STALL_HOLD_SEC_150M
                                                        as f64)
                                                        - 120.0,
                                        ))
                                            as f64;
                                        let prog = prog_steps / 3.0;
                                        let g_a = ((adv_log - HL_SLEEVE_B_V1010_STALL_ADV_LOG_MIN)
                                            / HL_SLEEVE_B_V1010_STALL_ADV_LOG_WIDTH)
                                            .clamp(0.0, 1.0);
                                        let z_scl = (z4_val / HL_SLEEVE_B_V1070_STAGE0_Z4_SCALE)
                                            .clamp(HL_SLEEVE_B_V1090_STALL60_Z4_MIN_CLAMP, 1.0);
                                        let is_failed_orb = match side {
                                            PerpSide::Long => cck < ou_cur,
                                            PerpSide::Short => cck > ol_cur,
                                        };
                                        let nd_3 = if is_failed_orb
                                            && wc_val >= HL_SLEEVE_B_V1010_STALL_FORB_WC_MIN
                                        {
                                            let u_sub = (z4_val.max(0.0)
                                                / HL_SLEEVE_B_V1070_STAGE0_Z4_SCALE)
                                                .clamp(0.0, 1.0);
                                            let stage0_ks = HL_SLEEVE_B_V1070_STAGE0_KS_BASE
                                                + HL_SLEEVE_B_V1070_STAGE0_KS_SLOPE
                                                    * HL_SLEEVE_B_V1070_ZEFF_KD;
                                            let ks0_v = HL_SLEEVE_B_V1060_STAGE0_BASE_TRIM_ATR
                                                + stage0_ks * u_sub;
                                            Some(
                                                (init_sld
                                                    - (ks0_v
                                                        + 2.0
                                                            * HL_SLEEVE_B_V1010_STALL_KS_ATR
                                                            * prog
                                                            * g_a
                                                            * z_scl)
                                                        * atr15_cur)
                                                    .max(
                                                        HL_SLEEVE_B_V1050_FAILED_ORB_BASE_MIN_DIST,
                                                    ),
                                            )
                                        } else if wc_val >= HL_SLEEVE_B_V1090_STALL60_WC_MIN {
                                            Some(
                                                (init_sld
                                                    - (HL_SLEEVE_B_V1090_STALL60_KS_ATR
                                                        + HL_SLEEVE_B_V1010_STALL_KS_ATR
                                                            * prog
                                                            * g_a)
                                                        * z_scl
                                                        * atr15_cur)
                                                    .max(
                                                        HL_SLEEVE_B_V1050_FAILED_ORB_BASE_MIN_DIST,
                                                    ),
                                            )
                                        } else {
                                            None
                                        };
                                        if let Some(nd3) = nd_3 {
                                            new_sl = match side {
                                                PerpSide::Long => {
                                                    new_sl.max(pos.entry_px_usd * (1.0 - nd3))
                                                }
                                                PerpSide::Short => {
                                                    new_sl.min(pos.entry_px_usd * (1.0 + nd3))
                                                }
                                            };
                                            pos.stop_loss_px_usd = new_sl;
                                        }
                                    }
                                }

                                // Sequential Stage-1 (`>= 60m`, `0.55 * trail_trig <= peak_frac < 1.00 * trail_trig`)
                                // + V10.10.0 Un-Carved `SA48` (`s_acc >= 48.0`) `STAGE1_SCAR_ROUNDTRIP` Unified `max` Blend:
                                if slot_elapsed >= HL_SLEEVE_B_V1060_STAGE1_HOLD_SEC
                                    && wall_elapsed
                                        >= (HL_SLEEVE_B_V1060_STAGE1_HOLD_SEC as f64) - 120.0
                                    && peak_frac
                                        >= HL_SLEEVE_B_V1060_STAGE1_PEAK_FRAC_MIN * trail_trig
                                {
                                    let width_dz = (HL_SLEEVE_B_V1060_STAGE1_RAMP_FRAC
                                        * HL_SLEEVE_B_V1060_STAGE1_WHIP_CUT)
                                        .max(1e-9);
                                    let u_dz = ((wc_val - HL_SLEEVE_B_V1060_STAGE1_WHIP_CUT)
                                        / width_dz)
                                        .clamp(0.0, 1.0);
                                    let in_db = match side {
                                        PerpSide::Long => {
                                            cck < ou_cur
                                                * (1.0
                                                    - HL_SLEEVE_B_V1050_FAILED_ORB_DBUF_ATR
                                                        * atr15_cur)
                                        }
                                        PerpSide::Short => {
                                            cck > ol_cur
                                                * (1.0
                                                    + HL_SLEEVE_B_V1050_FAILED_ORB_DBUF_ATR
                                                        * atr15_cur)
                                        }
                                    };
                                    let u_dz_eff = if in_db { u_dz } else { 0.0 };
                                    let s_acc_val = pos
                                        .sleeve_b_s_acc_72h
                                        .filter(|s| s.is_finite())
                                        .unwrap_or(0.0);
                                    let cur_lr = side.sign()
                                        * (cck.max(1e-12) / pos.entry_px_usd.max(1e-12)).ln();
                                    let pk_px = if pos.peak_px_usd > 0.0 {
                                        pos.peak_px_usd
                                    } else {
                                        pos.entry_px_usd
                                    };
                                    let pk_lr = (side.sign()
                                        * (pk_px.max(1e-12) / pos.entry_px_usd.max(1e-12)).ln())
                                    .max(1e-12);
                                    let u_rt_v = if slot_elapsed
                                        >= HL_SLEEVE_B_V1010_STAGE1_RT_HOLD_SEC
                                        && wall_elapsed
                                            >= (HL_SLEEVE_B_V1010_STAGE1_RT_HOLD_SEC as f64) - 120.0
                                        && s_acc_val >= HL_SLEEVE_B_V1010_STAGE1_RT_SACC_MIN
                                        && z4_val > HL_SLEEVE_B_V1010_STAGE1_RT_Z4_CUT
                                        && cur_lr <= HL_SLEEVE_B_V1010_STAGE1_RT_RETAIN_MAX * pk_lr
                                    {
                                        let width_rt = (HL_SLEEVE_B_V1010_STAGE1_RT_Z4_RAMP_FRAC
                                            * HL_SLEEVE_B_V1010_STAGE1_RT_Z4_CUT)
                                            .max(1e-9);
                                        let u_rt = ((z4_val - HL_SLEEVE_B_V1010_STAGE1_RT_Z4_CUT)
                                            / width_rt)
                                            .clamp(0.0, 1.0);
                                        HL_SLEEVE_B_V1010_STAGE1_RT_KD * u_rt
                                    } else {
                                        0.0
                                    };
                                    let u_co3 = if cur_lr
                                        <= HL_SLEEVE_B_V1011_STAGE1_CO3_RETAIN_MAX * pk_lr
                                    {
                                        pos.sleeve_b_clv_orth3
                                            .filter(|v| {
                                                v.is_finite()
                                                    && *v > HL_SLEEVE_B_V1011_STAGE1_CO3_CUT
                                            })
                                            .map_or(0.0, |co3| {
                                                let width_co3 =
                                                    (HL_SLEEVE_B_V1011_STAGE1_CO3_RAMP_FRAC
                                                        * HL_SLEEVE_B_V1011_STAGE1_CO3_CUT)
                                                        .max(1e-9);
                                                HL_SLEEVE_B_V1011_STAGE1_CO3_KD
                                                    * ((co3 - HL_SLEEVE_B_V1011_STAGE1_CO3_CUT)
                                                        / width_co3)
                                                        .clamp(0.0, 1.0)
                                            })
                                    } else {
                                        0.0
                                    };
                                    let u_eff = u_dz_eff.max(u_rt_v).max(u_co3);
                                    if u_eff > 0.0 {
                                        match side {
                                            PerpSide::Long => {
                                                let sl_dz = new_sl.max(
                                                    (cck
                                                        * (1.0
                                                            - HL_SLEEVE_B_V1060_STAGE1_K_SL_ATR
                                                                * atr15_cur))
                                                        .min(
                                                            pos.entry_px_usd
                                                                * (1.0
                                                                    - HL_SLEEVE_B_V1060_STAGE1_FLOOR_ATR
                                                                        * atr15_cur),
                                                        ),
                                                );
                                                new_sl =
                                                    new_sl.max(new_sl + u_eff * (sl_dz - new_sl));
                                                pos.stop_loss_px_usd = new_sl;
                                            }
                                            PerpSide::Short => {
                                                let sl_dz = new_sl.min(
                                                    (cck
                                                        * (1.0
                                                            + HL_SLEEVE_B_V1060_STAGE1_K_SL_ATR
                                                                * atr15_cur))
                                                        .max(
                                                            pos.entry_px_usd
                                                                * (1.0
                                                                    + HL_SLEEVE_B_V1060_STAGE1_FLOOR_ATR
                                                                        * atr15_cur),
                                                        ),
                                                );
                                                new_sl =
                                                    new_sl.min(new_sl + u_eff * (sl_dz - new_sl));
                                                pos.stop_loss_px_usd = new_sl;
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        } else if pos.strategy_id == STRATEGY_SLEEVE_B
            && pos.sleeve_b_is_rollover.unwrap_or(false)
            && peak_frac < trail_trig
        {
            let now_sec = now_epoch.floor() as i64;
            let closed_15m_open = (now_sec.div_euclid(900) - 1) * 900;
            let tc_15m = closed_15m_open + 900;
            let entry_15m_slot = (pos.opened_at_epoch.floor() as i64).div_euclid(900) * 900;
            let slot_elapsed = tc_15m - entry_15m_slot;
            let wall_elapsed = (tc_15m as f64) - pos.opened_at_epoch;
            if slot_elapsed >= HL_SLEEVE_B_V1012_RO_STAGE0_HOLD_SEC
                && wall_elapsed >= (HL_SLEEVE_B_V1012_RO_STAGE0_HOLD_SEC as f64) - 120.0
                && pos.last_failed_orb_15m_close_sec != Some(tc_15m)
            {
                if let Ok(bars15) = self.bars_15m.read() {
                    if let Some(c_dq) = bars15.get(&pos.symbol) {
                        let c_15 = closed_prefix(c_dq, closed_15m_open);
                        if let Some(last_b) = c_15.last().filter(|b| b.open_sec == closed_15m_open)
                        {
                            if let Some((u, l, vwap, atr15_cur)) =
                                compute_zarattini_bands(&c_15, closed_15m_open)
                            {
                                pos.last_failed_orb_15m_close_sec = Some(tc_15m);
                                let outer_u = u.max(vwap);
                                let outer_l = l.min(vwap);
                                let in_failed_orb = match side {
                                    PerpSide::Long => last_b.close < outer_u,
                                    PerpSide::Short => last_b.close > outer_l,
                                };
                                if in_failed_orb
                                    && peak_frac
                                        < HL_SLEEVE_B_V1012_RO_STAGE0_PEAK_FRAC_MAX * trail_trig
                                {
                                    let adv_ro = -side.sign()
                                        * (last_b.close.max(1e-12) / pos.entry_px_usd.max(1e-12))
                                            .ln()
                                        / atr15_cur.max(1e-12);
                                    if adv_ro > HL_SLEEVE_B_V1012_RO_STAGE0_ADV_CUT {
                                        let init_sld = pos
                                            .initial_sl_dist_pct
                                            .filter(|d| d.is_finite() && *d > 0.0)
                                            .unwrap_or_else(|| {
                                                (pos.entry_px_usd - pos.stop_loss_px_usd).abs()
                                                    / pos.entry_px_usd.max(1e-12)
                                            });
                                        let width_ro = (HL_SLEEVE_B_V1012_RO_STAGE0_ADV_RAMP_FRAC
                                            * HL_SLEEVE_B_V1012_RO_STAGE0_ADV_CUT)
                                            .max(1e-9);
                                        let g_ro = ((adv_ro - HL_SLEEVE_B_V1012_RO_STAGE0_ADV_CUT)
                                            / width_ro)
                                            .clamp(0.0, 1.0);
                                        let trim_ro = (HL_SLEEVE_B_V1012_RO_STAGE0_K_ATR
                                            * atr15_cur)
                                            .min(HL_SLEEVE_B_V1012_RO_STAGE0_MAX_TRIM)
                                            * g_ro;
                                        let nd_ro = (init_sld - trim_ro)
                                            .max(HL_SLEEVE_B_V1012_RO_STAGE0_MIN_DIST);
                                        new_sl = match side {
                                            PerpSide::Long => {
                                                new_sl.max(pos.entry_px_usd * (1.0 - nd_ro))
                                            }
                                            PerpSide::Short => {
                                                new_sl.min(pos.entry_px_usd * (1.0 + nd_ro))
                                            }
                                        };
                                        pos.stop_loss_px_usd = new_sl;
                                    }
                                }
                            }
                        }
                    }
                }
            }
        } else if pos.strategy_id == STRATEGY_SLEEVE_C
            && side == PerpSide::Short
            && peak_frac < trail_trig
        {
            let wc_c = pos
                .sleeve_b_whip_comb
                .filter(|wc| wc.is_finite())
                .unwrap_or(0.0);
            let now_sec = now_epoch.floor() as i64;
            let closed_15m_open = (now_sec.div_euclid(900) - 1) * 900;
            let tc_15m = closed_15m_open + 900;
            let entry_15m_slot = (pos.opened_at_epoch.floor() as i64).div_euclid(900) * 900;
            let slot_elapsed = tc_15m - entry_15m_slot;
            let wall_elapsed = (tc_15m as f64) - pos.opened_at_epoch;
            if slot_elapsed >= HL_SLEEVE_C_V1012_STALL_HOLD_SEC_45M
                && wall_elapsed >= (HL_SLEEVE_C_V1012_STALL_HOLD_SEC_45M as f64) - 120.0
                && pos.last_failed_orb_15m_close_sec != Some(tc_15m)
            {
                if let Ok(bars15) = self.bars_15m.read() {
                    if let Some(c_dq) = bars15.get(&pos.symbol) {
                        let c_15 = closed_prefix(c_dq, closed_15m_open);
                        if let Some(last_b) = c_15.last().filter(|b| b.open_sec == closed_15m_open)
                        {
                            pos.last_failed_orb_15m_close_sec = Some(tc_15m);
                            let atr15_cur = compute_trimmed_atr_15m(&c_15);
                            if atr15_cur > 0.0 {
                                let init_sld = pos
                                    .initial_sl_dist_pct
                                    .filter(|d| d.is_finite() && *d > 0.0)
                                    .unwrap_or_else(|| {
                                        (pos.entry_px_usd - pos.stop_loss_px_usd).abs()
                                            / pos.entry_px_usd.max(1e-12)
                                    });
                                if peak_frac < HL_SLEEVE_C_V1090_STALL60_PEAK_FRAC_MAX * trail_trig
                                    && wc_c >= HL_SLEEVE_C_V1090_STALL60_WC_MIN
                                    && slot_elapsed >= HL_SLEEVE_B_V1090_STALL60_HOLD_SEC
                                    && wall_elapsed
                                        >= (HL_SLEEVE_B_V1090_STALL60_HOLD_SEC as f64) - 120.0
                                {
                                    let adv_c = (last_b.close - pos.entry_px_usd)
                                        / (pos.entry_px_usd * atr15_cur).max(1e-12);
                                    if adv_c > HL_SLEEVE_B_V1090_STALL60_ADV_ATR_MIN {
                                        let nd_c = (init_sld
                                            - HL_SLEEVE_C_V1090_STALL60_KS_MULT
                                                * HL_SLEEVE_B_V1090_STALL60_KS_ATR
                                                * atr15_cur)
                                            .max(HL_SLEEVE_B_V1050_FAILED_ORB_BASE_MIN_DIST);
                                        new_sl = new_sl.min(pos.entry_px_usd * (1.0 + nd_c));
                                        pos.stop_loss_px_usd = new_sl;
                                    }
                                    if slot_elapsed >= HL_SLEEVE_B_V1010_STALL_HOLD_SEC_90M
                                        && wall_elapsed
                                            >= (HL_SLEEVE_B_V1010_STALL_HOLD_SEC_90M as f64) - 120.0
                                    {
                                        let adv_log_c = (last_b.close.max(1e-12)
                                            / pos.entry_px_usd.max(1e-12))
                                        .ln()
                                            / atr15_cur.max(1e-12);
                                        if adv_log_c > HL_SLEEVE_B_V1010_STALL_ADV_LOG_MIN {
                                            let prog_steps = (u8::from(
                                                slot_elapsed
                                                    >= HL_SLEEVE_B_V1010_STALL_HOLD_SEC_90M,
                                            ) + u8::from(
                                                slot_elapsed
                                                    >= HL_SLEEVE_B_V1010_STALL_HOLD_SEC_120M
                                                    && wall_elapsed
                                                        >= (HL_SLEEVE_B_V1010_STALL_HOLD_SEC_120M
                                                            as f64)
                                                            - 120.0,
                                            ) + u8::from(
                                                slot_elapsed
                                                    >= HL_SLEEVE_B_V1010_STALL_HOLD_SEC_150M
                                                    && wall_elapsed
                                                        >= (HL_SLEEVE_B_V1010_STALL_HOLD_SEC_150M
                                                            as f64)
                                                            - 120.0,
                                            ))
                                                as f64;
                                            let prog = prog_steps / 3.0;
                                            let g_c = ((adv_log_c
                                                - HL_SLEEVE_B_V1010_STALL_ADV_LOG_MIN)
                                                / HL_SLEEVE_B_V1010_STALL_ADV_LOG_WIDTH)
                                                .clamp(0.0, 1.0);
                                            let nd_c3 = (init_sld
                                                - HL_SLEEVE_C_V1090_STALL60_KS_MULT
                                                    * (HL_SLEEVE_B_V1090_STALL60_KS_ATR
                                                        + 0.5
                                                            * HL_SLEEVE_B_V1010_STALL_KS_ATR
                                                            * prog
                                                            * g_c)
                                                    * atr15_cur)
                                                .max(HL_SLEEVE_B_V1050_FAILED_ORB_BASE_MIN_DIST);
                                            new_sl = new_sl.min(pos.entry_px_usd * (1.0 + nd_c3));
                                            pos.stop_loss_px_usd = new_sl;
                                        }
                                    }
                                }
                                let v_sc = 1.0
                                    + (last_b.close.max(1e-12) / pos.entry_px_usd.max(1e-12)).ln()
                                        / init_sld.max(1e-12);
                                if v_sc > HL_SLEEVE_C_V1012_STALL_VSC_CUT {
                                    let prg_sc = HL_SLEEVE_C_V1012_STALL_W_2700
                                        * f64::from(u8::from(
                                            slot_elapsed >= HL_SLEEVE_C_V1012_STALL_HOLD_SEC_45M
                                                && wall_elapsed
                                                    >= (HL_SLEEVE_C_V1012_STALL_HOLD_SEC_45M
                                                        as f64)
                                                        - 120.0,
                                        ))
                                        + HL_SLEEVE_C_V1012_STALL_W_3600
                                            * f64::from(u8::from(
                                                slot_elapsed >= HL_SLEEVE_B_V1090_STALL60_HOLD_SEC
                                                    && wall_elapsed
                                                        >= (HL_SLEEVE_B_V1090_STALL60_HOLD_SEC
                                                            as f64)
                                                            - 120.0,
                                            ))
                                        + HL_SLEEVE_C_V1012_STALL_W_7200
                                            * f64::from(u8::from(
                                                slot_elapsed
                                                    >= HL_SLEEVE_B_V1010_STALL_HOLD_SEC_120M
                                                    && wall_elapsed
                                                        >= (HL_SLEEVE_B_V1010_STALL_HOLD_SEC_120M
                                                            as f64)
                                                            - 120.0,
                                            ));
                                    let width_vsc = (HL_SLEEVE_C_V1012_STALL_VSC_RAMP_FRAC
                                        * HL_SLEEVE_C_V1012_STALL_VSC_CUT)
                                        .max(1e-9);
                                    let g_vsc = ((v_sc - HL_SLEEVE_C_V1012_STALL_VSC_CUT)
                                        / width_vsc)
                                        .clamp(0.0, 1.0);
                                    let nd_sc = (init_sld
                                        - HL_SLEEVE_C_V1012_STALL_KS_ATR
                                            * prg_sc
                                            * g_vsc
                                            * atr15_cur)
                                        .max(HL_SLEEVE_B_V1050_FAILED_ORB_BASE_MIN_DIST);
                                    new_sl = new_sl.min(pos.entry_px_usd * (1.0 + nd_sc));
                                    pos.stop_loss_px_usd = new_sl;
                                }
                            }
                        }
                    }
                }
            }
        }

        // 1c. V10.14.0 (`TUPLE_SYNTH_5L + TUPLE_V1014_4L`) 9-Leg Orthogonal `O(1)` Coupled `BCA/BA/CA`
        //     Two-Tier (`sel = 1,800s` on `L7..L9` and `sel = 2,700s` on `L1..L6`) Closed-`15m`
        //     Stage-0/1 Stop Shave (`d_new = max(flr, d_cur - shv * atr15_cur)` with `flr = 65 bps` `Sleeve A`
        //     / `80 bps` `Sleeve B,C`, idempotent once per `tc_15m` via `last_v1013_shave_15m_close_sec`):
        let now_sec_shv = now_epoch.floor() as i64;
        let closed_15m_open_shv = (now_sec_shv.div_euclid(900) - 1) * 900;
        let tc_15m_shv = closed_15m_open_shv + 900;
        let entry_15m_slot_shv = (pos.opened_at_epoch.floor() as i64).div_euclid(900) * 900;
        let slot_elapsed_shv = tc_15m_shv - entry_15m_slot_shv;
        let wall_elapsed_shv = (tc_15m_shv as f64) - pos.opened_at_epoch;
        let shv_v1014 = self.eval_pos_s01_shave(pos, slot_elapsed_shv, wall_elapsed_shv);
        if shv_v1014 > 0.0 && pos.last_v1013_shave_15m_close_sec != Some(tc_15m_shv) {
            let closed_15m_open = closed_15m_open_shv;
            let tc_15m = tc_15m_shv;
            {
                if let Ok(bars15) = self.bars_15m.read() {
                    if let Some(c_dq) = bars15.get(&pos.symbol) {
                        let c_15 = closed_prefix(c_dq, closed_15m_open);
                        if c_15.last().is_some_and(|b| b.open_sec == closed_15m_open) {
                            if let Some((_, _, _, atr15_cur)) =
                                compute_zarattini_bands(&c_15, closed_15m_open)
                            {
                                pos.last_v1013_shave_15m_close_sec = Some(tc_15m);
                                if atr15_cur > 0.0 {
                                    let flr = if pos.strategy_id == STRATEGY_SLEEVE_A {
                                        HL_SLEEVE_A_V1013_SHAVE_MIN_DIST
                                    } else {
                                        HL_SLEEVE_BC_V1013_SHAVE_MIN_DIST
                                    };
                                    let d_cur = match side {
                                        PerpSide::Long => {
                                            1.0 - new_sl / pos.entry_px_usd.max(1e-12)
                                        }
                                        PerpSide::Short => {
                                            new_sl / pos.entry_px_usd.max(1e-12) - 1.0
                                        }
                                    };
                                    if d_cur > flr {
                                        let d_new = (d_cur - shv_v1014 * atr15_cur).max(flr);
                                        new_sl = match side {
                                            PerpSide::Long => {
                                                new_sl.max(pos.entry_px_usd * (1.0 - d_new))
                                            }
                                            PerpSide::Short => {
                                                new_sl.min(pos.entry_px_usd * (1.0 + d_new))
                                            }
                                        };
                                        pos.stop_loss_px_usd = new_sl;
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        // 2. Hard Stop-Loss / Ratcheted Trailing Stop (`4.5 bps` taker):
        //    Exchange stop-market orders trigger when top-of-book (`best_bid` Long / `best_ask`
        //    Short) crosses `new_sl`, then sweep L2 depth (`exit_vwap_px`) for realistic Taker
        //    slippage — preventing deep-level L20 book impact from false-triggering a stop while
        //    BBO/mid is still comfortably inside profit.
        let stop_hit = match side {
            PerpSide::Long => best_bid <= new_sl,
            PerpSide::Short => best_ask >= new_sl,
        };
        if stop_hit {
            let ratcheted_in_profit = match side {
                PerpSide::Long => new_sl > pos.entry_px_usd,
                PerpSide::Short => new_sl < pos.entry_px_usd,
            };
            let reason = if ratcheted_in_profit {
                "Price-ratchet stop"
            } else {
                "Hard stop-loss"
            };
            return Some(build_hl_exit_decision(
                pos,
                side,
                qty,
                exit_vwap_px,
                book.mid_px,
                HL_TAKER_FEE_RATE,
                HL_TAKER_FEE_BPS,
                new_sl,
                reason,
                &book,
                &ctx,
            ));
        }

        // 3. Sleeve B (`HL_SLEEVE_B_ZARATTINI`) 15m VWAP/Band Close-Back & 23:45 UTC EOD Exit
        if pos.strategy_id == STRATEGY_SLEEVE_B {
            let now_sec = now_epoch.floor() as i64;
            let utc_min = ((now_sec.rem_euclid(86_400)) / 60) as u32;
            if utc_min >= 23 * 60 + 45 && hold_secs >= 60.0 {
                return Some(build_hl_exit_decision(
                    pos,
                    side,
                    qty,
                    exit_vwap_px,
                    book.mid_px,
                    HL_TAKER_FEE_RATE,
                    HL_TAKER_FEE_BPS,
                    new_sl,
                    "UTC EOD flat exit",
                    &book,
                    &ctx,
                ));
            }
            if let Ok(bars15) = self.bars_15m.read() {
                if let Some(c_dq) = bars15.get(&pos.symbol) {
                    let closed_15m_open = ((now_sec / 900) - 1) * 900;
                    let c_15 = closed_prefix(c_dq, closed_15m_open);
                    if let Some(last_b) = c_15.last() {
                        if (last_b.open_sec + 900) as f64 > pos.opened_at_epoch + 60.0 {
                            if let Some((u, l, vwap, _)) =
                                compute_zarattini_bands(&c_15, last_b.open_sec)
                            {
                                // Inner trailing close-back (`u.min(vwap)` for Long, `l.max(vwap)` for Short)
                                // so expanding intraday outer bands never cannibalize profitable trends!
                                let band = match side {
                                    PerpSide::Long => u.min(vwap),
                                    PerpSide::Short => l.max(vwap),
                                };
                                pos.dynamic_band_px_usd = Some(band);
                                let close_back = match side {
                                    PerpSide::Long => last_b.close < band,
                                    PerpSide::Short => last_b.close > band,
                                };
                                if close_back {
                                    return Some(build_hl_exit_decision(
                                        pos,
                                        side,
                                        qty,
                                        exit_vwap_px,
                                        book.mid_px,
                                        HL_TAKER_FEE_RATE,
                                        HL_TAKER_FEE_BPS,
                                        new_sl,
                                        "Zarattini VWAP/band close-back",
                                        &book,
                                        &ctx,
                                    ));
                                }
                            }
                        }
                    }
                }
            }
        }

        // 4. Max-Hold Horizon Expiry (`9,000s` on Sleeve A)
        if pos.max_hold_seconds > 0.0 && hold_secs >= pos.max_hold_seconds {
            return Some(build_hl_exit_decision(
                pos,
                side,
                qty,
                exit_vwap_px,
                book.mid_px,
                HL_TAKER_FEE_RATE,
                HL_TAKER_FEE_BPS,
                new_sl,
                "Horizon time-stop exit",
                &book,
                &ctx,
            ));
        }

        Some(HlExitDecision {
            should_exit: false,
            exit_px_usd: exit_vwap_px,
            mark_mid_px: book.mid_px,
            exit_fee_usd: 0.0,
            fee_bps: HL_TAKER_FEE_BPS,
            net_pnl_usd: 0.0,
            proceeds_usd: 0.0,
            new_stop_px_usd: new_sl,
            reason: "HOLD",
            quote_observed_at_epoch: book.updated_at_epoch,
            depth_usd: book.top5_depth_usd,
            spread_bps: book.spread_bps,
            funding_1h_bps: ctx.funding_1h * 10_000.0,
            premium_bps: ctx.premium_bps,
        })
    }

    /// Build a live, read-only 18-coin Hyperliquid Perpetual CLOB telemetry snapshot for the
    /// dashboard UI (`/api/v5/status` & `/ws`) without mutating watermarks or trading state.
    pub fn build_dashboard_telemetry(
        &self,
        now_epoch: f64,
        trading_equity_usd: f64,
        initial_capital_usd: f64,
        open_positions: &std::collections::BTreeMap<String, HftPosition>,
        cooldowns: &std::collections::BTreeMap<String, f64>,
    ) -> crate::schema::HlDashboardTelemetry {
        let (scale, dd_guard_active) =
            self.compute_sizing_scale(trading_equity_usd, initial_capital_usd, false);
        let now_sec = now_epoch.floor().max(0.0) as i64;
        let next_5m_close_in_sec = (300 - now_sec.rem_euclid(300)) as u32;
        let next_15m_close_in_sec = (900 - now_sec.rem_euclid(900)) as u32;
        let utc_min = ((now_sec.rem_euclid(86_400)) / 60) as u32;
        let (utc_session_phase, sb_sess_w) = if utc_min < 30 {
            ("ANCHOR (00:00-00:30 UTC)", HL_SLEEVE_B_SESSION_WEIGHT_ASIA)
        } else if utc_min < 480 {
            (
                "ACTIVE · ASIA 0.50x (00:30-08:00 UTC)",
                HL_SLEEVE_B_SESSION_WEIGHT_ASIA,
            )
        } else if utc_min < 1_020 {
            (
                "ACTIVE · CORE 1.20x (08:00-17:00 UTC)",
                HL_SLEEVE_B_SESSION_WEIGHT_CORE,
            )
        } else if utc_min < 1_230 {
            (
                "ACTIVE · POST-LDN LULL 0.30x (17:00-20:30 UTC)",
                HL_SLEEVE_B_SESSION_WEIGHT_POST_LDN_LULL,
            )
        } else if utc_min < 1_395 {
            (
                "ACTIVE · LATE US 0.65x (20:30-23:15 UTC)",
                HL_SLEEVE_B_SESSION_WEIGHT_LATE_US,
            )
        } else if utc_min < 1_424 {
            (
                "PRE-EOD HOLD (23:15-23:44 UTC)",
                HL_SLEEVE_B_SESSION_WEIGHT_LATE_US,
            )
        } else if utc_min == 1_424 {
            (
                "MAKER EOD PRE-QUOTE (23:44 UTC)",
                HL_SLEEVE_B_SESSION_WEIGHT_LATE_US,
            )
        } else {
            (
                "EOD FLAT (23:45-00:00 UTC)",
                HL_SLEEVE_B_SESSION_WEIGHT_LATE_US,
            )
        };
        let utc_session_phase = utc_session_phase.to_string();

        let sleeve_a_open_slots = open_positions
            .values()
            .filter(|p| p.strategy_id == STRATEGY_SLEEVE_A)
            .count();
        let sleeve_b_open_slots = open_positions
            .values()
            .filter(|p| p.strategy_id == STRATEGY_SLEEVE_B)
            .count();
        let sleeve_c_open_slots = open_positions
            .values()
            .filter(|p| p.strategy_id == STRATEGY_SLEEVE_C)
            .count();

        let books = self.books.read().expect("hl books lock");
        let book_ewma = self.book_ewma.read().expect("hl book ewma lock");
        let ctxs = self.ctxs.read().expect("hl ctxs lock");
        let bars5 = self.bars_5m.read().expect("hl 5m lock");
        let bars15 = self.bars_15m.read().expect("hl 15m lock");

        let closed_5m_open = ((now_sec / 300) - 1) * 300;
        let closed_15m_open = ((now_sec / 900) - 1) * 900;

        // 1. Continuous Sleeve A leader diagnostics (even below 2.20 sigma trigger)
        let mut lead_15m_ret_pct = None;
        let mut lead_z_score = None;
        let mut lead_vol_ratio = None;
        let mut lead_synced = false;
        let mut lead_g1_pass = false;
        let mut r_lead_15m_val = 0.0;
        let mut r_lead_hist: Vec<(i64, f64)> = Vec::new();
        if let (Some(btc_b), Some(sol_b)) = (bars5.get("BTC"), bars5.get("SOL")) {
            let btc_cl = closed_prefix(btc_b, closed_5m_open);
            let sol_cl = closed_prefix(sol_b, closed_5m_open);
            let nb = btc_cl.len();
            let ns = sol_cl.len();
            if nb >= 292 && ns >= 292 {
                let r_btc_15m = btc_cl[nb - 1].close / btc_cl[nb - 4].close - 1.0;
                let r_sol_15m = sol_cl[ns - 1].close / sol_cl[ns - 4].close - 1.0;
                lead_synced = (r_btc_15m > 0.0) == (r_sol_15m > 0.0) && r_btc_15m != 0.0;
                r_lead_15m_val = 0.5 * (r_btc_15m + r_sol_15m);
                lead_15m_ret_pct = Some(r_lead_15m_val * 100.0);
                let mut lead_5m = Vec::with_capacity(288);
                let mut vol_btc_sum = 0.0;
                let mut vol_sol_sum = 0.0;
                for k in 0..288 {
                    let ib = nb - 291 + k;
                    let is_ = ns - 291 + k;
                    let rb = btc_cl[ib].close / btc_cl[ib - 1].close - 1.0;
                    let rs = sol_cl[is_].close / sol_cl[is_ - 1].close - 1.0;
                    if btc_cl[ib].open_sec == sol_cl[is_].open_sec {
                        let rl = 0.5 * (rb + rs);
                        lead_5m.push(rl);
                        r_lead_hist.push((btc_cl[ib].open_sec, rl));
                    }
                    vol_btc_sum += btc_cl[ib].volume_usd;
                    vol_sol_sum += sol_cl[is_].volume_usd;
                }
                if lead_5m.len() >= 200 {
                    let sd_lead_15m = (std_dev(&lead_5m) * 3.0_f64.sqrt()).max(1e-6);
                    lead_z_score = Some(r_lead_15m_val / sd_lead_15m);
                    let cur_v_b = btc_cl[nb - 3..nb].iter().map(|b| b.volume_usd).sum::<f64>();
                    let cur_v_s = sol_cl[ns - 3..ns].iter().map(|b| b.volume_usd).sum::<f64>();
                    let vr = 0.5
                        * (cur_v_b / ((vol_btc_sum / 288.0) * 3.0).max(1.0)
                            + cur_v_s / ((vol_sol_sum / 288.0) * 3.0).max(1.0));
                    lead_vol_ratio = Some(vr);
                    let common = btc_cl[nb - 1].open_sec.min(sol_cl[ns - 1].open_sec);
                    if let Some((_, _, _, g1, _)) = compute_leader_impulse(&btc_cl, &sol_cl, common)
                    {
                        lead_g1_pass = g1;
                    }
                }
            }
        }

        // 2. Macro BTC (MAC-0) 15m state
        let btc_mid_px = books.get("BTC").map(|b| b.mid_px).filter(|&v| v > 0.0);
        let (mut btc_ema24, mut btc_ema72, mut btc_ema_spread_bps) = (None, None, None);
        let mut macro_regime = "WARMING".to_string();
        if let Some(btc_15_dq) = bars15.get("BTC") {
            let btc_15 = closed_prefix(btc_15_dq, closed_15m_open);
            if btc_15.len() >= 100 {
                let (e24, e72) = ema_pair_15m(&btc_15);
                let ref_px = btc_mid_px.unwrap_or_else(|| btc_15.last().map_or(e24, |b| b.close));
                btc_ema24 = Some(e24);
                btc_ema72 = Some(e72);
                if e72 > 0.0 {
                    btc_ema_spread_bps = Some((e24 / e72 - 1.0) * 10_000.0);
                }
                macro_regime = if ref_px > e24 && e24 > e72 {
                    "BULL_ARMED".to_string()
                } else if ref_px < e24 && e24 < e72 {
                    "BEAR_ARMED".to_string()
                } else {
                    "COIL_TRANSITION".to_string()
                };
            }
        }

        // 3. Per-coin 18-perp telemetry matrix
        let aoib_pbd_map =
            compute_elpo12_n91_aoib_pbd_beta4_72h_from_deques(&bars15, closed_15m_open + 900);
        let v1050_vwhip_map =
            compute_v1050_v_whip_z12_24h_from_deques(&bars15, closed_15m_open + 900);
        let v1070_z4_map = compute_v1070_z4_72h_from_deques(&bars15, closed_15m_open + 900);
        let v1080_s_acc_map = compute_v1080_s_acc_72h_from_deques(&bars15, closed_15m_open + 900);
        let v1090_z6_z24_map = compute_v1090_z6_z24_1h_from_deques(&bars15, closed_15m_open + 900);
        let v1010_ws_map =
            compute_v1010_wick_supply_orth_24h_from_deques(&bars15, closed_15m_open + 900);
        let v1011_vr_clv_map =
            compute_v1011_vr6_clv_24h_from_deques(&bars15, closed_15m_open + 900);
        let v1012_o1_map = compute_v1012_vr18_sv72_72h_from_deques(&bars15, closed_15m_open + 900);
        let v1013_o1_map = {
            let empty_fh: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            let rate_guard = self.settled_funding_rate_72h.read().ok();
            let prem_guard = self.settled_funding_72h.read().ok();
            compute_v1014_o1_72h_from_deques(
                &bars15,
                rate_guard.as_deref().unwrap_or(&empty_fh),
                prem_guard.as_deref().unwrap_or(&empty_fh),
                closed_15m_open + 900,
            )
        };
        let (jpa_exc_map, v1042_add_map, v1080_sc_ign_map) = self
            .settled_funding_72h
            .read()
            .ok()
            .map(|settled_fh| {
                (
                    compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_70h_exc_from_deques(
                        &bars15,
                        &settled_fh,
                        closed_15m_open + 900,
                    ),
                    compute_v1042_s_add_72h_from_deques(
                        &bars15,
                        &settled_fh,
                        closed_15m_open + 900,
                    ),
                    compute_v1080_sc_ign_72h_from_map(&settled_fh, closed_15m_open + 900),
                )
            })
            .unwrap_or_default();
        use crate::schema::{HlCoinTelemetry, HlListingStatus};
        let mut coins = Vec::with_capacity(HL_PERP_UNIVERSE.len());
        let mut fresh_books_count = 0;
        let mut warm_5m_count = 0;
        let mut warm_15m_count = 0;
        let lead_side = if r_lead_15m_val >= 0.0 {
            PerpSide::Long
        } else {
            PerpSide::Short
        };
        for &coin in HL_PERP_UNIVERSE {
            let tok_key = hl_token_key(coin);
            let held = open_positions.get(&tok_key);
            let cooldown_rem_sec = cooldowns
                .get(&tok_key)
                .map(|&exp| (exp - now_epoch).ceil().max(0.0) as u64)
                .unwrap_or(0);
            let sleeve_c_cooldown_rem_sec = cooldowns
                .get(&hl_sleeve_c_cooldown_key(coin))
                .map(|&exp| (exp - now_epoch).ceil().max(0.0) as u64)
                .unwrap_or(0);

            let ctx = ctxs.get(coin);
            let listing_status = match ctx {
                Some(c) if c.is_delisted => Some(HlListingStatus::Delisted),
                Some(_) => Some(HlListingStatus::Active),
                None if !ctxs.is_empty() => Some(HlListingStatus::Unlisted),
                None => None,
            };
            // A listing can disappear between updates. Preserve exposure and
            // cooldowns, but do not present cached quotes or bars as live.
            if matches!(
                listing_status,
                Some(HlListingStatus::Delisted | HlListingStatus::Unlisted)
            ) {
                coins.push(HlCoinTelemetry {
                    coin: coin.to_string(),
                    listing_status,
                    held_side: held.and_then(|p| p.side.clone()),
                    held_strategy: held.map(|p| p.strategy_id.clone()),
                    cooldown_rem_sec,
                    sleeve_c_cooldown_rem_sec,
                    ..Default::default()
                });
                continue;
            }
            warm_5m_count += usize::from(bars5.get(coin).is_some_and(|dq| dq.len() >= 292));
            warm_15m_count += usize::from(bars15.get(coin).is_some_and(|dq| dq.len() >= 672));
            let bk = books.get(coin);
            let mid_px = bk.map(|b| b.mid_px).filter(|&v| v > 0.0);
            let spread_bps = bk.map(|b| b.spread_bps);
            let eff_spread_bps = bk.map(|b| {
                book_ewma
                    .get(coin)
                    .filter(|&&(_, _, ts)| {
                        (0.0..=HL_MAX_BOOK_STALENESS_SECONDS).contains(&(now_epoch - ts))
                    })
                    .map_or(b.spread_bps, |&(spr, _, _)| spr)
            });
            let obi_5 = bk.map(|b| b.obi_5);
            let top5_depth_usd = bk.map(|b| b.top5_depth_usd);
            let book_age_sec = bk.map(|b| (now_epoch - b.updated_at_epoch).max(0.0));

            let day_ntl_vlm_usd = ctx.map(|c| c.day_ntl_vlm);
            let open_interest_usd = ctx.map(|c| c.open_interest_usd);
            let funding_1h_bps = ctx.map(|c| c.funding_1h * 10_000.0);
            let premium_bps = ctx.map(|c| c.premium_bps);
            let z_prem_72h = ctx.map(|c| self.premium_zscore(coin, c.premium_bps));

            let (
                mut ema24_15m,
                mut ema72_15m,
                mut ema_acc_10h_bps,
                mut ps_gam_24h,
                mut lmsw_c2_24h,
                mut jkl_nc2_24h,
                mut zarattini_upper,
                mut zarattini_lower,
                mut vwap_00z,
                mut atr15_pct,
                mut dist_upper_bps,
                mut dist_lower_bps,
                mut z_ema24,
            ) = (
                None, None, None, None, None, None, None, None, None, None, None, None, None,
            );
            let mut trend_15m = "WARMING".to_string();

            if let Some(c_dq) = bars15.get(coin) {
                let c_15 = closed_prefix(c_dq, closed_15m_open);
                if c_15.len() >= 100 {
                    let (e24, e72) = ema_pair_15m(&c_15);
                    let ref_px = mid_px.unwrap_or_else(|| c_15.last().map_or(e24, |b| b.close));
                    ema24_15m = Some(e24);
                    ema72_15m = Some(e72);
                    let (raw_ps, raw_c2, raw_nc2) = coin_ps_lmsw_jkl_24h(&c_15);
                    ps_gam_24h = Some((raw_ps * 10_000.0).round() / 10_000.0);
                    lmsw_c2_24h = Some((raw_c2 * 10_000.0).round() / 10_000.0);
                    jkl_nc2_24h = raw_nc2.map(|v| (v * 10_000.0).round() / 10_000.0);
                    trend_15m = if ref_px > e24 && e24 > e72 {
                        "BULL".to_string()
                    } else if ref_px < e24 && e24 < e72 {
                        "BEAR".to_string()
                    } else {
                        "COIL".to_string()
                    };
                    if c_15.len() > HL_SLEEVE_B_ROLLOVER_LOOKBACK_BARS_15M && e24 != e72 {
                        let dir_side = if e24 >= e72 {
                            PerpSide::Long
                        } else {
                            PerpSide::Short
                        };
                        ema_acc_10h_bps = Some(round2(coin_ema_spread_accel_10h_bps(
                            &c_15, dir_side, e24, e72,
                        )));
                    }
                    if c_15.len() >= 300 {
                        if let Some(last_b) = c_15.last() {
                            if let Some((u, l, vw, atr)) =
                                compute_zarattini_bands(&c_15, last_b.open_sec)
                            {
                                zarattini_upper = Some(u);
                                zarattini_lower = Some(l);
                                vwap_00z = Some(vw);
                                atr15_pct = Some(atr);
                                let outer_u = u.max(vw);
                                let outer_l = l.min(vw);
                                if outer_u > 0.0 && ref_px > 0.0 {
                                    dist_upper_bps = Some((ref_px / outer_u - 1.0) * 10_000.0);
                                }
                                if outer_l > 0.0 && ref_px > 0.0 {
                                    dist_lower_bps = Some((1.0 - ref_px / outer_l) * 10_000.0);
                                }
                                let daily_diff_sigma = (atr * 96.0_f64.sqrt()).max(1e-6);
                                if e24 > 0.0 && ref_px > 0.0 {
                                    z_ema24 = Some((ref_px / e24 - 1.0).abs() / daily_diff_sigma);
                                }
                            }
                        }
                    }
                }
            }

            let (mut beta_lead, mut r2_lead, mut lag_15m_bps) = (None, None, None);
            if !matches!(coin, "BTC" | "SOL") && !r_lead_hist.is_empty() {
                if let Some(f_dq) = bars5.get(coin) {
                    let f_cl = closed_prefix(f_dq, closed_5m_open);
                    if let Some((b_trim, r2, _, _, rf15, _, _)) =
                        compute_follower_stats(&f_cl, &r_lead_hist, lead_side)
                    {
                        beta_lead = Some(b_trim);
                        r2_lead = Some(r2);
                        lag_15m_bps =
                            Some(lead_side.sign() * (b_trim * r_lead_15m_val - rf15) * 10_000.0);
                    }
                }
            }

            let vol_ok =
                ctx.is_some_and(|c| !c.is_delisted && c.day_ntl_vlm >= HL_MIN_24H_VOLUME_USD);
            let book_fresh = bk.is_some_and(|b| b.is_fresh_at(now_epoch));
            fresh_books_count += usize::from(book_fresh);
            let sleeve_b_eligible = vol_ok
                && book_fresh
                && eff_spread_bps.is_some_and(|s| s <= 3.0)
                && spread_bps.is_some_and(|s| s <= 6.0);
            let sleeve_c_eligible = sleeve_b_eligible
                && ctx.is_some_and(|c| c.funding_1h >= HL_SLEEVE_C_MIN_FUNDING_1H);
            let sleeve_a_eligible = vol_ok
                && book_fresh
                && !matches!(coin, "BTC" | "SOL")
                && eff_spread_bps.is_some_and(|s| s <= 12.0)
                && beta_lead.is_some_and(|b| b >= 1.08)
                && r2_lead.is_some_and(|r| r >= 0.55);

            coins.push(HlCoinTelemetry {
                coin: coin.to_string(),
                listing_status,
                mid_px,
                spread_bps,
                eff_spread_bps,
                obi_5,
                top5_depth_usd,
                book_age_sec,
                day_ntl_vlm_usd,
                open_interest_usd,
                funding_1h_bps,
                premium_bps,
                z_prem_72h,
                ema24_15m,
                ema72_15m,
                ema_acc_10h_bps,
                ps_gam_24h,
                lmsw_c2_24h,
                jkl_nc2_24h,
                aoib_pbd_beta4_72h: aoib_pbd_map.get(coin).map(|v| round2(*v)),
                dlnt_dglrng1h_aprm_exc_70h: jpa_exc_map.get(coin).map(|v| round2(*v)),
                v1042_s_add_72h: v1042_add_map.get(coin).map(|&(sp, sm)| {
                    round2(match trend_15m.as_str() {
                        "BULL" => sp,
                        "BEAR" => sm,
                        _ => sp.max(sm),
                    })
                }),
                v1050_v_whip_z12_24h: v1050_vwhip_map.get(coin).map(|&(vp, vm)| {
                    round2(match trend_15m.as_str() {
                        "BULL" => vp,
                        "BEAR" => vm,
                        _ => vp.max(vm),
                    })
                }),
                v1050_whip_comb_72h: v1042_add_map.get(coin).map(|&(sp, sm)| {
                    let (vp, vm) = v1050_vwhip_map.get(coin).copied().unwrap_or((0.0, 0.0));
                    let wp = sp + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF * vp;
                    let wm = sm + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF * vm;
                    round2(match trend_15m.as_str() {
                        "BULL" => wp,
                        "BEAR" => wm,
                        _ => wp.max(wm),
                    })
                }),
                v1070_z4_72h: v1070_z4_map.get(coin).map(|&(zp, zm)| {
                    round2(match trend_15m.as_str() {
                        "BULL" => zp,
                        "BEAR" => zm,
                        _ => zp.max(zm),
                    })
                }),
                v1080_s_acc_72h: v1080_s_acc_map.get(coin).map(|&(sap, sam)| {
                    round2(match trend_15m.as_str() {
                        "BEAR" => sam,
                        _ => sap,
                    })
                }),
                v1080_sc_ign_zcs0: v1080_sc_ign_map
                    .get(coin)
                    .map(|&(_, z_cs0, _)| round2(z_cs0)),
                v1090_z6_burst: v1090_z6_z24_map.get(coin).and_then(|&((z6p, z6m), _)| {
                    let z6_dir = match trend_15m.as_str() {
                        "BEAR" => z6m,
                        _ => z6p,
                    };
                    let (Some(px), Some(e24), Some(atr)) = (mid_px, ema24_15m, atr15_pct) else {
                        return None;
                    };
                    if px <= 0.0 || e24 <= 0.0 || atr <= 0.0 {
                        return None;
                    }
                    let z24_l = (px / e24).ln().abs() / (atr * 96.0_f64.sqrt()).max(1e-6);
                    Some(((z6_dir - z24_l) * 10_000.0).round() / 10_000.0)
                }),
                v1090_z24_orth: v1090_z6_z24_map
                    .get(coin)
                    .zip(v1080_s_acc_map.get(coin))
                    .map(|(&(_, (z24p, z24m)), &(sap, sam))| {
                        let (z24_dir, sa_dir) = match trend_15m.as_str() {
                            "BEAR" => (z24m, sam),
                            _ => (z24p, sap),
                        };
                        let orth = z24_dir
                            - HL_SLEEVE_B_V1090_Z24_ORTH_BETA_SACC
                                * sa_dir.clamp(
                                    -HL_SLEEVE_B_V1090_Z24_ORTH_SACC_CLIP,
                                    HL_SLEEVE_B_V1090_Z24_ORTH_SACC_CLIP,
                                );
                        (orth * 10_000.0).round() / 10_000.0
                    }),
                v1010_ws6_orth: v1010_ws_map.get(coin).map(|&((ol, _), (os, _))| {
                    let v = match trend_15m.as_str() {
                        "BEAR" => os,
                        _ => ol,
                    };
                    (v * 10_000.0).round() / 10_000.0
                }),
                v1010_ws_adj: v1010_ws_map.get(coin).map(|&((_, al), (_, as_))| {
                    let v = match trend_15m.as_str() {
                        "BEAR" => as_,
                        _ => al,
                    };
                    (v * 10_000.0).round() / 10_000.0
                }),
                v1011_vr6_orth: v1011_vr_clv_map
                    .get(coin)
                    .map(|&(_, vro, _)| (vro * 10_000.0).round() / 10_000.0),
                v1011_clv_orth3: v1011_vr_clv_map
                    .get(coin)
                    .and_then(|&(_, _, clv_p)| clv_p)
                    .zip(v1010_ws_map.get(coin))
                    .zip(v1090_z6_z24_map.get(coin))
                    .zip(v1080_s_acc_map.get(coin))
                    .map(
                        |((((cl, cs), &((_, al), (_, as_))), &(_, (z24p, z24m))), &(sap, sam))| {
                            let (clv_d, ws_a, z24_d, sa_d) = match trend_15m.as_str() {
                                "BEAR" => (cs, as_, z24m, sam),
                                _ => (cl, al, z24p, sap),
                            };
                            let co3 = compute_v1011_clv_orth3(clv_d, ws_a, z24_d, sa_d);
                            (co3 * 10_000.0).round() / 10_000.0
                        },
                    ),
                v1012_vr18_o1: v1012_o1_map
                    .get(coin)
                    .and_then(|&(vr_opt, _)| vr_opt)
                    .zip(v1011_vr_clv_map.get(coin))
                    .map(|(vr_r, &(_, vro, _))| {
                        let o1 = compute_v1012_vr18_72_o1(vr_r, vro);
                        (o1 * 10_000.0).round() / 10_000.0
                    }),
                v1012_sv72_o1: v1012_o1_map
                    .get(coin)
                    .zip(v1011_vr_clv_map.get(coin).and_then(|&(_, _, clv_p)| clv_p))
                    .zip(v1010_ws_map.get(coin))
                    .zip(v1090_z6_z24_map.get(coin))
                    .zip(v1080_s_acc_map.get(coin))
                    .map(
                        |(
                            (
                                ((&(_, (sv_l, sv_s)), (cl, cs)), &((_, al), (_, as_))),
                                &(_, (z24p, z24m)),
                            ),
                            &(sap, sam),
                        )| {
                            let (sv_d, clv_d, ws_a, z24_d, sa_d) = match trend_15m.as_str() {
                                "BEAR" => (sv_s, cs, as_, z24m, sam),
                                _ => (sv_l, cl, al, z24p, sap),
                            };
                            let co3 = compute_v1011_clv_orth3(clv_d, ws_a, z24_d, sa_d);
                            let sv_o1 = compute_v1012_sv72_o1(sv_d, co3);
                            (sv_o1 * 10_000.0).round() / 10_000.0
                        },
                    ),
                v1013_c18n_o1: v1013_o1_map.get(coin).map(|p| {
                    let v = match trend_15m.as_str() {
                        "BEAR" => p.c18n_o1.1,
                        _ => p.c18n_o1.0,
                    };
                    (v * 10_000.0).round() / 10_000.0
                }),
                v1013_fb1c_o1: v1013_o1_map.get(coin).and_then(|p| p.fb1c_o1).map(|fb| {
                    let v = match trend_15m.as_str() {
                        "BEAR" => fb.1,
                        _ => fb.0,
                    };
                    (v * 10_000.0).round() / 10_000.0
                }),
                v1013_kf48p_o1: v1013_o1_map
                    .get(coin)
                    .map(|p| (p.kf48p_o1 * 10_000.0).round() / 10_000.0),
                v1013_f_disp_o1: v1013_o1_map
                    .get(coin)
                    .and_then(|p| p.f_disp_o1)
                    .map(|v| (v * 10_000.0).round() / 10_000.0),
                v1013_brcp_o1: v1013_o1_map
                    .get(coin)
                    .map(|p| (p.brcp_o1 * 10_000.0).round() / 10_000.0),
                v1014_fp_ret_div_o1: v1013_o1_map
                    .get(coin)
                    .and_then(|p| p.fp_ret_div_o1)
                    .map(|v| (v * 10_000.0).round() / 10_000.0),
                v1014_part18_o1: v1013_o1_map
                    .get(coin)
                    .map(|p| (p.part18_o1 * 10_000.0).round() / 10_000.0),
                v1014_f_flip72_o1: v1013_o1_map
                    .get(coin)
                    .and_then(|p| p.f_flip72_o1)
                    .map(|v| (v * 10_000.0).round() / 10_000.0),
                v1014_vov72_o1: v1013_o1_map
                    .get(coin)
                    .map(|p| (p.vov72_o1 * 10_000.0).round() / 10_000.0),
                v1015_clv_acc12_48_o1: v1013_o1_map.get(coin).map(|p| {
                    let v = match trend_15m.as_str() {
                        "BEAR" => p.clv_acc12_48_o1.1,
                        _ => p.clv_acc12_48_o1.0,
                    };
                    (v * 10_000.0).round() / 10_000.0
                }),
                v1015_n_tail18_72_o1: v1013_o1_map
                    .get(coin)
                    .map(|p| (p.n_tail18_72_o1 * 10_000.0).round() / 10_000.0),
                v1015_r_ac1_24_72_o1: v1013_o1_map
                    .get(coin)
                    .map(|p| (p.r_ac1_24_72_o1 * 10_000.0).round() / 10_000.0),
                v1015_n_nt_ac1_72_o1: v1013_o1_map
                    .get(coin)
                    .map(|p| (p.n_nt_ac1_72_o1 * 10_000.0).round() / 10_000.0),
                v1015_n_p_imp12_72_o1: v1013_o1_map.get(coin).and_then(|p| p.n_p_imp12_72_o1).map(
                    |pi| {
                        let v = match trend_15m.as_str() {
                            "BEAR" => pi.1,
                            _ => pi.0,
                        };
                        (v * 10_000.0).round() / 10_000.0
                    },
                ),
                trend_15m,
                zarattini_upper,
                zarattini_lower,
                vwap_00z,
                atr15_pct,
                dist_upper_bps,
                dist_lower_bps,
                z_ema24,
                beta_lead,
                r2_lead,
                lag_15m_bps,
                sleeve_a_eligible,
                sleeve_b_eligible,
                sleeve_c_eligible,
                held_side: held.and_then(|p| p.side.clone()),
                held_strategy: held.map(|p| p.strategy_id.clone()),
                cooldown_rem_sec,
                sleeve_c_cooldown_rem_sec,
            });
        }

        let sa_notional = round2(HL_SLEEVE_A_BASE_NOTIONAL_USD * scale);
        let sa_margin = round2(sa_notional / HL_ISO_MARGIN_DIVISOR);
        let sa_risk = round2(HL_SLEEVE_A_BASE_RISK_USD * scale);
        let sb_eff_scale = scale * sb_sess_w;
        let sb_notional = round2(HL_SLEEVE_B_BASE_NOTIONAL_USD * sb_eff_scale);
        let sb_margin = round2(sb_notional / HL_ISO_MARGIN_DIVISOR);
        let sb_risk = round2(HL_SLEEVE_B_BASE_RISK_USD * sb_eff_scale);
        let sc_eff_scale = scale * HL_SLEEVE_C_RISK_WEIGHT;
        let sc_notional = round2(HL_SLEEVE_B_BASE_NOTIONAL_USD * sc_eff_scale);
        let sc_margin = round2(sc_notional / HL_ISO_MARGIN_DIVISOR);
        let sc_risk = round2(HL_SLEEVE_B_BASE_RISK_USD * sc_eff_scale);

        let mut recent_depth_count = 0;
        let mut full_depth_count = 0;
        if let Ok(depth) = self.depth_epoch.read() {
            for &coin in HL_PERP_UNIVERSE {
                if let Some(clock) = depth.get(coin).filter(|_| books.contains_key(coin)) {
                    recent_depth_count +=
                        usize::from((-0.5..=2.).contains(&(now_epoch - clock.latest)));
                    full_depth_count += usize::from(clock.valid_full(now_epoch).is_some());
                }
            }
        }
        crate::schema::HlDashboardTelemetry {
            warmup_ready: self.is_warmup_ready(),
            fresh_books_count,
            recent_depth_count,
            full_depth_count,
            total_universe_count: HL_PERP_UNIVERSE.len(),
            warm_5m_count,
            warm_15m_count,
            next_5m_close_in_sec,
            next_15m_close_in_sec,
            utc_session_phase,
            btc_mid_px,
            btc_ema24,
            btc_ema72,
            btc_ema_spread_bps,
            macro_regime,
            sleeve_a_open_slots,
            sleeve_a_max_slots: 2,
            sleeve_a_slot_usd: sa_notional,
            sleeve_a_margin_usd: sa_margin,
            sleeve_a_risk_usd: sa_risk,
            lead_15m_ret_pct,
            lead_z_score,
            lead_vol_ratio,
            lead_synced,
            lead_g1_pass,
            sleeve_b_open_slots,
            sleeve_b_max_slots: 2,
            sleeve_b_slot_usd: sb_notional,
            sleeve_b_margin_usd: sb_margin,
            sleeve_b_risk_usd: sb_risk,
            sleeve_c_open_slots,
            sleeve_c_max_slots: 1,
            sleeve_c_slot_usd: sc_notional,
            sleeve_c_margin_usd: sc_margin,
            sleeve_c_risk_usd: sc_risk,
            iso_margin_leverage: HL_ISO_MARGIN_DIVISOR,
            dd_guard_active,
            coins,
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn build_hl_exit_decision(
    pos: &HftPosition,
    side: PerpSide,
    qty: f64,
    exit_px_usd: f64,
    mark_mid_px: f64,
    fee_rate: f64,
    fee_bps: f64,
    new_stop_px_usd: f64,
    reason: &'static str,
    book: &HlBookSnapshot,
    ctx: &HlCoinCtx,
) -> HlExitDecision {
    let exit_fee_usd = round2(qty * exit_px_usd * fee_rate);
    let cum_funding = pos.cum_funding_pnl_usd.unwrap_or(0.0);
    let raw_pnl = side.sign() * qty * (exit_px_usd - pos.entry_px_usd) + cum_funding - exit_fee_usd;
    let net_pnl_usd = round2(raw_pnl.max(-pos.remaining_cost_usd));
    let proceeds_usd = round2((pos.remaining_cost_usd + net_pnl_usd).max(0.0));
    HlExitDecision {
        should_exit: true,
        exit_px_usd,
        mark_mid_px,
        exit_fee_usd,
        fee_bps,
        net_pnl_usd,
        proceeds_usd,
        new_stop_px_usd,
        reason,
        quote_observed_at_epoch: book.updated_at_epoch,
        depth_usd: book.top5_depth_usd,
        spread_bps: book.spread_bps,
        funding_1h_bps: ctx.funding_1h * 10_000.0,
        premium_bps: ctx.premium_bps,
    }
}

#[inline]
pub fn hl_token_key(coin: &str) -> String {
    format!("HL:{coin}")
}

#[inline]
pub fn hl_sleeve_c_cooldown_key(coin: &str) -> String {
    format!("HL_C:{coin}")
}

#[inline]
pub fn hl_pool_key(coin: &str) -> String {
    format!("HL_PERP:{coin}")
}

#[inline]
pub fn quantize_lot_size(raw_qty: f64, sz_decimals: u32) -> f64 {
    if !raw_qty.is_finite() || raw_qty <= 0.0 {
        return 0.0;
    }
    let scale = 10_f64.powi(sz_decimals.min(8) as i32);
    (raw_qty * scale).floor() / scale
}

/// Binary-search the largest quantized lot count `<= desired_usd / mid_px` that executes inside
/// `<= max_impact_bps` across visible 20-level L2 book depth, then verify `notional >= min_notional_usd`
/// once on the maximum impact-feasible solution (preserving strict monotonicity over `[1, max_lots]`).
/// Prevents thin mid-cap books (`AAVE`, `ENA`, `ZEC`) from either failing closed or walking deep
/// illiquid levels at `$50,000` account scale while deploying full size on deep Tier-1 books.
pub fn solve_adaptive_l2_fill(
    levels: &[(f64, f64)],
    mid_px: f64,
    desired_usd: f64,
    sz_decimals: u32,
    max_impact_bps: f64,
    min_notional_usd: f64,
) -> Option<(f64, f64)> {
    if !mid_px.is_finite()
        || mid_px <= 0.0
        || !desired_usd.is_finite()
        || desired_usd < min_notional_usd
        || levels.is_empty()
    {
        return None;
    }
    let lot_scale = 10_f64.powi(sz_decimals.min(8) as i32);
    let desired_lots_f = (desired_usd / mid_px) * lot_scale;
    if !desired_lots_f.is_finite() || desired_lots_f < 1.0 {
        return None;
    }
    let desired_lots = desired_lots_f.floor().min(1e30) as u128;
    let vis_qty: f64 = levels
        .iter()
        .filter(|&&(px, sz)| px.is_finite() && sz.is_finite() && px > 0.0 && sz > 0.0)
        .map(|&(_, sz)| sz)
        .sum();
    let vis_lots = (vis_qty * lot_scale).floor().clamp(0.0, 1e30) as u128;
    let max_lots = desired_lots.min(vis_lots);
    if max_lots == 0 {
        return None;
    }

    let check_impact_only = |lots: u128| -> Option<(f64, f64)> {
        if lots == 0 {
            return None;
        }
        let qty = (lots as f64) / lot_scale;
        let vwap = walk_l2_vwap(levels, qty)?;
        let impact_bps = ((vwap / mid_px - 1.0).abs()) * 10_000.0;
        if impact_bps <= max_impact_bps {
            Some((qty, vwap))
        } else {
            None
        }
    };

    let best_impact_ok = if let Some(full) = check_impact_only(max_lots) {
        Some(full)
    } else {
        let mut lo: u128 = 1;
        let mut hi: u128 = max_lots.saturating_sub(1);
        let mut best: Option<(f64, f64)> = None;
        while lo <= hi {
            let mid_lots = lo + (hi - lo) / 2;
            if let Some(ok) = check_impact_only(mid_lots) {
                best = Some(ok);
                lo = mid_lots + 1;
            } else {
                if mid_lots == 0 {
                    break;
                }
                hi = mid_lots - 1;
            }
        }
        best
    };

    best_impact_ok.filter(|&(qty, vwap)| qty * vwap >= min_notional_usd)
}

/// Walk actual L2 order-book levels `(px, sz)` to fill `qty` base units.
/// Fails closed (`None`) if cumulative visible depth cannot fill `qty`.
pub fn walk_l2_vwap(levels: &[(f64, f64)], qty: f64) -> Option<f64> {
    if !qty.is_finite() || qty <= 0.0 || levels.is_empty() {
        return None;
    }
    let mut rem = qty;
    let mut notional = 0.0_f64;
    for &(px, sz) in levels {
        if !px.is_finite() || !sz.is_finite() || px <= 0.0 || sz <= 0.0 {
            continue;
        }
        let take = rem.min(sz);
        notional += take * px;
        rem -= take;
        if rem <= 1e-11 {
            return Some(notional / qty);
        }
    }
    None
}

/// Fail-safe exit L2 walk for open `$50k`-scale perpetual positions: walks all visible L2 levels
/// first, and if a flash thin-out momentarily leaves `rem > 0` beyond the 20th visible level,
/// prices the residual `rem` at the worst visible tail level `last_px` so resting Maker-TP,
/// hard stops, and `23:45Z` EOD barriers never hang on `None`.
pub fn walk_l2_vwap_or_tail(levels: &[(f64, f64)], qty: f64) -> Option<f64> {
    if !qty.is_finite() || qty <= 0.0 || levels.is_empty() {
        return None;
    }
    let mut rem = qty;
    let mut notional = 0.0_f64;
    let mut last_px = 0.0_f64;
    for &(px, sz) in levels {
        if !px.is_finite() || !sz.is_finite() || px <= 0.0 || sz <= 0.0 {
            continue;
        }
        last_px = px;
        let take = rem.min(sz);
        notional += take * px;
        rem -= take;
        if rem <= 1e-11 {
            return Some(notional / qty);
        }
    }
    if last_px > 0.0 {
        notional += rem * last_px;
        Some(notional / qty)
    } else {
        None
    }
}

/// Cent-exact `1.0x` cash-collateralized mark-to-market for `LONG` and `SHORT` perps.
pub fn estimate_hl_liquidation(pos: &HftPosition, exit_vwap_px: f64) -> (f64, f64) {
    if !exit_vwap_px.is_finite() || exit_vwap_px <= 0.0 || pos.entry_px_usd <= 0.0 {
        return (pos.remaining_cost_usd, 0.0);
    }
    let side_sign = if pos.is_short() { -1.0 } else { 1.0 };
    let qty = pos
        .size_coins
        .filter(|q| q.is_finite() && *q > 0.0)
        .unwrap_or_else(|| pos.remaining_cost_usd / pos.entry_px_usd);
    let exit_fee = round2(qty * exit_vwap_px * HL_TAKER_FEE_RATE);
    let cum_funding = pos.cum_funding_pnl_usd.unwrap_or(0.0);
    let upnl = round2(
        (side_sign * qty * (exit_vwap_px - pos.entry_px_usd) + cum_funding - exit_fee)
            .max(-pos.remaining_cost_usd),
    );
    let val = round2((pos.remaining_cost_usd + upnl).max(0.0));
    (val, upnl)
}

#[inline]
pub fn passes_signal_2b_veto(
    side: PerpSide,
    funding_1h: f64,
    premium_bps: f64,
    z_prem: f64,
) -> bool {
    match side {
        PerpSide::Long => funding_1h <= 0.000_022 && premium_bps <= 6.0 && z_prem <= 1.65,
        PerpSide::Short => funding_1h >= -0.000_014 && premium_bps >= -6.2 && z_prem >= -1.65,
    }
}

fn closed_prefix(dq: &VecDeque<HlCandleBar>, max_open_sec: i64) -> Vec<HlCandleBar> {
    dq.iter()
        .copied()
        .take_while(|b| b.open_sec <= max_open_sec)
        .collect()
}

type LeaderImpulse = (i32, f64, f64, bool, Vec<(i64, f64)>);

fn window_range_and_clv(bars: &[HlCandleBar], dir: i32) -> (f64, f64) {
    let max_h = bars
        .iter()
        .map(|b| b.high)
        .fold(f64::NEG_INFINITY, f64::max);
    let min_l = bars.iter().map(|b| b.low).fold(f64::INFINITY, f64::min);
    let close = bars.last().map(|b| b.close).unwrap_or(0.0);
    if min_l <= 0.0 || max_h < min_l {
        return (1.0, 0.0);
    }
    let rng = max_h / min_l - 1.0;
    let span = (max_h - min_l).max(1e-12);
    let clv = if dir > 0 {
        (close - min_l) / span
    } else {
        (max_h - close) / span
    };
    (rng, clv)
}

fn compute_leader_impulse(
    btc: &[HlCandleBar],
    sol: &[HlCandleBar],
    target_open_sec: i64,
) -> Option<LeaderImpulse> {
    let nb = btc.len();
    let ns = sol.len();
    if nb < 292 || ns < 292 {
        return None;
    }
    if btc[nb - 1].open_sec != target_open_sec || sol[ns - 1].open_sec != target_open_sec {
        return None;
    }
    // 15m (`3 x 5m`) impulse over `[n-3 .. n]` and 1h (`12 x 5m`) extension over `[n-12 .. n]`
    let r_btc_15m = btc[nb - 1].close / btc[nb - 4].close - 1.0;
    let r_sol_15m = sol[ns - 1].close / sol[ns - 4].close - 1.0;
    if (r_btc_15m > 0.0) != (r_sol_15m > 0.0) || r_btc_15m == 0.0 {
        return None;
    }
    let r_btc_1h = btc[nb - 1].close / btc[nb - 13].close - 1.0;
    let r_sol_1h = sol[ns - 1].close / sol[ns - 13].close - 1.0;
    let r_lead_1h = 0.5 * (r_btc_1h + r_sol_1h);
    // Rolling 24h (`288` bars `[n-292 .. n-4]`) uncontaminated by current 15m impulse
    let mut r_btc_5m = Vec::with_capacity(288);
    let mut r_sol_5m = Vec::with_capacity(288);
    let mut r_lead_hist = Vec::with_capacity(288);
    let mut vol_btc_sum = 0.0;
    let mut vol_sol_sum = 0.0;
    for k in 0..288 {
        let ib = nb - 291 + k;
        let is_ = ns - 291 + k;
        let rb = btc[ib].close / btc[ib - 1].close - 1.0;
        let rs = sol[is_].close / sol[is_ - 1].close - 1.0;
        r_btc_5m.push(rb);
        r_sol_5m.push(rs);
        if btc[ib].open_sec == sol[is_].open_sec {
            r_lead_hist.push((btc[ib].open_sec, 0.5 * (rb + rs)));
        }
        vol_btc_sum += btc[ib].volume_usd;
        vol_sol_sum += sol[is_].volume_usd;
    }
    if r_lead_hist.len() < 200 {
        return None;
    }
    let sd_btc_15m = std_dev(&r_btc_5m) * 3.0_f64.sqrt();
    let sd_sol_15m = std_dev(&r_sol_5m) * 3.0_f64.sqrt();
    if sd_btc_15m <= 1e-6 || sd_sol_15m <= 1e-6 {
        return None;
    }
    let z_btc = r_btc_15m / sd_btc_15m;
    let z_sol = r_sol_15m / sd_sol_15m;
    let lead_5m: Vec<f64> = r_lead_hist.iter().map(|(_, r)| *r).collect();
    let sd_lead_15m = std_dev(&lead_5m) * 3.0_f64.sqrt();
    let r_lead_15m = 0.5 * (r_btc_15m + r_sol_15m);
    let z_lead = r_lead_15m / sd_lead_15m.max(1e-6);

    if z_btc.abs() < 1.10 || z_sol.abs() < 1.10 || z_lead.abs() < 2.20 {
        return None;
    }

    let cur_vol_btc_15m = btc[nb - 3..nb].iter().map(|b| b.volume_usd).sum::<f64>();
    let cur_vol_sol_15m = sol[ns - 3..ns].iter().map(|b| b.volume_usd).sum::<f64>();
    let mean_vol_btc_15m = (vol_btc_sum / 288.0) * 3.0;
    let mean_vol_sol_15m = (vol_sol_sum / 288.0) * 3.0;
    let vol_ratio = 0.5
        * (cur_vol_btc_15m / mean_vol_btc_15m.max(1.0)
            + cur_vol_sol_15m / mean_vol_sol_15m.max(1.0));
    if vol_ratio < 1.80 {
        return None;
    }

    let dir = if r_lead_15m > 0.0 { 1 } else { -1 };
    // G1 Impulse-Quality Gate (enforced on BOTH BTC & SOL):
    // - Rejects >3.2% 15m or >4.2% 1h high-low waterfall blow-offs (which close-to-close |r_1h| missed on hammer bounces!)
    // - Rejects >9.0x liquidation-cascade volume blow-offs
    // - Requires Close-Location Value >= 0.65 over 15m and >= 0.60 on the final 5m bar (no >35-40% hammer/shooting-star rejection wicks)
    let (rng15_b, clv15_b) = window_range_and_clv(&btc[nb - 3..nb], dir);
    let (rng15_s, clv15_s) = window_range_and_clv(&sol[ns - 3..ns], dir);
    let (rng1h_b, _) = window_range_and_clv(&btc[nb - 12..nb], dir);
    let (rng1h_s, _) = window_range_and_clv(&sol[ns - 12..ns], dir);
    let (_, clv5_b) = window_range_and_clv(&btc[nb - 1..nb], dir);
    let (_, clv5_s) = window_range_and_clv(&sol[ns - 1..ns], dir);
    let passes_g1 = z_lead.abs() <= 4.0
        && r_lead_1h.abs() <= 0.035
        && vol_ratio <= 9.0
        && rng15_b.max(rng15_s) <= 0.032
        && rng1h_b.max(rng1h_s) <= 0.042
        && clv15_b.min(clv15_s) >= 0.65
        && clv5_b.min(clv5_s) >= 0.60;

    Some((dir, r_lead_15m, z_lead, passes_g1, r_lead_hist))
}

type FollowerStats = (f64, f64, f64, f64, f64, f64, f64);

fn compute_follower_stats(
    f_bars: &[HlCandleBar],
    r_lead_hist: &[(i64, f64)],
    side: PerpSide,
) -> Option<FollowerStats> {
    let nf = f_bars.len();
    if nf < 292 {
        return None;
    }
    let base_close = f_bars[nf - 4].close.max(1e-12);
    let cur_close = f_bars[nf - 1].close;
    let r_f_15m = cur_close / base_close - 1.0;
    let max_h_15m = f_bars[nf - 3..nf]
        .iter()
        .map(|b| b.high)
        .fold(f64::NEG_INFINITY, f64::max);
    let min_l_15m = f_bars[nf - 3..nf]
        .iter()
        .map(|b| b.low)
        .fold(f64::INFINITY, f64::min)
        .max(1e-12);
    let (rebound_15m, peak_move_15m) = match side {
        PerpSide::Long => (
            (max_h_15m / cur_close.max(1e-12) - 1.0).max(0.0),
            (max_h_15m / base_close - 1.0).max(0.0),
        ),
        PerpSide::Short => (
            (cur_close / min_l_15m - 1.0).max(0.0),
            (1.0 - min_l_15m / base_close).max(0.0),
        ),
    };
    let mut lead_map = HashMap::with_capacity(r_lead_hist.len());
    for &(ts, rl) in r_lead_hist {
        lead_map.insert(ts, rl);
    }
    let mut xs = Vec::with_capacity(288);
    let mut ys = Vec::with_capacity(288);
    let mut trs = Vec::with_capacity(288);
    for k in 0..288 {
        let idx = nf - 291 + k;
        let prev = f_bars[idx - 1];
        let cur = f_bars[idx];
        let rf = cur.close / prev.close - 1.0;
        if let Some(&rl) = lead_map.get(&cur.open_sec) {
            xs.push(rl);
            ys.push(rf);
        }
        let tr = (cur.high - cur.low)
            .max((cur.high - prev.close).abs())
            .max((cur.low - prev.close).abs());
        let tr_pct = tr / cur.close.max(1e-12);
        if tr_pct.is_finite() {
            trs.push(tr_pct);
        }
    }
    if xs.len() < 180 {
        return None;
    }
    // 1. Raw 24h R^2
    let mx = xs.iter().sum::<f64>() / xs.len() as f64;
    let my = ys.iter().sum::<f64>() / ys.len() as f64;
    let (mut cov, mut vx, mut vy) = (0.0, 0.0, 0.0);
    for (&x, &y) in xs.iter().zip(ys.iter()) {
        cov += (x - mx) * (y - my);
        vx += (x - mx).powi(2);
        vy += (y - my).powi(2);
    }
    if vx <= 1e-12 || vy <= 1e-12 {
        return None;
    }
    let r2_raw = ((cov * cov) / (vx * vy)).clamp(0.0, 1.0);

    // 2. 95%-trimmed OLS beta (drop top/bottom 2.5% extreme leader |x| bars so single-bar
    //    flash crashes cannot inflate low-beta coins like BNB above 1.08)
    let mut pairs: Vec<(f64, f64)> = xs.iter().copied().zip(ys.iter().copied()).collect();
    pairs.sort_by(|a, b| a.0.total_cmp(&b.0));
    let trim = (pairs.len() / 40).max(1);
    let core = &pairs[trim..pairs.len().saturating_sub(trim)];
    if core.len() < 100 {
        return None;
    }
    let tmx = core.iter().map(|p| p.0).sum::<f64>() / core.len() as f64;
    let tmy = core.iter().map(|p| p.1).sum::<f64>() / core.len() as f64;
    let (mut tcov, mut tvx) = (0.0, 0.0);
    for &(x, y) in core {
        tcov += (x - tmx) * (y - tmy);
        tvx += (x - tmx).powi(2);
    }
    if tvx <= 1e-12 {
        return None;
    }
    let beta_trim = (tcov / tvx).clamp(0.0, 3.5);
    // 3. 288-bar (`24h`) 90% central-trimmed 5m ATR% (drops top/bottom 5% = 14 flash-crash/dead
    //    5m bars so prior liquidation wicks cannot bloat `tp_dist` & `0.60*TP` ratchet triggers,
    //    unifying Sleeve A with Sleeve B's T90 robust ATR estimator).
    let atr_pct = if trs.is_empty() {
        0.004
    } else {
        trs.sort_by(|a, b| a.total_cmp(b));
        let k = (trs.len() / 20).max(1);
        let core = if trs.len() > 2 * k {
            &trs[k..trs.len() - k]
        } else {
            &trs[..]
        };
        core.iter().sum::<f64>() / core.len().max(1) as f64
    };
    let sigma_5m = std_dev(&ys);
    Some((
        beta_trim,
        r2_raw,
        atr_pct,
        sigma_5m,
        r_f_15m,
        rebound_15m,
        peak_move_15m,
    ))
}

fn compute_zarattini_bands(
    bars_15m: &[HlCandleBar],
    cur_open_sec: i64,
) -> Option<(f64, f64, f64, f64)> {
    let n = bars_15m.len();
    if n < 300 {
        return None;
    }
    let cur_close_sec = cur_open_sec + 900;
    let day_start_sec = cur_open_sec.div_euclid(86_400) * 86_400;
    let tod_offset = cur_close_sec - day_start_sec;

    // Locate today's 00:00 UTC open and yesterday's last close (`< day_start_sec`)
    let day_idx = bars_15m.partition_point(|b| b.open_sec < day_start_sec);
    if day_idx == 0 || day_idx >= n {
        return None;
    }
    let today_open = bars_15m[day_idx].open;
    let prev_day_close = bars_15m[day_idx - 1].close;

    // Intraday 00:00 UTC VWAP
    let mut pv = 0.0;
    let mut vv = 0.0;
    for b in &bars_15m[day_idx..] {
        let typ = (b.high + b.low + b.close) / 3.0;
        let base_vol = b.volume_usd / typ.max(1e-12);
        pv += typ * base_vol;
        vv += base_vol;
    }
    let vwap = if vv > 0.0 {
        pv / vv
    } else {
        bars_15m[n - 1].close
    };

    // Causal 14-day Time-of-Day average move from 00:00 UTC
    let mut moves = Vec::with_capacity(14);
    for d_back in 1..=14 {
        let hist_day_start = day_start_sec - d_back * 86_400;
        let hist_target_open = hist_day_start + tod_offset - 900;
        let d0_idx = bars_15m.partition_point(|b| b.open_sec < hist_day_start);
        if d0_idx >= n || (bars_15m[d0_idx].open_sec - hist_day_start).abs() > 900 {
            continue;
        }
        let t_idx = bars_15m.partition_point(|b| b.open_sec < hist_target_open);
        if t_idx < n && (bars_15m[t_idx].open_sec - hist_target_open).abs() <= 900 {
            let mv = (bars_15m[t_idx].close / bars_15m[d0_idx].open - 1.0).abs();
            if mv.is_finite() {
                moves.push(mv);
            }
        }
    }
    if moves.len() < 5 {
        return None;
    }
    let sigma_tod = (moves.iter().sum::<f64>() / moves.len() as f64).max(0.0025);
    // K = 2.0 on MAD sigma_tod (~1.56 true sigma): 3/3 15d OOS splits positive (+$450, PF = 1.44)
    let upper = today_open.max(prev_day_close) * (1.0 + 2.0 * sigma_tod);
    let lower = today_open.min(prev_day_close) * (1.0 - 2.0 * sigma_tod);

    // 96-bar (`24h`) 90% central-trimmed 15m ATR% (drops top/bottom 5% = 4 crash/dead bars
    // so prior-day liquidation spikes cannot bloat `tp_dist` & `0.45*TP` ratchet triggers;
    // strictly improves 9/9 OOS splits across 16.35d, 45d, and 195d).
    let atr15_pct = compute_trimmed_atr_15m(bars_15m);

    Some((upper, lower, vwap, atr15_pct))
}

fn compute_trimmed_atr_15m(bars_15m: &[HlCandleBar]) -> f64 {
    let n = bars_15m.len();
    let start_atr = n.saturating_sub(96).max(1);
    let mut trs = Vec::with_capacity(n.saturating_sub(start_atr));
    for i in start_atr..n {
        let p = bars_15m[i - 1];
        let c = bars_15m[i];
        let tr = (c.high - c.low)
            .max((c.high - p.close).abs())
            .max((c.low - p.close).abs());
        let tr_pct = tr / c.close.max(1e-12);
        if tr_pct.is_finite() {
            trs.push(tr_pct);
        }
    }
    if trs.is_empty() {
        0.005
    } else {
        trs.sort_by(|a, b| a.total_cmp(b));
        let k = (trs.len() / 20).max(1);
        let core = if trs.len() > 2 * k {
            &trs[k..trs.len() - k]
        } else {
            &trs[..]
        };
        core.iter().sum::<f64>() / core.len().max(1) as f64
    }
}

fn ema_pair_15m(bars: &[HlCandleBar]) -> (f64, f64) {
    let a24 = 2.0 / (96.0 + 1.0);
    let a72 = 2.0 / (288.0 + 1.0);
    let start = bars.len().saturating_sub(600);
    let mut e24 = bars[start].close;
    let mut e72 = bars[start].close;
    for b in &bars[start + 1..] {
        e24 = a24 * b.close + (1.0 - a24) * e24;
        e72 = a72 * b.close + (1.0 - a72) * e72;
    }
    (e24, e72)
}

/// Compute Goulding, Harvey & Mazzoleni (2023) `10.0h` (`40` x `15m`) directional `EMA24/EMA72`
/// spread acceleration in basis points (`spr_dir(t) - spr_dir(t - 10h)`).
pub fn coin_ema_spread_accel_10h_bps(
    bars_15m: &[HlCandleBar],
    side: PerpSide,
    ema24_cur: f64,
    ema72_cur: f64,
) -> f64 {
    if bars_15m.len() <= HL_SLEEVE_B_ROLLOVER_LOOKBACK_BARS_15M || ema72_cur <= 1e-12 {
        return 0.0;
    }
    let last_open = bars_15m[bars_15m.len() - 1].open_sec;
    let target_lag_open = last_open - (HL_SLEEVE_B_ROLLOVER_LOOKBACK_BARS_15M as i64) * 900;
    let lag_len = bars_15m.partition_point(|b| b.open_sec <= target_lag_open);
    if lag_len < 40 {
        return 0.0;
    }
    let (ema24_lag, ema72_lag) = ema_pair_15m(&bars_15m[..lag_len]);
    if ema72_lag <= 1e-12 {
        return 0.0;
    }
    let spr_cur_bps = side.sign() * (ema24_cur / ema72_cur - 1.0) * 10_000.0;
    let spr_lag_bps = side.sign() * (ema24_lag / ema72_lag - 1.0) * 10_000.0;
    spr_cur_bps - spr_lag_bps
}

/// Compute Pastor & Stambaugh (2003, *JPE*) `24h` hourly-composite volume-weighted serial return
/// autocorrelation (`ps_gam_24h` in `[-1.0, +1.0]`), Llorente, Michaely, Saar & Wang (2002, *RFS*,
/// Eq. 6) de-meaned abnormal-volume serial autocorrelation slope (`lmsw_c2_24h` in `[-1.0, +1.0]`),
/// and Jones, Kaul & Lipson (1994, *RFS*) de-meaned abnormal-transaction-count serial autocorrelation
/// slope (`jkl_nc2_24h` in `[-1.0, +1.0]`, `None` only when synthetic test fixtures omit `num_trades`).
///
/// Aggregates `24` exact `3,600s` (`1-hour`) composite blocks `m = 0..23` (`[tc - (m+1)*3600, tc - m*3600)`
/// where `tc = last_bar.open_sec + step` and block `m + 1` immediately precedes block `m`), returning:
/// - `ps_gam_24h = sum(V_{m+1} * r_{m+1} * r_m) / sum(V_{m+1} * 0.5 * (r_{m+1}^2 + r_m^2))`,
/// - `lmsw_c2_24h = sum((V_{m+1} - V_mean) * r_{m+1} * r_m) / sum(|V_{m+1} - V_mean| * 0.5 * (r_{m+1}^2 + r_m^2))`,
/// - `jkl_nc2_24h = sum((N_{m+1} - N_mean) * r_{m+1} * r_m) / sum(|N_{m+1} - N_mean| * 0.5 * (r_{m+1}^2 + r_m^2))`.
pub fn coin_ps_lmsw_jkl_24h(bars: &[HlCandleBar]) -> (f64, f64, Option<f64>) {
    let Some(last_bar) = bars.last() else {
        return (0.0, 0.0, None);
    };
    let h_cnt = HL_SLEEVE_B_PS_GAMMA_HOURS;
    if h_cnt < 4 {
        return (0.0, 0.0, None);
    }
    let step = if bars.len() >= 2 {
        (last_bar.open_sec - bars[bars.len() - 2].open_sec).clamp(300, 3_600)
    } else {
        900
    };
    let tc = last_bar.open_sec + step;
    let mut blocks: Vec<Option<(f64, f64, f64)>> = Vec::with_capacity(h_cnt);
    for m in 0..h_cnt {
        let t_s = tc - ((m + 1) as i64) * 3_600;
        let t_e = tc - (m as i64) * 3_600;
        let a = bars.partition_point(|b| b.open_sec < t_s);
        let b = bars.partition_point(|b| b.open_sec < t_e);
        if b > a {
            let o_m = bars[a].open;
            let c_m = bars[b - 1].close;
            let v_m = bars[a..b].iter().map(|x| x.volume_usd).sum::<f64>();
            let n_m = bars[a..b].iter().map(|x| x.num_trades as f64).sum::<f64>();
            let r_m = c_m / o_m.max(1e-12) - 1.0;
            if r_m.is_finite() && v_m.is_finite() && v_m >= 0.0 && n_m.is_finite() && n_m >= 0.0 {
                blocks.push(Some((r_m, v_m, n_m)));
            } else {
                blocks.push(None);
            }
        } else {
            blocks.push(None);
        }
    }
    let mut pairs: Vec<(f64, f64, f64, f64)> = Vec::with_capacity(h_cnt - 1);
    let mut ps_num = 0.0_f64;
    let mut ps_den = 0.0_f64;
    let mut v_sum = 0.0_f64;
    let mut n_sum = 0.0_f64;
    for m in 0..(h_cnt - 1) {
        if let (Some((r_cur, _, _)), Some((r_prev, v_prev, n_prev))) = (blocks[m], blocks[m + 1]) {
            pairs.push((r_cur, r_prev, v_prev, n_prev));
            ps_num += v_prev * r_prev * r_cur;
            ps_den += v_prev * 0.5 * (r_prev * r_prev + r_cur * r_cur);
            v_sum += v_prev;
            n_sum += n_prev;
        }
    }
    if pairs.len() < (h_cnt / 2).max(6) {
        return (0.0, 0.0, None);
    }
    let ps_gam = if ps_den > 1e-18 {
        (ps_num / ps_den).clamp(-1.0, 1.0)
    } else {
        0.0
    };
    let np = pairs.len() as f64;
    let v_mean = v_sum / np;
    let mut c2_num = 0.0_f64;
    let mut c2_den = 0.0_f64;
    for &(r_cur, r_prev, v_prev, _) in &pairs {
        let dv = v_prev - v_mean;
        c2_num += dv * r_prev * r_cur;
        c2_den += dv.abs() * 0.5 * (r_prev * r_prev + r_cur * r_cur);
    }
    let lmsw_c2 = if c2_den > 1e-18 {
        (c2_num / c2_den).clamp(-1.0, 1.0)
    } else {
        0.0
    };
    let jkl_nc2 = if n_sum > 0.0 {
        let n_mean = n_sum / np;
        let mut nc_num = 0.0_f64;
        let mut nc_den = 0.0_f64;
        for &(r_cur, r_prev, _, n_prev) in &pairs {
            let dn = n_prev - n_mean;
            nc_num += dn * r_prev * r_cur;
            nc_den += dn.abs() * 0.5 * (r_prev * r_prev + r_cur * r_cur);
        }
        Some(if nc_den > 1e-18 {
            (nc_num / nc_den).clamp(-1.0, 1.0)
        } else {
            0.0
        })
    } else {
        None
    };
    (ps_gam, lmsw_c2, jkl_nc2)
}

#[inline]
pub fn coin_ps_lmsw_24h(bars_15m: &[HlCandleBar]) -> (f64, f64) {
    let (ps, c2, _) = coin_ps_lmsw_jkl_24h(bars_15m);
    (ps, c2)
}

#[inline]
pub fn coin_ps_gamma_24h(bars_15m: &[HlCandleBar]) -> f64 {
    coin_ps_lmsw_jkl_24h(bars_15m).0
}

#[inline]
pub fn coin_lmsw_c2_24h(bars_15m: &[HlCandleBar]) -> f64 {
    coin_ps_lmsw_jkl_24h(bars_15m).1
}

#[inline]
pub fn coin_jkl_nc2_24h(bars_15m: &[HlCandleBar]) -> Option<f64> {
    coin_ps_lmsw_jkl_24h(bars_15m).2
}

/// Compute Easley, Lopez de Prado & O'Hara (2012, *RFS*) × Nison (1991) `H`-hour (`72h` live)
/// Unsigned Own-Absolute-Log-CLV-Toxicity-to-Venue-Pin-Bar-Dominance Fragility Beta
/// (`aoib_pbd_beta4 = 100.0 * Cov(aoib_u, pbdm) / Var(pbdm)` over `M = H - 1` reverse-chronological
/// open-free `1h` blocks `m = 0..M-1` ending at `tc`).
///
/// Exact `:00Z` `CLK_DIFF_MAX == 0.0` invariance across `5m`, `15m`, and `1h` candles (depends only
/// on `1h`-block `high`, `low`, `close` — never `open`) and exact `(P -> 1/P)` unsigned even symmetry.
pub fn compute_elpo12_n91_aoib_pbd_beta4_map<'a, I>(
    universe_bars: I,
    tc: i64,
    h_cnt: usize,
    min_universe: usize,
) -> HashMap<String, f64>
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let mut out = HashMap::new();
    let min_u = min_universe.max(3);
    if h_cnt < 5 {
        return out;
    }
    let m_cnt = h_cnt - 1;
    let mut coin_series: Vec<(String, Vec<f64>, Vec<f64>)> = Vec::new();
    let mut pbd_sum = vec![0.0_f64; m_cnt];

    for (coin, bars) in universe_bars {
        if bars.is_empty() {
            continue;
        }
        let mut h_arr = Vec::with_capacity(h_cnt);
        let mut l_arr = Vec::with_capacity(h_cnt);
        let mut c_arr = Vec::with_capacity(h_cnt);
        let mut ok = true;
        for k in 0..h_cnt {
            let t_s = tc - ((k + 1) as i64) * 3_600;
            let t_e = tc - (k as i64) * 3_600;
            let a = bars.partition_point(|b| b.open_sec < t_s);
            let b = bars.partition_point(|b| b.open_sec < t_e);
            if b <= a {
                ok = false;
                break;
            }
            let mut h_blk = f64::NEG_INFINITY;
            let mut l_blk = f64::INFINITY;
            for bar in &bars[a..b] {
                if bar.high > h_blk {
                    h_blk = bar.high;
                }
                if bar.low < l_blk {
                    l_blk = bar.low;
                }
            }
            let c_blk = bars[b - 1].close;
            if !h_blk.is_finite()
                || !l_blk.is_finite()
                || !c_blk.is_finite()
                || h_blk <= 0.0
                || l_blk <= 0.0
                || c_blk <= 0.0
                || h_blk < l_blk
            {
                ok = false;
                break;
            }
            h_arr.push(h_blk);
            l_arr.push(l_blk);
            c_arr.push(c_blk);
        }
        if !ok {
            continue;
        }
        let mut aoib = Vec::with_capacity(m_cnt);
        let mut pbd = Vec::with_capacity(m_cnt);
        for m in 0..m_cnt {
            let c0 = c_arr[m].max(1e-12);
            let c1 = c_arr[m + 1].max(1e-12);
            let b_hi = c0.max(c1);
            let b_lo = c0.min(c1);
            let ht = b_hi.max(h_arr[m].max(1e-12));
            let lt = b_lo.min(l_arr[m].max(1e-12));
            let pbd_m = 10_000.0 * ((b_lo / lt).ln() - (ht / b_hi).ln()).abs();
            let rng = (ht / lt).ln();
            let aoib_m = if rng > 1e-12 {
                10_000.0 * ((c0 / lt).ln() - (ht / c0).ln()).abs() / rng
            } else {
                0.0
            };
            pbd_sum[m] += pbd_m;
            aoib.push(aoib_m);
            pbd.push(pbd_m);
        }
        coin_series.push((coin.to_string(), aoib, pbd));
    }

    if coin_series.len() < min_u {
        return out;
    }
    let denom_peers = (coin_series.len() - 1) as f64;
    let mf = m_cnt as f64;
    for (coin, aoib, pbd) in coin_series {
        let mut pbdm = Vec::with_capacity(m_cnt);
        for m in 0..m_cnt {
            pbdm.push((pbd_sum[m] - pbd[m]) / denom_peers);
        }
        let ma = aoib.iter().sum::<f64>() / mf;
        let mp = pbdm.iter().sum::<f64>() / mf;
        let mut cov = 0.0_f64;
        let mut vp = 0.0_f64;
        for m in 0..m_cnt {
            let ea = aoib[m] - ma;
            let ep = pbdm[m] - mp;
            cov += ea * ep;
            vp += ep * ep;
        }
        let beta4 = if vp > 1e-18 { 100.0 * cov / vp } else { 0.0 };
        if beta4.is_finite() {
            out.insert(coin, beta4);
        }
    }
    out
}

fn compute_elpo12_n91_aoib_pbd_beta4_72h_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    tc: i64,
) -> HashMap<String, f64> {
    let min_open = tc - (HL_SLEEVE_B_AOIB_PBD_HOURS as i64) * 3_600;
    let mut owned: Vec<(&str, Vec<HlCandleBar>)> = Vec::with_capacity(HL_PERP_UNIVERSE.len());
    for &coin in HL_PERP_UNIVERSE {
        let Some(dq) = bars_15m.get(coin) else {
            continue;
        };
        let window: Vec<HlCandleBar> = dq
            .iter()
            .copied()
            .filter(|b| b.open_sec >= min_open && b.open_sec < tc)
            .collect();
        if !window.is_empty() {
            owned.push((coin, window));
        }
    }
    compute_elpo12_n91_aoib_pbd_beta4_map(
        owned.iter().map(|(c, v)| (*c, v.as_slice())),
        tc,
        HL_SLEEVE_B_AOIB_PBD_HOURS,
        HL_SLEEVE_B_AOIB_PBD_MIN_UNIVERSE,
    )
}

/// Compute the V10.4.0 Jones–Kaul–Lipson (1994) × Parkinson (1980) × Causal Pre-Settled Perpetual
/// Basis `H`-hour cross-sectionally de-marketed beta map (`cs_dlnt_dglrng1h_aprm_beta4_exc` =
/// `b4[c] - mean(b4)`, where `b4[u] = 100.0 * Cov(dlnt_u * dglrng_u, aprmm) / Var(aprmm)` over
/// `M = H - 1` reverse-chronological `tc`-rolling `1h` blocks `[tc - (k+1)*3600, tc - k*3600]`,
/// `:00Z` `CLK_DIFF_MAX == 0.0` across `5m`/`15m`/`1h`, `(P -> 1/P, prem -> -prem)` unsigned even,
/// and pre-settled basis `prem_u[m]` looked up strictly at `t_cut = tc - 1 - m * 3600`).
pub fn compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_exc_map<'a, I>(
    universe_bars: I,
    settled_funding: &HashMap<String, Vec<(i64, f64)>>,
    tc: i64,
    h_cnt: usize,
    min_universe: usize,
    max_stale_sec: i64,
) -> HashMap<String, f64>
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let mut out = HashMap::new();
    let min_u = min_universe.max(3);
    if h_cnt < 5 || settled_funding.len() < min_u {
        return out;
    }
    let m_cnt = h_cnt - 1;
    let mut coin_series: Vec<(String, Vec<f64>, Vec<f64>)> = Vec::new();
    let mut aprm_sum = vec![0.0_f64; m_cnt];

    for (coin, bars) in universe_bars {
        if bars.is_empty() {
            continue;
        }
        let Some(fh) = settled_funding.get(coin) else {
            continue;
        };
        if fh.is_empty() {
            continue;
        }
        let mut glrng_arr = Vec::with_capacity(h_cnt);
        let mut n_arr = Vec::with_capacity(h_cnt);
        let mut ok = true;
        let mut any_trades = false;
        for k in 0..h_cnt {
            let t_s = tc - ((k + 1) as i64) * 3_600;
            let t_e = tc - (k as i64) * 3_600;
            let a = bars.partition_point(|b| b.open_sec < t_s);
            let b = bars.partition_point(|b| b.open_sec < t_e);
            if b <= a {
                ok = false;
                break;
            }
            let mut h_blk = f64::NEG_INFINITY;
            let mut l_blk = f64::INFINITY;
            let mut n_blk: u64 = 0;
            for bar in &bars[a..b] {
                if bar.high > h_blk {
                    h_blk = bar.high;
                }
                if bar.low < l_blk {
                    l_blk = bar.low;
                }
                n_blk = n_blk.saturating_add(bar.num_trades);
            }
            if !h_blk.is_finite()
                || !l_blk.is_finite()
                || h_blk <= 0.0
                || l_blk <= 0.0
                || h_blk < l_blk
            {
                ok = false;
                break;
            }
            if n_blk > 0 {
                any_trades = true;
            }
            glrng_arr.push(100.0 * (h_blk / l_blk).ln());
            n_arr.push(n_blk);
        }
        if !ok || !any_trades {
            continue;
        }
        let mut x_vec = Vec::with_capacity(m_cnt);
        let mut aprm_vec = Vec::with_capacity(m_cnt);
        for m in 0..m_cnt {
            let t_cut = tc - 1 - (m as i64) * 3_600;
            let idx_p1 = fh.partition_point(|&(t, _)| t <= t_cut);
            if idx_p1 == 0 {
                ok = false;
                break;
            }
            let (fh_t, fh_prem_bps) = fh[idx_p1 - 1];
            let age = t_cut - fh_t;
            if !fh_prem_bps.is_finite() || !(0..=max_stale_sec).contains(&age) {
                ok = false;
                break;
            }
            let aprm_m = fh_prem_bps.abs();
            let dlnt_m = ((n_arr[m] as f64).ln_1p()) - ((n_arr[m + 1] as f64).ln_1p());
            let dglrng_m = glrng_arr[m] - glrng_arr[m + 1];
            x_vec.push(dlnt_m * dglrng_m);
            aprm_vec.push(aprm_m);
        }
        if !ok {
            continue;
        }
        for m in 0..m_cnt {
            aprm_sum[m] += aprm_vec[m];
        }
        coin_series.push((coin.to_string(), x_vec, aprm_vec));
    }

    if coin_series.len() < min_u {
        return out;
    }
    let denom_peers = (coin_series.len() - 1) as f64;
    let mf = m_cnt as f64;
    let mut raw_b4: Vec<(String, f64)> = Vec::with_capacity(coin_series.len());
    for (coin, x_vec, aprm_vec) in coin_series {
        let mut aprmm = Vec::with_capacity(m_cnt);
        for m in 0..m_cnt {
            aprmm.push((aprm_sum[m] - aprm_vec[m]) / denom_peers);
        }
        let mx = x_vec.iter().sum::<f64>() / mf;
        let mp = aprmm.iter().sum::<f64>() / mf;
        let mut cov = 0.0_f64;
        let mut vp = 0.0_f64;
        for m in 0..m_cnt {
            let ex = x_vec[m] - mx;
            let ep = aprmm[m] - mp;
            cov += ex * ep;
            vp += ep * ep;
        }
        if (vp / mf) > 1e-18 {
            let b4 = 100.0 * cov / vp;
            if b4.is_finite() {
                raw_b4.push((coin, b4));
            }
        }
    }
    if raw_b4.len() < min_u {
        return out;
    }
    let mb4 = raw_b4.iter().map(|(_, v)| *v).sum::<f64>() / (raw_b4.len() as f64);
    for (coin, b4) in raw_b4 {
        let exc = b4 - mb4;
        if exc.is_finite() {
            out.insert(coin, exc);
        }
    }
    out
}

fn compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_70h_exc_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    settled_funding: &HashMap<String, Vec<(i64, f64)>>,
    tc: i64,
) -> HashMap<String, f64> {
    if settled_funding.len() < HL_SLEEVE_B_DLNT_DGLRNG_APRM_MIN_UNIVERSE {
        return HashMap::new();
    }
    let min_open = tc - (HL_SLEEVE_B_DLNT_DGLRNG_APRM_HOURS as i64) * 3_600;
    let mut owned: Vec<(&str, Vec<HlCandleBar>)> = Vec::with_capacity(HL_PERP_UNIVERSE.len());
    for &coin in HL_PERP_UNIVERSE {
        if !settled_funding.contains_key(coin) {
            continue;
        }
        let Some(dq) = bars_15m.get(coin) else {
            continue;
        };
        let window: Vec<HlCandleBar> = dq
            .iter()
            .copied()
            .filter(|b| b.open_sec >= min_open && b.open_sec < tc)
            .collect();
        if !window.is_empty() {
            owned.push((coin, window));
        }
    }
    compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_exc_map(
        owned.iter().map(|(c, v)| (*c, v.as_slice())),
        settled_funding,
        tc,
        HL_SLEEVE_B_DLNT_DGLRNG_APRM_HOURS,
        HL_SLEEVE_B_DLNT_DGLRNG_APRM_MIN_UNIVERSE,
        HL_SLEEVE_B_DLNT_DGLRNG_APRM_MAX_STALE_SEC,
    )
}

/// Compute the V10.4.2 `S_V1042_ADD` (`sq72(xs_86_ms7*(1 + 0.62*d6)) + 30.0*max(0, vw_e15_ms7 - 7.80)`)
/// multiscale (`ms7 = [H-13, H-11, ..., H-1]`, `H = 72 -> [59,61,63,65,67,69,71]`) open-free `:00Z`-exact
/// directional hazard score map `coin -> (s_long, s_short)`.
pub fn compute_v1042_s_add_map<'a, I>(
    universe_bars: I,
    settled_funding: &HashMap<String, Vec<(i64, f64)>>,
    tc: i64,
    h_cnt: usize,
    min_universe: usize,
    max_stale_sec: i64,
) -> HashMap<String, (f64, f64)>
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let mut out = HashMap::new();
    let min_u = min_universe.max(3);
    if h_cnt < 25 || settled_funding.len() < min_u {
        return out;
    }
    let m_cnt = h_cnt - 1;
    let min_sub = m_cnt.saturating_sub(12);
    if min_sub < 5 {
        return out;
    }
    let ms7 = [
        m_cnt - 12,
        m_cnt - 10,
        m_cnt - 8,
        m_cnt - 6,
        m_cnt - 4,
        m_cnt - 2,
        m_cnt,
    ];

    struct CoinData {
        coin: String,
        tru: Vec<f64>,
        lru: Vec<f64>,
        wdu: Vec<f64>,
        na: Vec<f64>,
        af: Option<Vec<f64>>,
        d6_p: f64,
        d6_m: f64,
        vw72_raw: f64,
    }

    let sq6 = 6.0_f64.sqrt();
    let sq18 = 18.0_f64.sqrt();
    let mut valid_o: Vec<CoinData> = Vec::new();

    for (coin, bars) in universe_bars {
        if bars.is_empty() {
            continue;
        }
        let mut ha = Vec::with_capacity(h_cnt);
        let mut la = Vec::with_capacity(h_cnt);
        let mut ca = Vec::with_capacity(h_cnt);
        let mut na = Vec::with_capacity(h_cnt);
        let mut ok = true;
        for k in 0..h_cnt {
            let t_s = tc - ((k + 1) as i64) * 3_600;
            let t_e = tc - (k as i64) * 3_600;
            let a = bars.partition_point(|b| b.open_sec < t_s);
            let b = bars.partition_point(|b| b.open_sec < t_e);
            if b <= a {
                ok = false;
                break;
            }
            let mut h_blk = f64::NEG_INFINITY;
            let mut l_blk = f64::INFINITY;
            let mut n_blk: u64 = 0;
            for bar in &bars[a..b] {
                if bar.high > h_blk {
                    h_blk = bar.high;
                }
                if bar.low < l_blk {
                    l_blk = bar.low;
                }
                n_blk = n_blk.saturating_add(bar.num_trades);
            }
            let c_blk = bars[b - 1].close;
            if !h_blk.is_finite()
                || !l_blk.is_finite()
                || !c_blk.is_finite()
                || h_blk <= 0.0
                || l_blk <= 0.0
                || c_blk <= 0.0
                || h_blk < l_blk
            {
                ok = false;
                break;
            }
            ha.push(h_blk);
            la.push(l_blk);
            ca.push(c_blk);
            na.push(n_blk as f64);
        }
        if !ok {
            continue;
        }
        if na[..min_sub].iter().sum::<f64>() <= 0.0 {
            continue;
        }

        let mut tru = Vec::with_capacity(m_cnt);
        let mut lru = Vec::with_capacity(m_cnt);
        let mut wdu = Vec::with_capacity(m_cnt);
        for m in 0..m_cnt {
            let c0 = ca[m];
            let c1 = ca[m + 1];
            let bh = c0.max(c1);
            let bl = c0.min(c1);
            let ht = ha[m].max(bh);
            let lt = la[m].min(bl);
            tru.push((ht / lt).ln());
            lru.push((c0 / c1).ln());
            wdu.push((ht / bh).ln() - (bl / lt).ln());
        }
        let eta: Vec<f64> = (0..h_cnt)
            .map(|k| 0.5 * (ha[k].ln() + la[k].ln()))
            .collect();
        let mut rru = Vec::with_capacity(m_cnt - 1);
        let mut aru = Vec::with_capacity(m_cnt - 1);
        for m in 0..(m_cnt - 1) {
            rru.push((-lru[m] * lru[m + 1]).max(0.0));
            let lca1 = ca[m + 1].ln();
            aru.push(((lca1 - eta[m + 1]) * (lca1 - eta[m])).max(0.0));
        }

        let mut wds_sum = 0.0_f64;
        for &ml in &ms7 {
            let mfh = ml as f64;
            let rms2 = (tru[..ml].iter().map(|t| t * t).sum::<f64>() / mfh).max(1e-36);
            let mn_n = (na[..ml].iter().sum::<f64>() / mfh).max(1e-12);
            let sc = 100.0 / ((mfh - 1.0) * rms2);
            let mut rl_s = 0.0_f64;
            let mut ar_s = 0.0_f64;
            for m in 0..(ml - 1) {
                if rru[m] > 0.0 || aru[m] > 0.0 {
                    let rnm_avg = 0.5 * (na[m] + na[m + 1]) / mn_n;
                    let thm = 1.0 / (rnm_avg + 0.25).powf(0.45);
                    rl_s += thm * rru[m];
                    ar_s += thm * aru[m];
                }
            }
            let rl = sc * rl_s;
            let ar = sc * ar_s;
            wds_sum += 0.35 * (rl * ar).max(0.0).sqrt() + 0.65 * rl;
        }
        let vw72_raw = wds_sum / 7.0;

        let rms24 = (tru[..24].iter().map(|t| t * t).sum::<f64>() / 24.0)
            .sqrt()
            .max(1e-36);
        let df6 = (ca[6] / ca[24]).ln() / (sq18 * rms24) - (ca[0] / ca[6]).ln() / (sq6 * rms24);
        let d6_p = (0.40 * df6).clamp(-0.55, 0.85);
        let d6_m = (-0.40 * df6).clamp(-0.55, 0.85);

        let af_opt = settled_funding.get(coin).and_then(|fh| {
            if fh.is_empty() {
                return None;
            }
            let mut af_v = Vec::with_capacity(m_cnt);
            for m in 0..m_cnt {
                let t_cut = tc - 1 - (m as i64) * 3_600;
                let idx_p1 = fh.partition_point(|&(t, _)| t <= t_cut);
                if idx_p1 == 0 {
                    return None;
                }
                let (fh_t, fh_prem_bps) = fh[idx_p1 - 1];
                let age = t_cut - fh_t;
                if !fh_prem_bps.is_finite() || !(0..=max_stale_sec).contains(&age) {
                    return None;
                }
                af_v.push(fh_prem_bps.abs());
            }
            Some(af_v)
        });

        valid_o.push(CoinData {
            coin: coin.to_string(),
            tru,
            lru,
            wdu,
            na: na[..m_cnt].to_vec(),
            af: af_opt,
            d6_p,
            d6_m,
            vw72_raw,
        });
    }

    if valid_o.len() < min_u {
        return out;
    }
    let f_indices: Vec<usize> = valid_o
        .iter()
        .enumerate()
        .filter_map(|(i, cd)| cd.af.is_some().then_some(i))
        .collect();
    if f_indices.len() < min_u {
        return out;
    }

    let n_vo = valid_o.len();
    let mut vw7 = vec![0.0_f64; n_vo];
    for i in 0..n_vo {
        let mut peers: Vec<f64> = valid_o
            .iter()
            .enumerate()
            .filter_map(|(j, cd)| (j != i).then_some(cd.vw72_raw))
            .collect();
        peers.sort_by(|a, b| a.total_cmp(b));
        let np = peers.len();
        let mut k_trim = ((0.20 * (np as f64)).round() as usize).max(1);
        if 2 * k_trim >= np {
            k_trim = np.saturating_sub(1) / 2;
        }
        let mid = &peers[k_trim..(np - k_trim)];
        let s7 = mid.iter().sum::<f64>() / (mid.len() as f64);
        vw7[i] = (valid_o[i].vw72_raw - 0.15 * s7).max(0.0);
    }

    let n_vf = f_indices.len();
    let dpf = (n_vf - 1) as f64;
    let mut st86_p = vec![0.0_f64; n_vf];
    let mut st86_m = vec![0.0_f64; n_vf];

    for &ml in &ms7 {
        let mlf = ml as f64;
        let mut rnc_s = vec![0.0_f64; ml];
        let mut rnc2_s = vec![0.0_f64; ml];
        let mut rf_s = vec![0.0_f64; ml];
        let mut rnc_c = Vec::with_capacity(n_vf);
        let mut rf_c = Vec::with_capacity(n_vf);
        let mut u20_c = Vec::with_capacity(n_vf);
        let mut d20_c = Vec::with_capacity(n_vf);

        for &oidx in &f_indices {
            let cd = &valid_o[oidx];
            let af = cd.af.as_ref().unwrap();
            let rtr = (cd.tru[..ml].iter().map(|t| t * t).sum::<f64>() / mlf)
                .sqrt()
                .max(1e-36);
            let mn_n = (cd.na[..ml].iter().sum::<f64>() / mlf).max(1e-30);
            let mf_ap = af[..ml].iter().sum::<f64>() / mlf;
            let eps2 = (1e-4 * rtr).powi(2);

            let mut rc_l = Vec::with_capacity(ml);
            let mut rf_l = Vec::with_capacity(ml);
            let mut u20_l = Vec::with_capacity(ml);
            let mut d20_l = Vec::with_capacity(ml);
            for m in 0..ml {
                let rnm = cd.na[m] / mn_n;
                let rcm = rnm.min(4.5);
                let rfm = if mf_ap > 1e-30 { af[m] / mf_ap } else { 1.0 };
                rc_l.push(rcm);
                rf_l.push(rfm);
                rnc_s[m] += rcm;
                rnc2_s[m] += rcm * rcm;
                rf_s[m] += rfm;

                let pw = (1.0 - (cd.lru[m] * cd.lru[m]) / (cd.tru[m] * cd.tru[m] + eps2)) / rtr;
                let dn20 = (rnm + 0.25).powf(0.20);
                let wd = cd.wdu[m];
                u20_l.push(pw * wd.max(0.0) / dn20);
                d20_l.push(pw * (-wd).max(0.0) / dn20);
            }
            rnc_c.push(rc_l);
            rf_c.push(rf_l);
            u20_c.push(u20_l);
            d20_c.push(d20_l);
        }

        for fi in 0..n_vf {
            let rcu = &rnc_c[fi];
            let rfu = &rf_c[fi];
            let mut x45 = Vec::with_capacity(ml);
            for m in 0..ml {
                let mean_rc = (rnc_s[m] - rcu[m]) / dpf;
                let var_rc = ((rnc2_s[m] - rcu[m] * rcu[m]) / dpf - mean_rc * mean_rc).max(0.0);
                let mean_rf = ((rf_s[m] - rfu[m]) / dpf).max(0.0);
                x45.push(var_rc.sqrt() * mean_rf.sqrt());
            }
            let mx = x45.iter().sum::<f64>() / mlf;
            let mut vx = 0.0_f64;
            let mut cu = 0.0_f64;
            let mut cd_v = 0.0_f64;
            for m in 0..ml {
                let dx = x45[m] - mx;
                vx += dx * dx;
                cu += u20_c[fi][m] * dx;
                cd_v += d20_c[fi][m] * dx;
            }
            let den = (vx / mlf + 5e-5).powf(1.15);
            cu /= mlf;
            cd_v /= mlf;
            st86_p[fi] += 100.0 * (cu + 0.86 * cd_v) / den;
            st86_m[fi] += 100.0 * (cd_v + 0.86 * cu) / den;
        }
    }

    let sq72 = |z: f64| -> f64 {
        let zc = z.max(0.0) / 72.0;
        72.0 * (zc * zc)
    };
    for (fi, &oidx) in f_indices.iter().enumerate() {
        let cd = &valid_o[oidx];
        let bp = (st86_p[fi] / 7.0).max(0.0);
        let bm = (st86_m[fi] / 7.0).max(0.0);
        let hinge = 30.0 * (vw7[oidx] - 7.80).max(0.0);
        let s_plus = sq72(bp * (1.0 + 0.62 * cd.d6_p)) + hinge;
        let s_minus = sq72(bm * (1.0 + 0.62 * cd.d6_m)) + hinge;
        if s_plus.is_finite() && s_minus.is_finite() {
            out.insert(cd.coin.clone(), (s_plus, s_minus));
        }
    }
    out
}

fn compute_v1042_s_add_72h_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    settled_funding: &HashMap<String, Vec<(i64, f64)>>,
    tc: i64,
) -> HashMap<String, (f64, f64)> {
    if settled_funding.len() < HL_SLEEVE_B_V1042_ADD_MIN_UNIVERSE {
        return HashMap::new();
    }
    let min_open = tc - (HL_SLEEVE_B_V1042_ADD_HOURS as i64) * 3_600;
    let mut owned: Vec<(&str, Vec<HlCandleBar>)> = Vec::with_capacity(HL_PERP_UNIVERSE.len());
    for &coin in HL_PERP_UNIVERSE {
        let Some(dq) = bars_15m.get(coin) else {
            continue;
        };
        let window: Vec<HlCandleBar> = dq
            .iter()
            .copied()
            .filter(|b| b.open_sec >= min_open && b.open_sec < tc)
            .collect();
        if !window.is_empty() {
            owned.push((coin, window));
        }
    }
    compute_v1042_s_add_map(
        owned.iter().map(|(c, v)| (*c, v.as_slice())),
        settled_funding,
        tc,
        HL_SLEEVE_B_V1042_ADD_HOURS,
        HL_SLEEVE_B_V1042_ADD_MIN_UNIVERSE,
        HL_SLEEVE_B_V1042_ADD_MAX_STALE_SEC,
    )
}

/// Compute the V10.5.0 `24h` Multiplicative V-Reversal score map `coin -> (vz_long, vz_short)`
/// over `25` reverse-chronological `tc`-rolling `1h` composite blocks (`24` open-free log-TR
/// blocks; `:00Z` `CLK_DIFF_MAX == 0.0`, `0.25x` & `100x` invariant, `(P -> 1/P, s -> -s)` symmetric,
/// and identically `0.0` on monotonic `24h` trends).
pub fn compute_v1050_v_whip_z12_map<'a, I>(universe_bars: I, tc: i64) -> HashMap<String, (f64, f64)>
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let mut out = HashMap::new();
    let h_cnt = HL_SLEEVE_B_V1050_VWHIP_HOURS;
    let sq12 = 12.0_f64.sqrt();
    for (coin, bars) in universe_bars {
        if bars.is_empty() {
            continue;
        }
        let mut ha = Vec::with_capacity(h_cnt);
        let mut la = Vec::with_capacity(h_cnt);
        let mut ca = Vec::with_capacity(h_cnt);
        let mut ok = true;
        for k in 0..h_cnt {
            let t_s = tc - ((k + 1) as i64) * 3_600;
            let t_e = tc - (k as i64) * 3_600;
            let a = bars.partition_point(|b| b.open_sec < t_s);
            let b = bars.partition_point(|b| b.open_sec < t_e);
            if b <= a {
                ok = false;
                break;
            }
            let mut h_blk = f64::NEG_INFINITY;
            let mut l_blk = f64::INFINITY;
            for bar in &bars[a..b] {
                if bar.high > h_blk {
                    h_blk = bar.high;
                }
                if bar.low < l_blk {
                    l_blk = bar.low;
                }
            }
            let c_blk = bars[b - 1].close;
            if !h_blk.is_finite()
                || !l_blk.is_finite()
                || !c_blk.is_finite()
                || h_blk <= 0.0
                || l_blk <= 0.0
                || c_blk <= 0.0
                || h_blk < l_blk
            {
                ok = false;
                break;
            }
            ha.push(h_blk);
            la.push(l_blk);
            ca.push(c_blk);
        }
        if !ok {
            continue;
        }
        let mut tr_sq_sum = 0.0_f64;
        for m in 0..24 {
            let c0 = ca[m];
            let c1 = ca[m + 1];
            let bh = c0.max(c1);
            let bl = c0.min(c1);
            let ht = ha[m].max(bh);
            let lt = la[m].min(bl);
            let tr = (ht / lt).ln();
            tr_sq_sum += tr * tr;
        }
        let rms24 = (tr_sq_sum / 24.0).sqrt().max(1e-12);
        let den12 = sq12 * rms24;
        let z12_0 = (ca[0] / ca[12]).ln() / den12;
        let z12_1 = (ca[12] / ca[24]).ln() / den12;
        let vz_long = 100.0 * z12_0.max(0.0) * (-z12_1).max(0.0);
        let vz_short = 100.0 * (-z12_0).max(0.0) * z12_1.max(0.0);
        if vz_long.is_finite() && vz_short.is_finite() {
            out.insert(coin.to_string(), (vz_long, vz_short));
        }
    }
    out
}

fn compute_v1050_v_whip_z12_24h_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    tc: i64,
) -> HashMap<String, (f64, f64)> {
    let min_open = tc - (HL_SLEEVE_B_V1050_VWHIP_HOURS as i64) * 3_600;
    let mut owned: Vec<(&str, Vec<HlCandleBar>)> = Vec::with_capacity(HL_PERP_UNIVERSE.len());
    for &coin in HL_PERP_UNIVERSE {
        let Some(dq) = bars_15m.get(coin) else {
            continue;
        };
        let window: Vec<HlCandleBar> = dq
            .iter()
            .copied()
            .filter(|b| b.open_sec >= min_open && b.open_sec < tc)
            .collect();
        if !window.is_empty() {
            owned.push((coin, window));
        }
    }
    compute_v1050_v_whip_z12_map(owned.iter().map(|(c, v)| (*c, v.as_slice())), tc)
}

/// Compute the V10.7.0 `HlCandleBar`-native open-free `72h` Multi-Scale Structural Resistance /
/// Exhaustion Composite `(z4_long, z4_short)` (`max(z_mid_5_20, z_scar_72, z_mega_12_72, z_cd_72)`)
/// over `73` reverse-chronological `tc`-rolling `1h` composite blocks (`:00Z` `CLK_DIFF_MAX == 0.0`,
/// `0.25x` & `100x (V, N)` invariant, and `(P -> 1/P, s -> -s)` reflection-symmetric).
pub fn compute_v1070_z4_72h_map<'a, I>(universe_bars: I, tc: i64) -> HashMap<String, (f64, f64)>
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let mut out = HashMap::new();
    let w72 = HL_SLEEVE_B_V1070_Z4_HOURS;
    let h_cnt = w72 + 1;
    for (coin, bars) in universe_bars {
        if bars.is_empty() {
            continue;
        }
        let mut ha = Vec::with_capacity(h_cnt);
        let mut la = Vec::with_capacity(h_cnt);
        let mut ca = Vec::with_capacity(h_cnt);
        let mut na = Vec::with_capacity(h_cnt);
        let mut ok = true;
        for k in 0..h_cnt {
            let t_s = tc - ((k + 1) as i64) * 3_600;
            let t_e = tc - (k as i64) * 3_600;
            let a = bars.partition_point(|b| b.open_sec < t_s);
            let b = bars.partition_point(|b| b.open_sec < t_e);
            if b <= a {
                ok = false;
                break;
            }
            let mut h_blk = f64::NEG_INFINITY;
            let mut l_blk = f64::INFINITY;
            let mut n_blk: u64 = 0;
            for bar in &bars[a..b] {
                if bar.high > h_blk {
                    h_blk = bar.high;
                }
                if bar.low < l_blk {
                    l_blk = bar.low;
                }
                n_blk = n_blk.saturating_add(bar.num_trades);
            }
            let c_blk = bars[b - 1].close;
            if !h_blk.is_finite()
                || !l_blk.is_finite()
                || !c_blk.is_finite()
                || h_blk <= 0.0
                || l_blk <= 0.0
                || c_blk <= 0.0
                || h_blk < l_blk
            {
                ok = false;
                break;
            }
            ha.push(h_blk);
            la.push(l_blk);
            ca.push(c_blk);
            na.push(n_blk as f64);
        }
        if !ok {
            continue;
        }
        let hi5 = ha[..5].iter().copied().fold(f64::NEG_INFINITY, f64::max);
        let lo5 = la[..5].iter().copied().fold(f64::INFINITY, f64::min);
        let hi20 = ha[..20].iter().copied().fold(f64::NEG_INFINITY, f64::max);
        let lo20 = la[..20].iter().copied().fold(f64::INFINITY, f64::min);
        let mid5 = (hi5 * lo5).sqrt();
        let mid20 = (hi20 * lo20).sqrt();
        let sp20 = (hi20 / lo20).ln();

        let hi12 = ha[..12].iter().copied().fold(f64::NEG_INFINITY, f64::max);
        let lo12 = la[..12].iter().copied().fold(f64::INFINITY, f64::min);
        let hi_o = ha[12..w72]
            .iter()
            .copied()
            .fold(f64::NEG_INFINITY, f64::max);
        let lo_o = la[12..w72].iter().copied().fold(f64::INFINITY, f64::min);
        let hi72 = hi12.max(hi_o);
        let lo72 = lo12.min(lo_o);
        let sp72 = (hi72 / lo72).ln();

        let z_mega = if sp72 <= 1e-12 || hi12 <= hi_o || lo12 >= lo_o {
            0.0
        } else {
            500.0 * (hi12 / hi_o).ln().min((lo_o / lo12).ln()) / sp72
        };
        let n_sum: f64 = na[1..w72].iter().sum();
        let den_s = sp72 * n_sum;
        let c0 = ca[0];
        let c72 = ca[w72];

        let eval_side = |side: f64| -> f64 {
            let z_mid = if sp20 <= 1e-12 {
                0.0
            } else {
                500.0 * (-side * (mid5 / mid20).ln() / sp20).max(0.0)
            };
            let z_scar = if den_s <= 1e-12 {
                0.0
            } else {
                let num_s: f64 = if side > 0.0 {
                    (1..w72)
                        .filter(|&k| ha[k] > c0 && ca[k] < c0)
                        .map(|k| na[k] * (ha[k] / c0).ln())
                        .sum()
                } else {
                    (1..w72)
                        .filter(|&k| la[k] < c0 && ca[k] > c0)
                        .map(|k| na[k] * (c0 / la[k]).ln())
                        .sum()
                };
                1_000.0 * num_s / den_s
            };
            let z_cd = if sp72 <= 1e-12 {
                0.0
            } else {
                100.0 * (-side * (c0 / c72).ln() / sp72).max(0.0)
            };
            z_mid.max(z_scar).max(z_mega).max(z_cd)
        };

        let z4_long = eval_side(1.0);
        let z4_short = eval_side(-1.0);
        if z4_long.is_finite() && z4_short.is_finite() {
            out.insert(coin.to_string(), (z4_long, z4_short));
        }
    }
    out
}

fn compute_v1070_z4_72h_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    tc: i64,
) -> HashMap<String, (f64, f64)> {
    let min_open = tc - ((HL_SLEEVE_B_V1070_Z4_HOURS + 1) as i64) * 3_600;
    let mut owned: Vec<(&str, Vec<HlCandleBar>)> = Vec::with_capacity(HL_PERP_UNIVERSE.len());
    for &coin in HL_PERP_UNIVERSE {
        let Some(dq) = bars_15m.get(coin) else {
            continue;
        };
        let window: Vec<HlCandleBar> = dq
            .iter()
            .copied()
            .filter(|b| b.open_sec >= min_open && b.open_sec < tc)
            .collect();
        if !window.is_empty() {
            owned.push((coin, window));
        }
    }
    compute_v1070_z4_72h_map(owned.iter().map(|(c, v)| (*c, v.as_slice())), tc)
}

/// Compute the V10.8.0 `HlCandleBar`-native open-free `150h` Zero-Splice Warm-Seeded Log-EMA
/// Curvature Acceleration `(s_acc_long, s_acc_short) = (s_acc_l, -s_acc_l)` (in bps) over up to
/// `150` reverse-chronological `tc`-rolling `1h` block closes (`>= 25` required; `:00Z`
/// `CLK_DIFF_MAX == 0.0`, `open`-free, `0.25x P` & `100x (V, N)` invariant, and `(P -> 1/P, s -> -s)`
/// reflection-symmetric; `Law #152`).
pub fn compute_v1080_s_acc_72h_map<'a, I>(universe_bars: I, tc: i64) -> HashMap<String, (f64, f64)>
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let mut out = HashMap::new();
    let max_h = HL_SLEEVE_B_V1080_SACC_WARM_HOURS;
    let min_h = HL_SLEEVE_B_V1080_SACC_MIN_HOURS;
    let a_fast = 2.0 / (HL_SLEEVE_B_V1080_SACC_FAST_HOURS as f64 + 1.0);
    let a_slow = 2.0 / (HL_SLEEVE_B_V1080_SACC_SLOW_HOURS as f64 + 1.0);
    let lag_h = HL_SLEEVE_B_V1080_SACC_LAG_HOURS;
    let norm_mult = 48.0
        / (HL_SLEEVE_B_V1080_SACC_SLOW_HOURS as f64 - HL_SLEEVE_B_V1080_SACC_FAST_HOURS as f64);

    for (coin, bars) in universe_bars {
        if bars.is_empty() {
            continue;
        }
        let mut ca_rev = Vec::with_capacity(max_h);
        let mut b = bars.partition_point(|bar| bar.open_sec < tc);
        for k in 0..max_h {
            let t_s = tc - ((k + 1) as i64) * 3_600;
            let a = bars[..b].partition_point(|bar| bar.open_sec < t_s);
            if b <= a {
                break;
            }
            let c_blk = bars[b - 1].close;
            if !c_blk.is_finite() || c_blk <= 0.0 {
                ca_rev.clear();
                break;
            }
            ca_rev.push(c_blk);
            b = a;
        }
        let nhr = ca_rev.len();
        if nhr < min_h || nhr <= lag_h + 1 {
            continue;
        }
        ca_rev.reverse();
        let c0 = ca_rev[0];
        let mut e_fast = 0.0_f64;
        let mut e_slow = 0.0_f64;
        let mut sp_lag = 0.0_f64;
        let lag_idx = nhr - 1 - lag_h;
        for (m, &cm) in ca_rev.iter().enumerate().skip(1) {
            let lx = (cm / c0).ln();
            e_fast = a_fast * lx + (1.0 - a_fast) * e_fast;
            e_slow = a_slow * lx + (1.0 - a_slow) * e_slow;
            if m == lag_idx {
                sp_lag = e_fast - e_slow;
            }
        }
        let s_acc_l = ((e_fast - e_slow) - sp_lag) * norm_mult * 10_000.0;
        if s_acc_l.is_finite() {
            out.insert(coin.to_string(), (s_acc_l, -s_acc_l));
        }
    }
    out
}

fn compute_v1080_s_acc_72h_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    tc: i64,
) -> HashMap<String, (f64, f64)> {
    let min_open = tc - (HL_SLEEVE_B_V1080_SACC_WARM_HOURS as i64) * 3_600;
    let mut owned: Vec<(&str, Vec<HlCandleBar>)> = Vec::with_capacity(HL_PERP_UNIVERSE.len());
    for &coin in HL_PERP_UNIVERSE {
        let Some(dq) = bars_15m.get(coin) else {
            continue;
        };
        let window: Vec<HlCandleBar> = dq
            .iter()
            .copied()
            .filter(|b| b.open_sec >= min_open && b.open_sec < tc)
            .collect();
        if !window.is_empty() {
            owned.push((coin, window));
        }
    }
    compute_v1080_s_acc_72h_map(owned.iter().map(|(c, v)| (*c, v.as_slice())), tc)
}

/// Compute the V10.8.0 causal pre-settled `72h` leave-one-out uncentered peer-RMS Perpetual Basis
/// Counter-Funding Coordinates `(z_sf_short, z_cs0_short, smn_norm_short)` for `Sleeve C`
/// (`t_cut = tc - 1 - m * 3_600`, `0 <= t_cut - ts_s <= 7_200`, `>= 16` samples/coin, `>= 6`
/// active universe peers — never gated on `volume_usd`; `100x F` scale-homogeneous, `Laws #151, #154, #156`).
pub fn compute_v1080_sc_ign_72h_map<'a, I>(
    universe_fh: I,
    tc: i64,
) -> HashMap<String, (f64, f64, f64)>
where
    I: IntoIterator<Item = (&'a str, &'a [(i64, f64)])>,
{
    let h_cnt = HL_SLEEVE_C_V1080_IGN_HOURS;
    let min_n = HL_SLEEVE_C_V1080_IGN_MIN_SAMPLES;
    let mut p_map: Vec<(&str, Vec<f64>, f64)> = Vec::new();
    let mut tot_sq = 0.0_f64;
    let mut tot_n: usize = 0;

    for (coin, rows) in universe_fh {
        if rows.is_empty() {
            continue;
        }
        let mut vals = Vec::with_capacity(h_cnt);
        let mut u_sq = 0.0_f64;
        for m in 0..h_cnt {
            let t_cut = tc - 1 - (m as i64) * 3_600;
            let ip = rows.partition_point(|&(sec, _)| sec <= t_cut);
            if ip > 0 {
                let (sec, prem_bps) = rows[ip - 1];
                if (0..=7_200).contains(&(t_cut - sec)) && prem_bps.is_finite() {
                    u_sq += prem_bps * prem_bps;
                    vals.push(prem_bps);
                }
            }
        }
        if vals.len() >= min_n {
            tot_sq += u_sq;
            tot_n += vals.len();
            p_map.push((coin, vals, u_sq));
        }
    }

    let mut out = HashMap::new();
    if p_map.len() < 6 {
        return out;
    }

    for (coin, vals, u_sq) in p_map {
        let u_n = vals.len();
        let p_n = tot_n.saturating_sub(u_n);
        if p_n == 0 {
            continue;
        }
        let peer_rms = ((tot_sq - u_sq).max(0.0) / (p_n as f64)).sqrt();
        let u_nf = u_n as f64;
        let mn = vals.iter().sum::<f64>() / u_nf;
        let sd = (vals.iter().map(|&x| (x - mn) * (x - mn)).sum::<f64>() / u_nf).sqrt();
        let den_sf = sd.max(HL_SLEEVE_C_V1080_IGN_SF_COEF * peer_rms).max(1e-30);
        let den_cs = peer_rms.max(1e-30);
        let z_sf = (vals[0] - mn) / den_sf;
        let z_cs0 = vals[0] / den_cs;
        let smn_norm = mn / den_cs;
        if z_sf.is_finite() && z_cs0.is_finite() && smn_norm.is_finite() {
            out.insert(coin.to_string(), (z_sf, z_cs0, smn_norm));
        }
    }
    out
}

fn compute_v1080_sc_ign_72h_from_map(
    settled_fh: &HashMap<String, Vec<(i64, f64)>>,
    tc: i64,
) -> HashMap<String, (f64, f64, f64)> {
    compute_v1080_sc_ign_72h_map(
        HL_PERP_UNIVERSE
            .iter()
            .filter_map(|&c| settled_fh.get(c).map(|rows| (c, rows.as_slice()))),
        tc,
    )
}

pub type DirectionalPairs = HashMap<String, ((f64, f64), (f64, f64))>;
pub type VolatilityClvMap = HashMap<String, (f64, f64, Option<(f64, f64)>)>;
pub type SettledPremiumAndRates = (Vec<(i64, f64)>, Vec<(i64, f64)>);

/// Compute the V10.9.0 `HlCandleBar`-native open-free `24h` RMS-TR-normalized `6h` & `24h`
/// directional log-return z-scores `((z6_long, z6_short), (z24_1h_long, z24_1h_short))` over
/// `25` reverse-chronological `tc`-rolling `1h` composite blocks (`:00Z` `CLK_DIFF_MAX == 0.0`,
/// `open`-free, `0.25x P` & `100x (V, N)` invariant, and `(P -> 1/P, s -> -s)` reflection-symmetric).
pub fn compute_v1090_z6_z24_1h_map<'a, I>(universe_bars: I, tc: i64) -> DirectionalPairs
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let mut out = HashMap::new();
    let h_cnt = HL_SLEEVE_B_V1090_ORTH_HOURS;
    let sq6 = 6.0_f64.sqrt();
    let sq24 = 24.0_f64.sqrt();
    for (coin, bars) in universe_bars {
        if bars.is_empty() {
            continue;
        }
        let mut ha = Vec::with_capacity(h_cnt);
        let mut la = Vec::with_capacity(h_cnt);
        let mut ca = Vec::with_capacity(h_cnt);
        let mut ok = true;
        for k in 0..h_cnt {
            let t_s = tc - ((k + 1) as i64) * 3_600;
            let t_e = tc - (k as i64) * 3_600;
            let a = bars.partition_point(|b| b.open_sec < t_s);
            let b = bars.partition_point(|b| b.open_sec < t_e);
            if b <= a {
                ok = false;
                break;
            }
            let mut h_blk = f64::NEG_INFINITY;
            let mut l_blk = f64::INFINITY;
            for bar in &bars[a..b] {
                if bar.high > h_blk {
                    h_blk = bar.high;
                }
                if bar.low < l_blk {
                    l_blk = bar.low;
                }
            }
            let c_blk = bars[b - 1].close;
            if !h_blk.is_finite()
                || !l_blk.is_finite()
                || !c_blk.is_finite()
                || h_blk <= 0.0
                || l_blk <= 0.0
                || c_blk <= 0.0
                || h_blk < l_blk
            {
                ok = false;
                break;
            }
            ha.push(h_blk);
            la.push(l_blk);
            ca.push(c_blk);
        }
        if !ok {
            continue;
        }
        let mut tr_sq_sum = 0.0_f64;
        for m in 0..24 {
            let c0 = ca[m];
            let c1 = ca[m + 1];
            let bh = c0.max(c1);
            let bl = c0.min(c1);
            let ht = ha[m].max(bh);
            let lt = la[m].min(bl);
            let tr = (ht / lt).ln();
            tr_sq_sum += tr * tr;
        }
        let rms24 = (tr_sq_sum / 24.0).sqrt().max(1e-12);
        let z6_l = (ca[0] / ca[6]).ln() / (sq6 * rms24);
        let z24_l = (ca[0] / ca[24]).ln() / (sq24 * rms24);
        if z6_l.is_finite() && z24_l.is_finite() {
            out.insert(coin.to_string(), ((z6_l, -z6_l), (z24_l, -z24_l)));
        }
    }
    out
}

fn compute_v1090_z6_z24_1h_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    tc: i64,
) -> DirectionalPairs {
    let min_open = tc - (HL_SLEEVE_B_V1090_ORTH_HOURS as i64) * 3_600;
    let mut owned: Vec<(&str, Vec<HlCandleBar>)> = Vec::with_capacity(HL_PERP_UNIVERSE.len());
    for &coin in HL_PERP_UNIVERSE {
        let Some(dq) = bars_15m.get(coin) else {
            continue;
        };
        let window: Vec<HlCandleBar> = dq
            .iter()
            .copied()
            .filter(|b| b.open_sec >= min_open && b.open_sec < tc)
            .collect();
        if !window.is_empty() {
            owned.push((coin, window));
        }
    }
    compute_v1090_z6_z24_1h_map(owned.iter().map(|(c, v)| (*c, v.as_slice())), tc)
}

/// Compute the V10.10.0 `HlCandleBar`-native open-free TR-weighted CLT `24h` directional
/// wick-supply orthogonalized tuple `((ws6_orth_long, ws_adj_long), (ws6_orth_short, ws_adj_short))`
/// over up to `25` (`>= 7`) reverse-chronological `tc`-rolling `1h` composite blocks (`:00Z`
/// `CLK_DIFF_MAX == 0.0`, `open`-free, `0.25x P` & `100x (V, N, F)` invariant, and
/// `(P -> 1/P, s -> -s)` reflection-symmetric).
pub fn compute_v1010_wick_supply_orth_24h_map<'a, I>(universe_bars: I, tc: i64) -> DirectionalPairs
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let mut out = HashMap::new();
    let max_h = HL_SLEEVE_B_V1010_WS_HOURS;
    for (coin, bars) in universe_bars {
        if bars.is_empty() {
            continue;
        }
        let mut ha = Vec::with_capacity(max_h);
        let mut la = Vec::with_capacity(max_h);
        let mut ca = Vec::with_capacity(max_h);
        for k in 0..max_h {
            let t_s = tc - ((k + 1) as i64) * 3_600;
            let t_e = tc - (k as i64) * 3_600;
            let a = bars.partition_point(|b| b.open_sec < t_s);
            let b = bars.partition_point(|b| b.open_sec < t_e);
            if b <= a {
                break;
            }
            let mut h_blk = f64::NEG_INFINITY;
            let mut l_blk = f64::INFINITY;
            for bar in &bars[a..b] {
                if bar.high > h_blk {
                    h_blk = bar.high;
                }
                if bar.low < l_blk {
                    l_blk = bar.low;
                }
            }
            let c_blk = bars[b - 1].close;
            if !h_blk.is_finite()
                || !l_blk.is_finite()
                || !c_blk.is_finite()
                || h_blk <= 0.0
                || l_blk <= 0.0
                || c_blk <= 0.0
                || h_blk < l_blk
            {
                ha.clear();
                la.clear();
                ca.clear();
                break;
            }
            ha.push(h_blk);
            la.push(l_blk);
            ca.push(c_blk);
        }
        let nb = ca.len();
        if nb < HL_SLEEVE_B_V1010_WS_MIN_HOURS {
            continue;
        }
        let hw = (nb - 1).min(24);
        let mut sum_tr_h = 0.0_f64;
        let mut sum_tr_6 = 0.0_f64;
        let mut sum_wl_h = 0.0_f64;
        let mut sum_wl_6 = 0.0_f64;
        let mut sum_ws_h = 0.0_f64;
        let mut sum_ws_6 = 0.0_f64;
        for m in 0..hw {
            let c0 = ca[m];
            let c1 = ca[m + 1];
            let bh = c0.max(c1);
            let bl = c0.min(c1);
            let ht = ha[m].max(bh);
            let lt = la[m].min(bl);
            let tr = (ht / lt).ln();
            let (wl, ws) = if tr <= 1e-12 {
                (0.0, 0.0)
            } else {
                ((ht / bh).ln(), (bl / lt).ln())
            };
            sum_tr_h += tr;
            sum_wl_h += wl;
            sum_ws_h += ws;
            if m < 6 {
                sum_tr_6 += tr;
                sum_wl_6 += wl;
                sum_ws_6 += ws;
            }
        }
        let sth = sum_tr_h.max(1e-12);
        let st6 = sum_tr_6.max(1e-12);
        let sqh = ((hw as f64) / 24.0).sqrt();
        let ws_adj_l =
            HL_SLEEVE_B_V1010_WS_PRIOR + sqh * (sum_wl_h / sth - HL_SLEEVE_B_V1010_WS_PRIOR);
        let ws_adj_s =
            HL_SLEEVE_B_V1010_WS_PRIOR + sqh * (sum_ws_h / sth - HL_SLEEVE_B_V1010_WS_PRIOR);
        let ws6_orth_l = sum_wl_6 / st6 - ws_adj_l;
        let ws6_orth_s = sum_ws_6 / st6 - ws_adj_s;
        if ws6_orth_l.is_finite()
            && ws_adj_l.is_finite()
            && ws6_orth_s.is_finite()
            && ws_adj_s.is_finite()
        {
            out.insert(
                coin.to_string(),
                ((ws6_orth_l, ws_adj_l), (ws6_orth_s, ws_adj_s)),
            );
        }
    }
    out
}

fn compute_v1010_wick_supply_orth_24h_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    tc: i64,
) -> DirectionalPairs {
    let min_open = tc - (HL_SLEEVE_B_V1010_WS_HOURS as i64) * 3_600;
    let mut owned: Vec<(&str, Vec<HlCandleBar>)> = Vec::with_capacity(HL_PERP_UNIVERSE.len());
    for &coin in HL_PERP_UNIVERSE {
        let Some(dq) = bars_15m.get(coin) else {
            continue;
        };
        let window: Vec<HlCandleBar> = dq
            .iter()
            .copied()
            .filter(|b| b.open_sec >= min_open && b.open_sec < tc)
            .collect();
        if !window.is_empty() {
            owned.push((coin, window));
        }
    }
    compute_v1010_wick_supply_orth_24h_map(owned.iter().map(|(c, v)| (*c, v.as_slice())), tc)
}

/// Compute the V10.11.0 `HlCandleBar`-native open-free `:00Z`-exact `6h/24h` RMS-TR burst ratio
/// (`vr6_24`), orthogonalized `vr6_orth = vr6_24 - 0.15 * |z6_1h|` (`H >= 12`), and TR-weighted
/// `24h` directional Close-Location-Value (`(clv_l, clv_s)` when `H == 24`).
pub fn compute_v1011_vr6_clv_24h_map<'a, I>(universe_bars: I, tc: i64) -> VolatilityClvMap
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let mut out = HashMap::new();
    let max_h = HL_SLEEVE_B_V1010_WS_HOURS;
    for (coin, bars) in universe_bars {
        if bars.is_empty() {
            continue;
        }
        let mut ha = Vec::with_capacity(max_h);
        let mut la = Vec::with_capacity(max_h);
        let mut ca = Vec::with_capacity(max_h);
        for k in 0..max_h {
            let t_s = tc - ((k + 1) as i64) * 3_600;
            let t_e = tc - (k as i64) * 3_600;
            let a = bars.partition_point(|b| b.open_sec < t_s);
            let b = bars.partition_point(|b| b.open_sec < t_e);
            if b <= a {
                break;
            }
            let mut h_blk = f64::NEG_INFINITY;
            let mut l_blk = f64::INFINITY;
            for bar in &bars[a..b] {
                if bar.high > h_blk {
                    h_blk = bar.high;
                }
                if bar.low < l_blk {
                    l_blk = bar.low;
                }
            }
            let c_blk = bars[b - 1].close;
            if !h_blk.is_finite()
                || !l_blk.is_finite()
                || !c_blk.is_finite()
                || h_blk <= 0.0
                || l_blk <= 0.0
                || c_blk <= 0.0
                || h_blk < l_blk
            {
                ha.clear();
                la.clear();
                ca.clear();
                break;
            }
            ha.push(h_blk);
            la.push(l_blk);
            ca.push(c_blk);
        }
        let nb = ca.len();
        if nb < HL_SLEEVE_B_V1011_VR6_MIN_HOURS {
            continue;
        }
        let hw = (nb - 1).min(24);
        let mut sum_tr_h = 0.0_f64;
        let mut tsq_h = 0.0_f64;
        let mut tsq_6 = 0.0_f64;
        let mut clv_num = 0.0_f64;
        for m in 0..hw {
            let c0 = ca[m];
            let c1 = ca[m + 1];
            let bh = c0.max(c1);
            let bl = c0.min(c1);
            let ht = ha[m].max(bh);
            let lt = la[m].min(bl);
            let tr = (ht / lt).ln();
            sum_tr_h += tr;
            tsq_h += tr * tr;
            clv_num += (c0 / lt).ln() - (ht / c0).ln();
            if m < 6 {
                tsq_6 += tr * tr;
            }
        }
        let rmsh = (tsq_h / (hw as f64)).sqrt().max(1e-12);
        let vr6_24 = (tsq_6 / 6.0).sqrt() / rmsh;
        let z6_abs = ((ca[0] / ca[6]).ln() / (6.0_f64.sqrt() * rmsh)).abs();
        let vr6_orth = vr6_24 - HL_SLEEVE_B_V1011_VR6_ORTH_BETA_Z6 * z6_abs;
        let clv_pair = if hw == 24 {
            let clv_l = clv_num / sum_tr_h.max(1e-12);
            if clv_l.is_finite() {
                Some((clv_l, -clv_l))
            } else {
                None
            }
        } else {
            None
        };
        if vr6_24.is_finite() && vr6_orth.is_finite() {
            out.insert(coin.to_string(), (vr6_24, vr6_orth, clv_pair));
        }
    }
    out
}

fn compute_v1011_vr6_clv_24h_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    tc: i64,
) -> VolatilityClvMap {
    let min_open = tc - (HL_SLEEVE_B_V1010_WS_HOURS as i64) * 3_600;
    let mut owned: Vec<(&str, Vec<HlCandleBar>)> = Vec::with_capacity(HL_PERP_UNIVERSE.len());
    for &coin in HL_PERP_UNIVERSE {
        let Some(dq) = bars_15m.get(coin) else {
            continue;
        };
        let window: Vec<HlCandleBar> = dq
            .iter()
            .copied()
            .filter(|b| b.open_sec >= min_open && b.open_sec < tc)
            .collect();
        if !window.is_empty() {
            owned.push((coin, window));
        }
    }
    compute_v1011_vr6_clv_24h_map(owned.iter().map(|(c, v)| (*c, v.as_slice())), tc)
}

/// Compute the V10.12.0 `HlCandleBar`-native open-free `:00Z`-exact per-coin `O(1)` `18h/72h`
/// log-TR compression ratio (`vr18_72_raw`) and `72h` directional downside-semivariance share
/// (`(sv72_raw_long, sv72_raw_short)`) over `73` composite `1h` blocks (`72` `1h` intervals).
pub fn compute_v1012_vr18_sv72_72h_map<'a, I>(
    universe_bars: I,
    tc: i64,
) -> HashMap<String, (Option<f64>, (f64, f64))>
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let mut out = HashMap::new();
    let req_h = HL_SLEEVE_B_V1012_O1_HOURS;
    let h_int = req_h - 1;
    let h18 = h_int / 4;
    for (coin, bars) in universe_bars {
        if bars.is_empty() {
            continue;
        }
        let mut ha = Vec::with_capacity(req_h);
        let mut la = Vec::with_capacity(req_h);
        let mut ca = Vec::with_capacity(req_h);
        for k in 0..req_h {
            let t_s = tc - ((k + 1) as i64) * 3_600;
            let t_e = tc - (k as i64) * 3_600;
            let a = bars.partition_point(|b| b.open_sec < t_s);
            let b = bars.partition_point(|b| b.open_sec < t_e);
            if b <= a {
                break;
            }
            let mut h_blk = f64::NEG_INFINITY;
            let mut l_blk = f64::INFINITY;
            for bar in &bars[a..b] {
                if bar.high > h_blk {
                    h_blk = bar.high;
                }
                if bar.low < l_blk {
                    l_blk = bar.low;
                }
            }
            let c_blk = bars[b - 1].close;
            if !h_blk.is_finite()
                || !l_blk.is_finite()
                || !c_blk.is_finite()
                || h_blk <= 0.0
                || l_blk <= 0.0
                || c_blk <= 0.0
                || h_blk < l_blk
            {
                ha.clear();
                la.clear();
                ca.clear();
                break;
            }
            ha.push(h_blk);
            la.push(l_blk);
            ca.push(c_blk);
        }
        if ca.len() < req_h {
            continue;
        }
        let mut sum_tr72 = 0.0_f64;
        let mut sum_tr18 = 0.0_f64;
        let mut tv = 0.0_f64;
        let mut dn_l = 0.0_f64;
        let mut dn_s = 0.0_f64;
        for q in 0..h_int {
            let c0 = ca[q];
            let c1 = ca[q + 1];
            let bh = c0.max(c1);
            let bl = c0.min(c1);
            let ht = ha[q].max(bh);
            let lt = la[q].min(bl);
            let tr = (ht / lt).ln();
            sum_tr72 += tr;
            if q < h18 {
                sum_tr18 += tr;
            }
            let r1 = (c0 / c1).ln();
            tv += r1 * r1;
            let rl = r1.min(0.0);
            let rs = (-r1).min(0.0);
            dn_l += rl * rl;
            dn_s += rs * rs;
        }
        let den_tr = sum_tr72 / (h_int as f64);
        let vr18_raw = if den_tr > 1e-12 {
            let v = (sum_tr18 / (h18 as f64)) / den_tr;
            v.is_finite().then_some(v)
        } else {
            None
        };
        let tv_den = tv.max(1e-12);
        let sv_l = dn_l / tv_den;
        let sv_s = dn_s / tv_den;
        if sv_l.is_finite() && sv_s.is_finite() {
            out.insert(coin.to_string(), (vr18_raw, (sv_l, sv_s)));
        }
    }
    out
}

fn compute_v1012_vr18_sv72_72h_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    tc: i64,
) -> HashMap<String, (Option<f64>, (f64, f64))> {
    let min_open = tc - (HL_SLEEVE_B_V1012_O1_HOURS as i64) * 3_600;
    let mut owned: Vec<(&str, Vec<HlCandleBar>)> = Vec::with_capacity(HL_PERP_UNIVERSE.len());
    for &coin in HL_PERP_UNIVERSE {
        let Some(dq) = bars_15m.get(coin) else {
            continue;
        };
        let window: Vec<HlCandleBar> = dq
            .iter()
            .copied()
            .filter(|b| b.open_sec >= min_open && b.open_sec < tc)
            .collect();
        if !window.is_empty() {
            owned.push((coin, window));
        }
    }
    compute_v1012_vr18_sv72_72h_map(owned.iter().map(|(c, v)| (*c, v.as_slice())), tc)
}

/// Compute the V10.13.0 (`TUPLE_SYNTH_5L`) `HlCandleBar`-native open-free `:00Z`-exact per-coin
/// `O(1)` 9-predictor pack (`c18n_o1, fb1c_o1, kf48p_o1, f_disp_o1, brcp_o1` + V10.14.0
/// `fp_ret_div_o1, part18_o1, f_flip72_o1, vov72_o1`) over up to `150` composite `1h` blocks
/// (`>= 73` required; all 4 V10.14.0 predictors strictly `<= 72h` ring-invariant) and causal
/// pre-settled `fundingRate` (`bps/hr`) + `premium` (`bps`).
pub fn compute_v1014_o1_72h_map<'a, I>(
    universe_bars: I,
    settled_funding_rate_72h: &HashMap<String, Vec<(i64, f64)>>,
    settled_funding_72h: &HashMap<String, Vec<(i64, f64)>>,
    tc: i64,
) -> HashMap<String, HlV1013O1Pack>
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let mut out = HashMap::new();
    let max_h = HL_SLEEVE_B_V1080_SACC_WARM_HOURS; // 150
    let hd = HL_SLEEVE_B_V1012_O1_HOURS - 1; // 72
    let req_h = hd + 1; // 73
    let h18 = hd / 4; // 18
    let h48 = (2 * hd) / 3; // 48
    let h12 = hd / 6; // 12
    let sq6 = 6.0_f64.sqrt();
    let sq24 = 24.0_f64.sqrt();
    let a_fast = 2.0 / 25.0;
    let a_slow = 2.0 / (hd as f64 + 1.0);
    let norm_mult = 48.0 / (hd as f64 - 24.0);

    for (coin, bars) in universe_bars {
        if bars.is_empty() {
            continue;
        }
        let mut ha = Vec::with_capacity(max_h);
        let mut la = Vec::with_capacity(max_h);
        let mut ca = Vec::with_capacity(max_h);
        let mut na = Vec::with_capacity(max_h);
        for k in 0..max_h {
            let t_s = tc - ((k + 1) as i64) * 3_600;
            let t_e = tc - (k as i64) * 3_600;
            let a = bars.partition_point(|b| b.open_sec < t_s);
            let b = bars.partition_point(|b| b.open_sec < t_e);
            if b <= a {
                break;
            }
            let mut h_blk = f64::NEG_INFINITY;
            let mut l_blk = f64::INFINITY;
            let mut n_blk = 0_u64;
            for bar in &bars[a..b] {
                if bar.high > h_blk {
                    h_blk = bar.high;
                }
                if bar.low < l_blk {
                    l_blk = bar.low;
                }
                n_blk = n_blk.saturating_add(bar.num_trades);
            }
            let c_blk = bars[b - 1].close;
            if !h_blk.is_finite()
                || !l_blk.is_finite()
                || !c_blk.is_finite()
                || h_blk <= 0.0
                || l_blk <= 0.0
                || c_blk <= 0.0
                || h_blk < l_blk
            {
                ha.clear();
                la.clear();
                ca.clear();
                na.clear();
                break;
            }
            ha.push(h_blk);
            la.push(l_blk);
            ca.push(c_blk);
            na.push(n_blk as f64);
        }
        let nb = ca.len();
        if nb < req_h {
            continue;
        }

        // 1. 150h Log-EMA 10h curvature `sal` (`s_acc_72h_long`)
        let cr0 = ca[nb - 1];
        let mut ef = 0.0_f64;
        let mut es = 0.0_f64;
        let mut spl = 0.0_f64;
        let lag_idx = nb - 11;
        for m in 1..nb {
            let cm = ca[nb - 1 - m];
            let lx = (cm / cr0).ln();
            ef = a_fast * lx + (1.0 - a_fast) * ef;
            es = a_slow * lx + (1.0 - a_slow) * es;
            if m == lag_idx {
                spl = ef - es;
            }
        }
        let sal = ((ef - es) - spl) * norm_mult * 10_000.0;

        // 2. 72h open-free true-range, returns, wicks, CLV, VR6/VR18, SV72
        let mut tr1 = Vec::with_capacity(hd);
        let mut r1 = Vec::with_capacity(hd);
        for q in 0..hd {
            let c0 = ca[q];
            let c1 = ca[q + 1];
            let bh = c0.max(c1);
            let bl = c0.min(c1);
            let ht = ha[q].max(bh);
            let lt = la[q].min(bl);
            tr1.push((ht / lt).ln());
            r1.push((c0 / c1).ln());
        }
        let sth24 = tr1[..24].iter().sum::<f64>().max(1e-12);
        let rms24 = (tr1[..24].iter().map(|&t| t * t).sum::<f64>() / 24.0)
            .sqrt()
            .max(1e-12);
        let vro = (tr1[..6].iter().map(|&t| t * t).sum::<f64>() / 6.0).sqrt() / rms24
            - 0.15 * ((ca[0] / ca[6]).ln() / (sq6 * rms24)).abs();
        let z24l = (ca[0] / ca[24]).ln() / (sq24 * rms24);
        let mut swl24 = 0.0_f64;
        let mut sws24 = 0.0_f64;
        let mut clv_num = 0.0_f64;
        for m in 0..24 {
            let c0 = ca[m];
            let c1 = ca[m + 1];
            let bh = c0.max(c1);
            let bl = c0.min(c1);
            let ht = ha[m].max(bh);
            let lt = la[m].min(bl);
            if tr1[m] > 1e-12 {
                swl24 += (ht / bh).ln();
                sws24 += (bl / lt).ln();
            }
            clv_num += (c0 / lt).ln() - (ht / c0).ln();
        }
        let wal = swl24 / sth24;
        let was = sws24 / sth24;
        let clvl = clv_num / sth24;
        let z24o_l = z24l - 0.0075 * sal.clamp(-80.0, 80.0);
        let z24o_s = -z24l - 0.0075 * (-sal).clamp(-80.0, 80.0);
        let co3_l = clvl + 0.90 * (wal - 0.24) - 0.12 * z24o_l - 0.0008 * sal.clamp(-120.0, 120.0);
        let co3_s =
            -clvl + 0.90 * (was - 0.24) - 0.12 * z24o_s - 0.0008 * (-sal).clamp(-120.0, 120.0);

        let sum_tr: f64 = tr1.iter().sum();
        let den_tr = sum_tr / (hd as f64);
        let s18: f64 = tr1[..h18].iter().sum();
        let vr18_o1 = if den_tr > 1e-12 {
            ((s18 / (h18 as f64)) / den_tr - 1.18) - 0.03 * (vro - 1.0)
        } else {
            -0.18
        };
        let tv = r1.iter().map(|&x| x * x).sum::<f64>().max(1e-12);
        let dn_l: f64 = r1.iter().map(|&x| x.min(0.0).powi(2)).sum();
        let dn_s: f64 = r1.iter().map(|&x| (-x).min(0.0).powi(2)).sum();
        let sv_l = (dn_l / tv - 0.50) + 0.30 * co3_l;
        let sv_s = (dn_s / tv - 0.50) + 0.30 * co3_s;

        // L1: c18n_o1
        let mn18 = na[..h18].iter().sum::<f64>() / (h18 as f64);
        let (sup_l, sup_s) = if mn18 > 0.0 && s18 > 1e-12 {
            let mut wtr18 = 0.0_f64;
            let mut num_l = 0.0_f64;
            let mut num_s = 0.0_f64;
            for q in 0..h18 {
                let wq = (na[q] / mn18).min(4.0);
                wtr18 += wq * tr1[q];
                let c0 = ca[q];
                let c1 = ca[q + 1];
                let bh = c0.max(c1);
                let bl = c0.min(c1);
                let ht = ha[q].max(bh);
                let lt = la[q].min(bl);
                num_l += wq * 0.5 * ((ht / c0).ln() + (ht / bh).ln());
                num_s += wq * 0.5 * ((c0 / lt).ln() + (bl / lt).ln());
            }
            let den_w = wtr18.max(1e-12);
            (num_l / den_w, num_s / den_w)
        } else {
            (0.34, 0.34)
        };
        let c18n_l = sup_l - 0.92 * (wal - 0.24) + 0.31 * co3_l - 0.01 * sv_l;
        let c18n_s = sup_s - 0.92 * (was - 0.24) + 0.31 * co3_s - 0.01 * sv_s;

        // L3: kf48p_o1
        let s48: f64 = tr1[..h48].iter().sum();
        let kf48_raw = if s48 > 1e-12 {
            (ca[0] / ca[h48]).ln().abs() / s48
        } else {
            0.0
        };
        let kf48p_o1 =
            0.420 + kf48_raw - 0.130 * z24o_l.abs() - 0.010 * (vro - 1.0) - 0.070 * vr18_o1;

        // L5: brcp_o1
        let abs_r1: f64 = r1.iter().map(|&x| x.abs()).sum();
        let br_raw = (1.0 - abs_r1 / sum_tr.max(1e-12)) - 0.80 * (0.5 * (wal + was) - 0.24);
        let brcp_o1 = br_raw - 0.35;

        // V10.14.0 L7 (`part18_o1`, strictly `<= hd = 72h`) & L9 (`vov72_o1`, strictly `<= hd = 72h`)
        let mn72 = na[..hd].iter().sum::<f64>() / (hd as f64);
        let thin_raw = if mn72 > 0.0 && den_tr > 1e-12 {
            let nr18 = 0.70 * (mn18 / mn72).min(4.0);
            let tr_rat18 = (s18 / (h18 as f64)) / den_tr;
            1.22 + 0.65 * tr_rat18 - nr18
        } else {
            0.87
        };
        let part18_o1 = 2.0 - (thin_raw + 0.20 * vr18_o1 + 0.15 * (vro - 1.0));

        let rms72_tr = (tr1.iter().map(|&t| t * t).sum::<f64>() / (hd as f64))
            .sqrt()
            .max(1e-12);
        let rk_raw = if den_tr > 1e-12 {
            rms72_tr / den_tr - 1.0
        } else {
            0.25
        };
        let vov_raw = if den_tr > 1e-12 {
            let diff_sum: f64 = (0..(hd - 1)).map(|q| (tr1[q] - tr1[q + 1]).abs()).sum();
            (diff_sum / ((hd - 1) as f64)) / den_tr
        } else {
            0.70
        };
        let vov72_o1 =
            vov_raw - 1.10 * rk_raw - 0.22 * brcp_o1 + 0.10 * vr18_o1 + 0.04 * (vro - 1.0);

        // V10.15.0 Strictly `<= hd = 72h` Ring-Exact Single-Coin `O(1)` Features (`TUPLE_D7C_V1015_5L`, `ring72h == 0.0`):
        let pcorr_slice = |xs: &[f64], ys: &[f64]| -> f64 {
            let n = xs.len().min(ys.len());
            if n < 3 {
                return 0.0;
            }
            let nf = n as f64;
            let mx = xs[..n].iter().sum::<f64>() / nf;
            let my = ys[..n].iter().sum::<f64>() / nf;
            let vx: f64 = xs[..n].iter().map(|&x| (x - mx).powi(2)).sum();
            let vy: f64 = ys[..n].iter().map(|&y| (y - my).powi(2)).sum();
            if vx <= 1e-24 || vy <= 1e-24 {
                return 0.0;
            }
            let cov: f64 = xs[..n]
                .iter()
                .zip(ys[..n].iter())
                .map(|(&x, &y)| (x - mx) * (y - my))
                .sum();
            cov / (vx * vy).sqrt()
        };

        let cr72_0 = ca[hd];
        let mut ef7 = 0.0_f64;
        let mut es7 = 0.0_f64;
        let mut sp7 = 0.0_f64;
        let lag72_idx = (hd + 1) - 11;
        for m in 1..=hd {
            let cm = ca[hd - m];
            let lx = (cm / cr72_0).ln();
            ef7 = a_fast * lx + (1.0 - a_fast) * ef7;
            es7 = a_slow * lx + (1.0 - a_slow) * es7;
            if m == lag72_idx {
                sp7 = ef7 - es7;
            }
        }
        let sal72 = ((ef7 - es7) - sp7) * norm_mult * 10_000.0;
        let z24o72_l = z24l - 0.0075 * sal72.clamp(-80.0, 80.0);
        let z24o72_s = -z24l - 0.0075 * (-sal72).clamp(-80.0, 80.0);
        let co72_l =
            clvl + 0.90 * (wal - 0.24) - 0.12 * z24o72_l - 0.0008 * sal72.clamp(-120.0, 120.0);
        let co72_s =
            -clvl + 0.90 * (was - 0.24) - 0.12 * z24o72_s - 0.0008 * (-sal72).clamp(-120.0, 120.0);
        let sv72_l = (dn_l / tv - 0.50) + 0.30 * co72_l;
        let sv72_s = (dn_s / tv - 0.50) + 0.30 * co72_s;
        let c18n72_l = sup_l - 0.92 * (wal - 0.24) + 0.31 * co72_l - 0.01 * sv72_l;
        let c18n72_s = sup_s - 0.92 * (was - 0.24) + 0.31 * co72_s - 0.01 * sv72_s;

        let h24 = (hd / 3).max(8).min(hd);
        let ac24 = pcorr_slice(&r1[..(h24 - 1)], &r1[1..h24]);
        let ac72 = pcorr_slice(&r1[..(hd - 1)], &r1[1..hd]);
        let rac_res = (ac24 - ac72) - 0.72 * ac24 - 0.25 * (brcp_o1 - 0.15);
        let r_ac1_24_72_o1 = 0.50 + rac_res;

        let max_tr18 = tr1[..h18]
            .iter()
            .copied()
            .fold(0.0_f64, |acc, x| acc.max(x));
        let t18_res = 0.25
            * ((max_tr18 / den_tr.max(1e-12) - 1.704)
                - 2.22 * vr18_o1
                - 0.37 * (vro - 1.0)
                - 2.02 * vov72_o1
                - 4.35 * rk_raw);
        let n_tail18_72_o1 = 1.00 - t18_res;

        let s12_p = tr1[..h12].iter().sum::<f64>().max(1e-12);
        let s48_p = s48.max(1e-12);
        let mut clv12_num = 0.0_f64;
        let mut clv48_num = 0.0_f64;
        for m in 0..h48 {
            let c0 = ca[m];
            let c1 = ca[m + 1];
            let bh = c0.max(c1);
            let bl = c0.min(c1);
            let ht = ha[m].max(bh);
            let lt = la[m].min(bl);
            let term = (c0 / lt).ln() - (ht / c0).ln();
            if m < h12 {
                clv12_num += term;
            }
            clv48_num += term;
        }
        let clv12 = clv12_num / s12_p;
        let clv48 = clv48_num / s48_p;
        let sq12 = 12.0_f64.sqrt();
        let z6l = (ca[0] / ca[6]).ln() / (sq6 * rms24);
        let z120 = (ca[0] / ca[12]).ln() / (sq12 * rms24);
        let z121 = (ca[12] / ca[24]).ln() / (sq12 * rms24);
        let vwh_l = z120.max(0.0) * (-z121).max(0.0);
        let vwh_s = (-z120).max(0.0) * z121.max(0.0);
        let ca_l = (clv12 - clv48) - 0.193 * co72_l + 0.723 * (c18n72_l - 0.34)
            - 0.266 * sv72_l
            - 0.065 * z6l
            - 0.14 * (vwh_l - 0.20);
        let ca_s = -(clv12 - clv48) - 0.193 * co72_s + 0.723 * (c18n72_s - 0.34)
            - 0.266 * sv72_s
            - 0.065 * (-z6l)
            - 0.14 * (vwh_s - 0.20);
        let clv_acc12_48_o1 = (0.50 + ca_l, 0.50 + ca_s);

        let (nt_mad, nt_ac1) = if mn72 > 0.0 {
            let mad =
                na[..hd].iter().map(|&x| (x - mn72).abs()).sum::<f64>() / ((hd as f64) * mn72);
            let ac1 = pcorr_slice(&na[..(hd - 1)], &na[1..hd]);
            (mad, ac1)
        } else {
            (0.45, 0.30)
        };
        let nta_res = (nt_ac1 - 0.412) + 0.042 * part18_o1 - 0.091 * vr18_o1 - 0.205 * nt_mad;
        let n_nt_ac1_72_o1 = 0.50 - nta_res;

        // L2 (fb1c_o1), L4 (f_disp_o1) & V10.14.0 L8 (f_flip72_o1) from pre-settled `fundingRate` (`bps/hr`)
        let mut imp12 = None;
        let mut fb1c_o1 = None;
        let mut f_disp_o1 = None;
        let mut f_flip72_o1 = None;
        if let Some(frows) = settled_funding_rate_72h.get(coin) {
            let mut fvs = Vec::with_capacity(hd);
            for m in 0..hd {
                let t_cut = tc - 1 - (m as i64) * 3_600;
                let ip = frows.partition_point(|&(ts, _)| ts <= t_cut);
                if ip > 0 {
                    let (fts, fval) = frows[ip - 1];
                    if (0..=7_200).contains(&(t_cut - fts)) && fval.is_finite() {
                        fvs.push(fval);
                    }
                }
            }
            if fvs.len() == hd {
                let m12 = fvs[..h12].iter().sum::<f64>() / (h12 as f64);
                let m72 = fvs.iter().sum::<f64>() / (hd as f64);
                let abs72 = fvs.iter().map(|&x| x.abs()).sum::<f64>() / (hd as f64);
                let rms72 = (fvs.iter().map(|&x| x * x).sum::<f64>() / (hd as f64)).sqrt();
                let den = (abs72 + 0.50 * rms72).max(1e-30);
                let imp = ((m12 - m72) - 0.16 * (fvs[0] - m72)) / den;
                let fb_l = 1.00 - (-imp + 0.0004 * sal - 0.35 * co3_l);
                let fb_s = 1.00 - (imp - 0.0004 * sal - 0.35 * co3_s);
                let fd = (fvs.iter().map(|&x| (x - m72).abs()).sum::<f64>() / (hd as f64)) / den;
                let fchop_sum: f64 = (0..(hd - 1)).map(|m| (fvs[m] - fvs[m + 1]).abs()).sum();
                let fchop = (fchop_sum / ((hd - 1) as f64)) / den;
                let fflip = 0.50 + fchop - 0.555 * fd;
                if imp.is_finite() && fb_l.is_finite() && fb_s.is_finite() && fd.is_finite() {
                    imp12 = Some(imp);
                    fb1c_o1 = Some((fb_l, fb_s));
                    f_disp_o1 = Some(fd);
                    if fflip.is_finite() {
                        f_flip72_o1 = Some(fflip);
                    }
                }
            }
        }

        // V10.14.0 L6 (`fp_ret_div_o1`) & V10.15.0 L14 (`n_p_imp12_72_o1`) from pre-settled `premium_bps` (`settled_funding_72h`)
        let mut fp_ret_div_o1 = None;
        let mut n_p_imp12_72_o1 = None;
        if let Some(prows) = settled_funding_72h.get(coin) {
            let mut pvs = Vec::with_capacity(hd);
            for m in 0..hd {
                let t_cut = tc - 1 - (m as i64) * 3_600;
                let ip = prows.partition_point(|&(ts, _)| ts <= t_cut);
                if ip > 0 {
                    let (pts, pval) = prows[ip - 1];
                    if (0..=7_200).contains(&(t_cut - pts)) && pval.is_finite() {
                        pvs.push(pval);
                    }
                }
            }
            if pvs.len() == hd {
                let n_dp = hd - 1;
                let mut dp1 = Vec::with_capacity(n_dp);
                for m in 0..n_dp {
                    dp1.push(pvs[m] - pvs[m + 1]);
                }
                let rr = &r1[..n_dp];
                let mr = rr.iter().sum::<f64>() / (n_dp as f64);
                let mdp = dp1.iter().sum::<f64>() / (n_dp as f64);
                let vr: f64 = rr.iter().map(|&x| (x - mr).powi(2)).sum();
                let vdp: f64 = dp1.iter().map(|&y| (y - mdp).powi(2)).sum();
                let fp_corr = if vr > 1e-24 && vdp > 1e-30 {
                    let cov: f64 = rr
                        .iter()
                        .zip(dp1.iter())
                        .map(|(&x, &y)| (x - mr) * (y - mdp))
                        .sum();
                    cov / (vr * vdp).max(1e-30).sqrt()
                } else {
                    0.0
                };
                let fp_div = 0.50 - fp_corr;
                if fp_div.is_finite() {
                    fp_ret_div_o1 = Some(fp_div);
                }

                let pm12 = pvs[..h12].iter().sum::<f64>() / (h12 as f64);
                let pm24 = pvs[..h24].iter().sum::<f64>() / (h24 as f64);
                let pm72 = pvs.iter().sum::<f64>() / (hd as f64);
                let pabs72 = pvs.iter().map(|&x| x.abs()).sum::<f64>() / (hd as f64);
                let prms72 = (pvs.iter().map(|&x| x * x).sum::<f64>() / (hd as f64)).sqrt();
                let pden = (pabs72 + 0.50 * prms72).max(1e-30);
                let pimp12 = ((pm12 - pm72) - 0.16 * (pvs[0] - pm72)) / pden;
                let pimp24 = (pm24 - pm72) / pden;
                let imp_v = imp12.unwrap_or(0.0);
                let pi_l = pimp12 - 0.216 * imp_v - 0.864 * pimp24 - 0.251 * co72_l;
                let pi_s = -pimp12 + 0.216 * imp_v + 0.864 * pimp24 - 0.251 * co72_s;
                let npi_l = 1.00 - pi_l;
                let npi_s = 1.00 - pi_s;
                if npi_l.is_finite() && npi_s.is_finite() {
                    n_p_imp12_72_o1 = Some((npi_l, npi_s));
                }
            }
        }

        if c18n_l.is_finite()
            && c18n_s.is_finite()
            && kf48p_o1.is_finite()
            && brcp_o1.is_finite()
            && part18_o1.is_finite()
            && vov72_o1.is_finite()
            && clv_acc12_48_o1.0.is_finite()
            && clv_acc12_48_o1.1.is_finite()
            && n_tail18_72_o1.is_finite()
            && r_ac1_24_72_o1.is_finite()
            && n_nt_ac1_72_o1.is_finite()
        {
            out.insert(
                coin.to_string(),
                HlV1013O1Pack {
                    sup18_l: sup_l,
                    sup18_s: sup_s,
                    kf48_raw,
                    imp12,
                    br_raw,
                    c18n_o1: (c18n_l, c18n_s),
                    fb1c_o1,
                    kf48p_o1,
                    f_disp_o1,
                    brcp_o1,
                    fp_ret_div_o1,
                    part18_o1,
                    f_flip72_o1,
                    vov72_o1,
                    clv_acc12_48_o1,
                    n_tail18_72_o1,
                    r_ac1_24_72_o1,
                    n_nt_ac1_72_o1,
                    n_p_imp12_72_o1,
                },
            );
        }
    }
    out
}

pub fn compute_v1013_o1_72h_map<'a, I>(
    universe_bars: I,
    settled_funding_rate_72h: &HashMap<String, Vec<(i64, f64)>>,
    tc: i64,
) -> HashMap<String, HlV1013O1Pack>
where
    I: IntoIterator<Item = (&'a str, &'a [HlCandleBar])>,
{
    let empty_prem: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
    compute_v1014_o1_72h_map(universe_bars, settled_funding_rate_72h, &empty_prem, tc)
}

fn compute_v1014_o1_72h_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    settled_funding_rate_72h: &HashMap<String, Vec<(i64, f64)>>,
    settled_funding_72h: &HashMap<String, Vec<(i64, f64)>>,
    tc: i64,
) -> HashMap<String, HlV1013O1Pack> {
    let min_open = tc - (HL_SLEEVE_B_V1080_SACC_WARM_HOURS as i64) * 3_600;
    let mut owned: Vec<(&str, Vec<HlCandleBar>)> = Vec::with_capacity(HL_PERP_UNIVERSE.len());
    for &coin in HL_PERP_UNIVERSE {
        let Some(dq) = bars_15m.get(coin) else {
            continue;
        };
        let window: Vec<HlCandleBar> = dq
            .iter()
            .copied()
            .filter(|b| b.open_sec >= min_open && b.open_sec < tc)
            .collect();
        if !window.is_empty() {
            owned.push((coin, window));
        }
    }
    compute_v1014_o1_72h_map(
        owned.iter().map(|(c, v)| (*c, v.as_slice())),
        settled_funding_rate_72h,
        settled_funding_72h,
        tc,
    )
}

#[cfg(test)]
fn compute_v1013_o1_72h_from_deques(
    bars_15m: &HashMap<String, VecDeque<HlCandleBar>>,
    settled_funding_rate_72h: &HashMap<String, Vec<(i64, f64)>>,
    tc: i64,
) -> HashMap<String, HlV1013O1Pack> {
    let empty_prem: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
    compute_v1014_o1_72h_from_deques(bars_15m, settled_funding_rate_72h, &empty_prem, tc)
}

fn std_dev(vals: &[f64]) -> f64 {
    if vals.len() < 2 {
        return 0.0;
    }
    let mean = vals.iter().sum::<f64>() / vals.len() as f64;
    let var = vals.iter().map(|v| (v - mean).powi(2)).sum::<f64>() / (vals.len() - 1) as f64;
    var.sqrt()
}

/// Parse a Hyperliquid WS `l2Book` frame into a validated `HlBookSnapshot` (up to 20 levels/side).
pub fn parse_hl_l2_ws_frame(raw: &str, _local_now_epoch: f64) -> Option<HlBookSnapshot> {
    parse_hl_l2_message(&serde_json::from_str(raw).ok()?)
}

pub(crate) fn parse_hl_l2_message(val: &Value) -> Option<HlBookSnapshot> {
    if val.get("channel").and_then(Value::as_str) != Some("l2Book") {
        return None;
    }
    let data = val.get("data")?;
    let coin = data.get("coin")?.as_str()?.trim();
    let updated_at_epoch = data.get("time")?.as_f64()? / 1_000.0;
    if coin.is_empty() || !updated_at_epoch.is_finite() || updated_at_epoch <= 0.0 {
        return None;
    }
    let levels = data.get("levels")?.as_array()?;
    // Reject a malformed snapshot as a unit. Silently dropping its best level
    // would turn the next price into a fabricated top of book.
    let parse_side = |side: &Value| -> Option<Vec<(f64, f64)>> {
        side.as_array()?
            .iter()
            .take(20)
            .map(|lv| {
                let px = parse_f64(lv.get("px"));
                let sz = parse_f64(lv.get("sz"));
                (px > 0.0 && sz > 0.0 && (px * sz).is_finite()).then_some((px, sz))
            })
            .collect()
    };
    let bids = parse_side(levels.first()?)?;
    let asks = parse_side(levels.get(1)?)?;
    if bids.first()?.0 >= asks.first()?.0
        || bids.windows(2).any(|pair| pair[0].0 <= pair[1].0)
        || asks.windows(2).any(|pair| pair[0].0 >= pair[1].0)
    {
        return None;
    }
    let best_bid = bids[0].0;
    let best_ask = asks[0].0;
    let mid_px = 0.5 * (best_bid + best_ask);
    let half_spread_px = 0.5 * (best_ask - best_bid);
    let spread_bps = ((best_ask - best_bid) / mid_px) * 10_000.0;
    let bid5: f64 = bids.iter().take(5).map(|(p, s)| p * s).sum();
    let ask5: f64 = asks.iter().take(5).map(|(p, s)| p * s).sum();
    let top5_depth_usd = bid5 + ask5;
    let obi_5 = if top5_depth_usd > 0.0 {
        (bid5 - ask5) / top5_depth_usd
    } else {
        0.0
    };
    Some(HlBookSnapshot {
        coin: coin.to_string(),
        bids,
        asks,
        updated_at_epoch,
        mid_px,
        spread_bps,
        half_spread_px,
        top5_depth_usd,
        obi_5,
    })
}

/// Parse a Hyperliquid WS `bbo` (`~8 Hz` real-time L1 best bid/offer) frame.
pub fn parse_hl_bbo_ws_frame(raw: &str) -> Option<HlBboQuote> {
    parse_hl_bbo_message(&serde_json::from_str(raw).ok()?)
}

pub(crate) fn parse_hl_bbo_message(val: &Value) -> Option<HlBboQuote> {
    if val.get("channel").and_then(Value::as_str) != Some("bbo") {
        return None;
    }
    let data = val.get("data")?;
    let coin = data.get("coin").and_then(Value::as_str)?.trim();
    if coin.is_empty() {
        return None;
    }
    let ts_ms = data
        .get("time")
        .and_then(|t| t.as_u64().map(|u| u as f64).or_else(|| t.as_f64()))?;
    if !ts_ms.is_finite() || ts_ms <= 0.0 {
        return None;
    }
    let bbo_arr = data.get("bbo").and_then(Value::as_array)?;
    if bbo_arr.len() < 2 || bbo_arr[0].is_null() || bbo_arr[1].is_null() {
        return None;
    }
    let bid_px = parse_f64(bbo_arr[0].get("px"));
    let bid_sz = parse_f64(bbo_arr[0].get("sz"));
    let ask_px = parse_f64(bbo_arr[1].get("px"));
    let ask_sz = parse_f64(bbo_arr[1].get("sz"));
    if !bid_px.is_finite()
        || !bid_sz.is_finite()
        || !ask_px.is_finite()
        || !ask_sz.is_finite()
        || bid_px <= 0.0
        || bid_sz <= 0.0
        || ask_px <= bid_px
        || ask_sz <= 0.0
    {
        return None;
    }
    Some(HlBboQuote {
        coin: coin.to_string(),
        bid_px,
        bid_sz,
        ask_px,
        ask_sz,
        updated_at_epoch: ts_ms / 1_000.0,
    })
}

pub fn fetch_hl_meta_and_ctxs(agent: &ureq::Agent, now_epoch: f64) -> Option<Vec<HlCoinCtx>> {
    let resp = agent
        .post(&crate::hl_network::configured().info)
        .set("Content-Type", "application/json")
        .send_string(&json!({ "type": "metaAndAssetCtxs" }).to_string())
        .ok()?;
    let mut bytes = Vec::new();
    resp.into_reader()
        .take(4 * 1024 * 1024)
        .read_to_end(&mut bytes)
        .ok()?;
    parse_hl_meta_and_ctxs(&bytes, now_epoch)
}

fn parse_hl_meta_and_ctxs(bytes: &[u8], now_epoch: f64) -> Option<Vec<HlCoinCtx>> {
    let root: Value = serde_json::from_slice(bytes).ok()?;
    let arr = root.as_array()?;
    if arr.len() < 2 {
        return None;
    }
    let universe = arr[0].get("universe").and_then(Value::as_array)?;
    let ctxs = arr[1].as_array()?;
    if universe.len() != ctxs.len() {
        return None;
    }
    let mut out = Vec::new();
    for (u, c) in universe.iter().zip(ctxs.iter()) {
        let name = u.get("name")?.as_str().filter(|s| !s.is_empty())?;
        if !HL_PERP_UNIVERSE.contains(&name) {
            continue;
        }
        if !c.is_object() || out.iter().any(|ctx: &HlCoinCtx| ctx.coin == name) {
            return None;
        }
        let sz_decimals = u.get("szDecimals")?.as_u64().filter(|&n| n <= 6)? as u32;
        let max_leverage =
            u32::try_from(u.get("maxLeverage")?.as_u64().filter(|&n| n > 0)?).ok()?;
        let is_delisted = match u.get("isDelisted") {
            Some(value) => value.as_bool()?,
            None => false,
        };
        let oracle_px = parse_f64(c.get("oraclePx"));
        let mark_px = parse_f64(c.get("markPx"));
        let oi_coins = parse_f64(c.get("openInterest"));
        let day_ntl_vlm = parse_f64(c.get("dayNtlVlm"));
        let funding_1h = parse_f64(c.get("funding"));
        let premium_bps = c
            .get("premium")
            .and_then(|v| v.as_str())
            .and_then(|s| s.parse::<f64>().ok())
            .map(|p| p * 10_000.0)
            .unwrap_or_else(|| {
                if oracle_px > 0.0 && mark_px > 0.0 {
                    (mark_px / oracle_px - 1.0) * 10_000.0
                } else {
                    0.0
                }
            });
        out.push(HlCoinCtx {
            coin: name.to_string(),
            sz_decimals,
            max_leverage,
            is_delisted,
            funding_1h,
            open_interest_usd: if oracle_px > 0.0 {
                oi_coins * oracle_px
            } else {
                0.0
            },
            day_ntl_vlm,
            oracle_px,
            mark_px,
            premium_bps,
            updated_at_epoch: now_epoch,
        });
    }
    (!out.is_empty()).then_some(out)
}

pub fn parse_hl_candles_json(bytes: &[u8]) -> Option<Vec<HlCandleBar>> {
    let rows: Vec<Value> = serde_json::from_slice(bytes).ok()?;
    let mut bars = Vec::with_capacity(rows.len());
    for r in rows {
        let Some(t_ms) = r.get("t").and_then(Value::as_u64) else {
            continue;
        };
        let open = parse_f64(r.get("o"));
        let high = parse_f64(r.get("h"));
        let low = parse_f64(r.get("l"));
        let close = parse_f64(r.get("c"));
        let base_vol = parse_f64(r.get("v")).max(0.0);
        let num_trades = r
            .get("n")
            .and_then(|v| {
                v.as_u64()
                    .or_else(|| {
                        v.as_f64()
                            .filter(|x| x.is_finite() && *x >= 0.0)
                            .map(|x| x as u64)
                    })
                    .or_else(|| v.as_str().and_then(|s| s.parse::<u64>().ok()))
            })
            .unwrap_or(0);
        if open > 0.0 && low > 0.0 && high >= low && close > 0.0 {
            let typ = (high + low + close) / 3.0;
            bars.push(HlCandleBar {
                open_sec: (t_ms / 1_000) as i64,
                open,
                high,
                low,
                close,
                volume_usd: base_vol * typ,
                num_trades,
            });
        }
    }
    bars.sort_by_key(|b| b.open_sec);
    Some(bars)
}

fn post_hl_info_with_retry(
    agent: &ureq::Agent,
    payload_str: &str,
    max_bytes: u64,
) -> Option<Vec<u8>> {
    for attempt in 0..3_u64 {
        match agent
            .post(&crate::hl_network::configured().info)
            .set("Content-Type", "application/json")
            .send_string(payload_str)
        {
            Ok(resp) => {
                let mut bytes = Vec::new();
                resp.into_reader()
                    .take(max_bytes)
                    .read_to_end(&mut bytes)
                    .ok()?;
                return Some(bytes);
            }
            Err(ureq::Error::Status(code, _)) if code == 429 || (500..=599).contains(&code) => {
                if attempt < 2 {
                    std::thread::sleep(std::time::Duration::from_millis(320 * (attempt + 1)));
                    continue;
                }
                return None;
            }
            Err(ureq::Error::Transport(_)) => {
                if attempt < 2 {
                    std::thread::sleep(std::time::Duration::from_millis(240 * (attempt + 1)));
                    continue;
                }
                return None;
            }
            Err(_) => return None,
        }
    }
    None
}

pub fn fetch_hl_candles(
    agent: &ureq::Agent,
    coin: &str,
    interval: &str,
    start_ms: u64,
    end_ms: u64,
) -> Option<Vec<HlCandleBar>> {
    let payload = json!({
        "type": "candleSnapshot",
        "req": {
            "coin": coin,
            "interval": interval,
            "startTime": start_ms,
            "endTime": end_ms,
        }
    });
    let bytes = post_hl_info_with_retry(agent, &payload.to_string(), 4 * 1024 * 1024)?;
    parse_hl_candles_json(&bytes)
}

pub fn parse_hl_premium_history_json(bytes: &[u8]) -> Option<Vec<(i64, f64)>> {
    let rows: Vec<Value> = serde_json::from_slice(bytes).ok()?;
    let mut out = Vec::with_capacity(rows.len());
    for r in rows {
        let Some(t_ms) = r.get("time").and_then(|v| {
            v.as_u64()
                .or_else(|| v.as_i64().and_then(|x| u64::try_from(x).ok()))
        }) else {
            continue;
        };
        let Some(prem_dec) = r.get("premium").and_then(|v| {
            v.as_f64()
                .or_else(|| v.as_str().and_then(|s| s.parse::<f64>().ok()))
        }) else {
            continue;
        };
        if prem_dec.is_finite() {
            out.push(((t_ms / 1_000) as i64, prem_dec * 10_000.0));
        }
    }
    out.sort_by_key(|&(t, _)| t);
    Some(out)
}

pub fn fetch_hl_premium_history(
    agent: &ureq::Agent,
    coin: &str,
    start_ms: u64,
) -> Option<Vec<(i64, f64)>> {
    let payload = json!({
        "type": "fundingHistory",
        "coin": coin,
        "startTime": start_ms,
    });
    let bytes = post_hl_info_with_retry(agent, &payload.to_string(), 2 * 1024 * 1024)?;
    parse_hl_premium_history_json(&bytes)
}

/// Parse BOTH settled `"premium"` (`bps`) and `"fundingRate"` (`bps/hr`) from a single Hyperliquid
/// `/info` `fundingHistory` JSON payload with zero extra HTTP calls.
pub fn parse_hl_funding_history_both_json(bytes: &[u8]) -> Option<SettledPremiumAndRates> {
    let rows: Vec<Value> = serde_json::from_slice(bytes).ok()?;
    let mut prem_out = Vec::with_capacity(rows.len());
    let mut rate_out = Vec::with_capacity(rows.len());
    for r in rows {
        let Some(t_ms) = r.get("time").and_then(|v| {
            v.as_u64()
                .or_else(|| v.as_i64().and_then(|x| u64::try_from(x).ok()))
        }) else {
            continue;
        };
        let ts_sec = (t_ms / 1_000) as i64;
        if let Some(prem_dec) = r.get("premium").and_then(|v| {
            v.as_f64()
                .or_else(|| v.as_str().and_then(|s| s.parse::<f64>().ok()))
        }) {
            if prem_dec.is_finite() {
                prem_out.push((ts_sec, prem_dec * 10_000.0));
            }
        }
        if let Some(rate_dec) = r.get("fundingRate").and_then(|v| {
            v.as_f64()
                .or_else(|| v.as_str().and_then(|s| s.parse::<f64>().ok()))
        }) {
            if rate_dec.is_finite() {
                rate_out.push((ts_sec, rate_dec * 10_000.0));
            }
        }
    }
    prem_out.sort_by_key(|&(t, _)| t);
    rate_out.sort_by_key(|&(t, _)| t);
    Some((prem_out, rate_out))
}

pub fn fetch_hl_funding_history_both(
    agent: &ureq::Agent,
    coin: &str,
    start_ms: u64,
) -> Option<SettledPremiumAndRates> {
    let payload = json!({
        "type": "fundingHistory",
        "coin": coin,
        "startTime": start_ms,
    });
    let bytes = post_hl_info_with_retry(agent, &payload.to_string(), 2 * 1024 * 1024)?;
    parse_hl_funding_history_both_json(&bytes)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeMap;

    // Optional historical cross-checks and the archived one-shot market replay.
    // V10.14 and V10.15 golden checks always use the checked-in CS18 data.
    fn archive_fixture(name: &str) -> std::path::PathBuf {
        std::env::var_os("HL_RESEARCH_FIXTURES")
            .map(std::path::PathBuf::from)
            .unwrap_or_else(|| std::path::PathBuf::from("/tmp/opencode"))
            .join(name)
    }

    #[test]
    fn venue_listings_filter_only_feed_requests_and_keep_cs18_visible() {
        use crate::schema::HlListingStatus::{Active, Delisted, Unlisted};
        let store = HlPerpStore::new();
        assert!(store.feed_markets().is_none());
        let snapshot = |markets: &[&str], delisted: &[&str]| {
            let universe: Vec<_> = markets
                .iter()
                .map(|coin| {
                    json!({
                        "name":coin, "isDelisted":delisted.contains(coin),
                        "szDecimals":2, "maxLeverage":10
                    })
                })
                .collect();
            let ctx = json!({"markPx":"100","oraclePx":"100","dayNtlVlm":"10000000"});
            let input = json!([{"universe":universe},vec![ctx; markets.len()]]);
            parse_hl_meta_and_ctxs(input.to_string().as_bytes(), 1_800_000_000.0).unwrap()
        };
        store.replace_venue_contexts(snapshot(HL_PERP_UNIVERSE, &[]));
        assert_eq!(store.feed_markets().unwrap(), HL_PERP_UNIVERSE);
        // All three symbols are fresh and warm before two listings disappear.
        for c in ["ETH", "XRP", "ZEC"] {
            store.update_book(sample_book(c, 100.0, 1_800_000_000.0));
            for (is_15m, step, count) in [(false, 300, 292), (true, 900, 672)] {
                let bars: Vec<_> = (1..=count)
                    .rev()
                    .map(|i| HlCandleBar {
                        open_sec: 1_800_000_000 - i * step,
                        open: 100.0,
                        high: 101.0,
                        low: 99.0,
                        close: 100.0,
                        volume_usd: 100.0,
                        num_trades: 3,
                    })
                    .collect();
                store.upsert_candles(c, is_15m, &bars);
            }
        }
        let mut listed: Vec<_> = HL_PERP_UNIVERSE
            .iter()
            .copied()
            .filter(|c| !matches!(*c, "XRP" | "LINK" | "ENA"))
            .collect();
        listed.reverse();
        listed.push("OTHER");
        store.replace_venue_contexts(snapshot(&listed, &["ZEC"]));
        let markets = store.feed_markets().unwrap();
        assert_eq!(
            markets,
            [
                "BTC", "ETH", "SOL", "HYPE", "DOGE", "SUI", "NEAR", "AVAX", "ADA", "AAVE", "ARB",
                "BNB", "PUMP", "kPEPE"
            ]
        );
        let desk = store.build_dashboard_telemetry(
            1_800_000_001.0,
            500.0,
            500.0,
            &BTreeMap::from([(
                hl_token_key("ZEC"),
                HftPosition {
                    side: Some("SHORT".into()),
                    strategy_id: STRATEGY_SLEEVE_C.into(),
                    ..Default::default()
                },
            )]),
            &BTreeMap::from([(hl_token_key("XRP"), 1_800_000_061.0)]),
        );
        assert_eq!(desk.total_universe_count, 18);
        assert_eq!(desk.coins.len(), 18);
        assert_eq!(
            (
                desk.fresh_books_count,
                desk.warm_5m_count,
                desk.warm_15m_count
            ),
            (1, 1, 1)
        );
        for c in desk.coins {
            let expected = match c.coin.as_str() {
                "XRP" | "LINK" | "ENA" => Unlisted,
                "ZEC" => Delisted,
                _ => Active,
            };
            assert_eq!(c.listing_status, Some(expected));
            if expected != Active {
                assert!(!c.sleeve_a_eligible && !c.sleeve_b_eligible && !c.sleeve_c_eligible);
                assert!(c.mid_px.is_none() && c.ema24_15m.is_none());
            }
            if c.coin == "ZEC" {
                assert_eq!(c.held_side.as_deref(), Some("SHORT"));
                assert_eq!(c.held_strategy.as_deref(), Some(STRATEGY_SLEEVE_C));
            }
            if c.coin == "XRP" {
                assert_eq!(c.cooldown_rem_sec, 60);
            }
        }
        store.replace_venue_contexts(snapshot(HL_PERP_UNIVERSE, &[]));
        assert_eq!(store.feed_markets().unwrap(), HL_PERP_UNIVERSE);
    }

    #[test]
    fn incomplete_or_duplicate_venue_metadata_cannot_replace_the_catalog() {
        let a = json!({"name":"SOL","szDecimals":2,"maxLeverage":20});
        for invalid in [
            json!([{"universe":[a,a]},[{}]]),
            json!([{"universe":[a,a]},[{},{}]]),
            json!([{"universe":[a]},[null]]),
            json!([{"universe":[{"name":"ETH"}]},[{}]]),
            json!([{"universe":[{"name":"ETH","szDecimals":7,"maxLeverage":20}]},[{}]]),
            json!([{"universe":[]},[]]),
        ] {
            assert!(
                parse_hl_meta_and_ctxs(invalid.to_string().as_bytes(), 1_800_000_000.0).is_none()
            );
        }
    }

    #[test]
    fn funding_backfill_tracks_both_rings_for_the_same_listed_markets() {
        let store = HlPerpStore::new();
        let rows: Vec<_> = (1..=72).map(|i| (3600 * i, 0.123)).collect();
        for c in ["BTC", "XRP"] {
            store.upsert_settled_funding_history(c, &rows);
            store.upsert_settled_funding_rate_history(c, &rows);
        }
        assert!(!store.needs_funding_backfill(&["BTC"], 72));
        assert!(store.needs_funding_backfill(&["BTC", "SOL"], 72));
        store.upsert_settled_funding_history("SOL", &rows);
        store.upsert_settled_funding_rate_history("SOL", &rows[..71]);
        assert!(store.needs_funding_backfill(&["BTC", "SOL"], 72));
        store.upsert_settled_funding_rate_history("SOL", &rows);
        assert!(!store.needs_funding_backfill(&["BTC", "SOL"], 72));
    }

    fn sample_book(coin: &str, mid: f64, now: f64) -> HlBookSnapshot {
        let hs = mid * 0.0001; // 2 bps total spread
        HlBookSnapshot {
            coin: coin.to_string(),
            bids: vec![(mid - hs, 1_500.0), (mid - 2.0 * hs, 3_000.0)],
            asks: vec![(mid + hs, 1_500.0), (mid + 2.0 * hs, 3_000.0)],
            updated_at_epoch: now,
            mid_px: mid,
            spread_bps: 2.0,
            half_spread_px: hs,
            top5_depth_usd: mid * 9_000.0,
            obi_5: 0.0,
        }
    }

    #[test]
    fn l2_depth_walk_and_short_maker_tp_vs_taker_sl_are_cent_exact() {
        let levels = vec![(100.0, 5.0), (100.20, 15.0)];
        let vwap = walk_l2_vwap(&levels, 10.0).unwrap();
        assert!((vwap - 100.10).abs() < 1e-9);
        assert!(walk_l2_vwap(&levels, 25.0).is_none());

        let store = HlPerpStore::new();
        let now = 1_760_000_100.0;
        store.update_book(sample_book("SUI", 2.0000, now));
        store.update_coin_ctx(HlCoinCtx {
            coin: "SUI".into(),
            sz_decimals: 1,
            max_leverage: 10,
            is_delisted: false,
            funding_1h: 0.000_012_5,
            open_interest_usd: 20_000_000.0,
            day_ntl_vlm: 25_000_000.0,
            oracle_px: 2.0,
            mark_px: 2.0,
            premium_bps: 0.5,
            updated_at_epoch: now,
        });

        let sig = HlCandidateSignal {
            strategy_id: STRATEGY_SLEEVE_A,
            coin: "SUI".into(),
            side: PerpSide::Short,
            target_notional_usd: 1_500.0,
            max_loss_usd: 40.0,
            sl_dist_pct: 0.015,
            tp_dist_pct: 0.030,
            max_hold_seconds: 9_000.0,
            dynamic_band_px_usd: None,
            sleeve_b_whip_comb: None,
            sleeve_b_z4_72h: None,
            sleeve_b_ps_24h: None,
            sleeve_b_s_acc_72h: None,
            sleeve_b_z24_orth: None,
            sleeve_b_clv_orth3: None,
            sleeve_b_vr18_o1: None,
            sleeve_b_sv72_o1: None,
            v1013_c18n_o1: None,
            v1013_fb1c_o1: None,
            v1013_kf48p_o1: None,
            v1013_f_disp_o1: None,
            v1013_brcp_o1: None,
            v1014_fp_ret_div_o1: None,
            v1014_part18_o1: None,
            v1014_f_flip72_o1: None,
            v1014_vov72_o1: None,
            v1015_clv_acc12_48_o1: None,
            v1015_n_tail18_72_o1: None,
            v1015_r_ac1_24_72_o1: None,
            v1015_n_nt_ac1_72_o1: None,
            v1015_n_p_imp12_72_o1: None,
            sleeve_b_is_rollover: false,
            score: 88.0,
            reason: "test short".into(),
        };
        let fill = store.plan_hl_entry(&sig, 9_500.0, now).unwrap();
        assert_eq!(fill.side, PerpSide::Short);
        assert!(fill.stop_px_usd > fill.fill_vwap_px);
        assert!(fill.tp_px_usd < fill.fill_vwap_px);

        let mut pos = HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: STRATEGY_SLEEVE_A.into(),
            chain: "hyperliquid".into(),
            symbol: "SUI".into(),
            token_address: hl_token_key("SUI"),
            pool_address: hl_pool_key("SUI"),
            side: Some("SHORT".into()),
            size_coins: Some(fill.size_coins),
            sz_decimals: Some(fill.sz_decimals),
            oracle_px_usd: Some(fill.oracle_px),
            entry_px_usd: fill.fill_vwap_px,
            current_px_usd: fill.fill_vwap_px,
            peak_px_usd: fill.fill_vwap_px,
            initial_cost_usd: fill.margin_usd,
            remaining_cost_usd: fill.margin_usd,
            current_value_usd: fill.margin_usd,
            fees_paid_usd: fill.entry_fee_usd,
            realized_pnl_usd: Some(-fill.entry_fee_usd),
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: fill.tp_px_usd,
            stop_loss_px_usd: fill.stop_px_usd,
            max_hold_seconds: 9_000.0,
            opened_at_epoch: now,
            opened_at: "2026-12-04T12:00:00Z".into(),
            ..Default::default()
        };

        // Tick 1: uncrossed book arms resting maker TP
        let hold_dec = store.evaluate_open_position(&mut pos, now + 1.0).unwrap();
        assert!(!hold_dec.should_exit);
        assert!(pos.resting_tp_px_usd.is_some());

        // Tick 2: price drops past SHORT TP (`best_ask <= tp_px - half_spread`) -> 1.5 bps Maker TP!
        store.update_book(sample_book("SUI", fill.tp_px_usd * 0.997, now + 120.0));
        let exit_dec = store.evaluate_open_position(&mut pos, now + 120.0).unwrap();
        assert!(exit_dec.should_exit);
        assert_eq!(exit_dec.fee_bps, HL_MAKER_FEE_BPS);
        assert_eq!(exit_dec.reason, "Maker limit take-profit");
        assert!(exit_dec.net_pnl_usd > 35.0);
        assert_eq!(
            round2(pos.remaining_cost_usd + exit_dec.net_pnl_usd),
            exit_dec.proceeds_usd
        );
    }

    #[test]
    fn sleeve_a_triggers_synchronized_lead_lag_and_enforces_2b_crowding_veto() {
        let store = HlPerpStore::new();
        let base_t = 1_760_000_100_i64 - 295 * 300;
        let mut btc = Vec::new();
        let mut sol = Vec::new();
        let mut sui = Vec::new();
        let mut ena = Vec::new();
        let mut p_btc = 90_000.0;
        let mut p_sol = 70.0;
        let mut p_sui = 2.0;
        let mut p_ena = 0.50;

        for i in 0..293 {
            let t = base_t + i * 300;
            let osc = if i % 2 == 0 { 0.0012 } else { -0.00118 };
            let (rb, rs, r_sui, r_ena, vol_mult) = if i >= 290 {
                // Orderly -3.3 sigma impulse (`|zLead| <= 4.0`, `|r1h| <= 3.5%`, `gap ~ 72 bps`)
                (-0.0022, -0.0024, -0.0005, -0.0005, 2.6)
            } else {
                (osc, osc * 1.1, osc * 1.35, osc * 1.35, 1.0)
            };
            let step = |p: &mut f64, r: f64, vm: f64| -> HlCandleBar {
                let o = *p;
                let c = o * (1.0 + r);
                *p = c;
                HlCandleBar {
                    open_sec: t,
                    open: o,
                    high: o.max(c) * 1.0008,
                    low: o.min(c) * 0.9992,
                    close: c,
                    volume_usd: 1_000_000.0 * vm,
                    num_trades: 0,
                }
            };
            btc.push(step(&mut p_btc, rb, vol_mult));
            sol.push(step(&mut p_sol, rs, vol_mult));
            sui.push(step(&mut p_sui, r_sui, 1.0));
            ena.push(step(&mut p_ena, r_ena, 1.0));
        }
        store.upsert_candles("BTC", false, &btc);
        store.upsert_candles("SOL", false, &sol);
        store.upsert_candles("SUI", false, &sui);
        store.upsert_candles("ENA", false, &ena);

        let eval_epoch = (btc.last().unwrap().open_sec + 305) as f64;
        for (c, px, fund, prem) in [
            ("BTC", p_btc, 0.00001, 0.0),
            ("SOL", p_sol, 0.00001, 0.0),
            ("SUI", p_sui, 0.00001, -1.0),   // Passes 2B Short check
            ("ENA", p_ena, -0.00005, -12.0), // Crowded negative funding -> VETOED by 2B!
        ] {
            store.update_book(sample_book(c, px, eval_epoch));
            store.update_coin_ctx(HlCoinCtx {
                coin: c.into(),
                sz_decimals: 1,
                max_leverage: 10,
                is_delisted: false,
                funding_1h: fund,
                open_interest_usd: 25_000_000.0,
                day_ntl_vlm: 30_000_000.0,
                oracle_px: px,
                mark_px: px,
                premium_bps: prem,
                updated_at_epoch: eval_epoch,
            });
        }

        let sigs = store.evaluate_entry_signals(eval_epoch, &BTreeMap::new(), &BTreeMap::new());
        assert_eq!(sigs.len(), 1);
        assert_eq!(sigs[0].coin, "SUI");
        assert_eq!(sigs[0].side, PerpSide::Short);
        assert_eq!(sigs[0].strategy_id, STRATEGY_SLEEVE_A);
        assert!((sigs[0].target_notional_usd - 2_400.0).abs() < 1e-9);
    }

    #[test]
    fn sleeve_a_g1_and_g2_veto_hammer_rejection_wicks_and_fake_follower_rebound_lag() {
        let store = HlPerpStore::new();
        let base_t = 1_760_000_100_i64 - 295 * 300;
        let mut btc = Vec::new();
        let mut sol = Vec::new();
        let mut sui_clean = Vec::new();
        let mut ena_wicked = Vec::new();
        let (mut p_btc, mut p_sol, mut p_sui, mut p_ena) = (90_000.0, 70.0, 2.0, 0.50);

        for i in 0..293 {
            let t = base_t + i * 300;
            let osc = if i % 2 == 0 { 0.0012 } else { -0.00118 };
            let (rb, rs, r_f, vm) = if i >= 290 {
                (-0.0022, -0.0024, -0.0005, 2.6)
            } else {
                (osc, osc * 1.1, osc * 1.35, 1.0)
            };
            let step = |p: &mut f64, r: f64, v: f64| -> HlCandleBar {
                let o = *p;
                let c = o * (1.0 + r);
                *p = c;
                HlCandleBar {
                    open_sec: t,
                    open: o,
                    high: o.max(c) * 1.0008,
                    low: o.min(c) * 0.9992,
                    close: c,
                    volume_usd: 1_000_000.0 * v,
                    num_trades: 0,
                }
            };
            btc.push(step(&mut p_btc, rb, vm));
            sol.push(step(&mut p_sol, rs, vm));
            sui_clean.push(step(&mut p_sui, r_f, 1.0));
            let mut b_ena = step(&mut p_ena, r_f, 1.0);
            if i == 292 {
                // ENA already wicked -1.8% intra-bar and bounced +165 bps off its low (fake lag!)
                b_ena.low = b_ena.close * (1.0 - 0.0165);
            }
            ena_wicked.push(b_ena);
        }

        let eval_epoch = (btc.last().unwrap().open_sec + 305) as f64;
        for (c, px) in [
            ("BTC", p_btc),
            ("SOL", p_sol),
            ("SUI", p_sui),
            ("ENA", p_ena),
        ] {
            store.update_book(sample_book(c, px, eval_epoch));
            store.update_coin_ctx(HlCoinCtx {
                coin: c.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                funding_1h: 0.000_01,
                open_interest_usd: 25_000_000.0,
                day_ntl_vlm: 30_000_000.0,
                oracle_px: px,
                mark_px: px,
                premium_bps: -0.5,
                updated_at_epoch: eval_epoch,
            });
        }
        store.upsert_candles("SOL", false, &sol);
        store.upsert_candles("SUI", false, &sui_clean);
        store.upsert_candles("ENA", false, &ena_wicked);

        // 1. G2 check: clean leader impulse admits SUI (`rebound <= 40 bps`) and vetoes ENA (`rebound = 168 bps`)
        store.upsert_candles("BTC", false, &btc);
        let sigs_g2 = store.evaluate_entry_signals(eval_epoch, &BTreeMap::new(), &BTreeMap::new());
        assert_eq!(sigs_g2.len(), 1);
        assert_eq!(sigs_g2[0].coin, "SUI");

        // 2. G1 check: if BTC's last bar had a deep -4.5% liquidation wick & hammer bounce (`rng_15m > 3.2%`, `CLV < 0.60`),
        //    even SUI is vetoed while `prev_lead_signal_dir` still latches `-1`!
        let store_g1 = HlPerpStore::new();
        let mut btc_hammer = btc.clone();
        btc_hammer[292].low = btc_hammer[292].close * 0.960; // >4% hammer wick!
        store_g1.upsert_candles("BTC", false, &btc_hammer);
        store_g1.upsert_candles("SOL", false, &sol);
        store_g1.upsert_candles("SUI", false, &sui_clean);
        for (c, px) in [("BTC", p_btc), ("SOL", p_sol), ("SUI", p_sui)] {
            store_g1.update_book(sample_book(c, px, eval_epoch));
            store_g1.update_coin_ctx(HlCoinCtx {
                coin: c.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                funding_1h: 0.000_01,
                open_interest_usd: 25_000_000.0,
                day_ntl_vlm: 30_000_000.0,
                oracle_px: px,
                mark_px: px,
                premium_bps: -0.5,
                updated_at_epoch: eval_epoch,
            });
        }
        assert!(store_g1
            .evaluate_entry_signals(eval_epoch, &BTreeMap::new(), &BTreeMap::new())
            .is_empty());
    }

    #[test]
    fn warmup_gate_blocks_mid_warmup_entries_and_premium_history_seeds_zscore() {
        let store = HlPerpStore::new();
        store.set_warmup_ready(false);
        assert!(!store.is_warmup_ready());
        assert!(store
            .evaluate_entry_signals(1_760_000_400.0, &BTreeMap::new(), &BTreeMap::new())
            .is_empty());

        let mut samples = Vec::new();
        for k in 0..24 {
            let prem = if k % 2 == 0 { -1.0 } else { 1.0 };
            samples.push((1_760_000_000 + k * 3_600, prem));
        }
        store.seed_premium_history("SUI", &samples);
        let z = store.premium_zscore("SUI", 3.0);
        assert!((z - 3.0).abs() < 1e-6);

        store.set_warmup_ready(true);
        assert!(store.is_warmup_ready());
    }

    #[test]
    fn sleeve_b_enforces_3bps_spread_cap_and_atr_normalized_ranking() {
        let store = HlPerpStore::new();
        // Day anchor at 1_760_054_400 (00:00 UTC); evaluate after 02:00 UTC bar (`+7*900` open -> `+8*900` close)
        let day0 = 1_760_054_400_i64;
        let start_15m = day0 - 8 * 86_400; // 768 bars (> 672)
        let last_open = day0 + 7 * 900;
        let eval_epoch = (last_open + 905) as f64;

        let build_series = |base_px: f64, atr_half: f64, break_mult: f64| -> Vec<HlCandleBar> {
            let mut out = Vec::new();
            let mut t = start_15m;
            let mut k = 0i64;
            while t <= last_open {
                // Smooth gentle uptrend so EMA24 > EMA72 & close > EMA24, with small ToD moves (~0.25% floor)
                let trend = base_px * (1.0 + 0.000_04 * (k as f64));
                let c = if t == last_open {
                    // Today's 00:00 open is `day0`; `sigma_tod` floors at `0.0025` -> `upper = open * 1.005`
                    let d0_open = base_px * (1.0 + 0.000_04 * ((day0 - start_15m) / 900) as f64);
                    d0_open * break_mult
                } else {
                    trend
                };
                out.push(HlCandleBar {
                    open_sec: t,
                    open: c,
                    high: c * (1.0 + atr_half),
                    low: c * (1.0 - atr_half),
                    close: c,
                    volume_usd: 2_000_000.0,
                    num_trades: 0,
                });
                t += 900;
                k += 1;
            }
            out
        };

        // BTC: gentle uptrend (`btc_close > btc_ema24 > btc_ema72`), no breakout needed
        let btc_bars = build_series(60_000.0, 0.0015, 1.0020);
        // ETH: +35 bps pierce above 1.0050 (`1.00852`) on tight 20 bps ATR (`norm_pierce ~ 1.75`)
        let eth_bars = build_series(3_000.0, 0.0010, 1.00852);
        // ENA: +55 bps pierce above 1.0050 (`1.01053`) on noisy 120 bps ATR (`norm_pierce ~ 0.46`)
        let ena_bars = build_series(0.50, 0.0060, 1.01053);
        // PUMP: +70 bps pierce (`1.01204`) on tight ATR, BUT spread is 4.2 bps (> 3.0 bps cap -> rejected!)
        let pump_bars = build_series(0.003, 0.0015, 1.01204);

        store.upsert_candles("BTC", true, &btc_bars);
        store.upsert_candles("ETH", true, &eth_bars);
        store.upsert_candles("ENA", true, &ena_bars);
        store.upsert_candles("PUMP", true, &pump_bars);

        for (c, bars, sprd_bps) in [
            ("BTC", &btc_bars, 0.5),
            ("ETH", &eth_bars, 0.8),
            ("ENA", &ena_bars, 1.8),
            ("PUMP", &pump_bars, 4.2),
        ] {
            let mid = bars.last().unwrap().close;
            let mut bk = sample_book(c, mid, eval_epoch);
            bk.spread_bps = sprd_bps;
            store.update_book(bk);
            store.update_coin_ctx(HlCoinCtx {
                coin: c.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                funding_1h: 0.000_01,
                open_interest_usd: 25_000_000.0,
                day_ntl_vlm: 30_000_000.0,
                oracle_px: mid,
                mark_px: mid,
                premium_bps: 1.0,
                updated_at_epoch: eval_epoch,
            });
        }

        // Hold 1 existing Sleeve B slot so only 1 top-ranked Sleeve B slot remains
        let mut open_pos = BTreeMap::new();
        open_pos.insert(
            hl_token_key("SOL"),
            HftPosition {
                strategy_id: STRATEGY_SLEEVE_B.into(),
                chain: "hyperliquid".into(),
                symbol: "SOL".into(),
                ..Default::default()
            },
        );
        let sigs = store.evaluate_entry_signals(eval_epoch, &open_pos, &BTreeMap::new());
        assert_eq!(sigs.len(), 1);
        // PUMP rejected (`4.2 bps > 3.0`), and ETH (`+35 bps / 20 bps ATR`) beats ENA (`+55 bps / 120 bps ATR`)!
        assert_eq!(sigs[0].coin, "ETH");
        assert_eq!(sigs[0].strategy_id, STRATEGY_SLEEVE_B);
        assert_eq!(sigs[0].side, PerpSide::Long);
    }

    #[test]
    fn sleeve_b_crabel_z_ema24_ceiling_vetoes_overextended_breakouts_and_admits_coils() {
        let store = HlPerpStore::new();
        let day0 = 1_760_054_400_i64;
        let start_15m = day0 - 8 * 86_400;
        let last_open = day0 + 7 * 900;
        let eval_epoch = (last_open + 905) as f64;

        let build_series = |base_px: f64,
                            slope_per_bar: f64,
                            atr_half: f64,
                            break_mult: f64|
         -> Vec<HlCandleBar> {
            let mut out = Vec::new();
            let mut t = start_15m;
            let mut k = 0i64;
            while t <= last_open {
                let trend = base_px * (1.0 + slope_per_bar * (k as f64));
                let c = if t == last_open {
                    let d0_open =
                        base_px * (1.0 + slope_per_bar * ((day0 - start_15m) / 900) as f64);
                    d0_open * break_mult
                } else {
                    trend
                };
                out.push(HlCandleBar {
                    open_sec: t,
                    open: c,
                    high: c * (1.0 + atr_half),
                    low: c * (1.0 - atr_half),
                    close: c,
                    volume_usd: 2_000_000.0,
                    num_trades: 0,
                });
                t += 900;
                k += 1;
            }
            out
        };

        let btc_bars = build_series(60_000.0, 0.000_04, 0.0015, 1.0020);
        // ETH: compressed coil launch (`z_ema24 ~ 0.51 <= 0.75`) -> ADMITTED
        let eth_coil = build_series(3_000.0, 0.000_04, 0.0010, 1.0085);
        // LINK: steeply overextended prior 24h run (`slope = 0.00045/bar` on tight `0.0010` ATR -> `z_ema24 > 1.25 > 0.75`) -> VETOED
        let link_overextended = build_series(15.0, 0.000_45, 0.0010, 1.0125);

        store.upsert_candles("BTC", true, &btc_bars);
        store.upsert_candles("ETH", true, &eth_coil);
        store.upsert_candles("LINK", true, &link_overextended);

        for (c, bars) in [
            ("BTC", &btc_bars),
            ("ETH", &eth_coil),
            ("LINK", &link_overextended),
        ] {
            let mid = bars.last().unwrap().close;
            store.update_book(sample_book(c, mid, eval_epoch));
            store.update_coin_ctx(HlCoinCtx {
                coin: c.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                funding_1h: 0.000_01,
                open_interest_usd: 25_000_000.0,
                day_ntl_vlm: 30_000_000.0,
                oracle_px: mid,
                mark_px: mid,
                premium_bps: 1.0,
                updated_at_epoch: eval_epoch,
            });
        }

        let sigs = store.evaluate_entry_signals(eval_epoch, &BTreeMap::new(), &BTreeMap::new());
        assert_eq!(sigs.len(), 1);
        assert_eq!(sigs[0].coin, "ETH");
        assert!(sigs[0].reason.contains("zEMA24"));
    }

    #[test]
    fn sleeve_b_2344_utc_passive_maker_eod_prequote_and_2345_taker_fallback() {
        let store = HlPerpStore::new();
        let day0 = 1_760_054_400_i64; // 00:00:00 UTC
        let t_open = (day0 + 18 * 3_600) as f64;
        let t_2344_05 = (day0 + 23 * 3_600 + 44 * 60 + 5) as f64;
        let t_2344_30 = (day0 + 23 * 3_600 + 44 * 60 + 30) as f64;
        let t_2345_02 = (day0 + 23 * 3_600 + 45 * 60 + 2) as f64;

        store.update_coin_ctx(HlCoinCtx {
            coin: "ETH".into(),
            sz_decimals: 3,
            max_leverage: 10,
            is_delisted: false,
            funding_1h: 0.0,
            open_interest_usd: 50_000_000.0,
            day_ntl_vlm: 80_000_000.0,
            oracle_px: 2_010.0,
            mark_px: 2_010.0,
            premium_bps: 0.0,
            updated_at_epoch: t_2344_05,
        });

        let mut pos = HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: STRATEGY_SLEEVE_B.into(),
            chain: "hyperliquid".into(),
            symbol: "ETH".into(),
            token_address: hl_token_key("ETH"),
            pool_address: hl_pool_key("ETH"),
            side: Some("LONG".into()),
            size_coins: Some(0.900),
            sz_decimals: Some(3),
            oracle_px_usd: Some(2_000.0),
            entry_px_usd: 2_000.0,
            current_px_usd: 2_010.0,
            peak_px_usd: 2_010.0,
            initial_cost_usd: 1_800.0,
            remaining_cost_usd: 1_800.0,
            current_value_usd: 1_809.0,
            fees_paid_usd: 0.81,
            realized_pnl_usd: Some(-0.81),
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: 2_120.0,
            resting_tp_px_usd: Some(2_120.0),
            stop_loss_px_usd: 1_960.0,
            max_hold_seconds: 86_400.0,
            opened_at_epoch: t_open,
            opened_at: "2026-10-10T18:00:00Z".into(),
            ..Default::default()
        };

        // 1. At 23:44:05 UTC, passive BBO offer pegs to `best_ask` without self-filling
        let bk1 = sample_book("ETH", 2_010.0, t_2344_05);
        let pegged_ask = bk1.asks[0].0;
        store.update_book(bk1);
        let d1 = store.evaluate_open_position(&mut pos, t_2344_05).unwrap();
        assert!(!d1.should_exit);
        assert!((pos.resting_tp_px_usd.unwrap() - pegged_ask).abs() < 1e-9);

        // 2. At 23:44:30 UTC, buyers trade through `pegged_ask` -> 1.5 bps Maker EOD fill!
        let mut pos_maker = pos.clone();
        store.update_book(sample_book("ETH", 2_011.0, t_2344_30));
        let d2 = store
            .evaluate_open_position(&mut pos_maker, t_2344_30)
            .unwrap();
        assert!(d2.should_exit);
        assert_eq!(d2.fee_bps, HL_MAKER_FEE_BPS);
        assert_eq!(d2.reason, "UTC EOD maker flat exit");

        // 3. If no trade-through occurs during 23:44 UTC, 23:45:02 UTC executes guaranteed Taker flat
        store.update_book(sample_book("ETH", 2_009.5, t_2345_02));
        let d3 = store.evaluate_open_position(&mut pos, t_2345_02).unwrap();
        assert!(d3.should_exit);
        assert_eq!(d3.fee_bps, HL_TAKER_FEE_BPS);
        assert_eq!(d3.reason, "UTC EOD flat exit");
    }

    #[test]
    fn quorum_latch_and_ewma_spread_prevent_partial_sync_race_and_1tick_flicker_drop() {
        let store = HlPerpStore::new();
        let day0 = 1_760_054_400_i64;
        let start_15m = day0 - 8 * 86_400;
        let last_open = day0 + 7 * 900;
        let eval_epoch = (last_open + 904) as f64;

        let build_series = |base_px: f64, atr_half: f64, break_mult: f64| -> Vec<HlCandleBar> {
            let mut out = Vec::new();
            let mut t = start_15m;
            let mut k = 0i64;
            while t <= last_open {
                let trend = base_px * (1.0 + 0.000_04 * (k as f64));
                let c = if t == last_open {
                    let d0_open = base_px * (1.0 + 0.000_04 * ((day0 - start_15m) / 900) as f64);
                    d0_open * break_mult
                } else {
                    trend
                };
                out.push(HlCandleBar {
                    open_sec: t,
                    open: c,
                    high: c * (1.0 + atr_half),
                    low: c * (1.0 - atr_half),
                    close: c,
                    volume_usd: 2_000_000.0,
                    num_trades: 0,
                });
                t += 900;
                k += 1;
            }
            out
        };

        let btc_bars = build_series(60_000.0, 0.0015, 1.0020);
        let eth_bars = build_series(3_000.0, 0.0010, 1.0085);
        let sol_bars = build_series(150.0, 0.0015, 1.0015);
        let pump_bars = build_series(0.003, 0.0015, 1.0120);

        // Simulate prior state at `last_open - 900`, plus ONLY BTC receiving `last_open` first!
        store.upsert_candles_batch(
            true,
            &[
                ("BTC", &btc_bars[..]),
                ("ETH", &eth_bars[..eth_bars.len() - 1]),
                ("SOL", &sol_bars[..sol_bars.len() - 1]),
                ("PUMP", &pump_bars[..pump_bars.len() - 1]),
            ],
        );

        for (c, bars, base_sprd) in [
            ("BTC", &btc_bars, 0.5),
            ("ETH", &eth_bars, 1.0),
            ("SOL", &sol_bars, 0.6),
            ("PUMP", &pump_bars, 4.2),
        ] {
            let mid = bars.last().unwrap().close;
            let mut bk = sample_book(c, mid, eval_epoch - 1.0);
            bk.spread_bps = base_sprd;
            store.update_book(bk);
            store.update_coin_ctx(HlCoinCtx {
                coin: c.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                funding_1h: 0.000_01,
                open_interest_usd: 25_000_000.0,
                day_ntl_vlm: 30_000_000.0,
                oracle_px: mid,
                mark_px: mid,
                premium_bps: 1.0,
                updated_at_epoch: eval_epoch,
            });
        }
        // Inject a 1-frame 3.4 bps WS spread flicker on ETH (`ewma = 0.2*3.4 + 0.8*1.0 = 1.48 <= 3.0`)
        let eth_mid = eth_bars.last().unwrap().close;
        let mut eth_flicker = sample_book("ETH", eth_mid, eval_epoch);
        eth_flicker.spread_bps = 3.4;
        store.update_book(eth_flicker);

        // 1. With only 1/4 warm coins synced at `last_open`, quorum blocks premature latch!
        assert!(store
            .evaluate_entry_signals(eval_epoch, &BTreeMap::new(), &BTreeMap::new())
            .is_empty());

        // 2. Atomic batch commit brings remaining 3/4 coins to `last_open` -> ETH fires cleanly!
        store.upsert_candles_batch(
            true,
            &[
                ("ETH", &eth_bars[eth_bars.len() - 1..]),
                ("SOL", &sol_bars[sol_bars.len() - 1..]),
                ("PUMP", &pump_bars[pump_bars.len() - 1..]),
            ],
        );
        let sigs =
            store.evaluate_entry_signals(eval_epoch + 0.2, &BTreeMap::new(), &BTreeMap::new());
        assert_eq!(sigs.len(), 1);
        assert_eq!(sigs[0].coin, "ETH");
    }

    #[test]
    fn malformed_or_out_of_order_depth_does_not_replace_a_newer_quote() {
        let store = HlPerpStore::new();
        let snapshot = serde_json::json!({"channel":"l2Book", "data":{"time":100_000,"coin":"SOL",
            "levels":[[{"px":"100","sz":"10"},{"px":"99","sz":"20"}],[{"px":"101","sz":"20"}]]}});
        assert!(store.try_update_book(parse_hl_l2_message(&snapshot).unwrap()));
        let mut malformed = snapshot.clone();
        for bad in ["bad", "99", "98", "101"] {
            malformed["data"]["levels"][0][0]["px"] = serde_json::json!(bad);
            assert!(parse_hl_l2_message(&malformed).is_none());
        }
        let bbo = HlBboQuote {
            coin: "SOL".into(),
            bid_px: 100.5,
            ask_px: 101.5,
            bid_sz: 4.0,
            ask_sz: 10.0,
            updated_at_epoch: 101.0,
        };
        assert!(store.update_bbo(bbo));
        let ewma = store.book_ewma.read().unwrap()["SOL"];
        assert!(!store.try_update_book(parse_hl_l2_message(&snapshot).unwrap()));
        assert_eq!(store.books.read().unwrap()["SOL"].mid_px, 101.0);
        assert_eq!(store.book_ewma.read().unwrap()["SOL"], ewma);
    }

    #[test]
    fn bbo_ws_splice_preserves_l2_depth_prunes_crossed_levels_and_requires_fresh_l2() {
        let store = HlPerpStore::new();
        let t0 = 1_796_662_000.0;

        // Without an underlying 20-level l2Book, L1-only bbo must not synthesize phantom depth.
        let bbo_raw_early = json!({
            "channel": "bbo",
            "data": {
                "coin": "BTC",
                "time": 1_796_662_000_125u64,
                "bbo": [
                    {"px": "47425.0", "sz": "6.5", "n": 30},
                    {"px": "47426.0", "sz": "1.2", "n": 7}
                ]
            }
        })
        .to_string();
        let parsed_early = parse_hl_bbo_ws_frame(&bbo_raw_early).expect("valid bbo");
        assert!(!store.update_bbo(parsed_early));

        // Seed 5-level l2Book at t0: bids [100.0, 99.9, 99.8, 99.7, 99.6], asks [100.1, 100.2, 100.3, 100.4, 100.5]
        store.update_book(HlBookSnapshot {
            coin: "ETH".into(),
            bids: vec![
                (100.0, 5.0),
                (99.9, 10.0),
                (99.8, 15.0),
                (99.7, 20.0),
                (99.6, 25.0),
            ],
            asks: vec![
                (100.1, 5.0),
                (100.2, 10.0),
                (100.3, 15.0),
                (100.4, 20.0),
                (100.5, 25.0),
            ],
            updated_at_epoch: t0,
            mid_px: 100.05,
            spread_bps: 9.995,
            half_spread_px: 0.05,
            top5_depth_usd: 15_015.0,
            obi_5: 0.0,
        });

        // 1. Stepping bid UP to 100.05 replaces prior L1 (100.0) without double-counting it at index 1.
        assert!(store.update_bbo(HlBboQuote {
            coin: "ETH".into(),
            bid_px: 100.05,
            bid_sz: 3.0,
            ask_px: 100.10,
            ask_sz: 4.0,
            updated_at_epoch: t0 + 0.125,
        }));
        let bk_up = store.books.read().unwrap().get("ETH").cloned().unwrap();
        assert_eq!(bk_up.bids[0], (100.05, 3.0));
        assert_eq!(bk_up.bids[1], (99.9, 10.0));
        assert_eq!(bk_up.asks[0], (100.10, 4.0));
        assert_eq!(bk_up.asks[1], (100.2, 10.0));

        // 2. Stepping bid DOWN to 99.85 prunes swept 99.9 level while keeping deeper <99.85 levels.
        assert!(store.update_bbo(HlBboQuote {
            coin: "ETH".into(),
            bid_px: 99.85,
            bid_sz: 8.0,
            ask_px: 99.95,
            ask_sz: 6.0,
            updated_at_epoch: t0 + 0.250,
        }));
        let bk_dn = store.books.read().unwrap().get("ETH").cloned().unwrap();
        assert_eq!(bk_dn.bids[0], (99.85, 8.0));
        assert_eq!(bk_dn.bids[1], (99.8, 15.0));

        // 3. Out-of-order older bbo and expired underlying l2Book (>25s) are rejected.
        assert!(!store.update_bbo(HlBboQuote {
            coin: "ETH".into(),
            bid_px: 99.86,
            bid_sz: 8.0,
            ask_px: 99.96,
            ask_sz: 6.0,
            updated_at_epoch: t0 + 0.200,
        }));
        assert!(!store.update_bbo(HlBboQuote {
            coin: "ETH".into(),
            bid_px: 99.86,
            bid_sz: 8.0,
            ask_px: 99.96,
            ask_sz: 6.0,
            updated_at_epoch: t0 + 30.0,
        }));

        // 4. Null-side and crossed bbo frames fail parsing cleanly.
        let null_bbo = json!({
            "channel": "bbo",
            "data": {"coin": "ETH", "time": 1000, "bbo": [null, {"px": "100.0", "sz": "1.0"}]}
        })
        .to_string();
        assert!(parse_hl_bbo_ws_frame(&null_bbo).is_none());
    }

    #[test]
    fn sleeve_a_8940s_passive_maker_prequote_and_9000s_taker_fallback() {
        let store = HlPerpStore::new();
        let t_open = 1_796_660_000.0;
        let t_pre1 = t_open + 8_945.0;
        let t_pre2 = t_open + 8_970.0;
        let t_exp = t_open + 9_001.0;

        store.update_coin_ctx(HlCoinCtx {
            coin: "HYPE".into(),
            sz_decimals: 2,
            max_leverage: 10,
            is_delisted: false,
            funding_1h: 0.0,
            open_interest_usd: 50_000_000.0,
            day_ntl_vlm: 250_000_000.0,
            oracle_px: 60.00,
            mark_px: 60.00,
            premium_bps: 0.0,
            updated_at_epoch: t_pre1,
        });

        let mut pos = HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: STRATEGY_SLEEVE_A.into(),
            chain: "hyperliquid".into(),
            symbol: "HYPE".into(),
            token_address: hl_token_key("HYPE"),
            pool_address: hl_pool_key("HYPE"),
            side: Some("SHORT".into()),
            size_coins: Some(40.00),
            sz_decimals: Some(2),
            oracle_px_usd: Some(60.00),
            entry_px_usd: 60.00,
            current_px_usd: 59.80,
            peak_px_usd: 59.80,
            initial_cost_usd: 2_400.0,
            remaining_cost_usd: 2_400.0,
            current_value_usd: 2_408.0,
            fees_paid_usd: 1.08,
            realized_pnl_usd: Some(-1.08),
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: 58.20,
            resting_tp_px_usd: Some(58.20),
            stop_loss_px_usd: 61.20,
            max_hold_seconds: 9_000.0,
            opened_at_epoch: t_open,
            opened_at: "2026-12-07T12:00:00Z".into(),
            ..Default::default()
        };

        // 1. At +8,945s (`60s` before `9,000s` horizon), SHORT pegs passive bid at `best_bid`
        let bk1 = sample_book("HYPE", 59.80, t_pre1);
        let pegged_bid = bk1.bids[0].0;
        store.update_book(bk1);
        let d1 = store.evaluate_open_position(&mut pos, t_pre1).unwrap();
        assert!(!d1.should_exit);
        assert!((pos.resting_tp_px_usd.unwrap() - pegged_bid).abs() < 1e-9);

        // 2. At +8,970s, ask drops across `pegged_bid - half_spread` -> fills at `1.5 bps` Maker!
        let mut pos_filled = pos.clone();
        store.update_book(sample_book("HYPE", 59.70, t_pre2));
        let d2 = store
            .evaluate_open_position(&mut pos_filled, t_pre2)
            .unwrap();
        assert!(d2.should_exit);
        assert_eq!(d2.reason, "Horizon maker pre-quote exit");
        assert!((d2.fee_bps - HL_MAKER_FEE_BPS).abs() < 1e-9);
        assert!((d2.exit_px_usd - pegged_bid).abs() < 1e-9);

        // 3. If uncrossed until +9,001s, guaranteed Taker fallback executes at `4.5 bps`
        store.update_book(sample_book("HYPE", 59.90, t_exp));
        let d3 = store.evaluate_open_position(&mut pos, t_exp).unwrap();
        assert!(d3.should_exit);
        assert_eq!(d3.reason, "Horizon time-stop exit");
        assert!((d3.fee_bps - HL_TAKER_FEE_BPS).abs() < 1e-9);
    }

    #[test]
    fn sleeve_a_t90_trimmed_atr_and_vol_proportional_ratchet_resist_flash_spike_and_premature_choke(
    ) {
        // 1. Verify T90 central-trimmed 5m ATR ignores a +25% flash-crash bar in `compute_follower_stats`
        let base_ts = 1_796_600_000_i64;
        let mut f_bars = Vec::with_capacity(295);
        let mut r_lead_hist = Vec::with_capacity(288);
        let mut px = 100.0_f64;
        for i in 0..295 {
            let rl = if i % 2 == 0 { 0.0015 } else { -0.0014 };
            let rf = 1.25 * rl;
            let next_px = px * (1.0 + rf);
            let (high, low) = if i == 120 {
                // Single 25% flash wick inside rolling 24h window
                (next_px * 1.15, next_px * 0.90)
            } else {
                (next_px.max(px) * 1.002, next_px.min(px) * 0.998)
            };
            let ts = base_ts + (i as i64) * 300;
            f_bars.push(HlCandleBar {
                open_sec: ts,
                open: px,
                high,
                low,
                close: next_px,
                volume_usd: 250_000.0,
                num_trades: 0,
            });
            if (4..292).contains(&i) {
                r_lead_hist.push((ts, rl));
            }
            px = next_px;
        }
        let (_, _, atr_pct, _, _, _, _) =
            compute_follower_stats(&f_bars, &r_lead_hist, PerpSide::Long).expect("follower stats");
        // Baseline 5m bar TR is ~58 bps; T90 trims the 25% flash spike cleanly (< 70 bps vs ~70+87=157 bps untrimmed)
        assert!(
            atr_pct < 0.0070,
            "expected trimmed atr_pct < 70 bps, got {atr_pct}"
        );

        // 2. Verify high-ATR Sleeve A Long (`TP = +4.5%`) does NOT prematurely choke at `+1.25%` (`< 0.60*TP = +2.70%`),
        //    and DOES arm volatility-proportional ratchet once peak reaches `+3.00%` (`>= +2.70%`).
        let store = HlPerpStore::new();
        let t0 = 1_796_680_000.0;
        store.update_coin_ctx(HlCoinCtx {
            coin: "SUI".into(),
            sz_decimals: 1,
            max_leverage: 10,
            is_delisted: false,
            funding_1h: 0.0,
            open_interest_usd: 40_000_000.0,
            day_ntl_vlm: 90_000_000.0,
            oracle_px: 2.000,
            mark_px: 2.000,
            premium_bps: 0.0,
            updated_at_epoch: t0,
        });
        let mut pos = HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: STRATEGY_SLEEVE_A.into(),
            chain: "hyperliquid".into(),
            symbol: "SUI".into(),
            token_address: hl_token_key("SUI"),
            pool_address: hl_pool_key("SUI"),
            side: Some("LONG".into()),
            size_coins: Some(1_200.0),
            sz_decimals: Some(1),
            oracle_px_usd: Some(2.000),
            entry_px_usd: 2.000,
            current_px_usd: 2.000,
            peak_px_usd: 2.000,
            initial_cost_usd: 2_400.0,
            remaining_cost_usd: 2_400.0,
            current_value_usd: 2_400.0,
            fees_paid_usd: 1.08,
            realized_pnl_usd: Some(-1.08),
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: 2.090, // +4.50% TP -> 0.60*TP = +2.70%, giveback 0.42*TP = 1.89%
            resting_tp_px_usd: Some(2.090),
            stop_loss_px_usd: 1.950, // -2.50% initial SL
            max_hold_seconds: 9_000.0,
            opened_at_epoch: t0,
            opened_at: "2026-12-08T01:00:00Z".into(),
            ..Default::default()
        };

        // At +1.25% excursion (`2.025`), SL remains at `1.950` (not prematurely jumped to `2.005`)
        store.update_book(sample_book("SUI", 2.026, t0 + 120.0));
        let d_mid = store.evaluate_open_position(&mut pos, t0 + 120.0).unwrap();
        assert!(!d_mid.should_exit);
        assert!((pos.stop_loss_px_usd - 1.950).abs() < 1e-9);

        // At +3.05% excursion (`~2.061` exit_vwap >= `2.70%`), Stage-2 ratchet locks `~(3.05% - 1.89%) = +1.16%` (`> 2.020`)
        store.update_book(sample_book("SUI", 2.062, t0 + 300.0));
        let d_arm = store.evaluate_open_position(&mut pos, t0 + 300.0).unwrap();
        assert!(!d_arm.should_exit);
        assert!(
            pos.stop_loss_px_usd > 2.020,
            "expected ratcheted SL > 2.020, got {}",
            pos.stop_loss_px_usd
        );
    }

    #[test]
    fn v103_50k_isolated_margin_adaptive_l2_and_drawdown_guard_are_exact() {
        let store = HlPerpStore::new();
        let now = 1_796_770_000.0;

        // 1. At $50,000 initial & trading equity: scale = 2.50 * (50_000 / 10_000) = 12.50x
        //    Sleeve A notional = $30,000 ($12,000 margin), Sleeve B notional = $22,500 ($9,000 margin).
        let (scale_50k, dd_50k) = store.compute_sizing_scale(50_000.0, 50_000.0, true);
        assert!(!dd_50k);
        assert!((scale_50k - 12.50).abs() < 1e-9);

        // 2. If equity drops to $46,500 (< 0.94 * $50,000 = $47,000), Moreira & Muir DD guard damps by 0.75x
        let (scale_dd, dd_active) = store.compute_sizing_scale(46_500.0, 50_000.0, false);
        assert!(dd_active);
        assert!((scale_dd - (2.50 * 4.65 * 0.75)).abs() < 1e-9);

        // 3. Adaptive L2 binary-search down-sizes a $22,500 Sleeve B order on a thin $11,000 AAVE book
        //    to fit inside `<= 5.0 bps` impact rather than failing closed, and posts `notional / 2.50` margin.
        store.update_coin_ctx(HlCoinCtx {
            coin: "AAVE".into(),
            sz_decimals: 2,
            max_leverage: 10,
            is_delisted: false,
            funding_1h: 0.0,
            open_interest_usd: 15_000_000.0,
            day_ntl_vlm: 12_000_000.0,
            oracle_px: 100.0,
            mark_px: 100.0,
            premium_bps: 0.0,
            updated_at_epoch: now,
        });
        store.update_book(HlBookSnapshot {
            coin: "AAVE".into(),
            bids: vec![(99.98, 60.0), (99.90, 50.0)],
            asks: vec![
                (100.02, 50.0),  // $5,001 @ +2.0 bps
                (100.06, 50.0),  // cumulative $10,004 @ +4.0 bps (<= 5.0 bps!)
                (100.35, 150.0), // deeper level @ +35 bps (would exceed 5.0 bps!)
            ],
            updated_at_epoch: now,
            mid_px: 100.0,
            spread_bps: 4.0,
            half_spread_px: 0.02,
            top5_depth_usd: 25_000.0,
            obi_5: 0.0,
        });

        let sig_b = HlCandidateSignal {
            strategy_id: STRATEGY_SLEEVE_B,
            coin: "AAVE".into(),
            side: PerpSide::Long,
            target_notional_usd: 22_500.0,
            max_loss_usd: 418.75,
            sl_dist_pct: 0.015,
            tp_dist_pct: 0.045,
            max_hold_seconds: 86_400.0,
            dynamic_band_px_usd: Some(99.5),
            sleeve_b_whip_comb: None,
            sleeve_b_z4_72h: None,
            sleeve_b_ps_24h: None,
            sleeve_b_s_acc_72h: None,
            sleeve_b_z24_orth: None,
            sleeve_b_clv_orth3: None,
            sleeve_b_vr18_o1: None,
            sleeve_b_sv72_o1: None,
            v1013_c18n_o1: None,
            v1013_fb1c_o1: None,
            v1013_kf48p_o1: None,
            v1013_f_disp_o1: None,
            v1013_brcp_o1: None,
            v1014_fp_ret_div_o1: None,
            v1014_part18_o1: None,
            v1014_f_flip72_o1: None,
            v1014_vov72_o1: None,
            v1015_clv_acc12_48_o1: None,
            v1015_n_tail18_72_o1: None,
            v1015_r_ac1_24_72_o1: None,
            v1015_n_nt_ac1_72_o1: None,
            v1015_n_p_imp12_72_o1: None,
            sleeve_b_is_rollover: false,
            score: 85.0,
            reason: "50k adaptive L2 test".into(),
        };
        let fill = store
            .plan_hl_entry(&sig_b, 50_000.0, now)
            .expect("adaptive fill");
        let impact_bps = ((fill.fill_vwap_px / 100.0 - 1.0).abs()) * 10_000.0;
        assert!(impact_bps <= 5.0001, "impact exceeded 5bp: {impact_bps}");
        assert!(fill.notional_usd >= 10_000.0 && fill.notional_usd <= 11_500.0);
        assert!((fill.margin_usd - round2(fill.notional_usd / 2.50)).abs() < 0.02);
        assert!((fill.entry_fee_usd - round2(fill.notional_usd * HL_TAKER_FEE_RATE)).abs() < 0.02);
    }

    #[test]
    fn v10_3_1_sleeve_b_admati_pfleiderer_session_liquidity_weights_and_telemetry() {
        // 1. Exact minute-of-day boundary verification (`bar_close_sec` keyed, V10.3.3 AP-4TIER)
        assert!((sleeve_b_session_weight(30) - 0.50).abs() < 1e-12);
        assert!((sleeve_b_session_weight(480) - 0.50).abs() < 1e-12); // 08:00Z bar close (07:45..08:00Z)
        assert!((sleeve_b_session_weight(481) - 1.20).abs() < 1e-12);
        assert!((sleeve_b_session_weight(495) - 1.20).abs() < 1e-12); // 08:15Z bar close (08:00..08:15Z)
        assert!((sleeve_b_session_weight(1_020) - 1.20).abs() < 1e-12); // 17:00Z bar close (16:45..17:00Z)
        assert!((sleeve_b_session_weight(1_021) - 0.30).abs() < 1e-12);
        assert!((sleeve_b_session_weight(1_080) - 0.30).abs() < 1e-12); // 18:00Z bar close (Post-LDN Lull)
        assert!((sleeve_b_session_weight(1_230) - 0.30).abs() < 1e-12); // 20:30Z bar close (20:15..20:30Z)
        assert!((sleeve_b_session_weight(1_231) - 0.65).abs() < 1e-12);
        assert!((sleeve_b_session_weight(1_245) - 0.65).abs() < 1e-12); // 20:45Z bar close (Post-MOC Late US)
        assert!((sleeve_b_session_weight(1_380) - 0.65).abs() < 1e-12);

        // 2. Dashboard telemetry across Asia (04:10Z), Core (12:10Z), Post-LDN Lull (18:10Z), and Late US (21:10Z) on $50k
        let store = HlPerpStore::new();
        let day0 = 1_760_054_400_i64; // 00:00:00 UTC
        let empty_pos = BTreeMap::new();
        let empty_cd = BTreeMap::new();

        let tel_asia = store.build_dashboard_telemetry(
            (day0 + 4 * 3_600 + 600) as f64,
            50_000.0,
            50_000.0,
            &empty_pos,
            &empty_cd,
        );
        assert!(tel_asia.utc_session_phase.starts_with("ACTIVE"));
        assert!(tel_asia.utc_session_phase.contains("0.50x"));
        assert!((tel_asia.sleeve_a_slot_usd - 30_000.0).abs() < 1e-9);
        assert!((tel_asia.sleeve_b_slot_usd - 11_250.0).abs() < 1e-9);
        assert!((tel_asia.sleeve_b_margin_usd - 4_500.0).abs() < 1e-9);
        assert!((tel_asia.sleeve_b_risk_usd - 209.38).abs() < 1e-9);

        let tel_core = store.build_dashboard_telemetry(
            (day0 + 12 * 3_600 + 600) as f64,
            50_000.0,
            50_000.0,
            &empty_pos,
            &empty_cd,
        );
        assert!(tel_core.utc_session_phase.starts_with("ACTIVE"));
        assert!(tel_core.utc_session_phase.contains("1.20x"));
        assert!((tel_core.sleeve_a_slot_usd - 30_000.0).abs() < 1e-9);
        assert!((tel_core.sleeve_b_slot_usd - 27_000.0).abs() < 1e-9);
        assert!((tel_core.sleeve_b_margin_usd - 10_800.0).abs() < 1e-9);
        assert!((tel_core.sleeve_b_risk_usd - 502.50).abs() < 1e-9);

        let tel_lull = store.build_dashboard_telemetry(
            (day0 + 18 * 3_600 + 600) as f64,
            50_000.0,
            50_000.0,
            &empty_pos,
            &empty_cd,
        );
        assert!(tel_lull.utc_session_phase.starts_with("ACTIVE"));
        assert!(tel_lull.utc_session_phase.contains("0.30x"));
        assert!((tel_lull.sleeve_b_slot_usd - 6_750.0).abs() < 1e-9);
        assert!((tel_lull.sleeve_b_margin_usd - 2_700.0).abs() < 1e-9);
        assert!((tel_lull.sleeve_b_risk_usd - 125.63).abs() < 1e-9);

        let tel_late = store.build_dashboard_telemetry(
            (day0 + 21 * 3_600 + 600) as f64,
            50_000.0,
            50_000.0,
            &empty_pos,
            &empty_cd,
        );
        assert!(tel_late.utc_session_phase.starts_with("ACTIVE"));
        assert!(tel_late.utc_session_phase.contains("0.65x"));
        assert!((tel_late.sleeve_b_slot_usd - 14_625.0).abs() < 1e-9);
        assert!((tel_late.sleeve_b_margin_usd - 5_850.0).abs() < 1e-9);
        assert!((tel_late.sleeve_b_risk_usd - 272.19).abs() < 1e-9);
        assert_eq!(tel_late.sleeve_c_max_slots, 1);
        assert!((tel_late.sleeve_c_slot_usd - 10_125.0).abs() < 1e-9);
        assert!((tel_late.sleeve_c_margin_usd - 4_050.0).abs() < 1e-9);
        assert!((tel_late.sleeve_c_risk_usd - 188.44).abs() < 1e-9);

        // 3. Seeded historical trading-equity HWM activates 0.94 DD guard across daemon restarts
        store.seed_peak_trading_equity(60_000.0);
        let (scale_post_restart, dd_post_restart) =
            store.compute_sizing_scale(55_000.0, 50_000.0, false); // $55k < 0.94 * $60k ($56.4k)
        assert!(dd_post_restart);
        assert!((scale_post_restart - (2.50 * 5.50 * 0.75)).abs() < 1e-9);
    }

    #[test]
    fn v10_3_2_solve_adaptive_l2_fill_monotone_impact_first_rescues_thin_book_band() {
        // Desired $27,000 (`min_notional_usd = $250`), but visible `<= 5.0 bps` depth only holds `$400.40`
        // (`4.00` coins @ `$100.01`, `+1.0 bp`) before jumping to `$101.00` (`+100 bps`).
        // A non-monotone binary search coupling `qty * vwap >= 250` inside the midpoint check probes
        // `~$211` (`< $250`), treats it as invalid, and searches LEFT (`hi = mid - 1`), missing `$400`!
        let asks = vec![(100.01, 4.00), (101.00, 500.0)];
        let (qty, vwap) = solve_adaptive_l2_fill(&asks, 100.0, 27_000.0, 2, 5.0, 250.0)
            .expect("rescued $400 fill");
        let impact_bps = ((vwap / 100.0 - 1.0).abs()) * 10_000.0;
        assert!(impact_bps <= 5.0001, "impact exceeded 5bp: {impact_bps}");
        assert!(
            qty * vwap >= 400.0 && qty * vwap <= 425.0,
            "unexpected rescued notional: {}",
            qty * vwap
        );

        // Truly sub-floor `<= 5.0 bps` depth (`$150 < $250`) still cleanly fails closed (`None`)
        let ultra_thin = vec![(100.01, 1.50), (101.00, 500.0)];
        assert!(solve_adaptive_l2_fill(&ultra_thin, 100.0, 27_000.0, 2, 5.0, 250.0).is_none());
    }

    #[test]
    fn v10_3_2_sleeve_c_shooting_star_climax_fade_isolated_cooldown_and_lifecycle() {
        let store = HlPerpStore::new();
        let day0 = 1_760_054_400_i64; // 00:00:00 UTC
        let start_15m = day0 - 8 * 86_400; // 768 bars (> 672)
        let last_open = day0 + 40 * 900; // 10:00 UTC bar -> closes at 10:15 UTC (1.20x Core session)
        let eval_epoch = (last_open + 905) as f64;

        // BTC calm flat series (so Sleeve B macro trend doesn't fire on BTC, isolating Sleeve C on HYPE)
        let mut btc_bars = Vec::new();
        let mut hype_bars = Vec::new();
        let mut t = start_15m;
        while t <= last_open {
            btc_bars.push(HlCandleBar {
                open_sec: t,
                open: 50_000.0,
                high: 50_100.0,
                low: 49_900.0,
                close: 50_000.0,
                volume_usd: 5_000_000.0,
                num_trades: 0,
            });
            if t < last_open {
                // Calm baseline: ATR15 ~= 0.50% (`50.0 +/- 0.125`), EMA24 ~= 50.0, daily_diff_sigma ~= 4.90%
                // Over last 15 bars before climax, ramp gently from 50.0 to 53.0
                let bars_to_end = (last_open - t) / 900;
                let base = if bars_to_end <= 14 {
                    50.0 + (15 - bars_to_end) as f64 * 0.20
                } else {
                    50.0
                };
                hype_bars.push(HlCandleBar {
                    open_sec: t,
                    open: base,
                    high: base * 1.0025,
                    low: base * 0.9975,
                    close: base,
                    volume_usd: 300_000.0,
                    num_trades: 0,
                });
            } else {
                // Parabolic Shooting-Star Climax bar on HYPE:
                // min_low_4h ~= 49.875; open = 53.20, high = 56.20 (+12.68% 4h rally >> 4.0*ATR, z_up > 2.2 >= 0.85),
                // low = 52.80, close = 53.30 -> span = 3.40, clv_bear = (56.20-53.30)/3.40 = 0.853 >= 0.62,
                // upper_wick = (56.20-53.30)/3.40 = 0.853 >= 0.35, volume = $1.5M (5.0x >= 3.0x)!
                // Note `z_ema24 > 0.75`, so Sleeve B rejects it while Sleeve C harvests the climax SHORT!
                hype_bars.push(HlCandleBar {
                    open_sec: t,
                    open: 53.20,
                    high: 56.20,
                    low: 52.80,
                    close: 53.30,
                    volume_usd: 1_500_000.0,
                    num_trades: 0,
                });
            }
            t += 900;
        }
        store.upsert_candles("BTC", true, &btc_bars);
        store.upsert_candles("HYPE", true, &hype_bars);

        for (coin, px) in [("BTC", 50_000.0), ("SOL", 62.0), ("HYPE", 53.30)] {
            store.update_coin_ctx(HlCoinCtx {
                coin: coin.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                funding_1h: 0.000_012, // +0.12 bp/h (>= -0.10 bp/h)
                open_interest_usd: 80_000_000.0,
                day_ntl_vlm: 120_000_000.0,
                oracle_px: px,
                mark_px: px,
                premium_bps: 1.5,
                updated_at_epoch: eval_epoch,
            });
            store.update_book(HlBookSnapshot {
                coin: coin.into(),
                bids: vec![(px * 0.9999, 5_000.0)],
                asks: vec![(px * 1.0001, 5_000.0)],
                updated_at_epoch: eval_epoch,
                mid_px: px,
                spread_bps: 2.0,
                half_spread_px: px * 0.0001,
                top5_depth_usd: 250_000.0,
                obi_5: -0.10,
            });
        }

        // 1. Even if Sleeve A/B cooldown `"HL:HYPE"` is active, Sleeve C's isolated `"HL_C:HYPE"` is NOT blocked!
        let mut cd = BTreeMap::new();
        cd.insert(hl_token_key("HYPE"), eval_epoch + 5_000.0);
        let sigs = store.evaluate_entry_signals_scaled(
            eval_epoch,
            50_000.0,
            50_000.0,
            &BTreeMap::new(),
            &cd,
        );
        assert_eq!(sigs.len(), 1);
        let sig = &sigs[0];
        assert_eq!(sig.strategy_id, STRATEGY_SLEEVE_C);
        assert_eq!(sig.coin, "HYPE");
        assert_eq!(sig.side, PerpSide::Short);
        assert!((sig.target_notional_usd - 10_125.0).abs() < 1e-9);
        assert!((sig.max_loss_usd - 188.44).abs() < 1e-9);
        assert!((sig.max_hold_seconds - 28_800.0).abs() < 1e-9);

        // 2. When isolated `"HL_C:HYPE"` cooldown IS active (or funding < -0.10 bp/h), Sleeve C blocks cleanly
        let store2 = HlPerpStore::new();
        store2.upsert_candles("BTC", true, &btc_bars);
        store2.upsert_candles("HYPE", true, &hype_bars);
        for (coin, px) in [("BTC", 50_000.0), ("SOL", 62.0), ("HYPE", 53.30)] {
            store2.update_coin_ctx(HlCoinCtx {
                coin: coin.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                funding_1h: 0.000_012,
                open_interest_usd: 80_000_000.0,
                day_ntl_vlm: 120_000_000.0,
                oracle_px: px,
                mark_px: px,
                premium_bps: 1.5,
                updated_at_epoch: eval_epoch,
            });
            store2.update_book(HlBookSnapshot {
                coin: coin.into(),
                bids: vec![(px * 0.9999, 5_000.0)],
                asks: vec![(px * 1.0001, 5_000.0)],
                updated_at_epoch: eval_epoch,
                mid_px: px,
                spread_bps: 2.0,
                half_spread_px: px * 0.0001,
                top5_depth_usd: 250_000.0,
                obi_5: -0.10,
            });
        }
        cd.insert(hl_sleeve_c_cooldown_key("HYPE"), eval_epoch + 3_600.0);
        assert!(store2
            .evaluate_entry_signals_scaled(eval_epoch, 50_000.0, 50_000.0, &BTreeMap::new(), &cd)
            .is_empty());

        // 3. Verify Sleeve C `(0.55 * TP, 0.35 * TP)` profit ratchet and `MX-1` `[28,740s, 28,800s)` pre-quote
        let fill = store
            .plan_hl_entry(sig, 50_000.0, eval_epoch)
            .expect("plan C short");
        let mut pos = HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: STRATEGY_SLEEVE_C.into(),
            chain: "hyperliquid".into(),
            symbol: "HYPE".into(),
            token_address: hl_token_key("HYPE"),
            pool_address: hl_pool_key("HYPE"),
            side: Some("SHORT".into()),
            size_coins: Some(fill.size_coins),
            sz_decimals: Some(2),
            oracle_px_usd: Some(53.30),
            last_funding_hour: Some((eval_epoch as i64) / 3_600),
            cum_funding_pnl_usd: Some(0.0),
            resting_tp_px_usd: Some(fill.tp_px_usd),
            dynamic_band_px_usd: None,
            entry_px_usd: fill.fill_vwap_px,
            current_px_usd: fill.fill_vwap_px,
            peak_px_usd: fill.fill_vwap_px,
            initial_cost_usd: fill.margin_usd,
            remaining_cost_usd: fill.margin_usd,
            current_value_usd: fill.margin_usd,
            fees_paid_usd: fill.entry_fee_usd,
            realized_pnl_usd: Some(-fill.entry_fee_usd),
            unrealized_pnl_usd: 0.0,
            gain_pct: 0.0,
            peak_gain_pct: 0.0,
            liquidity_usd: 250_000.0,
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: fill.tp_px_usd,
            stop_loss_px_usd: fill.stop_px_usd,
            impulse_score: sig.score,
            max_hold_seconds: HL_SLEEVE_C_MAX_HOLD_SECONDS,
            hold_seconds: 0.0,
            wave_tp_triggered: false,
            opened_at_epoch: eval_epoch,
            opened_at: String::new(),
            quote_stale: false,
            quote_age_seconds: Some(0.0),
            security_exit_pending: false,
            pending_security_check: None,
            pending_cross_chain_exit: None,
            execution_blocked_reason: None,
            ..Default::default()
        };

        // Drop price -3.8% (> 0.55 * 6.0% = 3.3% trigger) -> ratchets SHORT stop into profit (< entry_px)!
        let t_ratchet = eval_epoch + 1_200.0;
        let px_fav = fill.fill_vwap_px * 0.960;
        store.update_book(HlBookSnapshot {
            coin: "HYPE".into(),
            bids: vec![(px_fav * 0.9999, 5_000.0)],
            asks: vec![(px_fav * 1.0001, 5_000.0)],
            updated_at_epoch: t_ratchet,
            mid_px: px_fav,
            spread_bps: 2.0,
            half_spread_px: px_fav * 0.0001,
            top5_depth_usd: 250_000.0,
            obi_5: 0.0,
        });
        let dec = store.evaluate_open_position(&mut pos, t_ratchet).unwrap();
        assert!(!dec.should_exit);
        assert!(
            pos.stop_loss_px_usd < pos.entry_px_usd,
            "Sleeve C SHORT stop did not ratchet into profit: sl={} vs entry={}",
            pos.stop_loss_px_usd,
            pos.entry_px_usd
        );

        // At `hold = 28,750s` (`[max_hold - 60s, max_hold)`), MX-1 pre-quotes SHORT exit at `best_bid`!
        let t_pre = eval_epoch + 28_750.0;
        store.update_book(HlBookSnapshot {
            coin: "HYPE".into(),
            bids: vec![(51.50, 5_000.0)],
            asks: vec![(51.52, 5_000.0)],
            updated_at_epoch: t_pre,
            mid_px: 51.51,
            spread_bps: 3.88,
            half_spread_px: 0.01,
            top5_depth_usd: 250_000.0,
            obi_5: 0.0,
        });
        let dec_pre = store.evaluate_open_position(&mut pos, t_pre).unwrap();
        assert!(!dec_pre.should_exit);
        assert_eq!(pos.resting_tp_px_usd, Some(51.50));
    }

    #[test]
    fn v10_3_4_sleeve_b_ghm_coin_sharp_rollover_damping_and_telemetry() {
        let store = HlPerpStore::new();
        // Evaluate right after 10:00 UTC bar (`day0 + 39 * 900` open -> `day0 + 40 * 900` = 10:00Z close, Core 1.20x)
        let day0 = 1_760_054_400_i64;
        let start_15m = day0 - 8 * 86_400; // 768 bars (> 672)
        let last_open = day0 + 39 * 900;
        let eval_epoch = (last_open + 905) as f64;

        // 1. Steady accelerating uptrend helper (`acc_10h >= 0` -> 1.00x full Core $27,000 notional)
        let build_steady = |base_px: f64| -> Vec<HlCandleBar> {
            let mut out = Vec::new();
            let mut t = start_15m;
            let mut k = 0i64;
            while t <= last_open {
                let trend = base_px * (1.0 + 0.000_04 * (k as f64));
                let c = if t == last_open {
                    let d0_open = base_px * (1.0 + 0.000_04 * ((day0 - start_15m) / 900) as f64);
                    d0_open * 1.008 // ~+30 bps above 00Z upper band, z_ema24 < 0.35
                } else {
                    trend
                };
                out.push(HlCandleBar {
                    open_sec: t,
                    open: trend,
                    high: c.max(trend) * 1.0012,
                    low: trend * 0.9988,
                    close: c,
                    volume_usd: 150_000.0,
                    num_trades: 0,
                });
                t += 900;
                k += 1;
            }
            out
        };

        // 2. Aging sharp-rollover series (`acc_10h < -42.0 bps` -> 0.40x damped Core $10,800 notional):
        //    Rallied strongly up to `day0 - 10h` (`ema24 >> ema72` by ~+260 bps), then cooled sideways/down
        //    into `day0` so `ema24/ema72` spread contracted by `> 60 bps` over the prior 10h (`40` bars)
        //    while remaining `ema24 > ema72` and freshly piercing today's `00Z` upper band at `last_open`.
        let build_rollover = |base_px: f64| -> Vec<HlCandleBar> {
            let mut out = Vec::new();
            let mut t = start_15m;
            let peak_t = last_open - 48 * 900; // 12h before `last_open` (`2h` before `day0`)
            let mut d0_open_val = base_px;
            while t <= last_open {
                let px = if t <= peak_t - 96 * 900 {
                    base_px
                } else if t <= peak_t {
                    // Ramp +12.0% over 24h (`96` bars) to build wide `ema24 > ema72` spread
                    let u = ((t - (peak_t - 96 * 900)) as f64) / ((96 * 900) as f64);
                    base_px * (1.0 + 0.120 * u)
                } else {
                    // Cool back to `+6.2%` plateau (`ema24` decays to ~`1.070 * base_px > ema72 ~ 1.045 * base_px`)
                    base_px * 1.062
                };
                if t == day0 {
                    d0_open_val = px;
                }
                let c = if t == last_open {
                    // Fresh ~+46.6 bps pierce above `00Z` upper band (`1.0138 * d0_open`) & `> ema24` with `z_ema24 ~ 0.31 <= 0.75`
                    d0_open_val * 1.0185
                } else {
                    px
                };
                out.push(HlCandleBar {
                    open_sec: t,
                    open: px,
                    high: c.max(px) * 1.0018,
                    low: px * 0.9982,
                    close: c,
                    volume_usd: 150_000.0,
                    num_trades: 0,
                });
                t += 900;
            }
            out
        };

        let btc_15 = build_steady(70_000.0);
        let eth_15 = build_steady(2_500.0);
        let sui_15 = build_rollover(2.00);

        let (eth_e24, eth_e72) = ema_pair_15m(&eth_15);
        let eth_acc = coin_ema_spread_accel_10h_bps(&eth_15, PerpSide::Long, eth_e24, eth_e72);
        assert!(
            eth_acc > -10.0,
            "expected steady ETH acc > -10bp, got {eth_acc}"
        );

        let (sui_e24, sui_e72) = ema_pair_15m(&sui_15);
        assert!(sui_e24 > sui_e72, "SUI must still be EMA24 > EMA72");
        let sui_acc = coin_ema_spread_accel_10h_bps(&sui_15, PerpSide::Long, sui_e24, sui_e72);
        assert!(
            sui_acc < -HL_SLEEVE_B_ROLLOVER_CUT_BPS,
            "expected SUI sharp rollover < -42bp, got {sui_acc}"
        );

        store.upsert_candles("BTC", true, &btc_15);
        store.upsert_candles("ETH", true, &eth_15);
        store.upsert_candles("SUI", true, &sui_15);

        for (coin, bars) in [("BTC", &btc_15), ("ETH", &eth_15), ("SUI", &sui_15)] {
            let px = bars.last().unwrap().close;
            store.update_coin_ctx(HlCoinCtx {
                coin: coin.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                day_ntl_vlm: 80_000_000.0,
                open_interest_usd: 25_000_000.0,
                funding_1h: 0.000_010,
                oracle_px: px,
                mark_px: px,
                premium_bps: 1.0,
                updated_at_epoch: eval_epoch,
            });
            store.update_book(HlBookSnapshot {
                coin: coin.into(),
                bids: vec![(px * 0.99995, 20_000.0)],
                asks: vec![(px * 1.00005, 20_000.0)],
                updated_at_epoch: eval_epoch,
                mid_px: px,
                spread_bps: 1.0,
                half_spread_px: px * 0.00005,
                top5_depth_usd: 800_000.0,
                obi_5: 0.10,
            });
        }
        store.set_warmup_ready(true);

        // Hold BTC so ETH and SUI take the 2 Sleeve B slots simultaneously on Core 1.20x ($50,000)
        let mut held = BTreeMap::new();
        held.insert(
            hl_token_key("BTC"),
            HftPosition {
                execution_mode: "PAPER".into(),
                execution_endpoint: HL_TRADE_ENDPOINT.into(),
                strategy_id: STRATEGY_SLEEVE_A.into(),
                chain: "hyperliquid".into(),
                symbol: "BTC".into(),
                token_address: hl_token_key("BTC"),
                pool_address: hl_pool_key("BTC"),
                side: Some("LONG".into()),
                size_coins: Some(0.1),
                sz_decimals: Some(4),
                oracle_px_usd: None,
                last_funding_hour: None,
                cum_funding_pnl_usd: None,
                resting_tp_px_usd: None,
                dynamic_band_px_usd: None,
                entry_px_usd: 70_000.0,
                current_px_usd: 70_000.0,
                peak_px_usd: 70_000.0,
                initial_cost_usd: 2_800.0,
                remaining_cost_usd: 2_800.0,
                current_value_usd: 2_800.0,
                fees_paid_usd: 3.15,
                realized_pnl_usd: Some(-3.15),
                unrealized_pnl_usd: 0.0,
                gain_pct: 0.0,
                peak_gain_pct: 0.0,
                liquidity_usd: 800_000.0,
                trade_fee_bps: Some(4.5),
                target_wave_tp_px_usd: 73_000.0,
                stop_loss_px_usd: 68_500.0,
                impulse_score: 88.0,
                max_hold_seconds: 9_000.0,
                hold_seconds: 0.0,
                wave_tp_triggered: false,
                opened_at_epoch: eval_epoch - 60.0,
                opened_at: String::new(),
                quote_stale: false,
                quote_age_seconds: Some(0.0),
                security_exit_pending: false,
                pending_security_check: None,
                pending_cross_chain_exit: None,
                execution_blocked_reason: None,
                ..Default::default()
            },
        );

        let sigs = store.evaluate_entry_signals_scaled(
            eval_epoch,
            50_000.0,
            50_000.0,
            &held,
            &BTreeMap::new(),
        );
        let eth_sig = sigs
            .iter()
            .find(|s| s.coin == "ETH" && s.strategy_id == STRATEGY_SLEEVE_B)
            .expect("ETH Sleeve B signal");
        let sui_sig = sigs
            .iter()
            .find(|s| s.coin == "SUI" && s.strategy_id == STRATEGY_SLEEVE_B)
            .expect("SUI Sleeve B signal");

        // ETH (steady zero-reversal grind: `ps_gam_24h == 0.0 >= 0.0` & `lmsw_c2_24h == 0.0 >= 0.0`)
        // gets `0.65x * 1.20x Core = 0.78x` ($17,550.00 Ntl / $326.63 Risk) under V10.3.6 PS×LMSW concordance tilt
        assert!((eth_sig.target_notional_usd - 17_550.0).abs() < 1e-6);
        assert!((eth_sig.max_loss_usd - 326.63).abs() < 1e-6);
        assert!(!eth_sig.reason.contains("roll 0.30x"));
        assert!(eth_sig.reason.contains("ps 0.65x"));

        // SUI (sharp rollover < -42bp/10h) is slot-invariantly damped by 0.30x ($8,100.00 Ntl / $150.75 Risk)
        assert!((sui_sig.target_notional_usd - 8_100.0).abs() < 1e-6);
        assert!((sui_sig.max_loss_usd - 150.75).abs() < 1e-6);
        assert!(sui_sig.reason.contains("roll 0.30x"));

        // Telemetry surfaces `ema_acc_10h_bps`, `ps_gam_24h`, and `lmsw_c2_24h` cleanly on both coins
        let tel = store.build_dashboard_telemetry(
            eval_epoch,
            50_000.0,
            50_000.0,
            &held,
            &BTreeMap::new(),
        );
        let sui_tel = tel.coins.iter().find(|c| c.coin == "SUI").unwrap();
        assert!(sui_tel.ema_acc_10h_bps.unwrap() < -42.0);
        assert!(sui_tel.ps_gam_24h.is_some());
        assert!(sui_tel.lmsw_c2_24h.is_some());
    }

    #[test]
    fn v10_3_5_sleeve_b_pastor_stambaugh_24h_volume_autocorr_symmetric_tilt() {
        let store = HlPerpStore::new();
        // Evaluate right after 10:00 UTC bar (`day0 + 39 * 900` open -> `day0 + 40 * 900` = 10:00Z close, Core 1.20x)
        let day0 = 1_760_054_400_i64;
        let start_15m = day0 - 8 * 86_400; // 768 bars (> 672)
        let last_open = day0 + 39 * 900;
        let eval_epoch = (last_open + 905) as f64;

        // 1. Pastor-Stambaugh `< 0.0` Liquidity-Reversal Coil (`ETH`):
        //    Alternating hourly returns (`+0.25%` on heavy $350k hours followed by `-0.20%` next hour)
        //    on top of an established uptrend (`ema24 > ema72`, `acc_10h >= -42.0`), then breaking `00Z` upper!
        let build_ps_series = |base_px: f64, alternating_coil: bool| -> Vec<HlCandleBar> {
            let mut out = Vec::new();
            let mut t = start_15m;
            let mut k = 0i64;
            while t <= last_open {
                let trend = base_px * (1.0 + 0.000_05 * (k as f64));
                let hr_idx = (t - start_15m) / 3_600;
                let bar_in_hr = ((t - start_15m) / 900) % 4;
                let in_last_24h = t >= (last_open + 900 - 24 * 3_600) && t < last_open - 3 * 900;
                let (o_px, c_px, vol_usd) = if t == last_open {
                    let d0_open = base_px * (1.0 + 0.000_05 * ((day0 - start_15m) / 900) as f64);
                    (trend, d0_open * 1.011, 220_000.0)
                } else if in_last_24h {
                    if alternating_coil {
                        // 3-hour dealer liquidity-absorption cycle (`ps_gam_24h < 0` & `lmsw_c2_24h < 0`):
                        // heavy volume surge (`$520k/bar`) reverses next hour (`-0.22%` on `$130k/bar`).
                        let phase = hr_idx.rem_euclid(3);
                        let (ret, v) = if phase == 0 {
                            (0.0012, 520_000.0)
                        } else if phase == 1 {
                            (-0.0011, 130_000.0)
                        } else {
                            (0.0001, 130_000.0)
                        };
                        let o = if bar_in_hr == 0 {
                            trend * (1.0 - ret)
                        } else {
                            trend
                        };
                        let c = if bar_in_hr == 3 {
                            trend * (1.0 + ret)
                        } else {
                            trend
                        };
                        (o, c, v)
                    } else {
                        // Monotone positive hourly returns (`r_{m+1} > 0` and `r_m > 0` -> `ps_gam_24h > 0`, `lmsw_c2_24h >= 0`)
                        let o = if bar_in_hr == 0 {
                            trend * 0.9990
                        } else {
                            trend
                        };
                        let c = if bar_in_hr == 3 {
                            trend * 1.0010
                        } else {
                            trend
                        };
                        (
                            o,
                            c,
                            if hr_idx % 2 == 0 {
                                320_000.0
                            } else {
                                150_000.0
                            },
                        )
                    }
                } else {
                    (trend, trend, 150_000.0)
                };
                out.push(HlCandleBar {
                    open_sec: t,
                    open: o_px,
                    high: o_px.max(c_px) * 1.0012,
                    low: o_px.min(c_px) * 0.9988,
                    close: c_px,
                    volume_usd: vol_usd,
                    num_trades: 0,
                });
                t += 900;
                k += 1;
            }
            out
        };

        let btc_15 = build_ps_series(70_000.0, false);
        let eth_coil_15 = build_ps_series(2_500.0, true);
        let sol_chase_15 = build_ps_series(150.0, false);

        let ps_coil = coin_ps_gamma_24h(&eth_coil_15);
        let ps_chase = coin_ps_gamma_24h(&sol_chase_15);
        assert!(
            ps_coil < -0.25,
            "expected negative coil ps_gam_24h, got {ps_coil}"
        );
        assert!(
            ps_chase > 0.25,
            "expected positive chase ps_gam_24h, got {ps_chase}"
        );

        store.upsert_candles("BTC", true, &btc_15);
        store.upsert_candles("ETH", true, &eth_coil_15);
        store.upsert_candles("SOL", true, &sol_chase_15);

        for (coin, bars) in [
            ("BTC", &btc_15),
            ("ETH", &eth_coil_15),
            ("SOL", &sol_chase_15),
        ] {
            let px = bars.last().unwrap().close;
            store.update_coin_ctx(HlCoinCtx {
                coin: coin.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                day_ntl_vlm: 90_000_000.0,
                open_interest_usd: 30_000_000.0,
                funding_1h: 0.000_010,
                oracle_px: px,
                mark_px: px,
                premium_bps: 1.0,
                updated_at_epoch: eval_epoch,
            });
            store.update_book(HlBookSnapshot {
                coin: coin.into(),
                bids: vec![(px * 0.99995, 25_000.0)],
                asks: vec![(px * 1.00005, 25_000.0)],
                updated_at_epoch: eval_epoch,
                mid_px: px,
                spread_bps: 1.0,
                half_spread_px: px * 0.00005,
                top5_depth_usd: 900_000.0,
                obi_5: 0.10,
            });
        }
        store.set_warmup_ready(true);

        let mut cd = BTreeMap::new();
        cd.insert(hl_token_key("BTC"), eval_epoch + 3_600.0);

        // 1. Live scaled evaluation (`$50,000`, Core `1.20x`):
        //    - ETH (`Q1`: `ps_gam_24h < 0.0` & `lmsw_c2_24h < 0.0`) gets `1.29x * 1.20x = 1.548x` -> `$34,830.00` Ntl / `$648.23` Risk
        //    - SOL (`Q4`: `ps_gam_24h >= 0.0` & `lmsw_c2_24h >= 0.0`) gets `0.65x * 1.20x = 0.78x` -> `$17,550.00` Ntl / `$326.63` Risk
        let sigs = store.evaluate_entry_signals_scaled(
            eval_epoch,
            50_000.0,
            50_000.0,
            &BTreeMap::new(),
            &cd,
        );
        let eth_sig = sigs
            .iter()
            .find(|s| s.coin == "ETH")
            .expect("ETH coil signal");
        let sol_sig = sigs
            .iter()
            .find(|s| s.coin == "SOL")
            .expect("SOL chase signal");
        assert!((eth_sig.target_notional_usd - 34_830.0).abs() < 1e-6);
        assert!((eth_sig.max_loss_usd - 648.23).abs() < 1e-6);
        assert!(eth_sig.reason.contains("ps 1.29x"));
        assert!((sol_sig.target_notional_usd - 17_550.0).abs() < 1e-6);
        assert!((sol_sig.max_loss_usd - 326.63).abs() < 1e-6);
        assert!(sol_sig.reason.contains("ps 0.65x"));

        // 2. Unit-test 3-arg `evaluate_entry_signals` (`apply_session_weights = false`) preserves `$1,800 / $33.50`
        let store_ref = HlPerpStore::new();
        store_ref.upsert_candles("BTC", true, &btc_15);
        store_ref.upsert_candles("ETH", true, &eth_coil_15);
        store_ref.upsert_candles("SOL", true, &sol_chase_15);
        for (coin, bars) in [
            ("BTC", &btc_15),
            ("ETH", &eth_coil_15),
            ("SOL", &sol_chase_15),
        ] {
            let px = bars.last().unwrap().close;
            store_ref.update_coin_ctx(HlCoinCtx {
                coin: coin.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                day_ntl_vlm: 90_000_000.0,
                open_interest_usd: 30_000_000.0,
                funding_1h: 0.000_010,
                oracle_px: px,
                mark_px: px,
                premium_bps: 1.0,
                updated_at_epoch: eval_epoch,
            });
            store_ref.update_book(HlBookSnapshot {
                coin: coin.into(),
                bids: vec![(px * 0.99995, 25_000.0)],
                asks: vec![(px * 1.00005, 25_000.0)],
                updated_at_epoch: eval_epoch,
                mid_px: px,
                spread_bps: 1.0,
                half_spread_px: px * 0.00005,
                top5_depth_usd: 900_000.0,
                obi_5: 0.10,
            });
        }
        store_ref.set_warmup_ready(true);
        let ref_sigs = store_ref.evaluate_entry_signals(eval_epoch, &BTreeMap::new(), &cd);
        let eth_ref = ref_sigs
            .iter()
            .find(|s| s.coin == "ETH")
            .expect("ETH ref signal");
        assert!((eth_ref.target_notional_usd - 1_800.0).abs() < 1e-6);
        assert!((eth_ref.max_loss_usd - 33.50).abs() < 1e-6);
    }

    #[test]
    fn v10_3_6_sleeve_b_ps_lmsw_24h_concordance_four_quadrant_weights() {
        // Exact 4-quadrant zero-threshold concordance weights at `dl = 0.20`:
        assert!((sleeve_b_ps_lmsw_weight(-0.22, -0.18) - 1.29).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_weight(-0.22, 0.00) - 1.02).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_weight(-0.22, 0.14) - 1.02).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_weight(0.15, -0.10) - 0.80).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_weight(0.00, 0.00) - 0.65).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_weight(0.18, 0.25) - 0.65).abs() < 1e-9);

        // Verify `Q2` (`ps_gam_24h < 0.0` via quiet-hour bounce while high-volume shocks continue `lmsw_c2_24h > 0.0`)
        // and `Q3` (`ps_gam_24h > 0.0` while high-volume shocks reverse `lmsw_c2_24h < 0.0`) on synthetic 15m bars:
        let t0 = 1_760_000_000_i64;
        let build_quad = |q2_mode: bool| -> Vec<HlCandleBar> {
            let mut bars = Vec::new();
            for h in 0..26i64 {
                let (ret, vol) = if q2_mode {
                    // Quiet hours bounce sharply (-/+0.30% on $80k/bar), heavy hours continue mildly (+0.05% on $450k/bar)
                    match h % 4 {
                        0 => (0.0015, 80_000.0),
                        1 => (-0.0015, 80_000.0),
                        _ => (0.00025, 450_000.0),
                    }
                } else {
                    // Quiet hours continue strongly (+0.44% on $220k/bar), heavy surge reverses (-0.20% next hour after $420k/bar)
                    match h % 4 {
                        3 => (0.0010, 420_000.0),
                        0 => (-0.0010, 220_000.0),
                        _ => (0.0022, 220_000.0),
                    }
                };
                for sub in 0..4i64 {
                    let o = if sub == 0 { 100.0 * (1.0 - ret) } else { 100.0 };
                    let c = if sub == 3 { 100.0 * (1.0 + ret) } else { 100.0 };
                    bars.push(HlCandleBar {
                        open_sec: t0 + (h * 4 + sub) * 900,
                        open: o,
                        high: o.max(c) * 1.001,
                        low: o.min(c) * 0.999,
                        close: c,
                        volume_usd: vol,
                        num_trades: 0,
                    });
                }
            }
            bars
        };
        let (ps_q2, c2_q2) = coin_ps_lmsw_24h(&build_quad(true));
        assert!(
            ps_q2 < 0.0 && c2_q2 > 0.0,
            "expected Q2 (ps<0, c2>0), got ({ps_q2}, {c2_q2})"
        );
        assert!((sleeve_b_ps_lmsw_weight(ps_q2, c2_q2) - 1.02).abs() < 1e-9);

        let (ps_q3, c2_q3) = coin_ps_lmsw_24h(&build_quad(false));
        assert!(
            ps_q3 > 0.0 && c2_q3 < 0.0,
            "expected Q3 (ps>0, c2<0), got ({ps_q3}, {c2_q3})"
        );
        assert!((sleeve_b_ps_lmsw_weight(ps_q3, c2_q3) - 0.80).abs() < 1e-9);
    }

    #[test]
    fn v10_3_7_jkl_transaction_count_triple_concordance_clock_invariance_and_scaled_sizing() {
        // 1. Verify all 8 triple-concordance octants + None backward-compatibility fallback:
        //    `kup = 0.28, kdn = 0.80, dl_jk = 0.18, nc_cut = +0.03`
        assert!((sleeve_b_ps_lmsw_jkl_weight(-0.20, -0.15, None) - 1.29).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_jkl_weight(-0.20, -0.15, Some(-0.18)) - 1.3550).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_jkl_weight(-0.20, -0.15, Some(0.02)) - 1.3550).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_jkl_weight(-0.20, -0.15, Some(0.03)) - 1.1042).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_jkl_weight(-0.20, 0.10, Some(-0.12)) - 1.0714).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_jkl_weight(-0.20, 0.10, Some(0.12)) - 0.8731).abs() < 1e-9);
        // `ps >= 0` & `nc2 < +0.03` held unboosted at `base_rw`:
        assert!((sleeve_b_ps_lmsw_jkl_weight(0.12, -0.10, Some(-0.14)) - 0.8000).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_jkl_weight(0.12, -0.10, Some(0.10)) - 0.6848).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_jkl_weight(0.12, 0.18, Some(-0.14)) - 0.6500).abs() < 1e-9);
        assert!((sleeve_b_ps_lmsw_jkl_weight(0.12, 0.18, Some(0.18)) - 0.5564).abs() < 1e-9);

        // 2. Verify `parse_hl_candles_json` parses `candleSnapshot["n"]` (`num_trades`) cleanly:
        let raw_json = br#"[
            {"t": 1760000000000, "o": "100.0", "h": "102.0", "l": "99.0", "c": "100.3", "v": "50.0", "n": 412},
            {"t": 1760000900000, "o": "100.3", "h": "101.0", "l": "100.0", "c": "100.7", "v": "30.0", "n": 188}
        ]"#;
        let parsed = parse_hl_candles_json(raw_json).expect("parse candleSnapshot json");
        assert_eq!(parsed.len(), 2);
        assert_eq!(parsed[0].num_trades, 412);
        assert_eq!(parsed[1].num_trades, 188);

        // 3. Verify `:00Z` 15m-vs-1h exact bit-for-bit `0.0` `jkl_nc2_24h` clock invariance AND
        //    end-to-end `$50,000` Core `1.20x` sizing separation between:
        //    - `ETH` (`O1`: `ps < 0, c2 < 0, nc2 < 0.03` triple-confirmed coil -> `1.3550 * 1.20 = 1.626x`),
        //    - `NEAR` (`O2`: `ps < 0, c2 < 0` via whale block reversal, BUT retail trade-count rush continues `nc2 >= 0.03` -> `1.1042 * 1.20 = 1.32504x`),
        //    - `SOL` (`O8`: `ps >= 0, c2 >= 0, nc2 >= 0.03` triple-confirmed chaser -> `0.5564 * 1.20 = 0.66768x`).
        let day0 = 1_760_054_400_i64;
        let start_15m = day0 - 8 * 86_400;
        let last_open = day0 + 39 * 900; // closes at 10:00:00Z (`:00Z` exact hour boundary, Core `1.20x`)
        let eval_epoch = (last_open + 905) as f64;

        let build_mode_15m = |base_px: f64, mode: u8| -> Vec<HlCandleBar> {
            let mut out = Vec::new();
            let mut t = start_15m;
            let mut k = 0i64;
            while t <= last_open {
                let trend = base_px * (1.0 + 0.000_05 * (k as f64));
                let hr_idx = (t - start_15m) / 3_600;
                let bar_in_hr = ((t - start_15m) / 900) % 4;
                let in_last_24h = t >= (last_open + 900 - 24 * 3_600) && t < last_open - 3 * 900;
                let (o_px, c_px, vol_usd, n_trd) = if t == last_open {
                    let d0_open = base_px * (1.0 + 0.000_05 * ((day0 - start_15m) / 900) as f64);
                    (trend, d0_open * 1.011, 220_000.0, 300_u64)
                } else if in_last_24h {
                    match mode {
                        // Mode 1 (`O1`): heavy dollar-volume AND high trade-count surge reverses next hour
                        1 => {
                            let (ret, v, nt) = match hr_idx.rem_euclid(3) {
                                0 => (0.0012, 520_000.0, 1_800_u64),
                                1 => (-0.0011, 130_000.0, 220_u64),
                                _ => (0.0001, 130_000.0, 220_u64),
                            };
                            let o = if bar_in_hr == 0 {
                                trend * (1.0 - ret)
                            } else {
                                trend
                            };
                            let c = if bar_in_hr == 3 {
                                trend * (1.0 + ret)
                            } else {
                                trend
                            };
                            (o, c, v, nt)
                        }
                        // Mode 2 (`O2`): large-ticket whale volume reverses (`ps<0, c2<0`), while high retail trade-count spam continues (`nc2 >= 0.03`)!
                        2 => {
                            let (ret, v, nt) = match hr_idx.rem_euclid(4) {
                                0 => (0.0014, 900_000.0, 100_u64), // 4 whale blocks -> reverses next hour
                                1 => (-0.0013, 100_000.0, 180_u64),
                                2 => (0.0006, 100_000.0, 2_600_u64), // retail trade-count frenzy -> continues next hour!
                                _ => (0.0006, 100_000.0, 260_u64),
                            };
                            let o = if bar_in_hr == 0 {
                                trend * (1.0 - ret)
                            } else {
                                trend
                            };
                            let c = if bar_in_hr == 3 {
                                trend * (1.0 + ret)
                            } else {
                                trend
                            };
                            (o, c, v, nt)
                        }
                        // Mode 3 (`O8`): monotone continuation on both dollar volume and trade counts (`ps>0, c2>0, nc2>0.03`)
                        _ => {
                            let o = if bar_in_hr == 0 {
                                trend * 0.9990
                            } else {
                                trend
                            };
                            let c = if bar_in_hr == 3 {
                                trend * 1.0010
                            } else {
                                trend
                            };
                            let (v, nt) = if hr_idx % 2 == 0 {
                                (340_000.0, 1_500_u64)
                            } else {
                                (140_000.0, 260_u64)
                            };
                            (o, c, v, nt)
                        }
                    }
                } else {
                    (trend, trend, 150_000.0, 250_u64)
                };
                out.push(HlCandleBar {
                    open_sec: t,
                    open: o_px,
                    high: o_px.max(c_px) * 1.0012,
                    low: o_px.min(c_px) * 0.9988,
                    close: c_px,
                    volume_usd: vol_usd,
                    num_trades: n_trd,
                });
                t += 900;
                k += 1;
            }
            out
        };

        let btc_15 = build_mode_15m(70_000.0, 3);
        let eth_o1 = build_mode_15m(2_500.0, 1);
        let near_o2 = build_mode_15m(5.0, 2);
        let sol_o8 = build_mode_15m(150.0, 3);

        // Verify `:00Z` 15m vs aggregated 1h exact `0.0` `jkl_nc2_24h` equality:
        let eth_1h: Vec<HlCandleBar> = eth_o1
            .as_chunks::<4>()
            .0
            .iter()
            .map(|ch| HlCandleBar {
                open_sec: ch[0].open_sec,
                open: ch[0].open,
                high: ch.iter().map(|b| b.high).fold(f64::NEG_INFINITY, f64::max),
                low: ch.iter().map(|b| b.low).fold(f64::INFINITY, f64::min),
                close: ch[3].close,
                volume_usd: ch.iter().map(|b| b.volume_usd).sum(),
                num_trades: ch.iter().map(|b| b.num_trades).sum(),
            })
            .collect();
        let (ps15, c2_15, nc15) = coin_ps_lmsw_jkl_24h(&eth_o1);
        let (ps1h, c2_1h, nc1h) = coin_ps_lmsw_jkl_24h(&eth_1h);
        assert!((ps15 - ps1h).abs() < 1e-15);
        assert!((c2_15 - c2_1h).abs() < 1e-15);
        assert_eq!(nc15.unwrap(), nc1h.unwrap());
        assert!(ps15 < 0.0 && c2_15 < 0.0 && nc15.unwrap() < 0.0);

        let (ps_o2, c2_o2, nc_o2) = coin_ps_lmsw_jkl_24h(&near_o2);
        assert!(
            ps_o2 < 0.0 && c2_o2 < 0.0 && nc_o2.unwrap() >= 0.03,
            "expected O2 (ps<0, c2<0, nc2>=0.03), got ({ps_o2}, {c2_o2}, {:?})",
            nc_o2
        );

        let store = HlPerpStore::new();
        for (coin, bars) in [
            ("BTC", &btc_15),
            ("ETH", &eth_o1),
            ("NEAR", &near_o2),
            ("SOL", &sol_o8),
        ] {
            store.upsert_candles(coin, true, bars);
            let px = bars.last().unwrap().close;
            store.update_coin_ctx(HlCoinCtx {
                coin: coin.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                day_ntl_vlm: 90_000_000.0,
                open_interest_usd: 30_000_000.0,
                funding_1h: 0.000_010,
                oracle_px: px,
                mark_px: px,
                premium_bps: 1.0,
                updated_at_epoch: eval_epoch,
            });
            store.update_book(HlBookSnapshot {
                coin: coin.into(),
                bids: vec![(px * 0.99995, 25_000.0)],
                asks: vec![(px * 1.00005, 25_000.0)],
                updated_at_epoch: eval_epoch,
                mid_px: px,
                spread_bps: 1.0,
                half_spread_px: px * 0.00005,
                top5_depth_usd: 900_000.0,
                obi_5: 0.10,
            });
        }
        store.set_warmup_ready(true);

        // Pair 1 (`ETH` O1 vs `NEAR` O2, with `BTC` & `SOL` on cooldown):
        let mut cd = BTreeMap::new();
        cd.insert(hl_token_key("BTC"), eval_epoch + 3_600.0);
        cd.insert(hl_token_key("SOL"), eval_epoch + 3_600.0);
        let sigs_12 = store.evaluate_entry_signals_scaled(
            eval_epoch,
            50_000.0,
            50_000.0,
            &BTreeMap::new(),
            &cd,
        );
        let eth_sig = sigs_12.iter().find(|s| s.coin == "ETH").expect("ETH O1");
        let near_sig = sigs_12.iter().find(|s| s.coin == "NEAR").expect("NEAR O2");
        // ETH O1: `$1,800 * 12.5 * 1.20 * 1.3550 = $36,585.00` Ntl / `$680.89` Risk (`ps 1.35x`)
        assert!((eth_sig.target_notional_usd - 36_585.0).abs() < 1e-6);
        assert!((eth_sig.max_loss_usd - 680.89).abs() < 1e-6);
        assert!(eth_sig.reason.contains("ps 1.35x"));
        assert!(eth_sig.reason.contains("nc2 "));
        // NEAR O2: `$1,800 * 12.5 * 1.20 * 1.1042 = $29,813.40` Ntl / `$554.86` Risk (`ps 1.10x`)
        assert!((near_sig.target_notional_usd - 29_813.40).abs() < 1e-6);
        assert!((near_sig.max_loss_usd - 554.86).abs() < 1e-6);
        assert!(near_sig.reason.contains("ps 1.10x"));

        // Pair 2 (`SOL` O8 triple-chaser -> `$1,800 * 12.5 * 1.20 * 0.5564 = $15,022.80` Ntl / `$279.59` Risk):
        let store2 = HlPerpStore::new();
        for (coin, bars) in [("BTC", &btc_15), ("ETH", &eth_o1), ("SOL", &sol_o8)] {
            store2.upsert_candles(coin, true, bars);
            let px = bars.last().unwrap().close;
            store2.update_coin_ctx(HlCoinCtx {
                coin: coin.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                day_ntl_vlm: 90_000_000.0,
                open_interest_usd: 30_000_000.0,
                funding_1h: 0.000_010,
                oracle_px: px,
                mark_px: px,
                premium_bps: 1.0,
                updated_at_epoch: eval_epoch,
            });
            store2.update_book(HlBookSnapshot {
                coin: coin.into(),
                bids: vec![(px * 0.99995, 25_000.0)],
                asks: vec![(px * 1.00005, 25_000.0)],
                updated_at_epoch: eval_epoch,
                mid_px: px,
                spread_bps: 1.0,
                half_spread_px: px * 0.00005,
                top5_depth_usd: 900_000.0,
                obi_5: 0.10,
            });
        }
        store2.set_warmup_ready(true);
        let mut cd2 = BTreeMap::new();
        cd2.insert(hl_token_key("BTC"), eval_epoch + 3_600.0);
        cd2.insert(hl_token_key("ETH"), eval_epoch + 3_600.0);
        let sigs_8 = store2.evaluate_entry_signals_scaled(
            eval_epoch,
            50_000.0,
            50_000.0,
            &BTreeMap::new(),
            &cd2,
        );
        let sol_sig = sigs_8.iter().find(|s| s.coin == "SOL").expect("SOL O8");
        assert!((sol_sig.target_notional_usd - 15_022.80).abs() < 1e-6);
        assert!((sol_sig.max_loss_usd - 279.59).abs() < 1e-6);
        assert!(sol_sig.reason.contains("ps 0.56x"));

        // Telemetry surfaces `jkl_nc2_24h` cleanly:
        let tel = store.build_dashboard_telemetry(
            eval_epoch,
            50_000.0,
            50_000.0,
            &BTreeMap::new(),
            &BTreeMap::new(),
        );
        let eth_tel = tel.coins.iter().find(|c| c.coin == "ETH").unwrap();
        let near_tel = tel.coins.iter().find(|c| c.coin == "NEAR").unwrap();
        assert!(eth_tel.jkl_nc2_24h.unwrap() < 0.0);
        assert!(near_tel.jkl_nc2_24h.unwrap() >= 0.03);
    }

    #[test]
    fn v10_3_9_elpo12_n91_72h_aoib_pbd_fragility_shield_clock_invariance_symmetry_and_damping() {
        // 1. Verify `kup == 0.00` zero-extra-leverage step-damping (`cut = +950.0, kd = 0.32 -> * 0.68`, `>= 0.25`):
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_weight(-0.20, -0.15, Some(-0.18), None) - 1.3550).abs()
                < 1e-9
        );
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_weight(-0.20, -0.15, Some(-0.18), Some(950.0)) - 1.3550)
                .abs()
                < 1e-9
        );
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_weight(-0.20, -0.15, Some(-0.18), Some(1_120.0)) - 0.9214)
                .abs()
                < 1e-9
        );
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_weight(0.12, 0.18, Some(0.18), Some(1_400.0)) - 0.3784)
                .abs()
                < 1e-9
        );
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_weight(0.12, 0.18, Some(0.18), Some(-1_400.0)) - 0.5564)
                .abs()
                < 1e-9
        );

        // 2. Build a 6-coin `>= HL_SLEEVE_B_AOIB_PBD_MIN_UNIVERSE` 15m fixture closing at `:00Z`
        //    (`10:00:00Z`, Core `1.20x`) where:
        //    - `LINK` (`O1` coil) exhibits high own-CLV toxicity precisely during venue-wide pin-bar
        //      wick rejection hours (`aoib_pbd_beta4_72h > +950.0` -> damped `1.3550x * 0.68 = 0.9214x`),
        //    - `ETH` (`O1` coil) exhibits inverse/calm CLV toxicity during venue pin-bar hours
        //      (`aoib_pbd_beta4_72h <= +950.0` -> full `1.3550x`),
        //    - `BTC`, `SOL`, `NEAR`, `AVAX` form the venue pin-bar backdrop (`768` `15m` bars = `192h`).
        let day0 = 1_760_054_400_i64;
        let start_15m = day0 - 8 * 86_400;
        let last_open = day0 + 39 * 900; // closes at `day0 + 40 * 900` = `10:00:00Z` (`:00Z` exact hour)
        let tc = last_open + 900;
        let eval_epoch = (last_open + 905) as f64;

        let build_72h_coin = |base_px: f64, role: u8| -> Vec<HlCandleBar> {
            let mut out = Vec::new();
            let mut t = start_15m;
            let mut k = 0i64;
            while t <= last_open {
                let trend = base_px * (1.0 + 0.000_05 * (k as f64));
                let hr_idx = (t - start_15m) / 3_600;
                let bar_in_hr = ((t - start_15m) / 900) % 4;
                let is_stress_hr = hr_idx.rem_euclid(5) == 0;
                let in_last_24h = t >= (tc - 24 * 3_600) && t < last_open - 3 * 900;

                let (o_px, c_px, vol_usd, n_trd) = if t == last_open && (role == 1 || role == 2) {
                    let d0_open = base_px * (1.0 + 0.000_05 * ((day0 - start_15m) / 900) as f64);
                    (trend, d0_open * 1.011, 220_000.0, 300_u64)
                } else if in_last_24h && (role == 1 || role == 2) {
                    // Both `ETH` (role 1) and `LINK` (role 2) are in `O1` (`ps < 0, c2 < 0, nc2 < 0.03`)
                    let (ret, v, nt) = match hr_idx.rem_euclid(3) {
                        0 => (0.0012, 520_000.0, 1_800_u64),
                        1 => (-0.0011, 130_000.0, 220_u64),
                        _ => (0.0001, 130_000.0, 220_u64),
                    };
                    let o = if bar_in_hr == 0 {
                        trend * (1.0 - ret)
                    } else {
                        trend
                    };
                    let c = if bar_in_hr == 3 {
                        trend * (1.0 + ret)
                    } else {
                        trend
                    };
                    (o, c, v, nt)
                } else {
                    let o = if bar_in_hr == 0 {
                        trend * 0.9994
                    } else {
                        trend
                    };
                    let c = if bar_in_hr == 3 {
                        trend * 1.0006
                    } else {
                        trend
                    };
                    (o, c, 200_000.0, 400_u64)
                };

                // Precompute this hour's final close (`c_hr`) so symmetric `[c_hr / w, c_hr * w]`
                // envelopes produce `aoib == 0` while one-sided wicks produce `aoib == 10,000`.
                let k_hr_end = (hr_idx * 4 + 3) as f64;
                let trend_hr_end = base_px * (1.0 + 0.000_05 * k_hr_end);
                let c_hr = if hr_idx * 4 + 3 == (last_open - start_15m) / 900
                    && (role == 1 || role == 2)
                {
                    let d0_open = base_px * (1.0 + 0.000_05 * ((day0 - start_15m) / 900) as f64);
                    d0_open * 1.011
                } else if (start_15m + hr_idx * 3_600) >= (tc - 24 * 3_600)
                    && (start_15m + hr_idx * 3_600) < last_open - 3 * 900
                    && (role == 1 || role == 2)
                {
                    let ret = match hr_idx.rem_euclid(3) {
                        0 => 0.0012,
                        1 => -0.0011,
                        _ => 0.0001,
                    };
                    trend_hr_end * (1.0 + ret)
                } else {
                    trend_hr_end * 1.0006
                };

                let hi_base = o_px.max(c_px);
                let lo_base = o_px.min(c_px);
                let (high, low) = match role {
                    // Role 1 (`ETH` resilient): symmetric `[c_hr / 1.0035, c_hr * 1.0035]` on stress
                    // hours (`aoib ~ 0`) and one-sided lower wick (`ht = c_hr, lt = c_hr * 0.9960`,
                    // `aoib ~ 10,000`) on calm hours -> negative beta `<< +950.0`!
                    1 => {
                        if is_stress_hr && t != last_open {
                            if bar_in_hr == 3 {
                                (c_hr * 1.0035, c_hr / 1.0035)
                            } else {
                                (hi_base, lo_base)
                            }
                        } else if bar_in_hr == 3 && t != last_open {
                            (c_hr.max(hi_base), (c_hr * 0.9960).min(lo_base))
                        } else {
                            (hi_base * 1.0002, lo_base * 0.9998)
                        }
                    }
                    // Role 2 (`LINK` fragile): one-sided lower wick (`ht = c_hr, lt = c_hr * 0.9955`,
                    // `aoib ~ 10,000`) precisely on venue pin-bar stress hours (`pbdm` high) and
                    // symmetric `[c_hr / 1.0035, c_hr * 1.0035]` (`aoib ~ 0`) on calm hours -> `beta4 >> +950.0`!
                    2 => {
                        if is_stress_hr && t != last_open {
                            if bar_in_hr == 3 {
                                (c_hr.max(hi_base), (c_hr * 0.9955).min(lo_base))
                            } else {
                                (hi_base, lo_base)
                            }
                        } else if bar_in_hr == 3 && t != last_open {
                            (c_hr * 1.0035, c_hr / 1.0035)
                        } else {
                            (hi_base * 1.0002, lo_base * 0.9998)
                        }
                    }
                    // Role 0 (`BTC`, `SOL`, `NEAR`, `AVAX` venue peers): +60 bp upper rejection
                    // pin-bar wick on stress hours (`pbd ~ 55 bp`) vs symmetric wicks on calm hours (`pbd ~ 0 bp`)
                    _ => {
                        if is_stress_hr && bar_in_hr == 3 {
                            (c_hr * 1.0060, lo_base * 0.9995)
                        } else if bar_in_hr == 3 {
                            (c_hr * 1.0020, (c_hr / 1.0020).min(lo_base))
                        } else {
                            (hi_base * 1.0002, lo_base * 0.9998)
                        }
                    }
                };

                out.push(HlCandleBar {
                    open_sec: t,
                    open: o_px,
                    high: high.max(hi_base),
                    low: low.min(lo_base),
                    close: c_px,
                    volume_usd: vol_usd,
                    num_trades: n_trd,
                });
                t += 900;
                k += 1;
            }
            out
        };

        let coins_15m: Vec<(&str, Vec<HlCandleBar>)> = vec![
            ("BTC", build_72h_coin(70_000.0, 0)),
            ("ETH", build_72h_coin(2_500.0, 1)),
            ("LINK", build_72h_coin(18.0, 2)),
            ("SOL", build_72h_coin(150.0, 0)),
            ("NEAR", build_72h_coin(5.0, 0)),
            ("AVAX", build_72h_coin(25.0, 0)),
        ];

        // 3. Verify `:00Z` 4×15m vs 1×1h exact clock invariance (`CLK_DIFF_MAX < 1e-11`) AND
        //    `(P -> 1/P)` unsigned even symmetry (`SYM_DIFF_MAX < 1e-8`) across all 6 coins:
        let coins_1h: Vec<(&str, Vec<HlCandleBar>)> = coins_15m
            .iter()
            .map(|(c, bars)| {
                let agg: Vec<HlCandleBar> = bars
                    .as_chunks::<4>()
                    .0
                    .iter()
                    .map(|ch| HlCandleBar {
                        open_sec: ch[0].open_sec,
                        open: ch[0].open,
                        high: ch.iter().map(|b| b.high).fold(f64::NEG_INFINITY, f64::max),
                        low: ch.iter().map(|b| b.low).fold(f64::INFINITY, f64::min),
                        close: ch[3].close,
                        volume_usd: ch.iter().map(|b| b.volume_usd).sum(),
                        num_trades: ch.iter().map(|b| b.num_trades).sum(),
                    })
                    .collect();
                (*c, agg)
            })
            .collect();
        let coins_inv: Vec<(&str, Vec<HlCandleBar>)> = coins_15m
            .iter()
            .map(|(c, bars)| {
                let inv: Vec<HlCandleBar> = bars
                    .iter()
                    .map(|b| HlCandleBar {
                        open_sec: b.open_sec,
                        open: 1.0 / b.open,
                        high: 1.0 / b.low,
                        low: 1.0 / b.high,
                        close: 1.0 / b.close,
                        volume_usd: b.volume_usd,
                        num_trades: b.num_trades,
                    })
                    .collect();
                (*c, inv)
            })
            .collect();

        let map_15m = compute_elpo12_n91_aoib_pbd_beta4_map(
            coins_15m.iter().map(|(c, v)| (*c, v.as_slice())),
            tc,
            HL_SLEEVE_B_AOIB_PBD_HOURS,
            HL_SLEEVE_B_AOIB_PBD_MIN_UNIVERSE,
        );
        let map_1h = compute_elpo12_n91_aoib_pbd_beta4_map(
            coins_1h.iter().map(|(c, v)| (*c, v.as_slice())),
            tc,
            HL_SLEEVE_B_AOIB_PBD_HOURS,
            HL_SLEEVE_B_AOIB_PBD_MIN_UNIVERSE,
        );
        let map_inv = compute_elpo12_n91_aoib_pbd_beta4_map(
            coins_inv.iter().map(|(c, v)| (*c, v.as_slice())),
            tc,
            HL_SLEEVE_B_AOIB_PBD_HOURS,
            HL_SLEEVE_B_AOIB_PBD_MIN_UNIVERSE,
        );
        assert_eq!(map_15m.len(), 6);
        for (coin, &b15) in &map_15m {
            let b1h = map_1h[coin];
            let binv = map_inv[coin];
            assert!(
                (b15 - b1h).abs() < 1e-11,
                "{coin} 15m vs 1h diff: {} vs {}",
                b15,
                b1h
            );
            assert!(
                (b15 - binv).abs() < 1e-7,
                "{coin} P->1/P diff: {} vs {}",
                b15,
                binv
            );
        }
        assert!(
            map_15m["LINK"] > HL_SLEEVE_B_AOIB_PBD_BETA_CUT,
            "expected LINK fragile beta > 950, got {}",
            map_15m["LINK"]
        );
        assert!(
            map_15m["ETH"] <= HL_SLEEVE_B_AOIB_PBD_BETA_CUT,
            "expected ETH resilient beta <= 950, got {}",
            map_15m["ETH"]
        );

        // 4. End-to-end `$50,000` Core `1.20x` sizing & telemetry verification:
        let store = HlPerpStore::new();
        for (coin, bars) in &coins_15m {
            store.upsert_candles(coin, true, bars);
            let px = bars.last().unwrap().close;
            store.update_coin_ctx(HlCoinCtx {
                coin: (*coin).into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                day_ntl_vlm: 90_000_000.0,
                open_interest_usd: 30_000_000.0,
                funding_1h: 0.000_010,
                oracle_px: px,
                mark_px: px,
                premium_bps: 1.0,
                updated_at_epoch: eval_epoch,
            });
            store.update_book(HlBookSnapshot {
                coin: (*coin).into(),
                bids: vec![(px * 0.99995, 25_000.0)],
                asks: vec![(px * 1.00005, 25_000.0)],
                updated_at_epoch: eval_epoch,
                mid_px: px,
                spread_bps: 1.0,
                half_spread_px: px * 0.00005,
                top5_depth_usd: 900_000.0,
                obi_5: 0.10,
            });
        }
        store.set_warmup_ready(true);

        let mut cd = BTreeMap::new();
        for c in ["BTC", "SOL", "NEAR", "AVAX"] {
            cd.insert(hl_token_key(c), eval_epoch + 3_600.0);
        }
        let sigs = store.evaluate_entry_signals_scaled(
            eval_epoch,
            50_000.0,
            50_000.0,
            &BTreeMap::new(),
            &cd,
        );
        let eth_sig = sigs
            .iter()
            .find(|s| s.coin == "ETH")
            .expect("ETH O1 un-damped");
        let link_sig = sigs
            .iter()
            .find(|s| s.coin == "LINK")
            .expect("LINK O1 damped");

        // ETH (`O1`, resilient `beta4 <= 950.0`): full `1.3550x * 1.20x = 1.626x` -> `$36,585.00` Ntl / `$680.89` Risk
        assert!((eth_sig.target_notional_usd - 36_585.0).abs() < 1e-6);
        assert!((eth_sig.max_loss_usd - 680.89).abs() < 1e-6);
        assert!(eth_sig.reason.contains("ps 1.35x"));
        assert!(!eth_sig.reason.contains("apb "));

        // LINK (`O1`, fragile `beta4 > 950.0`): damped `round4(1.3550 * 0.68) = 0.9214x * 1.20x = 1.10568x`
        // -> `$24,877.80` Ntl / `$463.00` Risk (`ps 0.92x`, `apb ` logged)
        assert!((link_sig.target_notional_usd - 24_877.80).abs() < 1e-6);
        assert!((link_sig.max_loss_usd - 463.00).abs() < 1e-6);
        assert!(link_sig.reason.contains("ps 0.92x"));
        assert!(link_sig.reason.contains("apb +"));

        let tel = store.build_dashboard_telemetry(
            eval_epoch,
            50_000.0,
            50_000.0,
            &BTreeMap::new(),
            &BTreeMap::new(),
        );
        let link_tel = tel.coins.iter().find(|c| c.coin == "LINK").unwrap();
        let eth_tel = tel.coins.iter().find(|c| c.coin == "ETH").unwrap();
        assert!(link_tel.aoib_pbd_beta4_72h.unwrap() > 950.0);
        assert!(eth_tel.aoib_pbd_beta4_72h.unwrap() <= 950.0);
    }

    #[test]
    fn v10_4_0_jkl94_p80_aprm70_fragility_shield_clock_invariance_symmetry_and_damping() {
        // 1. Direct weight helper verification (`kup == 0.00` zero extra leverage + sequential step-damping):
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_weight(-0.20, -0.15, Some(-0.08), None, None) - 1.3550)
                .abs()
                < 1e-9
        );
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_weight(
                -0.20,
                -0.15,
                Some(-0.08),
                Some(800.0),
                Some(13.0)
            ) - 1.3550)
                .abs()
                < 1e-9
        );
        // `jpa_exc > 13.0` alone: `round4(1.3550 * 0.50) = 0.6775`
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_weight(
                -0.20,
                -0.15,
                Some(-0.08),
                Some(800.0),
                Some(18.5)
            ) - 0.6775)
                .abs()
                < 1e-9
        );
        // Joint `apb > 950.0` (`0.68x` -> `0.9214`) AND `jpa_exc > 13.0` (`0.50x` -> `0.4607`):
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_weight(
                -0.20,
                -0.15,
                Some(-0.08),
                Some(1100.0),
                Some(18.5)
            ) - 0.4607)
                .abs()
                < 1e-9
        );
        // `0.25` floor respected on low-concordance octant (`0.5564 * 0.68 = 0.3783 -> * 0.50 = 0.2500`):
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_weight(
                0.20,
                0.15,
                Some(0.10),
                Some(1100.0),
                Some(20.0)
            ) - 0.2500)
                .abs()
                < 1e-9
        );

        // 2. Build a 6-coin `>= HL_SLEEVE_B_DLNT_DGLRNG_APRM_MIN_UNIVERSE` fixture closing at `:00Z`
        //    (`11:00 UTC` Core `1.20x`) across `5m`, `15m`, and `1h` bars + settled `:00:00Z` fundingHistory:
        let day0_00z: i64 = 1_760_486_400; // 2025-10-15 00:00:00 UTC
        let n_bars_15m: usize = 800; // 8.33d > 7d Zarattini & > 70h (`280` 15m bars)
        let eval_day = day0_00z + 8 * 86_400;
        let last_bar_open = eval_day + 10 * 3_600 + 45 * 60; // closes at 11:00:00Z (`:00Z` exact!)
        let tc = last_bar_open + 900;
        let eval_epoch = (tc + 2) as f64;
        let start_open = tc - (n_bars_15m as i64) * 900;

        let universe = ["BTC", "ETH", "SOL", "LINK", "NEAR", "AVAX"];
        let mut settled_fh: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
        let mut settled_fh_neg: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
        for (u_idx, &coin) in universe.iter().enumerate() {
            let mut rows = Vec::new();
            let mut rows_neg = Vec::new();
            for h in 0..80_i64 {
                let fh_sec = tc - (79 - h) * 3_600; // includes `fh_sec == tc` to prove `t_cut = tc - 1` excludes `tc`!
                let m_rev = (tc - 1 - fh_sec).div_euclid(3_600);
                // 4-hour basis cycle (`m_rev % 4 == 0` high basis `~18bp`, else low `~1.5bp`) so a
                // non-symmetric 4-hour `(rng, trades)` trajectory yields strong positive `dlnt * dglrng`
                // on `m_rev % 4 == 0` for LINK (`jpa_exc >> +13.0`) and negative for ETH (`jpa_exc < 0`).
                let high_basis = m_rev % 4 == 0;
                let base_prem = if fh_sec == tc {
                    99_999.0 // extreme sentinel at `tc`: must have ZERO effect due to `t_cut = tc - 1`!
                } else if high_basis {
                    18.0 + (u_idx as f64) * 0.7
                } else {
                    1.5 + (u_idx as f64) * 0.2
                };
                let signed_prem = if (h + u_idx as i64) % 3 == 0 {
                    -base_prem
                } else {
                    base_prem
                };
                rows.push((fh_sec, signed_prem));
                rows_neg.push((fh_sec, -signed_prem));
            }
            settled_fh.insert(coin.to_string(), rows);
            settled_fh_neg.insert(coin.to_string(), rows_neg);
        }

        let mut coins_15m: Vec<(&str, Vec<HlCandleBar>)> = Vec::new();
        for (u_idx, &coin) in universe.iter().enumerate() {
            let base_px = 100.0 + (u_idx as f64) * 10.0;
            let d0_open = base_px * (1.0 + 0.000_05 * ((eval_day - start_open) / 900) as f64);
            let mut bars = Vec::with_capacity(n_bars_15m);
            let mut prev_close = base_px;
            for idx in 0..n_bars_15m {
                let t = start_open + (idx as i64) * 900;
                let is_last = idx + 1 == n_bars_15m;
                let k_from_tc = (tc - t - 900) / 3_600;
                let sub_in_hr = (((t.rem_euclid(3_600)) / 900) as usize).min(3);
                let close = if is_last && (coin == "ETH" || coin == "LINK") {
                    d0_open * 1.0085
                } else {
                    base_px * (1.0 + 0.000_05 * ((idx + 1) as f64))
                };
                // LINK (`u_idx == 3`) surges in trade count AND expands Parkinson log-range on
                // even `k_from_tc` hours (where `aprm` is high `~15bp`), producing large positive
                // `dlnt * dglrng` covariance with `aprmm` (`cs_exc >> +13.0`), while ETH (`u_idx == 1`)
                // moves inversely (`cs_exc < 0 <= +13.0`), and both keep pin-bar `aoib_pbd_beta4_72h <= 950`
                // by centering `close` near geometric mid (`sqrt(H*L)` -> `aoib ~ 0`)!
                let (rng_half, trades_qtr) = if k_from_tc < 72 && !is_last {
                    match (coin, k_from_tc.rem_euclid(4)) {
                        // LINK: from `k+1=1 -> k=0` (`m=0,4,8..` where `aprm` is HIGH `~20bp`),
                        // jumps from `(0.0012, 60)` to `(0.0055, 650)` (`+dlnt * +dglrng >> 0`),
                        // while on `m % 4 in {1,2,3}` (`aprm` LOW `~2bp`) `dlnt` and `dglrng` move
                        // oppositely so `dlnt * dglrng <= 0` -> `Cov >> 0`, `jpa_exc >> +13.0`!
                        ("LINK", 0) => (0.0085, 950_u64),
                        ("LINK", 1) => (0.0011, 50_u64),
                        ("LINK", 2) => (0.0040, 50_u64),
                        ("LINK", _) => (0.0040, 950_u64),
                        // ETH: on `m % 4 == 0` (`aprm` HIGH), trades surge `60 -> 650` while range
                        // compresses `0.0050 -> 0.0013` (`+dlnt * -dglrng < 0`) -> `jpa_exc < 0 <= 13.0`!
                        ("ETH", 0) => (0.0013, 650_u64),
                        ("ETH", 1) => (0.0050, 60_u64),
                        ("ETH", 2) => (0.0025, 220_u64),
                        ("ETH", _) => (0.0025, 220_u64),
                        _ => {
                            let cyc = ((k_from_tc + u_idx as i64).rem_euclid(3)) as f64;
                            (0.0020 + 0.0002 * cyc, 180_u64 + (cyc as u64) * 20)
                        }
                    }
                } else {
                    (0.0018, 160_u64)
                };
                let (high, low) = if sub_in_hr == 1 {
                    (close * (1.0 + rng_half), close / (1.0 + rng_half))
                } else {
                    (
                        close * (1.0 + 0.45 * rng_half),
                        close / (1.0 + 0.45 * rng_half),
                    )
                };
                // Keep `24h` PS<0, LMSW<0, JKL<0.03 (`O1 = 1.3550x`) via alternating 1h volume on recent 24h
                let vol = if k_from_tc < 26 {
                    if k_from_tc % 2 == 0 {
                        1_500_000.0
                    } else {
                        650_000.0
                    }
                } else {
                    900_000.0
                };
                let n_tr = if k_from_tc < 26 {
                    if coin == "LINK" || coin == "ETH" {
                        trades_qtr
                    } else if k_from_tc % 2 == 0 {
                        310
                    } else {
                        110
                    }
                } else {
                    trades_qtr
                };
                bars.push(HlCandleBar {
                    open_sec: t,
                    open: prev_close,
                    high: high.max(close).max(prev_close),
                    low: low.min(close).min(prev_close),
                    close,
                    volume_usd: vol,
                    num_trades: n_tr,
                });
                prev_close = close;
            }
            coins_15m.push((coin, bars));
        }

        // 3. Verify `:00Z` `5m` vs `15m` vs `1h` exact clock invariance (`CLK_DIFF_MAX == 0.0`)
        //    AND `(P -> 1/P, prem -> -prem)` unsigned even symmetry + `fh_sec == tc` causal exclusion:
        let coins_1h: Vec<(&str, Vec<HlCandleBar>)> = coins_15m
            .iter()
            .map(|(c, bars)| {
                let agg: Vec<HlCandleBar> = bars
                    .as_chunks::<4>()
                    .0
                    .iter()
                    .map(|ch| HlCandleBar {
                        open_sec: ch[0].open_sec,
                        open: ch[0].open,
                        high: ch.iter().map(|b| b.high).fold(f64::NEG_INFINITY, f64::max),
                        low: ch.iter().map(|b| b.low).fold(f64::INFINITY, f64::min),
                        close: ch[3].close,
                        volume_usd: ch.iter().map(|b| b.volume_usd).sum(),
                        num_trades: ch.iter().map(|b| b.num_trades).sum(),
                    })
                    .collect();
                (*c, agg)
            })
            .collect();
        let coins_5m: Vec<(&str, Vec<HlCandleBar>)> = coins_15m
            .iter()
            .map(|(c, bars)| {
                let mut split = Vec::with_capacity(bars.len() * 3);
                for b in bars {
                    let n0 = b.num_trades / 3;
                    let n1 = (b.num_trades - n0) / 2;
                    let n2 = b.num_trades - n0 - n1;
                    let mid = 0.5 * (b.open + b.close);
                    split.push(HlCandleBar {
                        open_sec: b.open_sec,
                        open: b.open,
                        high: b.high,
                        low: mid.min(b.open),
                        close: mid,
                        volume_usd: b.volume_usd / 3.0,
                        num_trades: n0,
                    });
                    split.push(HlCandleBar {
                        open_sec: b.open_sec + 300,
                        open: mid,
                        high: mid.max(b.close),
                        low: b.low,
                        close: mid,
                        volume_usd: b.volume_usd / 3.0,
                        num_trades: n1,
                    });
                    split.push(HlCandleBar {
                        open_sec: b.open_sec + 600,
                        open: mid,
                        high: mid.max(b.close),
                        low: mid.min(b.close),
                        close: b.close,
                        volume_usd: b.volume_usd / 3.0,
                        num_trades: n2,
                    });
                }
                (*c, split)
            })
            .collect();
        let coins_inv: Vec<(&str, Vec<HlCandleBar>)> = coins_15m
            .iter()
            .map(|(c, bars)| {
                let inv: Vec<HlCandleBar> = bars
                    .iter()
                    .map(|b| HlCandleBar {
                        open_sec: b.open_sec,
                        open: 1.0 / b.open,
                        high: 1.0 / b.low,
                        low: 1.0 / b.high,
                        close: 1.0 / b.close,
                        volume_usd: b.volume_usd,
                        num_trades: b.num_trades,
                    })
                    .collect();
                (*c, inv)
            })
            .collect();

        let mut settled_fh_no_tc = settled_fh.clone();
        for rows in settled_fh_no_tc.values_mut() {
            rows.retain(|&(t, _)| t < tc);
        }

        let map_15m = compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_exc_map(
            coins_15m.iter().map(|(c, v)| (*c, v.as_slice())),
            &settled_fh,
            tc,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_HOURS,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_MIN_UNIVERSE,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_MAX_STALE_SEC,
        );
        let map_15m_no_tc = compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_exc_map(
            coins_15m.iter().map(|(c, v)| (*c, v.as_slice())),
            &settled_fh_no_tc,
            tc,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_HOURS,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_MIN_UNIVERSE,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_MAX_STALE_SEC,
        );
        let map_1h = compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_exc_map(
            coins_1h.iter().map(|(c, v)| (*c, v.as_slice())),
            &settled_fh,
            tc,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_HOURS,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_MIN_UNIVERSE,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_MAX_STALE_SEC,
        );
        let map_5m = compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_exc_map(
            coins_5m.iter().map(|(c, v)| (*c, v.as_slice())),
            &settled_fh,
            tc,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_HOURS,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_MIN_UNIVERSE,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_MAX_STALE_SEC,
        );
        let map_inv = compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_exc_map(
            coins_inv.iter().map(|(c, v)| (*c, v.as_slice())),
            &settled_fh_neg,
            tc,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_HOURS,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_MIN_UNIVERSE,
            HL_SLEEVE_B_DLNT_DGLRNG_APRM_MAX_STALE_SEC,
        );

        assert_eq!(map_15m.len(), 6);
        for (coin, &b15) in &map_15m {
            assert_eq!(
                b15, map_15m_no_tc[coin],
                "{coin} must strictly exclude funding settled at tc"
            );
            assert!(
                (b15 - map_1h[coin]).abs() < 1e-11,
                "{coin} 15m vs 1h diff: {} vs {}",
                b15,
                map_1h[coin]
            );
            assert!(
                (b15 - map_5m[coin]).abs() < 1e-11,
                "{coin} 15m vs 5m diff: {} vs {}",
                b15,
                map_5m[coin]
            );
            assert!(
                (b15 - map_inv[coin]).abs() < 1e-9,
                "{coin} (P->1/P, prem->-prem) diff: {} vs {}",
                b15,
                map_inv[coin]
            );
        }
        assert!(
            map_15m["LINK"] > HL_SLEEVE_B_DLNT_DGLRNG_APRM_EXC_CUT,
            "expected LINK fragile jpa_exc > 13.0, got {}",
            map_15m["LINK"]
        );
        assert!(
            map_15m["ETH"] <= HL_SLEEVE_B_DLNT_DGLRNG_APRM_EXC_CUT,
            "expected ETH resilient jpa_exc <= 13.0, got {}",
            map_15m["ETH"]
        );

        // 4. End-to-end `$50,000` Core `1.20x` sizing, Signal 2B ring isolation, & telemetry check:
        let store = HlPerpStore::new();
        for (coin, bars) in &coins_15m {
            store.upsert_candles(coin, true, bars);
            store.upsert_settled_funding_history(coin, &settled_fh[*coin]);
            let px = bars.last().unwrap().close;
            store.update_coin_ctx(HlCoinCtx {
                coin: (*coin).into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                day_ntl_vlm: 90_000_000.0,
                open_interest_usd: 30_000_000.0,
                funding_1h: 0.000_010,
                oracle_px: px,
                mark_px: px,
                premium_bps: 1.0,
                updated_at_epoch: eval_epoch,
            });
            store.update_book(HlBookSnapshot {
                coin: (*coin).into(),
                bids: vec![(px * 0.99995, 25_000.0)],
                asks: vec![(px * 1.00005, 25_000.0)],
                updated_at_epoch: eval_epoch,
                mid_px: px,
                spread_bps: 1.0,
                half_spread_px: px * 0.00005,
                top5_depth_usd: 900_000.0,
                obi_5: 0.10,
            });
        }
        // Signal 2B's 5m `premium_ring_72h` only received the single `update_coin_ctx` sample (`< 16`),
        // proving `upsert_settled_funding_history` never contaminates `premium_zscore`:
        assert_eq!(store.premium_zscore("LINK", 1.0), 0.0);
        store.set_warmup_ready(true);

        let mut cd = BTreeMap::new();
        for c in ["BTC", "SOL", "NEAR", "AVAX"] {
            cd.insert(hl_token_key(c), eval_epoch + 3_600.0);
        }
        let sigs = store.evaluate_entry_signals_scaled(
            eval_epoch,
            50_000.0,
            50_000.0,
            &BTreeMap::new(),
            &cd,
        );
        let eth_sig = sigs
            .iter()
            .find(|s| s.coin == "ETH")
            .expect("ETH un-damped");
        let link_sig = sigs
            .iter()
            .find(|s| s.coin == "LINK")
            .expect("LINK jpa damped");

        let elpo_map = compute_elpo12_n91_aoib_pbd_beta4_map(
            coins_15m.iter().map(|(c, v)| (*c, v.as_slice())),
            tc,
            HL_SLEEVE_B_AOIB_PBD_HOURS,
            HL_SLEEVE_B_AOIB_PBD_MIN_UNIVERSE,
        );
        let fh_owned: HashMap<String, Vec<(i64, f64)>> = settled_fh
            .iter()
            .map(|(k, v)| ((*k).to_string(), v.clone()))
            .collect();
        let s42_map = compute_v1042_s_add_map(
            coins_15m.iter().map(|(c, v)| (*c, v.as_slice())),
            &fh_owned,
            tc,
            HL_SLEEVE_B_V1042_ADD_HOURS,
            HL_SLEEVE_B_V1042_ADD_MIN_UNIVERSE,
            HL_SLEEVE_B_V1042_ADD_MAX_STALE_SEC,
        );
        let vz_map =
            compute_v1050_v_whip_z12_map(coins_15m.iter().map(|(c, v)| (*c, v.as_slice())), tc);
        let side_sel = |m: &HashMap<String, (f64, f64)>, c: &str, s: PerpSide| -> Option<f64> {
            m.get(c).map(|&(lp, sp)| match s {
                PerpSide::Long => lp,
                PerpSide::Short => sp,
            })
        };
        let b15_ref = store.bars_15m.read().unwrap();
        let z4_map = compute_v1070_z4_72h_from_deques(&b15_ref, tc);
        let sa_map = compute_v1080_s_acc_72h_from_deques(&b15_ref, tc);
        let zz_map = compute_v1090_z6_z24_1h_from_deques(&b15_ref, tc);
        let ws_map = compute_v1010_wick_supply_orth_24h_from_deques(&b15_ref, tc);
        let vc_map = compute_v1011_vr6_clv_24h_from_deques(&b15_ref, tc);
        let coin_z24_log = |bars: &[HlCandleBar]| -> f64 {
            let (e24, _) = ema_pair_15m(bars);
            let atr15 = compute_trimmed_atr_15m(bars);
            (bars.last().unwrap().close.max(1e-12) / e24.max(1e-12))
                .ln()
                .abs()
                / (atr15 * 96.0_f64.sqrt()).max(1e-6)
        };
        let zz_sel = |c: &str, s: PerpSide| -> Option<(f64, f64)> {
            zz_map.get(c).map(|&((z6p, z6m), (z24p, z24m))| match s {
                PerpSide::Long => (z6p, z24p),
                PerpSide::Short => (z6m, z24m),
            })
        };
        let ws_sel = |c: &str, s: PerpSide| -> Option<(f64, f64)> {
            ws_map.get(c).map(|&(wl, ws)| match s {
                PerpSide::Long => wl,
                PerpSide::Short => ws,
            })
        };
        let eth_w = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1011_weight(
            coin_ps_lmsw_jkl_24h(&coins_15m[1].1).0,
            coin_ps_lmsw_jkl_24h(&coins_15m[1].1).1,
            coin_ps_lmsw_jkl_24h(&coins_15m[1].1).2,
            elpo_map.get("ETH").copied(),
            Some(map_15m["ETH"]),
            side_sel(&s42_map, "ETH", eth_sig.side),
            side_sel(&vz_map, "ETH", eth_sig.side),
            side_sel(&z4_map, "ETH", eth_sig.side),
            side_sel(&sa_map, "ETH", eth_sig.side),
            Some(coin_z24_log(&coins_15m[1].1)),
            zz_sel("ETH", eth_sig.side),
            ws_sel("ETH", eth_sig.side),
            vc_map.get("ETH").map(|&(_, vro, _)| vro),
        );
        let link_w_unshielded = sleeve_b_ps_lmsw_jkl_elpo_jpa_weight(
            coin_ps_lmsw_jkl_24h(&coins_15m[3].1).0,
            coin_ps_lmsw_jkl_24h(&coins_15m[3].1).1,
            coin_ps_lmsw_jkl_24h(&coins_15m[3].1).2,
            elpo_map.get("LINK").copied(),
            None,
        );
        assert!(link_w_unshielded > 0.50);
        let link_w_damped = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1011_weight(
            coin_ps_lmsw_jkl_24h(&coins_15m[3].1).0,
            coin_ps_lmsw_jkl_24h(&coins_15m[3].1).1,
            coin_ps_lmsw_jkl_24h(&coins_15m[3].1).2,
            elpo_map.get("LINK").copied(),
            Some(map_15m["LINK"]),
            side_sel(&s42_map, "LINK", link_sig.side),
            side_sel(&vz_map, "LINK", link_sig.side),
            side_sel(&z4_map, "LINK", link_sig.side),
            side_sel(&sa_map, "LINK", link_sig.side),
            Some(coin_z24_log(&coins_15m[3].1)),
            zz_sel("LINK", link_sig.side),
            ws_sel("LINK", link_sig.side),
            vc_map.get("LINK").map(|&(_, vro, _)| vro),
        );
        drop(b15_ref);

        assert!(
            (eth_sig.target_notional_usd - round2(1_800.0 * 2.5 * 5.0 * 1.20 * eth_w)).abs() < 1e-6
        );
        assert!(!eth_sig.reason.contains("jpa "));
        assert!(
            (link_sig.target_notional_usd - round2(1_800.0 * 2.5 * 5.0 * 1.20 * link_w_damped))
                .abs()
                < 1e-6
        );
        assert!(link_sig.reason.contains("jpa +"));

        let tel = store.build_dashboard_telemetry(
            eval_epoch,
            50_000.0,
            50_000.0,
            &BTreeMap::new(),
            &BTreeMap::new(),
        );
        let link_tel = tel.coins.iter().find(|c| c.coin == "LINK").unwrap();
        let eth_tel = tel.coins.iter().find(|c| c.coin == "ETH").unwrap();
        assert!(link_tel.dlnt_dglrng1h_aprm_exc_70h.unwrap() > 13.0);
        assert!(eth_tel.dlnt_dglrng1h_aprm_exc_70h.unwrap() <= 13.0);
    }

    #[test]
    fn v10_4_1_50k_flash_crash_resting_maker_tp_bbo_shift_and_bbo_stop_trigger_are_exact() {
        let store = HlPerpStore::new();
        let t0 = 1_797_774_306.0;
        store.update_coin_ctx(HlCoinCtx {
            coin: "SOL".into(),
            sz_decimals: 2,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 500_000_000.0,
            open_interest_usd: 150_000_000.0,
            funding_1h: 0.000_012_5,
            oracle_px: 61.025,
            mark_px: 61.025,
            premium_bps: -5.0,
            updated_at_epoch: t0,
        });

        let base_pos = HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: STRATEGY_SLEEVE_C.into(),
            chain: "hyperliquid".into(),
            symbol: "SOL".into(),
            token_address: hl_token_key("SOL"),
            pool_address: hl_pool_key("SOL"),
            side: Some("SHORT".into()),
            size_coins: Some(166.57),
            sz_decimals: Some(2),
            oracle_px_usd: Some(61.025),
            last_funding_hour: Some((t0 as i64) / 3_600),
            cum_funding_pnl_usd: Some(0.0),
            resting_tp_px_usd: Some(59.9984),
            entry_px_usd: 61.025,
            current_px_usd: 61.025,
            peak_px_usd: 61.025,
            initial_cost_usd: 4_065.97,
            remaining_cost_usd: 4_065.97,
            current_value_usd: 4_065.97,
            fees_paid_usd: 4.57,
            realized_pnl_usd: Some(-4.57),
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: 59.9984,
            stop_loss_px_usd: 61.6164,
            max_hold_seconds: 28_800.0,
            opened_at_epoch: t0,
            opened_at: "2026-12-20T13:45:06Z".into(),
            ..Default::default()
        };

        // 1. Flash crash to `$59.63` where visible 20-level ask depth is momentarily `< 166.57 SOL` (`90 SOL`):
        //    Resting Maker-TP at `$59.9984` MUST still execute at `1.5 bps` Maker fee instead of aborting on `None`!
        store.update_book(HlBookSnapshot {
            coin: "SOL".into(),
            bids: vec![(59.620, 45.0), (59.600, 45.0)],
            asks: vec![(59.630, 45.0), (59.650, 45.0)],
            updated_at_epoch: t0 + 905.0,
            mid_px: 59.625,
            spread_bps: 1.677,
            half_spread_px: 0.005,
            top5_depth_usd: 10_732.0,
            obi_5: 0.0,
        });
        let mut pos_tp = base_pos.clone();
        let d_tp = store
            .evaluate_open_position(&mut pos_tp, t0 + 905.1)
            .expect("resting Maker-TP must not fail closed on thin Taker L20 depth");
        assert!(d_tp.should_exit);
        assert_eq!(d_tp.reason, "Maker limit take-profit");
        assert!((d_tp.fee_bps - HL_MAKER_FEE_BPS).abs() < 1e-9);
        assert!((d_tp.exit_px_usd - 59.9984).abs() < 1e-9);
        assert!(d_tp.net_pnl_usd > 165.0);

        // 2. `update_bbo` flash drop (`-141 bps`: `$61.295 -> $60.429`) shifts uncrossed retreating
        //    deeper ask levels proportionally instead of leaving stale `$61.30+` asks glued into L2..L5,
        //    AND a ratcheted profit stop at `$60.7924` does NOT false-trigger while `best_ask = $60.429`!
        store.update_book(HlBookSnapshot {
            coin: "SOL".into(),
            bids: vec![(61.285, 30.0), (61.275, 60.0), (61.260, 120.0)],
            asks: vec![(61.295, 30.0), (61.305, 60.0), (61.320, 120.0)],
            updated_at_epoch: t0 + 913.0,
            mid_px: 61.290,
            spread_bps: 1.631,
            half_spread_px: 0.005,
            top5_depth_usd: 25_740.0,
            obi_5: 0.0,
        });
        assert!(store.update_bbo(HlBboQuote {
            coin: "SOL".into(),
            bid_px: 60.372,
            bid_sz: 28.0,
            ask_px: 60.429,
            ask_sz: 30.0,
            updated_at_epoch: t0 + 914.0,
        }));
        let spliced = store.books.read().unwrap().get("SOL").cloned().unwrap();
        assert!(
            spliced.asks[1].0 < 60.50,
            "expected flash-dropped deeper asks shifted near $60.44, got {}",
            spliced.asks[1].0
        );

        let mut pos_ratcheted = base_pos.clone();
        pos_ratcheted.target_wave_tp_px_usd = 59.000;
        pos_ratcheted.resting_tp_px_usd = Some(59.000);
        pos_ratcheted.peak_gain_pct = 1.58;
        pos_ratcheted.stop_loss_px_usd = 60.7924;
        let d_hold = store
            .evaluate_open_position(&mut pos_ratcheted, t0 + 914.5)
            .expect("ratcheted position holds cleanly at $60.40");
        assert!(
            !d_hold.should_exit,
            "stop at $60.7924 must never false-trigger when best_ask is $60.429"
        );
        assert!(pos_ratcheted.unrealized_pnl_usd > 90.0);

        // 3. When `best_ask` genuinely crosses `stop_loss_px_usd` (`$60.800 >= $60.7924`) even on a
        //    thin `< 166.57 SOL` visible book (`80 SOL`), stop triggers and executes fail-safe via tail walk!
        store.update_book(HlBookSnapshot {
            coin: "SOL".into(),
            bids: vec![(60.780, 40.0), (60.770, 40.0)],
            asks: vec![(60.800, 40.0), (60.820, 40.0)],
            updated_at_epoch: t0 + 920.0,
            mid_px: 60.790,
            spread_bps: 3.290,
            half_spread_px: 0.010,
            top5_depth_usd: 9_727.0,
            obi_5: 0.0,
        });
        let d_sl = store
            .evaluate_open_position(&mut pos_ratcheted, t0 + 920.1)
            .expect("breached stop must execute fail-safe even on <qty visible depth");
        assert!(d_sl.should_exit);
        assert_eq!(d_sl.reason, "Price-ratchet stop");
        assert!((d_sl.exit_px_usd - (40.0 * 60.800 + 126.57 * 60.820) / 166.57).abs() < 1e-9);
    }

    #[test]
    fn v10_4_2_s_v1042_add_cs18_12dec_fixture_6_invariances_and_ramp_damping() {
        // 1. Exact ramp-damping reference vectors at `(cut = 67.81, W = 22.80, kd = -0.54, kup = 0.00)`:
        //    `(1.3550, 67.81) -> 1.3550`, `(1.3550, 79.21) -> 0.9892`, `(0.6848, 95.00) -> 0.3150`.
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_v1042_weight(
                -0.20,
                -0.15,
                Some(-0.08),
                Some(800.0),
                Some(5.0),
                Some(67.81),
            ) - 1.3550)
                .abs()
                < 1e-9
        );
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_v1042_weight(
                -0.20,
                -0.15,
                Some(-0.08),
                Some(800.0),
                Some(5.0),
                Some(79.21),
            ) - 0.9892)
                .abs()
                < 1e-9
        );
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_v1042_weight(
                0.20,
                -0.15,
                Some(0.10),
                Some(800.0),
                Some(5.0),
                Some(95.00),
            ) - 0.3150)
                .abs()
                < 1e-9
        );
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_v1042_weight(
                0.20,
                0.15,
                Some(0.10),
                Some(1100.0),
                Some(20.0),
                Some(150.0),
            ) - 0.2500)
                .abs()
                < 1e-9
        );

        // 2. Synthetic 6-coin `:00Z` 6-invariance test (`5m == 15m == 1h`, `open`-freeness,
        //    `0.25x` price, `100*N`, `100*F`, `(P -> 1/P, prem -> -prem, Long <-> Short)`):
        let tc: i64 = 1_760_486_400 + 8 * 86_400 + 11 * 3_600;
        let universe = ["BTC", "ETH", "SOL", "LINK", "NEAR", "AVAX"];
        let mut fh_base: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
        let mut fh_neg: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
        let mut fh_100f: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
        let mut b15_map: Vec<(&str, Vec<HlCandleBar>)> = Vec::new();
        let mut b1h_map: Vec<(&str, Vec<HlCandleBar>)> = Vec::new();
        let mut b5_map: Vec<(&str, Vec<HlCandleBar>)> = Vec::new();
        let mut b15_opn: Vec<(&str, Vec<HlCandleBar>)> = Vec::new();
        let mut b15_025: Vec<(&str, Vec<HlCandleBar>)> = Vec::new();
        let mut b15_100n: Vec<(&str, Vec<HlCandleBar>)> = Vec::new();
        let mut b15_inv: Vec<(&str, Vec<HlCandleBar>)> = Vec::new();

        for (ui, &coin) in universe.iter().enumerate() {
            let mut r_fh = Vec::new();
            let mut r_fhn = Vec::new();
            let mut r_fh100 = Vec::new();
            for h in 0..76_i64 {
                let ts = tc - (75 - h) * 3_600;
                let pr = if ts == tc {
                    99_999.0 // causal sentinel at `tc` must be excluded by `t_cut = tc - 1`
                } else {
                    (((ui as i64 * 7 + h * 11) % 19) - 9) as f64 * 0.65 + 0.25
                };
                r_fh.push((ts, pr));
                r_fhn.push((ts, -pr));
                r_fh100.push((ts, pr * 100.0));
            }
            fh_base.insert(coin.to_string(), r_fh);
            fh_neg.insert(coin.to_string(), r_fhn);
            fh_100f.insert(coin.to_string(), r_fh100);

            let mut v15 = Vec::new();
            let mut v1h = Vec::new();
            let mut v5 = Vec::new();
            let mut vopn = Vec::new();
            let mut v025 = Vec::new();
            let mut v100n = Vec::new();
            let mut vinv = Vec::new();

            let mut p_cur = 100.0 + (ui as f64) * 35.0;
            for h in 0..72_i64 {
                let h_open = tc - (72 - h) * 3_600;
                let step_ret = (((ui as i64 * 13 + h * 17) % 23) - 11) as f64 * 0.0022;
                let c_end = p_cur * (1.0 + step_ret);
                let up_w = 1.0 + (((ui as i64 * 5 + h * 3) % 11) as f64) * 0.0031;
                let dn_w = 1.0 - (((ui as i64 * 9 + h * 7) % 11) as f64) * 0.0019;
                let h_px = p_cur.max(c_end) * up_w;
                let l_px = p_cur.min(c_end) * dn_w;
                let n_tot: u64 = 120 + ((ui as u64 * 37 + h as u64 * 53) % 900) * 12;
                p_cur = c_end;

                v1h.push(HlCandleBar {
                    open_sec: h_open,
                    open: c_end * 0.997,
                    high: h_px,
                    low: l_px,
                    close: c_end,
                    volume_usd: 1_000_000.0,
                    num_trades: n_tot,
                });
                for q in 0..4_i64 {
                    let q_open = h_open + q * 900;
                    let q_close = if q == 3 { c_end } else { 0.5 * (h_px + l_px) };
                    let q_hi = if q == 1 { h_px } else { q_close * 1.0005 };
                    let q_lo = if q == 2 { l_px } else { q_close * 0.9995 };
                    let q_n = if q == 3 {
                        n_tot - 3 * (n_tot / 4)
                    } else {
                        n_tot / 4
                    };
                    let b = HlCandleBar {
                        open_sec: q_open,
                        open: q_close,
                        high: q_hi.min(h_px),
                        low: q_lo.max(l_px),
                        close: q_close,
                        volume_usd: 250_000.0,
                        num_trades: q_n,
                    };
                    v15.push(b);
                    vopn.push(HlCandleBar {
                        open: b.open * 3.71,
                        ..b
                    });
                    v025.push(HlCandleBar {
                        open: b.open * 0.25,
                        high: b.high * 0.25,
                        low: b.low * 0.25,
                        close: b.close * 0.25,
                        volume_usd: b.volume_usd * 0.25,
                        ..b
                    });
                    v100n.push(HlCandleBar {
                        num_trades: b.num_trades * 100,
                        ..b
                    });
                    vinv.push(HlCandleBar {
                        open: 1.0 / b.open,
                        high: 1.0 / b.low,
                        low: 1.0 / b.high,
                        close: 1.0 / b.close,
                        ..b
                    });
                    for s in 0..3_i64 {
                        let s_open = q_open + s * 300;
                        let s_close = if s == 2 {
                            b.close
                        } else {
                            0.5 * (b.high + b.low)
                        };
                        let s_hi = if s == 0 { b.high } else { s_close };
                        let s_lo = if s == 1 { b.low } else { s_close };
                        let s_n = if s == 2 {
                            b.num_trades - 2 * (b.num_trades / 3)
                        } else {
                            b.num_trades / 3
                        };
                        v5.push(HlCandleBar {
                            open_sec: s_open,
                            open: s_close,
                            high: s_hi,
                            low: s_lo,
                            close: s_close,
                            volume_usd: 80_000.0,
                            num_trades: s_n,
                        });
                    }
                }
            }
            b15_map.push((coin, v15));
            b1h_map.push((coin, v1h));
            b5_map.push((coin, v5));
            b15_opn.push((coin, vopn));
            b15_025.push((coin, v025));
            b15_100n.push((coin, v100n));
            b15_inv.push((coin, vinv));
        }

        let m15 = compute_v1042_s_add_map(
            b15_map.iter().map(|(c, v)| (*c, v.as_slice())),
            &fh_base,
            tc,
            72,
            6,
            7_200,
        );
        let m1h = compute_v1042_s_add_map(
            b1h_map.iter().map(|(c, v)| (*c, v.as_slice())),
            &fh_base,
            tc,
            72,
            6,
            7_200,
        );
        let m5 = compute_v1042_s_add_map(
            b5_map.iter().map(|(c, v)| (*c, v.as_slice())),
            &fh_base,
            tc,
            72,
            6,
            7_200,
        );
        let mopn = compute_v1042_s_add_map(
            b15_opn.iter().map(|(c, v)| (*c, v.as_slice())),
            &fh_base,
            tc,
            72,
            6,
            7_200,
        );
        let m025 = compute_v1042_s_add_map(
            b15_025.iter().map(|(c, v)| (*c, v.as_slice())),
            &fh_base,
            tc,
            72,
            6,
            7_200,
        );
        let m100n = compute_v1042_s_add_map(
            b15_100n.iter().map(|(c, v)| (*c, v.as_slice())),
            &fh_base,
            tc,
            72,
            6,
            7_200,
        );
        let m100f = compute_v1042_s_add_map(
            b15_map.iter().map(|(c, v)| (*c, v.as_slice())),
            &fh_100f,
            tc,
            72,
            6,
            7_200,
        );
        let minv = compute_v1042_s_add_map(
            b15_inv.iter().map(|(c, v)| (*c, v.as_slice())),
            &fh_neg,
            tc,
            72,
            6,
            7_200,
        );
        assert_eq!(m15.len(), 6);
        for &coin in &universe {
            let (p0, m0) = m15[coin];
            assert!((p0 - m1h[coin].0).abs() < 1e-11 && (m0 - m1h[coin].1).abs() < 1e-11);
            assert!((p0 - m5[coin].0).abs() < 1e-11 && (m0 - m5[coin].1).abs() < 1e-11);
            assert!((p0 - mopn[coin].0).abs() < 1e-12 && (m0 - mopn[coin].1).abs() < 1e-12);
            assert!((p0 - m025[coin].0).abs() < 1e-11 && (m0 - m025[coin].1).abs() < 1e-11);
            assert!((p0 - m100n[coin].0).abs() < 1e-11 && (m0 - m100n[coin].1).abs() < 1e-11);
            assert!((p0 - m100f[coin].0).abs() < 1e-11 && (m0 - m100f[coin].1).abs() < 1e-11);
            assert!((p0 - minv[coin].1).abs() < 1e-11 && (m0 - minv[coin].0).abs() < 1e-11);
        }

        // 3. Full 18-coin CS18 12-decimal `tc_ref = 1797656400` parity check (< 1e-10) when fixture is present:
        let fixture_path = archive_fixture("v1042_tc_ref_fixture.json");
        if fixture_path.exists() {
            let raw = std::fs::read_to_string(fixture_path).expect("read v1042 fixture");
            let doc: Value = serde_json::from_str(&raw).expect("parse v1042 fixture");
            let tc_ref = doc["tc"].as_i64().unwrap();
            assert_eq!(tc_ref, 1_797_656_400);
            let mut cs_bars: Vec<(String, Vec<HlCandleBar>)> = Vec::new();
            let mut cs_fh: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            for &coin in HL_PERP_UNIVERSE {
                let rows = doc["coins"][coin].as_array().unwrap();
                let bars: Vec<HlCandleBar> = rows
                    .iter()
                    .map(|r| HlCandleBar {
                        open_sec: r[0].as_i64().unwrap(),
                        open: r[1].as_f64().unwrap(),
                        high: r[2].as_f64().unwrap(),
                        low: r[3].as_f64().unwrap(),
                        close: r[4].as_f64().unwrap(),
                        volume_usd: r[5].as_f64().unwrap(),
                        num_trades: r[6].as_u64().unwrap(),
                    })
                    .collect();
                cs_bars.push((coin.to_string(), bars));
                let frows = doc["fh"][coin].as_array().unwrap();
                let fvec: Vec<(i64, f64)> = frows
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                cs_fh.insert(coin.to_string(), fvec);
            }
            let got = compute_v1042_s_add_map(
                cs_bars.iter().map(|(c, v)| (c.as_str(), v.as_slice())),
                &cs_fh,
                tc_ref,
                72,
                6,
                7_200,
            );
            let expected: &[(&str, f64, f64)] = &[
                ("BTC", 0.0, 0.0),
                ("ETH", 12.335103479302, 5.359976834857),
                ("SOL", 2.493564376837, 2.262736499103),
                ("HYPE", 6.913572750846, 1.492278891644),
                ("XRP", 12.048693715559, 11.797674046105),
                ("DOGE", 2.681456435967, 0.913992723500),
                ("SUI", 0.0, 0.0),
                ("NEAR", 0.0, 0.0),
                ("AVAX", 0.493550429397, 0.000511715431),
                ("LINK", 0.0, 0.000465522675),
                ("ADA", 14.423887586079, 13.403349137051),
                ("AAVE", 7.566048819528, 1.263428081713),
                ("ENA", 51.301822951748, 47.781565870259),
                ("ARB", 180.301759769775, 178.467333371059),
                ("BNB", 0.644207720713, 0.169524638253),
                ("ZEC", 8.940699604108, 4.047401857113),
                ("PUMP", 1.925924874036, 0.567843517272),
                ("kPEPE", 4.132744628457, 7.369124094473),
            ];
            for &(coin, exp_p, exp_m) in expected {
                let (gp, gm) = got[coin];
                assert!(
                    (gp - exp_p).abs() < 1e-10 && (gm - exp_m).abs() < 1e-10,
                    "CS18 12-dec mismatch for {coin}: got ({gp:.12}, {gm:.12}) vs exp ({exp_p:.12}, {exp_m:.12})"
                );
            }
        }
    }

    #[test]
    fn funding_history_json_parses_string_and_numeric_premiums_and_sparse_ring_self_heals() {
        let raw = br#"[
            {"coin":"SOL","fundingRate":"0.0000125","premium":"-0.00025","time":1797652800000},
            {"coin":"SOL","fundingRate":0.0000100,"premium":0.00040,"time":1797649200000}
        ]"#;
        let parsed = parse_hl_premium_history_json(raw).expect("valid fundingHistory JSON");
        assert_eq!(parsed.len(), 2);
        assert_eq!(parsed[0].0, 1_797_649_200);
        assert!((parsed[0].1 - 4.0).abs() < 1e-12);
        assert_eq!(parsed[1].0, 1_797_652_800);
        assert!((parsed[1].1 - (-2.5)).abs() < 1e-12);

        let store = HlPerpStore::new();
        assert_eq!(store.settled_funding_ready_coin_count(71), 0);
        // Simulate 1 live `update_coin_ctx` tick arriving before 76h funding backfill self-heals:
        let now_sec = 1_797_656_500_i64;
        store.update_coin_ctx(HlCoinCtx {
            coin: "BTC".into(),
            sz_decimals: 5,
            max_leverage: 40,
            mark_px: 85_000.0,
            oracle_px: 85_000.0,
            funding_1h: 0.00001,
            open_interest_usd: 500_000_000.0,
            day_ntl_vlm: 2_000_000_000.0,
            premium_bps: 3.0,
            is_delisted: false,
            updated_at_epoch: now_sec as f64,
        });
        assert_eq!(store.premium_zscore("BTC", 3.0), 0.0);
        let hist: Vec<(i64, f64)> = (0..72)
            .map(|k| {
                (
                    1_797_656_400 - (71 - k) * 3_600,
                    if k % 2 == 0 { -1.0 } else { 1.0 },
                )
            })
            .collect();
        store.upsert_settled_funding_history("BTC", &hist);
        assert_eq!(store.settled_funding_ready_coin_count(71), 1);
        store.seed_premium_history("BTC", &hist);
        let z = store.premium_zscore("BTC", 3.0);
        assert!(
            z > 2.5,
            "expected active 72h z-score when seed_premium_history follows update_coin_ctx, got {z}"
        );
    }

    #[test]
    fn v10_5_0_v_whip_z12_notch_and_45m_failed_orb_sl_tightening_12dec_parity() {
        // 1. Exact `[45.0, 55.5)` Monotonic-Trend Notch & `kup == 0.00` weight transitions:
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_v1050_weight(
                -0.20,
                -0.15,
                Some(-0.18),
                Some(420.0),
                Some(4.0),
                None,
                Some(25.0),
            ) - 1.3550)
                .abs()
                < 1e-12
        );
        // Clean low-toxicity (`sv < 15.0`, `vz == 0.0`) -> untouched `1.3550`
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_v1050_weight(
                -0.20,
                -0.15,
                Some(-0.18),
                Some(420.0),
                Some(4.0),
                Some(12.335103479302),
                Some(0.0),
            ) - 1.3550)
                .abs()
                < 1e-12
        );
        // Lower cushion band (`15.0 <= sv < 45.0`, `vz == 0.0`) -> `1.3548`
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_v1050_weight(
                -0.20,
                -0.15,
                Some(-0.18),
                Some(420.0),
                Some(4.0),
                Some(29.70),
                Some(0.0),
            ) - 1.3548)
                .abs()
                < 1e-12
        );
        // Monotonic-trend `[45.0, 55.5)` Notch (`ENA -1` golden: `sv = 47.781565870259, vz = 0.0`) -> untouched `1.3550`
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_v1050_weight(
                -0.20,
                -0.15,
                Some(-0.18),
                Some(420.0),
                Some(4.0),
                Some(47.781565870259),
                Some(0.0),
            ) - 1.3550)
                .abs()
                < 1e-12
        );
        // V-whipsaw override inside `[45.0, 55.5)` (`ENA +1` golden: `sv = 51.301822951748, vz = 21.135473421559 > 0.5`) -> `1.3548`
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_v1050_weight(
                -0.20,
                -0.15,
                Some(-0.18),
                Some(420.0),
                Some(4.0),
                Some(51.301822951748),
                Some(21.135473421559),
            ) - 1.3548)
                .abs()
                < 1e-12
        );
        // Upper band (`sv >= 55.5`, `vz == 0.0`) -> `1.3548`, and `0.2500` floor never breached
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_v1050_weight(
                -0.20,
                -0.15,
                Some(-0.18),
                Some(420.0),
                Some(4.0),
                Some(55.50),
                Some(0.0),
            ) - 1.3548)
                .abs()
                < 1e-12
        );
        assert!(
            (sleeve_b_ps_lmsw_jkl_elpo_jpa_v1050_weight(
                0.20,
                0.15,
                Some(0.18),
                Some(1_200.0),
                Some(18.0),
                Some(95.0),
                Some(30.0),
            ) - 0.2500)
                .abs()
                < 1e-12
        );

        // 2. All 6 invariances on `compute_v1050_v_whip_z12_map` (`:00Z 5m==15m==1h`, `open`-free, `0.25x`, `100x`, `1/P`):
        let tc = 1_770_000_000_i64; // exact `:00Z`
        let mut b1h_v = Vec::new();
        let mut b15_v = Vec::new();
        let mut b5_v = Vec::new();
        let mut b15_opn = Vec::new();
        let mut b15_025 = Vec::new();
        let mut b15_100 = Vec::new();
        let mut b15_inv = Vec::new();
        let mut b15_mono = Vec::new();

        // Build 26 exact 1h blocks `[tc - 26*3600 .. tc)`:
        // - `VWHIP` coin drops `-6%` from `-24h` (`ca[24]`) to `-12h` (`ca[12]`), then snaps `+7%` to `0h` (`ca[0]`) -> `vz_long > 0, vz_short == 0`
        // - `MONO` coin climbs monotonically every hour -> `vz_long == 0.0, vz_short == 0.0`
        let px_at_hr = |hr_from_start: usize| -> f64 {
            // `hr_from_start = 1` is `ca[24]`, `13` is `ca[12]`, `25` is `ca[0]`
            if hr_from_start <= 13 {
                100.0 * (1.0 - 0.005 * (hr_from_start as f64))
            } else {
                100.0 * (1.0 - 0.005 * 13.0) * (1.0 + 0.006 * ((hr_from_start - 13) as f64))
            }
        };
        for h_idx in 0..26_usize {
            let t_hr = tc - ((26 - h_idx) as i64) * 3_600;
            let p0 = px_at_hr(h_idx);
            let p1 = px_at_hr(h_idx + 1);
            let hi = p0.max(p1) * 1.003;
            let lo = p0.min(p1) * 0.997;
            b1h_v.push(HlCandleBar {
                open_sec: t_hr,
                open: p0,
                high: hi,
                low: lo,
                close: p1,
                volume_usd: 250_000.0,
                num_trades: 400,
            });
            for q in 0..4_i64 {
                let f0 = (q as f64) / 4.0;
                let f1 = ((q + 1) as f64) / 4.0;
                let qo = p0 + (p1 - p0) * f0;
                let qc = if q == 3 { p1 } else { p0 + (p1 - p0) * f1 };
                let qh = if q == 1 { hi } else { qo.max(qc) * 1.0005 };
                let ql = if q == 2 { lo } else { qo.min(qc) * 0.9995 };
                let bar = HlCandleBar {
                    open_sec: t_hr + q * 900,
                    open: qo,
                    high: qh,
                    low: ql,
                    close: qc,
                    volume_usd: 62_500.0,
                    num_trades: 100,
                };
                b15_v.push(bar);
                b15_opn.push(HlCandleBar {
                    open: qo * 1.37,
                    ..bar
                });
                b15_025.push(HlCandleBar {
                    open: qo * 0.25,
                    high: qh * 0.25,
                    low: ql * 0.25,
                    close: qc * 0.25,
                    ..bar
                });
                b15_100.push(HlCandleBar {
                    volume_usd: bar.volume_usd * 100.0,
                    num_trades: bar.num_trades * 100,
                    ..bar
                });
                b15_inv.push(HlCandleBar {
                    open: 1.0 / qo,
                    high: 1.0 / ql,
                    low: 1.0 / qh,
                    close: 1.0 / qc,
                    ..bar
                });
                let mp = 100.0 * (1.0 + 0.001 * ((h_idx * 4 + (q as usize)) as f64));
                b15_mono.push(HlCandleBar {
                    open_sec: t_hr + q * 900,
                    open: mp * 0.9995,
                    high: mp * 1.001,
                    low: mp * 0.999,
                    close: mp,
                    volume_usd: 50_000.0,
                    num_trades: 80,
                });
            }
            for s in 0..12_i64 {
                let f0 = (s as f64) / 12.0;
                let f1 = ((s + 1) as f64) / 12.0;
                let so = p0 + (p1 - p0) * f0;
                let sc = if s == 11 { p1 } else { p0 + (p1 - p0) * f1 };
                let sh = if s == 4 { hi } else { so.max(sc) * 1.0002 };
                let sl = if s == 8 { lo } else { so.min(sc) * 0.9998 };
                b5_v.push(HlCandleBar {
                    open_sec: t_hr + s * 300,
                    open: so,
                    high: sh,
                    low: sl,
                    close: sc,
                    volume_usd: 20_833.33,
                    num_trades: 33,
                });
            }
        }
        let m15 = compute_v1050_v_whip_z12_map(
            [("ENA", b15_v.as_slice()), ("ETH", b15_mono.as_slice())],
            tc,
        );
        let m1h = compute_v1050_v_whip_z12_map([("ENA", b1h_v.as_slice())], tc);
        let m5 = compute_v1050_v_whip_z12_map([("ENA", b5_v.as_slice())], tc);
        let mopn = compute_v1050_v_whip_z12_map([("ENA", b15_opn.as_slice())], tc);
        let m025 = compute_v1050_v_whip_z12_map([("ENA", b15_025.as_slice())], tc);
        let m100 = compute_v1050_v_whip_z12_map([("ENA", b15_100.as_slice())], tc);
        let minv = compute_v1050_v_whip_z12_map([("ENA", b15_inv.as_slice())], tc);

        let (vp, vm) = m15["ENA"];
        assert!(
            vp > 15.0 && vm == 0.0,
            "expected V-reversal long hazard > 15, got ({vp}, {vm})"
        );
        assert_eq!(
            m15["ETH"],
            (0.0, 0.0),
            "monotonic 24h trend must have V_WHIP_Z12 === 0.0"
        );
        assert!((vp - m1h["ENA"].0).abs() < 1e-12 && (vm - m1h["ENA"].1).abs() < 1e-12);
        assert!((vp - m5["ENA"].0).abs() < 1e-12 && (vm - m5["ENA"].1).abs() < 1e-12);
        assert_eq!((vp, vm), mopn["ENA"]);
        assert!((vp - m025["ENA"].0).abs() < 1e-12 && (vm - m025["ENA"].1).abs() < 1e-12);
        assert_eq!((vp, vm), m100["ENA"]);
        assert!((vp - minv["ENA"].1).abs() < 1e-11 && (vm - minv["ENA"].0).abs() < 1e-11);

        // 3. Full 18-coin CS18 12-decimal `tc_ref = 1797656400` cross-engine golden parity when fixture is present:
        let fixture_path = archive_fixture("v1042_tc_ref_fixture.json");
        if fixture_path.exists() {
            let raw = std::fs::read_to_string(fixture_path).expect("read v1042 fixture");
            let doc: Value = serde_json::from_str(&raw).expect("parse v1042 fixture");
            let tc_ref = doc["tc"].as_i64().unwrap();
            let mut cs_bars: Vec<(String, Vec<HlCandleBar>)> = Vec::new();
            for &coin in HL_PERP_UNIVERSE {
                let rows = doc["coins"][coin].as_array().unwrap();
                let bars: Vec<HlCandleBar> = rows
                    .iter()
                    .map(|r| HlCandleBar {
                        open_sec: r[0].as_i64().unwrap(),
                        open: r[1].as_f64().unwrap(),
                        high: r[2].as_f64().unwrap(),
                        low: r[3].as_f64().unwrap(),
                        close: r[4].as_f64().unwrap(),
                        volume_usd: r[5].as_f64().unwrap(),
                        num_trades: r[6].as_u64().unwrap(),
                    })
                    .collect();
                cs_bars.push((coin.to_string(), bars));
            }
            let got_vz = compute_v1050_v_whip_z12_map(
                cs_bars.iter().map(|(c, v)| (c.as_str(), v.as_slice())),
                tc_ref,
            );
            assert!(
                (got_vz["ENA"].0 - 21.135473421559).abs() < 1e-10 && got_vz["ENA"].1.abs() < 1e-12,
                "ENA 12-dec V_WHIP_Z12 mismatch: {:?}",
                got_vz["ENA"]
            );
            let wc_ena_p = 51.301822951748 + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF * got_vz["ENA"].0;
            assert!((wc_ena_p - 65.039880675761).abs() < 1e-10);
            for coin in ["BTC", "ETH", "SOL", "NEAR", "ZEC", "LINK", "HYPE"] {
                assert!(
                    got_vz[coin].0.abs() < 1e-12 && got_vz[coin].1.abs() < 1e-12,
                    "expected zero V_WHIP_Z12 on {coin}, got {:?}",
                    got_vz[coin]
                );
            }
        }

        // 4. Exact 45m (`3 x 15m` closed bars) Failed-ORB `sl_base` (`0.06*ATR`) + `dbuf = 0.14*ATR` `sl_tgt` (`1.27*ATR`, `0.65*ATR` floor) lifecycle:
        let store = HlPerpStore::new();
        let day0 = 1_760_054_400_i64; // 00:00:00 UTC
        let start_15m = day0 - 8 * 86_400;
        let entry_bar_close = day0 + 40 * 900; // 10:00:00 UTC entry
        let bar45_open = entry_bar_close + 2 * 900; // 10:30..10:45 UTC (3rd closed bar after entry -> `tc_15m = 10:45:00`)
        let mut bars = Vec::new();
        let mut t = start_15m;
        while t <= bar45_open {
            // Prior days move ~0.50% by 10:45Z so `upper ~ 101.00`, while `00Z` VWAP stays lower (`~100.20`),
            // giving `inner_band = min(u, vwap) < cck < outer_upper = max(u, vwap)`!
            let day_start = (t.div_euclid(86_400)) * 86_400;
            let tod_idx = ((t - day_start) / 900) as f64;
            let base = if day_start < day0 {
                100.0 * (1.0 + 0.00012 * tod_idx)
            } else if t < bar45_open {
                100.20
            } else {
                100.55 // stalled below `outer_upper` (~101.05) and below `ou_cur * (1 - 0.14 * atr)`, above `vwap` (~100.21)
            };
            bars.push(HlCandleBar {
                open_sec: t,
                open: base,
                high: base * 1.005,
                low: base * 0.995,
                close: base,
                volume_usd: 200_000.0,
                num_trades: 250,
            });
            t += 900;
        }
        store.upsert_candles("ENA", true, &bars);
        store.update_coin_ctx(HlCoinCtx {
            coin: "ENA".into(),
            sz_decimals: 0,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 80_000_000.0,
            open_interest_usd: 25_000_000.0,
            funding_1h: 0.000_005,
            oracle_px: 100.55,
            mark_px: 100.55,
            premium_bps: 1.0,
            updated_at_epoch: (entry_bar_close + 2_705) as f64,
        });
        let (u45, _l45, vw45, atr45) =
            compute_zarattini_bands(&bars, bar45_open).expect("zarattini bands at +45m");
        let ou45 = u45.max(vw45);
        let inner45 = u45.min(vw45);
        assert!(
            100.55 > inner45 && 100.55 < ou45 * (1.0 - HL_SLEEVE_B_V1050_FAILED_ORB_DBUF_ATR * atr45),
            "fixture must sit strictly inside inner-to-dbuf Failed-ORB zone: inner={inner45}, c=100.55, ou={ou45}, atr={atr45}"
        );

        let init_sld = (2.2 * atr45).clamp(0.0090, 0.0450);
        let entry_px = 101.10;
        let init_sl = entry_px * (1.0 - init_sld);
        let mk_pos = |wc: Option<f64>, is_roll: bool| HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: STRATEGY_SLEEVE_B.into(),
            chain: "hyperliquid".into(),
            symbol: "ENA".into(),
            token_address: hl_token_key("ENA"),
            pool_address: hl_pool_key("ENA"),
            side: Some("LONG".into()),
            size_coins: Some(200.0),
            sz_decimals: Some(0),
            oracle_px_usd: Some(100.55),
            entry_px_usd: entry_px,
            current_px_usd: 100.55,
            peak_px_usd: entry_px,
            initial_cost_usd: 8_088.0,
            remaining_cost_usd: 8_088.0,
            current_value_usd: 8_088.0,
            fees_paid_usd: 9.10,
            realized_pnl_usd: Some(-9.10),
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: entry_px * 1.065,
            resting_tp_px_usd: Some(entry_px * 1.065),
            stop_loss_px_usd: init_sl,
            initial_sl_dist_pct: Some(init_sld),
            sleeve_b_whip_comb: wc,
            sleeve_b_is_rollover: Some(is_roll),
            max_hold_seconds: 86_400.0,
            opened_at_epoch: (entry_bar_close + 2) as f64, // realistic +2s post-bar-close live fill!
            ..Default::default()
        };

        // (a) At +30m (`entry_bar_close + 1,805s`), Failed-ORB is NOT yet armed:
        let mut pos_early = mk_pos(Some(65.04), false);
        store.update_book(sample_book("ENA", 100.55, (entry_bar_close + 1_805) as f64));
        let d_early = store
            .evaluate_open_position(&mut pos_early, (entry_bar_close + 1_805) as f64)
            .unwrap();
        assert!(!d_early.should_exit);
        assert!((pos_early.stop_loss_px_usd - init_sl).abs() < 1e-12);

        // (b) At +45m (`entry_bar_close + 2,705s`) with low `wc = 32.0 < 56.5`, ONLY `0.070*ATR` (`V10.6.0` Stage-0) `sl_base` applies:
        let mut pos_low_wc = mk_pos(Some(32.0), false);
        store.update_book(sample_book("ENA", 100.55, (entry_bar_close + 2_705) as f64));
        let d_low = store
            .evaluate_open_position(&mut pos_low_wc, (entry_bar_close + 2_705) as f64)
            .unwrap();
        let exp_sl_base = entry_px
            * (1.0 - (init_sld - HL_SLEEVE_B_V1060_STAGE0_BASE_TRIM_ATR * atr45).max(0.0080));
        assert!(!d_low.should_exit);
        assert!((pos_low_wc.stop_loss_px_usd - exp_sl_base).abs() < 1e-9);

        // (c) At +45m with high `wc = 65.04 >= 56.5` (`ENA +1`), `sl_tgt` (`1.27*ATR`, `0.65*ATR` floor) tightens stop significantly:
        let mut pos_whip = mk_pos(Some(65.04), false);
        let d_whip = store
            .evaluate_open_position(&mut pos_whip, (entry_bar_close + 2_705) as f64)
            .unwrap();
        let exp_sl_tgt =
            exp_sl_base.max((100.55 * (1.0 - 1.27 * atr45)).min(entry_px * (1.0 - 0.65 * atr45)));
        assert!(!d_whip.should_exit);
        assert!(exp_sl_tgt > exp_sl_base + 0.15);
        assert!((pos_whip.stop_loss_px_usd - exp_sl_tgt).abs() < 1e-9);

        // (d) Sharp-rollover (`0.30x`) trades remain exempt from `!ro` `V10.5.0`/`V10.6.0` aggressive
        //     `sl_tgt` & `0.070*ATR` trims, receiving the bounded `V10.12.0` `L1` (`0.0150*ATR`, `adv_ro > 0.125`)
        //     Stage-0 trim (and zero trim when `adv_ro <= 0.125`):
        let mut pos_roll = mk_pos(Some(65.04), true);
        let _ = store
            .evaluate_open_position(&mut pos_roll, (entry_bar_close + 2_705) as f64)
            .unwrap();
        let adv_ro = -(100.55_f64 / entry_px).ln() / atr45;
        let width_ro = (HL_SLEEVE_B_V1012_RO_STAGE0_ADV_RAMP_FRAC
            * HL_SLEEVE_B_V1012_RO_STAGE0_ADV_CUT)
            .max(1e-9);
        let g_ro = ((adv_ro - HL_SLEEVE_B_V1012_RO_STAGE0_ADV_CUT) / width_ro).clamp(0.0, 1.0);
        let exp_sl_ro = entry_px
            * (1.0
                - (init_sld
                    - (HL_SLEEVE_B_V1012_RO_STAGE0_K_ATR * atr45)
                        .min(HL_SLEEVE_B_V1012_RO_STAGE0_MAX_TRIM)
                        * g_ro)
                    .max(HL_SLEEVE_B_V1012_RO_STAGE0_MIN_DIST));
        assert!((pos_roll.stop_loss_px_usd - exp_sl_ro).abs() < 1e-12);
        assert!(pos_roll.stop_loss_px_usd > init_sl && pos_roll.stop_loss_px_usd < exp_sl_base);

        let mut pos_roll_sub = mk_pos(Some(65.04), true);
        pos_roll_sub.entry_px_usd = 100.58; // `adv_ro` < `0.125` -> exact zero trim
        let sub_sl = 100.58 * (1.0 - init_sld);
        pos_roll_sub.stop_loss_px_usd = sub_sl;
        pos_roll_sub.peak_px_usd = 100.58;
        let _ = store
            .evaluate_open_position(&mut pos_roll_sub, (entry_bar_close + 2_705) as f64)
            .unwrap();
        assert!((pos_roll_sub.stop_loss_px_usd - sub_sl).abs() < 1e-12);
    }

    #[test]
    fn v10_6_0_strict_two_tier_notch_c0_dd_collar_stage1_deadzone_and_stage2_ratchet_12dec_parity()
    {
        // 1. Strict pointwise `w_v1060 <= w_v1050 <= w_v1042` (`kup == 0.00`) across dense `(sv72, vz12)` grid
        //    + exact golden transitions (`[45.0, 55.5)` Notch, `[28.0, 41.5)` `-3bp`, `[41.5, 45.0)` `-2bp == w_v1050`!):
        for &ps in &[-0.22, -0.05, 0.08, 0.24] {
            for &c2 in &[-0.18, 0.12] {
                for sv_i in 0..=190_u32 {
                    let sv = (sv_i as f64) * 0.5; // 0.0 .. 95.0 in 0.5 steps
                    for &vz in &[0.0, 0.25, 0.50, 0.51, 5.0, 21.135473421559, 45.0] {
                        let w42 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1042_weight(
                            ps,
                            c2,
                            Some(-0.15),
                            Some(420.0),
                            Some(4.0),
                            Some(sv),
                        );
                        let w50 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1050_weight(
                            ps,
                            c2,
                            Some(-0.15),
                            Some(420.0),
                            Some(4.0),
                            Some(sv),
                            Some(vz),
                        );
                        let w60 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1060_weight(
                            ps,
                            c2,
                            Some(-0.15),
                            Some(420.0),
                            Some(4.0),
                            Some(sv),
                            Some(vz),
                        );
                        assert!(
                            w60 >= 0.25 - 1e-12 && w60 <= w50 + 1e-12 && w50 <= w42 + 1e-12,
                            "strict monotonicity breached at sv={sv}, vz={vz}: w60={w60}, w50={w50}, w42={w42}"
                        );
                    }
                }
            }
        }
        // Golden Q1 (`w42 = 1.3550`) checks:
        let q1_w60 = |sv: Option<f64>, vz: Option<f64>| {
            sleeve_b_ps_lmsw_jkl_elpo_jpa_v1060_weight(
                -0.20,
                -0.15,
                Some(-0.18),
                Some(420.0),
                Some(4.0),
                sv,
                vz,
            )
        };
        assert!((q1_w60(None, Some(25.0)) - 1.3550).abs() < 1e-12);
        // `[0.0, 28.0)` with `vz <= 0.50` -> `-0.0002` (`1.3548`)
        assert!((q1_w60(Some(12.335103479302), Some(0.0)) - 1.3548).abs() < 1e-12);
        assert!((q1_w60(Some(27.99), Some(0.50)) - 1.3548).abs() < 1e-12);
        // `[28.0, 41.5)` with `vz <= 0.50` -> `-0.0003` (`1.3547`)
        assert!((q1_w60(Some(28.00), Some(0.0)) - 1.3547).abs() < 1e-12);
        assert!((q1_w60(Some(41.49), Some(0.0)) - 1.3547).abs() < 1e-12);
        // `[41.5, 45.0)` with `vz <= 0.50` (`ETH +1 sv = 43.49` Rosetta-Stone band!) -> `-0.0002 == w_v1050` (`1.3548`)
        assert!((q1_w60(Some(43.49), Some(0.0)) - 1.3548).abs() < 1e-12);
        // `[45.0, 55.5)` Pure Monotonic-Trend Notch (`vz <= 0.50`) -> untouched `w42` (`1.3550`)
        assert!((q1_w60(Some(47.781565870259), Some(0.0)) - 1.3550).abs() < 1e-12);
        // `vz > 0.50` with `wc72 >= 28.0` inside `[45.0, 55.5)` (`ENA +1` golden) -> `-0.0003` (`1.3547`)
        assert!((q1_w60(Some(51.301822951748), Some(21.135473421559)) - 1.3547).abs() < 1e-12);
        // `vz > 0.50` with `wc72 < 28.0` (`sv = 10.0, vz = 5.0 -> wc = 13.25 < 28.0`) -> `-0.0002` (`1.3548`)
        assert!((q1_w60(Some(10.0), Some(5.0)) - 1.3548).abs() < 1e-12);
        // `sv >= 55.5` -> `-0.0003` (`1.3547` on `55.5` where `w42 = 1.3550`)
        assert!((q1_w60(Some(55.50), Some(0.0)) - 1.3547).abs() < 1e-12);

        // 2. `C^0` Drawdown-Guard Micro-Collar (`[0.9400, 0.9430]`, `W_dd = 0.0030`) continuity:
        let store_dd = HlPerpStore::new();
        store_dd.seed_peak_trading_equity(50_000.0);
        // Below `0.9400` (`$47,000.00` exact lower hinge -> `damp = 0.75`, `dd_active = true`):
        let (sc_lo, dd_lo) = store_dd.compute_sizing_scale(47_000.0, 50_000.0, false);
        assert!(dd_lo && (sc_lo - (2.50 * 4.70 * 0.75)).abs() < 1e-9);
        // Mid-collar `0.9415` (`$47,075.00` -> `u_dd = 0.50`, `damp = 0.875`, `dd_active = true`):
        let (sc_mid, dd_mid) = store_dd.compute_sizing_scale(47_075.0, 50_000.0, false);
        assert!(dd_mid && (sc_mid - (2.50 * 4.7075 * 0.875)).abs() < 1e-9);
        // Upper hinge `0.9430` (`$47,150.00` -> `u_dd = 1.00`, `damp = 1.00`, `dd_active = false`):
        let (sc_hi, dd_hi) = store_dd.compute_sizing_scale(47_150.0, 50_000.0, false);
        assert!(!dd_hi && (sc_hi - (2.50 * 4.7150 * 1.00)).abs() < 1e-9);

        // 3. Unified Stage-0 (`45m`, `< 0.66*tt`, `0.070*ATR`) -> Sequential Stage-1 (`60m`, `[0.55*tt, 1.00*tt)`, `1.34*ATR @ 16.0`, `0.35*ATR` floor)
        //    and Stage-2 Adaptive Profit Ratchet (`RAMP (0.00150, 30.5)` with `0.65` lock-min boost):
        let store = HlPerpStore::new();
        let day0 = 1_760_054_400_i64;
        let start_15m = day0 - 8 * 86_400;
        let entry_bar_close = day0 + 40 * 900; // 10:00:00 UTC
        let bar45_open = entry_bar_close + 2 * 900; // 10:30..10:45 UTC (`tc = +45m`)
        let bar60_open = entry_bar_close + 3 * 900; // 10:45..11:00 UTC (`tc = +60m`)
        let mut bars = Vec::new();
        let mut t = start_15m;
        while t <= bar60_open {
            let day_start = (t.div_euclid(86_400)) * 86_400;
            let tod_idx = ((t - day_start) / 900) as f64;
            let base = if day_start < day0 {
                100.0 * (1.0 + 0.00012 * tod_idx)
            } else if t < bar45_open {
                100.20
            } else {
                100.55
            };
            bars.push(HlCandleBar {
                open_sec: t,
                open: base,
                high: base * 1.005,
                low: base * 0.995,
                close: base,
                volume_usd: 200_000.0,
                num_trades: 250,
            });
            t += 900;
        }
        store.upsert_candles("ENA", true, &bars);
        store.update_coin_ctx(HlCoinCtx {
            coin: "ENA".into(),
            sz_decimals: 0,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 80_000_000.0,
            open_interest_usd: 25_000_000.0,
            funding_1h: 0.000_005,
            oracle_px: 100.55,
            mark_px: 100.55,
            premium_bps: 1.0,
            updated_at_epoch: (entry_bar_close + 3_605) as f64,
        });
        let (_u60, _l60, _vw60, atr60) =
            compute_zarattini_bands(&bars, bar60_open).expect("zarattini bands at +60m");
        let entry_px = 101.10;
        let tp_px = entry_px * 1.060; // `tp_dist_pct = 0.060` -> `trail_trig = 0.027` (`+2.70%`)
        let init_sld = (2.2 * atr60).clamp(0.0090, 0.0450);
        let init_sl = entry_px * (1.0 - init_sld);

        // Peak at `+2.10%` (`0.778 * trail_trig`, strictly in `[0.66*tt, 1.00*tt)` deadzone!) with `wc = 21.60` (`u_dz = 1.0`):
        let mut pos_dz = HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: STRATEGY_SLEEVE_B.into(),
            chain: "hyperliquid".into(),
            symbol: "ENA".into(),
            token_address: hl_token_key("ENA"),
            pool_address: hl_pool_key("ENA"),
            side: Some("LONG".into()),
            size_coins: Some(200.0),
            sz_decimals: Some(0),
            oracle_px_usd: Some(100.55),
            entry_px_usd: entry_px,
            current_px_usd: 100.55,
            peak_px_usd: entry_px * 1.0210,
            peak_gain_pct: 2.10,
            initial_cost_usd: 8_088.0,
            remaining_cost_usd: 8_088.0,
            current_value_usd: 8_088.0,
            fees_paid_usd: 9.10,
            realized_pnl_usd: Some(-9.10),
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: tp_px,
            resting_tp_px_usd: Some(tp_px),
            stop_loss_px_usd: init_sl,
            initial_sl_dist_pct: Some(init_sld),
            sleeve_b_whip_comb: Some(21.60), // `16.0 + 0.35 * 16.0 = 21.60 -> u_dz = 1.0`
            sleeve_b_is_rollover: Some(false),
            max_hold_seconds: 86_400.0,
            opened_at_epoch: (entry_bar_close + 2) as f64,
            ..Default::default()
        };
        // At `+45m`, `0.778 * tt >= 0.66 * tt`, so neither Stage-0 nor Stage-1 (`< 60m`) tightens yet:
        store.update_book(sample_book("ENA", 100.55, (entry_bar_close + 2_705) as f64));
        let _ = store
            .evaluate_open_position(&mut pos_dz, (entry_bar_close + 2_705) as f64)
            .unwrap();
        assert!((pos_dz.stop_loss_px_usd - init_sl).abs() < 1e-12);
        // At `+60m` (`entry_bar_close + 3,605s`), Stage-1 fires with `1.34 * ATR` from `100.55`, floored at `0.35 * ATR` from entry:
        store.update_book(sample_book("ENA", 100.55, (entry_bar_close + 3_605) as f64));
        let _ = store
            .evaluate_open_position(&mut pos_dz, (entry_bar_close + 3_605) as f64)
            .unwrap();
        let exp_s1 =
            init_sl.max((100.55 * (1.0 - 1.34 * atr60)).min(entry_px * (1.0 - 0.35 * atr60)));
        assert!(exp_s1 > init_sl + 0.10);
        assert!((pos_dz.stop_loss_px_usd - exp_s1).abs() < 1e-9);

        // Stage-2 Adaptive Profit Ratchet (`peak_gain_pct = 2.80% >= 2.70% trail_trig`, `wc = 42.0 >= 41.175 -> u_gb = 1.0`):
        // `trail_giveback = 0.0160 - 0.00150 = 0.01450`, `lock_gain_min = 0.0025 + 0.65*0.00150 = 0.003475`,
        // `lock_gain = max(0.003475, 0.0280 - 0.01450) = 0.01350` (vs `0.01200` on `V10.5.0` — `+15 bps` tighter profit lock!):
        let mut pos_s2 = pos_dz.clone();
        pos_s2.stop_loss_px_usd = init_sl;
        pos_s2.peak_px_usd = entry_px * 1.0280;
        pos_s2.peak_gain_pct = 2.80;
        pos_s2.sleeve_b_whip_comb = Some(42.0);
        store.update_book(sample_book("ENA", 103.50, (entry_bar_close + 1_200) as f64));
        let _ = store
            .evaluate_open_position(&mut pos_s2, (entry_bar_close + 1_200) as f64)
            .unwrap();
        let exp_s2_sl = entry_px * (1.0 + 0.01350);
        assert!((pos_s2.stop_loss_px_usd - exp_s2_sl).abs() < 1e-9);
    }

    #[test]
    fn v10_7_0_z4_split_clock_flr_ks56_stage0_6_invariances_and_cs18_12dec_golden_parity() {
        // 1. Strict pointwise `0.25 <= w_v1070 <= w_v1060 <= w_v1050 <= w_v1042` (`kup == 0.00`)
        //    across dense `(ps, c2, sv72, vz12, z4)` grid + exact split-clock & `FLR` golden transitions:
        for &ps in &[-0.22, 0.24] {
            for &c2 in &[-0.18, 0.12] {
                for &apb in &[420.0, 1_100.0] {
                    for &jpa in &[4.0, 19.0] {
                        for &sv in &[0.0, 5.24, 12.34, 28.0, 34.0, 48.0, 58.0, 79.21, 92.0] {
                            for &vz in &[0.0, 0.50, 5.0, 21.135473421559] {
                                let w60 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1060_weight(
                                    ps,
                                    c2,
                                    Some(-0.15),
                                    Some(apb),
                                    Some(jpa),
                                    Some(sv),
                                    Some(vz),
                                );
                                for &z4 in
                                    &[0.0, 0.65, 2.4, 7.9, 8.1, 17.8, 22.0, 30.26, 45.0, 167.07]
                                {
                                    let w70 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1070_weight(
                                        ps,
                                        c2,
                                        Some(-0.15),
                                        Some(apb),
                                        Some(jpa),
                                        Some(sv),
                                        Some(vz),
                                        Some(z4),
                                    );
                                    assert!(
                                        w70 >= 0.25 - 1e-12 && w70 <= w60 + 1e-12,
                                        "V10.7.0 monotonicity breached at sv={sv}, vz={vz}, z4={z4}: w70={w70} > w60={w60}"
                                    );
                                }
                            }
                        }
                    }
                }
            }
        }

        // Clean-trend split-clock separation (`Law #145, #146`): `z4 = 30.26, wc72 = 5.24 -> z_eff = 13.21 < 29.5`,
        // so `d_ent == 0` and `t302 == 0` (only `e_hi = 0.00034` applies!), whereas `wc72 >= 12.0` activates `d_ent + t302`:
        let w_clean = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1070_weight(
            0.12,
            0.12,
            Some(0.10),
            Some(420.0),
            Some(4.0),
            Some(5.2401),
            Some(0.0),
            Some(30.2598),
        );
        // `w60 = 0.5562`, `g_flr = 1.0`, `e_hi = 1.0`, `t302 = 0, d_ent = 0`: `0.5562 * (1 - 0.00034) = 0.556010892 -> 0.5560`
        assert!((w_clean - 0.5560).abs() < 1e-12);
        let w_whip_hi = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1070_weight(
            0.12,
            0.12,
            Some(0.10),
            Some(420.0),
            Some(4.0),
            Some(15.0),
            Some(0.0),
            Some(40.0),
        );
        // `w60 = 0.5562`, `z_eff = 40.0 >= 32.6 -> eps_z + d_ent = 0.00034 + 0.018 + 0.065 = 0.08334`: `0.5562 * 0.91666 = 0.509846292 -> 0.5098`
        assert!((w_whip_hi - 0.5098).abs() < 1e-12);

        // `FLR` near-floor collar (`g_flr = (0.2780 - 0.2600)/0.0400 = 0.45`):
        // `ZEC(-1)` counterfactual (`w60 = 0.2780`, `z_eff >= 32.6`): `0.2780 * (1 - 0.45 * 0.08334) = 0.267574166 -> 0.2676`
        let w_zec_flr = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1070_weight(
            0.12,
            0.12,
            Some(0.10),
            Some(420.0),
            Some(19.0),
            Some(25.0),
            Some(0.0),
            Some(167.067975385185),
        );
        assert!((w_zec_flr - 0.2676).abs() < 1e-12);

        // Low-`z4 < 8.0` `W60` (`-4bp` at `z4 < 1.0`, `-1bp` at `1.0 <= z4 < 8.0`):
        let w_z1_w60 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1070_weight(
            0.12,
            0.12,
            Some(0.10),
            Some(420.0),
            Some(4.0),
            Some(29.0),
            Some(0.0),
            Some(0.50),
        );
        // `w60(sv=29.0) = 0.5564 - 0.0003 = 0.5561`, minus `0.0004` (`z4=0.50 < 1.0 & wc=29 in [25,32)`) -> `0.5557`
        assert!((w_z1_w60 - 0.5557).abs() < 1e-12);

        // 2. All 6 invariances on `compute_v1070_z4_72h_map` (`:00Z 5m==15m==1h`, `open`-free, `0.25x`, `100x(V,N)`, `(P->1/P, s->-s)`):
        let tc = 1_760_400_000_i64; // exact `:00:00Z`
        let mut b1h_v = Vec::new();
        let mut b15_v = Vec::new();
        let mut b5_v = Vec::new();
        for hr in 0..73_i64 {
            let t_hr = tc - (73 - hr) * 3_600;
            // Construct non-trivial overhead scar, megaphone, midpoint reversal, and 72h drawdown path:
            let c_hr = if hr < 30 {
                108.0 - 0.25 * (hr as f64)
            } else if hr < 61 {
                96.0 + 0.35 * ((hr - 30) as f64)
            } else if hr < 68 {
                107.0 - 0.90 * ((hr - 61) as f64)
            } else {
                101.2 + 0.40 * ((hr - 68) as f64)
            };
            let h_hr = c_hr * (1.012 + 0.004 * ((hr % 5) as f64));
            let l_hr = c_hr * (0.988 - 0.003 * ((hr % 4) as f64));
            let n_hr = 400_u64 + ((hr as u64) % 7) * 60;
            b1h_v.push(HlCandleBar {
                open_sec: t_hr,
                open: c_hr * 0.999,
                high: h_hr,
                low: l_hr,
                close: c_hr,
                volume_usd: 500_000.0,
                num_trades: n_hr,
            });
            for q in 0..4_i64 {
                b15_v.push(HlCandleBar {
                    open_sec: t_hr + q * 900,
                    open: c_hr * 0.997,
                    high: if q == 1 { h_hr } else { c_hr * 1.002 },
                    low: if q == 2 { l_hr } else { c_hr * 0.998 },
                    close: if q == 3 { c_hr } else { c_hr * 1.0005 },
                    volume_usd: 125_000.0,
                    num_trades: if q == 3 {
                        n_hr - 3 * (n_hr / 4)
                    } else {
                        n_hr / 4
                    },
                });
            }
            for m5 in 0..12_i64 {
                b5_v.push(HlCandleBar {
                    open_sec: t_hr + m5 * 300,
                    open: c_hr * 1.003,
                    high: if m5 == 3 { h_hr } else { c_hr * 1.001 },
                    low: if m5 == 7 { l_hr } else { c_hr * 0.999 },
                    close: if m5 == 11 { c_hr } else { c_hr * 0.9995 },
                    volume_usd: 41_666.0,
                    num_trades: if m5 == 11 {
                        n_hr - 11 * (n_hr / 12)
                    } else {
                        n_hr / 12
                    },
                });
            }
        }
        let b15_opn: Vec<HlCandleBar> = b15_v
            .iter()
            .map(|b| HlCandleBar {
                open: b.open * 1.73,
                ..*b
            })
            .collect();
        let b15_025: Vec<HlCandleBar> = b15_v
            .iter()
            .map(|b| HlCandleBar {
                open: b.open * 0.25,
                high: b.high * 0.25,
                low: b.low * 0.25,
                close: b.close * 0.25,
                ..*b
            })
            .collect();
        let b15_100: Vec<HlCandleBar> = b15_v
            .iter()
            .map(|b| HlCandleBar {
                volume_usd: b.volume_usd * 100.0,
                num_trades: b.num_trades * 100,
                ..*b
            })
            .collect();
        let b15_inv: Vec<HlCandleBar> = b15_v
            .iter()
            .map(|b| HlCandleBar {
                open: 1.0 / b.open,
                high: 1.0 / b.low,
                low: 1.0 / b.high,
                close: 1.0 / b.close,
                ..*b
            })
            .collect();
        let z15 = compute_v1070_z4_72h_map([("ENA", b15_v.as_slice())], tc)["ENA"];
        let z1h = compute_v1070_z4_72h_map([("ENA", b1h_v.as_slice())], tc)["ENA"];
        let z5 = compute_v1070_z4_72h_map([("ENA", b5_v.as_slice())], tc)["ENA"];
        let zopn = compute_v1070_z4_72h_map([("ENA", b15_opn.as_slice())], tc)["ENA"];
        let z025 = compute_v1070_z4_72h_map([("ENA", b15_025.as_slice())], tc)["ENA"];
        let z100 = compute_v1070_z4_72h_map([("ENA", b15_100.as_slice())], tc)["ENA"];
        let zinv = compute_v1070_z4_72h_map([("ENA", b15_inv.as_slice())], tc)["ENA"];
        assert!(z15.0 > 5.0 && z15.1 > 5.0);
        assert_eq!(z15, z1h);
        assert_eq!(z15, z5);
        assert_eq!(z15, zopn);
        assert!((z15.0 - z025.0).abs() < 1e-11 && (z15.1 - z025.1).abs() < 1e-11);
        assert!((z15.0 - z100.0).abs() < 1e-11 && (z15.1 - z100.1).abs() < 1e-11);
        assert!((z15.0 - zinv.1).abs() < 1e-11 && (z15.1 - zinv.0).abs() < 1e-11);

        // 3. Full 18-coin CS18 12-decimal `tc_ref = 1797656400` Golden Vector cross-engine parity:
        let fixture_path = archive_fixture("v1042_tc_ref_fixture.json");
        if fixture_path.exists() {
            let raw = std::fs::read_to_string(fixture_path).expect("read v1042 fixture");
            let doc: Value = serde_json::from_str(&raw).expect("parse v1042 fixture");
            let tc_ref = doc["tc"].as_i64().unwrap();
            let mut bars_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut fh_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            for &coin in HL_PERP_UNIVERSE {
                let rows = doc["coins"][coin].as_array().unwrap();
                let bars: VecDeque<HlCandleBar> = rows
                    .iter()
                    .map(|r| HlCandleBar {
                        open_sec: r[0].as_i64().unwrap(),
                        open: r[1].as_f64().unwrap(),
                        high: r[2].as_f64().unwrap(),
                        low: r[3].as_f64().unwrap(),
                        close: r[4].as_f64().unwrap(),
                        volume_usd: r[5].as_f64().unwrap(),
                        num_trades: r[6].as_u64().unwrap(),
                    })
                    .collect();
                bars_map.insert(coin.to_string(), bars);
                let fh_rows = doc["fh"][coin].as_array().unwrap();
                let fh: Vec<(i64, f64)> = fh_rows
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                fh_map.insert(coin.to_string(), fh);
            }
            let apb_m = compute_elpo12_n91_aoib_pbd_beta4_72h_from_deques(&bars_map, tc_ref);
            let jpa_m = compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_70h_exc_from_deques(
                &bars_map, &fh_map, tc_ref,
            );
            let sv_m = compute_v1042_s_add_72h_from_deques(&bars_map, &fh_map, tc_ref);
            let vz_m = compute_v1050_v_whip_z12_24h_from_deques(&bars_map, tc_ref);
            let z4_m = compute_v1070_z4_72h_from_deques(&bars_map, tc_ref);

            // Spot-check 12-decimal `z4` golden references (`BTC`, `ETH`, `SOL`, `HYPE`, `ENA`, `ZEC`):
            assert!((z4_m["BTC"].0 - 0.607303940862).abs() < 1e-10);
            assert!((z4_m["ETH"].0 - 1.739843632824).abs() < 1e-10);
            assert!((z4_m["SOL"].0 - 0.885409870602).abs() < 1e-10);
            assert!((z4_m["HYPE"].0 - 3.954951401820).abs() < 1e-10);
            assert!((z4_m["ENA"].0 - 2.385222656306).abs() < 1e-10);
            assert!((z4_m["ZEC"].1 - 167.067975385185).abs() < 1e-10);

            // Full 18/18 CS18 `(w_L, w_S_NR)` Golden Vector (`diff == 0.000000000000` across 10 engines!):
            let expected: &[(&str, f64, f64)] = &[
                ("BTC", 0.5562, 0.5560),
                ("ETH", 0.5562, 0.5098),
                ("SOL", 0.5562, 0.5560),
                ("HYPE", 1.3548, 1.3543),
                ("XRP", 0.5562, 0.5098),
                ("DOGE", 0.5562, 0.5560),
                ("SUI", 0.5562, 0.5560),
                ("NEAR", 0.2780, 0.2780),
                ("AVAX", 0.5562, 0.5560),
                ("LINK", 0.5562, 0.5560),
                ("ADA", 0.5562, 0.5098),
                ("AAVE", 0.5562, 0.5560),
                ("ENA", 1.3547, 1.2421),
                ("ARB", 0.5072, 0.4653),
                ("BNB", 0.5562, 0.5560),
                ("ZEC", 0.2780, 0.2676),
                ("PUMP", 0.5562, 0.5560),
                ("kPEPE", 0.5562, 0.5098),
            ];
            for &(coin, exp_wl, exp_ws) in expected {
                let c_15 = closed_prefix(&bars_map[coin], tc_ref - 900);
                let (ps_g, c2, nc2) = coin_ps_lmsw_jkl_24h(&c_15);
                let apb = apb_m.get(coin).copied();
                let jpa = jpa_m.get(coin).copied();
                let (sv_p, sv_m_v) = sv_m[coin];
                let (vz_p, vz_m_v) = vz_m[coin];
                let (z4_p, z4_m_v) = z4_m[coin];
                let got_wl = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1070_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb,
                    jpa,
                    Some(sv_p),
                    Some(vz_p),
                    Some(z4_p),
                );
                let got_ws = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1070_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb,
                    jpa,
                    Some(sv_m_v),
                    Some(vz_m_v),
                    Some(z4_m_v),
                );
                assert!(
                    (got_wl - exp_wl).abs() < 1e-12 && (got_ws - exp_ws).abs() < 1e-12,
                    "V10.7.0 CS18 golden mismatch on {coin}: got ({got_wl:.12}, {got_ws:.12}), exp ({exp_wl:.12}, {exp_ws:.12})"
                );
            }
        }

        // 4. Stage-0 `KS56` (`k_s = 0.056 + 0.14 * 0.065 = 0.0651`) `u_sub = clamp(z4 / 31.0, 0, 1)` stop tightening:
        let store = HlPerpStore::new();
        let day0 = 1_760_054_400_i64;
        let start_15m = day0 - 8 * 86_400;
        let entry_bar_close = day0 + 40 * 900;
        let bar45_open = entry_bar_close + 2 * 900;
        let mut bars = Vec::new();
        let mut t = start_15m;
        while t <= bar45_open {
            let day_start = (t.div_euclid(86_400)) * 86_400;
            let tod_idx = ((t - day_start) / 900) as f64;
            let base = if day_start < day0 {
                100.0 * (1.0 + 0.00012 * tod_idx)
            } else if t < bar45_open {
                100.20
            } else {
                100.55
            };
            bars.push(HlCandleBar {
                open_sec: t,
                open: base,
                high: base * 1.005,
                low: base * 0.995,
                close: base,
                volume_usd: 200_000.0,
                num_trades: 250,
            });
            t += 900;
        }
        store.upsert_candles("ENA", true, &bars);
        store.update_coin_ctx(HlCoinCtx {
            coin: "ENA".into(),
            sz_decimals: 0,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 80_000_000.0,
            open_interest_usd: 25_000_000.0,
            funding_1h: 0.000_005,
            oracle_px: 100.55,
            mark_px: 100.55,
            premium_bps: 1.0,
            updated_at_epoch: (entry_bar_close + 2_705) as f64,
        });
        let (_u45, _l45, _vw45, atr45) =
            compute_zarattini_bands(&bars, bar45_open).expect("zarattini bands at +45m");
        let entry_px = 101.10;
        let init_sld = (2.2 * atr45).clamp(0.0090, 0.0450);
        let init_sl = entry_px * (1.0 - init_sld);
        let mk_pos = |z4: Option<f64>| HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: STRATEGY_SLEEVE_B.into(),
            chain: "hyperliquid".into(),
            symbol: "ENA".into(),
            token_address: hl_token_key("ENA"),
            pool_address: hl_pool_key("ENA"),
            side: Some("LONG".into()),
            size_coins: Some(200.0),
            sz_decimals: Some(0),
            oracle_px_usd: Some(100.55),
            entry_px_usd: entry_px,
            current_px_usd: 100.55,
            peak_px_usd: entry_px,
            initial_cost_usd: 8_088.0,
            remaining_cost_usd: 8_088.0,
            current_value_usd: 8_088.0,
            fees_paid_usd: 9.10,
            realized_pnl_usd: Some(-9.10),
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: entry_px * 1.065,
            resting_tp_px_usd: Some(entry_px * 1.065),
            stop_loss_px_usd: init_sl,
            initial_sl_dist_pct: Some(init_sld),
            sleeve_b_whip_comb: Some(20.0), // `< 56.5`, isolating pure Stage-0 `sl_base`
            sleeve_b_z4_72h: z4,
            sleeve_b_is_rollover: Some(false),
            max_hold_seconds: 86_400.0,
            opened_at_epoch: (entry_bar_close + 2) as f64,
            ..Default::default()
        };
        store.update_book(sample_book("ENA", 100.55, (entry_bar_close + 2_705) as f64));
        let mut pos_half = mk_pos(Some(15.5)); // `u_sub = 0.50`, `trim = 0.070 + 0.5 * 0.0651 = 0.10255`
        let _ = store
            .evaluate_open_position(&mut pos_half, (entry_bar_close + 2_705) as f64)
            .unwrap();
        let exp_half = entry_px * (1.0 - (init_sld - (0.070 + 0.5 * 0.0651) * atr45).max(0.0080));
        assert!((pos_half.stop_loss_px_usd - exp_half).abs() < 1e-9);

        let mut pos_full = mk_pos(Some(42.0)); // `u_sub = 1.00`, `trim = 0.070 + 0.0651 = 0.1351`
        let _ = store
            .evaluate_open_position(&mut pos_full, (entry_bar_close + 2_705) as f64)
            .unwrap();
        let exp_full = entry_px * (1.0 - (init_sld - (0.070 + 0.0651) * atr45).max(0.0080));
        assert!(pos_full.stop_loss_px_usd > pos_half.stop_loss_px_usd);
        assert!((pos_full.stop_loss_px_usd - exp_full).abs() < 1e-9);
    }

    #[test]
    fn test_v1080_u_decel_grand_1hit_invariances_and_cs18_golden_fixture() {
        // 1. Strict pointwise `0.25 <= w_v1080 <= w_v1070 <= w_v1060 <= w_v1050 <= w_v1042` (`kup == 0.00`)
        for &(ps_g, c2, nc2) in &[
            (-0.45, -0.30, Some(-0.10)),
            (-0.45, 0.25, Some(0.15)),
            (0.35, -0.20, Some(0.01)),
            (0.35, 0.25, Some(0.20)),
        ] {
            for &apb in &[Some(220.0), Some(1_150.0)] {
                for &jpa in &[Some(-2.5), Some(18.0)] {
                    for &sv in &[0.04, 1.5, 6.0, 28.5, 48.0, 58.0, 82.0] {
                        for &vz in &[0.0, 4.0, 42.0] {
                            for &z4 in &[0.0, 0.4, 1.5, 2.8, 3.4, 9.5, 15.0, 34.0] {
                                for &s_acc in &[
                                    None,
                                    Some(-28.0),
                                    Some(-5.0),
                                    Some(18.0),
                                    Some(32.23),
                                    Some(135.0),
                                ] {
                                    let w70 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1070_weight(
                                        ps_g,
                                        c2,
                                        nc2,
                                        apb,
                                        jpa,
                                        Some(sv),
                                        Some(vz),
                                        Some(z4),
                                    );
                                    let w80 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1080_weight(
                                        ps_g,
                                        c2,
                                        nc2,
                                        apb,
                                        jpa,
                                        Some(sv),
                                        Some(vz),
                                        Some(z4),
                                        s_acc,
                                    );
                                    assert!(
                                        w80 >= 0.25 - 1e-12 && w80 <= w70 + 1e-12,
                                        "V10.8.0 monotonicity breached at sv={sv}, vz={vz}, z4={z4}, s_acc={s_acc:?}: w80={w80} > w70={w70}"
                                    );
                                }
                            }
                        }
                    }
                }
            }
        }

        // 2. All 6 invariances on `compute_v1080_s_acc_72h_map` & `compute_v1080_sc_ign_72h_map`:
        let tc = 1_760_097_600_i64; // exact `:00:00Z`
        let hours = 150_usize;
        let mut b1h = Vec::with_capacity(hours);
        let mut b15 = Vec::with_capacity(hours * 4);
        let mut b5 = Vec::with_capacity(hours * 12);
        let mut b15_opn = Vec::with_capacity(hours * 4);
        let mut b15_025 = Vec::with_capacity(hours * 4);
        let mut b15_100 = Vec::with_capacity(hours * 4);
        let mut b15_inv = Vec::with_capacity(hours * 4);

        for h in 0..hours {
            let t_hr = tc - ((hours - h) as i64) * 3_600;
            let c_hr = 58.0 * (1.0 + 0.0025 * ((h as f64 * 0.21).sin()) + 0.0004 * (h as f64));
            b1h.push(HlCandleBar {
                open_sec: t_hr,
                open: c_hr * 0.998,
                high: c_hr * 1.006,
                low: c_hr * 0.994,
                close: c_hr,
                volume_usd: 900_000.0,
                num_trades: 1_200,
            });
            for q in 0..4 {
                let t15 = t_hr + (q as i64) * 900;
                let c15 = if q == 3 {
                    c_hr
                } else {
                    c_hr * (1.0 + 0.0007 * ((q as f64) - 1.5))
                };
                let bar = HlCandleBar {
                    open_sec: t15,
                    open: c15 * 0.999,
                    high: c15 * 1.003,
                    low: c15 * 0.997,
                    close: c15,
                    volume_usd: 225_000.0,
                    num_trades: 300,
                };
                b15.push(bar);
                b15_opn.push(HlCandleBar {
                    open: c15 * 1.031,
                    ..bar
                });
                b15_025.push(HlCandleBar {
                    open: bar.open * 0.25,
                    high: bar.high * 0.25,
                    low: bar.low * 0.25,
                    close: bar.close * 0.25,
                    ..bar
                });
                b15_100.push(HlCandleBar {
                    volume_usd: bar.volume_usd * 100.0,
                    num_trades: bar.num_trades * 100,
                    ..bar
                });
                b15_inv.push(HlCandleBar {
                    open: 1.0 / bar.open,
                    high: 1.0 / bar.low,
                    low: 1.0 / bar.high,
                    close: 1.0 / bar.close,
                    ..bar
                });
                for s in 0..3 {
                    let t5 = t15 + (s as i64) * 300;
                    let c5 = if s == 2 { c15 } else { c15 * 0.9997 };
                    b5.push(HlCandleBar {
                        open_sec: t5,
                        open: c5,
                        high: c5 * 1.001,
                        low: c5 * 0.999,
                        close: c5,
                        volume_usd: 75_000.0,
                        num_trades: 100,
                    });
                }
            }
        }

        let s15 = compute_v1080_s_acc_72h_map([("SOL", b15.as_slice())], tc)["SOL"];
        let s1h = compute_v1080_s_acc_72h_map([("SOL", b1h.as_slice())], tc)["SOL"];
        let s5 = compute_v1080_s_acc_72h_map([("SOL", b5.as_slice())], tc)["SOL"];
        let sopn = compute_v1080_s_acc_72h_map([("SOL", b15_opn.as_slice())], tc)["SOL"];
        let s025 = compute_v1080_s_acc_72h_map([("SOL", b15_025.as_slice())], tc)["SOL"];
        let s100 = compute_v1080_s_acc_72h_map([("SOL", b15_100.as_slice())], tc)["SOL"];
        let sinv = compute_v1080_s_acc_72h_map([("SOL", b15_inv.as_slice())], tc)["SOL"];

        assert_eq!(s15, s1h, ":00Z 15m vs 1h invariance must be bit-exact 0.0");
        assert_eq!(s15, s5, ":00Z 15m vs 5m invariance must be bit-exact 0.0");
        assert_eq!(s15, sopn, "open-free invariance must be bit-exact 0.0");
        assert_eq!(s15, s100, "100x(V,N) invariance must be bit-exact 0.0");
        assert!((s15.0 - s025.0).abs() < 1e-9 && (s15.1 - s025.1).abs() < 1e-9);
        assert!((s15.0 - sinv.1).abs() < 1e-9 && (s15.1 - sinv.0).abs() < 1e-9);

        // 3. `18/18` CS18 `12`-decimal golden fixture parity (`v1042_tc_ref_fixture.json`):
        let fixture_path = archive_fixture("v1042_tc_ref_fixture.json");
        if fixture_path.exists() {
            let raw = std::fs::read_to_string(fixture_path).expect("read v1042 fixture");
            let doc: serde_json::Value = serde_json::from_str(&raw).expect("parse v1042 fixture");
            let tc_ref = doc["tc"].as_i64().unwrap();
            let mut bars_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut fh_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            for &coin in HL_PERP_UNIVERSE {
                let rows = doc["coins"][coin].as_array().unwrap();
                let bars: VecDeque<HlCandleBar> = rows
                    .iter()
                    .map(|r| HlCandleBar {
                        open_sec: r[0].as_i64().unwrap(),
                        open: r[1].as_f64().unwrap(),
                        high: r[2].as_f64().unwrap(),
                        low: r[3].as_f64().unwrap(),
                        close: r[4].as_f64().unwrap(),
                        volume_usd: r[5].as_f64().unwrap(),
                        num_trades: r[6].as_u64().unwrap(),
                    })
                    .collect();
                bars_map.insert(coin.to_string(), bars);
                let fh_rows = doc["fh"][coin].as_array().unwrap();
                let fh: Vec<(i64, f64)> = fh_rows
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                fh_map.insert(coin.to_string(), fh);
            }
            let apb_m = compute_elpo12_n91_aoib_pbd_beta4_72h_from_deques(&bars_map, tc_ref);
            let jpa_m = compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_70h_exc_from_deques(
                &bars_map, &fh_map, tc_ref,
            );
            let sv_m = compute_v1042_s_add_72h_from_deques(&bars_map, &fh_map, tc_ref);
            let vz_m = compute_v1050_v_whip_z12_24h_from_deques(&bars_map, tc_ref);
            let z4_m = compute_v1070_z4_72h_from_deques(&bars_map, tc_ref);
            let sa_m = compute_v1080_s_acc_72h_from_deques(&bars_map, tc_ref);
            let sc_m = compute_v1080_sc_ign_72h_from_map(&fh_map, tc_ref);

            // Assert 8-decimal intermediate `(s_acc_72_L, z_sf_short, z_cs0_short, smn_norm_short)`:
            let exp_inter: &[(&str, f64, f64, f64, f64)] = &[
                ("BTC", 94.90267077, 0.97802680, -0.63939424, -0.93613861),
                ("ETH", 140.07275514, -0.16563754, -0.93593678, -0.89120588),
                ("ENA", 76.18604576, -0.03743928, -0.31215601, -0.28851894),
                ("ZEC", 97.54633812, 0.57053047, -0.16319393, -0.48758065),
                ("PUMP", 135.27273655, 1.03639858, 0.02758312, -0.14371058),
            ];
            for &(c, e_sa, e_zsf, e_zcs, e_smn) in exp_inter {
                assert!((sa_m[c].0 - e_sa).abs() < 1e-7, "{c} s_acc mismatch");
                let (z_sf, z_cs0, smn) = sc_m[c];
                assert!((z_sf - e_zsf).abs() < 1e-7, "{c} z_sf mismatch");
                assert!((z_cs0 - e_zcs).abs() < 1e-7, "{c} z_cs0 mismatch");
                assert!((smn - e_smn).abs() < 1e-7, "{c} smn mismatch");
            }

            // Full 18/18 CS18 `(w_L_NR, w_S_NR, wc_eff)` Golden Vector (`diff == 0.000000000000` across 5 engines!):
            let expected: &[(&str, f64, f64, f64)] = &[
                ("BTC", 0.5562, 0.5560, 0.4500),
                ("ETH", 0.5562, 0.5087, 0.4500),
                ("SOL", 0.5562, 0.5560, 0.4500),
                ("HYPE", 1.3548, 1.3543, 0.4500),
                ("XRP", 0.5562, 0.5087, 0.4500),
                ("DOGE", 0.5562, 0.5560, 0.4500),
                ("SUI", 0.5562, 0.5560, 0.4500),
                ("NEAR", 0.2780, 0.2780, 0.4500),
                ("AVAX", 0.5562, 0.5560, 0.4500),
                ("LINK", 0.5562, 0.5560, 0.4500),
                ("ADA", 0.5562, 0.5087, 0.4500),
                ("AAVE", 0.5562, 0.5560, 0.4500),
                ("ENA", 1.3547, 1.1919, 0.4500),
                ("ARB", 0.5072, 0.4465, 0.4500),
                ("BNB", 0.5562, 0.5560, 0.4500),
                ("ZEC", 0.2780, 0.2673, 0.4500),
                ("PUMP", 0.5562, 0.5560, 0.4500),
                ("kPEPE", 0.5562, 0.5087, 0.4500),
            ];
            for &(coin, exp_wl, exp_ws, exp_wc) in expected {
                let c_15 = closed_prefix(&bars_map[coin], tc_ref - 900);
                let (ps_g, c2, nc2) = coin_ps_lmsw_jkl_24h(&c_15);
                let apb = apb_m.get(coin).copied();
                let jpa = jpa_m.get(coin).copied();
                let (sv_p, sv_m_v) = sv_m[coin];
                let (vz_p, vz_m_v) = vz_m[coin];
                let (z4_p, z4_m_v) = z4_m[coin];
                let (sa_p, sa_m_v) = sa_m[coin];
                let got_wl = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1080_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb,
                    jpa,
                    Some(sv_p),
                    Some(vz_p),
                    Some(z4_p),
                    Some(sa_p),
                );
                let got_ws = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1080_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb,
                    jpa,
                    Some(sv_m_v),
                    Some(vz_m_v),
                    Some(z4_m_v),
                    Some(sa_m_v),
                );
                let got_wc = sleeve_c_v1080_risk_weight(40.0, sc_m.get(coin).copied());
                assert!(
                    (got_wl - exp_wl).abs() < 1e-12
                        && (got_ws - exp_ws).abs() < 1e-12
                        && (got_wc - exp_wc).abs() < 1e-12,
                    "V10.8.0 CS18 golden mismatch on {coin}: got ({got_wl:.12}, {got_ws:.12}, {got_wc:.12}), exp ({exp_wl:.12}, {exp_ws:.12}, {exp_wc:.12})"
                );
            }

            // 4. Crowded-short `SC_IGN` `0.1200` trigger & `100x F` scale-homogeneity invariance:
            let mut fh_100x: HashMap<String, Vec<(i64, f64)>> = fh_map
                .iter()
                .map(|(k, v)| (k.clone(), v.iter().map(|&(t, p)| (t, p * 100.0)).collect()))
                .collect();
            let sc_100x = compute_v1080_sc_ign_72h_from_map(&fh_100x, tc_ref);
            for &coin in HL_PERP_UNIVERSE {
                let a = sc_m[coin];
                let b = sc_100x[coin];
                assert!(
                    (a.0 - b.0).abs() < 1e-12
                        && (a.1 - b.1).abs() < 1e-12
                        && (a.2 - b.2).abs() < 1e-12,
                    "100x F homogeneity breached on {coin}"
                );
            }
            if let Some(zec_rows) = fh_100x.get_mut("ZEC") {
                if let Some(last) = zec_rows.last_mut() {
                    last.1 = 1_200.0; // `+12.0 bps * 100` -> `z_cs0 = +3.160489 >= 2.95`
                }
            }
            let sc_crowd = compute_v1080_sc_ign_72h_from_map(&fh_100x, tc_ref);
            assert_eq!(
                sleeve_c_v1080_risk_weight(15.0, sc_crowd.get("ZEC").copied()),
                0.1200
            );
        }
    }

    #[test]
    fn test_v1090_dual_orthogonal_gram_schmidt_invariances_and_cs18_golden_fixture() {
        // 1. Strict pointwise `0.25 <= w_v1090 <= w_v1080` (`kup == 0.00`) across dense grid:
        for &(ps_g, c2, nc2) in &[
            (-0.35, -0.25, Some(-0.08)),
            (0.06, -0.15, Some(0.01)),
            (0.18, 0.12, Some(0.08)),
        ] {
            for &apb in &[Some(200.0), Some(1_150.0)] {
                for &jpa in &[Some(2.0), Some(18.0)] {
                    for &sv in &[1.5, 18.0, 32.0, 58.0, 82.0] {
                        for &vz in &[0.0, 2.0, 35.0] {
                            for &z4 in &[0.2, 1.5, 3.6, 7.3, 15.0, 24.0, 34.0] {
                                for &s_acc in
                                    &[None, Some(-30.0), Some(8.0), Some(50.0), Some(145.0)]
                                {
                                    let w80 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1080_weight(
                                        ps_g,
                                        c2,
                                        nc2,
                                        apb,
                                        jpa,
                                        Some(sv),
                                        Some(vz),
                                        Some(z4),
                                        s_acc,
                                    );
                                    for &z24_log in
                                        &[None, Some(0.720), Some(0.73689), Some(0.7495)]
                                    {
                                        let w90 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1090_weight(
                                            ps_g,
                                            c2,
                                            nc2,
                                            apb,
                                            jpa,
                                            Some(sv),
                                            Some(vz),
                                            Some(z4),
                                            s_acc,
                                            z24_log,
                                            Some((0.85, 0.90)),
                                        );
                                        assert!(
                                            w90 >= 0.25 - 1e-12 && w90 <= w80 + 1e-12,
                                            "V10.9.0 monotonicity breached: w90={w90} vs w80={w80}"
                                        );
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        // 2. Exact 12-decimal `O75_SACC100` (`RAMP_03(0.726, 0.0018)`) & `SC_DUAL_IGNITION` branch vectors:
        let eval_b75 = |z24_l: f64, z6_h: f64, z24_h: f64, sa: f64| -> f64 {
            sleeve_b_ps_lmsw_jkl_elpo_jpa_v1090_weight(
                0.18,
                0.12,
                Some(0.08),
                Some(400.0),
                Some(4.0),
                Some(20.0),
                Some(0.0),
                Some(6.0),
                Some(sa),
                Some(z24_l),
                Some((z6_h, z24_h)),
            )
        };
        assert!((eval_b75(0.7250, 0.85, 0.90, 40.0) - 0.5562).abs() < 1e-12); // Case A: below cut
        assert!((eval_b75(0.73689, 0.85, 0.90, 40.0) - 0.5557).abs() < 1e-12); // Case B: half-ramp (-5bp)
        assert!((eval_b75(0.7495, 0.85, 0.90, 40.0) - 0.5552).abs() < 1e-12); // Case C: full-ramp (-10bp)
        assert!((eval_b75(0.7495, 0.85, 0.90, 8.0) - 0.5562).abs() < 1e-12); // Case D: z24_orth = 0.84 > 0.82
        assert!((eval_b75(0.7495, 1.05, 0.90, 40.0) - 0.5562).abs() < 1e-12); // Case E: z6_burst = 0.3005 > 0.24
        assert!((eval_b75(0.7495, 0.85, 0.90, 125.0) - 0.5562).abs() < 1e-12); // Case F: s_acc = 125 > 100 spared!

        assert_eq!(
            sleeve_c_v1090_risk_weight(15.0, Some((1.20, 1.80, 0.45)), Some(85.0), Some(12.0)),
            0.1200
        );
        assert_eq!(
            sleeve_c_v1090_risk_weight(7.5, Some((-0.50, -1.10, -0.80)), Some(180.0), Some(32.0)),
            0.1200
        );
        assert_eq!(
            sleeve_c_v1090_risk_weight(9.5, Some((-0.50, -1.10, -0.80)), Some(180.0), Some(32.0)),
            0.4500
        );

        // 3. All 6 invariances on `compute_v1090_z6_z24_1h_map`:
        let tc = 1_760_097_600_i64;
        let hours = 30_usize;
        let mut b1h = Vec::with_capacity(hours);
        let mut b15 = Vec::with_capacity(hours * 4);
        let mut b5 = Vec::with_capacity(hours * 12);
        let mut b15_opn = Vec::with_capacity(hours * 4);
        let mut b15_025 = Vec::with_capacity(hours * 4);
        let mut b15_100 = Vec::with_capacity(hours * 4);
        let mut b15_inv = Vec::with_capacity(hours * 4);
        for h in 0..hours {
            let t_hr = tc - ((hours - h) as i64) * 3_600;
            let c_hr = 62.0 * (1.0 + 0.003 * ((h as f64 * 0.27).sin()) + 0.0005 * (h as f64));
            let mut h_hr = f64::NEG_INFINITY;
            let mut l_hr = f64::INFINITY;
            for q in 0..4 {
                let t15 = t_hr + (q as i64) * 900;
                let c15 = if q == 3 {
                    c_hr
                } else {
                    c_hr * (1.0 + 0.0006 * ((q as f64) - 1.5))
                };
                let bar = HlCandleBar {
                    open_sec: t15,
                    open: c15 * 0.999,
                    high: c15 * 1.006,
                    low: c15 * 0.994,
                    close: c15,
                    volume_usd: 200_000.0,
                    num_trades: 250,
                };
                h_hr = h_hr.max(bar.high);
                l_hr = l_hr.min(bar.low);
                b15.push(bar);
                b15_opn.push(HlCandleBar {
                    open: c15 * 1.045,
                    ..bar
                });
                b15_025.push(HlCandleBar {
                    open: bar.open * 0.25,
                    high: bar.high * 0.25,
                    low: bar.low * 0.25,
                    close: bar.close * 0.25,
                    ..bar
                });
                b15_100.push(HlCandleBar {
                    volume_usd: bar.volume_usd * 100.0,
                    num_trades: bar.num_trades * 100,
                    ..bar
                });
                b15_inv.push(HlCandleBar {
                    open: 1.0 / bar.open,
                    high: 1.0 / bar.low,
                    low: 1.0 / bar.high,
                    close: 1.0 / bar.close,
                    ..bar
                });
                for s in 0..3 {
                    let t5 = t15 + (s as i64) * 300;
                    let c5 = if s == 2 { c15 } else { c15 * 0.9998 };
                    b5.push(HlCandleBar {
                        open_sec: t5,
                        open: c5,
                        high: bar.high,
                        low: bar.low,
                        close: c5,
                        volume_usd: 66_000.0,
                        num_trades: 80,
                    });
                }
            }
            b1h.push(HlCandleBar {
                open_sec: t_hr,
                open: c_hr * 0.998,
                high: h_hr,
                low: l_hr,
                close: c_hr,
                volume_usd: 800_000.0,
                num_trades: 1_000,
            });
        }
        let z15 = compute_v1090_z6_z24_1h_map([("SOL", b15.as_slice())], tc)["SOL"];
        let z1h = compute_v1090_z6_z24_1h_map([("SOL", b1h.as_slice())], tc)["SOL"];
        let z5 = compute_v1090_z6_z24_1h_map([("SOL", b5.as_slice())], tc)["SOL"];
        let zopn = compute_v1090_z6_z24_1h_map([("SOL", b15_opn.as_slice())], tc)["SOL"];
        let z025 = compute_v1090_z6_z24_1h_map([("SOL", b15_025.as_slice())], tc)["SOL"];
        let z100 = compute_v1090_z6_z24_1h_map([("SOL", b15_100.as_slice())], tc)["SOL"];
        let zinv = compute_v1090_z6_z24_1h_map([("SOL", b15_inv.as_slice())], tc)["SOL"];
        assert_eq!(z15, z1h, ":00Z 15m vs 1h must be bit-exact 0.0");
        assert_eq!(z15, z5, ":00Z 15m vs 5m must be bit-exact 0.0");
        assert_eq!(z15, zopn, "open-free invariance must be bit-exact 0.0");
        assert_eq!(z15, z100, "100x(V,N) invariance must be bit-exact 0.0");
        assert!((z15.0 .0 - z025.0 .0).abs() < 1e-12 && (z15.1 .0 - z025.1 .0).abs() < 1e-12);
        assert!((z15.0 .0 - zinv.0 .1).abs() < 1e-12 && (z15.1 .0 - zinv.1 .1).abs() < 1e-12);

        // 4. `36 / 36` (`18/18` CS18 `[w_L_NR, w_S_NR, wc_eff]`) `12`-decimal golden fixture parity
        //    (`diff == 0.000000000000` across `M1d3, M5d4, M2e2, M3d4, 12f3`!):
        let fixture_path = archive_fixture("v1042_tc_ref_fixture.json");
        if fixture_path.exists() {
            let raw = std::fs::read_to_string(fixture_path).expect("read v1042 fixture");
            let doc: serde_json::Value = serde_json::from_str(&raw).expect("parse v1042 fixture");
            let tc_ref = doc["tc"].as_i64().unwrap();
            let mut bars_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut fh_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            for &coin in HL_PERP_UNIVERSE {
                let rows = doc["coins"][coin].as_array().unwrap();
                let bars: VecDeque<HlCandleBar> = rows
                    .iter()
                    .map(|r| HlCandleBar {
                        open_sec: r[0].as_i64().unwrap(),
                        open: r[1].as_f64().unwrap(),
                        high: r[2].as_f64().unwrap(),
                        low: r[3].as_f64().unwrap(),
                        close: r[4].as_f64().unwrap(),
                        volume_usd: r[5].as_f64().unwrap(),
                        num_trades: r[6].as_u64().unwrap(),
                    })
                    .collect();
                bars_map.insert(coin.to_string(), bars);
                let fh_rows = doc["fh"][coin].as_array().unwrap();
                let fh: Vec<(i64, f64)> = fh_rows
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                fh_map.insert(coin.to_string(), fh);
            }
            let apb_m = compute_elpo12_n91_aoib_pbd_beta4_72h_from_deques(&bars_map, tc_ref);
            let jpa_m = compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_70h_exc_from_deques(
                &bars_map, &fh_map, tc_ref,
            );
            let sv_m = compute_v1042_s_add_72h_from_deques(&bars_map, &fh_map, tc_ref);
            let vz_m = compute_v1050_v_whip_z12_24h_from_deques(&bars_map, tc_ref);
            let z4_m = compute_v1070_z4_72h_from_deques(&bars_map, tc_ref);
            let sa_m = compute_v1080_s_acc_72h_from_deques(&bars_map, tc_ref);
            let sc_m = compute_v1080_sc_ign_72h_from_map(&fh_map, tc_ref);
            let zz_m = compute_v1090_z6_z24_1h_from_deques(&bars_map, tc_ref);

            let expected_v1090: &[(&str, f64, f64, f64)] = &[
                ("BTC", 0.5562, 0.5560, 0.4500),
                ("ETH", 0.5562, 0.5087, 0.4500),
                ("SOL", 0.5562, 0.5559, 0.4500),
                ("HYPE", 1.3548, 1.3543, 0.4500),
                ("XRP", 0.5562, 0.5087, 0.4500),
                ("DOGE", 0.5562, 0.5557, 0.4500),
                ("SUI", 0.5562, 0.5550, 0.4500),
                ("NEAR", 0.2780, 0.2780, 0.4500),
                ("AVAX", 0.5562, 0.5560, 0.4500),
                ("LINK", 0.5562, 0.5560, 0.4500),
                ("ADA", 0.5562, 0.5087, 0.4500),
                ("AAVE", 0.5562, 0.5560, 0.4500),
                ("ENA", 1.3547, 1.1919, 0.4500),
                ("ARB", 0.5072, 0.4465, 0.4500),
                ("BNB", 0.5562, 0.5560, 0.4500),
                ("ZEC", 0.2780, 0.2673, 0.4500),
                ("PUMP", 0.5562, 0.5559, 0.4500),
                ("kPEPE", 0.5562, 0.5087, 0.4500),
            ];
            for &(coin, exp_wl, exp_ws, exp_wc) in expected_v1090 {
                let c_15 = closed_prefix(&bars_map[coin], tc_ref - 900);
                let (ps_g, c2, nc2) = coin_ps_lmsw_jkl_24h(&c_15);
                let (ema24, _) = ema_pair_15m(&c_15);
                let atr15 = compute_trimmed_atr_15m(&c_15);
                let cur_cl = c_15.last().unwrap().close;
                let z24_log = (cur_cl.max(1e-12) / ema24.max(1e-12)).ln().abs()
                    / (atr15 * 96.0_f64.sqrt()).max(1e-6);
                let apb = apb_m.get(coin).copied();
                let jpa = jpa_m.get(coin).copied();
                let (sv_p, sv_m_v) = sv_m[coin];
                let (vz_p, vz_m_v) = vz_m[coin];
                let (z4_p, z4_m_v) = z4_m[coin];
                let (sa_p, sa_m_v) = sa_m[coin];
                let ((z6_p, z6_m_v), (z24h_p, z24h_m_v)) = zz_m[coin];
                let got_wl = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1090_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb,
                    jpa,
                    Some(sv_p),
                    Some(vz_p),
                    Some(z4_p),
                    Some(sa_p),
                    Some(z24_log),
                    Some((z6_p, z24h_p)),
                );
                let got_ws = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1090_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb,
                    jpa,
                    Some(sv_m_v),
                    Some(vz_m_v),
                    Some(z4_m_v),
                    Some(sa_m_v),
                    Some(z24_log),
                    Some((z6_m_v, z24h_m_v)),
                );
                let wc72_s = (sv_m_v + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF * vz_m_v).max(0.0);
                let got_wc = sleeve_c_v1090_risk_weight(
                    40.0,
                    sc_m.get(coin).copied(),
                    Some(sa_p),
                    Some(wc72_s),
                );
                assert!(
                    (got_wl - exp_wl).abs() < 1e-12
                        && (got_ws - exp_ws).abs() < 1e-12
                        && (got_wc - exp_wc).abs() < 1e-12,
                    "V10.9.0 CS18 golden mismatch on {coin}: got ({got_wl:.12}, {got_ws:.12}, {got_wc:.12}), exp ({exp_wl:.12}, {exp_ws:.12}, {exp_wc:.12})"
                );
            }
        }
    }

    #[test]
    fn v10_10_0_sleeve_b_five_leg_invariances_ratchets_and_cs18_golden_fixture() {
        // 1. Strict `0.25 <= w1010 <= w1090` (`kup == 0.00`) across full 5-leg entry grid:
        for ps in [-0.40, 0.05, 0.45] {
            for c2 in [-0.25, 0.25] {
                for sv in [20.0, 48.0, 75.0] {
                    for z4 in [1.5, 5.0, 28.0] {
                        for sa in [-25.0, 45.0, 95.0, 130.0] {
                            for zl in [0.60, 0.727, 0.745, 0.78] {
                                for &(wso, wsa) in &[(0.04, 0.30), (0.12, 0.365), (0.18, 0.42)] {
                                    let zz = Some((zl + 0.10, 0.50));
                                    let w90 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1090_weight(
                                        ps,
                                        c2,
                                        Some(0.01),
                                        Some(400.0),
                                        Some(3.0),
                                        Some(sv),
                                        Some(4.0),
                                        Some(z4),
                                        Some(sa),
                                        Some(zl),
                                        zz,
                                    );
                                    let w10 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1010_weight(
                                        ps,
                                        c2,
                                        Some(0.01),
                                        Some(400.0),
                                        Some(3.0),
                                        Some(sv),
                                        Some(4.0),
                                        Some(z4),
                                        Some(sa),
                                        Some(zl),
                                        zz,
                                        Some((wso, wsa)),
                                    );
                                    assert!(
                                        w10 >= 0.25 - 1e-12 && w10 <= w90 + 1e-12,
                                        "V10.10.0 monotonicity breached: w10={w10} vs w90={w90}"
                                    );
                                }
                            }
                        }
                    }
                }
            }
        }

        // 2. `:00Z` (`5m == 15m == 1h`, `open`-free), `0.25x P`, `100x (V, N)` & `(P -> 1/P, s -> -s)`
        //    invariance of `compute_v1010_wick_supply_orth_24h_map`:
        let tc = 1_797_656_400_i64;
        let mut b1h = Vec::new();
        let mut b15 = Vec::new();
        let mut b5 = Vec::new();
        let mut b15_025 = Vec::new();
        let mut b15_100vn = Vec::new();
        let mut b15_inv = Vec::new();
        for k in (0..25_i64).rev() {
            let t0 = tc - (k + 1) * 3_600;
            let cl = 100.0 * (1.0 + 0.0035 * ((k as f64) * 0.41).sin());
            let hi = cl * (1.004 + 0.0015 * ((k as f64) * 0.7).cos().abs());
            let lo = cl * (0.996 - 0.0012 * ((k as f64) * 0.5).sin().abs());
            b1h.push(HlCandleBar {
                open_sec: t0,
                open: cl * 1.02,
                high: hi,
                low: lo,
                close: cl,
                volume_usd: 500_000.0,
                num_trades: 400,
            });
            for q in 0..4_i64 {
                let c_q = if q == 3 { cl } else { (hi + lo) * 0.5 };
                let h_q = if q == 1 { hi } else { c_q.max(cl) };
                let l_q = if q == 2 { lo } else { c_q.min(cl) };
                let ts15 = t0 + q * 900;
                b15.push(HlCandleBar {
                    open_sec: ts15,
                    open: cl * 0.97,
                    high: h_q,
                    low: l_q,
                    close: c_q,
                    volume_usd: 125_000.0,
                    num_trades: 100,
                });
                b15_025.push(HlCandleBar {
                    open_sec: ts15,
                    open: cl * 0.25,
                    high: h_q * 0.25,
                    low: l_q * 0.25,
                    close: c_q * 0.25,
                    volume_usd: 125_000.0,
                    num_trades: 100,
                });
                b15_100vn.push(HlCandleBar {
                    open_sec: ts15,
                    open: cl,
                    high: h_q,
                    low: l_q,
                    close: c_q,
                    volume_usd: 12_500_000.0,
                    num_trades: 10_000,
                });
                b15_inv.push(HlCandleBar {
                    open_sec: ts15,
                    open: 1.0 / cl,
                    high: 1.0 / l_q,
                    low: 1.0 / h_q,
                    close: 1.0 / c_q,
                    volume_usd: 125_000.0,
                    num_trades: 100,
                });
            }
            for q in 0..12_i64 {
                let c_q = if q == 11 { cl } else { (hi + lo) * 0.5 };
                let h_q = if q == 3 { hi } else { c_q.max(cl) };
                let l_q = if q == 7 { lo } else { c_q.min(cl) };
                b5.push(HlCandleBar {
                    open_sec: t0 + q * 300,
                    open: cl * 1.04,
                    high: h_q,
                    low: l_q,
                    close: c_q,
                    volume_usd: 40_000.0,
                    num_trades: 30,
                });
            }
        }
        let ws1h = compute_v1010_wick_supply_orth_24h_map([("ETH", b1h.as_slice())], tc)["ETH"];
        let ws15 = compute_v1010_wick_supply_orth_24h_map([("ETH", b15.as_slice())], tc)["ETH"];
        let ws5 = compute_v1010_wick_supply_orth_24h_map([("ETH", b5.as_slice())], tc)["ETH"];
        let ws025 =
            compute_v1010_wick_supply_orth_24h_map([("ETH", b15_025.as_slice())], tc)["ETH"];
        let ws100 =
            compute_v1010_wick_supply_orth_24h_map([("ETH", b15_100vn.as_slice())], tc)["ETH"];
        let wsinv =
            compute_v1010_wick_supply_orth_24h_map([("ETH", b15_inv.as_slice())], tc)["ETH"];
        assert!((ws1h.0 .0 - ws15.0 .0).abs() < 1e-12 && (ws1h.0 .1 - ws15.0 .1).abs() < 1e-12);
        assert!((ws15.0 .0 - ws5.0 .0).abs() < 1e-12 && (ws15.1 .1 - ws5.1 .1).abs() < 1e-12);
        assert!((ws15.0 .0 - ws025.0 .0).abs() < 1e-12 && (ws15.0 .1 - ws025.0 .1).abs() < 1e-12);
        assert!((ws15.0 .0 - ws100.0 .0).abs() < 1e-12 && (ws15.0 .1 - ws100.0 .1).abs() < 1e-12);
        assert!((ws15.0 .0 - wsinv.1 .0).abs() < 1e-12 && (ws15.0 .1 - wsinv.1 .1).abs() < 1e-12);
        assert!((ws15.1 .0 - wsinv.0 .0).abs() < 1e-12 && (ws15.1 .1 - wsinv.0 .1).abs() < 1e-12);

        // 3. `54 / 54` (`18/18` CS18 `[w_L, w_S, w_C]`) `12`-decimal golden fixture parity
        //    (`52/54` identical to V10.9.0 + `DOGE w_S: 0.5557 -> 0.5556`, `SUI w_S: 0.5550 -> 0.5547`):
        let fixture_path = archive_fixture("v1042_tc_ref_fixture.json");
        if fixture_path.exists() {
            let raw = std::fs::read_to_string(fixture_path).expect("read v1042 fixture");
            let doc: serde_json::Value = serde_json::from_str(&raw).expect("parse v1042 fixture");
            let tc_ref = doc["tc"].as_i64().unwrap();
            let mut bars_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut fh_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            for &coin in HL_PERP_UNIVERSE {
                let rows = doc["coins"][coin].as_array().unwrap();
                let bars: VecDeque<HlCandleBar> = rows
                    .iter()
                    .map(|r| HlCandleBar {
                        open_sec: r[0].as_i64().unwrap(),
                        open: r[1].as_f64().unwrap(),
                        high: r[2].as_f64().unwrap(),
                        low: r[3].as_f64().unwrap(),
                        close: r[4].as_f64().unwrap(),
                        volume_usd: r[5].as_f64().unwrap(),
                        num_trades: r[6].as_u64().unwrap(),
                    })
                    .collect();
                bars_map.insert(coin.to_string(), bars);
                let fh_rows = doc["fh"][coin].as_array().unwrap();
                let fh: Vec<(i64, f64)> = fh_rows
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                fh_map.insert(coin.to_string(), fh);
            }
            let apb_m = compute_elpo12_n91_aoib_pbd_beta4_72h_from_deques(&bars_map, tc_ref);
            let jpa_m = compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_70h_exc_from_deques(
                &bars_map, &fh_map, tc_ref,
            );
            let sv_m = compute_v1042_s_add_72h_from_deques(&bars_map, &fh_map, tc_ref);
            let vz_m = compute_v1050_v_whip_z12_24h_from_deques(&bars_map, tc_ref);
            let z4_m = compute_v1070_z4_72h_from_deques(&bars_map, tc_ref);
            let sa_m = compute_v1080_s_acc_72h_from_deques(&bars_map, tc_ref);
            let sc_m = compute_v1080_sc_ign_72h_from_map(&fh_map, tc_ref);
            let zz_m = compute_v1090_z6_z24_1h_from_deques(&bars_map, tc_ref);
            let ws_m = compute_v1010_wick_supply_orth_24h_from_deques(&bars_map, tc_ref);

            let expected_v1010: &[(&str, f64, f64, f64)] = &[
                ("BTC", 0.5562, 0.5560, 0.4500),
                ("ETH", 0.5562, 0.5087, 0.4500),
                ("SOL", 0.5562, 0.5559, 0.4500),
                ("HYPE", 1.3548, 1.3543, 0.4500),
                ("XRP", 0.5562, 0.5087, 0.4500),
                ("DOGE", 0.5562, 0.5556, 0.4500),
                ("SUI", 0.5562, 0.5547, 0.4500),
                ("NEAR", 0.2780, 0.2780, 0.4500),
                ("AVAX", 0.5562, 0.5560, 0.4500),
                ("LINK", 0.5562, 0.5560, 0.4500),
                ("ADA", 0.5562, 0.5087, 0.4500),
                ("AAVE", 0.5562, 0.5560, 0.4500),
                ("ENA", 1.3547, 1.1919, 0.4500),
                ("ARB", 0.5072, 0.4465, 0.4500),
                ("BNB", 0.5562, 0.5560, 0.4500),
                ("ZEC", 0.2780, 0.2673, 0.4500),
                ("PUMP", 0.5562, 0.5559, 0.4500),
                ("kPEPE", 0.5562, 0.5087, 0.4500),
            ];
            for &(coin, exp_wl, exp_ws, exp_wc) in expected_v1010 {
                let c_15 = closed_prefix(&bars_map[coin], tc_ref - 900);
                let (ps_g, c2, nc2) = coin_ps_lmsw_jkl_24h(&c_15);
                let (ema24, _) = ema_pair_15m(&c_15);
                let atr15 = compute_trimmed_atr_15m(&c_15);
                let cur_cl = c_15.last().unwrap().close;
                let z24_log = (cur_cl.max(1e-12) / ema24.max(1e-12)).ln().abs()
                    / (atr15 * 96.0_f64.sqrt()).max(1e-6);
                let apb = apb_m.get(coin).copied();
                let jpa = jpa_m.get(coin).copied();
                let (sv_p, sv_m_v) = sv_m[coin];
                let (vz_p, vz_m_v) = vz_m[coin];
                let (z4_p, z4_m_v) = z4_m[coin];
                let (sa_p, sa_m_v) = sa_m[coin];
                let ((z6_p, z6_m_v), (z24h_p, z24h_m_v)) = zz_m[coin];
                let (ws_l, ws_s) = ws_m[coin];
                let got_wl = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1010_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb,
                    jpa,
                    Some(sv_p),
                    Some(vz_p),
                    Some(z4_p),
                    Some(sa_p),
                    Some(z24_log),
                    Some((z6_p, z24h_p)),
                    Some(ws_l),
                );
                let got_ws = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1010_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb,
                    jpa,
                    Some(sv_m_v),
                    Some(vz_m_v),
                    Some(z4_m_v),
                    Some(sa_m_v),
                    Some(z24_log),
                    Some((z6_m_v, z24h_m_v)),
                    Some(ws_s),
                );
                let wc72_s = (sv_m_v + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF * vz_m_v).max(0.0);
                let got_wc = sleeve_c_v1090_risk_weight(
                    40.0,
                    sc_m.get(coin).copied(),
                    Some(sa_p),
                    Some(wc72_s),
                );
                assert!(
                    (got_wl - exp_wl).abs() < 1e-12
                        && (got_ws - exp_ws).abs() < 1e-12
                        && (got_wc - exp_wc).abs() < 1e-12,
                    "V10.10.0 CS18 golden mismatch on {coin}: got ({got_wl:.12}, {got_ws:.12}, {got_wc:.12}), exp ({exp_wl:.12}, {exp_ws:.12}, {exp_wc:.12})"
                );
            }
        }
    }

    #[test]
    fn v10_11_0_sleeve_b_five_leg_invariances_ratchets_and_cs18_golden_fixture() {
        // 1. Strict `0.25 <= w1011 <= w1010 <= w1090` (`kup == 0.00`) across full entry grid:
        for ps in [-0.40, 0.05, 0.45] {
            for c2 in [-0.25, 0.25] {
                for sv in [20.0, 48.0, 75.0] {
                    for z4 in [1.5, 5.0, 28.0] {
                        for sa in [-25.0, 45.0, 95.0, 130.0] {
                            for zl in [0.60, 0.727, 0.78] {
                                for vro in [0.82, 0.96, 1.03, 1.25] {
                                    let zz = Some((zl + 0.10, 0.50));
                                    let w10 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1010_weight(
                                        ps,
                                        c2,
                                        Some(0.01),
                                        Some(400.0),
                                        Some(3.0),
                                        Some(sv),
                                        Some(4.0),
                                        Some(z4),
                                        Some(sa),
                                        Some(zl),
                                        zz,
                                        Some((0.12, 0.365)),
                                    );
                                    let w11 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1011_weight(
                                        ps,
                                        c2,
                                        Some(0.01),
                                        Some(400.0),
                                        Some(3.0),
                                        Some(sv),
                                        Some(4.0),
                                        Some(z4),
                                        Some(sa),
                                        Some(zl),
                                        zz,
                                        Some((0.12, 0.365)),
                                        Some(vro),
                                    );
                                    assert!(
                                        w11 >= 0.25 - 1e-12 && w11 <= w10 + 1e-12,
                                        "V10.11.0 monotonicity breached: w11={w11} vs w10={w10}"
                                    );
                                    if vro <= HL_SLEEVE_B_V1011_VR6_ORTH_CUT {
                                        assert!((w11 - w10).abs() < 1e-12);
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        // 2. `:00Z` (`5m == 15m == 1h`, `open`-free), `0.25x P`, `100x (V, N)` & `(P -> 1/P, s -> -s)`
        //    invariance of `compute_v1011_vr6_clv_24h_map` and `compute_v1011_clv_orth3`:
        let tc = 1_797_656_400_i64;
        let mut b1h = Vec::new();
        let mut b15 = Vec::new();
        let mut b5 = Vec::new();
        let mut b15_025 = Vec::new();
        let mut b15_100vn = Vec::new();
        let mut b15_inv = Vec::new();
        for k in (0..25_i64).rev() {
            let t0 = tc - (k + 1) * 3_600;
            let cl = 100.0 * (1.0 + 0.0035 * ((k as f64) * 0.41).sin());
            let hi = cl * (1.004 + 0.0015 * ((k as f64) * 0.7).cos().abs());
            let lo = cl * (0.996 - 0.0012 * ((k as f64) * 0.5).sin().abs());
            b1h.push(HlCandleBar {
                open_sec: t0,
                open: cl * 1.02,
                high: hi,
                low: lo,
                close: cl,
                volume_usd: 500_000.0,
                num_trades: 400,
            });
            for q in 0..4_i64 {
                let c_q = if q == 3 { cl } else { (hi + lo) * 0.5 };
                let h_q = if q == 1 { hi } else { c_q.max(cl) };
                let l_q = if q == 2 { lo } else { c_q.min(cl) };
                let ts15 = t0 + q * 900;
                b15.push(HlCandleBar {
                    open_sec: ts15,
                    open: cl * 0.97,
                    high: h_q,
                    low: l_q,
                    close: c_q,
                    volume_usd: 125_000.0,
                    num_trades: 100,
                });
                b15_025.push(HlCandleBar {
                    open_sec: ts15,
                    open: cl * 0.25,
                    high: h_q * 0.25,
                    low: l_q * 0.25,
                    close: c_q * 0.25,
                    volume_usd: 125_000.0,
                    num_trades: 100,
                });
                b15_100vn.push(HlCandleBar {
                    open_sec: ts15,
                    open: cl,
                    high: h_q,
                    low: l_q,
                    close: c_q,
                    volume_usd: 12_500_000.0,
                    num_trades: 10_000,
                });
                b15_inv.push(HlCandleBar {
                    open_sec: ts15,
                    open: 1.0 / cl,
                    high: 1.0 / l_q,
                    low: 1.0 / h_q,
                    close: 1.0 / c_q,
                    volume_usd: 125_000.0,
                    num_trades: 100,
                });
            }
            for q in 0..12_i64 {
                let c_q = if q == 11 { cl } else { (hi + lo) * 0.5 };
                let h_q = if q == 3 { hi } else { c_q.max(cl) };
                let l_q = if q == 7 { lo } else { c_q.min(cl) };
                b5.push(HlCandleBar {
                    open_sec: t0 + q * 300,
                    open: cl * 1.04,
                    high: h_q,
                    low: l_q,
                    close: c_q,
                    volume_usd: 40_000.0,
                    num_trades: 30,
                });
            }
        }
        let m1h = compute_v1011_vr6_clv_24h_map([("ETH", b1h.as_slice())], tc)["ETH"];
        let m15 = compute_v1011_vr6_clv_24h_map([("ETH", b15.as_slice())], tc)["ETH"];
        let m5 = compute_v1011_vr6_clv_24h_map([("ETH", b5.as_slice())], tc)["ETH"];
        let m025 = compute_v1011_vr6_clv_24h_map([("ETH", b15_025.as_slice())], tc)["ETH"];
        let m100 = compute_v1011_vr6_clv_24h_map([("ETH", b15_100vn.as_slice())], tc)["ETH"];
        let minv = compute_v1011_vr6_clv_24h_map([("ETH", b15_inv.as_slice())], tc)["ETH"];
        assert!((m1h.0 - m15.0).abs() < 1e-12 && (m1h.1 - m15.1).abs() < 1e-12);
        assert!((m15.0 - m5.0).abs() < 1e-12 && (m15.1 - m5.1).abs() < 1e-12);
        assert!((m15.0 - m025.0).abs() < 1e-12 && (m15.1 - m025.1).abs() < 1e-12);
        assert!((m15.0 - m100.0).abs() < 1e-12 && (m15.1 - m100.1).abs() < 1e-12);
        assert!((m15.0 - minv.0).abs() < 1e-12 && (m15.1 - minv.1).abs() < 1e-12);
        let (cl15, cs15) = m15.2.unwrap();
        let (cl1h, cs1h) = m1h.2.unwrap();
        let (clinv, csinv) = minv.2.unwrap();
        assert!((cl15 - cl1h).abs() < 1e-12 && (cs15 - cs1h).abs() < 1e-12);
        assert!((cl15 - csinv).abs() < 1e-12 && (cs15 - clinv).abs() < 1e-12);
        let co3_l = compute_v1011_clv_orth3(cl15, 0.28, 0.42, 65.0);
        let co3_s_inv = compute_v1011_clv_orth3(csinv, 0.28, 0.42, 65.0);
        assert!((co3_l - co3_s_inv).abs() < 1e-12);

        // 3. `54 / 54` (`18/18` CS18 `[w_L, w_S, w_C]`) + `18/18` `vr6_24`, `vr6_orth`, `clv_l/s`,
        //    and `co3_l/s` `11..12`-decimal golden fixture parity against
        //    `v1011_bars150h_fixture.json` (`150h` full-window CS18 reference):
        let f_v11 = archive_fixture("v1011_bars150h_fixture.json");
        if f_v11.exists() {
            let doc: serde_json::Value =
                serde_json::from_str(&std::fs::read_to_string(f_v11).unwrap()).unwrap();
            let ref11 = &doc;
            let tc_ref = doc["tc"].as_i64().unwrap();
            let mut bars_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut fh_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            for &coin in HL_PERP_UNIVERSE {
                let bars: VecDeque<HlCandleBar> = doc["coins"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| HlCandleBar {
                        open_sec: r[0].as_i64().unwrap(),
                        open: r[1].as_f64().unwrap(),
                        high: r[2].as_f64().unwrap(),
                        low: r[3].as_f64().unwrap(),
                        close: r[4].as_f64().unwrap(),
                        volume_usd: r[5].as_f64().unwrap(),
                        num_trades: r[6].as_u64().unwrap(),
                    })
                    .collect();
                bars_map.insert(coin.to_string(), bars);
                let fh: Vec<(i64, f64)> = doc["fh"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                fh_map.insert(coin.to_string(), fh);
            }
            let apb_m = compute_elpo12_n91_aoib_pbd_beta4_72h_from_deques(&bars_map, tc_ref);
            let jpa_m = compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_70h_exc_from_deques(
                &bars_map, &fh_map, tc_ref,
            );
            let sv_m = compute_v1042_s_add_72h_from_deques(&bars_map, &fh_map, tc_ref);
            let vz_m = compute_v1050_v_whip_z12_24h_from_deques(&bars_map, tc_ref);
            let z4_m = compute_v1070_z4_72h_from_deques(&bars_map, tc_ref);
            let sa_m = compute_v1080_s_acc_72h_from_deques(&bars_map, tc_ref);
            let sc_m = compute_v1080_sc_ign_72h_from_map(&fh_map, tc_ref);
            let zz_m = compute_v1090_z6_z24_1h_from_deques(&bars_map, tc_ref);
            let ws_m = compute_v1010_wick_supply_orth_24h_from_deques(&bars_map, tc_ref);
            let vc_m = compute_v1011_vr6_clv_24h_from_deques(&bars_map, tc_ref);

            for &coin in HL_PERP_UNIVERSE {
                let exp = &ref11["expected"][coin];
                let (vr24, vro, clv_opt) = vc_m[coin];
                let (clv_l, clv_s) = clv_opt.unwrap();
                let (ws_l, ws_s) = ws_m[coin];
                let ((z6_p, z6_m_v), (z24h_p, z24h_m_v)) = zz_m[coin];
                let (sa_p, sa_m_v) = sa_m[coin];
                let co3_l = compute_v1011_clv_orth3(clv_l, ws_l.1, z24h_p, sa_p);
                let co3_s = compute_v1011_clv_orth3(clv_s, ws_s.1, z24h_m_v, sa_m_v);
                assert!(
                    (vr24 - exp["vr6_24"].as_f64().unwrap()).abs() < 1e-11
                        && (vro - exp["vr6_orth"].as_f64().unwrap()).abs() < 1e-11
                        && (clv_l - exp["clv_l"].as_f64().unwrap()).abs() < 1e-11
                        && (clv_s - exp["clv_s"].as_f64().unwrap()).abs() < 1e-11
                        && (co3_l - exp["co3_l"].as_f64().unwrap()).abs() < 1e-11
                        && (co3_s - exp["co3_s"].as_f64().unwrap()).abs() < 1e-11,
                    "V10.11.0 feature mismatch on {coin}"
                );

                let c_15 = closed_prefix(&bars_map[coin], tc_ref - 900);
                let (ps_g, c2, nc2) = coin_ps_lmsw_jkl_24h(&c_15);
                let (ema24, _) = ema_pair_15m(&c_15);
                let atr15 = compute_trimmed_atr_15m(&c_15);
                let cur_cl = c_15.last().unwrap().close;
                let z24_log = (cur_cl.max(1e-12) / ema24.max(1e-12)).ln().abs()
                    / (atr15 * 96.0_f64.sqrt()).max(1e-6);
                let apb = apb_m.get(coin).copied();
                let jpa = jpa_m.get(coin).copied();
                let (sv_p, sv_m_v) = sv_m[coin];
                let (vz_p, vz_m_v) = vz_m[coin];
                let (z4_p, z4_m_v) = z4_m[coin];
                let got_wl = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1011_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb,
                    jpa,
                    Some(sv_p),
                    Some(vz_p),
                    Some(z4_p),
                    Some(sa_p),
                    Some(z24_log),
                    Some((z6_p, z24h_p)),
                    Some(ws_l),
                    Some(vro),
                );
                let got_ws = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1011_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb,
                    jpa,
                    Some(sv_m_v),
                    Some(vz_m_v),
                    Some(z4_m_v),
                    Some(sa_m_v),
                    Some(z24_log),
                    Some((z6_m_v, z24h_m_v)),
                    Some(ws_s),
                    Some(vro),
                );
                let wc72_s = (sv_m_v + HL_SLEEVE_B_V1050_VWHIP_COMB_COEFF * vz_m_v).max(0.0);
                let got_wc = sleeve_c_v1090_risk_weight(
                    40.0,
                    sc_m.get(coin).copied(),
                    Some(sa_p),
                    Some(wc72_s),
                );
                assert!(
                    (got_wl - exp["w_L"].as_f64().unwrap()).abs() < 1e-12
                        && (got_ws - exp["w_S"].as_f64().unwrap()).abs() < 1e-12
                        && (got_wc - exp["w_C"].as_f64().unwrap()).abs() < 1e-12,
                    "V10.11.0 CS18 golden weight mismatch on {coin}: got ({got_wl:.12}, {got_ws:.12}, {got_wc:.12})"
                );
            }
        }
    }

    #[test]
    fn v1012_o1_golden_fixture_and_invariances() {
        let tc = 1_760_092_800_i64; // exact :00:00Z checkpoint (`73h` composite blocks)
        let mut bars_15m = Vec::new();
        let mut bars_5m = Vec::new();
        let mut bars_1h = Vec::new();
        for h in 0..73_i64 {
            let h_open = tc - (73 - h) * 3_600;
            let base = 100.0 + (h as f64) * 0.25 + ((h as f64) * 0.37).sin() * 1.4;
            let mut h_hi = f64::NEG_INFINITY;
            let mut h_lo = f64::INFINITY;
            let mut h_cl = base;
            for q in 0..4_i64 {
                let q_open = h_open + q * 900;
                let c15 = base + ((q - 1) as f64) * 0.19;
                let hi15 = c15 + 0.55 + (q as f64) * 0.08;
                let lo15 = c15 - 0.48 - ((3 - q) as f64) * 0.06;
                h_hi = h_hi.max(hi15);
                h_lo = h_lo.min(lo15);
                h_cl = c15;
                bars_15m.push(HlCandleBar {
                    open_sec: q_open,
                    open: c15 * 0.994,
                    high: hi15,
                    low: lo15,
                    close: c15,
                    volume_usd: 420_000.0,
                    num_trades: 950,
                });
                for s in 0..3_i64 {
                    bars_5m.push(HlCandleBar {
                        open_sec: q_open + s * 300,
                        open: c15 * 1.011,
                        high: if s == 1 { hi15 } else { c15 + 0.08 },
                        low: if s == 0 { lo15 } else { c15 - 0.08 },
                        close: if s == 2 { c15 } else { c15 + 0.01 },
                        volume_usd: 140_000.0,
                        num_trades: 310,
                    });
                }
            }
            bars_1h.push(HlCandleBar {
                open_sec: h_open,
                open: base * 1.03,
                high: h_hi,
                low: h_lo,
                close: h_cl,
                volume_usd: 1_680_000.0,
                num_trades: 3_800,
            });
        }

        // 1. `:00Z` `5m == 15m == 1h` clock invariance, `0.25x P` & `100x N` scale invariance,
        //    and `(P -> 1/P, s -> -s)` inversion symmetry:
        let m15 = compute_v1012_vr18_sv72_72h_map([("ETH", bars_15m.as_slice())], tc);
        let m5 = compute_v1012_vr18_sv72_72h_map([("ETH", bars_5m.as_slice())], tc);
        let m1h = compute_v1012_vr18_sv72_72h_map([("ETH", bars_1h.as_slice())], tc);
        let (vr15, (svl15, svs15)) = m15["ETH"];
        let (vr5, (svl5, svs5)) = m5["ETH"];
        let (vr1h, (svl1h, svs1h)) = m1h["ETH"];
        assert!((vr15.unwrap() - vr5.unwrap()).abs() < 1e-12);
        assert!((vr15.unwrap() - vr1h.unwrap()).abs() < 1e-12);
        assert!((svl15 - svl5).abs() < 1e-12 && (svs15 - svs5).abs() < 1e-12);
        assert!((svl15 - svl1h).abs() < 1e-12 && (svs15 - svs1h).abs() < 1e-12);

        let scaled_15m: Vec<HlCandleBar> = bars_15m
            .iter()
            .map(|b| HlCandleBar {
                open_sec: b.open_sec,
                open: b.open * 0.25,
                high: b.high * 0.25,
                low: b.low * 0.25,
                close: b.close * 0.25,
                volume_usd: b.volume_usd * 0.25,
                num_trades: b.num_trades * 100,
            })
            .collect();
        let inv_15m: Vec<HlCandleBar> = bars_15m
            .iter()
            .map(|b| HlCandleBar {
                open_sec: b.open_sec,
                open: 1.0 / b.open,
                high: 1.0 / b.low,
                low: 1.0 / b.high,
                close: 1.0 / b.close,
                volume_usd: b.volume_usd,
                num_trades: b.num_trades,
            })
            .collect();
        let (vr_sc, (svl_sc, svs_sc)) =
            compute_v1012_vr18_sv72_72h_map([("ETH", scaled_15m.as_slice())], tc)["ETH"];
        let (vr_inv, (svl_inv, svs_inv)) =
            compute_v1012_vr18_sv72_72h_map([("ETH", inv_15m.as_slice())], tc)["ETH"];
        assert!((vr15.unwrap() - vr_sc.unwrap()).abs() < 1e-12);
        assert!((svl15 - svl_sc).abs() < 1e-12 && (svs15 - svs_sc).abs() < 1e-12);
        assert!((vr15.unwrap() - vr_inv.unwrap()).abs() < 1e-12);
        assert!((svl15 - svs_inv).abs() < 1e-12 && (svs15 - svl_inv).abs() < 1e-12);

        // 2. Strict `kup == 0.00` monotonicity (`0.25 <= w12 <= w11`):
        for &z4 in &[0.5_f64, 15.0, 31.0, 33.0, 45.0, 160.0] {
            for &vro in &[0.75_f64, 0.96, 1.05, 1.25] {
                let w11 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1011_weight(
                    -0.15,
                    -0.10,
                    Some(0.01),
                    Some(400.0),
                    Some(5.0),
                    Some(35.0),
                    Some(1.0),
                    Some(z4),
                    Some(20.0),
                    Some(0.55),
                    Some((0.20, 0.45)),
                    Some((0.05, 0.25)),
                    Some(vro),
                );
                let w12 = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1012_weight(
                    -0.15,
                    -0.10,
                    Some(0.01),
                    Some(400.0),
                    Some(5.0),
                    Some(35.0),
                    Some(1.0),
                    Some(z4),
                    Some(20.0),
                    Some(0.55),
                    Some((0.20, 0.45)),
                    Some((0.05, 0.25)),
                    Some(vro),
                );
                assert!(
                    (0.25..=w11 + 1e-15).contains(&w12),
                    "V10.12.0 monotonicity breached: w12={w12} vs w11={w11} at z4={z4}"
                );
            }
        }

        // 3. `18/18` CS18 golden fixture + `16/16` helper_vectors `< 1e-12` parity against
        //    `v1012_tc_ref_fixture.json` + `v1011_bars150h_fixture.json`:
        let f_v11 = archive_fixture("v1011_bars150h_fixture.json");
        let f_v12 = archive_fixture("v1012_tc_ref_fixture.json");
        if f_v11.exists() && f_v12.exists() {
            let doc11: serde_json::Value =
                serde_json::from_str(&std::fs::read_to_string(f_v11).unwrap()).unwrap();
            let doc12: serde_json::Value =
                serde_json::from_str(&std::fs::read_to_string(f_v12).unwrap()).unwrap();
            let tc_ref = doc12["tc"].as_i64().unwrap();

            // Verify all 16 helper_vectors:
            let hv = &doc12["helper_vectors"];
            let rmp = |v: f64, c: f64, rf: f64| -> f64 {
                if v <= c {
                    0.0
                } else {
                    ((v - c) / (rf * c.abs()).max(1e-9)).clamp(0.0, 1.0)
                }
            };
            for (k, adv) in [
                ("L1_adv010", 0.10),
                ("L1_adv014", 0.14),
                ("L1_adv020", 0.20),
            ] {
                let got = (0.018
                    - (HL_SLEEVE_B_V1012_RO_STAGE0_K_ATR * 0.005)
                        .min(HL_SLEEVE_B_V1012_RO_STAGE0_MAX_TRIM)
                        * rmp(
                            adv,
                            HL_SLEEVE_B_V1012_RO_STAGE0_ADV_CUT,
                            HL_SLEEVE_B_V1012_RO_STAGE0_ADV_RAMP_FRAC,
                        ))
                .max(HL_SLEEVE_B_V1012_RO_STAGE0_MIN_DIST);
                assert!((got - hv[k].as_f64().unwrap()).abs() < 1e-12, "hv {k}");
            }
            for (k, neg_sa) in [
                ("L2_sacc_neg50", 50.0),
                ("L2_sacc_neg62", 62.0),
                ("L2_sacc_neg75", 75.0),
            ] {
                let got = HL_SLEEVE_B_V1012_RO_STAGE2_D_ADD
                    * rmp(
                        neg_sa,
                        HL_SLEEVE_B_V1012_RO_STAGE2_SACC_CUT,
                        HL_SLEEVE_B_V1012_RO_STAGE2_SACC_RAMP_FRAC,
                    );
                assert!((got - hv[k].as_f64().unwrap()).abs() < 1e-12, "hv {k}");
            }
            for (k, vsc, prg) in [
                ("L3_vsc080_s2700", 0.80, 0.25),
                ("L3_vsc092_s2700", 0.92, 0.25),
                ("L3_vsc092_s3600", 0.92, 0.60),
                ("L3_vsc105_s7200", 1.05, 1.00),
            ] {
                let got = (0.020
                    - HL_SLEEVE_C_V1012_STALL_KS_ATR
                        * prg
                        * rmp(
                            vsc,
                            HL_SLEEVE_C_V1012_STALL_VSC_CUT,
                            HL_SLEEVE_C_V1012_STALL_VSC_RAMP_FRAC,
                        )
                        * 0.006)
                    .max(HL_SLEEVE_B_V1050_FAILED_ORB_BASE_MIN_DIST);
                assert!((got - hv[k].as_f64().unwrap()).abs() < 1e-12, "hv {k}");
            }
            for (k, neg_vr) in [
                ("L5_vro_neg020", 0.20),
                ("L5_vro_neg026", 0.26),
                ("L5_vro_neg032", 0.32),
            ] {
                let got = HL_SLEEVE_B_V1012_STAGE2_VR18_D_ADD
                    * rmp(
                        neg_vr,
                        HL_SLEEVE_B_V1012_STAGE2_VR18_CUT,
                        HL_SLEEVE_B_V1012_STAGE2_VR18_RAMP_FRAC,
                    );
                assert!((got - hv[k].as_f64().unwrap()).abs() < 1e-12, "hv {k}");
            }
            for (k, sv) in [
                ("L6_sv_006", 0.06),
                ("L6_sv_009", 0.09),
                ("L6_sv_012", 0.12),
            ] {
                let got = HL_SLEEVE_B_V1012_STAGE2_SV72_D_ADD
                    * rmp(
                        sv,
                        HL_SLEEVE_B_V1012_STAGE2_SV72_CUT,
                        HL_SLEEVE_B_V1012_STAGE2_SV72_RAMP_FRAC,
                    );
                assert!((got - hv[k].as_f64().unwrap()).abs() < 1e-12, "hv {k}");
            }

            let mut bars_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut fh_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            for &coin in HL_PERP_UNIVERSE {
                let bars: VecDeque<HlCandleBar> = doc11["coins"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| HlCandleBar {
                        open_sec: r[0].as_i64().unwrap(),
                        open: r[1].as_f64().unwrap(),
                        high: r[2].as_f64().unwrap(),
                        low: r[3].as_f64().unwrap(),
                        close: r[4].as_f64().unwrap(),
                        volume_usd: r[5].as_f64().unwrap(),
                        num_trades: r[6].as_u64().unwrap(),
                    })
                    .collect();
                bars_map.insert(coin.to_string(), bars);
                let fh: Vec<(i64, f64)> = doc11["fh"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                fh_map.insert(coin.to_string(), fh);
            }
            let apb_m = compute_elpo12_n91_aoib_pbd_beta4_72h_from_deques(&bars_map, tc_ref);
            let jpa_m = compute_jkl94_p80_aprm_dlnt_dglrng1h_aprm_beta4_70h_exc_from_deques(
                &bars_map, &fh_map, tc_ref,
            );
            let sv_m = compute_v1042_s_add_72h_from_deques(&bars_map, &fh_map, tc_ref);
            let vz_m = compute_v1050_v_whip_z12_24h_from_deques(&bars_map, tc_ref);
            let z4_m = compute_v1070_z4_72h_from_deques(&bars_map, tc_ref);
            let sa_m = compute_v1080_s_acc_72h_from_deques(&bars_map, tc_ref);
            let zz_m = compute_v1090_z6_z24_1h_from_deques(&bars_map, tc_ref);
            let ws_m = compute_v1010_wick_supply_orth_24h_from_deques(&bars_map, tc_ref);
            let vc_m = compute_v1011_vr6_clv_24h_from_deques(&bars_map, tc_ref);
            let o1_m = compute_v1012_vr18_sv72_72h_from_deques(&bars_map, tc_ref);

            for &coin in HL_PERP_UNIVERSE {
                let exp = &doc12["expected"][coin];
                let (_, vro, clv_opt) = vc_m[coin];
                let (clv_l, clv_s) = clv_opt.unwrap();
                let (ws_l, ws_s) = ws_m[coin];
                let ((z6_p, z6_m_v), (z24h_p, z24h_m_v)) = zz_m[coin];
                let (sa_p, sa_m_v) = sa_m[coin];
                let co3_l = compute_v1011_clv_orth3(clv_l, ws_l.1, z24h_p, sa_p);
                let co3_s = compute_v1011_clv_orth3(clv_s, ws_s.1, z24h_m_v, sa_m_v);
                let (vr18_raw_opt, (sv_raw_l, sv_raw_s)) = o1_m[coin];
                let vr18_raw = vr18_raw_opt.unwrap();
                let vr18_o1 = compute_v1012_vr18_72_o1(vr18_raw, vro);
                let sv72_o1_l = compute_v1012_sv72_o1(sv_raw_l, co3_l);
                let sv72_o1_s = compute_v1012_sv72_o1(sv_raw_s, co3_s);
                assert!(
                    (vr18_raw - exp["vr18_72_raw"].as_f64().unwrap()).abs() < 1e-12
                        && (vr18_o1 - exp["vr18_72_o1"].as_f64().unwrap()).abs() < 1e-12
                        && (sv_raw_l - exp["sv72_raw_long"].as_f64().unwrap()).abs() < 1e-12
                        && (sv_raw_s - exp["sv72_raw_short"].as_f64().unwrap()).abs() < 1e-12
                        && (sv72_o1_l - exp["sv72_o1_long"].as_f64().unwrap()).abs() < 1e-12
                        && (sv72_o1_s - exp["sv72_o1_short"].as_f64().unwrap()).abs() < 1e-12,
                    "V10.12.0 O(1) feature mismatch on {coin}"
                );

                let c_15 = closed_prefix(&bars_map[coin], tc_ref - 900);
                let (ps_g, c2, nc2) = coin_ps_lmsw_jkl_24h(&c_15);
                let (ema24, _) = ema_pair_15m(&c_15);
                let atr15 = compute_trimmed_atr_15m(&c_15);
                let cur_cl = c_15.last().unwrap().close;
                let z24_log = (cur_cl.max(1e-12) / ema24.max(1e-12)).ln().abs()
                    / (atr15 * 96.0_f64.sqrt()).max(1e-6);
                let (sv_p, sv_m_v) = sv_m[coin];
                let (vz_p, vz_m_v) = vz_m[coin];
                let (z4_p, z4_m_v) = z4_m[coin];
                let got_w12_l = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1012_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb_m.get(coin).copied(),
                    jpa_m.get(coin).copied(),
                    Some(sv_p),
                    Some(vz_p),
                    Some(z4_p),
                    Some(sa_p),
                    Some(z24_log),
                    Some((z6_p, z24h_p)),
                    Some(ws_l),
                    Some(vro),
                );
                let got_w12_s = sleeve_b_ps_lmsw_jkl_elpo_jpa_v1012_weight(
                    ps_g,
                    c2,
                    nc2,
                    apb_m.get(coin).copied(),
                    jpa_m.get(coin).copied(),
                    Some(sv_m_v),
                    Some(vz_m_v),
                    Some(z4_m_v),
                    Some(sa_m_v),
                    Some(z24_log),
                    Some((z6_m_v, z24h_m_v)),
                    Some(ws_s),
                    Some(vro),
                );
                assert!(
                    (got_w12_l - exp["w_sb_v1012_long"].as_f64().unwrap()).abs() < 1e-12
                        && (got_w12_s - exp["w_sb_v1012_short"].as_f64().unwrap()).abs() < 1e-12,
                    "V10.12.0 weight mismatch on {coin}: got ({got_w12_l}, {got_w12_s})"
                );

                let sld_b = (2.2 * atr15).clamp(0.0090, 0.0450);
                let got_l1 = (sld_b
                    - (HL_SLEEVE_B_V1012_RO_STAGE0_K_ATR * atr15)
                        .min(HL_SLEEVE_B_V1012_RO_STAGE0_MAX_TRIM)
                        * rmp(
                            0.15,
                            HL_SLEEVE_B_V1012_RO_STAGE0_ADV_CUT,
                            HL_SLEEVE_B_V1012_RO_STAGE0_ADV_RAMP_FRAC,
                        ))
                .max(HL_SLEEVE_B_V1012_RO_STAGE0_MIN_DIST);
                let got_l2_l = HL_SLEEVE_B_V1012_RO_STAGE2_D_ADD
                    * rmp(
                        -sa_p,
                        HL_SLEEVE_B_V1012_RO_STAGE2_SACC_CUT,
                        HL_SLEEVE_B_V1012_RO_STAGE2_SACC_RAMP_FRAC,
                    );
                let got_l2_s = HL_SLEEVE_B_V1012_RO_STAGE2_D_ADD
                    * rmp(
                        -sa_m_v,
                        HL_SLEEVE_B_V1012_RO_STAGE2_SACC_CUT,
                        HL_SLEEVE_B_V1012_RO_STAGE2_SACC_RAMP_FRAC,
                    );
                let got_l5 = HL_SLEEVE_B_V1012_STAGE2_VR18_D_ADD
                    * rmp(
                        -vr18_o1,
                        HL_SLEEVE_B_V1012_STAGE2_VR18_CUT,
                        HL_SLEEVE_B_V1012_STAGE2_VR18_RAMP_FRAC,
                    );
                let got_l6_l = HL_SLEEVE_B_V1012_STAGE2_SV72_D_ADD
                    * rmp(
                        sv72_o1_l,
                        HL_SLEEVE_B_V1012_STAGE2_SV72_CUT,
                        HL_SLEEVE_B_V1012_STAGE2_SV72_RAMP_FRAC,
                    );
                let got_l6_s = HL_SLEEVE_B_V1012_STAGE2_SV72_D_ADD
                    * rmp(
                        sv72_o1_s,
                        HL_SLEEVE_B_V1012_STAGE2_SV72_CUT,
                        HL_SLEEVE_B_V1012_STAGE2_SV72_RAMP_FRAC,
                    );
                assert!(
                    (got_l1 - exp["l1_ro_s0_ndr_adv015"].as_f64().unwrap()).abs() < 1e-12
                        && (got_l2_l - exp["l2_ro_s2_dut_long"].as_f64().unwrap()).abs() < 1e-12
                        && (got_l2_s - exp["l2_ro_s2_dut_short"].as_f64().unwrap()).abs() < 1e-12
                        && (got_l5 - exp["l5_s2_vr18_d_add"].as_f64().unwrap()).abs() < 1e-12
                        && (got_l6_l - exp["l6_s2_sv72_d_add_long"].as_f64().unwrap()).abs()
                            < 1e-12
                        && (got_l6_s - exp["l6_s2_sv72_d_add_short"].as_f64().unwrap()).abs()
                            < 1e-12,
                    "V10.12.0 leg mismatch on {coin}"
                );
            }
        }
    }

    #[test]
    fn v1012_evaluate_open_position_l1_l2_l3_l5_l6_ratchets() {
        let store = HlPerpStore::new();
        let entry_bar_close = 1_760_054_400_i64 + 8 * 900; // exact 02:00:00 UTC `900s` boundary
        let mut bars = Vec::new();
        let mut t = entry_bar_close - 200 * 900;
        while t < entry_bar_close + 9 * 900 {
            bars.push(HlCandleBar {
                open_sec: t,
                open: 100.10,
                high: 100.60,
                low: 99.60,
                close: 100.10,
                volume_usd: 250_000.0,
                num_trades: 300,
            });
            t += 900;
        }
        store.upsert_candles("ENA", true, &bars);
        store.update_coin_ctx(HlCoinCtx {
            coin: "ENA".into(),
            sz_decimals: 0,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 80_000_000.0,
            open_interest_usd: 25_000_000.0,
            funding_1h: 0.000_005,
            oracle_px: 103.50,
            mark_px: 103.50,
            premium_bps: 1.0,
            updated_at_epoch: (entry_bar_close + 300) as f64,
        });
        store.update_book(sample_book("ENA", 103.50, (entry_bar_close + 300) as f64));

        // 1. `L2` (`Sleeve B ro` Stage-2 `s_acc_72h < -55.0 -> d_add = 0.0012`):
        let mk_sb =
            |is_ro: bool, s_acc: Option<f64>, vr18: Option<f64>, sv72: Option<f64>| HftPosition {
                execution_mode: "PAPER".into(),
                execution_endpoint: HL_TRADE_ENDPOINT.into(),
                strategy_id: STRATEGY_SLEEVE_B.into(),
                chain: "hyperliquid".into(),
                symbol: "ENA".into(),
                token_address: hl_token_key("ENA"),
                pool_address: hl_pool_key("ENA"),
                side: Some("LONG".into()),
                size_coins: Some(200.0),
                sz_decimals: Some(0),
                oracle_px_usd: Some(103.50),
                entry_px_usd: 100.0,
                current_px_usd: 103.50,
                peak_px_usd: 104.0,
                peak_gain_pct: 4.00,
                initial_cost_usd: 8_000.0,
                remaining_cost_usd: 8_000.0,
                current_value_usd: 8_700.0,
                fees_paid_usd: 9.0,
                realized_pnl_usd: Some(-9.0),
                trade_fee_bps: Some(HL_TAKER_FEE_BPS),
                target_wave_tp_px_usd: 106.0,
                resting_tp_px_usd: Some(106.0),
                stop_loss_px_usd: 98.0,
                initial_sl_dist_pct: Some(0.020),
                sleeve_b_is_rollover: Some(is_ro),
                sleeve_b_s_acc_72h: s_acc,
                sleeve_b_vr18_o1: vr18,
                sleeve_b_sv72_o1: sv72,
                max_hold_seconds: 86_400.0,
                opened_at_epoch: (entry_bar_close + 2) as f64,
                ..Default::default()
            };
        let mut pos_ro_base = mk_sb(true, Some(-40.0), None, None);
        let mut pos_ro_l2 = mk_sb(true, Some(-75.0), None, None);
        let _ = store
            .evaluate_open_position(&mut pos_ro_base, (entry_bar_close + 300) as f64)
            .unwrap();
        let _ = store
            .evaluate_open_position(&mut pos_ro_l2, (entry_bar_close + 300) as f64)
            .unwrap();
        assert!(
            ((pos_ro_l2.stop_loss_px_usd - pos_ro_base.stop_loss_px_usd)
                - 100.0 * HL_SLEEVE_B_V1012_RO_STAGE2_D_ADD)
                .abs()
                < 1e-12
        );

        // 2. `L5 + L6` (`Sleeve B !ro` Stage-2 `-vr18_o1 > 0.24` & `sv72_o1 > 0.080`):
        let mut pos_nro_base = mk_sb(false, Some(10.0), Some(0.0), Some(0.0));
        let mut pos_nro_l56 = mk_sb(false, Some(10.0), Some(-0.32), Some(0.12));
        let _ = store
            .evaluate_open_position(&mut pos_nro_base, (entry_bar_close + 300) as f64)
            .unwrap();
        let _ = store
            .evaluate_open_position(&mut pos_nro_l56, (entry_bar_close + 300) as f64)
            .unwrap();
        assert!(
            ((pos_nro_l56.stop_loss_px_usd - pos_nro_base.stop_loss_px_usd)
                - 100.0
                    * (HL_SLEEVE_B_V1012_STAGE2_VR18_D_ADD + HL_SLEEVE_B_V1012_STAGE2_SV72_D_ADD))
                .abs()
                < 1e-12
        );

        // 3. `L3` (`Sleeve C` `SHORT` `v_sc > 0.85` progressive `45m / 60m / 120m` stall ratchet
        //    under unified `tc_15m` boundary guard):
        store.update_coin_ctx(HlCoinCtx {
            coin: "ENA".into(),
            sz_decimals: 0,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 80_000_000.0,
            open_interest_usd: 25_000_000.0,
            funding_1h: 0.000_005,
            oracle_px: 100.10,
            mark_px: 100.10,
            premium_bps: 1.0,
            updated_at_epoch: (entry_bar_close + 7_205) as f64,
        });
        let c_45 = closed_prefix(&bars.iter().copied().collect(), entry_bar_close + 2 * 900);
        let atr15 = compute_trimmed_atr_15m(&c_45);
        let mut pos_sc = HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: STRATEGY_SLEEVE_C.into(),
            chain: "hyperliquid".into(),
            symbol: "ENA".into(),
            token_address: hl_token_key("ENA"),
            pool_address: hl_pool_key("ENA"),
            side: Some("SHORT".into()),
            size_coins: Some(200.0),
            sz_decimals: Some(0),
            oracle_px_usd: Some(100.10),
            entry_px_usd: 100.0,
            current_px_usd: 100.10,
            peak_px_usd: 100.0,
            peak_gain_pct: 0.0,
            initial_cost_usd: 8_000.0,
            remaining_cost_usd: 8_000.0,
            current_value_usd: 7_980.0,
            fees_paid_usd: 9.0,
            realized_pnl_usd: Some(-9.0),
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: 95.0,
            resting_tp_px_usd: Some(95.0),
            stop_loss_px_usd: 102.0,
            initial_sl_dist_pct: Some(0.020),
            sleeve_b_whip_comb: Some(5.0), // `< 10.0` isolates `V10.12.0` `L3`
            max_hold_seconds: 86_400.0,
            opened_at_epoch: (entry_bar_close + 2) as f64,
            ..Default::default()
        };
        for &(dt_sec, prg_exp) in &[(2_705_i64, 0.25_f64), (3_605, 0.60), (7_205, 1.00)] {
            store.update_book(sample_book(
                "ENA",
                100.10,
                (entry_bar_close + dt_sec) as f64,
            ));
            let _ = store
                .evaluate_open_position(&mut pos_sc, (entry_bar_close + dt_sec) as f64)
                .unwrap();
            let nd_exp = (0.020 - HL_SLEEVE_C_V1012_STALL_KS_ATR * prg_exp * atr15)
                .max(HL_SLEEVE_B_V1050_FAILED_ORB_BASE_MIN_DIST);
            assert!(
                (pos_sc.stop_loss_px_usd - 100.0 * (1.0 + nd_exp)).abs() < 1e-12,
                "Sleeve C L3 mismatch at dt={dt_sec}: got {}, exp {}",
                pos_sc.stop_loss_px_usd,
                100.0 * (1.0 + nd_exp)
            );
        }
    }

    #[test]
    fn v1013_o1_golden_fixture_396_and_6_invariances() {
        // 1. Dual `/info` `fundingHistory` JSON parser (`premium` + `fundingRate` in one pass):
        let raw_fh = br#"[
            {"coin":"BTC","fundingRate":"0.0000125","premium":"-0.000328","time":1797652800042},
            {"coin":"BTC","fundingRate":"-0.0000063","premium":"0.000145","time":1797649200010}
        ]"#;
        let (prem_rows, rate_rows) =
            parse_hl_funding_history_both_json(raw_fh).expect("valid fundingHistory JSON");
        assert_eq!(prem_rows.len(), 2);
        assert_eq!(rate_rows.len(), 2);
        assert_eq!(prem_rows[0].0, 1_797_649_200);
        assert!((prem_rows[0].1 - 1.45).abs() < 1e-12);
        assert!((prem_rows[1].1 - (-3.28)).abs() < 1e-12);
        assert!((rate_rows[0].1 - (-0.063)).abs() < 1e-12);
        assert!((rate_rows[1].1 - 0.125).abs() < 1e-12);

        // 2. Exact `6/6` mathematical invariances (`:00Z 5m==15m==1h`, `open` perturbation,
        //    `0.25x P`, `100x N`, `100x F`, and `(P -> 1/P, F -> -F)` reflection symmetry):
        let tc = 1_797_656_400_i64;
        let mut bars_5m = Vec::new();
        let mut bars_15m = Vec::new();
        let mut bars_1h = Vec::new();
        let mut fh_base: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
        let mut fh_100x: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
        let mut fh_neg: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
        let mut f_vec = Vec::new();
        let mut f_vec_100 = Vec::new();
        let mut f_vec_neg = Vec::new();
        for h in 0..150_i64 {
            let t_hr = tc - 150 * 3_600 + h * 3_600;
            let f_bps = 0.08 * ((h as f64) * 0.37).sin() + 0.03 * ((h as f64) * 0.11).cos();
            f_vec.push((t_hr, f_bps));
            f_vec_100.push((t_hr, f_bps * 100.0));
            f_vec_neg.push((t_hr, -f_bps));

            let mut h_1h = f64::NEG_INFINITY;
            let mut l_1h = f64::INFINITY;
            let mut c_1h = 100.0;
            let mut n_1h = 0_u64;
            for q15 in 0..4_i64 {
                let t15 = t_hr + q15 * 900;
                let mut h_15 = f64::NEG_INFINITY;
                let mut l_15 = f64::INFINITY;
                let mut c_15 = 100.0;
                let mut n_15 = 0_u64;
                for q5 in 0..3_i64 {
                    let idx = (h * 12 + q15 * 3 + q5) as f64;
                    let cl = 150.0 * (0.0022 * idx.sin() + 0.00018 * idx).exp();
                    let hi = cl * (1.0 + 0.0025 + 0.0011 * (idx * 0.7).cos().abs());
                    let lo = cl * (1.0 - 0.0021 - 0.0009 * (idx * 0.5).sin().abs());
                    let nt = 120_u64 + ((idx as u64 * 17) % 190);
                    bars_5m.push(HlCandleBar {
                        open_sec: t15 + q5 * 300,
                        open: cl * 1.19, // arbitrary poisoned `open` -> must have `0.0` effect!
                        high: hi,
                        low: lo,
                        close: cl,
                        volume_usd: 500_000.0,
                        num_trades: nt,
                    });
                    h_15 = h_15.max(hi);
                    l_15 = l_15.min(lo);
                    c_15 = cl;
                    n_15 += nt;
                }
                bars_15m.push(HlCandleBar {
                    open_sec: t15,
                    open: c_15 * 0.77,
                    high: h_15,
                    low: l_15,
                    close: c_15,
                    volume_usd: 1_500_000.0,
                    num_trades: n_15,
                });
                h_1h = h_1h.max(h_15);
                l_1h = l_1h.min(l_15);
                c_1h = c_15;
                n_1h += n_15;
            }
            bars_1h.push(HlCandleBar {
                open_sec: t_hr,
                open: c_1h * 1.43,
                high: h_1h,
                low: l_1h,
                close: c_1h,
                volume_usd: 6_000_000.0,
                num_trades: n_1h,
            });
        }
        fh_base.insert("ETH".into(), f_vec);
        fh_100x.insert("ETH".into(), f_vec_100);
        fh_neg.insert("ETH".into(), f_vec_neg);

        let p5 = compute_v1013_o1_72h_map([("ETH", bars_5m.as_slice())], &fh_base, tc)["ETH"];
        let p15 = compute_v1013_o1_72h_map([("ETH", bars_15m.as_slice())], &fh_base, tc)["ETH"];
        let p1h = compute_v1013_o1_72h_map([("ETH", bars_1h.as_slice())], &fh_base, tc)["ETH"];
        for pk in [p5, p1h] {
            assert!((pk.c18n_o1.0 - p15.c18n_o1.0).abs() < 1e-13);
            assert!((pk.c18n_o1.1 - p15.c18n_o1.1).abs() < 1e-13);
            assert!((pk.fb1c_o1.unwrap().0 - p15.fb1c_o1.unwrap().0).abs() < 1e-13);
            assert!((pk.fb1c_o1.unwrap().1 - p15.fb1c_o1.unwrap().1).abs() < 1e-13);
            assert!((pk.kf48p_o1 - p15.kf48p_o1).abs() < 1e-13);
            assert!((pk.f_disp_o1.unwrap() - p15.f_disp_o1.unwrap()).abs() < 1e-13);
            assert!((pk.brcp_o1 - p15.brcp_o1).abs() < 1e-13);
        }

        let scaled_15m: Vec<HlCandleBar> = bars_15m
            .iter()
            .map(|b| HlCandleBar {
                open: b.open * 9.3,
                high: b.high * 0.25,
                low: b.low * 0.25,
                close: b.close * 0.25,
                num_trades: b.num_trades * 100,
                ..*b
            })
            .collect();
        let inv_15m: Vec<HlCandleBar> = bars_15m
            .iter()
            .map(|b| HlCandleBar {
                open: 1.0 / b.open,
                high: 1.0 / b.low,
                low: 1.0 / b.high,
                close: 1.0 / b.close,
                ..*b
            })
            .collect();
        let p_scl = compute_v1013_o1_72h_map([("ETH", scaled_15m.as_slice())], &fh_100x, tc)["ETH"];
        let p_inv = compute_v1013_o1_72h_map([("ETH", inv_15m.as_slice())], &fh_neg, tc)["ETH"];
        assert!((p_scl.c18n_o1.0 - p15.c18n_o1.0).abs() < 1e-12);
        assert!((p_scl.c18n_o1.1 - p15.c18n_o1.1).abs() < 1e-12);
        assert!((p_scl.fb1c_o1.unwrap().0 - p15.fb1c_o1.unwrap().0).abs() < 1e-12);
        assert!((p_scl.fb1c_o1.unwrap().1 - p15.fb1c_o1.unwrap().1).abs() < 1e-12);
        assert!((p_scl.kf48p_o1 - p15.kf48p_o1).abs() < 1e-12);
        assert!((p_scl.f_disp_o1.unwrap() - p15.f_disp_o1.unwrap()).abs() < 1e-12);
        assert!((p_scl.brcp_o1 - p15.brcp_o1).abs() < 1e-12);
        assert!((p_inv.c18n_o1.0 - p15.c18n_o1.1).abs() < 1e-12);
        assert!((p_inv.c18n_o1.1 - p15.c18n_o1.0).abs() < 1e-12);
        assert!((p_inv.fb1c_o1.unwrap().0 - p15.fb1c_o1.unwrap().1).abs() < 1e-12);
        assert!((p_inv.fb1c_o1.unwrap().1 - p15.fb1c_o1.unwrap().0).abs() < 1e-12);
        assert!((p_inv.kf48p_o1 - p15.kf48p_o1).abs() < 1e-12);
        assert!((p_inv.f_disp_o1.unwrap() - p15.f_disp_o1.unwrap()).abs() < 1e-12);
        assert!((p_inv.brcp_o1 - p15.brcp_o1).abs() < 1e-12);

        // 3. 396/396 `< 1e-12` Golden Fixture Parity across all 18 `CS18` coins at `tc = 1797656400`:
        let f_v13 = archive_fixture("v1013_tc_ref_fixture.json");
        let f_b11 = archive_fixture("v1011_bars150h_fixture.json");
        if f_v13.exists() && f_b11.exists() {
            let doc13: Value =
                serde_json::from_str(&std::fs::read_to_string(f_v13).unwrap()).unwrap();
            let doc11: Value =
                serde_json::from_str(&std::fs::read_to_string(f_b11).unwrap()).unwrap();
            let tc_ref = doc13["tc"].as_i64().unwrap();
            let mut bars_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut fh_rate_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            for &coin in HL_PERP_UNIVERSE {
                let bars: VecDeque<HlCandleBar> = doc11["coins"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| HlCandleBar {
                        open_sec: r[0].as_i64().unwrap(),
                        open: r[1].as_f64().unwrap(),
                        high: r[2].as_f64().unwrap(),
                        low: r[3].as_f64().unwrap(),
                        close: r[4].as_f64().unwrap(),
                        volume_usd: r[5].as_f64().unwrap(),
                        num_trades: r[6].as_u64().unwrap(),
                    })
                    .collect();
                bars_map.insert(coin.to_string(), bars);
                let fhr: Vec<(i64, f64)> = doc13["fh_rate"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                fh_rate_map.insert(coin.to_string(), fhr);
            }
            let m13 = compute_v1013_o1_72h_from_deques(&bars_map, &fh_rate_map, tc_ref);
            for &coin in HL_PERP_UNIVERSE {
                let exp = &doc13["expected"][coin];
                let pk = m13[coin];
                let fb = pk.fb1c_o1.unwrap();
                let fd = pk.f_disp_o1.unwrap();
                for (lbl, got, key) in [
                    ("sup18_L", pk.sup18_l, "sup18_L"),
                    ("sup18_S", pk.sup18_s, "sup18_S"),
                    ("kf48_raw", pk.kf48_raw, "kf48_raw"),
                    ("imp12", pk.imp12.unwrap(), "imp12"),
                    ("br_raw", pk.br_raw, "br_raw"),
                    ("c18n_o1_L", pk.c18n_o1.0, "c18n_o1_L"),
                    ("c18n_o1_S", pk.c18n_o1.1, "c18n_o1_S"),
                    ("fb1c_o1_L", fb.0, "fb1c_o1_L"),
                    ("fb1c_o1_S", fb.1, "fb1c_o1_S"),
                    ("kf48p_o1", pk.kf48p_o1, "kf48p_o1"),
                    ("f_disp_o1", fd, "f_disp_o1"),
                    ("brcp_o1", pk.brcp_o1, "brcp_o1"),
                    (
                        "shv_A_L",
                        eval_v1013_s01_shave(
                            STRATEGY_SLEEVE_A,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                        ),
                        "shv_A_L",
                    ),
                    (
                        "shv_A_S",
                        eval_v1013_s01_shave(
                            STRATEGY_SLEEVE_A,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                        ),
                        "shv_A_S",
                    ),
                    (
                        "shv_B_L",
                        eval_v1013_s01_shave(
                            STRATEGY_SLEEVE_B,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                        ),
                        "shv_B_L",
                    ),
                    (
                        "shv_B_S",
                        eval_v1013_s01_shave(
                            STRATEGY_SLEEVE_B,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                        ),
                        "shv_B_S",
                    ),
                    (
                        "shv_C_S",
                        eval_v1013_s01_shave(
                            STRATEGY_SLEEVE_C,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                        ),
                        "shv_C_S",
                    ),
                    (
                        "s2_A_L",
                        eval_v1013_s2_d_add(
                            STRATEGY_SLEEVE_A,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                        ),
                        "s2_A_L",
                    ),
                    (
                        "s2_A_S",
                        eval_v1013_s2_d_add(
                            STRATEGY_SLEEVE_A,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                        ),
                        "s2_A_S",
                    ),
                    (
                        "s2_B_L",
                        eval_v1013_s2_d_add(
                            STRATEGY_SLEEVE_B,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                        ),
                        "s2_B_L",
                    ),
                    (
                        "s2_B_S",
                        eval_v1013_s2_d_add(
                            STRATEGY_SLEEVE_B,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                        ),
                        "s2_B_S",
                    ),
                    (
                        "s2_C_S",
                        eval_v1013_s2_d_add(
                            STRATEGY_SLEEVE_C,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                        ),
                        "s2_C_S",
                    ),
                ] {
                    let want = exp[key].as_f64().unwrap();
                    assert!(
                        (got - want).abs() < 1e-12,
                        "V10.13.0 fixture mismatch on {coin}.{lbl}: got={got}, want={want}"
                    );
                }
            }
        }
    }

    #[test]
    fn v1013_evaluate_open_position_coupled_bca_s01_shave_and_s2_ratchets() {
        let store = HlPerpStore::new();
        let entry_bar_close = 1_760_054_400_i64 + 8 * 900;
        let mut bars = Vec::new();
        let mut t = entry_bar_close - 1_500 * 900; // full >14-day Zarattini ToD history
        while t < entry_bar_close + 9 * 900 {
            bars.push(HlCandleBar {
                open_sec: t,
                open: 100.10,
                high: 100.60,
                low: 99.60,
                close: 100.10,
                volume_usd: 250_000.0,
                num_trades: 300,
            });
            t += 900;
        }
        store.upsert_candles("ENA", true, &bars);

        // 1. Coupled Stage-2 (`L1 c18n_o1` `3.0e-5` + `L4 f_disp_o1` `1.25e-5` = `4.25e-5`)
        //    tightens `Sleeve A`, `Sleeve B (!ro & ro)`, and `Sleeve C` profit locks:
        store.update_coin_ctx(HlCoinCtx {
            coin: "ENA".into(),
            sz_decimals: 0,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 80_000_000.0,
            open_interest_usd: 25_000_000.0,
            funding_1h: 0.000_005,
            oracle_px: 102.20,
            mark_px: 102.20,
            premium_bps: 1.0,
            updated_at_epoch: (entry_bar_close + 300) as f64,
        });
        store.update_book(sample_book("ENA", 102.20, (entry_bar_close + 300) as f64));
        let mk_sa_s2 = |with_o1: bool| HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: STRATEGY_SLEEVE_A.into(),
            chain: "hyperliquid".into(),
            symbol: "ENA".into(),
            token_address: hl_token_key("ENA"),
            pool_address: hl_pool_key("ENA"),
            side: Some("LONG".into()),
            size_coins: Some(200.0),
            sz_decimals: Some(0),
            oracle_px_usd: Some(102.20),
            entry_px_usd: 100.0,
            current_px_usd: 102.20,
            peak_px_usd: 102.50,
            peak_gain_pct: 2.50, // > 0.60 * 0.030 = 1.80%
            initial_cost_usd: 8_000.0,
            remaining_cost_usd: 8_000.0,
            current_value_usd: 8_440.0,
            fees_paid_usd: 9.0,
            realized_pnl_usd: Some(-9.0),
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: 103.0,
            resting_tp_px_usd: Some(103.0),
            stop_loss_px_usd: 98.5,
            initial_sl_dist_pct: Some(0.015),
            v1013_c18n_o1: with_o1.then_some(0.40),
            v1013_fb1c_o1: with_o1.then_some(0.95),
            v1013_kf48p_o1: with_o1.then_some(0.55),
            v1013_f_disp_o1: with_o1.then_some(0.45),
            v1013_brcp_o1: with_o1.then_some(0.20),
            max_hold_seconds: 9_000.0,
            opened_at_epoch: (entry_bar_close + 2) as f64,
            ..Default::default()
        };
        let mut p_sa_0 = mk_sa_s2(false);
        let mut p_sa_1 = mk_sa_s2(true);
        let _ = store
            .evaluate_open_position(&mut p_sa_0, (entry_bar_close + 300) as f64)
            .unwrap();
        let _ = store
            .evaluate_open_position(&mut p_sa_1, (entry_bar_close + 300) as f64)
            .unwrap();
        assert!(
            ((p_sa_1.stop_loss_px_usd - p_sa_0.stop_loss_px_usd) - 100.0 * 0.000_042_5).abs()
                < 1e-12
        );

        // 2. Coupled Stage-0/1 (`slot_elapsed >= 2700s`, idempotent per `tc_15m`, `flr = 0.0065` `A`):
        let c_45 = closed_prefix(&bars.iter().copied().collect(), entry_bar_close + 2 * 900);
        let (_, _, _, atr15) =
            compute_zarattini_bands(&c_45, entry_bar_close + 2 * 900).expect("zar bands");
        store.update_coin_ctx(HlCoinCtx {
            coin: "ENA".into(),
            sz_decimals: 0,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 80_000_000.0,
            open_interest_usd: 25_000_000.0,
            funding_1h: 0.000_005,
            oracle_px: 100.10,
            mark_px: 100.10,
            premium_bps: 1.0,
            updated_at_epoch: (entry_bar_close + 2_705) as f64,
        });
        store.update_book(sample_book("ENA", 100.10, (entry_bar_close + 2_705) as f64));
        let mut p_sa_shv = HftPosition {
            peak_px_usd: 100.10,
            peak_gain_pct: 0.10,
            current_px_usd: 100.10,
            oracle_px_usd: Some(100.10),
            ..mk_sa_s2(true)
        };
        let _ = store
            .evaluate_open_position(&mut p_sa_shv, (entry_bar_close + 2_705) as f64)
            .unwrap();
        let shv_full = 0.00080 + 0.00040 + 0.00030 + 0.00050 + 0.00040; // 0.00240
        let d_exp1 = (0.015 - shv_full * atr15).max(HL_SLEEVE_A_V1013_SHAVE_MIN_DIST);
        assert!((p_sa_shv.stop_loss_px_usd - 100.0 * (1.0 - d_exp1)).abs() < 1e-12);
        // Second tick inside the same 15m interval (`+2710s`) MUST NOT double-shave:
        store.update_book(sample_book("ENA", 100.10, (entry_bar_close + 2_710) as f64));
        let _ = store
            .evaluate_open_position(&mut p_sa_shv, (entry_bar_close + 2_710) as f64)
            .unwrap();
        assert!((p_sa_shv.stop_loss_px_usd - 100.0 * (1.0 - d_exp1)).abs() < 1e-12);
    }

    #[test]
    fn v1014_o1_pack_satisfies_invariances_72h_ring_and_558_golden_fixture_and_two_tier_exits() {
        // 1. 6/6 Invariances + <=72h Ring-Cap Exactness (`150h == 73h`) across synthetic 5m/15m/1h:
        let tc = 1_797_656_400_i64;
        let hours = 150_usize;
        let mut bars_5m = Vec::with_capacity(hours * 12);
        let mut bars_15m = Vec::with_capacity(hours * 4);
        let mut bars_1h = Vec::with_capacity(hours);
        let mut f_rate = Vec::with_capacity(hours);
        let mut f_rate_100 = Vec::with_capacity(hours);
        let mut f_rate_neg = Vec::with_capacity(hours);
        let mut f_prem = Vec::with_capacity(hours);
        let mut f_prem_100 = Vec::with_capacity(hours);
        let mut f_prem_neg = Vec::with_capacity(hours);

        let mut prev_close = 100.0_f64;
        for h in 0..hours {
            let h_open = tc - ((hours - h) as i64) * 3_600;
            let mut h_hi = f64::NEG_INFINITY;
            let mut h_lo = f64::INFINITY;
            let mut h_nt = 0_u64;
            let mut h_cl = prev_close;
            for q in 0..4 {
                let q_open = h_open + (q as i64) * 900;
                let mut q_hi = f64::NEG_INFINITY;
                let mut q_lo = f64::INFINITY;
                let mut q_nt = 0_u64;
                let mut q_cl = h_cl;
                for m in 0..3 {
                    let idx = (h * 12 + q * 3 + m) as f64;
                    let drift = 0.0011 * (idx * 0.17).sin() - 0.0007 * (idx * 0.07).cos();
                    let c = prev_close * (1.0 + drift);
                    let hi = c.max(prev_close) * (1.0 + 0.0019 + 0.0008 * (idx * 0.23).sin().abs());
                    let lo = c.min(prev_close) * (1.0 - 0.0017 - 0.0007 * (idx * 0.19).cos().abs());
                    let nt = 95_u64 + ((h * 13 + q * 7 + m * 5) % 140) as u64;
                    bars_5m.push(HlCandleBar {
                        open_sec: q_open + (m as i64) * 300,
                        open: prev_close * 1.07,
                        high: hi,
                        low: lo,
                        close: c,
                        volume_usd: 1_500_000.0 + idx * 1_000.0,
                        num_trades: nt,
                    });
                    q_hi = q_hi.max(hi);
                    q_lo = q_lo.min(lo);
                    q_nt += nt;
                    q_cl = c;
                    prev_close = c;
                }
                bars_15m.push(HlCandleBar {
                    open_sec: q_open,
                    open: q_cl * 0.93,
                    high: q_hi,
                    low: q_lo,
                    close: q_cl,
                    volume_usd: 4_200_000.0,
                    num_trades: q_nt,
                });
                h_hi = h_hi.max(q_hi);
                h_lo = h_lo.min(q_lo);
                h_nt += q_nt;
                h_cl = q_cl;
            }
            bars_1h.push(HlCandleBar {
                open_sec: h_open,
                open: h_cl * 1.11,
                high: h_hi,
                low: h_lo,
                close: h_cl,
                volume_usd: 17_000_000.0,
                num_trades: h_nt,
            });
            let hf = h as f64;
            let fr = 1.15 * (hf * 0.31).sin() + 0.45 * (hf * 0.13).cos() - 0.10;
            let pr = 7.50 * (hf * 0.27).cos() - 3.20 * (hf * 0.19).sin() + 0.85;
            f_rate.push((h_open, fr));
            f_rate_100.push((h_open, fr * 100.0));
            f_rate_neg.push((h_open, -fr));
            f_prem.push((h_open, pr));
            f_prem_100.push((h_open, pr * 100.0));
            f_prem_neg.push((h_open, -pr));
        }

        let mut fhr_base = HashMap::new();
        let mut fhr_100 = HashMap::new();
        let mut fhr_neg = HashMap::new();
        let mut fhp_base = HashMap::new();
        let mut fhp_100 = HashMap::new();
        let mut fhp_neg = HashMap::new();
        fhr_base.insert("ETH".to_string(), f_rate);
        fhr_100.insert("ETH".to_string(), f_rate_100);
        fhr_neg.insert("ETH".to_string(), f_rate_neg);
        fhp_base.insert("ETH".to_string(), f_prem);
        fhp_100.insert("ETH".to_string(), f_prem_100);
        fhp_neg.insert("ETH".to_string(), f_prem_neg);

        let p5 = compute_v1014_o1_72h_map([("ETH", bars_5m.as_slice())], &fhr_base, &fhp_base, tc)
            ["ETH"];
        let p15 =
            compute_v1014_o1_72h_map([("ETH", bars_15m.as_slice())], &fhr_base, &fhp_base, tc)
                ["ETH"];
        let p1h = compute_v1014_o1_72h_map([("ETH", bars_1h.as_slice())], &fhr_base, &fhp_base, tc)
            ["ETH"];
        for pk in [p5, p1h] {
            assert!((pk.fp_ret_div_o1.unwrap() - p15.fp_ret_div_o1.unwrap()).abs() < 1e-13);
            assert!((pk.part18_o1 - p15.part18_o1).abs() < 1e-13);
            assert!((pk.f_flip72_o1.unwrap() - p15.f_flip72_o1.unwrap()).abs() < 1e-13);
            assert!((pk.vov72_o1 - p15.vov72_o1).abs() < 1e-13);
        }

        // Exact 73h ring-cap invariance (`150h == 73h`, `diff == 0.0`) across all 4 V10.14.0 predictors:
        let bars_15m_73h = &bars_15m[(hours - 73) * 4..];
        let p73 =
            compute_v1014_o1_72h_map([("ETH", bars_15m_73h)], &fhr_base, &fhp_base, tc)["ETH"];
        assert_eq!(p73.fp_ret_div_o1, p15.fp_ret_div_o1);
        assert_eq!(p73.part18_o1, p15.part18_o1);
        assert_eq!(p73.f_flip72_o1, p15.f_flip72_o1);
        assert_eq!(p73.vov72_o1, p15.vov72_o1);

        // Scale invariance (`100x P`, `100x N`, `100x F`, `open`/`volume_usd` mutation) & `(P -> 1/P, F -> -F)` symmetry:
        let scaled_15m: Vec<HlCandleBar> = bars_15m
            .iter()
            .map(|b| HlCandleBar {
                open_sec: b.open_sec,
                open: b.open * 999.0,
                high: b.high * 0.25,
                low: b.low * 0.25,
                close: b.close * 0.25,
                volume_usd: b.volume_usd * 0.01,
                num_trades: b.num_trades * 100,
            })
            .collect();
        let inv_15m: Vec<HlCandleBar> = bars_15m
            .iter()
            .map(|b| HlCandleBar {
                open_sec: b.open_sec,
                open: 1.0 / b.open,
                high: 1.0 / b.low,
                low: 1.0 / b.high,
                close: 1.0 / b.close,
                volume_usd: b.volume_usd,
                num_trades: b.num_trades,
            })
            .collect();
        let p_sc =
            compute_v1014_o1_72h_map([("ETH", scaled_15m.as_slice())], &fhr_100, &fhp_100, tc)
                ["ETH"];
        let p_inv =
            compute_v1014_o1_72h_map([("ETH", inv_15m.as_slice())], &fhr_neg, &fhp_neg, tc)["ETH"];
        for pk in [p_sc, p_inv] {
            assert!((pk.fp_ret_div_o1.unwrap() - p15.fp_ret_div_o1.unwrap()).abs() < 1e-12);
            assert!((pk.part18_o1 - p15.part18_o1).abs() < 1e-12);
            assert!((pk.f_flip72_o1.unwrap() - p15.f_flip72_o1.unwrap()).abs() < 1e-12);
            assert!((pk.vov72_o1 - p15.vov72_o1).abs() < 1e-12);
        }

        // 2. 558/558 (`18` CS18 coins x `31` checks) `< 1e-12` Golden Fixture Parity + 73h ring check:
        {
            let doc14: Value =
                serde_json::from_str(include_str!("../tests/fixtures/cs18_o1.json")).unwrap();
            let doc11 = &doc14;
            let tc_ref = doc14["tc"].as_i64().unwrap();
            let mut bars_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut bars_73_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut fh_rate_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            let mut fh_prem_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            let cut_73 = tc_ref - 73 * 3_600;
            for &coin in HL_PERP_UNIVERSE {
                let bars: VecDeque<HlCandleBar> = doc11["coins"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| HlCandleBar {
                        open_sec: r[0].as_i64().unwrap(),
                        open: r[1].as_f64().unwrap(),
                        high: r[2].as_f64().unwrap(),
                        low: r[3].as_f64().unwrap(),
                        close: r[4].as_f64().unwrap(),
                        volume_usd: r[5].as_f64().unwrap(),
                        num_trades: r[6].as_u64().unwrap(),
                    })
                    .collect();
                let bars73: VecDeque<HlCandleBar> = bars
                    .iter()
                    .copied()
                    .filter(|b| b.open_sec >= cut_73)
                    .collect();
                bars_map.insert(coin.to_string(), bars);
                bars_73_map.insert(coin.to_string(), bars73);
                let fhr: Vec<(i64, f64)> = doc14["fh_rate"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                let fhp: Vec<(i64, f64)> = doc14["fh_prem"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                fh_rate_map.insert(coin.to_string(), fhr);
                fh_prem_map.insert(coin.to_string(), fhp);
            }
            let m14 =
                compute_v1014_o1_72h_from_deques(&bars_map, &fh_rate_map, &fh_prem_map, tc_ref);
            let m14_73 =
                compute_v1014_o1_72h_from_deques(&bars_73_map, &fh_rate_map, &fh_prem_map, tc_ref);
            let mut n_checks = 0_usize;
            for &coin in HL_PERP_UNIVERSE {
                let exp = &doc14["v1014"][coin];
                let pk = m14[coin];
                let pk73 = m14_73[coin];
                assert_eq!(
                    pk.fp_ret_div_o1, pk73.fp_ret_div_o1,
                    "{coin} fp_ret_div_o1 73h"
                );
                assert_eq!(pk.part18_o1, pk73.part18_o1, "{coin} part18_o1 73h");
                assert_eq!(pk.f_flip72_o1, pk73.f_flip72_o1, "{coin} f_flip72_o1 73h");
                assert_eq!(pk.vov72_o1, pk73.vov72_o1, "{coin} vov72_o1 73h");

                let fb = pk.fb1c_o1.unwrap();
                let fd = pk.f_disp_o1.unwrap();
                let fprd = pk.fp_ret_div_o1.unwrap();
                let fflp = pk.f_flip72_o1.unwrap();
                for (lbl, got) in [
                    ("sup18_L", pk.sup18_l),
                    ("sup18_S", pk.sup18_s),
                    ("kf48_raw", pk.kf48_raw),
                    ("imp12", pk.imp12.unwrap()),
                    ("br_raw", pk.br_raw),
                    ("c18n_o1_L", pk.c18n_o1.0),
                    ("c18n_o1_S", pk.c18n_o1.1),
                    ("fb1c_o1_L", fb.0),
                    ("fb1c_o1_S", fb.1),
                    ("kf48p_o1", pk.kf48p_o1),
                    ("f_disp_o1", fd),
                    ("brcp_o1", pk.brcp_o1),
                    ("fp_ret_div_o1", fprd),
                    ("part18_o1", pk.part18_o1),
                    ("f_flip72_o1", fflp),
                    ("vov72_o1", pk.vov72_o1),
                    (
                        "shv1800_A_L",
                        eval_v1014_s01_shave(
                            STRATEGY_SLEEVE_A,
                            1_800,
                            1_680.0,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "shv1800_A_S",
                        eval_v1014_s01_shave(
                            STRATEGY_SLEEVE_A,
                            1_800,
                            1_680.0,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "shv1800_B_L",
                        eval_v1014_s01_shave(
                            STRATEGY_SLEEVE_B,
                            1_800,
                            1_680.0,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "shv1800_B_S",
                        eval_v1014_s01_shave(
                            STRATEGY_SLEEVE_B,
                            1_800,
                            1_680.0,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "shv1800_C_S",
                        eval_v1014_s01_shave(
                            STRATEGY_SLEEVE_C,
                            1_800,
                            1_680.0,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "shv2700_A_L",
                        eval_v1014_s01_shave(
                            STRATEGY_SLEEVE_A,
                            2_700,
                            2_580.0,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "shv2700_A_S",
                        eval_v1014_s01_shave(
                            STRATEGY_SLEEVE_A,
                            2_700,
                            2_580.0,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "shv2700_B_L",
                        eval_v1014_s01_shave(
                            STRATEGY_SLEEVE_B,
                            2_700,
                            2_580.0,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "shv2700_B_S",
                        eval_v1014_s01_shave(
                            STRATEGY_SLEEVE_B,
                            2_700,
                            2_580.0,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "shv2700_C_S",
                        eval_v1014_s01_shave(
                            STRATEGY_SLEEVE_C,
                            2_700,
                            2_580.0,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "s2_A_L",
                        eval_v1014_s2_d_add(
                            STRATEGY_SLEEVE_A,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "s2_A_S",
                        eval_v1014_s2_d_add(
                            STRATEGY_SLEEVE_A,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "s2_B_L",
                        eval_v1014_s2_d_add(
                            STRATEGY_SLEEVE_B,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "s2_B_S",
                        eval_v1014_s2_d_add(
                            STRATEGY_SLEEVE_B,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                    (
                        "s2_C_S",
                        eval_v1014_s2_d_add(
                            STRATEGY_SLEEVE_C,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                        ),
                    ),
                ] {
                    let want = exp[lbl].as_f64().unwrap();
                    let err = (got - want).abs();
                    assert!(
                        err < 1e-12,
                        "V10.14.0 golden fixture mismatch on {coin}.{lbl}: got={got} want={want} err={err}"
                    );
                    n_checks += 1;
                }
            }
            assert_eq!(n_checks, 558);
        }

        // 3. End-to-end `evaluate_open_position` Two-Tier (`1800s` -> `2700s`) Stage-0/1 Shave + Coupled Stage-2:
        let store = HlPerpStore::new();
        let entry_bar_close = 1_760_054_400_i64 + 8 * 900;
        let mut bars = Vec::new();
        let mut t = entry_bar_close - 1_500 * 900;
        while t < entry_bar_close + 9 * 900 {
            bars.push(HlCandleBar {
                open_sec: t,
                open: 100.10,
                high: 100.80,
                low: 99.20,
                close: 100.10,
                volume_usd: 400_000.0,
                num_trades: 90,
            });
            t += 900;
        }
        store.upsert_candles("ENA", true, &bars);
        store.update_coin_ctx(HlCoinCtx {
            coin: "ENA".into(),
            sz_decimals: 0,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 80_000_000.0,
            open_interest_usd: 25_000_000.0,
            funding_1h: 0.000_005,
            oracle_px: 102.20,
            mark_px: 102.20,
            premium_bps: 1.0,
            updated_at_epoch: (entry_bar_close + 300) as f64,
        });
        store.update_book(sample_book("ENA", 102.20, (entry_bar_close + 300) as f64));

        let mk_pos = |strat: &str, with_v14: bool| HftPosition {
            execution_mode: "PAPER".into(),
            execution_endpoint: HL_TRADE_ENDPOINT.into(),
            strategy_id: strat.into(),
            chain: "hyperliquid".into(),
            symbol: "ENA".into(),
            token_address: hl_token_key("ENA"),
            pool_address: hl_pool_key("ENA"),
            side: Some("LONG".into()),
            size_coins: Some(200.0),
            sz_decimals: Some(0),
            entry_px_usd: 100.0,
            current_px_usd: 102.20,
            oracle_px_usd: Some(102.20),
            peak_px_usd: 102.50,
            peak_gain_pct: 2.50,
            initial_cost_usd: 8_000.0,
            remaining_cost_usd: 8_000.0,
            current_value_usd: 8_440.0,
            fees_paid_usd: 9.0,
            realized_pnl_usd: Some(-9.0),
            trade_fee_bps: Some(HL_TAKER_FEE_BPS),
            target_wave_tp_px_usd: 103.0,
            resting_tp_px_usd: Some(103.0),
            stop_loss_px_usd: 98.50,
            initial_sl_dist_pct: Some(0.015),
            v1014_fp_ret_div_o1: with_v14.then_some(0.60),
            v1014_part18_o1: with_v14.then_some(0.95),
            v1014_f_flip72_o1: with_v14.then_some(0.75),
            v1014_vov72_o1: with_v14.then_some(0.45),
            max_hold_seconds: 9_000.0,
            opened_at_epoch: (entry_bar_close + 2) as f64,
            ..Default::default()
        };

        // Stage-2 coupled `L6 (4e-6)` + `L8 (1.2e-5)` = `1.6e-5`:
        let mut p0 = mk_pos(STRATEGY_SLEEVE_A, false);
        let mut p1 = mk_pos(STRATEGY_SLEEVE_A, true);
        let _ = store
            .evaluate_open_position(&mut p0, (entry_bar_close + 300) as f64)
            .unwrap();
        let _ = store
            .evaluate_open_position(&mut p1, (entry_bar_close + 300) as f64)
            .unwrap();
        assert!(((p1.stop_loss_px_usd - p0.stop_loss_px_usd) - 100.0 * 0.000_016).abs() < 1e-12);

        // Tier-1 (`+1805s`): `L7 (0.00028)` + `L8 (0.00035)` + `L9 CA (0.00300 on A, 0.0 on B)`:
        let c_30 = closed_prefix(&bars.iter().copied().collect(), entry_bar_close + 900);
        let (_, _, _, atr15_30) =
            compute_zarattini_bands(&c_30, entry_bar_close + 900).expect("zar 30m");
        let c_45 = closed_prefix(&bars.iter().copied().collect(), entry_bar_close + 2 * 900);
        let (_, _, _, atr15_45) =
            compute_zarattini_bands(&c_45, entry_bar_close + 2 * 900).expect("zar 45m");

        store.update_coin_ctx(HlCoinCtx {
            coin: "ENA".into(),
            sz_decimals: 0,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 80_000_000.0,
            open_interest_usd: 25_000_000.0,
            funding_1h: 0.000_005,
            oracle_px: 100.10,
            mark_px: 100.10,
            premium_bps: 1.0,
            updated_at_epoch: (entry_bar_close + 1_805) as f64,
        });
        store.update_book(sample_book("ENA", 100.10, (entry_bar_close + 1_805) as f64));
        let mut p_a = HftPosition {
            peak_px_usd: 100.10,
            peak_gain_pct: 0.10,
            current_px_usd: 100.10,
            oracle_px_usd: Some(100.10),
            ..mk_pos(STRATEGY_SLEEVE_A, true)
        };
        let mut p_b = HftPosition {
            peak_px_usd: 100.10,
            peak_gain_pct: 0.10,
            current_px_usd: 100.10,
            oracle_px_usd: Some(100.10),
            ..mk_pos(STRATEGY_SLEEVE_B, true)
        };
        let _ = store
            .evaluate_open_position(&mut p_a, (entry_bar_close + 1_805) as f64)
            .unwrap();
        let _ = store
            .evaluate_open_position(&mut p_b, (entry_bar_close + 1_805) as f64)
            .unwrap();
        let d_a_30 = (0.015 - (0.00028 + 0.00035 + 0.00300) * atr15_30)
            .max(HL_SLEEVE_A_V1013_SHAVE_MIN_DIST);
        let d_b_30 =
            (0.015 - (0.00028 + 0.00035) * atr15_30).max(HL_SLEEVE_BC_V1013_SHAVE_MIN_DIST);
        assert!((p_a.stop_loss_px_usd - 100.0 * (1.0 - d_a_30)).abs() < 1e-12);
        assert!((p_b.stop_loss_px_usd - 100.0 * (1.0 - d_b_30)).abs() < 1e-12);

        // Tier-2 (`+2705s`): next 15m bar (`tc_15m = entry_bar_close + 2700`) fires `L6 (0.00030)` + `L7..L9`:
        store.update_coin_ctx(HlCoinCtx {
            coin: "ENA".into(),
            sz_decimals: 0,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 80_000_000.0,
            open_interest_usd: 25_000_000.0,
            funding_1h: 0.000_005,
            oracle_px: 100.10,
            mark_px: 100.10,
            premium_bps: 1.0,
            updated_at_epoch: (entry_bar_close + 2_705) as f64,
        });
        store.update_book(sample_book("ENA", 100.10, (entry_bar_close + 2_705) as f64));
        let _ = store
            .evaluate_open_position(&mut p_a, (entry_bar_close + 2_705) as f64)
            .unwrap();
        let d_a_45 = (d_a_30 - (0.00030 + 0.00028 + 0.00035 + 0.00300) * atr15_45)
            .max(HL_SLEEVE_A_V1013_SHAVE_MIN_DIST);
        assert!((p_a.stop_loss_px_usd - 100.0 * (1.0 - d_a_45)).abs() < 1e-12);
    }

    #[test]
    fn v1015_o1_pack_satisfies_invariances_72h_ring_396_golden_fixture_and_canary_sizing() {
        // 1. Canary Live ($500 base capital) proportional sizing verification:
        let store = HlPerpStore::new();
        store.update_coin_ctx(HlCoinCtx {
            coin: "NEAR".into(),
            sz_decimals: 1,
            max_leverage: 10,
            is_delisted: false,
            day_ntl_vlm: 25_000_000.0,
            open_interest_usd: 15_000_000.0,
            funding_1h: 0.000_012_5,
            oracle_px: 2.25,
            mark_px: 2.25,
            premium_bps: 0.0,
            updated_at_epoch: 1_800_000_000.0,
        });
        store.update_book(sample_book("NEAR", 2.25, 1_800_000_000.0));
        let (scale_500, dd_500) = store.compute_sizing_scale(500.0, 500.0, false);
        assert!(!dd_500);
        assert!((scale_500 - 2.50 * 0.05).abs() < 1e-12);
        let sig_canary = HlCandidateSignal {
            strategy_id: STRATEGY_SLEEVE_A,
            coin: "NEAR".into(),
            side: PerpSide::Short,
            target_notional_usd: round2(HL_SLEEVE_A_BASE_NOTIONAL_USD * scale_500),
            max_loss_usd: round2(HL_SLEEVE_A_BASE_RISK_USD * scale_500),
            sl_dist_pct: 0.0085,
            tp_dist_pct: 0.0150,
            max_hold_seconds: 9_000.0,
            dynamic_band_px_usd: None,
            sleeve_b_whip_comb: None,
            sleeve_b_z4_72h: None,
            sleeve_b_ps_24h: None,
            sleeve_b_s_acc_72h: None,
            sleeve_b_z24_orth: None,
            sleeve_b_clv_orth3: None,
            sleeve_b_vr18_o1: None,
            sleeve_b_sv72_o1: None,
            v1013_c18n_o1: None,
            v1013_fb1c_o1: None,
            v1013_kf48p_o1: None,
            v1013_f_disp_o1: None,
            v1013_brcp_o1: None,
            v1014_fp_ret_div_o1: None,
            v1014_part18_o1: None,
            v1014_f_flip72_o1: None,
            v1014_vov72_o1: None,
            v1015_clv_acc12_48_o1: None,
            v1015_n_tail18_72_o1: None,
            v1015_r_ac1_24_72_o1: None,
            v1015_n_nt_ac1_72_o1: None,
            v1015_n_p_imp12_72_o1: None,
            sleeve_b_is_rollover: false,
            score: 91.0,
            reason: "canary 500 test".into(),
        };
        let fill_canary = store
            .plan_hl_entry_for_capital(&sig_canary, 500.0, 500.0, 1_800_000_000.0)
            .expect("canary $500 fill");
        assert!(fill_canary.notional_usd >= 11.0 && fill_canary.notional_usd <= 350.0);
        assert!((fill_canary.margin_usd - round2(fill_canary.notional_usd / 2.50)).abs() <= 0.05);

        // 2. 6/6 structural invariances + 18x22 `< 1e-12` Golden Fixture Parity:
        {
            let doc15: Value =
                serde_json::from_str(include_str!("../tests/fixtures/cs18_o1.json")).unwrap();
            let doc11 = &doc15;
            let tc_ref = doc15["tc"].as_i64().unwrap();
            let mut bars_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut bars_73_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut bars_025_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut bars_100n_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut bars_inv_map: HashMap<String, VecDeque<HlCandleBar>> = HashMap::new();
            let mut fh_rate_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            let mut fh_prem_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            let mut fh_rate_100: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            let mut fh_prem_100: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            let mut fh_rate_inv: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            let mut fh_prem_inv: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
            let cut_73 = tc_ref - 73 * 3_600;
            for &coin in HL_PERP_UNIVERSE {
                let bars: VecDeque<HlCandleBar> = doc11["coins"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| HlCandleBar {
                        open_sec: r[0].as_i64().unwrap(),
                        open: r[1].as_f64().unwrap(),
                        high: r[2].as_f64().unwrap(),
                        low: r[3].as_f64().unwrap(),
                        close: r[4].as_f64().unwrap(),
                        volume_usd: r[5].as_f64().unwrap(),
                        num_trades: r[6].as_u64().unwrap(),
                    })
                    .collect();
                bars_73_map.insert(
                    coin.to_string(),
                    bars.iter()
                        .copied()
                        .filter(|b| b.open_sec >= cut_73)
                        .collect(),
                );
                bars_025_map.insert(
                    coin.to_string(),
                    bars.iter()
                        .map(|b| HlCandleBar {
                            open: b.open * 0.91,
                            high: b.high * 0.25,
                            low: b.low * 0.25,
                            close: b.close * 0.25,
                            ..*b
                        })
                        .collect(),
                );
                bars_100n_map.insert(
                    coin.to_string(),
                    bars.iter()
                        .map(|b| HlCandleBar {
                            open: b.open * 1.07,
                            volume_usd: b.volume_usd * 100.0,
                            num_trades: b.num_trades * 100,
                            ..*b
                        })
                        .collect(),
                );
                bars_inv_map.insert(
                    coin.to_string(),
                    bars.iter()
                        .map(|b| HlCandleBar {
                            open: 1.0 / b.open,
                            high: 1.0 / b.low,
                            low: 1.0 / b.high,
                            close: 1.0 / b.close,
                            ..*b
                        })
                        .collect(),
                );
                bars_map.insert(coin.to_string(), bars);
                let fhr: Vec<(i64, f64)> = doc15["fh_rate"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                let fhp: Vec<(i64, f64)> = doc15["fh_prem"][coin]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|r| (r[0].as_i64().unwrap(), r[1].as_f64().unwrap()))
                    .collect();
                fh_rate_100.insert(
                    coin.to_string(),
                    fhr.iter().map(|&(t, v)| (t, v * 100.0)).collect(),
                );
                fh_prem_100.insert(
                    coin.to_string(),
                    fhp.iter().map(|&(t, v)| (t, v * 100.0)).collect(),
                );
                fh_rate_inv.insert(
                    coin.to_string(),
                    fhr.iter().map(|&(t, v)| (t, -v)).collect(),
                );
                fh_prem_inv.insert(
                    coin.to_string(),
                    fhp.iter().map(|&(t, v)| (t, -v)).collect(),
                );
                fh_rate_map.insert(coin.to_string(), fhr);
                fh_prem_map.insert(coin.to_string(), fhp);
            }
            let m15 =
                compute_v1014_o1_72h_from_deques(&bars_map, &fh_rate_map, &fh_prem_map, tc_ref);
            let m15_73 =
                compute_v1014_o1_72h_from_deques(&bars_73_map, &fh_rate_map, &fh_prem_map, tc_ref);
            let m15_025 =
                compute_v1014_o1_72h_from_deques(&bars_025_map, &fh_rate_map, &fh_prem_map, tc_ref);
            let m15_100n = compute_v1014_o1_72h_from_deques(
                &bars_100n_map,
                &fh_rate_map,
                &fh_prem_map,
                tc_ref,
            );
            let m15_100fp =
                compute_v1014_o1_72h_from_deques(&bars_map, &fh_rate_100, &fh_prem_100, tc_ref);
            let m15_inv =
                compute_v1014_o1_72h_from_deques(&bars_inv_map, &fh_rate_inv, &fh_prem_inv, tc_ref);

            let mut n_checks = 0_usize;
            for &coin in HL_PERP_UNIVERSE {
                let exp = &doc15["v1015"][coin];
                let pk = m15[coin];
                let pk73 = m15_73[coin];
                assert_eq!(
                    pk.clv_acc12_48_o1, pk73.clv_acc12_48_o1,
                    "{coin} clv_acc 73h"
                );
                assert_eq!(
                    pk.n_tail18_72_o1, pk73.n_tail18_72_o1,
                    "{coin} n_tail18 73h"
                );
                assert_eq!(pk.r_ac1_24_72_o1, pk73.r_ac1_24_72_o1, "{coin} r_ac1 73h");
                assert_eq!(
                    pk.n_nt_ac1_72_o1, pk73.n_nt_ac1_72_o1,
                    "{coin} n_nt_ac1 73h"
                );
                assert_eq!(
                    pk.n_p_imp12_72_o1, pk73.n_p_imp12_72_o1,
                    "{coin} n_p_imp12 73h"
                );

                for pk_alt in [m15_025[coin], m15_100n[coin], m15_100fp[coin]] {
                    assert!((pk.clv_acc12_48_o1.0 - pk_alt.clv_acc12_48_o1.0).abs() < 1e-12);
                    assert!((pk.clv_acc12_48_o1.1 - pk_alt.clv_acc12_48_o1.1).abs() < 1e-12);
                    assert!((pk.n_tail18_72_o1 - pk_alt.n_tail18_72_o1).abs() < 1e-12);
                    assert!((pk.r_ac1_24_72_o1 - pk_alt.r_ac1_24_72_o1).abs() < 1e-12);
                    assert!((pk.n_nt_ac1_72_o1 - pk_alt.n_nt_ac1_72_o1).abs() < 1e-12);
                    assert!(
                        (pk.n_p_imp12_72_o1.unwrap().0 - pk_alt.n_p_imp12_72_o1.unwrap().0).abs()
                            < 1e-12
                    );
                }
                let pki = m15_inv[coin];
                assert!((pk.clv_acc12_48_o1.0 - pki.clv_acc12_48_o1.1).abs() < 1e-12);
                assert!((pk.clv_acc12_48_o1.1 - pki.clv_acc12_48_o1.0).abs() < 1e-12);
                assert!((pk.n_tail18_72_o1 - pki.n_tail18_72_o1).abs() < 1e-12);
                assert!((pk.r_ac1_24_72_o1 - pki.r_ac1_24_72_o1).abs() < 1e-12);
                assert!((pk.n_nt_ac1_72_o1 - pki.n_nt_ac1_72_o1).abs() < 1e-12);
                assert!(
                    (pk.n_p_imp12_72_o1.unwrap().0 - pki.n_p_imp12_72_o1.unwrap().1).abs() < 1e-12
                );
                assert!(
                    (pk.n_p_imp12_72_o1.unwrap().1 - pki.n_p_imp12_72_o1.unwrap().0).abs() < 1e-12
                );

                let fb = pk.fb1c_o1.unwrap();
                let fd = pk.f_disp_o1.unwrap();
                let fprd = pk.fp_ret_div_o1.unwrap();
                let fflp = pk.f_flip72_o1.unwrap();
                let npimp = pk.n_p_imp12_72_o1.unwrap();
                for (lbl, got) in [
                    ("clv_acc12_48_o1_L", pk.clv_acc12_48_o1.0),
                    ("clv_acc12_48_o1_S", pk.clv_acc12_48_o1.1),
                    ("n_tail18_72_o1", pk.n_tail18_72_o1),
                    ("r_ac1_24_72_o1", pk.r_ac1_24_72_o1),
                    ("n_nt_ac1_72_o1", pk.n_nt_ac1_72_o1),
                    ("n_p_imp12_72_o1_L", npimp.0),
                    ("n_p_imp12_72_o1_S", npimp.1),
                    (
                        "ewt_C_100",
                        eval_v1015_sc_entry_weight(1.00, Some(pk.clv_acc12_48_o1.1), false),
                    ),
                    (
                        "ewt_C_060",
                        eval_v1015_sc_entry_weight(0.60, Some(pk.clv_acc12_48_o1.1), false),
                    ),
                    (
                        "shv900_A_L",
                        eval_v1015_s01_shave(
                            STRATEGY_SLEEVE_A,
                            900,
                            780.0,
                            false,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(pk.r_ac1_24_72_o1),
                            Some(pk.n_nt_ac1_72_o1),
                        ),
                    ),
                    (
                        "shv900_B_L",
                        eval_v1015_s01_shave(
                            STRATEGY_SLEEVE_B,
                            900,
                            780.0,
                            false,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(pk.r_ac1_24_72_o1),
                            Some(pk.n_nt_ac1_72_o1),
                        ),
                    ),
                    (
                        "shv1800_A_L",
                        eval_v1015_s01_shave(
                            STRATEGY_SLEEVE_A,
                            1_800,
                            1_680.0,
                            false,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(pk.r_ac1_24_72_o1),
                            Some(pk.n_nt_ac1_72_o1),
                        ),
                    ),
                    (
                        "shv1800_A_S",
                        eval_v1015_s01_shave(
                            STRATEGY_SLEEVE_A,
                            1_800,
                            1_680.0,
                            false,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(pk.r_ac1_24_72_o1),
                            Some(pk.n_nt_ac1_72_o1),
                        ),
                    ),
                    (
                        "shv1800_C_S",
                        eval_v1015_s01_shave(
                            STRATEGY_SLEEVE_C,
                            1_800,
                            1_680.0,
                            false,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(pk.r_ac1_24_72_o1),
                            Some(pk.n_nt_ac1_72_o1),
                        ),
                    ),
                    (
                        "shv3600_A_L",
                        eval_v1015_s01_shave(
                            STRATEGY_SLEEVE_A,
                            3_600,
                            3_480.0,
                            false,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(pk.r_ac1_24_72_o1),
                            Some(pk.n_nt_ac1_72_o1),
                        ),
                    ),
                    (
                        "shv3600_B_L",
                        eval_v1015_s01_shave(
                            STRATEGY_SLEEVE_B,
                            3_600,
                            3_480.0,
                            false,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(pk.r_ac1_24_72_o1),
                            Some(pk.n_nt_ac1_72_o1),
                        ),
                    ),
                    (
                        "shv3600_C_S",
                        eval_v1015_s01_shave(
                            STRATEGY_SLEEVE_C,
                            3_600,
                            3_480.0,
                            false,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(pk.r_ac1_24_72_o1),
                            Some(pk.n_nt_ac1_72_o1),
                        ),
                    ),
                    (
                        "s2_A_L",
                        eval_v1015_s2_d_add(
                            STRATEGY_SLEEVE_A,
                            false,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(npimp.0),
                        ),
                    ),
                    (
                        "s2_A_S",
                        eval_v1015_s2_d_add(
                            STRATEGY_SLEEVE_A,
                            false,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(npimp.1),
                        ),
                    ),
                    (
                        "s2_B_L",
                        eval_v1015_s2_d_add(
                            STRATEGY_SLEEVE_B,
                            false,
                            Some(pk.c18n_o1.0),
                            Some(fb.0),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(npimp.0),
                        ),
                    ),
                    (
                        "s2_B_S",
                        eval_v1015_s2_d_add(
                            STRATEGY_SLEEVE_B,
                            false,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(npimp.1),
                        ),
                    ),
                    (
                        "s2_C_S",
                        eval_v1015_s2_d_add(
                            STRATEGY_SLEEVE_C,
                            false,
                            Some(pk.c18n_o1.1),
                            Some(fb.1),
                            Some(pk.kf48p_o1),
                            Some(fd),
                            Some(pk.brcp_o1),
                            Some(fprd),
                            Some(pk.part18_o1),
                            Some(fflp),
                            Some(pk.vov72_o1),
                            Some(pk.n_tail18_72_o1),
                            Some(npimp.1),
                        ),
                    ),
                ] {
                    let want = exp[lbl].as_f64().unwrap();
                    let err = (got - want).abs();
                    assert!(
                        err < 1e-12,
                        "{coin}.{lbl}: got {got}, want {want}, err {err}"
                    );
                    n_checks += 1;
                }
            }
            assert_eq!(n_checks, 18 * 22);
        }
    }

    #[test]
    fn v1015_oneshot_post_pkl_blind_live_oos_head_to_head() {
        if std::env::var("RUN_ONESHOT_LIVE_OOS").is_err() {
            return;
        }
        let p_raw = archive_fixture("post_pkl_live_info.json");
        assert!(
            p_raw.exists(),
            "Missing offline OOS data at {}",
            p_raw.display()
        );
        let doc: Value = serde_json::from_str(&std::fs::read_to_string(p_raw).unwrap()).unwrap();
        let tc_pkl = doc["tc_pkl"].as_i64().unwrap();
        let cut_s = doc["fetch_utc_s"].as_i64().unwrap();

        // Parse meta & asset contexts
        let mut meta_map: HashMap<String, (u32, u32, f64)> = HashMap::new();
        if let Some(arr) = doc["meta_ctxs"].as_array() {
            if arr.len() >= 2 {
                if let (Some(u_arr), Some(c_arr)) =
                    (arr[0]["universe"].as_array(), arr[1].as_array())
                {
                    for (u, c) in u_arr.iter().zip(c_arr.iter()) {
                        if let Some(nm) = u["name"].as_str() {
                            let szd = u["szDecimals"].as_u64().unwrap_or(2) as u32;
                            let ml = u["maxLeverage"].as_u64().unwrap_or(5) as u32;
                            let dv = c["dayNtlVlm"]
                                .as_str()
                                .and_then(|s| s.parse::<f64>().ok())
                                .unwrap_or(25_000_000.0);
                            meta_map.insert(nm.to_string(), (szd, ml, dv));
                        }
                    }
                }
            }
        }

        // Parse relative L2 books, 5m/15m bars, and hourly settled fundingHistory
        type Levels = Vec<(f64, f64)>;
        let mut rel_books: HashMap<String, (Levels, Levels)> = HashMap::new();
        let mut c5_map: HashMap<String, HashMap<i64, HlCandleBar>> = HashMap::new();
        let mut c15_map: HashMap<String, HashMap<i64, HlCandleBar>> = HashMap::new();
        let mut fhr_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();
        let mut fhp_map: HashMap<String, Vec<(i64, f64)>> = HashMap::new();

        for &coin in HL_PERP_UNIVERSE {
            let cobj = &doc["coins"][coin];
            let mut m5 = HashMap::new();
            for x in cobj["c5"].as_array().unwrap() {
                let t = x["t"].as_i64().unwrap() / 1_000;
                if t + 300 <= cut_s {
                    let o = x["o"].as_str().unwrap().parse::<f64>().unwrap();
                    let h = x["h"].as_str().unwrap().parse::<f64>().unwrap();
                    let l = x["l"].as_str().unwrap().parse::<f64>().unwrap();
                    let cl = x["c"].as_str().unwrap().parse::<f64>().unwrap();
                    let v = x["v"].as_str().unwrap().parse::<f64>().unwrap();
                    let n = x["n"].as_u64().unwrap();
                    m5.insert(
                        t,
                        HlCandleBar {
                            open_sec: t,
                            open: o,
                            high: h,
                            low: l,
                            close: cl,
                            volume_usd: v * ((h + l + cl) / 3.0),
                            num_trades: n,
                        },
                    );
                }
            }
            c5_map.insert(coin.to_string(), m5);

            let mut m15 = HashMap::new();
            for x in cobj["c15"].as_array().unwrap() {
                let t = x["t"].as_i64().unwrap() / 1_000;
                if t + 900 <= cut_s {
                    let o = x["o"].as_str().unwrap().parse::<f64>().unwrap();
                    let h = x["h"].as_str().unwrap().parse::<f64>().unwrap();
                    let l = x["l"].as_str().unwrap().parse::<f64>().unwrap();
                    let cl = x["c"].as_str().unwrap().parse::<f64>().unwrap();
                    let v = x["v"].as_str().unwrap().parse::<f64>().unwrap();
                    let n = x["n"].as_u64().unwrap();
                    m15.insert(
                        t,
                        HlCandleBar {
                            open_sec: t,
                            open: o,
                            high: h,
                            low: l,
                            close: cl,
                            volume_usd: v * ((h + l + cl) / 3.0),
                            num_trades: n,
                        },
                    );
                }
            }
            c15_map.insert(coin.to_string(), m15);

            let mut fh_by_h: std::collections::BTreeMap<i64, (f64, f64)> =
                std::collections::BTreeMap::new();
            for x in cobj["fh"].as_array().unwrap() {
                let th = (x["time"].as_i64().unwrap() / 1_000 / 3_600) * 3_600;
                let fr = x["fundingRate"].as_str().unwrap().parse::<f64>().unwrap() * 10_000.0;
                let pr = x["premium"].as_str().unwrap().parse::<f64>().unwrap() * 10_000.0;
                fh_by_h.insert(th, (fr, pr));
            }
            fhr_map.insert(
                coin.to_string(),
                fh_by_h.iter().map(|(&k, &(r, _))| (k, r)).collect(),
            );
            fhp_map.insert(
                coin.to_string(),
                fh_by_h.iter().map(|(&k, &(_, p))| (k, p)).collect(),
            );

            let lvs = &cobj["l2"]["levels"];
            let mut rb = Vec::new();
            let mut ra = Vec::new();
            if let Some(arr) = lvs.as_array() {
                if arr.len() >= 2 {
                    let bids: Vec<(f64, f64)> = arr[0]
                        .as_array()
                        .unwrap()
                        .iter()
                        .take(20)
                        .map(|lv| {
                            (
                                lv["px"].as_str().unwrap().parse::<f64>().unwrap(),
                                lv["sz"].as_str().unwrap().parse::<f64>().unwrap(),
                            )
                        })
                        .filter(|&(p, s)| p > 0.0 && s > 0.0)
                        .collect();
                    let asks: Vec<(f64, f64)> = arr[1]
                        .as_array()
                        .unwrap()
                        .iter()
                        .take(20)
                        .map(|lv| {
                            (
                                lv["px"].as_str().unwrap().parse::<f64>().unwrap(),
                                lv["sz"].as_str().unwrap().parse::<f64>().unwrap(),
                            )
                        })
                        .filter(|&(p, s)| p > 0.0 && s > 0.0)
                        .collect();
                    if !bids.is_empty() && !asks.is_empty() {
                        let mid = 0.5 * (bids[0].0 + asks[0].0);
                        rb = bids.into_iter().map(|(p, s)| (p / mid, p * s)).collect();
                        ra = asks.into_iter().map(|(p, s)| (p / mid, p * s)).collect();
                    }
                }
            }
            if rb.is_empty() || ra.is_empty() {
                for i in 0..10 {
                    let off = 0.0001 * ((i + 1) as f64);
                    rb.push((1.0 - off, 50_000.0));
                    ra.push((1.0 + off, 50_000.0));
                }
            }
            rel_books.insert(coin.to_string(), (rb, ra));
        }

        // Common post-PKL 5m & 15m grids
        let mut com5: Vec<i64> = c5_map["BTC"]
            .keys()
            .copied()
            .filter(|&t| {
                t >= tc_pkl && HL_PERP_UNIVERSE.iter().all(|&c| c5_map[c].contains_key(&t))
            })
            .collect();
        com5.sort_unstable();
        let mut com15: Vec<i64> = c15_map["BTC"]
            .keys()
            .copied()
            .filter(|&t| {
                t >= tc_pkl
                    && HL_PERP_UNIVERSE
                        .iter()
                        .all(|&c| c15_map[c].contains_key(&t))
            })
            .collect();
        com15.sort_unstable();

        let mk_scaled_book =
            |coin: &str, mid: f64, epoch: f64, spread_mult: f64, unif: bool| -> HlBookSnapshot {
                let (bids, asks) = if unif {
                    let mut b = Vec::with_capacity(10);
                    let mut a = Vec::with_capacity(10);
                    for i in 0..10 {
                        let off = (0.0001 + 0.00015 * (i as f64)) * spread_mult;
                        let bp = mid * (1.0 - off);
                        let ap = mid * (1.0 + off);
                        b.push((bp, 35_000.0 / bp));
                        a.push((ap, 35_000.0 / ap));
                    }
                    (b, a)
                } else {
                    let (rb, ra) = &rel_books[coin];
                    let b: Vec<(f64, f64)> = rb
                        .iter()
                        .map(|&(r, usd)| {
                            let px = mid * (1.0 + (r - 1.0) * spread_mult).max(1e-6);
                            (px, usd / px)
                        })
                        .collect();
                    let a: Vec<(f64, f64)> = ra
                        .iter()
                        .map(|&(r, usd)| {
                            let px = mid * (1.0 + (r - 1.0) * spread_mult);
                            (px, usd / px)
                        })
                        .collect();
                    (b, a)
                };
                let bb = bids[0].0;
                let ba = asks[0].0.max(bb * 1.00001);
                let m = 0.5 * (bb + ba);
                let b5: f64 = bids.iter().take(5).map(|(p, s)| p * s).sum();
                let a5: f64 = asks.iter().take(5).map(|(p, s)| p * s).sum();
                HlBookSnapshot {
                    coin: coin.to_string(),
                    bids,
                    asks,
                    updated_at_epoch: epoch,
                    mid_px: m,
                    spread_bps: ((ba - bb) / m) * 10_000.0,
                    half_spread_px: 0.5 * (ba - bb),
                    top5_depth_usd: b5 + a5,
                    obi_5: if b5 + a5 > 0.0 {
                        (b5 - a5) / (b5 + a5)
                    } else {
                        0.0
                    },
                }
            };

        let run_sim = |ver: HlO1StackVersion,
                       use_5m: bool,
                       comp: bool,
                       spread_mult: f64,
                       unif_book: bool,
                       fee_mult: f64|
         -> (f64, f64, usize) {
            let store = HlPerpStore::new();
            store.set_o1_stack_version(ver);
            for &coin in HL_PERP_UNIVERSE {
                let mut pre5: Vec<HlCandleBar> = c5_map[coin]
                    .values()
                    .copied()
                    .filter(|b| b.open_sec < tc_pkl)
                    .collect();
                pre5.sort_by_key(|b| b.open_sec);
                store.upsert_candles(coin, false, &pre5);

                let mut pre15: Vec<HlCandleBar> = c15_map[coin]
                    .values()
                    .copied()
                    .filter(|b| b.open_sec < tc_pkl)
                    .collect();
                pre15.sort_by_key(|b| b.open_sec);
                store.upsert_candles(coin, true, &pre15);

                let fhr_pre: Vec<(i64, f64)> = fhr_map[coin]
                    .iter()
                    .copied()
                    .filter(|&(t, _)| t <= tc_pkl)
                    .collect();
                let fhp_pre: Vec<(i64, f64)> = fhp_map[coin]
                    .iter()
                    .copied()
                    .filter(|&(t, _)| t <= tc_pkl)
                    .collect();
                store.upsert_settled_funding_rate_history(coin, &fhr_pre);
                store.upsert_settled_funding_history(coin, &fhp_pre);
                store.seed_premium_history(coin, &fhp_pre);
            }
            store.seed_startup_watermarks(tc_pkl as f64);
            store.set_warmup_ready(true);

            let cap = 50_000.0_f64;
            let mut cash = cap;
            let mut peak_eq = cap;
            let mut max_dd = 0.0_f64;
            let mut n_exits = 0_usize;
            let mut open_pos: std::collections::BTreeMap<String, HftPosition> =
                std::collections::BTreeMap::new();
            let mut cooldowns: std::collections::BTreeMap<String, f64> =
                std::collections::BTreeMap::new();

            let grid = if use_5m { &com5 } else { &com15 };
            let step = if use_5m { 300_i64 } else { 900_i64 };

            for (gi, &t_open) in grid.iter().enumerate() {
                let tc = t_open + step;
                // Update funding history if crossing hour
                if tc % 3_600 == 0 {
                    for &coin in HL_PERP_UNIVERSE {
                        if let Ok(idx) = fhr_map[coin].binary_search_by_key(&tc, |&(t, _)| t) {
                            store.upsert_settled_funding_rate_history(coin, &[fhr_map[coin][idx]]);
                        }
                        if let Ok(idx) = fhp_map[coin].binary_search_by_key(&tc, |&(t, _)| t) {
                            store.upsert_settled_funding_history(coin, &[fhp_map[coin][idx]]);
                        }
                    }
                }

                // 1. Pessimistic intra-bar exit path on open positions: adverse -> favorable -> close
                let held_keys: Vec<String> = open_pos.keys().cloned().collect();
                for tkey in held_keys {
                    let sym = open_pos[&tkey].symbol.clone();
                    let is_short = open_pos[&tkey].is_short();
                    let bar = if use_5m {
                        c5_map[&sym][&t_open]
                    } else {
                        c15_map[&sym][&t_open]
                    };
                    let (adv_px, fav_px) = if is_short {
                        (bar.high, bar.low)
                    } else {
                        (bar.low, bar.high)
                    };
                    let (szd, ml, dv) =
                        meta_map.get(&sym).copied().unwrap_or((2, 10, 25_000_000.0));
                    let f1h = fhr_map[&sym]
                        .iter()
                        .rev()
                        .find(|&&(th, _)| th < tc)
                        .map_or(0.0, |&(_, r)| r / 10_000.0);
                    let p1h = fhp_map[&sym]
                        .iter()
                        .rev()
                        .find(|&&(th, _)| th < tc)
                        .map_or(0.0, |&(_, p)| p);

                    // Ensure closed 15m bar is upserted before 15m close-back / shave evaluation
                    if tc % 900 == 0 {
                        let t15 = tc - 900;
                        if let Some(&b15) = c15_map[&sym].get(&t15) {
                            store.upsert_candles(&sym, true, &[b15]);
                        }
                    }
                    if use_5m {
                        store.upsert_candles(&sym, false, &[bar]);
                    }

                    let mut exited = false;
                    for &(sub_px, sub_ep) in &[
                        (adv_px, (t_open + step / 3) as f64),
                        (fav_px, (t_open + (2 * step) / 3) as f64),
                        (bar.close, (tc + 1) as f64),
                    ] {
                        store.update_coin_ctx(HlCoinCtx {
                            coin: sym.clone(),
                            sz_decimals: szd,
                            max_leverage: ml,
                            is_delisted: false,
                            funding_1h: f1h,
                            open_interest_usd: 25_000_000.0,
                            day_ntl_vlm: dv.max(10_000_000.0),
                            oracle_px: sub_px,
                            mark_px: sub_px,
                            premium_bps: p1h,
                            updated_at_epoch: sub_ep,
                        });
                        store.update_book(mk_scaled_book(
                            &sym,
                            sub_px,
                            sub_ep,
                            spread_mult,
                            unif_book,
                        ));
                        let mut pos = open_pos.get(&tkey).unwrap().clone();
                        if let Some(dec) = store.evaluate_open_position(&mut pos, sub_ep) {
                            if dec.should_exit {
                                let extra_fee =
                                    round2(dec.exit_fee_usd * (fee_mult - 1.0).max(0.0));
                                let proceeds = (dec.proceeds_usd - extra_fee).max(0.0);
                                cash = round2(cash + proceeds);
                                let cd_key = if pos.strategy_id == STRATEGY_SLEEVE_C {
                                    hl_sleeve_c_cooldown_key(&pos.symbol)
                                } else {
                                    tkey.clone()
                                };
                                let cd_dur = if pos.strategy_id == STRATEGY_SLEEVE_C {
                                    HL_SLEEVE_C_COOLDOWN_SECONDS
                                } else if pos.strategy_id == STRATEGY_SLEEVE_B {
                                    HL_SLEEVE_B_COOLDOWN_SECONDS
                                } else {
                                    HL_COOLDOWN_SECONDS
                                };
                                cooldowns.insert(cd_key, sub_ep + cd_dur);
                                open_pos.remove(&tkey);
                                n_exits += 1;
                                exited = true;
                                break;
                            } else {
                                open_pos.insert(tkey.clone(), pos);
                            }
                        }
                    }
                    let _ = exited;
                }

                // Upsert closed bars across all 18 coins at tc
                for &coin in HL_PERP_UNIVERSE {
                    if use_5m {
                        if let Some(&b5) = c5_map[coin].get(&t_open) {
                            store.upsert_candles(coin, false, &[b5]);
                        }
                    }
                    if tc % 900 == 0 {
                        let t15 = tc - 900;
                        if let Some(&b15) = c15_map[coin].get(&t15) {
                            store.upsert_candles(coin, true, &[b15]);
                        }
                    }
                    let cl_px = if use_5m {
                        c5_map[coin][&t_open].close
                    } else {
                        c15_map[coin][&t_open].close
                    };
                    let (szd, ml, dv) =
                        meta_map.get(coin).copied().unwrap_or((2, 10, 25_000_000.0));
                    let f1h = fhr_map[coin]
                        .iter()
                        .rev()
                        .find(|&&(th, _)| th < tc)
                        .map_or(0.0, |&(_, r)| r / 10_000.0);
                    let p1h = fhp_map[coin]
                        .iter()
                        .rev()
                        .find(|&&(th, _)| th < tc)
                        .map_or(0.0, |&(_, p)| p);
                    let eval_ep = (tc + 1) as f64;
                    store.update_coin_ctx(HlCoinCtx {
                        coin: coin.to_string(),
                        sz_decimals: szd,
                        max_leverage: ml,
                        is_delisted: false,
                        funding_1h: f1h,
                        open_interest_usd: 25_000_000.0,
                        day_ntl_vlm: dv.max(10_000_000.0),
                        oracle_px: cl_px,
                        mark_px: cl_px,
                        premium_bps: p1h,
                        updated_at_epoch: eval_ep,
                    });
                    store.update_book(mk_scaled_book(coin, cl_px, eval_ep, spread_mult, unif_book));
                }

                let inv_mtm: f64 = open_pos.values().map(|p| p.current_value_usd).sum();
                let eq = round2(cash + inv_mtm);
                peak_eq = peak_eq.max(eq);
                max_dd = max_dd.max((peak_eq - eq) / peak_eq.max(1e-12));

                if gi + 1 >= grid.len() {
                    continue;
                }
                let next_open = grid[gi + 1];
                let eval_ep = (tc + 1) as f64;
                let eq_for_size = if comp { eq } else { cap };
                let sigs = store.evaluate_entry_signals_scaled(
                    eval_ep,
                    eq_for_size,
                    cap,
                    &open_pos,
                    &cooldowns,
                );
                for sig in sigs {
                    if open_pos.len() >= HL_MAX_TOTAL_PERP_SLOTS {
                        break;
                    }
                    let tkey = hl_token_key(&sig.coin);
                    if open_pos.contains_key(&tkey) {
                        continue;
                    }
                    let nop = if use_5m {
                        c5_map[&sig.coin][&next_open].open
                    } else {
                        c15_map[&sig.coin][&next_open].open
                    };
                    store.update_book(mk_scaled_book(
                        &sig.coin,
                        nop,
                        eval_ep,
                        spread_mult,
                        unif_book,
                    ));
                    if let Some(fill) = store.plan_hl_entry(&sig, cash, eval_ep) {
                        let efee = round2(fill.entry_fee_usd * fee_mult);
                        if round2(fill.margin_usd + efee) > round2(cash) {
                            continue;
                        }
                        cash = round2(cash - fill.margin_usd - efee);
                        let pos = HftPosition {
                            execution_mode: "PAPER".into(),
                            execution_endpoint: HL_TRADE_ENDPOINT.into(),
                            strategy_id: sig.strategy_id.into(),
                            chain: "hyperliquid".into(),
                            symbol: sig.coin.clone(),
                            token_address: tkey.clone(),
                            pool_address: hl_pool_key(&sig.coin),
                            side: Some(sig.side.as_str().into()),
                            size_coins: Some(fill.size_coins),
                            sz_decimals: Some(fill.sz_decimals),
                            oracle_px_usd: Some(fill.oracle_px),
                            last_funding_hour: Some((eval_ep.floor() as i64) / 3_600),
                            cum_funding_pnl_usd: Some(0.0),
                            resting_tp_px_usd: None,
                            dynamic_band_px_usd: sig.dynamic_band_px_usd,
                            initial_sl_dist_pct: Some(sig.sl_dist_pct),
                            sleeve_b_whip_comb: sig.sleeve_b_whip_comb,
                            sleeve_b_z4_72h: sig.sleeve_b_z4_72h,
                            sleeve_b_ps_24h: sig.sleeve_b_ps_24h,
                            sleeve_b_s_acc_72h: sig.sleeve_b_s_acc_72h,
                            sleeve_b_z24_orth: sig.sleeve_b_z24_orth,
                            sleeve_b_clv_orth3: sig.sleeve_b_clv_orth3,
                            sleeve_b_vr18_o1: sig.sleeve_b_vr18_o1,
                            sleeve_b_sv72_o1: sig.sleeve_b_sv72_o1,
                            v1013_c18n_o1: sig.v1013_c18n_o1,
                            v1013_fb1c_o1: sig.v1013_fb1c_o1,
                            v1013_kf48p_o1: sig.v1013_kf48p_o1,
                            v1013_f_disp_o1: sig.v1013_f_disp_o1,
                            v1013_brcp_o1: sig.v1013_brcp_o1,
                            v1014_fp_ret_div_o1: sig.v1014_fp_ret_div_o1,
                            v1014_part18_o1: sig.v1014_part18_o1,
                            v1014_f_flip72_o1: sig.v1014_f_flip72_o1,
                            v1014_vov72_o1: sig.v1014_vov72_o1,
                            v1015_clv_acc12_48_o1: sig.v1015_clv_acc12_48_o1,
                            v1015_n_tail18_72_o1: sig.v1015_n_tail18_72_o1,
                            v1015_r_ac1_24_72_o1: sig.v1015_r_ac1_24_72_o1,
                            v1015_n_nt_ac1_72_o1: sig.v1015_n_nt_ac1_72_o1,
                            v1015_n_p_imp12_72_o1: sig.v1015_n_p_imp12_72_o1,
                            sleeve_b_is_rollover: (sig.strategy_id == STRATEGY_SLEEVE_B)
                                .then_some(sig.sleeve_b_is_rollover),
                            entry_px_usd: fill.fill_vwap_px,
                            current_px_usd: fill.mark_mid_px,
                            peak_px_usd: fill.fill_vwap_px,
                            initial_cost_usd: fill.margin_usd,
                            remaining_cost_usd: fill.margin_usd,
                            current_value_usd: fill.margin_usd,
                            fees_paid_usd: efee,
                            realized_pnl_usd: Some(-efee),
                            trade_fee_bps: Some(fill.fee_bps * fee_mult),
                            target_wave_tp_px_usd: fill.tp_px_usd,
                            stop_loss_px_usd: fill.stop_px_usd,
                            max_hold_seconds: sig.max_hold_seconds,
                            opened_at_epoch: eval_ep,
                            quote_stale: false,
                            ..Default::default()
                        };
                        let cd_key = if sig.strategy_id == STRATEGY_SLEEVE_C {
                            hl_sleeve_c_cooldown_key(&sig.coin)
                        } else {
                            tkey.clone()
                        };
                        let cd_dur = if sig.strategy_id == STRATEGY_SLEEVE_C {
                            HL_SLEEVE_C_COOLDOWN_SECONDS
                        } else if sig.strategy_id == STRATEGY_SLEEVE_B {
                            HL_SLEEVE_B_COOLDOWN_SECONDS
                        } else {
                            HL_COOLDOWN_SECONDS
                        };
                        cooldowns.insert(cd_key, eval_ep + cd_dur);
                        open_pos.insert(tkey, pos);
                    }
                }
            }
            let final_inv: f64 = open_pos.values().map(|p| p.current_value_usd).sum();
            let final_eq = round2(cash + final_inv);
            (round2(final_eq - cap), max_dd * 100.0, n_exits)
        };

        let regimes = [
            ("5m_LIVE_L2", true, 1.0, false, 1.0),
            ("5m_UNIF_L2", true, 1.0, true, 1.0),
            ("5m_SPR_150", true, 1.5, false, 1.0),
            ("5m_FEE_125", true, 1.0, false, 1.25),
            ("5m_FEE_150", true, 1.0, false, 1.50),
            ("15m_LIVE_L2", false, 1.0, false, 1.0),
        ];

        let mut cells = Vec::new();
        let mut pass_v14 = 0_usize;
        let mut pass_v13 = 0_usize;
        let mut total = 0_usize;
        for &comp in &[true, false] {
            for &(rname, u5, sm, ub, fm) in &regimes {
                let p13 = run_sim(HlO1StackVersion::V1013, u5, comp, sm, ub, fm);
                let p14 = run_sim(HlO1StackVersion::V1014, u5, comp, sm, ub, fm);
                let p15r = run_sim(HlO1StackVersion::V1015Ramp, u5, comp, sm, ub, fm);
                let p15s = run_sim(HlO1StackVersion::V1015Step, u5, comp, sm, ub, fm);
                let ok14_r = (p15r.0 - p14.0 >= -1e-9) && (p15r.1 - p14.1 <= 1e-12);
                let ok14_s = (p15s.0 - p14.0 >= -1e-9) && (p15s.1 - p14.1 <= 1e-12);
                let ok13_r = (p15r.0 - p13.0 >= -1e-9) && (p15r.1 - p13.1 <= 1e-12);
                let ok13_s = (p15s.0 - p13.0 >= -1e-9) && (p15s.1 - p13.1 <= 1e-12);
                pass_v14 += usize::from(ok14_r) + usize::from(ok14_s);
                pass_v13 += usize::from(ok13_r) + usize::from(ok13_s);
                total += 2;
                println!(
                    "[OOS comp={} {:11}] trd={} | V13=({:+.2}, {:.4}%) | V14=({:+.2}, {:.4}%) | V15_R=({:+.2}, d14={:+.2}, dDD14={:+.4}bp, ok={}) | V15_S=({:+.2}, d14={:+.2}, dDD14={:+.4}bp, ok={})",
                    comp,
                    rname,
                    p15r.2,
                    p13.0,
                    p13.1,
                    p14.0,
                    p14.1,
                    p15r.0,
                    p15r.0 - p14.0,
                    (p15r.1 - p14.1) * 100.0,
                    ok14_r,
                    p15s.0,
                    p15s.0 - p14.0,
                    (p15s.1 - p14.1) * 100.0,
                    ok14_s
                );
                cells.push(json!({
                    "comp": comp,
                    "regime": rname,
                    "n_exits": p15r.2,
                    "v13_pnl": p13.0, "v13_mdd_pct": p13.1,
                    "v14_pnl": p14.0, "v14_mdd_pct": p14.1,
                    "v15_R_pnl": p15r.0, "v15_R_mdd_pct": p15r.1,
                    "dPnL14_R": round2(p15r.0 - p14.0),
                    "dMaxDD14_bp_R": ((p15r.1 - p14.1) * 100.0 * 10_000.0).round() / 10_000.0,
                    "pass14_R": ok14_r,
                    "v15_S_pnl": p15s.0, "v15_S_mdd_pct": p15s.1,
                    "dPnL14_S": round2(p15s.0 - p14.0),
                    "dMaxDD14_bp_S": ((p15s.1 - p14.1) * 100.0 * 10_000.0).round() / 10_000.0,
                    "pass14_S": ok14_s,
                }));
            }
        }
        let hrs = if !com5.is_empty() {
            ((com5.last().unwrap() + 300 - tc_pkl) as f64) / 3_600.0
        } else {
            0.0
        };
        println!(
            "ONESHOT_POST_PKL_BLIND_LIVE_OOS: hours={:.2}h (n5m={}, n15m={}) PASS_VS_V1014={}/{} PASS_VS_V1013={}/{}",
            hrs,
            com5.len(),
            com15.len(),
            pass_v14,
            total,
            pass_v13,
            total
        );
        let out_summary = json!({
            "tc_pkl": tc_pkl,
            "fetch_utc_s": cut_s,
            "live_hours": (hrs * 10_000.0).round() / 10_000.0,
            "n_5m_bars": com5.len(),
            "n_15m_bars": com15.len(),
            "pass_vs_v1014": format!("{pass_v14}/{total}"),
            "pass_vs_v1013": format!("{pass_v13}/{total}"),
            "cells": cells,
        });
        println!("{}", serde_json::to_string(&out_summary).unwrap());
        assert_eq!((total, pass_v13, pass_v14), (24, 24, 24));
        assert_eq!((com5.len(), com15.len()), (2_058, 686));
    }
}
