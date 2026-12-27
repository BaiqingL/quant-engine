/** Escape untrusted text before interpolating it into HTML or SVG markup. */
export function escapeHtml(val: unknown): string {
  return String(val ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/** Keep visual and assistive selection state in sync for all segmented controls. */
export function selectPill(btn?: HTMLElement | null): void {
  btn?.parentElement?.querySelectorAll('.range-pill').forEach(el => {
    el.classList.toggle('active', el === btn);
    el.setAttribute('aria-pressed', String(el === btn));
  });
}

export function setText(id: string, text: string): void {
  const el = document.getElementById(id);
  if (el && el.textContent !== text) el.textContent = text;
}

/** Rows reorder as markets move. Identify the same market or fill without relying on row order. */
export function rememberMarketFocus(within?: HTMLElement): (() => void) | undefined {
  const link = document.activeElement?.closest<HTMLElement>('a.token-link');
  const body = link?.closest('tbody');
  if (!link || !body || (within && within !== body)) return;
  const keys = ['chain', 'pool', 'token', 'sym', 'ts', 'side'];
  return () => {
    const links = body.querySelectorAll<HTMLElement>('a.token-link');
    for (const next of links) {
      if (keys.every(k => link.dataset[k] === next.dataset[k])) {
        next.focus({ preventScroll: true });
        return;
      }
    }
  };
}

const previousMarkup = new WeakMap<HTMLElement, string>();

/** Skip DOM replacement for unchanged snapshots, particularly the execution ledger. */
export function updateMarkup(el: HTMLElement, markup: string): void {
  if (previousMarkup.get(el) === markup) return;
  const restore = rememberMarketFocus(el);
  el.innerHTML = markup;
  previousMarkup.set(el, markup);
  restore?.();
}

export function fmtPx(px?: number | string | null): string {
  const n = Number(px ?? 0);
  if (!Number.isFinite(n) || n <= 0) return '—';
  if (n >= 1) return `$${n.toFixed(4)}`;
  if (n >= 0.01) return `$${n.toFixed(6)}`;
  return `$${n.toFixed(7)}`;
}

export function fmtShortUtc(ts?: string | null): string {
  if (!ts) return '';
  const clean = String(ts).replace('T', ' ').replace('Z', '');
  return clean.length >= 19 ? `${clean.slice(5, 19)} UTC` : `${clean} UTC`;
}
