import ctypes
import os
import time
from typing import Any, Dict



class PerpEntryDecisionC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("leverage", ctypes.c_double),
        ("size_boost_mult", ctypes.c_double),
        ("margin_usd", ctypes.c_double),
        ("notional_usd", ctypes.c_double),
        ("recommended_entry_px", ctypes.c_double),
        ("stop_loss_px", ctypes.c_double),
        ("tp1_px", ctypes.c_double),
        ("breakeven_ratchet_px", ctypes.c_double),
        ("tp2_px", ctypes.c_double),
    ]


class PerpTickResultC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("unrealized_pnl_usd", ctypes.c_double),
        ("margin_roi_pct", ctypes.c_double),
        ("peak_favor_px", ctypes.c_double),
        ("peak_favor_atr_mult", ctypes.c_double),
        ("current_atr_mult", ctypes.c_double),
        ("new_stop_loss_px", ctypes.c_double),
        ("new_margin_usd", ctypes.c_double),
        ("new_notional_usd", ctypes.c_double),
        ("new_size_coins", ctypes.c_double),
        ("gross_realized_pnl_usd", ctypes.c_double),
        ("fee_paid_usd", ctypes.c_double),
        ("net_realized_pnl_usd", ctypes.c_double),
        ("cash_returned_usd", ctypes.c_double),
    ]


class LimitTickResultC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("best_favorable_px", ctypes.c_double),
        ("runaway_pct", ctypes.c_double),
        ("expires_in_minutes", ctypes.c_double),
        ("maker_fee_usd", ctypes.c_double),
        ("size_coins", ctypes.c_double),
    ]


class SpotTickResultC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("fraction_to_sell", ctypes.c_double),
        ("gain_pct", ctypes.c_double),
        ("peak_gain_pct", ctypes.c_double),
        ("peak_px_usd", ctypes.c_double),
        ("current_value_usd", ctypes.c_double),
        ("unrealized_pnl_usd", ctypes.c_double),
        ("new_stop_loss_px_usd", ctypes.c_double),
        ("stage1_5_locked", ctypes.c_int32),
        ("stage2_locked", ctypes.c_int32),
        ("cost_sold_usd", ctypes.c_double),
        ("gross_proceeds_usd", ctypes.c_double),
        ("sell_fee_usd", ctypes.c_double),
        ("net_proceeds_usd", ctypes.c_double),
        ("gross_realized_pnl_usd", ctypes.c_double),
        ("net_realized_pnl_usd", ctypes.c_double),
    ]


class L2WalkResultC(ctypes.Structure):
    _fields_ = [
        ("fillable", ctypes.c_int32),
        ("mid_px", ctypes.c_double),
        ("spread_bps", ctypes.c_double),
        ("bid_depth_10bps_usd", ctypes.c_double),
        ("ask_depth_10bps_usd", ctypes.c_double),
        ("opposing_depth_10bps_usd", ctypes.c_double),
        ("raw_vwap_px", ctypes.c_double),
        ("fee_and_latency_adjusted_px", ctypes.c_double),
        ("slippage_bps", ctypes.c_double),
        ("obi", ctypes.c_double),
        ("aligned_obi", ctypes.c_double),
        ("micro_px", ctypes.c_double),
        ("execution_score", ctypes.c_double),
        ("levels_consumed", ctypes.c_int32),
    ]


class AmmFillResultC(ctypes.Structure):
    _fields_ = [
        ("fillable", ctypes.c_int32),
        ("quote_reserve_usd", ctypes.c_double),
        ("effective_fill_px_usd", ctypes.c_double),
        ("one_way_friction_bps", ctypes.c_double),
        ("amm_impact_bps", ctypes.c_double),
        ("buy_fee_usd", ctypes.c_double),
    ]


class DualitySweepResultC(ctypes.Structure):
    _fields_ = [
        ("downswing_mode", ctypes.c_int32),
        ("perp_short_ratio", ctypes.c_double),
        ("eff_min_liquidity_usd", ctypes.c_double),
        ("eff_min_buy_sell_ratio", ctypes.c_double),
        ("max_spot_slots", ctypes.c_int32),
        ("kamino_usdc_swept_usd", ctypes.c_double),
        ("jitosol_swept_usd", ctypes.c_double),
        ("hl_carry_swept_usd", ctypes.c_double),
        ("total_idle_swept_usd", ctypes.c_double),
        ("annual_sweep_yield_usd", ctypes.c_double),
        ("accrued_tick_yield_usd", ctypes.c_double),
    ]


class HftSignalDecisionC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("bullet_usd", ctypes.c_double),
        ("target_scalp_tp_px", ctypes.c_double),
        ("hard_scalp_sl_px", ctypes.c_double),
        ("max_hold_seconds", ctypes.c_double),
        ("recommended_jito_tip_usd", ctypes.c_double),
        ("impulse_score", ctypes.c_double),
    ]


class HftTickExitC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("fraction_to_sell", ctypes.c_double),
        ("new_stop_loss_px", ctypes.c_double),
        ("net_realized_pnl_usd", ctypes.c_double),
        ("fee_and_jito_usd", ctypes.c_double),
    ]


class L2HftEntryC(ctypes.Structure):
    _fields_ = [("action_code", ctypes.c_int32)] + [(name, ctypes.c_double) for name in ['mid', 'spread_bps', 'depth_usd', 'obi_5', 'micro_edge_bps', 'vel_8s_bps', 'score', 'entry_fee', 'bullet_usd', 'tp_px', 'sl_px']]

class L2HftTickC(ctypes.Structure):
    _fields_ = [("action_code", ctypes.c_int32)] + [(name, ctypes.c_double) for name in ['fraction', 'peak_move', 'peak_px', 'gain_pct', 'peak_gain_pct', 'upnl', 'value', 'stop', 'cost_sold', 'fee', 'pnl', 'proceeds', 'remaining']]

class SolanaPoolC(ctypes.Structure):
    _fields_ = [("status", ctypes.c_int32), ("keys", (ctypes.c_ubyte * 32) * 4)]
class SolanaTokenC(ctypes.Structure):
    _fields_ = [("status", ctypes.c_int32), ("decimals", ctypes.c_int32), ("amount", ctypes.c_uint64), ("mint", ctypes.c_ubyte * 32)]
class SolanaPriceC(ctypes.Structure):
    _fields_ = [("status", ctypes.c_int32)] + [(name, ctypes.c_double) for name in ["price", "liquidity", "token_amount", "quote_amount"]]

class Web3QuantRustCore:
    """Native Rust Execution & Decision Core Bridge (`libweb3_quant_core.so`)."""

    def __init__(self, so_path: str = "rust_core/target/release/libweb3_quant_core.so") -> None:
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        full_path = so_path if os.path.isabs(so_path) else os.path.join(base_dir, so_path)
        if not os.path.exists(full_path):
            fallback = os.path.join(base_dir, "rust_core/target/release/libquantum_v5_core.so")
            if os.path.exists(fallback):
                full_path = fallback
        self.so_path = full_path
        self.lib = ctypes.CDLL(full_path)

        self.lib.rust_evaluate_perp_entry.argtypes = [
            ctypes.c_int32, ctypes.c_int32, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_int32, ctypes.c_int32, ctypes.c_int32,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_evaluate_perp_entry.restype = PerpEntryDecisionC

        self.lib.rust_evaluate_perp_tick.argtypes = [
            ctypes.c_int32, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_int32,
            ctypes.c_int32, ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_evaluate_perp_tick.restype = PerpTickResultC

        self.lib.rust_evaluate_perp_limit.argtypes = [
            ctypes.c_int32, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_evaluate_perp_limit.restype = LimitTickResultC

        self.lib.rust_evaluate_spot_tick.argtypes = [
            ctypes.c_int32, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_int32, ctypes.c_int32,
            ctypes.c_int32, ctypes.c_int32, ctypes.c_int32,
        ]
        self.lib.rust_evaluate_spot_tick.restype = SpotTickResultC

        self.lib.rust_walk_l2_book.argtypes = [
            ctypes.c_int32, ctypes.c_double,
            ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_double), ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_double), ctypes.c_size_t,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_walk_l2_book.restype = L2WalkResultC

        self.lib.rust_verify_amm_fill.argtypes = [
            ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_int32, ctypes.c_int32, ctypes.c_double,
        ]
        self.lib.rust_verify_amm_fill.restype = AmmFillResultC

        self.lib.rust_compute_duality_sweep.argtypes = [
            ctypes.c_int32, ctypes.c_int32, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_compute_duality_sweep.restype = DualitySweepResultC

        self.lib.rust_evaluate_hft_slot0_entry.argtypes = [
            ctypes.c_double, ctypes.c_double, ctypes.c_int32,
            ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_int32, ctypes.c_double,
        ]
        self.lib.rust_evaluate_hft_slot0_entry.restype = HftSignalDecisionC

        self.lib.rust_evaluate_hft_scalp_tick.argtypes = [
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_int32, ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_evaluate_hft_scalp_tick.restype = HftTickExitC

        self.lib.rust_evaluate_l2_microstructure.argtypes = [
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_int32,
        ]
        self.lib.rust_evaluate_l2_microstructure.restype = ctypes.c_double

        self.lib.rust_io_uring_write_state.argtypes = [
            ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t,
        ]
        self.lib.rust_io_uring_write_state.restype = ctypes.c_int64

        byte_args = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int32]
        self.lib.rust_decode_solana_pool.argtypes = byte_args
        self.lib.rust_decode_solana_pool.restype = SolanaPoolC
        self.lib.rust_decode_solana_token.argtypes = byte_args + [ctypes.c_int32]
        self.lib.rust_decode_solana_token.restype = SolanaTokenC
        self.lib.rust_solana_pool_price.argtypes = byte_args + [ctypes.c_uint64]*2 + [ctypes.c_int32]*3 + [ctypes.c_double]*2
        self.lib.rust_solana_pool_price.restype = SolanaPriceC
        ptr = ctypes.POINTER(ctypes.c_double)
        self.lib.rust_evaluate_l2_hft_entry.argtypes = [ptr, ptr, ctypes.c_size_t, ptr, ptr, ctypes.c_size_t, ctypes.c_double, ctypes.c_int32]
        self.lib.rust_evaluate_l2_hft_entry.restype = L2HftEntryC
        self.lib.rust_evaluate_l2_hft_tick.argtypes = [ctypes.c_int32] + [ctypes.c_double]*8 + [ctypes.c_int32, ctypes.c_double]
        self.lib.rust_evaluate_l2_hft_tick.restype = L2HftTickC

    def evaluate_l2_hft_entry(self, bids, asks, old_mid, samples):
        def array(levels, key):
            return (ctypes.c_double * len(levels))(*(float(x[key]) for x in levels))
        bids, asks = bids[:5], asks[:5]
        return self.lib.rust_evaluate_l2_hft_entry(array(bids, "px"), array(bids, "sz"), len(bids), array(asks, "px"), array(asks, "sz"), len(asks), old_mid, samples)

    def io_uring_write_state(self, path: str, raw_bytes: bytes) -> int:
        p_bytes = path.encode("utf-8")
        result = int(self.lib.rust_io_uring_write_state(p_bytes, len(p_bytes), raw_bytes, len(raw_bytes)))
        if result < 0:
            raise OSError(f"Atomic state write failed: {result}")
        return result

    def evaluate_l2_microstructure(
        self,
        bid_depth_10bps: float,
        ask_depth_10bps: float,
        best_bid: float,
        best_ask: float,
        best_bid_sz: float,
        best_ask_sz: float,
        side_sign: int,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter_ns()
        score = float(self.lib.rust_evaluate_l2_microstructure(
            float(bid_depth_10bps),
            float(ask_depth_10bps),
            float(best_bid),
            float(best_ask),
            float(best_bid_sz),
            float(best_ask_sz),
            int(side_sign),
        ))
        ns = time.perf_counter_ns() - t0
        total_depth = max(bid_depth_10bps + ask_depth_10bps, 1e-9)
        obi = (bid_depth_10bps - ask_depth_10bps) / total_depth
        aligned_obi = obi * (1.0 if side_sign >= 0 else -1.0)
        sz_sum = max(best_bid_sz + best_ask_sz, 1e-9)
        micro_px = (best_bid * best_ask_sz + best_ask * best_bid_sz) / sz_sum
        mid_px = 0.5 * (best_bid + best_ask)
        return {
            "execution_score": round(score, 4),
            "obi": round(obi, 4),
            "aligned_obi": round(aligned_obi, 4),
            "micro_px": round(micro_px, 6),
            "mid_px": round(mid_px, 6),
            "allow_resting_limit_fill": aligned_obi >= -0.60 and score > 0.0,
            "priority_boost": aligned_obi > 0.20,
            "call_latency_ns": ns,
        }


RustCoreBridge = Web3QuantRustCore
QuantumV5RustBridge = Web3QuantRustCore
