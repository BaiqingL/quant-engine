import type { ChartRange, EquityPoint } from './types.js';
export declare function setChartContext(ctx: {
    initialCapital?: number;
    unrealizedPnl?: number;
    realizedPnl?: number;
}): void;
export declare function setRawEquityHistory(hist: EquityPoint[]): void;
export declare function fmtUsd(v: number | string | null | undefined, signed?: boolean): string;
export declare function filterHistoryByRange(hist: EquityPoint[], range: ChartRange): EquityPoint[];
/** Round the vertical scale to readable dollar or cent increments. */
export declare function chartScale(min: number, max: number): {
    min: number;
    max: number;
    levels: number;
    step: number;
};
export declare function setChartRange(range: ChartRange, btn?: HTMLElement | null): void;
export declare function renderChart(fullHist: EquityPoint[]): void;
export declare function handleChartPointer(clientX: number): void;
export declare function bindChartEvents(): void;
