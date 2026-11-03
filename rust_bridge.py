import ctypes
import os
import time
from typing import Any, Dict


class RegimeDecisionC(ctypes.Structure):
    _fields_ = [
        ("regime_code", ctypes.c_int32),
        ("weight_s1_vaults", ctypes.c_double),
        ("weight_s2_perps", ctypes.c_double),
        ("weight_s3_spot", ctypes.c_double),
        ("weight_s4_poly", ctypes.c_double),
        ("weight_s5_yield", ctypes.c_double),
        ("hl_cross_margin_mult", ctypes.c_double),
        ("hlp_ratchet_skim_rate", ctypes.c_double),
    ]


class PerpSignalDecisionC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("leverage", ctypes.c_double),
        ("size_boost_mult", ctypes.c_double),
        ("total_margin_usd", ctypes.c_double),
        ("tranche1_immediate_usd", ctypes.c_double),
        ("tranche2_limit_usd", ctypes.c_double),
        ("limit_entry_px", ctypes.c_double),
        ("stop_loss_px", ctypes.c_double),
        ("tp1_2_2_atr_px", ctypes.c_double),
        ("breakeven_ratchet_px", ctypes.c_double),
        ("tp2_trail_px", ctypes.c_double),
    ]


class SpotSignalDecisionC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("crowded_rt_cost_pct", ctypes.c_double),
        ("dynamic_bullet_usd", ctypes.c_double),
        ("recommended_entry_px", ctypes.c_double),
        ("tp1_80pct_px", ctypes.c_double),
        ("tp2_200pct_px", ctypes.c_double),
        ("hard_sl_35pct_px", ctypes.c_double),
        ("adaptive_jito_tip_sol", ctypes.c_double),
    ]


class QuantumV5RustBridge:
    REGIME_NAMES = {
        0: "RANGE_DISPERSION",
        1: "BULL_EXPANSION",
        2: "ALT_SHORT_SQUEEZE",
        3: "HIGH_VOL_WHIPSAW",
        4: "BEAR_LIQUIDATION",
    }

    def __init__(self, so_path: str = "rust_core/target/release/libquantum_v5_core.so") -> None:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        full_path = so_path if os.path.isabs(so_path) else os.path.join(base_dir, so_path)
        self.so_path = full_path
        self.lib = ctypes.CDLL(full_path)

        self.lib.rust_classify_regime_r4.argtypes = [
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double
        ]
        self.lib.rust_classify_regime_r4.restype = RegimeDecisionC

        self.lib.rust_evaluate_perp_p7.argtypes = [
            ctypes.c_int32, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_int32, ctypes.c_int32, ctypes.c_int32,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_evaluate_perp_p7.restype = PerpSignalDecisionC

        self.lib.rust_evaluate_spot_s7.argtypes = [
            ctypes.c_int32, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_evaluate_spot_s7.restype = SpotSignalDecisionC

        self.lib.rust_evaluate_l2_microstructure.argtypes = [
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_int32,
        ]
        self.lib.rust_evaluate_l2_microstructure.restype = ctypes.c_double

        self.lib.rust_io_uring_write_state.argtypes = [
            ctypes.c_char_p,
            ctypes.c_size_t,
            ctypes.c_char_p,
            ctypes.c_size_t,
        ]
        self.lib.rust_io_uring_write_state.restype = ctypes.c_int64

    def io_uring_write_state(self, path: str, raw_bytes: bytes) -> int:
        p_bytes = path.encode("utf-8")
        ns = int(self.lib.rust_io_uring_write_state(p_bytes, len(p_bytes), raw_bytes, len(raw_bytes)))
        try:
            if os.path.exists("/dev/shm/q5_portfolio_state.json"):
                os.truncate("/dev/shm/q5_portfolio_state.json", len(raw_bytes))
            if os.path.exists(path):
                os.truncate(path, len(raw_bytes))
        except Exception:
            pass
        return ns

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

    def classify_regime(
        self,
        btc_trend_20d: float = -0.012,
        alt_vs_btc_spread_7d: float = 0.008,
        sol_7d_ret: float = 0.042,
        sol_up_freq_7d: float = 0.42,
        realized_vol_14d: float = 0.021,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter_ns()
        res = self.lib.rust_classify_regime_r4(
            btc_trend_20d, alt_vs_btc_spread_7d, sol_7d_ret, sol_up_freq_7d, realized_vol_14d
        )
        ns = time.perf_counter_ns() - t0
        return {
            "engine": "RUST_NATIVE_CDYLIB (libquantum_v5_core.so)",
            "call_latency_ns": ns,
            "regime_code": res.regime_code,
            "active_regime": self.REGIME_NAMES.get(res.regime_code, "RANGE_DISPERSION"),
            "weights": {
                "s1": round(res.weight_s1_vaults, 2),
                "s2": round(res.weight_s2_perps, 2),
                "s3": round(res.weight_s3_spot, 2),
                "s4": round(res.weight_s4_poly, 2),
                "s5": round(res.weight_s5_yield, 2),
            },
            "hl_cross_margin_mult": round(res.hl_cross_margin_mult, 3),
            "hlp_ratchet_skim_rate": round(res.hlp_ratchet_skim_rate, 2),
        }
