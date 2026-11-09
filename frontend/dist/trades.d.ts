import type { TradeEvent } from './types.js';
/** Match only identifiable markets. A ticker alone is not a token identity. */
export declare function matchesMarket(trade: TradeEvent, token: string, pool: string): boolean;
/** Preserve event data and fill legacy entry references only when unambiguous. */
export declare function enrichTradeHistory(events: TradeEvent[]): TradeEvent[];
/** Prefer the recorded decision mark; reconstruct only legacy fills from sold cost. */
export declare function exitMarkPrice(event: TradeEvent): number | null;
