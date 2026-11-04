"""Solana DEX HFT portfolio with Hyperliquid sensor and modeled cash sweep.
PAPER mode models Jito fees and yield, without signed swaps or deposits.
"""

from core.bounded_cache import BoundedCache
import calendar
import json
import os
import time
from typing import Any, Dict, List, Optional

try:
    import orjson
except ImportError:
    orjson = None  # type: ignore

from core.state_store import publish_portfolio_state, portfolio_lock, portfolio_transaction
from config import AppConfig
from network.http_client import HttpSession
from core.rust_ffi import Web3QuantRustCore as QuantumV5RustBridge
from core.guards import (
    ContractSecurityShield,
)
from network.telegram_notifier import default_telegram_notifier
from engines.pod_registry import StrategyPodRegistry
from network.solana_onchain_oracle import SolanaOnChainOracle


HL_INFO_URL = "https://api.hyperliquid.xyz/info"


class CopyTradingEngine:
    def __init__(self, state_path: str = "data/portfolio_state.json", config: Optional[AppConfig] = None) -> None:
        self.state_path = state_path
        self.config = config or AppConfig()
        self.session = HttpSession()
        self.rust_core = QuantumV5RustBridge()
        self.security_shield = ContractSecurityShield(self.session)
        self.solana_oracle = SolanaOnChainOracle(self.session)
        self._known_solana_items: Dict[str, Dict[str, Any]] = BoundedCache()
        with portfolio_lock(self.state_path):
            self.state = self._load_or_init_state()


    def _save_state(self, state: Optional[Dict[str, Any]] = None) -> None:
        st = state if state is not None else self.state
        st["version"] = self.config.version
        st["architecture"] = self.config.architecture
        st["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        publish_portfolio_state(self.state_path, st)

    def _log_event(self, engine: str, action: str, details: Dict[str, Any]) -> None:
        entry = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "mode": self.config.mode,
            "engine": engine,
            "action": action,
            **details,
        }
        self.state["trade_log"].append(entry)
        if len(self.state["trade_log"]) > 300:
            self.state["trade_log"] = self.state["trade_log"][-300:]
        try:
            default_telegram_notifier.notify_trade_async(entry)
        except Exception:
            pass


    def fetch_dexscreener_live_tape(self, token_addresses: List[str]) -> Dict[str, Dict[str, Any]]:
        if not token_addresses:
            return {}
        tape: Dict[str, Dict[str, Any]] = {}
        onchain_tape: Dict[str, Dict[str, Any]] = {}

        # Processed pool observations supply price/liquidity; indexed trades supply activity.
        sol_lookup_items: List[Dict[str, Any]] = []
        for addr in token_addresses[:30]:
            item = (
                self._known_solana_items.get(addr)
                or (self.state.get("hft_positions") or {}).get(addr)
            )
            if item and item.get("pool_address") and item.get("chain", "solana") == "solana":
                sol_lookup_items.append(item)

        if sol_lookup_items:
            try:
                _, _, onchain_tape = self.solana_oracle.fetch_live_onchain_tape(
                    sol_lookup_items, sol_price_usd=self.fetch_sol_sensor_mid())
                tape.update(onchain_tape)
            except Exception:
                pass

        # Oracle observations are not five-minute trade counts.
        joined = ",".join(token_addresses[:30])
        url = f"https://api.dexscreener.com/latest/dex/tokens/{joined}"
        try:
            data = self.session.get(url, timeout=10).json() or {}
            indexed_tokens = set()
            for pair in data.get("pairs") or []:
                if pair.get("chainId") != "solana":
                    continue
                base_addr = (pair.get("baseToken") or {}).get("address")
                px = pair.get("priceUsd")
                if base_addr and px and base_addr not in indexed_tokens:
                    live = onchain_tape.get(base_addr)
                    if live and pair.get("pairAddress") != live.get("pool_address"):
                        continue
                    tx_m5 = (pair.get("txns") or {}).get("m5") or {}
                    tx_h1 = (pair.get("txns") or {}).get("h1") or {}
                    m5_b = int(tx_m5.get("buys") or 0)
                    m5_s = int(tx_m5.get("sells") or 0)
                    h1_b = int(tx_h1.get("buys") or 0)
                    h1_s = int(tx_h1.get("sells") or 0)
                    chg = pair.get("priceChange") or {}
                    m5_chg = float(chg.get("m5") or 0.0)
                    h1_chg = float(chg.get("h1") or 0.0)
                    liq_u = float((pair.get("liquidity") or {}).get("usd") or 0.0)
                    entry_meta = {
                        "price_usd": float(px),
                        "m5_chg_pct": m5_chg,
                        "h1_chg_pct": h1_chg,
                        "m5_buys": float(m5_b),
                        "m5_sells": float(m5_s),
                        "m5_bs_ratio": round((m5_b + 1.0) / (m5_s + 1.0), 2),
                        "h1_bs_ratio": round((h1_b + 1.0) / (h1_s + 1.0), 2),
                        "liquidity_usd": liq_u,
                    }
                    if live:
                        # Never replace indexed windows/counts with reserve observations.
                        entry_meta.update({k: v for k, v in live.items() if k not in {
                            "m5_chg_pct", "h1_chg_pct", "m5_buys", "m5_sells",
                            "m5_bs_ratio", "h1_bs_ratio",
                        }})
                    indexed_tokens.add(base_addr)
                    tape[base_addr] = entry_meta
            return tape
        except Exception:
            return tape

    def _read_prefetch_state(self):
        # Atomic publication allows a lock-free read. Only the transaction may
        # initialize state; prefetch must never publish an obsolete snapshot.
        try:
            with open(self.state_path, "rb") as handle:
                return json.load(handle)
        except FileNotFoundError:
            return {}


    def _prefetch_dex_inputs(self, discovery_data):
        snapshot = self._read_prefetch_state()
        dex = discovery_data.get("dex_markets") or {}
        tokens = (dex.get("solana_breakout_tokens") or [])
        items = {}
        for group in ("hft_positions",):
            items.update(snapshot.get(group, {}))
        items.update({t["token_address"]: t for t in tokens if t.get("token_address")})
        for addr, item in items.items():
            if item.get("chain", "solana") == "solana":
                self._known_solana_items[addr] = item
        tape = {}
        addresses = list(items)
        for start in range(0, len(addresses), 30):
            tape.update(self.fetch_dexscreener_live_tape(addresses[start:start + 30]))
        verdicts = {(t.get("chain", "solana"), t["token_address"]):
                    self.security_shield.verify_token(t.get("chain", "solana"), t["token_address"])
                    for t in tokens if t.get("token_address")}
        return tape, verdicts


    # -------------------------------------------------------------------------
    # ENGINE 3 ($2,500 / 25%): SOLANA SUB-SLOT (<400ms) JITO FRANKFURT HFT ENGINE
    # -------------------------------------------------------------------------
    def sync_hft_scalp_positions(self, discovery_data):
        tape, verdicts = self._prefetch_dex_inputs(discovery_data)
        return self._sync_hft_scalp_positions(discovery_data, tape, verdicts)

    @portfolio_transaction
    def _sync_hft_scalp_positions(self, discovery_data, tape, verdicts):
        hft_cfg = self.config.hft
        if self.config.mode != "PAPER":
            raise RuntimeError("Live signed Solana execution is not implemented")
        b = self.state["balances"]
        hft_positions = self.state.setdefault("hft_positions", {})

        b.setdefault("hft_cash_usd", 0.0)
        b.setdefault("hft_invested_usd", 0.0)
        sensor = self.state.get("cross_chain_sensor") or {}
        sensor_fresh = -2.0 <= time.time() - float(sensor.get("updated_at_epoch", 0)) <= 15.0
        sol_impulse = float(sensor.get("sol_perp_3s_impulse_pct", 0)) if sensor_fresh else 0.0
        sol_obi = float(sensor.get("sol_perp_l2_obi", 0)) if sensor_fresh else 0.0

        dex_data = discovery_data.get("dex_markets") or {}
        sol_tokens = dex_data.get("solana_breakout_tokens") or []
        token_by_addr = {t["token_address"]: t for t in sol_tokens}
        for st in sol_tokens:
            if st.get("token_address"):
                self._known_solana_items[st["token_address"]] = st

        dex_hft_keys = list(hft_positions)
        live_prices = {k: v["price_usd"] for k, v in tape.items()} if dex_hft_keys else {}
        now_ts = time.time()
        closed_or_trimmed = []

        # Step A: Evaluate open DEX HFT scalps in Native Rust (`rust_evaluate_hft_scalp_tick`)
        for t_addr, pos in list(hft_positions.items()):
            t_meta = token_by_addr.get(t_addr)
            cur_px = live_prices.get(t_addr) or live_prices.get(t_addr.lower()) or (t_meta["price_usd"] if t_meta else pos["current_px_usd"])
            pos["current_px_usd"] = cur_px
            entry_px = max(float(pos["entry_px_usd"]), 1e-12)
            peak_px = max(float(pos.get("peak_px_usd") or entry_px), cur_px)
            pos["peak_px_usd"] = peak_px
            gain = (cur_px - entry_px) / entry_px
            pos["gain_pct"] = round(gain * 100.0, 2)
            pos["peak_gain_pct"] = round(((peak_px - entry_px) / entry_px) * 100.0, 2)
            pos["current_value_usd"] = round(float(pos["remaining_cost_usd"]) * (1.0 + gain), 2)
            pos["unrealized_pnl_usd"] = round(pos["current_value_usd"] - float(pos["remaining_cost_usd"]), 2)
            hold_secs = max(0.0, now_ts - float(pos.get("opened_at_epoch") or now_ts))
            pos["hold_seconds"] = round(hold_secs, 1)

            hft_res = self.rust_core.lib.rust_evaluate_hft_scalp_tick(
                entry_px,
                cur_px,
                peak_px,
                float(pos.get("stop_loss_px_usd") or (entry_px * 0.962)),
                float(pos["remaining_cost_usd"]),
                float(pos.get("liquidity_usd") or 150_000.0),
                hold_secs,
                hft_cfg.max_hold_seconds,
                1 if pos.get("wave_tp_triggered") else 0,
                sol_impulse,
                sol_obi,
            )
            if hft_res.action_code == -9:
                continue
            pos["stop_loss_px_usd"] = hft_res.new_stop_loss_px

            if hft_res.action_code != 0 and hft_res.fraction_to_sell > 0.0:
                frac = float(hft_res.fraction_to_sell)
                cost_sold = round(float(pos["remaining_cost_usd"]) * frac, 2)
                fee_u = round(hft_res.fee_and_jito_usd, 2)
                pnl = round(hft_res.net_realized_pnl_usd, 2)
                proceeds = round(max(0.0, cost_sold + pnl), 2)
                pos["remaining_cost_usd"] = round(max(0.0, float(pos["remaining_cost_usd"]) - cost_sold), 2)
                b["hft_cash_usd"] = round(float(b.get("hft_cash_usd") or 0.0) + proceeds, 2)
                b["hft_invested_usd"] = round(max(0.0, float(b.get("hft_invested_usd") or 0.0) - cost_sold), 2)
                b["realized_pnl_usd"] = round(float(b.get("realized_pnl_usd") or 0.0) + pnl, 2)

                if hft_res.action_code == 1:
                    pos["wave_tp_triggered"] = True
                    act_str = "HFT_WAVE_TP_60PCT_AT_8_5PCT"
                else:
                    hft_positions.pop(t_addr, None)
                    act_str = "HFT_SCALP_EXIT"

                if frac >= 0.99 or pos["remaining_cost_usd"] <= 1.0:
                    hft_positions.pop(t_addr, None)

                # Easley, Lopez de Prado & O'Hara (2012, Review of Financial Studies 25(5), 1457-1493):
                # VPIN Flow Toxicity 1-Strike Quarantine: quarantine any losing HFT pool for 24h (and permanently on 2 strikes).
                if pnl <= 0.0:
                    self.state.setdefault("hft_token_cooldowns", {})[t_addr] = now_ts + hft_cfg.loss_quarantine_seconds
                    strikes = self.state.setdefault("hft_token_strikes", {})
                    strikes[t_addr] = int(strikes.get(t_addr) or 0) + 1
                    if strikes[t_addr] >= 2 and t_addr not in self.state["tokens_bought_once"]:
                        self.state["tokens_bought_once"].append(t_addr)

                self._log_event("HFT_ENGINE", act_str, {
                    "symbol": pos["symbol"],
                    "proceeds_usd": proceeds,
                    "fee_paid_usd": fee_u,
                    "realized_pnl_usd": pnl,
                    "hold_seconds": pos["hold_seconds"],
                })
                closed_or_trimmed.append(t_addr)

        # Step B: Evaluate New Slot-0 Jito Frankfurt HFT Entries in Native Rust (`rust_evaluate_hft_slot0_entry`)
        opened_hft = []
        hft_cooldowns = self.state.setdefault("hft_token_cooldowns", {})
        for hk, h_exp in list(hft_cooldowns.items()):
            if now_ts > float(h_exp):
                hft_cooldowns.pop(hk, None)

        hft_cand_addrs = [t["token_address"] for t in sol_tokens[:15]]
        live_hft_tape = tape if hft_cand_addrs else {}

        for t_info in sol_tokens:
            if not sensor_fresh or hft_cfg.allocated_capital_usd <= 0:
                break
            if t_info.get("chain", "solana") != "solana" or not t_info.get("pool_address"):
                continue
            if len(hft_positions) >= hft_cfg.max_concurrent_scalps:
                break
            t_addr = t_info["token_address"]
            if (
                t_addr in hft_positions
                or t_addr in hft_cooldowns
                or t_addr in self.state.get("tokens_bought_once", [])
            ):
                continue
            tape_meta = live_hft_tape.get(t_addr) or live_hft_tape.get(t_addr.lower())
            if not tape_meta:
                continue
            if (tape_meta.get("source") != "PROCESSED_POOL_OBSERVATION"
                    or tape_meta.get("pool_address") != t_info["pool_address"]
                    or not tape_meta.get("execution_liquidity_supported", False)):
                continue
            liq = float(tape_meta.get("liquidity_usd") or t_info.get("liquidity_usd") or 0.0)
            if liq < hft_cfg.min_pool_liquidity_usd:
                continue

            raw_px = float(tape_meta["price_usd"])
            m5_chg = float(tape_meta.get("m5_chg_pct") or 0.0)
            h1_chg = float(tape_meta.get("h1_chg_pct") or 0.0)
            m5_buys = float(tape_meta.get("m5_buys") or 0.0)
            m5_bs = float(tape_meta.get("m5_bs_ratio") or 1.0)
            # Cont, Kukanov & Stoikov (2014) OFI Gate + Moskowitz, Ooi & Pedersen (2012) Time-Series Momentum:
            # Require m5_buys >= 35, B/S >= 2.10x, +1.80% <= m5_chg <= +6.50%, and h1_chg >= +3.0%
            if (
                m5_buys < float(hft_cfg.min_5m_buys_count)
                or m5_bs < hft_cfg.min_1m_buy_sell_ratio
                or not (hft_cfg.min_10s_impulse_pct <= m5_chg <= hft_cfg.max_10s_impulse_pct)
                or h1_chg < hft_cfg.min_1h_trend_chg_pct
            ):
                continue
            bs_ratio = m5_bs
            impulse_10s = m5_chg
            sec_check = verdicts.get(("solana", t_addr), {})
            if not sec_check.get("is_safe", False):
                continue

            in_res = self.rust_core.lib.rust_evaluate_hft_slot0_entry(
                raw_px,
                liq,
                3,
                bs_ratio,
                impulse_10s,
                sol_impulse,
                sol_obi,
                1,
                hft_cfg.base_bullet_usd,
            )
            if in_res.action_code != 1:
                continue

            bullet_u = round(float(in_res.bullet_usd), 2)
            if float(b.get("hft_cash_usd") or 0.0) - bullet_u < hft_cfg.min_cash_reserve_usd:
                continue

            entry_fee_u = round(bullet_u * (hft_cfg.dex_lp_fee_bps / 10_000.0) + hft_cfg.jito_frankfurt_tip_usd, 2)
            if float(b.get("hft_cash_usd") or 0.0) - bullet_u - entry_fee_u < hft_cfg.min_cash_reserve_usd:
                continue
            eff_entry_px = raw_px * (1.0 + (hft_cfg.hft_copy_wave_slippage_bps / 10_000.0))
            hft_cooldowns[t_addr] = now_ts + hft_cfg.token_cooldown_seconds

            hft_pos = {
                "sleeve": "HFT_ENGINE",
                "execution_mode": "PAPER",
                "execution_endpoint": hft_cfg.jito_bundle_url,
                "strategy_id": hft_cfg.strategy_id,
                "chain": "solana",
                "symbol": t_info["symbol"],
                "token_address": t_addr,
                "pool_address": t_info["pool_address"],
                "entry_px_usd": eff_entry_px,
                "current_px_usd": raw_px,
                "peak_px_usd": raw_px,
                "initial_cost_usd": bullet_u,
                "remaining_cost_usd": bullet_u,
                "current_value_usd": bullet_u,
                "fees_paid_usd": entry_fee_u,
                "unrealized_pnl_usd": 0.0,
                "gain_pct": 0.0,
                "peak_gain_pct": 0.0,
                "liquidity_usd": liq,
                "target_wave_tp_px_usd": in_res.target_scalp_tp_px,
                "stop_loss_px_usd": in_res.hard_scalp_sl_px,
                "impulse_score": round(in_res.impulse_score, 1),
                "max_hold_seconds": hft_cfg.max_hold_seconds,
                "hold_seconds": 0.0,
                "wave_tp_triggered": False,
                "opened_at_epoch": now_ts,
                "opened_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            hft_positions[t_addr] = hft_pos
            b["hft_cash_usd"] = round(float(b.get("hft_cash_usd") or 0.0) - bullet_u - entry_fee_u, 2)
            b["hft_invested_usd"] = round(float(b.get("hft_invested_usd") or 0.0) + bullet_u, 2)
            b["realized_pnl_usd"] = round(float(b.get("realized_pnl_usd") or 0.0) - entry_fee_u, 2)
            opened_hft.append(hft_pos)
            self._log_event("HFT_ENGINE", "HFT_SLOT0_JITO_BUY", {
                "chain": "solana",
                "symbol": t_info["symbol"],
                "bullet_usd": bullet_u,
                "fee_paid_usd": entry_fee_u,
                "entry_px_usd": eff_entry_px,
                "impulse_score": hft_pos["impulse_score"],
            })

        self._save_state()
        return {"opened": opened_hft, "closed_or_trimmed": closed_or_trimmed}


    @classmethod
    def read_portfolio_summary(cls, state_path="data/portfolio_state.json", config=None, live_path=None):
        """Read an atomically published snapshot without initializing trading clients.

        Missing/invalid state is an error: monitoring must never initialize a portfolio.
        """
        reader = cls.__new__(cls)
        reader.state_path = state_path
        reader.config = config or AppConfig()
        with open(state_path, "rb") as handle:
            reader.state = json.load(handle)
        if live_path is not None:
            from web.live_marks import overlay_live_marks
            overlay_live_marks(reader.state, live_path)
        return reader.get_portfolio_summary()

    def _load_or_init_state(self):
        if os.path.exists(self.state_path):
            with open(self.state_path, 'rb') as handle:
                state = json.load(handle)
            # Refuse to silently discard existing exposure. Migration is cash-only.
            retired = ('perp_positions', 'spot_positions', 'polymarket_positions')
            if any(state.get(key) for key in retired) or any(
                p.get('chain', 'solana') != 'solana' or str(k).startswith('L2:')
                for k, p in state.get('hft_positions', {}).items()
            ):
                raise ValueError('Portfolio contains retired strategy exposure; reconcile it before running Solana HFT')
            b = state['balances']
            if any(float(b.get(k, 0)) != 0 for k in ('perp_margin_used_usd', 'spot_invested_usd', 'polymarket_invested_usd', 'vault_allocated_usd')):
                raise ValueError('Portfolio contains retired invested capital; reconcile it before running Solana HFT')
            for key in ('perp_cash_usd', 'spot_cash_usd', 'polymarket_cash_usd', 'vault_cash_usd'):
                b['hft_cash_usd'] = round(float(b.get('hft_cash_usd', 0)) + float(b.pop(key, 0)), 2)
            b['sweep_cash_usd'] = b.get('sweep_cash_usd', b.pop('sleeve5_core_cash_usd', 0))
            b['skimmed_profit_vault_usd'] = b.get('skimmed_profit_vault_usd', b.get('skimmed_profit_hlp_vault_usd', 0))
            for key in list(b):
                if key.startswith(('perp_', 'spot_', 'polymarket_', 'vault_', 'sleeve5_', 'skimmed_profit_hlp_')):
                    b.pop(key)
            for key in list(state):
                if key.startswith(('perp_', 'spot_', 'polymarket_', 'vault_', 'sleeve5_')):
                    state.pop(key)
            return state
        state = {
            'version': self.config.version, 'architecture': self.config.architecture,
            'mode': self.config.mode, 'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'balances': {'hft_cash_usd': self.config.hft.allocated_capital_usd,
                         'hft_invested_usd': 0., 'sweep_cash_usd': 0.,
                         'realized_pnl_usd': 0., 'accrued_funding_and_carry_usd': 0.,
                         'skimmed_profit_vault_usd': 0.,
                         'last_ratchet_watermark_usd': self.config.total_capital_usd},
            'hft_positions': {}, 'yield_sweep_state': {}, 'tokens_bought_once': [],
            'trade_log': [],
        }
        self._save_state(state)
        return state

    def fetch_sol_sensor_mid(self):
        """Read only a fresh SOL sensor mark; never poll other markets."""
        try:
            with open('/dev/shm/q5_live_l2_books.json', 'rb') as handle:
                data = json.load(handle)
            if 0 <= time.time() - float(data.get('updated_at_epoch', 0)) <= 10:
                return float(data.get('mids', {}).get('SOL', 0))
        except (OSError, ValueError, TypeError):
            pass
        return 0.0

    @portfolio_transaction
    def sync_yield_sweep_and_ratchet(self):
        cfg, b = self.config.yield_sweep, self.state['balances']
        if self.config.mode != 'PAPER':
            raise RuntimeError('Live signed Solana execution is not implemented')
        now = time.time()
        idle = max(0., b['hft_cash_usd'])
        kamino = round(idle * .70, 2)
        jitosol = round(idle - kamino, 2)
        annual = kamino * cfg.kamino_usdc_apy_pct / 100 + jitosol * cfg.jitosol_apy_pct / 100
        dt = max(0., min(7200., now - b.get('last_yield_accrual_epoch', now)))
        accrued = round(annual * dt / (365 * 86400), 4)
        b['last_yield_accrual_epoch'] = now
        b['accrued_funding_and_carry_usd'] = round(b.get('accrued_funding_and_carry_usd', 0) + accrued, 4)
        b['sweep_cash_usd'] = round(b.get('sweep_cash_usd', 0) + accrued, 4)
        equity = self.get_portfolio_summary()['total_equity_usd']
        watermark = b.get('last_ratchet_watermark_usd', self.config.total_capital_usd)
        skimmed = False
        if equity >= watermark + cfg.profit_ratchet_watermark_step_usd and idle >= cfg.profit_ratchet_skim_usd:
            skim = cfg.profit_ratchet_skim_usd
            b['hft_cash_usd'] = round(idle - skim, 2)
            b['skimmed_profit_vault_usd'] = round(b.get('skimmed_profit_vault_usd', 0) + skim, 2)
            b['last_ratchet_watermark_usd'] = watermark + cfg.profit_ratchet_watermark_step_usd
            skimmed = True
            self._log_event('CASH_SWEEP_OVERLAY', 'PAPER_PROFIT_RESERVE', {'skim_amount_usd': skim})
        idle = b['hft_cash_usd']
        kamino = round(idle * .70, 2)
        jitosol = round(idle - kamino, 2)
        annual = kamino * cfg.kamino_usdc_apy_pct / 100 + jitosol * cfg.jitosol_apy_pct / 100
        self.state['yield_sweep_state'] = {
            'mode': 'MODELED_ONLY',
            'idle_cash_swept_breakdown': {'kamino_usdc_8_45_apy_usd': kamino, 'jitosol_4_86_apy_usd': jitosol},
            'total_idle_cash_swept_usd': idle,
            'est_annual_idle_sweep_yield_usd': round(annual, 2),
            'combined_sleeve5_annual_yield_usd': round(annual, 2),
        }
        b['idle_cash_swept_total_usd'] = idle
        self._save_state()
        self._record_equity_history_point(self.get_portfolio_summary())
        return {'yield_sweep_state': self.state['yield_sweep_state'], 'profit_ratchet_skim_triggered': skimmed}

    def sync_all_sleeves(self, discovery_data):
        return {'engine_hft': self.sync_hft_scalp_positions(discovery_data),
                'overlay_yield_sweep': self.sync_yield_sweep_and_ratchet()}

    def _record_equity_history_point(self, summary):
        path = os.path.join(os.path.dirname(self.state_path), 'equity_history.json')
        try:
            with open(path) as handle:
                history = json.load(handle)
        except (OSError, ValueError):
            history = []
        now = time.time()
        if history and now - history[-1]['epoch'] < 40:
            return
        history.append({'epoch': now, 'total_equity_usd': summary['total_equity_usd'],
                        'net_pnl_usd': summary['net_pnl_usd']})
        import tempfile
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, 'w') as handle:
                json.dump(history[-1440:], handle, allow_nan=False)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def get_portfolio_summary(self):
        b = self.state['balances']
        positions = list(self.state.get('hft_positions', {}).values())
        upnl = round(sum(float(p.get('unrealized_pnl_usd', 0)) for p in positions), 2)
        equity = round(b.get('hft_cash_usd', 0) + b.get('hft_invested_usd', 0) + upnl +
                       b.get('sweep_cash_usd', 0) + b.get('skimmed_profit_vault_usd', 0), 2)
        pods = StrategyPodRegistry.compute_all_pod_metrics(self.state, {})
        fees = round(sum(p['fees_paid_usd'] for p in pods), 2)
        net = round(equity - self.config.total_capital_usd, 2)
        trades = self.state.get('trade_log', [])
        try:
            with open(os.path.join(os.path.dirname(self.state_path), 'equity_history.json')) as handle:
                history = json.load(handle)[-60:]
        except (OSError, ValueError):
            history = []
        return {'version': self.config.version, 'architecture': self.config.architecture,
                'mode': self.state.get('mode', 'PAPER'), 'total_equity_usd': equity,
                'net_pnl_usd': net, 'total_fees_paid_usd': fees, 'gross_pnl_before_fees_usd': net + fees,
                'strategy_pods': pods, 'balances': b, 'equity_history': history,
                'live_scorecard': {'combined_unrealized_pnl_usd': upnl,
                    'realized_trading_pnl_usd': b.get('realized_pnl_usd', 0),
                    'accrued_funding_and_carry_usd': b.get('accrued_funding_and_carry_usd', 0)},
                'open_hft_positions_count': len(positions), 'hft_positions': positions,
                'unrealized_hft_pnl_usd': upnl, 'yield_sweep_state': self.state.get('yield_sweep_state', {}),
                'cross_chain_sensor': self.state.get('cross_chain_sensor', {}),
                'ws_stream_telemetry': self.state.get('ws_stream_telemetry', {}),
                'all_trade_log': trades, 'recent_trades': trades[-25:], 'trade_log_total_count': len(trades)}
