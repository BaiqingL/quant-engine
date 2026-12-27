import type { PortfolioSummary, ScannerFilter, TradeFilter } from './types.js';
export { closeTickerModal, getExecutionMarkersForMarket, openTickerModal } from './ticker.js';
export declare function setTradeFilter(filter: TradeFilter, btn?: HTMLElement | null): void;
export declare function setScannerFilter(filter: ScannerFilter, btn?: HTMLElement | null): void;
export declare function applySnapshot(d: PortfolioSummary): void;
