/** Escape untrusted text before interpolating it into HTML or SVG markup. */
export declare function escapeHtml(val: unknown): string;
/** Keep visual and assistive selection state in sync for all segmented controls. */
export declare function selectPill(btn?: HTMLElement | null): void;
export declare function setText(id: string, text: string): void;
/** Rows reorder as markets move. Identify the same market or fill without relying on row order. */
export declare function rememberMarketFocus(within?: HTMLElement): (() => void) | undefined;
/** Skip DOM replacement for unchanged snapshots, particularly the execution ledger. */
export declare function updateMarkup(el: HTMLElement, markup: string): void;
export declare function fmtPx(px?: number | string | null): string;
export declare function fmtShortUtc(ts?: string | null): string;
