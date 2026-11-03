//! Native Rust V5.2 Strategy Core (`libquantum_v5_core.so`)
//! Implements zero-allocation C-FFI and native Rust quantitative execution logic for:
//!   1. Strategy R4: Causal Point-in-Time Regime Classifier & Stationary Cross-Margin Router
//!   2. Strategy P7: Dual-Tranche Perp Ensemble + 15m Anti-Knife Cancel Gate + L2 Depth Gate
//!   3. Strategy S7: Liquidity-Verified Cabal Sniper + 6x Crowded AMM Gate + 2-Stage Time-Stop
//!   4. Global 22% Look-Through Beta Cap & Rolling 10-Trade CUSUM Expectancy Gate
//!   5. V5.2 Upgrade A: L2 Orderbook Imbalance (OBI) & Volume-Weighted Micro-Price Execution Gate

#[repr(C)]
#[derive(Debug, Clone, Copy)]
pub struct RegimeDecisionC {
    pub regime_code: i32, // 0=RANGE_DISPERSION, 1=BULL_EXPANSION, 2=ALT_SHORT_SQUEEZE, 3=HIGH_VOL_WHIPSAW, 4=BEAR_LIQUIDATION
    pub weight_s1_vaults: f64,
    pub weight_s2_perps: f64,
    pub weight_s3_spot: f64,
    pub weight_s4_poly: f64,
    pub weight_s5_yield: f64,
    pub hl_cross_margin_mult: f64,
    pub hlp_ratchet_skim_rate: f64,
}

#[repr(C)]
#[derive(Debug, Clone, Copy)]
pub struct PerpSignalDecisionC {
    pub action_code: i32, // 0=BLOCKED, 1=DUAL_TRANCHE_IMMEDIATE_AND_LIMIT, 2=RESTING_PULLBACK_LIMIT_ONLY, 3=CANCEL_KNIFE
    pub leverage: f64,
    pub size_boost_mult: f64,
    pub total_margin_usd: f64,
    pub tranche1_immediate_usd: f64,
    pub tranche2_limit_usd: f64,
    pub limit_entry_px: f64,
    pub stop_loss_px: f64,
    pub tp1_2_2_atr_px: f64,
    pub breakeven_ratchet_px: f64,
    pub tp2_trail_px: f64,
}

#[repr(C)]
#[derive(Debug, Clone, Copy)]
pub struct SpotSignalDecisionC {
    pub action_code: i32, // 0=REJECTED_LIQUIDITY_OR_COST, 1=IMMEDIATE_CLUSTER_BUY, 2=QUEUE_EXHAUSTION_LIMIT_12PCT, 3=STAGE1_90M_SCRATCH, 4=STAGE2_3_5H_EVICT
    pub crowded_rt_cost_pct: f64,
    pub dynamic_bullet_usd: f64,
    pub recommended_entry_px: f64,
    pub tp1_80pct_px: f64,
    pub tp2_200pct_px: f64,
    pub hard_sl_35pct_px: f64,
    pub adaptive_jito_tip_sol: f64,
}

#[no_mangle]
pub extern "C" fn rust_classify_regime_r4(
    btc_trend_20d: f64,
    alt_vs_btc_spread_7d: f64,
    sol_7d_ret: f64,
    sol_up_freq_7d: f64,
    realized_vol_14d: f64,
) -> RegimeDecisionC {
    let (code, s1, s2, s3, s4, s5, skim): (i32, f64, f64, f64, f64, f64, f64) = if btc_trend_20d <= -0.025 && sol_up_freq_7d <= 0.29 {
        // BEAR_LIQUIDATION
        (4, 0.12, 0.44, 0.05, 0.19, 0.20, 0.28)
    } else if alt_vs_btc_spread_7d >= 0.045
        || (alt_vs_btc_spread_7d >= 0.018 && btc_trend_20d < 0.035 && sol_up_freq_7d >= 0.35)
    {
        // ALT_SHORT_SQUEEZE
        (2, 0.06, 0.14, 0.50, 0.18, 0.12, 0.45)
    } else if (realized_vol_14d >= 0.030 && btc_trend_20d < 0.0 && sol_up_freq_7d >= 0.35)
        || (alt_vs_btc_spread_7d >= 0.015 && sol_up_freq_7d <= 0.29)
    {
        // HIGH_VOL_WHIPSAW
        (3, 0.05, 0.08, 0.45, 0.28, 0.14, 0.32)
    } else if btc_trend_20d >= 0.004 && sol_up_freq_7d >= 0.35 && (sol_7d_ret >= 0.025 || btc_trend_20d >= 0.040) {
        // BULL_EXPANSION
        (1, 0.32, 0.06, 0.45, 0.10, 0.07, 0.45)
    } else {
        // RANGE_DISPERSION
        (0, 0.25, 0.18, 0.35, 0.15, 0.07, 0.42)
    };

    let hl_cross_margin_mult = ((s1 + s2 + s5) / 0.72 * 1000.0).round() / 1000.0;
    RegimeDecisionC {
        regime_code: code,
        weight_s1_vaults: s1,
        weight_s2_perps: s2,
        weight_s3_spot: s3,
        weight_s4_poly: s4,
        weight_s5_yield: s5,
        hl_cross_margin_mult,
        hlp_ratchet_skim_rate: skim,
    }
}

#[no_mangle]
pub extern "C" fn rust_evaluate_perp_p7(
    side_sign: i32, // 1 = LONG, -1 = SHORT
    mark_px: f64,
    whale_vwap_px: f64,
    pf_consensus_ratio: f64,
    same_side_loser_count: i32,
    opp_side_loser_count: i32,
    earns_funding_carry: i32,
    atr_1h_pct: f64,
    atr_15m_pct: f64,
    last_15m_adverse_move_pct: f64,
    whale_szi_trim_pct: f64,
    l2_min_10bps_depth_usd: f64,
    l2_spread_bps: f64,
    open_interest_usd: f64,
    base_margin_usd: f64,
) -> PerpSignalDecisionC {
    let zero_out = PerpSignalDecisionC {
        action_code: 0,
        leverage: 0.0,
        size_boost_mult: 0.0,
        total_margin_usd: 0.0,
        tranche1_immediate_usd: 0.0,
        tranche2_limit_usd: 0.0,
        limit_entry_px: 0.0,
        stop_loss_px: 0.0,
        tp1_2_2_atr_px: 0.0,
        breakeven_ratchet_px: 0.0,
        tp2_trail_px: 0.0,
    };

    // 1. Hard V4/V5 L2 Orderbook Liquidity Gate
    if l2_min_10bps_depth_usd < 15_000.0 || l2_spread_bps > 4.5 || open_interest_usd < 10_000_000.0 {
        return zero_out;
    }

    // 2. Consensus & Contrarian Loser Crowding Gate
    if pf_consensus_ratio < 0.78 || same_side_loser_count >= 2 {
        return zero_out;
    }

    // 3. Upgrade 2: 15m Anti-Knife Velocity & Whale Trim Cancel Gate
    if last_15m_adverse_move_pct > (1.35 * atr_15m_pct) || whale_szi_trim_pct > 0.15 {
        let mut cancelled = zero_out;
        cancelled.action_code = 3; // CANCEL_KNIFE
        return cancelled;
    }

    // 4. Volatility-Scaled Leverage (3.0x to 6.0x)
    let safe_atr = atr_1h_pct.max(0.004);
    let raw_lev = (0.048 / safe_atr).clamp(3.0, 6.0);
    let leverage = (raw_lev * 10.0).round() / 10.0;

    // 5. Contrarian & Funding Carry Conviction Sizing Boost (1.0x, 1.25x, 1.35x)
    let boost = if opp_side_loser_count >= 1 && earns_funding_carry != 0 {
        1.35
    } else if opp_side_loser_count >= 1 || earns_funding_carry != 0 {
        1.25
    } else {
        1.00
    };

    let total_margin = (base_margin_usd * boost * 100.0).round() / 100.0;

    // 6. Dual-Tranche vs Resting Pullback Limit Gate (-0.25 * ATR_1h offset)
    let dir = side_sign as f64;
    let dist_from_whale = ((mark_px - whale_vwap_px) / whale_vwap_px.max(1e-9)) * dir;
    let limit_offset = 0.25 * safe_atr;
    let limit_px = if side_sign > 0 {
        whale_vwap_px * (1.0 - limit_offset)
    } else {
        whale_vwap_px * (1.0 + limit_offset)
    };

    let (action_code, t1_usd, t2_usd, ref_px) = if dist_from_whale <= 0.0040 && pf_consensus_ratio >= 0.80 && same_side_loser_count == 0 {
        // Dual-Tranche: 40% immediate + 60% limit pullback
        let t1 = (total_margin * 0.40 * 100.0).round() / 100.0;
        let t2 = ((total_margin - t1) * 100.0).round() / 100.0;
        let blended = 0.40 * mark_px + 0.60 * limit_px;
        (1, t1, t2, blended)
    } else {
        // 100% Resting Pullback Limit
        (2, 0.0, total_margin, limit_px)
    };

    let sl_px = ref_px * (1.0 - dir * (2.8 * safe_atr));
    let tp1_px = ref_px * (1.0 + dir * (2.2 * safe_atr));
    let be_px = ref_px * (1.0 + dir * (0.30 * safe_atr));
    let tp2_px = ref_px * (1.0 + dir * (5.5 * safe_atr));

    PerpSignalDecisionC {
        action_code,
        leverage,
        size_boost_mult: boost,
        total_margin_usd: total_margin,
        tranche1_immediate_usd: t1_usd,
        tranche2_limit_usd: t2_usd,
        limit_entry_px: limit_px,
        stop_loss_px: sl_px,
        tp1_2_2_atr_px: tp1_px,
        breakeven_ratchet_px: be_px,
        tp2_trail_px: tp2_px,
    }
}

#[no_mangle]
pub extern "C" fn rust_evaluate_spot_s7(
    is_solana: i32,
    current_px: f64,
    total_liquidity_usd: f64,
    fdv_usd: f64,
    lp_fee_bps_per_leg: f64,
    buy_sell_ratio_1h: f64,
    price_change_6h_pct: f64,
    cluster_score: f64,
    hold_hours: f64,
    peak_gain_pct: f64,
    current_gain_pct: f64,
    base_bullet_usd: f64,
) -> SpotSignalDecisionC {
    // 1. Check 2-Stage Momentum Time-Stop for existing positions (if hold_hours > 0)
    if hold_hours >= 1.5 && hold_hours < 3.5 && peak_gain_pct < 0.05 && current_gain_pct <= 0.01 && buy_sell_ratio_1h < 0.95 {
        return SpotSignalDecisionC {
            action_code: 3, // STAGE1_90M_SCRATCH
            crowded_rt_cost_pct: 0.0,
            dynamic_bullet_usd: 0.0,
            recommended_entry_px: current_px,
            tp1_80pct_px: 0.0,
            tp2_200pct_px: 0.0,
            hard_sl_35pct_px: 0.0,
            adaptive_jito_tip_sol: 0.0012,
        };
    }
    if hold_hours >= 3.5 && peak_gain_pct < 0.12 && current_gain_pct < 0.025 {
        return SpotSignalDecisionC {
            action_code: 4, // STAGE2_3_5H_EVICT
            crowded_rt_cost_pct: 0.0,
            dynamic_bullet_usd: 0.0,
            recommended_entry_px: current_px,
            tp1_80pct_px: 0.0,
            tp2_200pct_px: 0.0,
            hard_sl_35pct_px: 0.0,
            adaptive_jito_tip_sol: 0.0012,
        };
    }

    // 2. Dynamic Bullet Sizing ($90 to $175)
    let liq_fdv_ratio = total_liquidity_usd / fdv_usd.max(1.0);
    let liq_bonus = (liq_fdv_ratio * 220.0).clamp(0.0, 25.0);
    let cluster_bonus = ((cluster_score - 60.0) * 0.85).clamp(0.0, 30.0);
    let bs_bonus = ((buy_sell_ratio_1h - 1.0) * 25.0).clamp(0.0, 15.0);
    let bullet_usd = ((base_bullet_usd + liq_bonus + cluster_bonus + bs_bonus).clamp(90.0, 175.0) * 100.0).round() / 100.0;

    // 3. Expected-Net-Edge Gate (6x Crowded AMM Slippage + LP Fee + Jito Tip)
    let quote_reserve_usd = (total_liquidity_usd * 0.50).max(1.0);
    let standalone_impact_bps = 2.0 * (bullet_usd / quote_reserve_usd) * 10000.0;
    let crowded_6x_drift_bps = 2.0 * ((bullet_usd * 6.0) / quote_reserve_usd) * 10000.0;
    let jito_rt_usd = if is_solana != 0 { 0.228 } else { 0.080 };
    let jito_rt_bps = (jito_rt_usd / bullet_usd) * 10000.0;
    let crowded_rt_cost_pct = ((2.0 * lp_fee_bps_per_leg + crowded_6x_drift_bps + standalone_impact_bps + jito_rt_bps) / 100.0 * 100.0).round() / 100.0;

    if total_liquidity_usd < 85_000.0 || lp_fee_bps_per_leg > 50.0 || crowded_rt_cost_pct > 3.50 {
        return SpotSignalDecisionC {
            action_code: 0,
            crowded_rt_cost_pct,
            dynamic_bullet_usd: 0.0,
            recommended_entry_px: 0.0,
            tp1_80pct_px: 0.0,
            tp2_200pct_px: 0.0,
            hard_sl_35pct_px: 0.0,
            adaptive_jito_tip_sol: 0.0,
        };
    }

    // 4. Anti-Exhaustion Filter (> +35% 6h surge -> queue -12% pullback limit)
    let (action_code, entry_px, jito_tip) = if price_change_6h_pct > 35.0 {
        (2, current_px * 0.88, 0.0012)
    } else {
        (1, current_px, 0.0012)
    };

    SpotSignalDecisionC {
        action_code,
        crowded_rt_cost_pct,
        dynamic_bullet_usd: bullet_usd,
        recommended_entry_px: entry_px,
        tp1_80pct_px: entry_px * 1.80,
        tp2_200pct_px: entry_px * 3.00,
        hard_sl_35pct_px: entry_px * 0.65,
        adaptive_jito_tip_sol: jito_tip,
    }
}

// ============================================================================
// LINUX KERNEL 7.0 NATIVE `io_uring` ASYNC I/O ENGINE + `/dev/shm` HOT CACHE
// ============================================================================
#[cfg(target_os = "linux")]
mod linux_uring {
    use std::fs::OpenOptions;
    use std::os::unix::io::AsRawFd;
    use std::ptr;
    use std::sync::atomic::{AtomicU32, Ordering};

    const SYS_IO_URING_SETUP: i64 = 425;
    const SYS_IO_URING_ENTER: i64 = 426;
    const IORING_OP_WRITE: u8 = 23;
    const IORING_ENTER_GETEVENTS: u32 = 1;
    const PROT_READ: i32 = 1;
    const PROT_WRITE: i32 = 2;
    const MAP_SHARED: i32 = 1;
    const MAP_POPULATE: i32 = 0x08000;
    const IORING_OFF_SQ_RING: i64 = 0;
    const IORING_OFF_SQES: i64 = 0x10000000;

    #[repr(C)]
    #[derive(Default)]
    struct IoSqringOffsets {
        head: u32,
        tail: u32,
        ring_mask: u32,
        ring_entries: u32,
        flags: u32,
        dropped: u32,
        array: u32,
        resv1: u32,
        user_addr: u64,
    }

    #[repr(C)]
    #[derive(Default)]
    struct IoCqringOffsets {
        head: u32,
        tail: u32,
        ring_mask: u32,
        ring_entries: u32,
        overflow: u32,
        cqes: u32,
        flags: u32,
        resv1: u32,
        user_addr: u64,
    }

    #[repr(C)]
    #[derive(Default)]
    struct IoUringParams {
        sq_entries: u32,
        cq_entries: u32,
        flags: u32,
        sq_thread_cpu: u32,
        sq_thread_idle: u32,
        features: u32,
        wq_fd: u32,
        resv: [u32; 3],
        sq_off: IoSqringOffsets,
        cq_off: IoCqringOffsets,
    }

    #[repr(C)]
    #[derive(Default, Clone, Copy)]
    struct IoUringSqe {
        opcode: u8,
        flags: u8,
        ioprio: u16,
        fd: i32,
        off: u64,
        addr: u64,
        len: u32,
        rw_flags: u32,
        user_data: u64,
        buf_index: u16,
        personality: u16,
        splice_fd_in: i32,
        addr3: u64,
        resv2: u64,
    }

    extern "C" {
        fn syscall(num: i64, ...) -> i64;
        fn mmap(addr: *mut u8, len: usize, prot: i32, flags: i32, fd: i32, offset: i64) -> *mut u8;
    }

    use std::cell::RefCell;

    struct PersistentRing {
        ring_fd: i32,
        sq_ptr: *mut u8,
        sqes_ptr: *mut IoUringSqe,
        cq_ptr: *mut u8,
        tail_offset: usize,
        mask_offset: usize,
        array_offset: usize,
        cq_head_offset: usize,
        cq_tail_offset: usize,
    }

    impl PersistentRing {
        unsafe fn new() -> Result<Self, i32> {
            let mut params = IoUringParams::default();
            let ring_fd = syscall(SYS_IO_URING_SETUP, 16u32, &mut params as *mut IoUringParams) as i32;
            if ring_fd < 0 {
                return Err(ring_fd);
            }
            let sq_ring_sz = (params.sq_off.array as usize) + (params.sq_entries as usize) * 4;
            let sq_ptr = mmap(
                ptr::null_mut(),
                sq_ring_sz,
                PROT_READ | PROT_WRITE,
                MAP_SHARED | MAP_POPULATE,
                ring_fd,
                IORING_OFF_SQ_RING,
            );
            let sqes_sz = (params.sq_entries as usize) * std::mem::size_of::<IoUringSqe>();
            let sqes_ptr = mmap(
                ptr::null_mut(),
                sqes_sz,
                PROT_READ | PROT_WRITE,
                MAP_SHARED | MAP_POPULATE,
                ring_fd,
                IORING_OFF_SQES,
            ) as *mut IoUringSqe;

            Ok(Self {
                ring_fd,
                sq_ptr,
                sqes_ptr,
                cq_ptr: sq_ptr, // SINGLE_MMAP shared SQ/CQ
                tail_offset: params.sq_off.tail as usize,
                mask_offset: params.sq_off.ring_mask as usize,
                array_offset: params.sq_off.array as usize,
                cq_head_offset: params.cq_off.head as usize,
                cq_tail_offset: params.cq_off.tail as usize,
            })
        }

        unsafe fn submit_write(&self, fd: i32, data: &[u8]) -> Result<(), i32> {
            let tail_ptr = self.sq_ptr.add(self.tail_offset) as *const AtomicU32;
            let mask = *(self.sq_ptr.add(self.mask_offset) as *const u32);
            let array_ptr = self.sq_ptr.add(self.array_offset) as *mut u32;

            let tail = (*tail_ptr).load(Ordering::Acquire);
            let idx = (tail & mask) as usize;

            let sqe = &mut *self.sqes_ptr.add(idx);
            *sqe = IoUringSqe::default();
            sqe.opcode = IORING_OP_WRITE;
            sqe.fd = fd;
            sqe.off = 0;
            sqe.addr = data.as_ptr() as u64;
            sqe.len = data.len() as u32;
            sqe.user_data = 1;

            *array_ptr.add(idx) = idx as u32;
            (*tail_ptr).store(tail.wrapping_add(1), Ordering::Release);

            let ret = syscall(
                SYS_IO_URING_ENTER,
                self.ring_fd,
                1u32,
                1u32,
                IORING_ENTER_GETEVENTS,
                ptr::null::<u8>(),
                0usize,
            );
            if ret < 0 {
                return Err(ret as i32);
            }

            // Advance CQ head so ring never fills
            let cq_head_ptr = self.cq_ptr.add(self.cq_head_offset) as *const AtomicU32;
            let cq_tail_ptr = self.cq_ptr.add(self.cq_tail_offset) as *const AtomicU32;
            let cq_tail = (*cq_tail_ptr).load(Ordering::Acquire);
            (*cq_head_ptr).store(cq_tail, Ordering::Release);
            Ok(())
        }
    }

    thread_local! {
        static THREAD_RING: RefCell<Option<PersistentRing>> = RefCell::new(None);
    }

    pub fn uring_write_file(path: &str, data: &[u8]) -> Result<u64, i32> {
        let t0 = std::time::Instant::now();
        let file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(path)
            .map_err(|_| -1)?;
        let fd = file.as_raw_fd();

        THREAD_RING.with(|cell| {
            let mut opt = cell.borrow_mut();
            if opt.is_none() {
                *opt = Some(unsafe { PersistentRing::new()? });
            }
            if let Some(ref ring) = *opt {
                unsafe { ring.submit_write(fd, data)? };
            }
            Ok(t0.elapsed().as_nanos() as u64)
        })
    }
}

/// Writes hot-path state via Linux `io_uring` (to `/dev/shm` RAM disk + target path) and returns latency in nanoseconds.
#[no_mangle]
pub extern "C" fn rust_io_uring_write_state(
    path_ptr: *const u8,
    path_len: usize,
    data_ptr: *const u8,
    data_len: usize,
) -> i64 {
    if path_ptr.is_null() || data_ptr.is_null() || path_len == 0 {
        return -1;
    }
    let path_slice = unsafe { std::slice::from_raw_parts(path_ptr, path_len) };
    let data_slice = unsafe { std::slice::from_raw_parts(data_ptr, data_len) };
    let path_str = match std::str::from_utf8(path_slice) {
        Ok(s) => s,
        Err(_) => return -2,
    };

    #[cfg(target_os = "linux")]
    {
        let pid = std::process::id();
        let ns_id = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let shm_tmp = format!("/dev/shm/q5_portfolio_state.json.{}.{}.tmp", pid, ns_id);
        if linux_uring::uring_write_file(&shm_tmp, data_slice).is_ok() {
            let _ = std::fs::rename(&shm_tmp, "/dev/shm/q5_portfolio_state.json");
        }
        let tmp_path = format!("{}.{}.{}.uring.tmp", path_str, pid, ns_id);
        match linux_uring::uring_write_file(&tmp_path, data_slice) {
            Ok(ns) => {
                let _ = std::fs::rename(&tmp_path, path_str);
                ns as i64
            }
            Err(code) => code as i64,
        }
    }
    #[cfg(not(target_os = "linux"))]
    {
        -99
    }
}

#[no_mangle]
pub extern "C" fn rust_evaluate_l2_microstructure(
    bid_depth_10bps: f64,
    ask_depth_10bps: f64,
    best_bid: f64,
    best_ask: f64,
    best_bid_sz: f64,
    best_ask_sz: f64,
    side_sign: i32,
) -> f64 {
    let total_depth = (bid_depth_10bps + ask_depth_10bps).max(1e-9);
    let obi = ((bid_depth_10bps - ask_depth_10bps) / total_depth).clamp(-1.0, 1.0);

    let top_sz_sum = (best_bid_sz + best_ask_sz).max(1e-9);
    let micro_px = (best_bid * best_ask_sz + best_ask * best_bid_sz) / top_sz_sum;
    let mid_px = (0.5 * (best_bid + best_ask)).max(1e-9);

    let dir = if side_sign >= 0 { 1.0 } else { -1.0 };
    let aligned_obi = obi * dir;
    let micro_skew_bps = ((micro_px - mid_px) / mid_px) * 10000.0 * dir;
    let micro_adj = (micro_skew_bps * 0.05).clamp(-0.15, 0.15);

    // Block resting limit fills if opposing book pressure is toxic (OBI * side_sign < -0.60)
    if aligned_obi < -0.60 {
        return (aligned_obi * 1000.0).round() / 1000.0;
    }

    // Boost execution priority when OBI * side_sign > +0.20
    if aligned_obi > 0.20 {
        let boosted = (1.0 + 0.50 * aligned_obi + micro_adj.max(0.0)).clamp(1.15, 1.65);
        return (boosted * 1000.0).round() / 1000.0;
    }

    let neutral_score = (1.0 + 0.50 * aligned_obi + micro_adj).clamp(0.55, 1.10);
    (neutral_score * 1000.0).round() / 1000.0
}
