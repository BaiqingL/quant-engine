/**
 * Hyperliquid desk API, recorded ledger and legacy snapshot types.
 */
export type ChartRange = '15M' | '1H' | '6H' | '24H' | '7D' | 'ALL';
export interface Balances {
    hft_cash_usd: number;
    hft_invested_usd: number;
    sweep_cash_usd: number;
    realized_pnl_usd: number;
    accrued_yield_usd: number;
    profit_reserve_usd: number;
    last_ratchet_watermark_usd?: number;
    last_yield_accrual_epoch?: number;
    idle_cash_swept_total_usd?: number;
    accrued_funding_and_carry_usd?: number;
}
export interface HftPosition {
    execution_mode?: string;
    execution_endpoint?: string;
    strategy_id?: string;
    chain?: string;
    symbol: string;
    coin?: string;
    token_address?: string;
    pool_address?: string;
    entry_px_usd: number;
    current_px_usd: number;
    peak_px_usd?: number;
    initial_cost_usd?: number;
    remaining_cost_usd: number;
    current_value_usd?: number;
    fees_paid_usd?: number;
    unrealized_pnl_usd: number;
    gain_pct: number;
    peak_gain_pct?: number;
    liquidity_usd?: number;
    target_wave_tp_px_usd: number;
    stop_loss_px_usd: number;
    impulse_score: number;
    max_hold_seconds: number;
    hold_seconds: number;
    wave_tp_triggered?: boolean;
    opened_at_epoch?: number;
    opened_at?: string;
    quote_stale?: boolean;
    quote_age_seconds?: number | null;
    security_exit_pending?: boolean;
    pending_security_check?: TokenSecurityVerdict | null;
    pending_cross_chain_exit?: CrossChainSensor | null;
    execution_blocked_reason?: string | null;
    trade_fee_bps?: number | null;
    side?: string | null;
    size_coins?: number | null;
    oracle_px_usd?: number | null;
    cum_funding_pnl_usd?: number | null;
    resting_tp_px_usd?: number | null;
    dynamic_band_px_usd?: number | null;
    sleeve_b_ps_24h?: number | null;
    sleeve_b_s_acc_72h?: number | null;
    sleeve_b_z24_orth?: number | null;
    sleeve_b_clv_orth3?: number | null;
    sleeve_b_vr18_o1?: number | null;
    sleeve_b_sv72_o1?: number | null;
}
export interface TokenSecurityVerdict {
    chain: string;
    token_address: string;
    is_safe: boolean;
    mint_authority: string | null;
    freeze_authority: string | null;
    rugcheck_normalised_score: number;
    lp_locked_pct: number;
    verdict: string;
    checked_at_epoch: number;
}
/** Local decision, send and response times. The exchange fill time can differ. */
export interface HlIocReport {
    coin: string;
    side: 'LONG' | 'SHORT';
    decision_epoch: number;
    planned_qty: number;
    submitted_qty: number;
    outcome: 'skipped' | 'depth_skipped' | 'unconfirmed' | 'rejected' | 'no_fill' | 'partial' | 'filled';
    skip_reason?: 'plan' | 'account' | 'recheck' | 'expired' | 'preflight' | null;
    depth_qty?: number | null;
    decision_mid_px?: number | null;
    limit_px?: number | null;
    sent_epoch?: number | null;
    ack_epoch?: number | null;
    filled_qty?: number | null;
    avg_px?: number | null;
}
export interface TradeDiagnostics {
    hl_ioc?: HlIocReport | null;
    decision_epoch: number;
    mark_px_usd: number;
    quote_observed_at_epoch: number;
    quote_age_seconds: number;
    quote_slot: number;
    quote_source: string;
    liquidity_usd: number;
    stop_before_px_usd: number;
    stop_after_px_usd: number;
    stop_overshoot_bps?: number | null;
    cost_sold_usd?: number | null;
    position_realized_pnl_usd?: number | null;
    security_check?: TokenSecurityVerdict | null;
    cross_chain_sensor?: CrossChainSensor | null;
    cross_chain_trigger?: CrossChainSensor | null;
    trade_fee_bps?: number | null;
    side?: string | null;
    spread_bps?: number | null;
    funding_rate_1h_bps?: number | null;
    premium_bps?: number | null;
    entry_economics?: {
        notional_usd: number;
        entry_fee_usd: number;
        effective_entry_px_usd: number;
        effective_stop_px_usd: number;
        modeled_stop_loss_usd: number;
        modeled_profit_floor_pnl_usd: number;
        modeled_target_pnl_usd: number;
    } | null;
}
export interface TradeEvent {
    timestamp: string;
    mode?: string;
    engine: string;
    action: string;
    side?: string | null;
    chain?: string;
    symbol?: string;
    coin?: string;
    token_address?: string;
    pool_address?: string;
    entry_timestamp?: string;
    /** Calculated only for a complete, unambiguously matched trade. */
    round_trip_pnl_usd?: number;
    bullet_usd?: number;
    entry_px_usd?: number;
    impulse_score?: number;
    proceeds_usd?: number;
    fee_paid_usd?: number;
    realized_pnl_usd?: number;
    hold_seconds?: number;
    skim_amount_usd?: number;
    reason?: string;
    diagnostics?: TradeDiagnostics | null;
}
export interface PodMetrics {
    pod_id: string;
    short_name: string;
    engine_tag: string;
    market: string;
    allocated_capital_usd: number;
    target_weight_pct: number;
    status: string;
    fees_paid_usd: number;
    realized_pnl_usd: number;
    unrealized_pnl_usd: number;
    net_pnl_usd: number;
    gross_pnl_usd: number;
    current_equity_usd: number;
    open_positions_count: number;
    trades_executed: number;
    winning_positions: number;
    losing_positions: number;
    win_rate_pct: number;
    roi_pct: number;
}
export interface EquityPoint {
    epoch: number;
    exchange?: {
        epoch: number;
        value_usd: number;
    };
    trading_equity_usd?: number;
    timestamp?: string;
    total_equity_usd: number;
    net_pnl_usd: number;
    btc_benchmark_usd?: number;
    unrealized_pnl_usd?: number;
    realized_pnl_usd?: number;
}
export interface CrossChainSensor {
    updated_at_epoch?: number;
    sol_perp_3s_impulse_pct?: number;
    sol_perp_l2_obi?: number;
    sol_mid_px_usd?: number;
    veto_active?: boolean;
    impulse_window_seconds?: number | null;
}
export interface WsStreamTelemetry {
    status?: string;
    endpoints?: string[];
    solana_failover_endpoints?: string[];
    tcp_nodelay_enabled?: boolean;
    http_keepalive_latency_ms?: number;
    mids_ticks_received?: number;
    l2_book_updates_received?: number;
    solana_slot_events_pushed?: number;
    latest_solana_slot?: number;
    events_per_second?: number;
    last_tick_utc?: string;
    last_tick_processing_ns?: number;
    ema_tick_processing_ns?: number;
    io_uring_flush_ns?: number;
    network_rtt_ms?: number;
}
export interface YieldSweepBreakdown {
    kamino_usdc: number;
    jitosol: number;
}
export interface YieldSweepState {
    mode?: string;
    idle_cash_swept_breakdown?: YieldSweepBreakdown;
    total_idle_cash_swept_usd: number;
    est_annual_idle_sweep_yield_usd: number;
}
export interface QuantScorecard {
    net_profit_factor: number;
    win_rate_pct: number;
    winning_exits: number;
    losing_exits: number;
    avg_win_usd: number;
    avg_loss_usd: number;
    payoff_ratio: number;
    wave_tp_hits: number;
    completed_round_trips: number;
    wave_tp_hit_rate_pct: number;
    fee_drag_pct: number | null;
    max_drawdown_usd: number;
    max_drawdown_pct: number;
    ema_tick_latency_us: number;
}
export interface HlCoinTelemetry {
    coin: string;
    listing_status?: 'ACTIVE' | 'DELISTED' | 'UNLISTED' | null;
    mid_px?: number | null;
    spread_bps?: number | null;
    eff_spread_bps?: number | null;
    obi_5?: number | null;
    top5_depth_usd?: number | null;
    book_age_sec?: number | null;
    day_ntl_vlm_usd?: number | null;
    open_interest_usd?: number | null;
    funding_1h_bps?: number | null;
    premium_bps?: number | null;
    z_prem_72h?: number | null;
    ema24_15m?: number | null;
    ema72_15m?: number | null;
    ema_acc_10h_bps?: number | null;
    ps_gam_24h?: number | null;
    lmsw_c2_24h?: number | null;
    jkl_nc2_24h?: number | null;
    aoib_pbd_beta4_72h?: number | null;
    dlnt_dglrng1h_aprm_exc_70h?: number | null;
    v1042_s_add_72h?: number | null;
    v1050_v_whip_z12_24h?: number | null;
    v1050_whip_comb_72h?: number | null;
    v1070_z4_72h?: number | null;
    v1080_s_acc_72h?: number | null;
    v1080_sc_ign_zcs0?: number | null;
    v1090_z6_burst?: number | null;
    v1090_z24_orth?: number | null;
    v1010_ws6_orth?: number | null;
    v1010_ws_adj?: number | null;
    v1011_vr6_orth?: number | null;
    v1011_clv_orth3?: number | null;
    v1012_vr18_o1?: number | null;
    v1012_sv72_o1?: number | null;
    v1013_c18n_o1?: number | null;
    v1013_fb1c_o1?: number | null;
    v1013_kf48p_o1?: number | null;
    v1013_f_disp_o1?: number | null;
    v1013_brcp_o1?: number | null;
    v1014_fp_ret_div_o1?: number | null;
    v1014_part18_o1?: number | null;
    v1014_f_flip72_o1?: number | null;
    v1014_vov72_o1?: number | null;
    v1015_clv_acc12_48_o1?: number | null;
    v1015_n_tail18_72_o1?: number | null;
    v1015_r_ac1_24_72_o1?: number | null;
    v1015_n_nt_ac1_72_o1?: number | null;
    v1015_n_p_imp12_72_o1?: number | null;
    trend_15m: string;
    zarattini_upper?: number | null;
    zarattini_lower?: number | null;
    vwap_00z?: number | null;
    atr15_pct?: number | null;
    dist_upper_bps?: number | null;
    dist_lower_bps?: number | null;
    z_ema24?: number | null;
    beta_lead?: number | null;
    r2_lead?: number | null;
    lag_15m_bps?: number | null;
    sleeve_a_eligible: boolean;
    sleeve_b_eligible: boolean;
    sleeve_c_eligible?: boolean;
    held_side?: string | null;
    held_strategy?: string | null;
    cooldown_rem_sec: number;
    sleeve_c_cooldown_rem_sec?: number;
}
export interface HlDashboardTelemetry {
    warmup_ready: boolean;
    fresh_books_count: number;
    recent_depth_count?: number;
    full_depth_count?: number;
    total_universe_count: number;
    warm_5m_count: number;
    warm_15m_count: number;
    next_5m_close_in_sec: number;
    next_15m_close_in_sec: number;
    utc_session_phase: string;
    btc_mid_px?: number | null;
    btc_ema24?: number | null;
    btc_ema72?: number | null;
    btc_ema_spread_bps?: number | null;
    macro_regime: string;
    sleeve_a_open_slots: number;
    sleeve_a_max_slots: number;
    sleeve_a_slot_usd: number;
    sleeve_a_margin_usd?: number;
    sleeve_a_risk_usd: number;
    lead_15m_ret_pct?: number | null;
    lead_z_score?: number | null;
    lead_vol_ratio?: number | null;
    lead_synced: boolean;
    lead_g1_pass: boolean;
    sleeve_b_open_slots: number;
    sleeve_b_max_slots: number;
    sleeve_b_slot_usd: number;
    sleeve_b_margin_usd?: number;
    sleeve_b_risk_usd: number;
    sleeve_c_open_slots?: number;
    sleeve_c_max_slots?: number;
    sleeve_c_slot_usd?: number;
    sleeve_c_margin_usd?: number;
    sleeve_c_risk_usd?: number;
    iso_margin_leverage?: number;
    dd_guard_active?: boolean;
    coins: HlCoinTelemetry[];
}
export type ScannerFilter = 'ALL' | 'SLEEVE_B' | 'SLEEVE_A' | 'SLEEVE_C' | 'NEAR_BAND';
export type TradeFilter = 'ALL' | 'EXITS' | 'ENTRIES';
export interface PortfolioSummary {
    hl_live_execution?: LiveExecution | null;
    execution_blocked_reason?: string | null;
    persistence_error?: string | null;
    quant_scorecard: QuantScorecard;
    version: string;
    architecture: string;
    mode: string;
    total_equity_usd: number;
    net_pnl_usd: number;
    trading_equity_usd?: number | null;
    trading_net_pnl_usd?: number | null;
    total_fees_paid_usd: number;
    gross_pnl_before_fees_usd: number;
    initial_capital_usd: number;
    strategy_pods: PodMetrics[];
    balances: Balances;
    equity_history: EquityPoint[];
    open_hft_positions_count: number;
    hft_positions: HftPosition[];
    unrealized_hft_pnl_usd: number;
    yield_sweep_state: YieldSweepState;
    cross_chain_sensor: CrossChainSensor;
    ws_stream_telemetry: WsStreamTelemetry;
    trade_log: TradeEvent[];
    hl_telemetry?: HlDashboardTelemetry | null;
    error?: string;
}
export interface ChartPoint {
    x: number;
    y: number;
    v: number;
}
export interface ChartGeometry {
    w: number;
    compare: boolean;
    hist: EquityPoint[];
    ptsEq: ChartPoint[];
    ptsBenchmark: ChartPoint[];
}
declare global {
    interface Window {
        setChartRange: (range: ChartRange, btn?: HTMLElement | null) => void;
        setScannerFilter: (filter: ScannerFilter, btn?: HTMLElement | null) => void;
        setTradeFilter: (filter: TradeFilter, btn?: HTMLElement | null) => void;
        logout: () => Promise<void>;
        doLogin: (e: Event) => Promise<void>;
        openTickerModal: (dataset: DOMStringMap) => void;
        closeTickerModal: () => void;
        setModalTimeframe: (tf: string, btn?: HTMLElement | null) => void;
        zoomModalChart: (factor: number) => void;
        panModalChart: (deltaBars: number) => void;
        resetModalZoom: () => void;
    }
}
/** Fields used from both /live_readiness and the summary stream. */
export interface LiveExecution {
    depth_reference_usd?: number | null;
    depth_share_pct?: number | null;
    recent_entry_attempts?: HlIocReport[];
    requested_mode: string;
    active_mode: 'LIVE' | 'PAPER';
    account_mode?: 'STANDARD' | 'UNIFIED' | null;
    ledger_capital_usd?: number;
    entries_blocked?: boolean;
    mainnet: boolean;
    wallet_configured: boolean;
    account_address_masked?: string | null;
    agent_address?: string | null;
    kill_switch_active: boolean;
    kill_switch_reason?: string | null;
    max_daily_loss_pct: number;
    daily_loss_pct?: number | null;
    daily_loss_reference_usd?: number | null;
    daily_loss_trigger_usd?: number | null;
    last_clearinghouse_sync_epoch?: number | null;
    exchange_account_value_usd?: number | null;
    exchange_withdrawable_usd?: number | null;
    exchange_open_positions?: number | null;
    blocker_reason?: string | null;
}
