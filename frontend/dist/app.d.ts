import type { PortfolioSummary, ScannerFilter, TradeFilter } from './types.js';
export declare function setTradeFilter(filter: TradeFilter, btn?: HTMLElement | null): void;
export declare function setScannerFilter(filter: ScannerFilter, btn?: HTMLElement | null): void;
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
