import type { HlCoinTelemetry } from './types.js';
export declare function finiteNumber(value: unknown): number | null;
export declare function nearestBand(c: HlCoinTelemetry): {
    side: string;
    gap: number;
} | null;
/** Older daemons omit listing metadata. Preserve their scanner behavior. */
export declare function unavailableMarket(c: HlCoinTelemetry): boolean;
/** Report the exchange filters independently of entry signals and the portfolio latch. */
export declare function marketGate(c: HlCoinTelemetry): {
    label: string;
    tone: string;
};
/** Display-only decomposition of the historical Sleeve B tilt. Rust sizes each order. */
export declare function scannerTags(c: HlCoinTelemetry, zEma: number | null): string;
