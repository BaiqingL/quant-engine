"""Canonical Solana portfolio schema and cash-only migration of older snapshots."""
STATE_FIELDS = {
    'version', 'architecture', 'mode', 'created_at', 'updated_at', 'balances',
    'hft_positions', 'yield_sweep_state', 'tokens_bought_once', 'trade_log',
    'hft_token_cooldowns', 'hft_token_strikes', 'cross_chain_sensor', 'ws_stream_telemetry',
}
BALANCE_FIELDS = {
    'hft_cash_usd', 'hft_invested_usd', 'sweep_cash_usd', 'realized_pnl_usd',
    'accrued_yield_usd', 'profit_reserve_usd', 'last_ratchet_watermark_usd',
    'last_yield_accrual_epoch',
}


def normalize_portfolio(state):
    """Normalize in place; never erase retired positions, orders or invested capital."""
    retired = ('perp_positions', 'spot_positions', 'polymarket_positions',
               'vault_allocations', 'perp_resting_limit_orders', 'spot_resting_limit_orders',
               'sleeve5_funding_arb_positions', 'sleeve5_spot_perp_carry_positions')
    if any(state.get(key) for key in retired) or any(
        p.get('chain', 'solana') != 'solana' or str(k).startswith('L2:')
        for k, p in state.get('hft_positions', {}).items()
    ):
        raise ValueError('Portfolio contains retired strategy exposure; reconcile it before running Solana HFT')
    b = state.setdefault('balances', {})
    if any(float(b.get(k, 0)) != 0 for k in (
        'perp_margin_used_usd', 'spot_invested_usd', 'polymarket_invested_usd',
        'vault_allocated_usd', 'sleeve5_core_allocated_usd',
    )):
        raise ValueError('Portfolio contains retired invested capital; reconcile it before running Solana HFT')
    for key in ('perp_cash_usd', 'spot_cash_usd', 'polymarket_cash_usd', 'vault_cash_usd'):
        b['hft_cash_usd'] = round(float(b.get('hft_cash_usd', 0)) + float(b.pop(key, 0)), 2)
    for old, new in (('sleeve5_core_cash_usd', 'sweep_cash_usd'),
                     ('accrued_funding_and_carry_usd', 'accrued_yield_usd'),
                     ('skimmed_profit_vault_usd', 'profit_reserve_usd'),
                     ('skimmed_profit_hlp_vault_usd', 'profit_reserve_usd')):
        if old in b:
            b.setdefault(new, b.pop(old))
    for key in set(b) - BALANCE_FIELDS:
        del b[key]
    for key in set(state) - STATE_FIELDS:
        del state[key]
    for pos in state.get('hft_positions', {}).values():
        pos.pop('sleeve', None)
    sweep = state.get('yield_sweep_state', {})
    breakdown = sweep.get('idle_cash_swept_breakdown', {})
    state['yield_sweep_state'] = ({
        'mode': 'MODELED_ONLY',
        'idle_cash_swept_breakdown': {
            'kamino_usdc': breakdown.get('kamino_usdc', breakdown.get('kamino_usdc_8_45_apy_usd', 0)),
            'jitosol': breakdown.get('jitosol', breakdown.get('jitosol_4_86_apy_usd', 0)),
        },
        'total_idle_cash_swept_usd': sweep.get('total_idle_cash_swept_usd', 0),
        'est_annual_idle_sweep_yield_usd': sweep.get('est_annual_idle_sweep_yield_usd', 0),
    } if sweep else {})
    telemetry = state.get('ws_stream_telemetry')
    if telemetry is not None:
        allowed = {'status', 'endpoints', 'solana_failover_endpoints', 'tcp_nodelay_enabled',
                   'http_keepalive_latency_ms', 'mids_ticks_received', 'l2_book_updates_received',
                   'solana_slot_events_pushed', 'latest_solana_slot', 'events_per_second', 'last_tick_utc'}
        state['ws_stream_telemetry'] = {k: v for k, v in telemetry.items() if k in allowed}
    return state


def equity_history_points(history):
    """The chart and persisted history share three fields and one retention bound."""
    return [{key: point[key] for key in ('epoch', 'total_equity_usd', 'net_pnl_usd')}
            for point in history[-1440:]]
