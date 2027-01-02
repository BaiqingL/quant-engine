import { DashboardFeed } from './feed.js';
import { depthCoverage } from './ioc.js';
import { finiteNumber, marketGate, nearestBand, scannerTags, unavailableMarket } from './scanner.js';
import { renderLegs } from './legs.js';
import { balanceSeries, bindExecution, currentBalance, showExecution } from './live.js';
import { escapeHtml, fmtPx, fmtShortUtc, selectPill, setText, updateMarkup } from './html.js';
import { executionMetrics, enrichTradeHistory, isExecution, isPartialExit, perpTradeDetail } from './trades.js';
import { closeTickerModal, openTickerModal, panModalChart, renderTokenLink, resetModalZoom, setModalTimeframe, setMarketNetwork, setTickerHistory, zoomModalChart, } from './ticker.js';
import { computeDeskNumbers, computeTradeBlotterStats, isEntryEvent, renderFlatWatch, renderPositionRows, } from './positions.js';
import { bindChartEvents, fmtUsd, renderChart, setChartContext, setChartRange, setRawEquityHistory, } from './chart.js';
export { closeTickerModal, getExecutionMarkersForMarket, openTickerModal } from './ticker.js';
let lastChartSnapshot = null;
let lastMeasuredRttMs = null;
let latestEnrichedTrades = [];
let latestCoins = [];
let currentScannerFilter = 'ALL';
let currentTradeFilter = 'ALL';
export function setTradeFilter(filter, btn) {
    currentTradeFilter = filter;
    selectPill(btn);
    renderTradeBlotterRows(latestEnrichedTrades.slice().reverse());
}
function fmtCompactUsd(val) {
    const n = Number(val ?? 0);
    if (!Number.isFinite(n) || n <= 0)
        return '—';
    if (n >= 1_000_000_000)
        return `$${(n / 1_000_000_000).toFixed(2)}B`;
    if (n >= 1_000_000)
        return `$${(n / 1_000_000).toFixed(1)}M`;
    if (n >= 1_000)
        return `$${(n / 1_000).toFixed(1)}K`;
    return `$${n.toFixed(0)}`;
}
function fmtCountdownSec(sec) {
    if (sec == null || !Number.isFinite(sec))
        return '—';
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${m}:${r < 10 ? '0' : ''}${r}`;
}
export function setScannerFilter(filter, btn) {
    currentScannerFilter = filter;
    selectPill(btn);
    renderHlScannerRows(latestCoins);
}
function formatActionLabel(action, pnl, side) {
    const a = String(action || '').toUpperCase();
    if (a === 'HL_PERP_LONG_OPEN')
        return 'LONG OPEN';
    if (a === 'HL_PERP_SHORT_OPEN')
        return 'SHORT OPEN';
    if (a === 'HL_PERP_PARTIAL_EXIT')
        return 'PARTIAL EXIT';
    if (isEntryEvent(a))
        return 'BUY IN';
    if (a === 'HL_PERP_EXIT') {
        const sTag = side ? `${String(side).toUpperCase()} ` : '';
        if (pnl != null && pnl > 0)
            return `${sTag}EXIT (PROFIT)`;
        if (pnl != null && pnl < 0)
            return `${sTag}EXIT (LOSS)`;
        if (pnl === 0)
            return `${sTag}EXIT (FLAT)`;
        return `${sTag}EXIT`;
    }
    if (a.includes('WAVE_TP'))
        return 'SELL 60% (WAVE TP)';
    if (a.includes('DUMP_EJECT'))
        return 'SELL (SOL CRASH EJECT)';
    if (pnl != null && Number(pnl) >= 0)
        return 'SELL (PROFIT EXIT)';
    if (pnl != null && Number(pnl) < 0)
        return 'SELL (STOP EXIT)';
    return a || 'EXIT';
}
function knownUsd(value, signed = false) {
    return value === null ? '—' : fmtUsd(value, signed);
}
function fmtDuration(sec) {
    const s = Math.max(0, Math.round(sec));
    if (s < 60)
        return `${s}s`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    if (m < 60)
        return `${m}m ${rem}s`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
}
function closestBandGapBps(c) {
    const band = nearestBand(c);
    return band ? Math.abs(band.gap) : Infinity;
}
function scannerGateBadge(c) {
    const gate = marketGate(c);
    const cCooldown = finiteNumber(c.sleeve_c_cooldown_rem_sec) ?? 0;
    const cooldowns = [
        c.cooldown_rem_sec > 0 ? 'A/B ' + fmtDuration(c.cooldown_rem_sec) : '',
        cCooldown > 0 ? 'C ' + fmtDuration(cCooldown) : '',
    ].filter(Boolean);
    return `<span class="badge ${gate.tone} mono">${escapeHtml(gate.label)}</span>` +
        (cooldowns.length ? `<br><small class="amber">Cooldown · ${cooldowns.join(' · ')}</small>` : '');
}
function renderHlScannerRows(coins) {
    const tbody = document.getElementById('hl-scanner-tbody');
    if (!tbody)
        return;
    let list = currentScannerFilter === 'ALL' ? coins.slice() : coins.filter(c => !unavailableMarket(c));
    if (currentScannerFilter === 'SLEEVE_B') {
        list = list.filter((c) => c.sleeve_b_eligible);
    }
    else if (currentScannerFilter === 'SLEEVE_A') {
        list = list.filter((c) => c.sleeve_a_eligible);
    }
    else if (currentScannerFilter === 'SLEEVE_C') {
        list = list
            .filter((c) => Boolean(c.sleeve_c_eligible) || (finiteNumber(c.z_ema24) ?? 0) >= 0.65)
            .sort((a, b) => (finiteNumber(b.z_ema24) ?? -1) - (finiteNumber(a.z_ema24) ?? -1));
    }
    else if (currentScannerFilter === 'NEAR_BAND') {
        list = list
            .filter(c => nearestBand(c) !== null)
            .sort((a, b) => closestBandGapBps(a) - closestBandGapBps(b));
    }
    setText('tab-scanner-cnt', String(list.length));
    if (!list.length) {
        const message = coins.length ? 'No perpetuals match the selected filter' : 'Waiting for market telemetry';
        updateMarkup(tbody, `<tr><td colspan="11" class="empty-row">${message}</td></tr>`);
        return;
    }
    const rows = list
        .map((c) => {
        const gateBadge = scannerGateBadge(c);
        if (unavailableMarket(c)) {
            // Keep the full CS18 row and any exposure warning. Old prices and
            // indicators can remain in a snapshot during a listing change.
            return `<tr><td class="mono">${escapeHtml(c.coin)}</td><td class="num">—</td>
          <td>${gateBadge}</td>${'<td class="mono">—</td>'.repeat(8)}</tr>`;
        }
        const symHtml = renderTokenLink({
            symbol: c.coin,
            chain: 'hyperliquid',
            levels: 'bands',
            side: c.held_side || undefined,
            poolAddress: `HL_PERP:${c.coin}`,
            tokenAddress: `HL:${c.coin}`,
            entryPx: c.vwap_00z ?? undefined,
            currentPx: c.mid_px ?? undefined,
            tpPx: c.zarattini_upper ?? undefined,
            slPx: c.zarattini_lower ?? undefined,
        });
        const trendBadge = c.trend_15m === 'BULL'
            ? '<span class="badge badge-green mono">BULL</span>'
            : c.trend_15m === 'BEAR'
                ? '<span class="badge badge-red mono">BEAR</span>'
                : c.trend_15m === 'COIL'
                    ? '<span class="badge badge-blue mono">COIL</span>'
                    : '<span class="badge mono">WARM</span>';
        const effSpr = finiteNumber(c.eff_spread_bps) ?? finiteNumber(c.spread_bps);
        const sprColor = effSpr !== null && effSpr > 3.0 ? 'amber' : '';
        const sprText = effSpr !== null ? `${effSpr.toFixed(2)} bp` : '—';
        const depthText = fmtCompactUsd(c.top5_depth_usd);
        const obi = finiteNumber(c.obi_5);
        const obiPct = obi !== null ? Math.min(50, Math.abs(obi) * 50) : 0;
        const obiHtml = obi !== null
            ? `<div class="obi-bar-wrap"><div class="obi-track">${obi >= 0
                ? `<div class="obi-fill-pos" style="width:${obiPct.toFixed(1)}%;"></div>`
                : `<div class="obi-fill-neg" style="width:${obiPct.toFixed(1)}%;"></div>`}</div><span class="${obi >= 0.15 ? 'pos' : obi <= -0.15 ? 'neg' : ''}">${obi >= 0 ? '+' : ''}${obi.toFixed(2)}</span></div>`
            : '—';
        const fund = finiteNumber(c.funding_1h_bps);
        const prem = finiteNumber(c.premium_bps);
        const fundHtml = fund === null ? '—' :
            `<span class="${fund > 0.2 ? 'amber' : fund < -0.05 ? 'neg' : ''}">${fund >= 0 ? '+' : ''}${fund.toFixed(2)} bp/h</span>`;
        const basis = prem === null ? '—' : `${prem >= 0 ? '+' : ''}${prem.toFixed(1)} bp`;
        let bandHtml = c.listing_status === 'ACTIVE' && finiteNumber(c.mid_px) === null
            ? '<small>Waiting for book</small>'
            : '<span style="color:var(--muted);">Warming 15m...</span>';
        const du = finiteNumber(c.dist_upper_bps);
        const dl = finiteNumber(c.dist_lower_bps);
        if (du !== null && dl !== null &&
            c.zarattini_upper != null &&
            c.zarattini_lower != null &&
            c.mid_px != null &&
            c.zarattini_upper > c.zarattini_lower) {
            // The engine measures distance from the outer edge of band and session VWAP.
            const vwap = finiteNumber(c.vwap_00z);
            const u = Math.max(c.zarattini_upper, vwap ?? c.zarattini_upper);
            const l = Math.min(c.zarattini_lower, vwap ?? c.zarattini_lower);
            const posPct = Math.max(0, Math.min(100, ((c.mid_px - l) / (u - l)) * 100));
            const dotColor = du >= 0 ? 'var(--green)' : dl >= 0 ? 'var(--red)' : 'var(--blue)';
            const nearText = du >= 0
                ? `<span class="pos">+${du.toFixed(0)}bp ABOVE U</span>`
                : dl >= 0
                    ? `<span class="neg">+${dl.toFixed(0)}bp BELOW L</span>`
                    : `<span>U ${du.toFixed(0)}bp · L ${dl.toFixed(0)}bp</span>`;
            bandHtml = `<div class="band-cell">${nearText}
          <div class="band-track"><div class="band-dot" style="left:${posPct.toFixed(1)}%;background:${dotColor};"></div></div>
          <small>VWAP ${escapeHtml(fmtPx(c.vwap_00z))}</small></div>`;
        }
        const zEma = finiteNumber(c.z_ema24);
        const zPct = zEma !== null ? Math.min(100, (zEma / 0.75) * 100) : 0;
        const zHtml = zEma !== null
            ? `<div style="min-width:88px;"><div style="font-size:11px;" class="${zEma <= 0.75 ? '' : 'amber'}">${zEma.toFixed(2)} / 0.75${scannerTags(c, zEma)}</div><div class="meter-track" style="height:4px;margin-top:3px;"><div class="meter-fill" style="width:${zPct.toFixed(0)}%;background:${zEma <= 0.75 ? 'var(--green)' : 'var(--amber)'};"></div></div></div>`
            : '—';
        const beta = finiteNumber(c.beta_lead);
        const r2 = finiteNumber(c.r2_lead);
        const lag = finiteNumber(c.lag_15m_bps);
        const betaHtml = c.coin === 'BTC' || c.coin === 'SOL'
            ? '<span class="badge badge-blue mono">LEADER</span>'
            : beta !== null && r2 !== null
                ? `<span class="${c.sleeve_a_eligible ? 'pos' : ''}">${beta.toFixed(2)}&beta; · ${r2.toFixed(2)}</span>${lag !== null ? `<br><small>Lag ${lag >= 0 ? '+' : ''}${lag.toFixed(0)} bp</small>` : ''}`
                : '—';
        return `<tr>
        <td class="mono">${symHtml}</td>
        <td class="mono num">${escapeHtml(fmtPx(c.mid_px))}</td>
        <td>${gateBadge}</td>
        <td>${trendBadge}</td>
        <td class="mono num ${sprColor}">${escapeHtml(sprText)}<br><small>${escapeHtml(depthText)}</small></td>
        <td class="mono num">${obiHtml}</td>
        <td class="mono num">${fmtCompactUsd(c.day_ntl_vlm_usd)}<br><small>${fmtCompactUsd(c.open_interest_usd)}</small></td>
        <td class="mono num">${fundHtml}<br><small>${basis}</small></td>
        <td class="mono">${bandHtml}</td>
        <td class="mono">${zHtml}</td>
        <td class="mono num">${betaHtml}</td>
      </tr>`;
    })
        .join('');
    updateMarkup(tbody, rows);
}
function renderHlStrategyPanels(hl, listed) {
    const nowDate = new Date();
    const nowIso = nowDate.toISOString().slice(11, 19);
    const secIntoDay = nowDate.getUTCHours() * 3600 + nowDate.getUTCMinutes() * 60 + nowDate.getUTCSeconds();
    const rem00z = Math.max(0, 86400 - secIntoDay);
    const h00 = Math.floor(rem00z / 3600);
    const m00 = Math.floor((rem00z % 3600) / 60);
    setText('utc-bar-clock', `${nowIso} UTC · 5m ${fmtCountdownSec(hl.next_5m_close_in_sec)} · 15m ${fmtCountdownSec(hl.next_15m_close_in_sec)} · 00Z ${h00}h${m00 < 10 ? '0' : ''}${m00}m`);
    const lev = finiteNumber(hl.iso_margin_leverage);
    const ddTag = hl.dd_guard_active ? ' · DD Guard 0.75x' : '';
    const slotsA = `${hl.sleeve_a_open_slots ?? '—'}/${hl.sleeve_a_max_slots ?? '—'}`;
    const slotsB = `${hl.sleeve_b_open_slots ?? '—'}/${hl.sleeve_b_max_slots ?? '—'}`;
    const slotsC = `${hl.sleeve_c_open_slots ?? '—'}/${hl.sleeve_c_max_slots ?? '—'}`;
    const capacity = [
        hl.sleeve_a_max_slots && `A: ${slotsA} (${fmtCompactUsd(hl.sleeve_a_slot_usd)} Ntl)`,
        hl.sleeve_b_max_slots && `B: ${slotsB} (${fmtCompactUsd(hl.sleeve_b_slot_usd)} Ntl)`,
        hl.sleeve_c_max_slots && `C: ${slotsC} (${fmtCompactUsd(hl.sleeve_c_slot_usd)} Ntl)`,
        lev && `${lev.toFixed(2)}x Iso`,
    ].filter(Boolean).join(' · ');
    setText('kpi-slots-sub', (capacity || 'Sleeve capacity —') + ddTag);
    const riskLabel = (slot, risk) => risk != null && Number.isFinite(risk) ? ` (${fmtCompactUsd(slot)} Ntl / $${risk.toFixed(0)} Risk)` : '';
    setText('sa-card-title', 'Sleeve A · 5m lead-lag' + riskLabel(hl.sleeve_a_slot_usd, hl.sleeve_a_risk_usd));
    setText('sb-card-title', 'Sleeve B · 15m opening range' + riskLabel(hl.sleeve_b_slot_usd, hl.sleeve_b_risk_usd));
    setText('sc-card-title', 'Sleeve C · 15m climax fade' + riskLabel(hl.sleeve_c_slot_usd, hl.sleeve_c_risk_usd));
    const total = hl.total_universe_count ?? '—';
    const coins = hl.coins ?? [];
    const unavailable = coins.length - listed.length;
    const listingNote = unavailable ? ` · ${unavailable} unavailable on this network` : '';
    setText('kpi-books-sub', hl.fresh_books_count == null ? 'Waiting for order books…' :
        `Books ${hl.fresh_books_count}/${total} Live · Warm 5m ${hl.warm_5m_count ?? '—'}/${total} · 15m ${hl.warm_15m_count ?? '—'}/${total}${listingNote}`);
    // Macro BTC card
    const macroBadge = document.getElementById('macro-regime-badge');
    if (macroBadge) {
        if (hl.macro_regime === 'BULL_ARMED') {
            macroBadge.textContent = 'BULL ARMED (Longs Unlocked)';
            macroBadge.className = 'badge badge-green mono';
        }
        else if (hl.macro_regime === 'BEAR_ARMED') {
            macroBadge.textContent = 'BEAR ARMED (Shorts Unlocked)';
            macroBadge.className = 'badge badge-red mono';
        }
        else if (hl.macro_regime === 'COIL_TRANSITION') {
            macroBadge.textContent = 'COIL TRANSITION (Neutral)';
            macroBadge.className = 'badge badge-blue mono';
        }
        else {
            macroBadge.textContent = 'WARMING CANDLES';
            macroBadge.className = 'badge mono';
        }
    }
    setText('macro-btc-px', hl.btc_mid_px ? `$${hl.btc_mid_px.toLocaleString('en-US', { minimumFractionDigits: 1, maximumFractionDigits: 1 })}` : '—');
    setText('macro-btc-emas', hl.btc_ema24 && hl.btc_ema72
        ? `$${hl.btc_ema24.toFixed(0)} vs $${hl.btc_ema72.toFixed(0)}`
        : '—');
    const sprBps = finiteNumber(hl.btc_ema_spread_bps);
    setText('macro-ema-spread', sprBps !== null ? `${sprBps >= 0 ? '+' : ''}${sprBps.toFixed(1)} bps` : '—');
    const macroBar = document.getElementById('macro-ema-bar');
    if (macroBar && sprBps === null)
        macroBar.style.width = '0%';
    if (macroBar && sprBps !== null) {
        const pct = Math.max(5, Math.min(95, 50 + (sprBps / 150) * 50));
        macroBar.style.width = `${pct.toFixed(1)}%`;
        macroBar.style.background =
            hl.macro_regime === 'BULL_ARMED'
                ? 'var(--green)'
                : hl.macro_regime === 'BEAR_ARMED'
                    ? 'var(--red)'
                    : 'var(--blue)';
    }
    // Sleeve A card
    const saBadge = document.getElementById('sleeve-a-badge');
    const zLead = finiteNumber(hl.lead_z_score);
    const volRatio = finiteNumber(hl.lead_vol_ratio);
    const eligA = listed.filter(c => c.sleeve_a_eligible).length;
    if (saBadge) {
        if (hl.warmup_ready && !eligA) {
            saBadge.textContent = `NO FOLLOWERS · ${slotsA} Slots`;
            saBadge.className = 'badge badge-amber mono';
        }
        else if (hl.warmup_ready && hl.lead_g1_pass && zLead !== null && Math.abs(zLead) >= 2.2) {
            saBadge.textContent = `IMPULSE ACTIVE · ${slotsA}`;
            saBadge.className = 'badge badge-green mono';
        }
        else {
            saBadge.textContent = `${hl.warmup_ready ? 'ARMED' : 'WARMING'} · ${slotsA} Slots`;
            saBadge.className = `badge ${hl.warmup_ready ? 'badge-blue' : ''} mono`;
        }
    }
    const leadRet = finiteNumber(hl.lead_15m_ret_pct);
    setText('sa-lead-ret', leadRet !== null
        ? `${leadRet >= 0 ? '+' : ''}${leadRet.toFixed(2)}% (${hl.lead_synced ? 'BTC+SOL Synced' : 'Divergent'})`
        : '—');
    setText('sa-zlead-val', zLead !== null ? `${Math.abs(zLead).toFixed(2)}σ / 2.20σ (${zLead >= 0 ? '+' : '−'})` : '— / 2.20σ');
    const zBar = document.getElementById('sa-zlead-bar');
    if (zBar && zLead === null)
        zBar.style.width = '0%';
    if (zBar && zLead !== null) {
        const zPct = Math.min(100, (Math.abs(zLead) / 2.2) * 100);
        zBar.style.width = `${zPct.toFixed(1)}%`;
        zBar.style.background = Math.abs(zLead) >= 2.2 ? 'var(--green)' : 'var(--blue)';
    }
    setText('sa-vol-val', volRatio !== null ? `${volRatio.toFixed(2)}x / 1.80x · ${eligA} Followers` : '— / 1.80x');
    const vBar = document.getElementById('sa-vol-bar');
    if (vBar && volRatio === null)
        vBar.style.width = '0%';
    if (vBar && volRatio !== null) {
        const vPct = Math.min(100, (volRatio / 1.8) * 100);
        vBar.style.width = `${vPct.toFixed(1)}%`;
        vBar.style.background = volRatio >= 1.8 ? 'var(--green)' : 'var(--blue)';
    }
    // Sleeve B card
    const sbBadge = document.getElementById('sleeve-b-badge');
    const isBActive = hl.utc_session_phase?.startsWith('ACTIVE');
    const eligibleB = listed.filter(c => c.sleeve_b_eligible);
    if (sbBadge) {
        const state = !hl.warmup_ready ? 'WARMING' : !isBActive ? 'STANDBY'
            : !eligibleB.length ? 'NO ELIGIBLE MARKETS' : 'ARMED';
        sbBadge.textContent = `${state} · ${slotsB} Slots`;
        sbBadge.className = `badge ${state === 'ARMED' ? 'badge-green' : 'badge-amber'} mono`;
    }
    setText('sb-session-phase', hl.utc_session_phase || 'Waiting for session');
    setText('sb-elig-count', `${eligibleB.length} / ${total} Perps`);
    const closest = eligibleB
        .filter(c => nearestBand(c))
        .sort((a, b) => closestBandGapBps(a) - closestBandGapBps(b))[0];
    const band = closest && nearestBand(closest);
    if (band) {
        const distance = band.gap >= 0 ? '+' + band.gap.toFixed(0) + 'bp past' : band.gap.toFixed(0) + 'bp to';
        setText('sb-closest-watch', `${closest.coin} (${distance} ${band.side})`);
    }
    else {
        setText('sb-closest-watch', hl.warmup_ready && !eligibleB.length ? 'No eligible markets' : 'Warming bands…');
    }
    // Sleeve C card (15m Shooting-Star Climax Fade + R0.3x Rollover Count)
    const scBadge = document.getElementById('sleeve-c-badge');
    const openC = hl.sleeve_c_open_slots ?? 0;
    const eligC = listed.filter(c => c.sleeve_c_eligible);
    const hotC = eligC.filter((c) => (finiteNumber(c.z_ema24) ?? 0) >= 0.85);
    if (scBadge) {
        if (openC > 0) {
            scBadge.textContent = `SHORT ACTIVE · ${slotsC}`;
            scBadge.className = 'badge badge-red mono';
        }
        else if (hl.warmup_ready && !eligC.length) {
            scBadge.textContent = `NO ELIGIBLE MARKETS · ${slotsC} Slot`;
            scBadge.className = 'badge badge-amber mono';
        }
        else if (hl.warmup_ready && hotC.length > 0) {
            scBadge.textContent = `${hotC.length} OVEREXT · ${slotsC}`;
            scBadge.className = 'badge badge-amber mono';
        }
        else {
            scBadge.textContent = `${hl.warmup_ready ? 'ARMED 24/7' : 'WARMING'} · ${slotsC} Slot`;
            scBadge.className = `badge ${hl.warmup_ready ? 'badge-blue' : ''} mono`;
        }
    }
    setText('sc-elig-count', `${eligC.length} Elig · ${hotC.length} ≥ 0.85σ`);
    const topZCoin = eligC
        .filter((c) => finiteNumber(c.z_ema24) !== null)
        .sort((a, b) => (finiteNumber(b.z_ema24) ?? 0) - (finiteNumber(a.z_ema24) ?? 0))[0];
    setText('sc-top-zup', topZCoin && finiteNumber(topZCoin.z_ema24) !== null
        ? `${topZCoin.coin} (${Number(topZCoin.z_ema24).toFixed(2)} / 0.85)`
        : '— / 0.85');
    const rollDamped = listed.filter((c) => (c.trend_15m === 'BULL' || c.trend_15m === 'BEAR') &&
        (finiteNumber(c.ema_acc_10h_bps) ?? 0) < -42.0);
    setText('sc-roll-count', rollDamped.length > 0
        ? `${rollDamped.length} Active (${rollDamped.slice(0, 2).map((c) => c.coin).join(', ')})`
        : `0 / ${total} Damped`);
    renderLegs(listed);
    renderHlScannerRows(coins);
}
function renderTradeBlotterRows(allReversedTrades) {
    const filtered = currentTradeFilter === 'EXITS'
        ? allReversedTrades.filter((t) => !isEntryEvent(t.action))
        : currentTradeFilter === 'ENTRIES'
            ? allReversedTrades.filter((t) => isEntryEvent(t.action))
            : allReversedTrades;
    setText('tab-trade-cnt', String(filtered.length));
    const trades = filtered.slice(0, 40);
    const tradesTbody = document.getElementById('trades-tbody');
    if (!tradesTbody)
        return;
    const rows = trades.length
        ? trades
            .map((t) => {
            const isBuy = isEntryEvent(t.action);
            const tradeNet = finiteNumber(t.diagnostics?.position_realized_pnl_usd) ?? finiteNumber(t.round_trip_pnl_usd);
            const pnlNum = isPartialExit(t.action) ? finiteNumber(t.realized_pnl_usd) : tradeNet ?? finiteNumber(t.realized_pnl_usd);
            const actBadge = isBuy
                ? 'badge-blue'
                : (pnlNum ?? 0) >= 0
                    ? 'badge-green'
                    : 'badge-red';
            const rp = isBuy
                ? '—'
                : t.realized_pnl_usd != null
                    ? fmtUsd(t.realized_pnl_usd, true)
                    : '-';
            const rpClass = isBuy || t.realized_pnl_usd == null
                ? ''
                : Number(t.realized_pnl_usd) >= 0
                    ? 'pos'
                    : 'neg';
            const netRoundTripSub = !isBuy && !isPartialExit(t.action) && tradeNet !== null &&
                t.realized_pnl_usd != null &&
                Math.abs(tradeNet - t.realized_pnl_usd) >= 0.005
                ? `<br><small class="${tradeNet >= 0 ? 'pos' : 'neg'}">Net ${fmtUsd(tradeNet, true)}</small>`
                : '';
            const fp = t.fee_paid_usd != null ? fmtUsd(-t.fee_paid_usd, true) : '—';
            const asset = t.symbol || t.coin || '-';
            const tSide = t.side || t.diagnostics?.side;
            const assetHtml = renderTokenLink({
                symbol: asset,
                chain: t.chain,
                side: tSide,
                poolAddress: t.pool_address,
                tokenAddress: t.token_address,
                entryPx: t.entry_px_usd,
                timestamp: t.timestamp,
            });
            const holdStr = t.hold_seconds != null ? fmtDuration(Number(t.hold_seconds)) : isBuy ? 'Entry' : '—';
            const perp = t.action?.startsWith('HL_PERP_') || t.chain === 'hyperliquid';
            const actLabel = formatActionLabel(t.action, pnlNum, tSide);
            const entryTimeTag = t.entry_timestamp ? ` (${fmtShortUtc(t.entry_timestamp)})` : '';
            const isShortT = tSide === 'SHORT' || t.action === 'HL_PERP_SHORT_OPEN';
            const entryRef = !isBuy && t.entry_px_usd != null
                ? `${isShortT ? 'Shorted' : 'Buy In'}: ${escapeHtml(fmtPx(t.entry_px_usd))}${escapeHtml(entryTimeTag)} → `
                : '';
            const detailStr = (perp ? escapeHtml(perpTradeDetail(t)) : isBuy
                ? `${isShortT ? 'Shorted' : 'Bought'} ${fmtUsd(t.bullet_usd || 0)} @ ${escapeHtml(fmtPx(t.entry_px_usd))} · Score ${escapeHtml(t.impulse_score ?? '-')}`
                : t.proceeds_usd != null
                    ? `${entryRef}${isShortT ? 'Covered' : 'Sold'} for ${fmtUsd(t.proceeds_usd)} (${escapeHtml(fmtShortUtc(t.timestamp))})`
                    : '') + (t.reason ? ` · ${escapeHtml(t.reason)}` : '');
            const diagnosticParts = executionMetrics(t);
            const diagnostics = t.diagnostics;
            if (diagnostics) {
                const age = diagnostics.quote_age_seconds;
                if (typeof age === 'number' && Number.isFinite(age) && age >= 0) {
                    diagnosticParts.push(`Quote ${age.toFixed(2)}s old`);
                }
                const source = diagnostics.quote_source;
                if (source) {
                    diagnosticParts.push(source === 'HYPERLIQUID_L2_BOOK'
                        ? 'Hyperliquid L2'
                        : source === 'HYPERLIQUID_USER_FILLS'
                            ? 'Exchange fills'
                            : source === 'YELLOWSTONE_TRANSACTION'
                                ? 'Geyser transaction'
                                : source === 'SOLANA_RPC_SNAPSHOT'
                                    ? 'Solana RPC'
                                    : source);
                }
                const slot = diagnostics.quote_slot;
                if (Number.isSafeInteger(slot) && slot > 0)
                    diagnosticParts.push(`slot ${slot}`);
                const swapFee = diagnostics.trade_fee_bps;
                if (typeof swapFee === 'number' &&
                    Number.isFinite(swapFee) &&
                    swapFee >= 0 &&
                    swapFee < 10_000) {
                    const feeLabel = !perp ? 'Modeled swap fee' : source === 'HYPERLIQUID_USER_FILLS'
                        ? 'Exchange fee' : 'Modeled execution fee';
                    diagnosticParts.push(`${feeLabel} ${swapFee.toFixed(2)} bps`);
                }
                const economics = diagnostics.entry_economics;
                if (economics &&
                    Number.isFinite(economics.modeled_stop_loss_usd) &&
                    Number.isFinite(economics.modeled_profit_floor_pnl_usd)) {
                    diagnosticParts.push(perp
                        ? `Estimated stop loss ${fmtUsd(economics.modeled_stop_loss_usd)} before gaps`
                        : `Entry estimate: stop loss ${fmtUsd(economics.modeled_stop_loss_usd)}; net at +1.7% floor ${fmtUsd(economics.modeled_profit_floor_pnl_usd, true)} (before gaps)`);
                }
                if (diagnostics.security_check?.verdict) {
                    diagnosticParts.push(`Security: ${diagnostics.security_check.verdict}`);
                }
            }
            const diagnosticHtml = diagnosticParts.length
                ? `<br><small style="color:var(--muted);">${escapeHtml(diagnosticParts.join(' · '))}</small>`
                : '';
            return `<tr>
      <td class="mono">${escapeHtml((t.timestamp || '').replace('T', ' ').replace('Z', ''))}</td>
      <td class="mono">${assetHtml}</td>
      <td><span class="badge ${actBadge} mono">${escapeHtml(actLabel)}</span></td>
      <td class="mono">${detailStr}${diagnosticHtml}</td>
      <td class="mono num">${holdStr}</td>
      <td class="mono num neg">${fp}</td>
      <td class="mono num ${rpClass}"><b>${rp}</b>${netRoundTripSub}</td>
    </tr>`;
        })
            .join('')
        : '<tr><td colspan="7" class="empty-row">No execution events match the selected blotter filter</td></tr>';
    updateMarkup(tradesTbody, rows);
}
export function applySnapshot(d) {
    if (!d || typeof d !== 'object' || d.error) {
        throw new Error('Snapshot unavailable');
    }
    setMarketNetwork(d.hl_live_execution?.mainnet !== false);
    const initialCapital = Number(d.initial_capital_usd ?? 10000);
    const b = d.balances || {};
    const hft = d.strategy_pods?.find(pod => pod.pod_id === 'HFT_ENGINE');
    const combUpnl = finiteNumber(d.unrealized_hft_pnl_usd) ?? finiteNumber(hft?.unrealized_pnl_usd);
    const combRpnl = finiteNumber(b.realized_pnl_usd) ?? finiteNumber(hft?.realized_pnl_usd);
    const cashUsd = finiteNumber(b.hft_cash_usd);
    const invested = finiteNumber(b.hft_invested_usd);
    const reserve = finiteNumber(b.profit_reserve_usd);
    let tradingPnl = finiteNumber(d.trading_net_pnl_usd) ?? finiteNumber(hft?.net_pnl_usd);
    if (tradingPnl === null && combRpnl !== null && combUpnl !== null) {
        tradingPnl = finiteNumber(combRpnl + combUpnl);
    }
    let tradingEquity = finiteNumber(d.trading_equity_usd);
    const podEquity = finiteNumber(hft?.current_equity_usd);
    if (tradingEquity === null && podEquity !== null && reserve !== null) {
        tradingEquity = finiteNumber(podEquity + reserve);
    }
    if (tradingEquity === null && cashUsd !== null && invested !== null && combUpnl !== null && reserve !== null) {
        tradingEquity = finiteNumber(cashUsd + invested + combUpnl + reserve);
    }
    setChartContext({ initialCapital });
    const execution = d.hl_live_execution;
    const live = d.mode === 'LIVE' || execution?.active_mode === 'LIVE';
    const balance = currentBalance(execution);
    const network = execution?.mainnet === true ? 'Mainnet' : execution?.mainnet === false ? 'Testnet' : 'Exchange';
    const capFmt = fmtUsd(initialCapital).replace(/\.00$/, '');
    setText('chart-benchmark-title', (live ? network + ' balance' : 'Equity curve') + ' · ' + capFmt + ' base');
    setText('chart-source', live ? 'Exchange' : 'Recorded equity');
    if (d.version) {
        setText('version-badge', `v${String(d.version)}`);
    }
    if (d.hl_live_execution)
        showExecution(d.hl_live_execution);
    const hl = d.hl_telemetry || null;
    setText('live-feed-depth', depthCoverage(hl));
    const isHlPerpMode = hl !== null || String(d.architecture || '').includes('Hyperliquid Perp CLOB');
    const sc = d.quant_scorecard;
    setText('sc-activity-label', isHlPerpMode ? 'Completed trades' : 'Wave TP hit rate');
    if (sc &&
        Number.isFinite(sc.net_profit_factor) &&
        Number.isFinite(sc.win_rate_pct) &&
        Number.isFinite(sc.payoff_ratio) &&
        Number.isFinite(sc.completed_round_trips) &&
        (isHlPerpMode || Number.isFinite(sc.wave_tp_hit_rate_pct)) &&
        Number.isFinite(sc.max_drawdown_pct) &&
        Number.isFinite(sc.ema_tick_latency_us)) {
        setText('sc-pf', `${sc.net_profit_factor.toFixed(2)}x`);
        setText('sc-wr', `${sc.win_rate_pct.toFixed(1)}% · ${sc.winning_exits} / ${sc.losing_exits}`);
        setText('sc-payoff', `+${fmtUsd(sc.avg_win_usd)} / -${fmtUsd(Math.abs(sc.avg_loss_usd))} (${sc.payoff_ratio.toFixed(2)}x)`);
        setText('sc-wavetp', isHlPerpMode ? `${sc.completed_round_trips} round trip${sc.completed_round_trips === 1 ? '' : 's'}`
            : `${sc.wave_tp_hit_rate_pct.toFixed(1)}% · ${sc.wave_tp_hits} / ${sc.completed_round_trips}`);
        setText('sc-feedrag', typeof sc.fee_drag_pct === 'number' && Number.isFinite(sc.fee_drag_pct)
            ? `${sc.fee_drag_pct.toFixed(0)}%` : 'N/A');
        setText('sc-dd', `-${fmtUsd(Math.abs(sc.max_drawdown_usd))} (${sc.max_drawdown_pct.toFixed(2)}%) · ${sc.ema_tick_latency_us.toFixed(2)} µs`);
    }
    else {
        for (const id of ['pf', 'wr', 'payoff', 'wavetp', 'feedrag', 'dd'])
            setText(`sc-${id}`, '—');
    }
    setText('equity-card-label', live
        ? network + (execution?.account_mode === 'UNIFIED' ? ' · Unified USDC' : ' account value') : 'Trading equity');
    setText('pnl-base-label', live ? 'Ledger trading PnL' : 'Net trading PnL');
    setText('kpi-equity', knownUsd(live ? balance?.value_usd ?? null : tradingEquity));
    setText('kpi-pnl', live
        ? balance ? 'Available ' + knownUsd(finiteNumber(execution?.exchange_withdrawable_usd)) : 'Waiting for exchange sync'
        : `Cash ${knownUsd(cashUsd)} · Reserved ${knownUsd(reserve)}`);
    setText('kpi-reported-total', live
        ? `Trading ledger ${knownUsd(tradingEquity)} · excludes modeled sweep`
        : `Reported total ${knownUsd(finiteNumber(d.total_equity_usd))} · includes modeled sweep`);
    const desk = computeDeskNumbers(d);
    setText('kpi-buying-power', desk.buyingPowerUsd !== null
        ? `Buying Power ${fmtUsd(desk.buyingPowerUsd)} (${desk.isoMaxLeverage.toFixed(2)}x) · Margin ${desk.marginUtilPct !== null ? `${desk.marginUtilPct.toFixed(1)}%` : '0.0%'}`
        : 'Buying Power —');
    // Daily target and high-water drawdown buffer.
    setText('kpi-daily-label', desk.dailyPnlEstimated && desk.todayUtcPnlUsd !== null
        ? 'Today UTC est. · 1% target' : 'Today UTC · 1% target');
    const dailyEl = document.getElementById('kpi-daily-val');
    if (dailyEl) {
        if (desk.todayUtcPnlUsd !== null && desk.dailyTargetUsd !== null) {
            dailyEl.textContent = `${fmtUsd(desk.todayUtcPnlUsd, true)} / ${fmtUsd(desk.dailyTargetUsd, true)}`;
            dailyEl.className = `kpi-val mono ${desk.todayUtcPnlUsd > 0 ? 'pos' : desk.todayUtcPnlUsd < 0 ? 'neg' : ''}`.trim();
        }
        else {
            dailyEl.textContent = '—';
            dailyEl.className = 'kpi-val mono';
        }
    }
    const dailyBar = document.getElementById('kpi-daily-bar');
    if (dailyBar) {
        const prog = desk.dailyTargetProgressPct ?? 0;
        dailyBar.style.width = `${Math.max(0, Math.min(100, prog)).toFixed(1)}%`;
        dailyBar.style.background = prog >= 100 ? 'var(--green)' : prog < 0 ? 'var(--red)' : 'var(--blue)';
    }
    setText('kpi-24h-delta', desk.rolling24hDeltaUsd !== null
        ? `24h total Δ ${fmtUsd(desk.rolling24hDeltaUsd, true)} · Goal ${desk.dailyTargetProgressPct !== null ? `${desk.dailyTargetProgressPct.toFixed(1)}%` : '—'}`
        : '24h total Δ —');
    const reference = desk.guardReferenceUsd === null ? ''
        : (desk.guardReferenceUsd === desk.peakTradingEquityUsd ? 'Peak ' : 'Reference ') + fmtUsd(desk.guardReferenceUsd);
    setText('kpi-dd-buffer', d.hl_telemetry?.dd_guard_active
        ? `DD guard active · Down to 0.75×${reference ? ' · Est. ' + reference : ''}`
        : desk.ddBufferUsd !== null && desk.peakTradingEquityUsd !== null
            ? `Est. 0.94x Guard Buffer ${fmtUsd(desk.ddBufferUsd)} · ${reference}`
            : '0.94x Guard Buffer —');
    const alphaEl = document.getElementById('kpi-alpha');
    if (alphaEl) {
        const capital = finiteNumber(d.initial_capital_usd);
        const pct = tradingPnl !== null && capital !== null && capital > 0 ? tradingPnl / capital * 100 : null;
        const percent = pct !== null && Number.isFinite(pct) ? ` (${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%)` : '';
        alphaEl.textContent = knownUsd(tradingPnl, true) + percent;
        alphaEl.className = 'kpi-val mono' + (tradingPnl === null ? '' : tradingPnl >= 0 ? ' pos' : ' neg');
    }
    setText('kpi-benchmark', `Realized ${knownUsd(combRpnl, true)} · Open ${knownUsd(combUpnl, true)}`);
    setText('kpi-trading-fees', `Retained fees ${knownUsd(finiteNumber(d.total_fees_paid_usd))}`);
    setText('kpi-modeled-accrual', live ? 'Transfers affect the balance curve.'
        : `Modeled carry accrual ${knownUsd(finiteNumber(b.accrued_yield_usd), true)}`);
    const executionStatus = document.getElementById('execution-status');
    if (executionStatus) {
        const blocked = d.execution_blocked_reason || d.persistence_error;
        executionStatus.hidden = !blocked;
        executionStatus.textContent = blocked ? `Trading blocked — ${blocked}. Showing the last durable portfolio.` : '';
    }
    const hfts = d.hft_positions || [];
    const sensor = d.cross_chain_sensor || {};
    const solImp = Number(sensor.sol_perp_3s_impulse_pct || 0);
    const solObi = Number(sensor.sol_perp_l2_obi || 0);
    const solMid = Number(sensor.sol_mid_px_usd || 0);
    latestCoins = hl?.coins ?? [];
    const listed = latestCoins.filter(c => !unavailableMarket(c));
    renderHlStrategyPanels(hl ?? {}, listed);
    const regBadge = document.getElementById('sensor-status-badge');
    if (regBadge) {
        if (isHlPerpMode && hl) {
            const btcStr = hl.btc_mid_px ? `BTC $${hl.btc_mid_px.toFixed(1)}` : 'BTC —';
            const solStr = solMid > 0 ? `SOL $${solMid.toFixed(2)}` : 'SOL —';
            const expected = (hl.total_universe_count ?? latestCoins.length) - (latestCoins.length - listed.length);
            if (!hl.warmup_ready) {
                regBadge.textContent = `Warming Candles (${hl.warm_5m_count ?? '—'}/${hl.total_universe_count ?? '—'}) · ${btcStr}`;
                regBadge.className = 'badge badge-blue mono';
            }
            else if (!expected || !Number.isFinite(hl.fresh_books_count)) {
                regBadge.textContent = 'Waiting for listed books';
                regBadge.className = 'badge badge-amber mono';
            }
            else if (hl.fresh_books_count < 3) {
                regBadge.textContent = `HL L2 Feed Stale (${hl.fresh_books_count}/${expected} fresh)`;
                regBadge.className = 'badge badge-red mono';
            }
            else if (hl.fresh_books_count < expected) {
                regBadge.textContent = `Partial feed · ${hl.fresh_books_count}/${expected} listed books fresh`;
                regBadge.className = 'badge badge-amber mono';
            }
            else {
                regBadge.textContent = `${hl.fresh_books_count}/${expected} Books Live · ${btcStr} · ${solStr}`;
                regBadge.className = 'badge badge-green mono';
            }
        }
        else if (isHlPerpMode) {
            const age = Date.now() / 1000 - Number(sensor.updated_at_epoch);
            if (!Number.isFinite(age) || age < -5.0 || age > 25.0) {
                regBadge.textContent = 'HL Perp feed connecting...';
                regBadge.className = 'badge badge-blue mono';
            }
            else {
                regBadge.textContent = `HL Perp Live · SOL $${solMid > 0 ? solMid.toFixed(2) : '—'} · OBI ${solObi >= 0 ? '+' : ''}${solObi.toFixed(2)}`;
                regBadge.className = 'badge badge-green mono';
            }
        }
        else {
            const age = Date.now() / 1000 - Number(sensor.updated_at_epoch);
            const window = sensor.impulse_window_seconds;
            if (!Number.isFinite(age) || age < -0.5 || age > 3.5) {
                regBadge.textContent = 'SOL sensor stale — entries blocked';
                regBadge.className = 'badge badge-red';
            }
            else if (typeof window !== 'number' || !Number.isFinite(window) || window < 3 || window > 4) {
                regBadge.textContent = 'SOL sensor warming up — entries blocked';
                regBadge.className = 'badge badge-blue';
            }
            else if (solImp <= -0.6 || solObi < -0.45) {
                regBadge.textContent = `SOL Veto (${solImp.toFixed(2)}% · OBI ${solObi.toFixed(2)})`;
                regBadge.className = 'badge badge-red';
            }
            else if (solImp <= -0.35 || solObi < -0.10) {
                regBadge.textContent = `SOL alignment — entries blocked (${solImp.toFixed(2)}% · OBI ${solObi.toFixed(2)})`;
                regBadge.className = 'badge badge-blue';
            }
            else {
                regBadge.textContent = `SOL $${solMid > 0 ? solMid.toFixed(2) : '—'} · OBI ${solObi >= 0 ? '+' : ''}${solObi.toFixed(2)}`;
                regBadge.className = 'badge badge-green';
            }
        }
    }
    const investedUsd = Number(b.hft_invested_usd || 0);
    setText('kpi-hft-eq', `${hfts.length} open · ${fmtUsd(investedUsd)}`);
    setText('kpi-hft-sub', `Open PnL ${knownUsd(combUpnl, true)} · ${desk.isoMaxLeverage.toFixed(2)}× max`);
    setText('kpi-exposure-sub', `Gross ${fmtUsd(desk.grossNotionalUsd)} · Net Δ ${fmtUsd(desk.netDeltaUsd, true)} · Eff Lev ${desk.effectiveLeverage !== null ? `${desk.effectiveLeverage.toFixed(2)}x` : '0.00x'} / ${desk.isoMaxLeverage.toFixed(2)}x`);
    // Populate 9-cell Open Positions Exposure & Risk Cockpit Strip
    setText('risk-gross', fmtUsd(desk.grossNotionalUsd));
    setText('risk-split', `${desk.longCount}L ${fmtCompactUsd(desk.longNotionalUsd) === '—' ? '$0' : fmtCompactUsd(desk.longNotionalUsd)} / ${desk.shortCount}S ${fmtCompactUsd(desk.shortNotionalUsd) === '—' ? '$0' : fmtCompactUsd(desk.shortNotionalUsd)}`);
    const setColoredText = (id, text, signVal) => {
        const el = document.getElementById(id);
        if (!el)
            return;
        el.textContent = text;
        el.className = `mono ${signVal === null || signVal === 0 ? '' : signVal > 0 ? 'pos' : 'neg'}`.trim();
    };
    setColoredText('risk-delta', fmtUsd(desk.netDeltaUsd, true), desk.netDeltaUsd);
    setText('risk-margin', `${knownUsd(desk.investedMarginUsd ?? investedUsd)} (${desk.marginUtilPct !== null ? `${desk.marginUtilPct.toFixed(1)}%` : '0.0%'})`);
    setColoredText('risk-stops', desk.totalRiskToStopUsd > 0 ? `-${fmtUsd(desk.totalRiskToStopUsd)}` : '$0.00', desk.totalRiskToStopUsd > 0 ? -1 : 0);
    setColoredText('risk-locked', desk.totalLockedProfitUsd > 0 ? fmtUsd(desk.totalLockedProfitUsd, true) : '$0.00', desk.totalLockedProfitUsd);
    setColoredText('risk-target', desk.totalRewardToTpUsd > 0 ? fmtUsd(desk.totalRewardToTpUsd, true) : '$0.00', desk.totalRewardToTpUsd);
    setColoredText('risk-funding', fmtUsd(desk.cumFundingUsd, true), desk.cumFundingUsd);
    setColoredText('risk-open', knownUsd(combUpnl ?? desk.openUpnl, true), combUpnl ?? desk.openUpnl);
    const flatWatchEl = document.getElementById('positions-flat-watch');
    if (flatWatchEl) {
        updateMarkup(flatWatchEl, renderFlatWatch(hl, hfts.length));
    }
    const eps = Number(d.ws_stream_telemetry?.events_per_second || 0);
    const procUs = (Number(d.ws_stream_telemetry?.last_tick_processing_ns || 0) / 1000).toFixed(2);
    const rttMs = Number(d.ws_stream_telemetry?.http_keepalive_latency_ms ??
        d.ws_stream_telemetry?.network_rtt_ms ??
        lastMeasuredRttMs ??
        0).toFixed(1);
    setText('kpi-sweep-eq', `${eps.toFixed(1)} ticks/s`);
    setText('kpi-spot-sub', `Rust: ${procUs} µs · RTT: ${rttMs} ms`);
    const enrichedTrades = enrichTradeHistory((d.trade_log || []).filter(isExecution));
    latestEnrichedTrades = enrichedTrades;
    setTickerHistory(enrichedTrades);
    const allTrades = enrichedTrades.slice().reverse();
    setText('tab-hft-cnt', String(hfts.length));
    const blotter = computeTradeBlotterStats(enrichedTrades);
    const roundTrips = sc && Number.isFinite(sc.completed_round_trips) ? sc.completed_round_trips : blotter.completedExits;
    setText('ledger-trips', `${roundTrips} ${roundTrips === 1 ? 'Exit' : 'Exits'} · ${blotter.entriesCount} ${blotter.entriesCount === 1 ? 'Open' : 'Opens'}`);
    setText('ledger-split', sc && Number.isFinite(sc.win_rate_pct)
        ? `${sc.winning_exits}W / ${sc.losing_exits}L (${sc.win_rate_pct.toFixed(1)}%)`
        : blotter.winRatePct !== null
            ? `${blotter.wins}W / ${blotter.losses}L (${blotter.winRatePct.toFixed(1)}%)`
            : '0W / 0L');
    const realLedgerVal = combRpnl ?? blotter.netRealizedUsd;
    const ledgerRealEl = document.getElementById('ledger-realized');
    if (ledgerRealEl) {
        ledgerRealEl.textContent = knownUsd(realLedgerVal, true);
        ledgerRealEl.className = `mono ${realLedgerVal === null || realLedgerVal === 0 ? '' : realLedgerVal > 0 ? 'pos' : 'neg'}`.trim();
    }
    const avgExitVal = blotter.avgNetPnlUsd ??
        (realLedgerVal !== null && roundTrips > 0 ? realLedgerVal / roundTrips : null);
    setText('ledger-avg', knownUsd(avgExitVal, true));
    setText('ledger-fees', knownUsd(finiteNumber(d.total_fees_paid_usd) ?? blotter.totalFeesUsd));
    setText('ledger-hold', blotter.avgHoldSec !== null ? fmtDuration(blotter.avgHoldSec) : '—');
    const history = d.equity_history || [];
    const chartSnapshot = JSON.stringify([initialCapital, live, balance, history]);
    if (chartSnapshot !== lastChartSnapshot) {
        const hist = live ? balanceSeries(history, balance, initialCapital) : history;
        setRawEquityHistory(hist);
        renderChart(hist);
        lastChartSnapshot = chartSnapshot;
    }
    const posEl = document.getElementById('overview-hft-tbody');
    if (posEl)
        updateMarkup(posEl, renderPositionRows(hfts, tradingEquity, renderTokenLink));
    renderTradeBlotterRows(allTrades);
    setText('hft-refresh-status', `Updated ${new Date().toLocaleTimeString()} local`);
}
async function logout() {
    try {
        await fetch('/api/logout', { method: 'POST', credentials: 'same-origin' });
    }
    catch {
        // ignore network error
    }
    window.location.reload();
}
async function doLogin(e) {
    e.preventDefault();
    const uEl = document.getElementById('u');
    const pEl = document.getElementById('p');
    const errEl = document.getElementById('err');
    const u = (uEl?.value || '').trim();
    const p = pEl?.value || '';
    try {
        const r = await fetch('/api/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username: u, password: p }),
            credentials: 'same-origin',
        });
        if (r.ok) {
            window.location.assign('/');
            return;
        }
    }
    catch {
        // ignore network error
    }
    if (errEl) {
        errEl.style.display = 'block';
    }
}
function initDashboard() {
    if (typeof window !== 'undefined') {
        window.setChartRange = setChartRange;
        window.setScannerFilter = setScannerFilter;
        window.setTradeFilter = setTradeFilter;
        window.logout = logout;
        window.doLogin = doLogin;
        window.openTickerModal = openTickerModal;
        window.closeTickerModal = closeTickerModal;
        window.setModalTimeframe = setModalTimeframe;
        window.zoomModalChart = zoomModalChart;
        window.panModalChart = panModalChart;
        window.resetModalZoom = resetModalZoom;
    }
    if (typeof document !== 'undefined' && document.getElementById('chart-box')) {
        bindChartEvents();
        bindExecution();
        const feed = new DashboardFeed((snapshot, rttMs) => {
            lastMeasuredRttMs = rttMs;
            applySnapshot(snapshot);
        });
        void feed.tick();
        const timer = setInterval(() => void feed.tick(), 1000);
        timer?.unref?.();
    }
}
initDashboard();
//# sourceMappingURL=app.js.map