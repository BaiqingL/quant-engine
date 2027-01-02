import type { HlDashboardTelemetry, HlIocReport } from './types.js';
import { fmtPx } from './html.js';

const units = new Intl.NumberFormat('en-US', { maximumFractionDigits: 8 });
const outcomes = {
  skipped: 'Skipped before submission',
  depth_skipped: 'Below minimum after depth cap',
  unconfirmed: 'Unconfirmed · verify on Hyperliquid',
  rejected: 'Rejected',
  no_fill: 'No fill',
  partial: 'Partial fill',
  filled: 'Filled',
} satisfies Record<HlIocReport['outcome'], string>;

const skipReasons = {
  plan: 'Book, size or cost check failed',
  account: 'Account or protection check failed',
  recheck: 'Updated book or available cash ruled out the trade',
  expired: 'Decision quote expired',
  preflight: 'Order setup or final risk check failed',
} satisfies Record<NonNullable<HlIocReport['skip_reason']>, string>;

function positive(n?: number | null): n is number {
  return typeof n === 'number' && Number.isFinite(n) && n > 0;
}

function elapsed(start?: number | null, end?: number | null): string | undefined {
  if (!positive(start) || !positive(end) || end < start || end > 253402300799) return;
  return Math.round((end - start) * 1000).toLocaleString('en-US') + ' ms';
}

/** Keep planned, submitted and filled quantities distinct, especially for a
 * partially filled capped order. Missing evidence never stands for a zero. */
export function orderMetrics(r?: HlIocReport | null): string[] {
  if (!r || !Object.hasOwn(outcomes, r.outcome)) return [];
  const fields: string[] = [];
  if (r.outcome === 'skipped' && r.skip_reason && Object.hasOwn(skipReasons, r.skip_reason)) {
    fields.push(skipReasons[r.skip_reason]);
  }
  if (positive(r.submitted_qty)) {
    // Older ledgers only recorded the initial plan and the order actually sent.
    const depth = positive(r.depth_qty) && r.depth_qty >= r.submitted_qty && r.depth_qty <= r.planned_qty
      ? r.depth_qty : r.submitted_qty;
    if (positive(r.planned_qty) && r.planned_qty > depth + 1e-12) {
      fields.push('Depth cap ' + units.format(r.planned_qty) + ' → ' + units.format(depth));
    }
    if (depth > r.submitted_qty + 1e-12) {
      fields.push('After recheck ' + units.format(r.submitted_qty));
    }
    if (r.filled_qty === 0 || positive(r.filled_qty)) {
      fields.push('Filled ' + units.format(r.filled_qty) + ' of ' + units.format(r.submitted_qty));
    } else {
      fields.push('Sent ' + units.format(r.submitted_qty));
    }
  } else if (positive(r.planned_qty)) {
    fields.push('Planned ' + units.format(r.planned_qty) + ' · no order sent');
  } else if (r.outcome === 'skipped') {
    fields.push('No order sent');
  }
  if (positive(r.decision_mid_px)) fields.push('Mid ' + fmtPx(r.decision_mid_px));
  if (positive(r.limit_px)) fields.push('Limit ' + fmtPx(r.limit_px));
  if (positive(r.avg_px)) fields.push('Average ' + fmtPx(r.avg_px));
  const setup = elapsed(r.decision_epoch, r.sent_epoch);
  const response = elapsed(r.sent_epoch, r.ack_epoch);
  if (setup) fields.push('Decision to send ' + setup);
  if (response) fields.push('Order response ' + response);
  return fields;
}

export function recentEntries(attempts?: HlIocReport[]) {
  if (!Array.isArray(attempts)) return [];
  return attempts.slice(0, 5).flatMap(r => {
    if (!r || !Object.hasOwn(outcomes, r.outcome) || !positive(r.decision_epoch) ||
        r.decision_epoch > 253402300799 || typeof r.coin !== 'string' ||
        !/^[A-Za-z0-9]{1,16}$/.test(r.coin) || !['LONG', 'SHORT'].includes(r.side)) return [];
    const stamp = new Date(r.decision_epoch * 1000).toISOString().slice(0, 19).replace('T', ' ');
    const title = [r.coin, r.side.toLowerCase(), '·', outcomes[r.outcome]].join(' ');
    return [{ title, time: stamp + ' UTC', details: orderMetrics(r).join(' · ') }];
  });
}

export function depthCoverage(hl?: HlDashboardTelemetry | null): string {
  const total = hl?.total_universe_count;
  const recent = hl?.recent_depth_count;
  const full = hl?.full_depth_count;
  if (!positive(total) || !Number.isSafeInteger(total) ||
      ![recent, full].every(n => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0 && n <= total)) return '';
  return `Depth ≤2s ${recent}/${total} · Full book ≤25s ${full}/${total}`;
}
