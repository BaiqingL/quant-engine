import type { ChartGeometry, ChartPoint, ChartRange, EquityPoint } from './types.js';
export declare function setChartContext(ctx: {
    initialCapital?: number;
    unrealizedPnl?: number;
    realizedPnl?: number;
}): void;
export declare function setRawEquityHistory(hist: EquityPoint[]): void;
export declare function getRawEquityHistory(): EquityPoint[];
export declare function getActiveChartGeom(): ChartGeometry | null;
export declare function fmtUsd(v: number | string | null | undefined, signed?: boolean): string;
export declare function fmtTimeShort(ts?: string | null): string;
export declare function fmtTimeFull(ts?: string | null): string;
export declare function filterHistoryByRange(hist: EquityPoint[], range: ChartRange): EquityPoint[];
export declare function buildSmoothPath(pts: ChartPoint[]): string;
export declare function setChartRange(range: ChartRange, btn?: HTMLElement | null): void;
export declare function renderChart(fullHist: EquityPoint[]): void;
export declare function handleChartPointer(clientX: number): void;
export declare function hideChartPointer(): void;
export declare function bindChartEvents(): void;
