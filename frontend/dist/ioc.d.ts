import type { HlDashboardTelemetry, HlIocReport } from './types.js';
/** Keep planned, submitted and filled quantities distinct, especially for a
 * partially filled capped order. Missing evidence never stands for a zero. */
export declare function orderMetrics(r?: HlIocReport | null): string[];
export declare function recentEntries(attempts?: HlIocReport[]): {
    title: string;
    time: string;
    details: string;
}[];
export declare function depthCoverage(hl?: HlDashboardTelemetry | null): string;
