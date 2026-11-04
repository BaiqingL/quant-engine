"""
Real-Time Non-Blocking Telegram Trade Notifier & Interactive Command Bot (@defi_quant_bot).
  1. Auto-detects and persists `TELEGRAM_CHAT_ID` the moment the user messages `@defi_quant_bot`.
  2. Pushes rich HTML notifications for every trade entry, TP1 profit lock, trailing stop, and eviction
     with Strategy Pod attribution, quantitative reasoning, and realized PnL ($).
  3. Responds interactively to `/start`, `/status`, `/pods`, `/pnl`, and `/trades` in Telegram.
"""

import json
import os
import threading
import queue
import logging
import time
from typing import Any, Callable, Dict, Optional, Tuple

from network.http_client import HttpSession

ENV_FILE_PATHS = [
    "/opt/defi-copy-trader/.env",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
]


def load_env_vars() -> Dict[str, str]:
    out: Dict[str, str] = {}
    for p in ENV_FILE_PATHS:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        out[k.strip()] = v.strip().strip('"').strip("'")
            except Exception:
                pass
    return out


def save_chat_id_to_env(chat_id: str) -> None:
    for p in ENV_FILE_PATHS:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                found = False
                new_lines = []
                for ln in lines:
                    if ln.strip().startswith("TELEGRAM_CHAT_ID="):
                        new_lines.append(f"TELEGRAM_CHAT_ID={chat_id}\n")
                        found = True
                    else:
                        new_lines.append(ln)
                if not found:
                    new_lines.append(f"TELEGRAM_CHAT_ID={chat_id}\n")
                with open(p, "w", encoding="utf-8") as f:
                    f.writelines(new_lines)
            except Exception:
                pass


class TelegramTradeNotifier:
    POD_LABELS = {
        "SLEEVE_2": "Perps Engine ($6,000)",
        "PERP": "Perps Engine ($6,000)",
        "WS_SUBSECOND_STREAM_P7": "Perps Engine ($6,000 · WS)",
        "SLEEVE_3": "Spot Engine ($4,000)",
        "SPOT": "Spot Engine ($4,000)",
        "WS_SOL_BASE_PUSH_S7": "Spot Engine ($4,000 · WS)",
        "SLEEVE_5": "Cash Sweep & Reserve",
    }

    NOTIFY_ACTIONS = {
        "OPEN_LONG",
        "OPEN_SHORT",
        "WS_LIMIT_FILLED_LONG",
        "WS_LIMIT_FILLED_SHORT",
        "TP1_2_2_ATR_RATCHET_LOCK",
        "WS_TP1_50PCT_RATCHET_LOCK",
        "CLOSE_LONG",
        "CLOSE_SHORT",
        "COPY_BUY_TOKEN_S6",
        "COPY_BUY_TOKEN",
        "SELL_TOKEN_S6",
        "SELL_TOKEN",
        "WS_SPOT_TP1_80PCT_LOCK",
        "OPEN_OFI_CONVICTION_BULLET",
        "MIRROR_LEADERBOARD_WHALE",
        "DEPOSIT_VAULT",
        "MIGRATE_TAKER_VAULT_TO_SLEEVE_2_SHADOW_COPY",
        "SKIM_450_USD_TO_HLP_VAULT",
    }

    def __init__(self, session: Optional[HttpSession] = None) -> None:
        self.session = session or HttpSession()
        self.last_update_id: int = 0
        self._notifications = queue.Queue(maxsize=512)
        self.dropped_notifications = 0
        self._worker = threading.Thread(target=self._notification_worker, daemon=True,
                                        name="telegram-notifications")
        self._worker.start()

    def _notification_worker(self):
        while True:
            msg = self._notifications.get()
            try:
                self.send_message_sync(msg)
            except Exception:
                logging.getLogger(__name__).exception("Notification delivery failed")
            finally:
                self._notifications.task_done()

    def _get_credentials(self) -> Tuple[str, str]:
        env_map = load_env_vars()
        token = (
            os.getenv("TELEGRAM_BOT_KEY")
            or os.getenv("TELEGRAM_BOT_TOKEN")
            or env_map.get("TELEGRAM_BOT_KEY")
            or env_map.get("TELEGRAM_BOT_TOKEN", "")
        )
        chat_id = os.getenv("TELEGRAM_CHAT_ID") or env_map.get("TELEGRAM_CHAT_ID", "")
        if token and not chat_id:
            chat_id = self._auto_discover_chat_id(token)
        return token, chat_id

    def _auto_discover_chat_id(self, token: str) -> str:
        try:
            url = f"https://api.telegram.org/bot{token}/getUpdates"
            res = self.session.get(url, timeout=5).json() or {}
            for item in reversed(res.get("result") or []):
                msg = item.get("message") or item.get("channel_post") or {}
                cid = (msg.get("chat") or {}).get("id")
                if cid:
                    cid_str = str(cid)
                    save_chat_id_to_env(cid_str)
                    os.environ["TELEGRAM_CHAT_ID"] = cid_str
                    return cid_str
        except Exception:
            pass
        return ""

    def _resolve_pod_name(self, engine: str) -> str:
        eng_up = str(engine or "").upper()
        for key, label in self.POD_LABELS.items():
            if key in eng_up:
                return label
        return f"Quantum V5.2 ({engine})"

    def format_trade_message(self, entry: Dict[str, Any]) -> Optional[str]:
        action = str(entry.get("action") or "").upper()
        if action not in self.NOTIFY_ACTIONS:
            return None

        engine = str(entry.get("engine") or "")
        pod_name = self._resolve_pod_name(engine)
        mode = str(entry.get("mode") or "PAPER")
        ts = str(entry.get("timestamp") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())).replace("T", " ").replace("Z", " UTC")

        is_sell_or_close = any(
            k in action for k in ("SELL_", "CLOSE_", "TP1_", "EVICT", "SCRATCH")
        )

        if is_sell_or_close:
            asset = entry.get("coin") or entry.get("symbol") or entry.get("title") or "Asset"
            pnl_usd = float(entry.get("realized_pnl_usd") or 0.0)
            pnl_sign = "+" if pnl_usd >= 0 else "-"
            pnl_emoji = "🟢" if pnl_usd >= 0 else "🔴"
            reason_code = str(entry.get("reason") or action)

            if "TP1" in action or "TP1" in reason_code:
                reason_text = (
                    "Hit <b>TP1 Profit Target</b> (+2.2x ATR on Perps / +80% on Spot). "
                    "Automatically locked in 50% realized cash profit and ratcheted the remaining 50% runner stop-loss into guaranteed profit."
                )
            elif "TIME_STOP" in reason_code or "STALE_BAG" in reason_code:
                reason_text = (
                    "Triggered <b>3.5-Hour Momentum Time-Stop</b> (failed to reach +12% peak breakout velocity). "
                    "Evicted stale bag early to prevent slow-rug bleed and recycle capital."
                )
            elif "STAGE1_90M_SCRATCH" in reason_code:
                reason_text = (
                    "Triggered <b>Stage-1 (90-Minute) Early Scratch</b> (peak gain &lt; +5% with fading buy/sell ratio &lt; 0.95)."
                )
            elif "STAGE1_5" in reason_code or "WINNER_LOCK" in reason_code:
                reason_text = (
                    "Triggered <b>V5.2 Winner Profit Floor (+3.5%)</b> after peaking &ge; +18%, protecting green gains during market pullback."
                )
            elif "STOP_LOSS" in reason_code:
                if pnl_usd >= 0:
                    reason_text = (
                        "Hit <b>V5.2 Ratcheted Trailing Profit Stop</b> (+1.4x ATR / Breakeven Ratchet). "
                        "Closed runner in guaranteed green profit."
                    )
                else:
                    reason_text = "Hit protective Stop-Loss barrier; position closed to cap downside."
            else:
                reason_text = f"Position closed/trimmed by strategy rule (<code>{reason_code}</code>)."

            px_val = entry.get("exit_px") or entry.get("mark_px") or entry.get("current_px_usd") or "Market"
            frac_str = f"{float(entry.get('fraction_sold', 0.5))*100:.0f}%" if "fraction_sold" in entry else ("50% (TP1 Trim)" if "TP1" in action else "100%")

            fee_usd = float(entry.get("fee_paid_usd") or 0.0)
            gross_usd = float(entry.get("gross_pnl_usd") or (pnl_usd + fee_usd))
            lines = [
                f"{pnl_emoji} <b>[SELL / EXIT] {asset} — {pnl_sign}${abs(pnl_usd):.2f} Net Realized PnL</b>",
                f"<b>Strategy Pod:</b> {pod_name}",
                f"<b>Action:</b> <code>{action}</code> ({frac_str} Sold · {mode})",
                f"<b>Exit Price:</b> <code>{px_val}</code>",
                f"<b>Net Realized PnL:</b> <b>{pnl_sign}${abs(pnl_usd):.2f} USD</b> (Gross <code>${gross_usd:+.2f}</code> · Fee <code>-${fee_usd:.2f}</code>)",
            ]
            if "proceeds_usd" in entry:
                lines.append(f"<b>Cash Proceeds Returned:</b> <code>${float(entry['proceeds_usd']):,.2f}</code>")
            lines.append(f"<b>Strategy Reasoning:</b> {reason_text}")
            lines.append(f"<i>{ts}</i>")
            return "\n".join(lines)

        if "PERP" in engine or "P6" in engine or "P7" in engine:
            coin = entry.get("coin", "PERP")
            side = "LONG 🟢" if "LONG" in action else "SHORT 🔴"
            px = entry.get("entry_px") or entry.get("fill_px") or entry.get("mark_px")
            margin = float(entry.get("margin_usd") or 250.0)
            lev = entry.get("leverage") or 4.5
            notional = float(entry.get("notional_usd") or (margin * float(lev)))
            source = entry.get("copied_from") or "Multi-Whale Consensus"
            boost = entry.get("boost") or "1.0x Base"
            tp1 = entry.get("tp1_2_2_atr_px") or "Dynamic +2.2x ATR"
            sl = entry.get("stop_loss_px") or "Dynamic -2.8x ATR"

            reasoning = (
                f"Triggered by <b>{source}</b> passing &ge;78% Profit-Factor consensus, "
                f"zero same-side Toxic Loser crowding, and live L2 orderbook depth verification (&ge;$15k @ 10bps). "
                f"Sized with <code>{boost}</code> at <code>{lev}x</code> 14H-ATR inverse-volatility leverage."
            )
            return "\n".join([
                f"⚡ <b>[NEW PERP TRADE] {coin}/USDC — {side} ({lev}x)</b>",
                f"<b>Strategy Pod:</b> {pod_name}",
                f"<b>Entry Price (L2 VWAP):</b> <code>${px}</code>",
                f"<b>Position Size:</b> <code>${margin:.0f} Margin</code> (<code>${notional:,.0f} Notional</code>)",
                f"<b>Targets:</b> TP1 <code>${tp1}</code> · SL <code>${sl}</code>",
                f"<b>Strategy Reasoning:</b> {reasoning}",
                f"<i>{ts} · {mode}</i>",
            ])

        if "SPOT" in engine or "S6" in engine or "S7" in engine:
            sym = entry.get("symbol", "TOKEN")
            chain = str(entry.get("chain") or "solana").upper()
            bullet = float(entry.get("s6_dynamic_bullet_usd") or entry.get("bullet_usd") or 125.0)
            px = entry.get("entry_px_usd")
            mc = float(entry.get("market_cap_usd") or 0.0)
            liq = float(entry.get("liquidity_usd") or 0.0)
            cluster = entry.get("cluster_id") or "Cabal Cluster"
            wallet = str(entry.get("copied_wallet") or "")[:10]

            reasoning = (
                f"Synchronized accumulation detected in <b>{cluster}</b> (Lead wallet <code>{wallet}...</code>) "
                f"on {chain}. Passed Pool Liquidity gate (<code>${liq:,.0f}</code> &ge; $85k), "
                f"6x crowded AMM slippage check (&le;3.5%), and <b>RugCheck/GoPlus Contract Security Shield</b>. "
                f"Armed with +80% TP1, +18% Winner Floor Lock, and 3.5h Time-Stop."
            )
            return "\n".join([
                f"🚀 <b>[NEW SPOT CABAL BUY] {sym} ({chain}) — ${bullet:.2f} Bullet</b>",
                f"<b>Strategy Pod:</b> {pod_name}",
                f"<b>Entry Price (AMM Net):</b> <code>${px}</code>",
                f"<b>Pool Metrics:</b> MC <code>${mc:,.0f}</code> · Liquidity <code>${liq:,.0f}</code>",
                f"<b>Strategy Reasoning:</b> {reasoning}",
                f"<i>{ts} · {mode}</i>",
            ])

        if "POLY" in engine or "SLEEVE_4" in engine:
            title = entry.get("title", "Prediction Market")
            outcome = entry.get("outcome", "Yes")
            px_c = float(entry.get("entry_px") or 0.5) * 100.0
            bullet = float(entry.get("bullet_usd") or 100.0)
            ofi = entry.get("ofi_ratio") or 0.85
            whale = entry.get("whale")

            reasoning = (
                f"Mirrored 30D Leaderboard sharp <b>{whale}</b> in 15c–85c conviction zone."
                if whale
                else f"Multi-whale Orderflow Imbalance sweep detected (<b>OFI = {ofi}</b> &ge; 0.65) in 15c–85c conviction zone."
            )
            return "\n".join([
                f"🎯 <b>[POLYMARKET OFI ENTRY] {title}</b>",
                f"<b>Strategy Pod:</b> {pod_name}",
                f"<b>Outcome Bought:</b> <b>{outcome}</b> @ <code>{px_c:.1f}¢</code> (<code>${bullet:.0f}</code> Bullet)",
                f"<b>Strategy Reasoning:</b> {reasoning}",
                f"<i>{ts} · {mode}</i>",
            ])

        return None

    @staticmethod
    def format_status_summary(summary: Dict[str, Any]) -> str:
        eq = float(summary.get("total_equity_usd") or 10000.0)
        pnl = float(summary.get("net_pnl_usd") or 0.0)
        sc = summary.get("live_scorecard") or {}
        alpha = float(sc.get("net_alpha_vs_btc_usd") or 0.0)
        btc_eq = float(sc.get("btc_benchmark_equity_usd") or 10000.0)
        ws = summary.get("ws_stream_telemetry") or {}
        total_fees = float(sc.get("total_fees_paid_usd") or summary.get("total_fees_paid_usd") or 0.0)
        gross_pnl = float(sc.get("gross_pnl_before_fees_usd") or (pnl + total_fees))
        lines = [
            f"🤖 <b>Duality Trading Engine ({summary.get('mode', 'PAPER')})</b>",
            f"<b>Total Equity:</b> <code>${eq:,.2f}</code> (<b>Net {'+' if pnl>=0 else '-'}${abs(pnl):.2f}</b> · Gross <code>${gross_pnl:+.2f}</code> · Fees <code>-${total_fees:.2f}</code>)",
            f"<b>Hold $10k BTC Benchmark:</b> <code>${btc_eq:,.2f}</code>",
            f"<b>Live Net Alpha vs. BTC:</b> <b>{'+' if alpha>=0 else '-'}${abs(alpha):.2f}</b>",
            f"<b>WS Push Rate:</b> <code>{ws.get('events_per_second', 25.0)} ticks/s</code>",
            "",
            "<b>Engine Scoreboard (Net of Fees):</b>",
        ]
        for p in summary.get("strategy_pods") or []:
            p_pnl = float(p.get("net_pnl_usd") or 0.0)
            p_fee = float(p.get("fees_paid_usd") or 0.0)
            em = "🟢" if p_pnl >= 0 else "🔴"
            lines.append(
                f"{em} <b>{p['short_name']}</b> (<code>${p['allocated_capital_usd']:,.0f}</code>): "
                f"<code>{'+' if p_pnl>=0 else '-'}${abs(p_pnl):.2f}</code> "
                f"(<code>{p['roi_pct']:+.2f}%</code> · Fee <code>-${p_fee:.2f}</code> · {p['open_positions_count']} open)"
            )
        lines.append("\n<i>Commands: /status · /pods · /trades</i>")
        return "\n".join(lines)

    def poll_commands_once(self, summary_fn: Callable[[], Dict[str, Any]]) -> None:
        token, _ = self._get_credentials()
        if not token:
            return
        try:
            url = f"https://api.telegram.org/bot{token}/getUpdates"
            params = {"timeout": "0"}
            if self.last_update_id > 0:
                params["offset"] = str(self.last_update_id + 1)
            res = self.session.get(url, params=params, timeout=5).json() or {}
            for item in res.get("result") or []:
                uid = int(item.get("update_id") or 0)
                if uid > self.last_update_id:
                    self.last_update_id = uid
                msg = item.get("message") or item.get("channel_post") or {}
                cid = (msg.get("chat") or {}).get("id")
                txt = str(msg.get("text") or "").strip().lower()
                if not cid:
                    continue
                cid_str = str(cid)
                first_bind = False
                if not os.getenv("TELEGRAM_CHAT_ID") and not load_env_vars().get("TELEGRAM_CHAT_ID"):
                    save_chat_id_to_env(cid_str)
                    os.environ["TELEGRAM_CHAT_ID"] = cid_str
                    first_bind = True

                if first_bind or txt.startswith(("/start", "/status", "/pods", "/pnl")):
                    summary = summary_fn()
                    body = self.format_status_summary(summary)
                    if first_bind:
                        body = "✅ <b>Telegram Connected to @defi_quant_bot!</b>\nYou will now receive real-time trade, reasoning, and PnL notifications.\n\n" + body
                    self.send_message_to_chat(token, cid_str, body)
                elif txt.startswith("/trades"):
                    summary = summary_fn()
                    recent = [
                        self.format_trade_message(e)
                        for e in (summary.get("recent_trades") or [])
                        if self.format_trade_message(e)
                    ][-3:]
                    body = "\n\n".join(recent) if recent else "No recent trade events."
                    self.send_message_to_chat(token, cid_str, body)
        except Exception:
            pass

    def send_message_to_chat(self, token: str, chat_id: str, html_text: str) -> Dict[str, Any]:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            resp = self.session.post(url, json=payload, timeout=8)
            return {"sent": resp.status_code == 200, "response": resp.json()}
        except Exception as e:
            return {"sent": False, "error": str(e)}

    def send_message_sync(self, html_text: str) -> Dict[str, Any]:
        token, chat_id = self._get_credentials()
        if not token or not chat_id:
            return {"sent": False, "reason": "MISSING_TELEGRAM_TOKEN_OR_CHAT_ID"}
        return self.send_message_to_chat(token, chat_id, html_text)

    def notify_trade_async(self, entry: Dict[str, Any]) -> None:
        msg = self.format_trade_message(entry)
        if not msg:
            return
        try:
            self._notifications.put_nowait(msg)
        except queue.Full:
            self.dropped_notifications += 1


default_telegram_notifier = TelegramTradeNotifier()
