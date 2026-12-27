import type { TradeEvent } from './types.js';
export declare function isPartialExit(action: string): boolean;
export declare function isExecution(event: TradeEvent): boolean;
/** Match only identifiable markets. A ticker alone is not a token identity. */
export declare function matchesMarket(trade: TradeEvent, token: string, pool: string): boolean;
/** Preserve event data and fill legacy entry references only when unambiguous. */
export declare function enrichTradeHistory(events: TradeEvent[]): TradeEvent[];
/** Prefer the recorded decision mark; reconstruct only legacy fills from sold cost. */
export declare function exitMarkPrice(event: TradeEvent): number | null;
/** The perp ledger stores isolated margin on entry and cash returned on exit. */
export declare function perpTradeDetail(event: TradeEvent): string;
/** Only display measured execution fields. Zero is a valid measurement. */
export declare function executionMetrics(event: TradeEvent): string[];
