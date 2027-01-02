import { fmtUsd } from './chart.js';
import { fmtPx } from './html.js';
import { orderMetrics } from './ioc.js';
export function isPartialExit(action) {
    return action === 'HL_PERP_PARTIAL_EXIT' || action === 'HFT_WAVE_TP_60PCT_AT_8_5PCT';
}
export function isExecution(event) {
    return (!event.engine || event.engine === 'HFT_ENGINE') && event.action !== 'PAPER_PROFIT_RESERVE';
}
function compatibleMarket(a, b) {
    if (a.mode && b.mode && a.mode !== b.mode)
        return false;
    if (a.side && b.side && a.side !== b.side)
        return false;
    if (a.chain && b.chain && a.chain !== b.chain)
        return false;
    if (a.token_address && b.token_address && a.token_address !== b.token_address)
        return false;
    if (a.pool_address && b.pool_address && a.pool_address !== b.pool_address)
        return false;
    if ((a.token_address && b.token_address) || (a.pool_address && b.pool_address))
        return true;
    const symbol = a.symbol || a.coin;
    return !!symbol && symbol === (b.symbol || b.coin);
}
/** Match only identifiable markets. A ticker alone is not a token identity. */
export function matchesMarket(trade, token, pool) {
    if (token && trade.token_address && token !== trade.token_address)
        return false;
    if (pool && trade.pool_address)
        return pool === trade.pool_address;
    return !!token && token === trade.token_address;
}
/** Preserve event data and fill legacy entry references only when unambiguous. */
export function enrichTradeHistory(events) {
    const sorted = events.map(t => ({ ...t })).sort((a, b) => {
        const delta = Date.parse(a.timestamp) - Date.parse(b.timestamp);
        return Number.isFinite(delta) ? delta : (a.timestamp || '').localeCompare(b.timestamp || '');
    });
    const open = [];
    const net = new Map();
    for (const event of sorted) {
        if (!isExecution(event))
            continue;
        if (event.action === 'HFT_SLOT0_JITO_BUY' ||
            event.action === 'HL_PERP_LONG_OPEN' ||
            event.action === 'HL_PERP_SHORT_OPEN') {
            open.push(event);
            const fee = event.fee_paid_usd;
            if (typeof fee === 'number' && Number.isFinite(fee))
                net.set(event, -fee);
            continue;
        }
        const partial = isPartialExit(event.action);
        if (!partial &&
            event.action !== 'HFT_SCALP_EXIT' &&
            event.action !== 'HL_PERP_EXIT' &&
            event.action !== 'WS_HFT_CROSS_CHAIN_SOL_DUMP_EJECT')
            continue;
        const matches = open.filter(entry => compatibleMarket(entry, event));
        if (matches.length === 1) {
            const entry = matches[0];
            event.entry_px_usd ??= entry.entry_px_usd;
            event.entry_timestamp = entry.timestamp;
            event.side ??= entry.side;
            event.pool_address ||= entry.pool_address;
            event.token_address ||= entry.token_address;
            // Later events may be the first records with addresses after a schema upgrade.
            entry.pool_address ||= event.pool_address;
            entry.token_address ||= event.token_address;
            const prior = net.get(entry);
            const leg = event.realized_pnl_usd;
            if (prior !== undefined && typeof leg === 'number' && Number.isFinite(leg)) {
                const total = prior + leg;
                if (partial)
                    net.set(entry, total);
                else
                    event.round_trip_pnl_usd = Number(total.toFixed(2));
            }
            else {
                net.delete(entry);
            }
        }
        if (!partial || matches.length !== 1) {
            for (const entry of matches)
                open.splice(open.indexOf(entry), 1);
        }
    }
    return sorted;
}
/** Prefer the recorded decision mark; reconstruct only legacy fills from sold cost. */
export function exitMarkPrice(event) {
    const mark = event.diagnostics?.mark_px_usd;
    if (typeof mark === 'number' && Number.isFinite(mark) && mark > 0)
        return mark;
    // Perp proceeds include released margin. They cannot reconstruct an execution price.
    if (event.chain === 'hyperliquid' || event.action?.startsWith('HL_PERP_'))
        return null;
    const { entry_px_usd: entry, proceeds_usd: proceeds, realized_pnl_usd: pnl, fee_paid_usd: fee } = event;
    if ([entry, proceeds, pnl, fee].some(v => typeof v !== 'number' || !Number.isFinite(v)))
        return null;
    const cost = proceeds - pnl;
    if (entry <= 0 || cost <= 0 || proceeds < 0 || fee < 0)
        return null;
    const price = entry * (proceeds + fee) / cost;
    return Number.isFinite(price) && price > 0 ? price : null;
}
/** The perp ledger stores isolated margin on entry and cash returned on exit. */
export function perpTradeDetail(event) {
    const entry = fmtPx(event.entry_px_usd);
    if (event.action === 'HL_PERP_EXIT' || event.action === 'HL_PERP_PARTIAL_EXIT') {
        return [
            'Entry ' + entry,
            'Exit ' + fmtPx(exitMarkPrice(event)),
            Number.isFinite(event.proceeds_usd) && 'Cash returned ' + fmtUsd(event.proceeds_usd),
        ].filter(Boolean).join(' · ');
    }
    return [
        'Entry ' + entry,
        Number.isFinite(event.bullet_usd) && 'Margin ' + fmtUsd(event.bullet_usd),
        Number.isFinite(event.impulse_score) && 'Score ' + event.impulse_score,
    ].filter(Boolean).join(' · ');
}
/** Only display measured execution fields. Zero is a valid measurement. */
export function executionMetrics(event) {
    const d = event.diagnostics;
    const fields = [
        ['Spread', d?.spread_bps], ['Funding/h', d?.funding_rate_1h_bps],
        ['Basis', d?.premium_bps], ['Stop overshoot', d?.stop_overshoot_bps],
    ];
    const metrics = fields.flatMap(([label, n]) => typeof n === 'number' && Number.isFinite(n) ? [label + ' ' + n.toFixed(2) + ' bp'] : []);
    return metrics.concat(orderMetrics(d?.hl_ioc));
}
//# sourceMappingURL=trades.js.map