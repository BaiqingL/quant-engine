import type { ChartRange, EquityPoint } from './types.js';
export declare function setChartContext(ctx: {
    initialCapital?: number;
    unrealizedPnl?: number;
    realizedPnl?: number;
}): void;
export declare function setRawEquityHistory(hist: EquityPoint[]): void;
export declare function fmtUsd(v: number | string | null | undefined, signed?: boolean): string;
export declare function setChartRange(range: ChartRange, btn?: HTMLElement | null): void;
export declare function renderChart(fullHist: EquityPoint[]): void;
export declare function handleChartPointer(clientX: number): void;
export declare function bindChartEvents(): void;
