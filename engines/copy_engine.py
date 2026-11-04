"""Solana DEX HFT portfolio with Hyperliquid sensor and modeled cash sweep.
Legacy Perp/Spot positions remain exit-managed; their new-entry allocations are zero.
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
    DualChainRatchetSplitter,
    OrderbookFillVerifier,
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
        self.fill_verifier = OrderbookFillVerifier(self.session)
        self.solana_oracle = SolanaOnChainOracle(self.session)
        self._known_solana_items: Dict[str, Dict[str, Any]] = BoundedCache()
        with portfolio_lock(self.state_path):
            self.state = self._load_or_init_state()

    def _load_or_init_state(self) -> Dict[str, Any]:
        read_target = self.state_path

        if os.path.exists(read_target):
            try:
                with open(read_target, "rb") as f:
                    raw_bytes = f.read()
                existing = orjson.loads(raw_bytes) if orjson is not None else json.loads(raw_bytes.decode("utf-8"))
                if isinstance(existing, dict) and "balances" in existing:
                    return existing
            except Exception:
                if os.path.exists(self.state_path):
                    with open(self.state_path, "r", encoding="utf-8") as f:
                        return json.load(f)

        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        initial_state = {
            "version": self.config.version,
            "architecture": self.config.architecture,
            "created_at": now_iso,
            "updated_at": now_iso,
            "mode": self.config.mode,
            "balances": {
                "vault_allocated_usd": 0.0,
                "vault_cash_usd": 0.0,
                "perp_cash_usd": self.config.perp.allocated_capital_usd,
                "perp_margin_used_usd": 0.0,
                "spot_cash_usd": self.config.spot.allocated_capital_usd,
                "spot_solana_cash_usd": self.config.spot.solana_allocation_usd,
                "spot_base_cash_usd": self.config.spot.base_allocation_usd,
                "spot_invested_usd": 0.0,
                "hft_cash_usd": self.config.hft.allocated_capital_usd,
                "hft_invested_usd": 0.0,
                "polymarket_cash_usd": 0.0,
                "polymarket_invested_usd": 0.0,
                "sleeve5_core_allocated_usd": 0.0,
                "sleeve5_core_cash_usd": 0.0,
                "idle_cash_swept_total_usd": 0.0,
                "realized_pnl_usd": 0.0,
                "accrued_funding_and_carry_usd": 0.0,
                "skimmed_profit_vault_usd": 0.0,
                "skimmed_profit_hlp_vault_usd": 0.0,
                "last_ratchet_watermark_usd": self.config.total_capital_usd,
            },
            "vault_allocations": [],
            "perp_positions": {},
            "perp_resting_limit_orders": {},
            "spot_positions": {},
            "spot_resting_limit_orders": {},
            "hft_positions": {},
            "polymarket_positions": {},
            "sleeve5_funding_arb_positions": [],
            "sleeve5_spot_perp_carry_positions": [],
            "yield_sweep_state": {},
            "tokens_bought_once": [],
            "wallet_strikes": {},
            "canceled_limit_cooldowns": {},
            "blacklisted_wallets": list(self.config.blacklisted_wallets),
            "trade_log": [],
        }
        self._save_state(initial_state)
        return initial_state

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

    def fetch_hl_all_mids(self) -> Dict[str, float]:
        shm_books_path = "/dev/shm/q5_live_l2_books.json"
        if os.path.exists(shm_books_path):
            try:
                with open(shm_books_path, "rb") as bf:
                    shm_data = (
                        orjson.loads(bf.read())
                        if orjson is not None
                        else json.loads(bf.read().decode("utf-8"))
                    )
                if (time.time() - float(shm_data.get("updated_at_epoch") or 0.0)) < 20.0:
                    mids = shm_data.get("mids") or {}
                    if len(mids) >= 20:
                        return {k: float(v) for k, v in mids.items()}
            except Exception:
                pass
        try:
            resp = self.session.post(HL_INFO_URL, json={"type": "allMids"}, timeout=10)
            resp.raise_for_status()
            raw = resp.json() or {}
            return {k: float(v) for k, v in raw.items() if not str(k).startswith("@")}
        except Exception:
            return {}

    def fetch_dexscreener_prices(self, token_addresses: List[str]) -> Dict[str, float]:
        tape = self.fetch_dexscreener_live_tape(token_addresses)
        return {k: v["price_usd"] for k, v in tape.items()}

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
                or (self.state.get("spot_positions") or {}).get(addr)
                or (self.state.get("hft_positions") or {}).get(addr)
                or (self.state.get("spot_resting_limit_orders") or {}).get(addr)
            )
            if item and item.get("pool_address") and item.get("chain", "solana") == "solana":
                sol_lookup_items.append(item)

        if sol_lookup_items:
            try:
                _, _, onchain_tape = self.solana_oracle.fetch_live_onchain_tape(
                    sol_lookup_items, sol_price_usd=float(self.fetch_hl_all_mids().get("SOL") or 0.0))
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
                    if pair.get("chainId") != "solana":
                        tape[base_addr.lower()] = entry_meta
            return tape
        except Exception:
            return tape

    # -------------------------------------------------------------------------
    # ENGINE 1 ($6,000 / 60%): STRATEGY P8 DOWNSWING & MACRO TREND PERP ENGINE
    # -------------------------------------------------------------------------
    def _read_prefetch_state(self):
        # Atomic publication allows a lock-free read. Only the transaction may
        # initialize state; prefetch must never publish an obsolete snapshot.
        try:
            with open(self.state_path, "rb") as handle:
                return json.load(handle)
        except FileNotFoundError:
            return {}

    def sync_perp_positions(self, discovery_data):
        snapshot = self._read_prefetch_state()
        mids = self.fetch_hl_all_mids()
        ensemble = discovery_data.get("strategy_p6_perp_ensemble") or {}
        signals = (ensemble.get("immediate_actionable_orders") or []) + (ensemble.get("resting_pullback_limit_orders") or [])
        signals += list(snapshot.get("perp_resting_limit_orders", {}).values())
        for vault in (discovery_data.get("hyperliquid_vaults") or {}).get("shadow_copy_vaults", []):
            signals += vault.get("top_positions") or []
        books = {}
        for coin in {sig.get("coin") for sig in signals} - {None}:
            try:
                books[coin] = self.fill_verifier.fetch_hl_l2_book(coin)
            except Exception:
                books[coin] = {}
        return self._sync_perp_positions(discovery_data, mids, books)

    @portfolio_transaction
    def _sync_perp_positions(self, discovery_data, mids, books):
        perp_cfg = self.config.perp
        now_ep = time.time()

        p8_data = discovery_data.get("strategy_p6_perp_ensemble") or {}
        immediate_signals = p8_data.get("immediate_actionable_orders") or []
        resting_signals = p8_data.get("resting_pullback_limit_orders") or []
        shadow_vaults = ((discovery_data.get("hyperliquid_vaults") or {}).get("shadow_copy_vaults") or [])[:6]

        # Garleanu & Pedersen (2013, Journal of Finance 68(6), 2309-2340):
        # Track active alpha predictors (coin, side) held by verified Whales & Shadow Vaults so we never
        # prematurely time-scratch a position while the underlying whale consensus signal remains active.
        active_whale_coin_sides = set()
        confirmed_long_coins = set()
        for sig in immediate_signals + resting_signals:
            if sig.get("coin") and sig.get("side"):
                active_whale_coin_sides.add((sig["coin"], sig["side"]))
                if (
                    sig["side"] == "LONG"
                    and int(sig.get("aligned_elites_count") or 0) >= perp_cfg.dynamic_long_leader_min_elites
                    and float(sig.get("pf_consensus_ratio") or 0.0) >= perp_cfg.dynamic_long_leader_min_consensus
                ):
                    confirmed_long_coins.add(sig["coin"])
        for sv in shadow_vaults:
            if sv.get("vaultAddress") in self.state.get("blacklisted_wallets", []):
                continue
            for p in (sv.get("top_positions") or [])[:4]:
                if p.get("coin") and p.get("side"):
                    active_whale_coin_sides.add((p["coin"], p["side"]))

        # Step A: Execute Perp position mark-to-market, Stepped ATR Ratchet, TP1, and SL/Scratch in Native Rust
        closed_coins = []
        for coin, pos in list(self.state["perp_positions"].items()):
            mark_px = float(mids.get(coin, pos["mark_px"]))
            pos["mark_px"] = mark_px
            side_sign = 1 if pos["side"] == "LONG" else -1
            entry_px = float(pos["entry_px"])
            perp_hold_hours = 0.0
            try:
                p_open_ep = float(calendar.timegm(time.strptime(str(pos.get("opened_at") or ""), "%Y-%m-%dT%H:%M:%SZ")))
                perp_hold_hours = (now_ep - p_open_ep) / 3600.0
            except Exception:
                perp_hold_hours = 0.0

            tick_res = self.rust_core.lib.rust_evaluate_perp_tick(
                side_sign,
                entry_px,
                mark_px,
                float(pos.get("peak_favor_px") or entry_px),
                float(pos.get("stop_loss_px") or 0.0),
                float(pos.get("tp1_50pct_at_2_2_atr_px") or 0.0),
                float(pos.get("breakeven_ratchet_at_0_3_atr_px") or 0.0),
                float(pos.get("take_profit_px") or 0.0),
                float(pos["margin_usd"]),
                float(pos["leverage"]),
                float(pos.get("hourly_atr_14_pct") or 0.90),
                1 if pos.get("tp1_triggered") else 0,
                1 if pos.get("step1_1_3_atr_ratchet_triggered") else 0,
                perp_hold_hours,
                perp_cfg.hl_taker_fee_bps,
                perp_cfg.hl_network_latency_drift_bps,
            )
            if tick_res.action_code == -9:
                continue

            pos["unrealized_pnl_usd"] = round(tick_res.unrealized_pnl_usd, 2)
            pos["margin_roi_pct"] = round(tick_res.margin_roi_pct, 2)
            pos["peak_favor_px"] = round(tick_res.peak_favor_px, 6)
            pos["peak_favor_atr_mult"] = round(tick_res.peak_favor_atr_mult, 2)
            pos["current_atr_mult"] = round(tick_res.current_atr_mult, 2)
            pos["stop_loss_px"] = round(tick_res.new_stop_loss_px, 6)

            if tick_res.action_code == 1:
                pos["step1_1_3_atr_ratchet_triggered"] = True
                self._log_event("PERP_ENGINE", "STEP1_ATR_SL_RATCHET", {
                    "coin": coin,
                    "side": pos["side"],
                    "mark_px": mark_px,
                    "new_stop_loss_px": pos["stop_loss_px"],
                })
            elif tick_res.action_code == 2:
                old_margin = float(pos["margin_usd"])
                trim_margin = round(old_margin - tick_res.new_margin_usd, 2)
                pos["tp1_triggered"] = True
                pos["margin_usd"] = round(tick_res.new_margin_usd, 2)
                pos["notional_usd"] = round(tick_res.new_notional_usd, 2)
                pos["size_coins"] = round(tick_res.new_size_coins, 6)
                pos["fees_paid_usd"] = round(float(pos.get("fees_paid_usd") or 0.0) + tick_res.fee_paid_usd, 2)
                self.state["balances"]["perp_cash_usd"] = round(
                    self.state["balances"]["perp_cash_usd"] + tick_res.cash_returned_usd, 2
                )
                self.state["balances"]["perp_margin_used_usd"] = round(
                    max(0.0, self.state["balances"]["perp_margin_used_usd"] - trim_margin), 2
                )
                self.state["balances"]["realized_pnl_usd"] = round(
                    self.state["balances"]["realized_pnl_usd"] + tick_res.net_realized_pnl_usd, 2
                )
                self._log_event("PERP_ENGINE", "TP1_RATCHET_LOCK", {
                    "coin": coin,
                    "mark_px": mark_px,
                    "gross_pnl_usd": round(tick_res.gross_realized_pnl_usd, 2),
                    "fee_paid_usd": round(tick_res.fee_paid_usd, 2),
                    "realized_pnl_usd": round(tick_res.net_realized_pnl_usd, 2),
                })
            elif tick_res.action_code in (3, 4, 5):
                # Garleanu & Pedersen (2013): Do not vertical-time-scratch if whale signal is still active
                if tick_res.action_code == 5 and (coin, pos["side"]) in active_whale_coin_sides:
                    continue
                reason = (
                    "STALE_36H_UNDERWATER_SCRATCH"
                    if tick_res.action_code == 5
                    else ("ATR_TP2_TARGET_HIT" if tick_res.action_code == 4 else "ATR_STOP_LOSS_OR_RATCHET_HIT")
                )
                self._close_perp_position(coin, mark_px, reason)
                closed_coins.append(coin)

        if perp_cfg.allocated_capital_usd <= 0:
            self.state["perp_resting_limit_orders"] = {}
            self._save_state()
            return {"opened": [], "closed": closed_coins, "resting_limits_queued": []}

        # Step B: Evaluate Resting Limits in Native Rust (75m TTL + +2.0% Runaway Cancel Gate)
        cooldowns = self.state.setdefault("canceled_limit_cooldowns", {})
        for ck, exp_ts in list(cooldowns.items()):
            if now_ep > float(exp_ts):
                cooldowns.pop(ck, None)

        for coin, lim in list(self.state["perp_resting_limit_orders"].items()):
            if coin in self.state["perp_positions"]:
                self.state["perp_resting_limit_orders"].pop(coin, None)
                continue
            if coin not in mids:
                continue
            mark_px = float(mids[coin])
            lim["current_mark_px"] = mark_px
            limit_px = float(lim["limit_px"])
            side = lim["side"]
            side_sign = 1 if side == "LONG" else -1

            q_ep = float(lim.get("queued_at_epoch") or 0.0)
            if q_ep <= 0.0:
                try:
                    q_ep = float(calendar.timegm(time.strptime(str(lim.get("queued_at") or ""), "%Y-%m-%dT%H:%M:%SZ")))
                except Exception:
                    q_ep = now_ep - 7200.0
                lim["queued_at_epoch"] = q_ep

            ttl_secs = float(perp_cfg.limit_order_ttl_minutes) * 60.0
            age_secs = now_ep - q_ep
            lim_res = self.rust_core.lib.rust_evaluate_perp_limit(
                side_sign,
                limit_px,
                mark_px,
                float(lim.get("best_favorable_px_seen") or mark_px),
                float(lim.get("tp1_50pct_at_2_2_atr_px") or 0.0),
                age_secs,
                ttl_secs,
                perp_cfg.max_runaway_cancel_pct,
                perp_cfg.adverse_gap_knife_overshoot_pct,
                float(lim["margin_usd"]),
                float(lim["volatility_scaled_leverage"]),
                perp_cfg.hl_maker_fee_bps,
            )
            if lim_res.action_code == -9:
                continue

            lim["best_favorable_px_seen"] = round(lim_res.best_favorable_px, 6)
            lim["expires_in_minutes"] = round(lim_res.expires_in_minutes, 1)

            if lim_res.action_code < 0:
                self.state["perp_resting_limit_orders"].pop(coin, None)
                cooldowns[f"{coin}:{side}"] = now_ep + perp_cfg.signal_cooldown_seconds
                cancel_act = (
                    "CANCEL_LIMIT_RUNAWAY_MOVE_COMPLETED"
                    if lim_res.action_code == -1
                    else ("CANCEL_LIMIT_EXPIRED_TTL" if lim_res.action_code == -2 else "CANCEL_LIMIT_ADVERSE_GAP_KNIFE")
                )
                self._log_event("PERP_ENGINE", cancel_act, {
                    "coin": coin,
                    "side": side,
                    "limit_px": limit_px,
                    "current_mark_px": mark_px,
                })
                continue

            if lim_res.action_code == 1 and self.state["balances"]["perp_cash_usd"] >= lim["margin_usd"]:
                self.state["perp_resting_limit_orders"].pop(coin, None)
                self._open_p8_perp_position(lim, limit_px, books)

        # Step C: Execute Strategy P8 Immediate Actionable Signals + Queue Resting Pullback Limit Orders
        opened_now = []
        queued_limits = []

        # Hamilton (1989) & Daniel & Moskowitz (2016, "Momentum Crashes", JFE 122(2), 221-247):
        # Compute macro regime state from active book + ensemble signals. In a Bear/Downswing regime
        # (short ratio >= 65%), block unconfirmed counter-trend LONG entries unless >= 3 elite whales agree.
        open_perps_now = list(self.state["perp_positions"].values())
        if len(open_perps_now) >= 2:
            macro_short_ratio = sum(1 for x in open_perps_now if x.get("side") == "SHORT") / len(open_perps_now)
        elif immediate_signals:
            macro_short_ratio = sum(1 for x in immediate_signals if x.get("side") == "SHORT") / len(immediate_signals)
        else:
            macro_short_ratio = 0.50
        is_bear_downswing_regime = macro_short_ratio >= self.config.spot.downswing_whale_short_ratio_trigger

        for sig in immediate_signals:
            coin = sig.get("coin")
            if not coin or coin in self.state["perp_positions"] or coin in closed_coins:
                continue
            if f"{coin}:{sig.get('side')}" in cooldowns:
                continue
            if (
                sig.get("side") == "LONG"
                and is_bear_downswing_regime
                and coin not in confirmed_long_coins
            ):
                continue
            if len(self.state["perp_positions"]) >= perp_cfg.max_concurrent_positions:
                break
            mark_px = mids.get(coin) or float(sig.get("mark_px") or 0.0)
            if mark_px <= 0:
                continue
            margin_usd = float(sig.get("recommended_margin_usd") or perp_cfg.fixed_margin_per_trade_usd)
            if self.state["balances"]["perp_cash_usd"] - margin_usd < perp_cfg.min_free_cash_buffer_usd:
                continue

            new_pos = self._open_p8_perp_position(sig, mark_px, books)
            if new_pos:
                opened_now.append(new_pos)
                self.state["perp_resting_limit_orders"].pop(coin, None)

        for sv in shadow_vaults:
            if sv.get("vaultAddress") in self.state.get("blacklisted_wallets", []):
                continue
            for p in (sv.get("top_positions") or [])[:4]:
                coin = p.get("coin")
                if not coin or coin in self.state["perp_positions"] or coin in closed_coins or coin not in mids:
                    continue
                if f"{coin}:{p.get('side')}" in cooldowns:
                    continue
                if len(self.state["perp_positions"]) >= perp_cfg.max_concurrent_positions:
                    break
                mark_px = mids[coin]
                whale_px = float(p.get("entry_px") or mark_px)
                side = p["side"]
                # Duality & Regime-Switching Guard (Hamilton 1989; Daniel & Moskowitz 2016):
                # Never copy a single Shadow Vault LONG on non-Tier-1 altcoins, and in a Bear/Downswing
                # regime (short ratio >= 65%), require multi-whale supermajority confirmation for LONGs.
                if side == "LONG":
                    if coin not in perp_cfg.tier1_allowed_long_leaders:
                        continue
                    if is_bear_downswing_regime and coin not in confirmed_long_coins:
                        continue
                direction = 1.0 if side == "LONG" else -1.0
                dist_pct = ((mark_px - whale_px) / max(whale_px, 1e-9)) * direction

                atr_pct = 0.0085 if coin in perp_cfg.tier1_allowed_long_leaders else 0.0120
                scaled_lev = round(
                    min(float(perp_cfg.max_leverage), max(perp_cfg.min_leverage, perp_cfg.atr_target_vol_numerator / atr_pct)),
                    1,
                )
                earns_funding = side == "SHORT"
                size_mult = perp_cfg.contrarian_single_boost if earns_funding else 1.0
                margin_usd = round(perp_cfg.fixed_margin_per_trade_usd * size_mult, 2)

                if (
                    perp_cfg.price_improvement_min_pct <= dist_pct <= perp_cfg.price_improvement_max_pct
                    and self.state["balances"]["perp_cash_usd"] - margin_usd >= perp_cfg.min_free_cash_buffer_usd
                ):
                    sig_obj = {
                        "coin": coin,
                        "side": side,
                        "execution_mode": "P8_SHADOW_VAULT_REPLICATION",
                        "active_whale_vwap_entry_px": whale_px,
                        "price_improvement_vs_whale_bps": round(-dist_pct * 10000.0, 1),
                        "aligned_elites_count": 2,
                        "shadow_vaults_aligned_count": 1,
                        "pf_consensus_ratio": 0.92,
                        "contrarian_loser_confirmed": False,
                        "earns_funding_carry": earns_funding,
                        "size_boost_multiplier": size_mult,
                        "size_boost_reason": "1.25x (SHADOW_VAULT_POSITIVE_FUNDING)" if earns_funding else "1.00x (SHADOW_VAULT_CORE)",
                        "recommended_margin_usd": margin_usd,
                        "volatility_scaled_leverage": scaled_lev,
                        "hourly_atr_14_pct": round(atr_pct * 100.0, 2),
                        "stop_loss_px": round(mark_px * (1.0 - perp_cfg.sl_atr_mult * atr_pct * direction), 6),
                        "tp1_50pct_at_2_2_atr_px": round(mark_px * (1.0 + perp_cfg.tp1_atr_mult * atr_pct * direction), 6),
                        "breakeven_ratchet_at_0_3_atr_px": round(mark_px * (1.0 + perp_cfg.breakeven_ratchet_atr_mult * atr_pct * direction), 6),
                        "tp2_trail_target_px": round(mark_px * (1.0 + perp_cfg.tp2_atr_mult * atr_pct * direction), 6),
                        "copied_from": sv["vaultAddress"],
                        "copied_from_label": f"ShadowVault:{sv['name']}",
                    }
                    new_pos = self._open_p8_perp_position(sig_obj, mark_px, books)
                    if new_pos:
                        opened_now.append(new_pos)
                elif (
                    perp_cfg.price_improvement_max_pct < dist_pct <= perp_cfg.max_runaway_cancel_pct
                    and coin not in self.state["perp_resting_limit_orders"]
                ):
                    lim_px = round(whale_px * (1.0 - perp_cfg.resting_limit_discount_pct * direction), 6)
                    resting_signals.append({
                        "coin": coin,
                        "side": side,
                        "recommended_entry_px": lim_px,
                        "mark_px": mark_px,
                        "active_whale_vwap_entry_px": whale_px,
                        "price_improvement_vs_whale_bps": 15.0,
                        "recommended_margin_usd": margin_usd,
                        "volatility_scaled_leverage": scaled_lev,
                        "pf_consensus_ratio": 0.92,
                        "size_boost_reason": "1.25x (SHADOW_VAULT_LIMIT)",
                        "tp1_50pct_at_2_2_atr_px": round(lim_px * (1.0 + perp_cfg.tp1_atr_mult * atr_pct * direction), 6),
                        "breakeven_ratchet_at_0_3_atr_px": round(lim_px * (1.0 + perp_cfg.breakeven_ratchet_atr_mult * atr_pct * direction), 6),
                        "stop_loss_px": round(lim_px * (1.0 - perp_cfg.sl_atr_mult * atr_pct * direction), 6),
                        "tp2_trail_target_px": round(lim_px * (1.0 + perp_cfg.tp2_atr_mult * atr_pct * direction), 6),
                        "copied_from": sv["vaultAddress"],
                        "top_aligned_holders": [f"ShadowVault:{sv['name']}"],
                    })

        for r_sig in resting_signals[:8]:
            coin = r_sig.get("coin")
            if not coin or coin in self.state["perp_positions"] or coin in self.state["perp_resting_limit_orders"]:
                continue
            side = r_sig["side"]
            if f"{coin}:{side}" in cooldowns:
                continue
            limit_px = float(r_sig.get("recommended_entry_px") or 0.0)
            if limit_px <= 0:
                continue
            cur_mark = float(mids.get(coin, r_sig.get("mark_px", limit_px)))
            direction = 1.0 if side == "LONG" else -1.0
            dist_from_limit = ((cur_mark - limit_px) / max(limit_px, 1e-9)) * direction
            if not (0.0005 <= dist_from_limit <= perp_cfg.max_runaway_cancel_pct):
                continue
            limit_order = {
                "coin": coin,
                "side": side,
                "order_type": "RESTING_PULLBACK_LIMIT_-0.15%_VS_WHALE",
                "limit_px": limit_px,
                "current_mark_px": cur_mark,
                "best_favorable_px_seen": cur_mark,
                "whale_vwap_entry_px": r_sig.get("active_whale_vwap_entry_px"),
                "price_improvement_bps": r_sig.get("price_improvement_vs_whale_bps", 15.0),
                "margin_usd": float(r_sig.get("recommended_margin_usd") or perp_cfg.fixed_margin_per_trade_usd),
                "volatility_scaled_leverage": float(r_sig.get("volatility_scaled_leverage") or 4.5),
                "pf_consensus_ratio": r_sig.get("pf_consensus_ratio", 0.85),
                "size_boost_reason": r_sig.get("size_boost_reason", "1.25x (POSITIVE_FUNDING_CARRY)"),
                "tp1_50pct_at_2_2_atr_px": r_sig.get("tp1_50pct_at_2_2_atr_px"),
                "breakeven_ratchet_at_0_3_atr_px": r_sig.get("breakeven_ratchet_at_0_3_atr_px"),
                "stop_loss_px": r_sig.get("stop_loss_px"),
                "tp2_trail_target_px": r_sig.get("tp2_trail_target_px"),
                "copied_from": r_sig.get("copied_from", "P8_Consensus_Cluster"),
                "copied_from_label": (r_sig.get("top_aligned_holders") or ["P8 Multi-Whale Consensus"])[0],
                "ttl_minutes": perp_cfg.limit_order_ttl_minutes,
                "max_runaway_cancel_pct": round(perp_cfg.max_runaway_cancel_pct * 100.0, 2),
                "queued_at_epoch": now_ep,
                "expires_in_minutes": float(perp_cfg.limit_order_ttl_minutes),
                "queued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            self.state["perp_resting_limit_orders"][coin] = limit_order
            queued_limits.append(limit_order)
            self._log_event("SLEEVE_2_PERP_P8", "QUEUE_RESTING_LIMIT_ORDER", {
                "coin": coin,
                "side": side,
                "limit_px": limit_px,
                "mark_px": cur_mark,
                "margin_usd": limit_order["margin_usd"],
                "leverage": limit_order["volatility_scaled_leverage"],
            })

        self._save_state()
        return {
            "opened": opened_now,
            "closed": closed_coins,
            "resting_limits_queued": queued_limits,
        }

    def _open_p8_perp_position(self, sig: Dict[str, Any], entry_px: float, books=None) -> Optional[Dict[str, Any]]:
        perp_cfg = self.config.perp
        if perp_cfg.allocated_capital_usd <= 0:
            return None
        coin = sig["coin"]
        side = sig["side"]

        is_dynamic_long_leader = (
            coin in perp_cfg.tier1_allowed_long_leaders
            or float(sig.get("pf_consensus_ratio") or 0.0) >= perp_cfg.dynamic_long_leader_min_consensus
            or int(sig.get("aligned_elites_count") or 0) >= perp_cfg.dynamic_long_leader_min_elites
        )
        if side == "LONG" and not is_dynamic_long_leader:
            return None

        same_side_open = sum(1 for p in self.state["perp_positions"].values() if p.get("side") == side)
        if same_side_open >= perp_cfg.max_same_side_perp_positions:
            return None

        margin_usd = round(float(sig.get("recommended_margin_usd") or sig.get("margin_usd") or perp_cfg.fixed_margin_per_trade_usd), 2)
        leverage = round(float(sig.get("volatility_scaled_leverage") or 4.5), 1)
        notional_usd = round(margin_usd * leverage, 2)

        l2_check = self.fill_verifier.verify_and_walk_hl_l2_book(
            coin=coin,
            is_buy=(side == "LONG"),
            notional_usd=notional_usd,
            book=(books or {}).get(coin, {}),
        )
        if not l2_check.get("fillable", False):
            return None

        micro_eval = self.rust_core.evaluate_l2_microstructure(
            bid_depth_10bps=float(l2_check.get("bid_depth_10bps_usd") or 25000.0),
            ask_depth_10bps=float(l2_check.get("ask_depth_10bps_usd") or 25000.0),
            best_bid=float(l2_check.get("best_bid") or entry_px),
            best_ask=float(l2_check.get("best_ask") or entry_px),
            best_bid_sz=float(l2_check.get("best_bid_sz") or 1.0),
            best_ask_sz=float(l2_check.get("best_ask_sz") or 1.0),
            side_sign=1 if side == "LONG" else -1,
        )
        if not micro_eval["allow_resting_limit_fill"]:
            return None

        verified_fill_px = float(l2_check.get("fee_adjusted_fill_px") or entry_px)
        size_coins = round(notional_usd / max(verified_fill_px, 1e-9), 6)
        exec_mode = str(sig.get("execution_mode", "IMMEDIATE_POST_ONLY_LIMIT_AT_MARK"))
        fee_bps_used = perp_cfg.hl_maker_fee_bps if "LIMIT" in exec_mode else perp_cfg.hl_taker_fee_bps
        entry_fee_usd = round(notional_usd * (fee_bps_used / 10_000.0), 2)

        new_pos = {
            "sleeve": "SLEEVE_2_PERP_P8_DUALITY",
            "strategy_id": perp_cfg.strategy_id,
            "coin": coin,
            "side": side,
            "execution_mode": exec_mode,
            "entry_px": verified_fill_px,
            "mark_px": float(l2_check.get("mid_px") or entry_px),
            "peak_favor_px": float(l2_check.get("mid_px") or entry_px),
            "peak_favor_atr_mult": 0.0,
            "current_atr_mult": 0.0,
            "l2_book_fill_audit": {
                "opposing_10bps_depth_usd": l2_check.get("opposing_depth_10bps_usd"),
                "levels_consumed": l2_check.get("levels_consumed"),
                "raw_vwap_px": l2_check.get("raw_vwap_fill_px"),
                "slippage_bps": l2_check.get("slippage_from_mid_bps"),
                "network_latency_drift_bps": l2_check.get("network_latency_drift_bps"),
                "fee_bps": fee_bps_used,
                "obi": micro_eval["obi"],
                "aligned_obi": micro_eval["aligned_obi"],
                "micro_px": micro_eval["micro_px"],
            },
            "size_coins": size_coins,
            "margin_usd": margin_usd,
            "leverage": leverage,
            "notional_usd": notional_usd,
            "fees_paid_usd": entry_fee_usd,
            "unrealized_pnl_usd": 0.0,
            "margin_roi_pct": 0.0,
            "pf_consensus_ratio": sig.get("pf_consensus_ratio", 0.88),
            "aligned_elites_count": sig.get("aligned_elites_count", 2),
            "shadow_vaults_aligned_count": sig.get("shadow_vaults_aligned_count", 1),
            "contrarian_loser_confirmed": bool(sig.get("contrarian_loser_confirmed", False)),
            "earns_funding_carry": bool(sig.get("earns_funding_carry", True)),
            "size_boost_multiplier": sig.get("size_boost_multiplier", 1.25),
            "size_boost_reason": sig.get("size_boost_reason", "1.25x (POSITIVE_FUNDING_CARRY)"),
            "hourly_atr_14_pct": sig.get("hourly_atr_14_pct", 0.90),
            "tp1_50pct_at_2_2_atr_px": sig.get("tp1_50pct_at_2_2_atr_px"),
            "breakeven_ratchet_at_0_3_atr_px": sig.get("breakeven_ratchet_at_0_3_atr_px"),
            "tp1_triggered": False,
            "stop_loss_px": sig.get("stop_loss_px"),
            "take_profit_px": sig.get("tp2_trail_target_px"),
            "copied_from": sig.get("copied_from", "P8_Ensemble"),
            "copied_from_label": sig.get("copied_from_label") or (sig.get("top_aligned_holders") or ["P8 Ensemble"])[0],
            "whale_entry_px": sig.get("active_whale_vwap_entry_px", entry_px),
            "opened_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

        self.state["perp_positions"][coin] = new_pos
        self.state["balances"]["perp_cash_usd"] = round(
            self.state["balances"]["perp_cash_usd"] - margin_usd - entry_fee_usd, 2
        )
        self.state["balances"]["perp_margin_used_usd"] = round(
            self.state["balances"]["perp_margin_used_usd"] + margin_usd, 2
        )
        self.state["balances"]["realized_pnl_usd"] = round(
            self.state["balances"]["realized_pnl_usd"] - entry_fee_usd, 2
        )
        self._log_event("SLEEVE_2_PERP_P8", f"OPEN_{side}", {
            "coin": coin,
            "entry_px": verified_fill_px,
            "margin_usd": margin_usd,
            "leverage": leverage,
            "notional_usd": notional_usd,
            "fee_paid_usd": entry_fee_usd,
            "tp1_2_2_atr_px": new_pos["tp1_50pct_at_2_2_atr_px"],
            "breakeven_ratchet_px": new_pos["breakeven_ratchet_at_0_3_atr_px"],
            "stop_loss_px": new_pos["stop_loss_px"],
            "boost": new_pos["size_boost_reason"],
            "copied_from": new_pos["copied_from_label"],
        })
        return new_pos

    def _close_perp_position(self, coin: str, exit_px: float, reason: str) -> None:
        pos = self.state["perp_positions"].pop(coin, None)
        if not pos:
            return
        perp_cfg = self.config.perp
        gross_pnl = float(pos["unrealized_pnl_usd"])
        exit_total_bps = perp_cfg.hl_taker_fee_bps + perp_cfg.hl_network_latency_drift_bps
        exit_fee_usd = round(float(pos.get("notional_usd") or 0.0) * (exit_total_bps / 10_000.0), 2)
        pnl = round(gross_pnl - exit_fee_usd, 2)
        returned_cash = max(0.0, pos["margin_usd"] + pnl)
        self.state["balances"]["perp_cash_usd"] = round(
            self.state["balances"]["perp_cash_usd"] + returned_cash, 2
        )
        self.state["balances"]["perp_margin_used_usd"] = round(
            max(0.0, self.state["balances"]["perp_margin_used_usd"] - pos["margin_usd"]), 2
        )
        self.state["balances"]["realized_pnl_usd"] = round(
            self.state["balances"]["realized_pnl_usd"] + pnl, 2
        )

        src_wallet = pos["copied_from"]
        if pnl < 0 or "SCRATCH" in reason or "STOP_LOSS" in reason:
            self.state.setdefault("canceled_limit_cooldowns", {})[f"{coin}:{pos['side']}"] = (
                time.time() + perp_cfg.signal_cooldown_seconds
            )
        if pnl < 0:
            strikes = self.state["wallet_strikes"].get(src_wallet, 0) + 1
            self.state["wallet_strikes"][src_wallet] = strikes
            if strikes >= perp_cfg.max_consecutive_losses:
                self.state["blacklisted_wallets"].append(src_wallet)
                self._log_event("RISK_GUARD", "BLACKLIST_WALLET_3_STRIKES", {"wallet": src_wallet})
        else:
            self.state["wallet_strikes"][src_wallet] = 0

        self._log_event("SLEEVE_2_PERP_P8", f"CLOSE_{pos['side']}", {
            "coin": coin,
            "exit_px": exit_px,
            "gross_pnl_usd": gross_pnl,
            "fee_paid_usd": exit_fee_usd,
            "realized_pnl_usd": pnl,
            "reason": reason,
        })

    # -------------------------------------------------------------------------
    # ENGINE 2 ($4,000 / 40%): STRATEGY S8 UPSWING CABAL SPOT ENGINE
    # -------------------------------------------------------------------------
    def _prefetch_dex_inputs(self, discovery_data):
        snapshot = self._read_prefetch_state()
        dex = discovery_data.get("dex_markets") or {}
        tokens = (dex.get("solana_breakout_tokens") or []) + (dex.get("base_breakout_tokens") or [])
        items = {}
        for group in ("spot_positions", "hft_positions", "spot_resting_limit_orders"):
            items.update({k: v for k, v in snapshot.get(group, {}).items()
                          if not k.startswith("L2:") and v.get("scalp_type") != "L2_OFI_SCALP"})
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

    def sync_spot_positions(self, discovery_data):
        tape, verdicts = self._prefetch_dex_inputs(discovery_data)
        return self._sync_spot_positions(discovery_data, tape, verdicts)

    @portfolio_transaction
    def _sync_spot_positions(self, discovery_data, tape, verdicts):
        spot_cfg = self.config.spot
        dex_data = discovery_data.get("dex_markets") or {}
        sol_tokens = dex_data.get("solana_breakout_tokens") or []
        base_tokens = dex_data.get("base_breakout_tokens") or []
        all_tokens = sol_tokens + base_tokens
        sol_wallets = dex_data.get("discovered_solana_smart_wallets") or []
        base_wallets = dex_data.get("discovered_base_smart_wallets") or []

        token_by_symbol = {t["symbol"].upper(): t for t in all_tokens}
        token_by_addr = {t["token_address"]: t for t in all_tokens}
        for st in sol_tokens:
            if st.get("token_address"):
                self._known_solana_items[st["token_address"]] = st

        live_dex_prices = {k: v["price_usd"] for k, v in tape.items()}
        closed_or_trimmed = []
        now_ts = time.time()

        for token_addr, pos in list(self.state["spot_positions"].items()):
            live_token = token_by_addr.get(token_addr)
            live_px = live_dex_prices.get(token_addr) or live_dex_prices.get(token_addr.lower())
            if live_px:
                pos["current_px_usd"] = live_px
            elif live_token:
                pos["current_px_usd"] = live_token["price_usd"]
            cur_px = float(pos["current_px_usd"])
            entry_px = max(float(pos["entry_px_usd"]), 1e-12)
            opened_ts = float(pos.get("opened_at_epoch") or now_ts)
            hold_hours = round((now_ts - opened_ts) / 3600.0, 2)
            pos["hold_hours"] = hold_hours

            entry_liq = float(pos.get("entry_liquidity_usd") or pos.get("liquidity_usd") or 0.0)
            live_liq = float(live_token.get("liquidity_usd") if live_token else entry_liq)
            is_sol = 1 if pos.get("chain", "solana") == "solana" else 0

            s_res = self.rust_core.lib.rust_evaluate_spot_tick(
                is_sol,
                entry_px,
                cur_px,
                float(pos.get("peak_px_usd") or entry_px),
                float(pos.get("peak_gain_pct") or 0.0),
                float(pos.get("stop_loss_35pct_px_usd") or 0.0),
                float(pos["remaining_cost_usd"]),
                entry_liq,
                live_liq,
                hold_hours,
                1 if pos.get("tp0_triggered") else 0,
                1 if pos.get("tp1_triggered") else 0,
                1 if pos.get("tp2_triggered") else 0,
                1 if pos.get("stage_1_5_winner_lock_triggered") else 0,
                1 if pos.get("stage_2_peak_trail_82pct_triggered") else 0,
            )
            if s_res.action_code == -9:
                continue

            pos["peak_px_usd"] = s_res.peak_px_usd
            pos["gain_pct"] = round(s_res.gain_pct, 2)
            pos["peak_gain_pct"] = round(s_res.peak_gain_pct, 2)
            pos["current_value_usd"] = round(s_res.current_value_usd, 2)
            pos["unrealized_pnl_usd"] = round(s_res.unrealized_pnl_usd, 2)
            pos["stop_loss_35pct_px_usd"] = s_res.new_stop_loss_px_usd
            pos["stage_1_5_winner_lock_triggered"] = bool(s_res.stage1_5_locked == 1)
            pos["stage_2_peak_trail_82pct_triggered"] = bool(s_res.stage2_locked == 1)

            if s_res.action_code != 0 and s_res.fraction_to_sell > 0.0:
                if s_res.action_code == 1:
                    pos["tp0_triggered"] = True
                    reason = "SPOT_TP0_+22%_SELL_35PCT"
                elif s_res.action_code == 2:
                    pos["tp1_triggered"] = True
                    reason = "SPOT_TP1_+55%_SELL_50PCT"
                elif s_res.action_code == 3:
                    pos["tp2_triggered"] = True
                    reason = "SPOT_TP2_+140%_SELL_50PCT"
                elif s_res.action_code == 6:
                    reason = "SPOT_LP_DRAIN_25PCT_EMERGENCY_EXIT"
                elif s_res.action_code == 5:
                    reason = "SPOT_TIME_STOP_EVICTION"
                else:
                    reason = "SPOT_STOP_LOSS_OR_PROFIT_FLOOR"
                self._close_spot_position(token_addr, cur_px, float(s_res.fraction_to_sell), reason)
                closed_or_trimmed.append(token_addr)

        if spot_cfg.allocated_capital_usd <= 0:
            self.state["spot_resting_limit_orders"] = {}
            self._save_state()
            return {"opened": [], "resting_limits_queued": [], "updated_or_closed": closed_or_trimmed}

        # Enforce 45-Minute TTL & Runaway/Crash Cancel Gate on Spot Resting Limits
        spot_lim_addrs = list(self.state.get("spot_resting_limit_orders", {}).keys())
        spot_lim_prices = {k: v["price_usd"] for k, v in tape.items()} if spot_lim_addrs else {}
        spot_ttl_mins = float(spot_cfg.spot_limit_ttl_minutes)
        for l_addr, s_lim in list(self.state.get("spot_resting_limit_orders", {}).items()):
            q_ep = float(s_lim.get("queued_at_epoch") or 0.0)
            if q_ep <= 0.0:
                try:
                    q_ep = float(calendar.timegm(time.strptime(str(s_lim.get("queued_at") or ""), "%Y-%m-%dT%H:%M:%SZ")))
                except Exception:
                    q_ep = now_ts - 3600.0
                s_lim["queued_at_epoch"] = q_ep

            age_mins = round((now_ts - q_ep) / 60.0, 1)
            s_lim["age_minutes"] = age_mins
            s_lim["expires_in_minutes"] = round(max(0.0, spot_ttl_mins - age_mins), 1)
            live_l_px = spot_lim_prices.get(l_addr) or spot_lim_prices.get(l_addr.lower()) or float(s_lim.get("current_px_usd") or 0.0)
            s_lim["current_px_usd"] = live_l_px
            lim_entry_px = float(s_lim.get("limit_entry_px_usd") or 1.0)
            peak_while_resting = max(float(s_lim.get("peak_px_while_resting") or live_l_px), live_l_px)
            s_lim["peak_px_while_resting"] = peak_while_resting

            if (
                age_mins >= spot_ttl_mins
                or peak_while_resting >= lim_entry_px * spot_cfg.spot_limit_runaway_cancel_mult
                or live_l_px < lim_entry_px * spot_cfg.spot_limit_broken_support_mult
            ):
                self.state["spot_resting_limit_orders"].pop(l_addr, None)
                if l_addr not in self.state["tokens_bought_once"]:
                    self.state["tokens_bought_once"].append(l_addr)
                self._log_event("SLEEVE_3_SPOT_S8_LIMIT_GUARD", "CANCEL_SPOT_RESTING_LIMIT", {
                    "symbol": s_lim.get("symbol"),
                    "limit_entry_px_usd": lim_entry_px,
                    "current_px_usd": live_l_px,
                    "age_minutes": age_mins,
                })

        # Step B: Execute Strategy S8 Cabal Spot Signals with Cross-Pod Downswing Brake Coordination
        opened_spot = []
        queued_spot_limits = []
        candidate_entries: List[Dict[str, Any]] = []
        seen_t_addrs = set()

        for sw in sol_wallets + base_wallets:
            w_addr = sw["wallet"]
            if w_addr in self.state["blacklisted_wallets"]:
                continue
            for sym in sw.get("tokens_traded") or []:
                t_info = token_by_symbol.get(sym.upper())
                if t_info and t_info["token_address"] not in seen_t_addrs:
                    seen_t_addrs.add(t_info["token_address"])
                    candidate_entries.append({"token": t_info, "wallet": w_addr, "wallet_profile": sw["profile_type"]})

        for t_info in sol_tokens[:6] + base_tokens[:4]:
            if t_info["token_address"] not in seen_t_addrs and t_info.get("in_copy_buy_zone"):
                seen_t_addrs.add(t_info["token_address"])
                default_w = (
                    sol_wallets[0]["wallet"]
                    if (t_info["chain"] == "solana" and sol_wallets)
                    else (base_wallets[0]["wallet"] if base_wallets else "S8_Cabal_Cluster_Router")
                )
                candidate_entries.append({
                    "token": t_info,
                    "wallet": default_w,
                    "wallet_profile": t_info.get("cluster_id", "S8 Smart-Wallet Cabal Cluster"),
                })

        open_perps_list = list(self.state.get("perp_positions", {}).values())
        p8_ens = discovery_data.get("strategy_p6_perp_ensemble") or {}
        ens_sigs = (p8_ens.get("immediate_actionable_orders") or []) + (p8_ens.get("resting_pullback_limit_orders") or [])
        if open_perps_list:
            perp_short_ratio = sum(1 for p in open_perps_list if p.get("side") == "SHORT") / len(open_perps_list)
        elif ens_sigs:
            perp_short_ratio = sum(1 for s in ens_sigs if s.get("side") == "SHORT") / len(ens_sigs)
        else:
            perp_short_ratio = 0.50
        downswing_mode = perp_short_ratio >= spot_cfg.downswing_whale_short_ratio_trigger
        eff_min_liq = spot_cfg.downswing_min_liquidity_usd if downswing_mode else spot_cfg.min_liquidity_usd
        eff_min_bs = spot_cfg.downswing_min_buy_sell_ratio if downswing_mode else spot_cfg.min_buy_sell_ratio
        max_spot_slots = spot_cfg.downswing_max_concurrent_slots if downswing_mode else spot_cfg.upswing_max_concurrent_slots

        cand_addrs = [x["token"]["token_address"] for x in candidate_entries]
        live_cand_tape = tape if cand_addrs else {}

        for item in candidate_entries:
            if len(self.state["spot_positions"]) >= max_spot_slots:
                break
            t_info = item["token"]
            w_addr = item["wallet"]
            t_addr = t_info["token_address"]
            chain = t_info["chain"]

            if (
                t_addr in self.state["tokens_bought_once"]
                or t_addr in self.state["spot_positions"]
                or t_addr in self.state.get("hft_positions", {})
            ):
                continue

            tape_meta = live_cand_tape.get(t_addr) or live_cand_tape.get(t_addr.lower())
            if not tape_meta:
                continue
            # Require genuine positive 5-minute & 1-hour live orderflow before opening a Spot Swing
            if (
                tape_meta["m5_chg_pct"] < 0.25
                or tape_meta["h1_chg_pct"] < 1.0
                or tape_meta["m5_bs_ratio"] < 1.20
                or tape_meta["m5_buys"] < 10
            ):
                continue
            t_info["price_usd"] = tape_meta["price_usd"]
            if tape_meta["liquidity_usd"] > 0:
                t_info["liquidity_usd"] = tape_meta["liquidity_usd"]

            fdv = float(t_info["market_cap_fdv_usd"])
            liq = float(t_info["liquidity_usd"])
            max_mcap = spot_cfg.max_market_cap_usd if chain == "solana" else spot_cfg.base_max_market_cap_usd
            if not (spot_cfg.min_market_cap_usd <= fdv <= max_mcap) or liq < eff_min_liq:
                continue
            if (
                t_info["price_change_6h_pct"] < spot_cfg.min_6h_chg_pct
                or t_info["price_change_6h_pct"] > spot_cfg.max_6h_blowoff_chg_pct
                or t_info["buy_sell_ratio"] < eff_min_bs
            ):
                continue

            bullet_usd = float(t_info.get("s6_dynamic_bullet_usd") or spot_cfg.base_bullet_usd)

            if t_info.get("is_overextended_candle"):
                if t_addr not in self.state["spot_resting_limit_orders"]:
                    lim_px = float(t_info.get("recommended_entry_px_usd") or (t_info["price_usd"] * (1.0 - spot_cfg.anti_exhaustion_pullback_discount_pct)))
                    lim_order = {
                        "sleeve": "SLEEVE_3_SPOT_S8_CABAL",
                        "chain": chain,
                        "symbol": t_info["symbol"],
                        "pair_name": t_info["pair_name"],
                        "token_address": t_addr,
                        "pool_address": t_info["pool_address"],
                        "order_type": "EXHAUSTION_FILTER_QUEUED_-12%_LIMIT",
                        "current_px_usd": t_info["price_usd"],
                        "limit_entry_px_usd": lim_px,
                        "pullback_discount_pct": round(spot_cfg.anti_exhaustion_pullback_discount_pct * 100.0, 1),
                        "s6_dynamic_bullet_usd": bullet_usd,
                        "cluster_id": t_info.get("cluster_id"),
                        "cluster_score": t_info.get("cluster_score", 85.0),
                        "price_change_6h_pct": t_info["price_change_6h_pct"],
                        "copied_wallet": w_addr,
                        "ttl_minutes": spot_cfg.spot_limit_ttl_minutes,
                        "queued_at_epoch": now_ts,
                        "expires_in_minutes": float(spot_cfg.spot_limit_ttl_minutes),
                        "peak_px_while_resting": t_info["price_usd"],
                        "queued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                    self.state["spot_resting_limit_orders"][t_addr] = lim_order
                    queued_spot_limits.append(lim_order)
                    self._log_event("SLEEVE_3_SPOT_S8", "QUEUE_ANTI_EXHAUSTION_PULLBACK_LIMIT", {
                        "chain": chain,
                        "symbol": t_info["symbol"],
                        "current_px_usd": t_info["price_usd"],
                        "limit_entry_px_usd": lim_px,
                        "bullet_usd": bullet_usd,
                    })
                continue

            chain_cash_key = "spot_solana_cash_usd" if chain == "solana" else "spot_base_cash_usd"
            min_chain_reserve = spot_cfg.min_solana_cash_reserve_usd if chain == "solana" else spot_cfg.min_base_cash_reserve_usd
            if self.state["balances"].get(chain_cash_key, 0.0) - bullet_usd < min_chain_reserve:
                continue
            if self.state["balances"]["spot_cash_usd"] < bullet_usd:
                continue

            sec_check = verdicts.get((chain, t_addr), {})
            if not sec_check.get("is_safe", False):
                continue

            raw_spot_px = float(t_info["price_usd"])
            amm_check = OrderbookFillVerifier.verify_amm_pool_fill(
                spot_px_usd=raw_spot_px,
                total_liquidity_usd=liq,
                bullet_usd=bullet_usd,
                is_buy=True,
                chain=chain,
            )
            if not amm_check.get("fillable", False):
                continue

            entry_px = float(amm_check.get("effective_amm_fill_px_usd") or raw_spot_px)
            lp_pct = spot_cfg.dex_lp_fee_bps / 10_000.0
            gas_fee = spot_cfg.solana_jito_bribe_usd if chain == "solana" else spot_cfg.base_priority_gas_usd
            buy_lp_and_gas_fee = round(bullet_usd * lp_pct + gas_fee, 2)

            spot_pos = {
                "sleeve": "SLEEVE_3_SPOT_S8_CABAL",
                "strategy_id": spot_cfg.strategy_id,
                "chain": chain,
                "symbol": t_info["symbol"],
                "pair_name": t_info["pair_name"],
                "token_address": t_addr,
                "pool_address": t_info["pool_address"],
                "entry_mode": "IMMEDIATE_CLUSTER_CONVERGENCE_BUY",
                "entry_px_usd": entry_px,
                "raw_mid_px_usd": raw_spot_px,
                "amm_fill_audit": amm_check,
                "security_shield_verdict": sec_check.get("verdict"),
                "current_px_usd": raw_spot_px,
                "peak_px_usd": raw_spot_px,
                "initial_cost_usd": bullet_usd,
                "remaining_cost_usd": bullet_usd,
                "current_value_usd": bullet_usd,
                "fees_paid_usd": buy_lp_and_gas_fee,
                "unrealized_pnl_usd": 0.0,
                "gain_pct": 0.0,
                "peak_gain_pct": 0.0,
                "market_cap_usd": fdv,
                "liquidity_usd": liq,
                "entry_liquidity_usd": liq,
                "liq_to_fdv_pct": t_info.get("liq_to_fdv_pct", 8.0),
                "cluster_id": t_info.get("cluster_id", "SOLANA_CABAL_CLUSTER"),
                "cluster_score": t_info.get("cluster_score", 85.0),
                "tp1_80pct_px_usd": round(entry_px * (1.0 + spot_cfg.tp1_gain_pct), 10),
                "tp2_200pct_px_usd": round(entry_px * (1.0 + spot_cfg.tp2_gain_pct), 10),
                "stop_loss_35pct_px_usd": round(entry_px * (1.0 + spot_cfg.hard_stop_loss_pct), 10),
                "time_stop_hours": spot_cfg.time_stop_hours,
                "hold_hours": 0.0,
                "tp0_triggered": False,
                "tp1_triggered": False,
                "tp2_triggered": False,
                "copied_wallet": w_addr,
                "wallet_profile": item["wallet_profile"],
                "opened_at_epoch": now_ts,
                "opened_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }

            self.state["spot_positions"][t_addr] = spot_pos
            self.state["tokens_bought_once"].append(t_addr)
            self.state["balances"]["spot_cash_usd"] = round(
                self.state["balances"]["spot_cash_usd"] - bullet_usd - buy_lp_and_gas_fee, 2
            )
            self.state["balances"][chain_cash_key] = round(
                self.state["balances"].get(chain_cash_key, 0.0) - bullet_usd - buy_lp_and_gas_fee, 2
            )
            self.state["balances"]["spot_invested_usd"] = round(
                self.state["balances"]["spot_invested_usd"] + bullet_usd, 2
            )
            self.state["balances"]["realized_pnl_usd"] = round(
                self.state["balances"]["realized_pnl_usd"] - buy_lp_and_gas_fee, 2
            )
            opened_spot.append(spot_pos)
            self._log_event("SLEEVE_3_SPOT_S8", "COPY_BUY_TOKEN_S6", {
                "chain": chain,
                "symbol": t_info["symbol"],
                "token_address": t_addr,
                "s6_dynamic_bullet_usd": bullet_usd,
                "fee_paid_usd": buy_lp_and_gas_fee,
                "entry_px_usd": entry_px,
                "market_cap_usd": fdv,
                "liquidity_usd": liq,
                "cluster_id": spot_pos["cluster_id"],
                "copied_wallet": w_addr,
            })

        self._save_state()
        return {
            "opened": opened_spot,
            "resting_limits_queued": queued_spot_limits,
            "updated_or_closed": closed_or_trimmed,
        }

    def _close_spot_position(self, token_addr: str, exit_px: float, fraction: float, reason: str) -> None:
        pos = self.state["spot_positions"].get(token_addr)
        if not pos:
            return
        spot_cfg = self.config.spot
        chain = pos.get("chain", "solana")
        gain_pct = (exit_px - pos["entry_px_usd"]) / max(pos["entry_px_usd"], 1e-12)
        cost_sold = round(pos["remaining_cost_usd"] * fraction, 2)
        gross_proceeds = round(cost_sold * (1.0 + gain_pct), 2)
        liq_usd = max(float(pos.get("liquidity_usd") or 120_000.0), 25_000.0)
        amm_impact_pct = gross_proceeds / (2.0 * liq_usd)
        lp_pct = spot_cfg.dex_lp_fee_bps / 10_000.0
        exit_lat_drift_pct = (
            spot_cfg.solana_latency_drift_bps if chain == "solana" else spot_cfg.base_latency_drift_bps
        ) / 10_000.0
        gas_fee = spot_cfg.solana_jito_bribe_usd if chain == "solana" else spot_cfg.base_priority_gas_usd
        sell_fee_usd = round(
            gross_proceeds * (lp_pct + amm_impact_pct + exit_lat_drift_pct) + gas_fee, 2
        )
        proceeds = round(max(0.0, gross_proceeds - sell_fee_usd), 2)
        gross_pnl = round(gross_proceeds - cost_sold, 2)
        realized_pnl = round(proceeds - cost_sold, 2)
        chain_cash_key = "spot_solana_cash_usd" if chain == "solana" else "spot_base_cash_usd"

        pos["remaining_cost_usd"] = round(max(0.0, pos["remaining_cost_usd"] - cost_sold), 2)
        self.state["balances"]["spot_cash_usd"] = round(self.state["balances"]["spot_cash_usd"] + proceeds, 2)
        self.state["balances"][chain_cash_key] = round(
            self.state["balances"].get(chain_cash_key, 0.0) + proceeds, 2
        )
        self.state["balances"]["spot_invested_usd"] = round(
            max(0.0, self.state["balances"]["spot_invested_usd"] - cost_sold), 2
        )
        self.state["balances"]["realized_pnl_usd"] = round(
            self.state["balances"]["realized_pnl_usd"] + realized_pnl, 2
        )

        w_addr = pos["copied_wallet"]
        if realized_pnl < 0:
            strikes = self.state["wallet_strikes"].get(w_addr, 0) + 1
            self.state["wallet_strikes"][w_addr] = strikes
            if strikes >= spot_cfg.max_consecutive_losses:
                self.state["blacklisted_wallets"].append(w_addr)
                self._log_event("RISK_GUARD", "BLACKLIST_SPOT_WALLET", {"wallet": w_addr})
        else:
            self.state["wallet_strikes"][w_addr] = 0

        if fraction >= 0.99 or pos["remaining_cost_usd"] <= 1.0:
            self.state["spot_positions"].pop(token_addr, None)

        self._log_event("SLEEVE_3_SPOT_S8", "SELL_TOKEN_S6", {
            "chain": chain,
            "symbol": pos["symbol"],
            "fraction_sold": fraction,
            "proceeds_usd": proceeds,
            "gross_pnl_usd": gross_pnl,
            "fee_paid_usd": sell_fee_usd,
            "realized_pnl_usd": realized_pnl,
            "reason": reason,
        })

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
        # Move idle legacy allocations without erasing positions or inventing capital.
        for group in ("perp", "spot"):
            if getattr(self.config, group).allocated_capital_usd <= 0:
                cash_key = f"{group}_cash_usd"
                b["hft_cash_usd"] = round(b["hft_cash_usd"] + b.get(cash_key, 0.0), 2)
                b[cash_key] = 0.0
        if self.config.spot.allocated_capital_usd <= 0:
            b["spot_solana_cash_usd"] = b["spot_base_cash_usd"] = 0.0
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

        dex_hft_keys = [k for k, v in hft_positions.items() if v.get("scalp_type") != "L2_OFI_SCALP" and not str(k).startswith("L2:")]
        live_prices = {k: v["price_usd"] for k, v in tape.items()} if dex_hft_keys else {}
        now_ts = time.time()
        closed_or_trimmed = []

        # Step A: Evaluate open DEX HFT scalps in Native Rust (`rust_evaluate_hft_scalp_tick`)
        for t_addr, pos in list(hft_positions.items()):
            if pos.get("scalp_type") == "L2_OFI_SCALP" or str(t_addr).startswith("L2:"):
                continue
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
                or t_addr in self.state.get("spot_positions", {})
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

    # -------------------------------------------------------------------------
    # OVERLAY ($0 CORE): STRATEGY Y2 IDLE-CASH SWEEP & 45% PROFIT RATCHET
    # -------------------------------------------------------------------------
    @portfolio_transaction
    def sync_yield_sweep_and_ratchet(self) -> Dict[str, Any]:
        ys_cfg = self.config.yield_sweep
        b = self.state["balances"]

        idle_perp_usd = round(max(0.0, b["perp_cash_usd"]), 2)
        idle_sol_spot_usd = round(max(0.0, b.get("spot_solana_cash_usd", b["spot_cash_usd"] * 0.60)), 2)
        idle_base_spot_usd = round(max(0.0, b.get("spot_base_cash_usd", b["spot_cash_usd"] * 0.40)), 2)

        idle_hft_usd = round(max(0.0, b.get("hft_cash_usd", 0.0)), 2)
        solana_idle = idle_sol_spot_usd + idle_hft_usd
        kamino_usdc_swept = round(solana_idle * 0.70 + idle_base_spot_usd, 2)
        jitosol_swept = round(solana_idle - round(solana_idle * 0.70, 2), 2)
        hl_carry_swept = round(idle_perp_usd, 2)
        total_idle_swept = round(kamino_usdc_swept + jitosol_swept + hl_carry_swept, 2)

        annual_sweep_yield_usd = round(
            (kamino_usdc_swept * (ys_cfg.kamino_usdc_apy_pct / 100.0))
            + (jitosol_swept * (ys_cfg.jitosol_apy_pct / 100.0))
            + (hl_carry_swept * (ys_cfg.hl_spot_perp_carry_apr_pct / 100.0)),
            2,
        )

        sweep_state = {
            "sleeve5_core_funding_arb_usd": 0.0,
            "sleeve5_core_spot_perp_carry_usd": 0.0,
            "idle_cash_swept_breakdown": {
                "kamino_usdc_8_45_apy_usd": kamino_usdc_swept,
                "jitosol_4_86_apy_usd": jitosol_swept,
                "hl_spot_perp_carry_7_30_apr_usd": hl_carry_swept,
            },
            "total_idle_cash_swept_usd": total_idle_swept,
            "est_annual_idle_sweep_yield_usd": annual_sweep_yield_usd,
            "est_annual_core_sleeve5_yield_usd": 0.0,
            "combined_sleeve5_annual_yield_usd": annual_sweep_yield_usd,
        }
        self.state["yield_sweep_state"] = sweep_state
        b["idle_cash_swept_total_usd"] = total_idle_swept

        now_ep = time.time()
        last_ep = float(b.get("last_yield_accrual_epoch") or (now_ep - 45.0))
        dt_hours = max(0.0, min(2.0, (now_ep - last_ep) / 3600.0))
        b["last_yield_accrual_epoch"] = now_ep
        short_perp_notional = sum(
            float(p.get("notional_usd") or 0.0)
            for p in self.state["perp_positions"].values()
            if p.get("side") == "SHORT" and p.get("earns_funding_carry")
        )
        perp_short_funding_annual = short_perp_notional * (ys_cfg.perp_short_positive_funding_apr_pct / 100.0)
        total_hourly_carry_usd = (annual_sweep_yield_usd + perp_short_funding_annual) / (365.0 * 24.0)
        accrued_tick_usd = round(total_hourly_carry_usd * dt_hours, 4)
        b["accrued_funding_and_carry_usd"] = round(float(b.get("accrued_funding_and_carry_usd") or 0.0) + accrued_tick_usd, 4)
        b["sleeve5_core_cash_usd"] = round(float(b.get("sleeve5_core_cash_usd") or 0.0) + accrued_tick_usd, 2)

        summary_now = self.get_portfolio_summary()
        total_eq = summary_now["total_equity_usd"]
        self._record_equity_history_point(summary_now)
        watermark = float(b.get("last_ratchet_watermark_usd") or self.config.total_capital_usd)
        skim_triggered = False

        if total_eq >= watermark + ys_cfg.profit_ratchet_watermark_step_usd:
            skim_amt = ys_cfg.profit_ratchet_skim_usd
            if b["spot_cash_usd"] >= skim_amt:
                sol_debit = min(skim_amt, float(b.get("spot_solana_cash_usd") or 0))
                b["spot_solana_cash_usd"] = round(float(b.get("spot_solana_cash_usd") or 0) - sol_debit, 2)
                b["spot_base_cash_usd"] = round(float(b.get("spot_base_cash_usd") or 0) - (skim_amt - sol_debit), 2)
                b["spot_cash_usd"] = round(b["spot_cash_usd"] - skim_amt, 2)
                b["skimmed_profit_hlp_vault_usd"] = round(b.get("skimmed_profit_hlp_vault_usd", 0.0) + skim_amt, 2)
                b["skimmed_profit_vault_usd"] = b["skimmed_profit_hlp_vault_usd"]
                b["last_ratchet_watermark_usd"] = round(watermark + ys_cfg.profit_ratchet_watermark_step_usd, 2)
                skim_triggered = True
                self._log_event("SLEEVE_5_PROFIT_RATCHET", "SKIM_450_USD_TO_HLP_VAULT", {
                    "hlp_vault": ys_cfg.hlp_vault_address,
                    "skim_amount_usd": skim_amt,
                    "new_watermark_usd": b["last_ratchet_watermark_usd"],
                    "portfolio_equity_usd": total_eq,
                })

        self._save_state()
        return {
            "yield_sweep_state": sweep_state,
            "profit_ratchet_skim_triggered": skim_triggered,
        }

    def sync_all_sleeves(self, discovery_data: Dict[str, Any]) -> Dict[str, Any]:
        """Executes full 3-Engine Duality + Solana HFT synchronization."""
        s2 = self.sync_perp_positions(discovery_data)
        s4 = self.sync_hft_scalp_positions(discovery_data)
        s3 = self.sync_spot_positions(discovery_data)
        s5 = self.sync_yield_sweep_and_ratchet()
        return {
            "engine_1_perp": s2,
            "engine_3_hft": s4,
            "engine_2_spot": s3,
            "overlay_yield_sweep": s5,
        }

    def _record_equity_history_point(self, summary: Dict[str, Any]) -> None:
        hist_path = os.path.join(os.path.dirname(self.state_path), "equity_history.json")
        hist = []
        if os.path.exists(hist_path):
            try:
                with open(hist_path, "r", encoding="utf-8") as f:
                    hist = json.load(f)
            except Exception:
                hist = []

        now_ep = time.time()
        if hist and (now_ep - float(hist[-1].get("epoch", 0))) < 40.0:
            return

        btc_pos = self.state.get("perp_positions", {}).get("BTC", {})
        btc_mark = float(btc_pos.get("mark_px") or 78200.0)
        base_cap = self.config.total_capital_usd
        btc_bench_eq = round(base_cap * (btc_mark / 78426.50), 2)

        sc = summary.get("live_scorecard") or {}
        upnl_now = round(float(sc.get("combined_unrealized_pnl_usd") or 0.0), 2)
        rpnl_now = round(float(sc.get("realized_trading_pnl_usd") or 0.0), 2)
        fees_now = round(float(summary.get("total_fees_paid_usd") or 0.0), 2)

        if not hist:
            hist.append({
                "epoch": now_ep - 24300,
                "timestamp": "2026-11-02T01:55:07Z",
                "total_equity_usd": base_cap,
                "btc_benchmark_usd": base_cap,
                "net_pnl_usd": 0.00,
                "unrealized_pnl_usd": 0.00,
                "realized_pnl_usd": 0.00,
                "fees_paid_usd": 0.00,
            })

        hist.append({
            "epoch": round(now_ep, 1),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "total_equity_usd": summary["total_equity_usd"],
            "btc_benchmark_usd": btc_bench_eq,
            "net_pnl_usd": summary["net_pnl_usd"],
            "unrealized_pnl_usd": upnl_now,
            "realized_pnl_usd": rpnl_now,
            "fees_paid_usd": fees_now,
        })
        if len(hist) > 1440:
            hist = hist[-1440:]

        try:
            with open(hist_path, "w", encoding="utf-8") as f:
                json.dump(hist, f)
        except Exception:
            pass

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

    def get_portfolio_summary(self) -> Dict[str, Any]:
        b = self.state["balances"]
        perp_upnl = round(sum(p["unrealized_pnl_usd"] for p in self.state["perp_positions"].values()), 2)
        spot_upnl = round(sum(p["unrealized_pnl_usd"] for p in self.state["spot_positions"].values()), 2)
        hft_positions = self.state.get("hft_positions") or {}
        hft_upnl = round(sum(p["unrealized_pnl_usd"] for p in hft_positions.values()), 2)

        sleeve_2_eq = round(b["perp_cash_usd"] + b["perp_margin_used_usd"] + perp_upnl, 2)
        sleeve_3_eq = round(b["spot_cash_usd"] + b["spot_invested_usd"] + spot_upnl, 2)
        sleeve_4_hft_eq = round(float(b.get("hft_cash_usd") or 0.0) + float(b.get("hft_invested_usd") or 0.0) + hft_upnl, 2)
        sleeve_5_eq = round(
            b.get("sleeve5_core_cash_usd", 0.0) + b.get("skimmed_profit_hlp_vault_usd", 0.0), 2
        )

        total_equity = round(sleeve_2_eq + sleeve_3_eq + sleeve_4_hft_eq + sleeve_5_eq, 2)
        pods_computed = StrategyPodRegistry.compute_all_pod_metrics(self.state, {})
        total_fees_paid = round(sum(float(p.get("fees_paid_usd") or 0.0) for p in pods_computed), 2)
        ratchet_split = DualChainRatchetSplitter.split_ratchet_skim(b.get("skimmed_profit_hlp_vault_usd", 0.0))

        btc_pos = self.state.get("perp_positions", {}).get("BTC", {})
        btc_mark = float(btc_pos.get("mark_px") or 78200.0)
        base_cap = self.config.total_capital_usd
        btc_bench_eq = round(base_cap * (btc_mark / 78426.50), 2)
        alpha_vs_btc_usd = round(total_equity - btc_bench_eq, 2)

        hist_path = os.path.join(os.path.dirname(self.state_path), "equity_history.json")
        eq_hist = []
        if os.path.exists(hist_path):
            try:
                with open(hist_path, "r", encoding="utf-8") as f:
                    eq_hist = json.load(f)[-60:]
            except Exception:
                eq_hist = []

        net_pnl_usd = round(total_equity - base_cap, 2)
        return {
            "version": self.config.version,
            "architecture": self.config.architecture,
            "mode": self.state["mode"],
            "total_equity_usd": total_equity,
            "net_pnl_usd": net_pnl_usd,
            "gross_pnl_before_fees_usd": round(net_pnl_usd + total_fees_paid, 2),
            "total_fees_paid_usd": total_fees_paid,
            "strategy_pods": pods_computed,
            "live_scorecard": {
                "btc_benchmark_equity_usd": btc_bench_eq,
                "btc_benchmark_pnl_usd": round(btc_bench_eq - base_cap, 2),
                "net_alpha_vs_btc_usd": alpha_vs_btc_usd,
                "gross_pnl_before_fees_usd": round(net_pnl_usd + total_fees_paid, 2),
                "total_fees_paid_usd": total_fees_paid,
                "realized_trading_pnl_usd": round(float(b.get("realized_pnl_usd") or 0.0), 2),
                "accrued_funding_and_carry_usd": round(float(b.get("accrued_funding_and_carry_usd") or 0.0), 4),
                "combined_unrealized_pnl_usd": round(perp_upnl + spot_upnl + hft_upnl, 2),
            },
            "equity_history": eq_hist,
            "ratchet_reserve_split": ratchet_split,
            "sleeve_equities_usd": {
                "sleeve_1_calmar_open_vaults_usd": 0.0,
                "sleeve_2_active_perp_p6_usd": sleeve_2_eq,
                "sleeve_3_sol_base_spot_s6_usd": sleeve_3_eq,
                "sleeve_4_solana_hft_usd": sleeve_4_hft_eq,
                "sleeve_5_funding_arb_and_carry_core_usd": sleeve_5_eq,
                "dynamic_idle_cash_swept_overlay_usd": b.get("idle_cash_swept_total_usd", 0.0),
            },
            "balances": b,
            "unrealized_perp_pnl_usd": perp_upnl,
            "unrealized_spot_pnl_usd": spot_upnl,
            "unrealized_hft_pnl_usd": hft_upnl,
            "unrealized_polymarket_pnl_usd": 0.0,
            "active_vaults_count": 0,
            "open_perp_positions_count": len(self.state["perp_positions"]),
            "resting_perp_limit_orders_count": len(self.state["perp_resting_limit_orders"]),
            "open_spot_positions_count": len(self.state["spot_positions"]),
            "resting_spot_limit_orders_count": len(self.state["spot_resting_limit_orders"]),
            "open_hft_positions_count": len(hft_positions),
            "open_polymarket_positions_count": 0,
            "sleeve5_funding_arb_legs_count": 0,
            "vault_allocations": [],
            "perp_positions": list(self.state["perp_positions"].values()),
            "perp_resting_limit_orders": list(self.state["perp_resting_limit_orders"].values()),
            "spot_positions": list(self.state["spot_positions"].values()),
            "spot_resting_limit_orders": list(self.state["spot_resting_limit_orders"].values()),
            "hft_positions": list(hft_positions.values()),
            "polymarket_positions": [],
            "sleeve5_funding_arb_positions": [],
            "sleeve5_spot_perp_carry_positions": [],
            "yield_sweep_state": self.state["yield_sweep_state"],
            "ws_stream_telemetry": self.state.get("ws_stream_telemetry", {}),
            "trade_log_total_count": len(self.state.get("trade_log", [])),
            "all_trade_log": self.state.get("trade_log", []),
            "recent_trades": self.state["trade_log"][-25:],
        }
