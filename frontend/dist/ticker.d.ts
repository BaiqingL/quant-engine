import { type TokenLinkInput } from './positions.js';
import type { TradeEvent } from './types.js';
export declare function setMarketNetwork(mainnet: boolean): void;
export declare function setTickerHistory(events: readonly TradeEvent[]): void;
export declare function renderTokenLink(meta: TokenLinkInput): string;
interface ExecutionMarker {
    epochSec: number;
    price: number;
    isBuy: boolean;
    isExit: boolean;
    label: string;
    subLabel: string;
    color: string;
}
export declare function getExecutionMarkersForMarket(token: string, pool: string, fallbackEntryPx: number, fallbackEntryEpoch: number, fallbackShort?: boolean): ExecutionMarker[];
export declare function zoomModalChart(factor: number): void;
export declare function panModalChart(deltaBars: number): void;
export declare function resetModalZoom(): void;
export declare function setModalTimeframe(tf: string, btn?: HTMLElement | null): void;
export declare function openTickerModal(dataset: DOMStringMap): Promise<void>;
export declare function closeTickerModal(): void;
export {};
