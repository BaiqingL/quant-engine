"""Solana HFT capital and modeled idle cash overlay."""
class StrategyPodRegistry:
    POD_DEFINITIONS = [
        {'pod_id': 'HFT_ENGINE', 'short_name': 'Solana DEX HFT Engine', 'engine_tag': 'HFT',
         'market': 'Solana DEX Pools + Jito Frankfurt', 'allocated_capital_usd': 15000., 'target_weight_pct': 100.},
        {'pod_id': 'CASH_SWEEP_OVERLAY', 'short_name': 'Cash Sweep & Reserve', 'engine_tag': 'SWEEP',
         'market': 'Modeled Kamino USDC / JitoSOL', 'allocated_capital_usd': 0., 'target_weight_pct': 0.},
    ]

    @classmethod
    def compute_all_pod_metrics(cls, state, summary):
        result = []
        b = state.get('balances', {})
        for definition in cls.POD_DEFINITIONS:
            hft = definition['pod_id'] == 'HFT_ENGINE'
            trades = [t for t in state.get('trade_log', []) if t.get('engine') == definition['pod_id']]
            fees = sum(float(t.get('fee_paid_usd', 0)) for t in trades)
            positions = list(state.get('hft_positions', {}).values()) if hft else []
            upnl = sum(float(p.get('unrealized_pnl_usd', 0)) for p in positions)
            realized = b.get('realized_pnl_usd', 0) if hft else b.get('accrued_funding_and_carry_usd', 0)
            equity = (b.get('hft_cash_usd', 0) + b.get('hft_invested_usd', 0) + upnl if hft else
                      b.get('sweep_cash_usd', 0) + b.get('skimmed_profit_vault_usd', 0))
            wins = sum(t.get('realized_pnl_usd', 0) > 0 for t in trades)
            losses = sum(t.get('realized_pnl_usd', 0) < 0 for t in trades)
            result.append({**definition, 'status': 'ACTIVE' if hft else 'MODELED_ONLY',
                'fees_paid_usd': round(fees, 2), 'realized_pnl_usd': realized, 'unrealized_pnl_usd': round(upnl, 2),
                'net_pnl_usd': round(realized + upnl, 2), 'gross_pnl_usd': round(realized + upnl + fees, 2),
                'current_equity_usd': round(equity, 2), 'open_positions_count': len(positions),
                'trades_executed': len(trades), 'winning_positions': wins, 'losing_positions': losses,
                'win_rate_pct': round(100 * wins / (wins + losses), 1) if wins + losses else 0,
                'roi_pct': round(100 * (realized + upnl) / definition['allocated_capital_usd'], 2) if hft else 0})
        return result
