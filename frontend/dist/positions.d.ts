import type { HftPosition, HlDashboardTelemetry, PortfolioSummary, TradeEvent } from './types.js';
export interface TokenLinkInput {
    symbol?: string | null;
    chain?: string | null;
    side?: string | null;
    poolAddress?: string | null;
    tokenAddress?: string | null;
    entryPx?: number | null;
    currentPx?: number | null;
    tpPx?: number | null;
    slPx?: number | null;
    timestamp?: string | null;
}
export interface DeskNumbers {
    initialCapital: number | null;
    tradingEquity: number | null;
    tradingPnl: number | null;
    tradingRoiPct: number | null;
    realizedPnl: number | null;
    openUpnl: number | null;
    cashUsd: number | null;
    investedMarginUsd: number | null;
    reserveUsd: number | null;
    feesPaidUsd: number | null;
    buyingPowerUsd: number | null;
    isoMaxLeverage: number;
    openCount: number;
    longCount: number;
    shortCount: number;
    longNotionalUsd: number;
    shortNotionalUsd: number;
    grossNotionalUsd: number;
    netDeltaUsd: number;
    effectiveLeverage: number | null;
    marginUtilPct: number | null;
    totalRiskToStopUsd: number;
    totalLockedProfitUsd: number;
    totalRewardToTpUsd: number;
    cumFundingUsd: number;
    dailyTargetUsd: number | null;
    todayUtcPnlUsd: number | null;
    dailyTargetProgressPct: number | null;
    rolling24hDeltaUsd: number | null;
    peakTradingEquityUsd: number | null;
    currentDdPct: number | null;
    ddGuardTriggerUsd: number | null;
    ddBufferUsd: number | null;
}
export interface TradeBlotterStats {
    completedExits: number;
    entriesCount: number;
    wins: number;
    losses: number;
    winRatePct: number | null;
    netRealizedUsd: number | null;
    totalFeesUsd: number | null;
    avgNetPnlUsd: number | null;
    bestWinUsd: number | null;
    worstLossUsd: number | null;
    avgHoldSec: number | null;
}
type Num = number | null;
export declare function isEntryEvent(action?: string | null): boolean;
export declare function computeDeskNumbers(d: PortfolioSummary): DeskNumbers;
export declare function renderPositionRows(hfts: HftPosition[], tradingEquity: Num, renderTokenLinkFn: (meta: TokenLinkInput) => string): string;
export declare function renderFlatWatch(hl: HlDashboardTelemetry | null, openCount: number): string;
export declare function computeTradeBlotterStats(trades: TradeEvent[]): TradeBlotterStats;
export {};
