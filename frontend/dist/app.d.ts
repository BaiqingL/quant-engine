import type { PortfolioSummary } from './types.js';
interface ExecutionMarker {
    epochSec: number;
    price: number;
    isBuy: boolean;
    label: string;
    subLabel: string;
    color: string;
}
export declare function getExecutionMarkersForMarket(token: string, pool: string, fallbackEntryPx: number, fallbackEntryEpoch: number): ExecutionMarker[];
export declare function openTickerModal(dataset: DOMStringMap): Promise<void>;
export declare function closeTickerModal(): void;
export declare function applySnapshot(d: PortfolioSummary): void;
export {};
