function compatibleMarket(a, b) {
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
    const sorted = events.map(t => ({ ...t })).sort((a, b) => a.timestamp.localeCompare(b.timestamp));
    const open = [];
    for (const event of sorted) {
        if (event.action === 'HFT_SLOT0_JITO_BUY' ||
            event.action === 'HL_PERP_LONG_OPEN' ||
            event.action === 'HL_PERP_SHORT_OPEN') {
            open.push(event);
            continue;
        }
        const partial = event.action === 'HFT_WAVE_TP_60PCT_AT_8_5PCT';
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
            event.pool_address ||= entry.pool_address;
            event.token_address ||= entry.token_address;
            // Later events may be the first records with addresses after a schema upgrade.
            entry.pool_address ||= event.pool_address;
            entry.token_address ||= event.token_address;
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
    const { entry_px_usd: entry, proceeds_usd: proceeds, realized_pnl_usd: pnl, fee_paid_usd: fee } = event;
    if ([entry, proceeds, pnl, fee].some(v => typeof v !== 'number' || !Number.isFinite(v)))
        return null;
    const cost = proceeds - pnl;
    if (entry <= 0 || cost <= 0 || proceeds < 0 || fee < 0)
        return null;
    const price = entry * (proceeds + fee) / cost;
    return Number.isFinite(price) && price > 0 ? price : null;
}
//# sourceMappingURL=trades.js.map