/**
 * Strict TypeScript interfaces for the Solana DEX + Jito Frankfurt HFT Dashboard.
 */
export type ChartRange = '15M' | '1H' | '6H' | 'ALL';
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
export interface TradeDiagnostics {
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
export interface PortfolioSummary {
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
    error?: string;
}
export interface ChartPoint {
    x: number;
    y: number;
    v: number;
}
export interface ChartGeometry {
    w: number;
    hist: EquityPoint[];
    ptsEq: ChartPoint[];
    ptsBenchmark: ChartPoint[];
}
declare global {
    interface Window {
        setChartRange: (range: ChartRange, btn?: HTMLElement | null) => void;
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
