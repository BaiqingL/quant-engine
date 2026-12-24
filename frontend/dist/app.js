import { escapeHtml } from './html.js';
import { enrichTradeHistory, matchesMarket, exitMarkPrice } from './trades.js';
import { computeDeskNumbers, computeTradeBlotterStats, isEntryEvent, renderFlatWatch, renderPositionRows, } from './positions.js';
import { bindChartEvents, fmtUsd, renderChart, setChartContext, setChartRange, setRawEquityHistory, } from './chart.js';
let dashboardSocket = null;
let reconnectTimer = null;
let refreshInFlight = false;
let lastChartSnapshot = null;
let lastMeasuredRttMs = null;
let latestEnrichedTrades = [];
let latestHlTelemetry = null;
let currentScannerFilter = 'ALL';
let currentTradeFilter = 'ALL';
export function setTradeFilter(filter, btn) {
    currentTradeFilter = filter;
    if (btn && btn.parentElement) {
        btn.parentElement.querySelectorAll('.range-pill').forEach((el) => el.classList.remove('active'));
        btn.classList.add('active');
    }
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
    const s = Math.max(0, Math.floor(Number(sec ?? 0)));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${m}:${r < 10 ? '0' : ''}${r}`;
}
export function setScannerFilter(filter, btn) {
    currentScannerFilter = filter;
    if (btn && btn.parentElement) {
        const siblings = btn.parentElement.querySelectorAll('.range-pill');
        siblings.forEach((el) => el.classList.remove('active'));
        btn.classList.add('active');
    }
    if (latestHlTelemetry) {
        renderHlScannerRows(latestHlTelemetry);
    }
}
function formatActionLabel(action, pnl, side) {
    const a = String(action || '').toUpperCase();
    if (a === 'HL_PERP_LONG_OPEN')
        return 'LONG OPEN';
    if (a === 'HL_PERP_SHORT_OPEN')
        return 'SHORT OPEN';
    if (isHftEntry(a))
        return 'BUY IN';
    if (a === 'HL_PERP_EXIT') {
        const sTag = side ? `${String(side).toUpperCase()} ` : '';
        if (pnl != null && Number(pnl) >= 0)
            return `${sTag}EXIT (PROFIT)`;
        if (pnl != null && Number(pnl) < 0)
            return `${sTag}EXIT (STOP)`;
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
function setText(id, text) {
    const el = document.getElementById(id);
    if (el)
        el.textContent = text;
}
function finiteNumber(value) {
    return typeof value === 'number' && Number.isFinite(value) ? value : null;
}
function knownUsd(value, signed = false) {
    return value === null ? '—' : fmtUsd(value, signed);
}
function isHftEntry(action) {
    const a = String(action || '').toUpperCase();
    return (a.includes('BUY') ||
        a.endsWith('_LONG') ||
        a.endsWith('_SHORT') ||
        a.endsWith('_OPEN') ||
        a.endsWith('_ENTRY'));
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
function fmtPx(px) {
    const n = Number(px ?? 0);
    if (!Number.isFinite(n) || n <= 0)
        return '—';
    if (n >= 1)
        return `$${n.toFixed(4)}`;
    if (n >= 0.01)
        return `$${n.toFixed(6)}`;
    return `$${n.toFixed(7)}`;
}
function renderTokenLink(meta) {
    const sym = (meta.symbol || '').trim();
    if (!sym || sym === '-')
        return '<b>-</b>';
    const target = (meta.poolAddress || meta.tokenAddress || '').trim();
    const isHl = meta.chain === 'hyperliquid' ||
        target.startsWith('HL_PERP:') ||
        target.startsWith('HL:');
    const href = isHl
        ? `https://app.hyperliquid.xyz/trade/${encodeURIComponent(sym)}`
        : target
            ? `https://dexscreener.com/solana/${encodeURIComponent(target)}`
            : `https://dexscreener.com/solana?q=${encodeURIComponent(sym)}`;
    const entryStr = meta.entryPx && meta.entryPx > 0 ? String(meta.entryPx) : '';
    const curStr = meta.currentPx && meta.currentPx > 0 ? String(meta.currentPx) : '';
    const tpStr = meta.tpPx && meta.tpPx > 0 ? String(meta.tpPx) : '';
    const slStr = meta.slPx && meta.slPx > 0 ? String(meta.slPx) : '';
    const sideStr = (meta.side || '').toUpperCase();
    const sideBadge = sideStr === 'SHORT'
        ? ' <span class="badge badge-red" style="font-size:10px;padding:1px 5px;">SHORT</span>'
        : sideStr === 'LONG'
            ? ' <span class="badge badge-green" style="font-size:10px;padding:1px 5px;">LONG</span>'
            : '';
    const titleHint = entryStr
        ? `Click to view ${sym} chart with Entry @ ${fmtPx(entryStr)}`
        : `Click to view ${sym} market ticker`;
    return `<a class="token-link" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(titleHint)}" data-sym="${escapeHtml(sym)}" data-chain="${escapeHtml(isHl ? 'hyperliquid' : meta.chain || '')}" data-side="${escapeHtml(sideStr)}" data-pool="${escapeHtml(meta.poolAddress || '')}" data-token="${escapeHtml(meta.tokenAddress || '')}" data-entry="${escapeHtml(entryStr)}" data-cur="${escapeHtml(curStr)}" data-tp="${escapeHtml(tpStr)}" data-sl="${escapeHtml(slStr)}" data-ts="${escapeHtml(meta.timestamp || '')}" ${target ? 'onclick="if(!event.metaKey&&!event.ctrlKey){event.preventDefault();openTickerModal(this.dataset);}"' : ''}><b>${escapeHtml(sym)}</b><span class="token-link-arrow">↗</span></a>${sideBadge}`;
}
function fmtShortUtc(ts) {
    if (!ts)
        return '';
    const clean = String(ts).replace('T', ' ').replace('Z', '');
    return clean.length >= 19 ? `${clean.slice(5, 19)} UTC` : `${clean} UTC`;
}
export function getExecutionMarkersForMarket(token, pool, fallbackEntryPx, fallbackEntryEpoch) {
    const markers = [];
    for (const t of latestEnrichedTrades) {
        if (!matchesMarket(t, token, pool))
            continue;
        const ep = t.timestamp ? Date.parse(t.timestamp) / 1000 : 0;
        if (!Number.isFinite(ep) || ep <= 0)
            continue;
        const timeTag = fmtShortUtc(t.timestamp);
        const isBuy = isHftEntry(t.action);
        if (isBuy) {
            const bPx = Number(t.entry_px_usd || 0);
            const bullet = Number(t.bullet_usd || 0);
            const isShortEntry = t.action === 'HL_PERP_SHORT_OPEN' || t.side === 'SHORT';
            const entryVerb = isShortEntry
                ? 'SHORT'
                : t.action === 'HL_PERP_LONG_OPEN'
                    ? 'LONG'
                    : 'BUY IN';
            if (bPx > 0) {
                markers.push({
                    epochSec: ep,
                    price: bPx,
                    isBuy: !isShortEntry,
                    label: `${entryVerb} ${fmtUsd(bullet)} @ ${fmtPx(bPx)} (${timeTag})`,
                    subLabel: timeTag,
                    color: isShortEntry ? '#f59e0b' : '#3b82f6',
                });
            }
        }
        else {
            if (!t.action?.includes('WAVE_TP') && !t.action?.includes('EXIT') && !t.action?.includes('EJECT'))
                continue;
            const isWave = String(t.action || '').includes('WAVE_TP');
            const sellPx = exitMarkPrice(t);
            const pnl = Number(t.realized_pnl_usd || 0);
            const isShortExit = t.side === 'SHORT' || t.diagnostics?.side === 'SHORT';
            const exitVerb = isWave ? 'SELL 60% TP' : isShortExit ? 'COVER EXIT' : 'SELL EXIT';
            if (sellPx !== null) {
                markers.push({
                    epochSec: ep,
                    price: sellPx,
                    isBuy: isShortExit,
                    label: `${exitVerb} (${fmtUsd(pnl, true)}) @ ${fmtPx(sellPx)} (${timeTag})`,
                    subLabel: timeTag,
                    color: pnl >= 0 ? '#10b981' : '#f43f5e',
                });
            }
        }
    }
    if (!markers.length && fallbackEntryPx > 0 && Number.isFinite(fallbackEntryEpoch) && fallbackEntryEpoch > 0) {
        const fallbackTag = fallbackEntryEpoch
            ? fmtShortUtc(new Date(fallbackEntryEpoch * 1000).toISOString())
            : 'Open';
        markers.push({
            epochSec: fallbackEntryEpoch,
            price: fallbackEntryPx,
            isBuy: true,
            label: `BUY IN @ ${fmtPx(fallbackEntryPx)} (${fallbackTag})`,
            subLabel: fallbackTag,
            color: '#3b82f6',
        });
    }
    return markers;
}
function renderEntryBarrierSvg(entryPx, curPx, tpPx, slPx, candles, markers) {
    if (candles.length >= 2) {
        const step = Math.max(1, candles[1][0] - candles[0][0]);
        markers = markers.filter(m => m.epochSec >= candles[0][0]
            && m.epochSec < candles[candles.length - 1][0] + step);
    }
    const w = 1050;
    const h = 500;
    const padL = 18;
    const padR = 235;
    const padT = 26;
    const padB = 36;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;
    const volH = Math.round(plotH * 0.18);
    const prices = [];
    if (entryPx > 0)
        prices.push(entryPx);
    if (curPx > 0)
        prices.push(curPx);
    if (tpPx > 0)
        prices.push(tpPx);
    if (slPx > 0)
        prices.push(slPx);
    for (const m of markers) {
        if (m.price > 0)
            prices.push(m.price);
    }
    for (const c of candles) {
        if (c[2] > 0)
            prices.push(c[2]);
        if (c[3] > 0)
            prices.push(c[3]);
    }
    if (!prices.length) {
        return '<div style="color:#a1a1aa;padding:210px 0;text-align:center;">Loading live market candles...</div>';
    }
    const minP = Math.min(...prices);
    const maxP = Math.max(...prices);
    const span = Math.max((maxP - minP) * 1.32, (entryPx || minP) * 0.045, 1e-9);
    const midP = (minP + maxP) * 0.5;
    const lo = Math.max(0, midP - span * 0.5);
    const hi = midP + span * 0.5;
    const toY = (p) => padT + plotH - ((p - lo) / Math.max(hi - lo, 1e-12)) * plotH;
    let gridHtml = '';
    for (let g = 0; g <= 5; g++) {
        const frac = g / 5;
        const gy = padT + frac * plotH;
        const gPrice = hi - frac * (hi - lo);
        gridHtml += `
      <line x1="${padL}" y1="${gy.toFixed(1)}" x2="${w - padR}" y2="${gy.toFixed(1)}" stroke="#18181b" stroke-width="1" />
      <text x="${w - padR + 8}" y="${(gy + 3.5).toFixed(1)}" fill="#52525b" font-size="10.5" font-family="JetBrains Mono, monospace">${escapeHtml(fmtPx(gPrice))}</text>`;
    }
    let candlesHtml = '';
    let emaHtml = '';
    let xAxisHtml = '';
    let markersHtml = '';
    if (candles.length >= 2) {
        const xStep = plotW / (candles.length - 1);
        const bodyW = Math.max(3.5, Math.min(11, xStep * 0.62));
        const maxVol = Math.max(...candles.map((c) => Number(c[5] || 0)), 1);
        // Compute EMA-9 technical indicator line across candles
        const emaPts = [];
        let emaVal = candles[0][4];
        const kEma = 2 / (9 + 1);
        candles.forEach((c, i) => {
            emaVal = i === 0 ? c[4] : c[4] * kEma + emaVal * (1 - kEma);
            emaPts.push(`${(padL + i * xStep).toFixed(1)},${toY(emaVal).toFixed(1)}`);
        });
        emaHtml = `<polyline fill="none" stroke="#f59e0b" stroke-width="1.5" opacity="0.75" points="${emaPts.join(' ')}" />`;
        candlesHtml = candles
            .map((c, i) => {
            const cx = padL + i * xStep;
            const oY = toY(c[1]);
            const hY = toY(c[2]);
            const lY = toY(c[3]);
            const cY = toY(c[4]);
            const isUp = c[4] >= c[1];
            const col = isUp ? '#10b981' : '#f43f5e';
            const topY = Math.min(oY, cY);
            const bh = Math.max(2, Math.abs(cY - oY));
            const vol = Number(c[5] || 0);
            const vh = Math.max(1, (vol / maxVol) * volH);
            const vy = padT + plotH - vh;
            return `<rect x="${(cx - bodyW * 0.5).toFixed(1)}" y="${vy.toFixed(1)}" width="${bodyW.toFixed(1)}" height="${vh.toFixed(1)}" fill="${col}" opacity="0.16" />
          <line x1="${cx.toFixed(1)}" y1="${hY.toFixed(1)}" x2="${cx.toFixed(1)}" y2="${lY.toFixed(1)}" stroke="${col}" stroke-width="1.3" opacity="0.9" />
          <rect x="${(cx - bodyW * 0.5).toFixed(1)}" y="${topY.toFixed(1)}" width="${bodyW.toFixed(1)}" height="${bh.toFixed(1)}" fill="${col}" rx="1" />`;
        })
            .join('');
        const tickCount = Math.min(candles.length, 6);
        for (let t = 0; t < tickCount; t++) {
            const idx = Math.round((t / Math.max(tickCount - 1, 1)) * (candles.length - 1));
            const tx = padL + idx * xStep;
            const anchor = t === 0 ? 'start' : t === tickCount - 1 ? 'end' : 'middle';
            const iso = new Date(candles[idx][0] * 1000).toISOString();
            const tsStr = `${iso.slice(5, 10)} ${iso.slice(11, 16)} UTC`;
            xAxisHtml += `<text x="${tx.toFixed(1)}" y="${h - 10}" text-anchor="${anchor}" fill="#a1a1aa" font-size="11" font-family="JetBrains Mono, monospace">${escapeHtml(tsStr)}</text>`;
        }
        const barStepSec = candles.length >= 2 ? Math.max(60, Math.abs(candles[1][0] - candles[0][0])) : 300;
        const firstEp = candles[0][0] - barStepSec * 2;
        const lastEp = candles[candles.length - 1][0] + barStepSec * 2;
        const placedCallouts = [];
        markers.forEach((m, mIdx) => {
            if (!(m.price > 0))
                return;
            let bestIdx = candles.length - 1;
            let bestDiff = Infinity;
            if (m.epochSec > 0) {
                if (m.epochSec < firstEp || m.epochSec > lastEp)
                    return;
                candles.forEach((c, idx) => {
                    const d = m.epochSec - c[0];
                    if (d >= 0 && d < bestDiff) {
                        bestDiff = d;
                        bestIdx = idx;
                    }
                });
            }
            else {
                bestIdx = Math.max(0, Math.min(candles.length - 1, Math.round((mIdx + 1) * (candles.length / (markers.length + 1)))));
                bestDiff = 0;
            }
            if (bestDiff <= barStepSec * 8) {
                const mx = padL + bestIdx * xStep;
                const my = toY(m.price);
                let badgeY = m.isBuy ? Math.min(padT + plotH - 12, my + 28) : Math.max(padT + 18, my - 22);
                for (const prev of placedCallouts) {
                    if (Math.abs(prev.x - mx) < 220 && Math.abs(prev.y - badgeY) < 24) {
                        badgeY = m.isBuy ? Math.min(padT + plotH - 8, prev.y + 24) : Math.max(padT + 14, prev.y - 24);
                    }
                }
                placedCallouts.push({ x: mx, y: badgeY });
                const boxW = Math.max(185, m.label.length * 6.8 + 22);
                const boxX = Math.min(w - padR - boxW - 6, Math.max(padL + 6, mx - boxW * 0.5));
                const arrow = m.isBuy ? '▲' : '▼';
                markersHtml += `
          <line x1="${mx.toFixed(1)}" y1="${padT}" x2="${mx.toFixed(1)}" y2="${padT + plotH}" stroke="${m.color}" stroke-width="1.3" stroke-dasharray="3,3" opacity="0.75" />
          <circle cx="${mx.toFixed(1)}" cy="${my.toFixed(1)}" r="6" fill="${m.color}" stroke="#09090b" stroke-width="2" />
          <rect x="${boxX.toFixed(1)}" y="${(badgeY - 14).toFixed(1)}" width="${boxW.toFixed(1)}" height="20" rx="4" fill="rgba(9,9,11,0.92)" stroke="${m.color}" stroke-width="1.2" />
          <text x="${(boxX + 8).toFixed(1)}" y="${badgeY.toFixed(1)}" fill="${m.color}" font-size="10.8" font-family="JetBrains Mono, monospace" font-weight="600">${arrow} ${escapeHtml(m.label)}</text>`;
            }
        });
    }
    else if (entryPx > 0 && curPx > 0) {
        const y0 = toY(entryPx);
        const y1 = toY(curPx);
        const col = curPx >= entryPx ? '#10b981' : '#f43f5e';
        candlesHtml = `
      <line x1="${padL + 80}" y1="${y0.toFixed(1)}" x2="${padL + plotW - 80}" y2="${y1.toFixed(1)}" stroke="${col}" stroke-width="2.5" />
      <circle cx="${padL + 80}" cy="${y0.toFixed(1)}" r="6" fill="#3b82f6" stroke="#09090b" stroke-width="2" />
      <text x="${padL + 35}" y="${(y0 + 24).toFixed(1)}" fill="#60a5fa" font-size="12" font-family="JetBrains Mono, monospace" font-weight="600">▲ BUY IN @ ${escapeHtml(fmtPx(entryPx))}</text>
      <circle cx="${padL + plotW - 80}" cy="${y1.toFixed(1)}" r="6" fill="${col}" stroke="#09090b" stroke-width="2" />
      <text x="${padL + plotW - 175}" y="${(y1 - 14).toFixed(1)}" fill="${col}" font-size="12" font-family="JetBrains Mono, monospace" font-weight="600">● MARK / SELL @ ${escapeHtml(fmtPx(curPx))}</text>`;
    }
    // Technical-indicator style right-axis barrier lines & tags
    const rawLevels = [
        { px: tpPx, label: 'SELL TARGET (TP)', color: '#10b981', bg: 'rgba(16,185,129,0.16)', dash: '6,4' },
        { px: entryPx, label: 'BUY IN PRICE', color: '#60a5fa', bg: 'rgba(59,130,246,0.18)', dash: '6,3' },
        { px: curPx, label: 'CURRENT / SELL', color: '#fafafa', bg: 'rgba(255,255,255,0.12)', dash: '2,3' },
        { px: slPx, label: 'STOP-LOSS SELL', color: '#f43f5e', bg: 'rgba(244,63,94,0.16)', dash: '6,4' },
    ]
        .filter((l) => l.px > 0)
        .map((l) => ({ ...l, lineY: toY(l.px), labelY: toY(l.px) }))
        .sort((a, b) => a.lineY - b.lineY);
    const minGap = 24;
    for (let i = 1; i < rawLevels.length; i++) {
        if (rawLevels[i].labelY - rawLevels[i - 1].labelY < minGap) {
            rawLevels[i].labelY = rawLevels[i - 1].labelY + minGap;
        }
    }
    if (rawLevels.length > 0 && rawLevels[rawLevels.length - 1].labelY > h - 16) {
        const overflow = rawLevels[rawLevels.length - 1].labelY - (h - 16);
        for (let i = 0; i < rawLevels.length; i++) {
            rawLevels[i].labelY = Math.max(18 + i * minGap, rawLevels[i].labelY - overflow);
        }
    }
    const levelsSvg = rawLevels
        .map((l) => `
      <line x1="${padL}" y1="${l.lineY.toFixed(1)}" x2="${w - padR}" y2="${l.lineY.toFixed(1)}" stroke="${l.color}" stroke-width="1.5" stroke-dasharray="${l.dash}" opacity="0.9" />
      <polyline fill="none" stroke="${l.color}" stroke-width="1.1" opacity="0.75" points="${w - padR},${l.lineY.toFixed(1)} ${w - padR + 8},${l.labelY.toFixed(1)} ${w - padR + 14},${l.labelY.toFixed(1)}" />
      <rect x="${w - padR + 14}" y="${(l.labelY - 10).toFixed(1)}" width="${padR - 20}" height="20" rx="4" fill="${l.bg}" stroke="${l.color}" stroke-width="1" />
      <text x="${w - padR + 20}" y="${(l.labelY + 4).toFixed(1)}" fill="${l.color}" font-size="11" letter-spacing="0.2" font-family="JetBrains Mono, monospace" font-weight="600">${escapeHtml(l.label)} ${escapeHtml(fmtPx(l.px))}</text>`)
        .join('');
    return `<svg viewBox="0 0 ${w} ${h}" width="100%" height="100%">
    <rect x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="rgba(255,255,255,0.012)" rx="4" />
    ${gridHtml}
    ${levelsSvg}
    ${emaHtml}
    ${candlesHtml}
    ${markersHtml}
    ${xAxisHtml}
  </svg>`;
}
let activeModalDataset = null;
let activeModalTimeframe = '5m';
let modalAllCandles = [];
let modalViewStart = 0;
let modalViewEnd = 0;
let modalState = {
    entryPx: 0,
    curPx: 0,
    tpPx: 0,
    slPx: 0,
    focusEpoch: 0,
    markers: [],
};
let modalControlsBound = false;
let modalRequestId = 0;
function redrawModalViewport() {
    const chartBox = document.getElementById('modal-entry-chart');
    if (!chartBox)
        return;
    const visible = modalAllCandles.length >= 2
        ? modalAllCandles.slice(modalViewStart, modalViewEnd)
        : modalAllCandles;
    chartBox.innerHTML = renderEntryBarrierSvg(modalState.entryPx, modalState.curPx, modalState.tpPx, modalState.slPx, visible, modalState.markers);
}
function centerViewportOnEpoch(candles, targetEpoch, windowBars = 56) {
    if (candles.length <= windowBars) {
        modalViewStart = 0;
        modalViewEnd = candles.length;
        return;
    }
    if (!(targetEpoch > 0)) {
        modalViewEnd = candles.length;
        modalViewStart = Math.max(0, candles.length - windowBars);
        return;
    }
    let bestIdx = candles.length - 1;
    let bestDiff = Infinity;
    candles.forEach((c, idx) => {
        const d = Math.abs(c[0] - targetEpoch);
        if (d < bestDiff) {
            bestDiff = d;
            bestIdx = idx;
        }
    });
    const half = Math.floor(windowBars * 0.5);
    let start = Math.max(0, bestIdx - half);
    let end = start + windowBars;
    if (end > candles.length) {
        end = candles.length;
        start = Math.max(0, end - windowBars);
    }
    modalViewStart = start;
    modalViewEnd = end;
}
function zoomModalChart(factor) {
    if (modalAllCandles.length <= 8)
        return;
    const curLen = Math.max(8, modalViewEnd - modalViewStart);
    const newLen = Math.max(10, Math.min(modalAllCandles.length, Math.round(curLen * factor)));
    const center = Math.round((modalViewStart + modalViewEnd) * 0.5);
    let start = Math.max(0, center - Math.floor(newLen * 0.5));
    let end = start + newLen;
    if (end > modalAllCandles.length) {
        end = modalAllCandles.length;
        start = Math.max(0, end - newLen);
    }
    modalViewStart = start;
    modalViewEnd = end;
    redrawModalViewport();
}
function panModalChart(deltaBars) {
    if (modalAllCandles.length <= 2)
        return;
    const curLen = Math.max(2, modalViewEnd - modalViewStart);
    let start = modalViewStart + deltaBars;
    if (start < 0)
        start = 0;
    if (start + curLen > modalAllCandles.length) {
        start = Math.max(0, modalAllCandles.length - curLen);
    }
    modalViewStart = start;
    modalViewEnd = Math.min(modalAllCandles.length, start + curLen);
    redrawModalViewport();
}
function resetModalZoom() {
    centerViewportOnEpoch(modalAllCandles, modalState.focusEpoch, 56);
    redrawModalViewport();
}
function bindModalChartInteractions() {
    if (modalControlsBound || typeof document === 'undefined')
        return;
    const chartBox = document.getElementById('modal-entry-chart');
    if (!chartBox || !chartBox.addEventListener)
        return;
    modalControlsBound = true;
    chartBox.addEventListener('wheel', (e) => {
        e.preventDefault();
        zoomModalChart(e.deltaY < 0 ? 0.8 : 1.25);
    }, { passive: false });
    let dragging = false;
    let lastX = 0;
    chartBox.addEventListener('mousedown', (e) => {
        dragging = true;
        lastX = e.clientX;
    });
    window.addEventListener('mousemove', (e) => {
        if (!dragging || modalAllCandles.length <= 2)
            return;
        const dx = e.clientX - lastX;
        if (Math.abs(dx) >= 14) {
            const bars = Math.round(-dx / 14);
            if (bars !== 0) {
                panModalChart(bars);
                lastX = e.clientX;
            }
        }
    });
    window.addEventListener('mouseup', () => {
        dragging = false;
    });
}
function setModalTimeframe(tf, btn) {
    activeModalTimeframe = tf;
    const modal = document.getElementById('ticker-modal');
    if (modal) {
        modal
            .querySelectorAll('[aria-label="Candle Timeframe"] .range-pill')
            .forEach((el) => el.classList.remove('active'));
    }
    if (btn)
        btn.classList.add('active');
    if (activeModalDataset) {
        void openTickerModal(activeModalDataset);
    }
}
export async function openTickerModal(dataset) {
    const requestId = ++modalRequestId;
    const timeframe = activeModalTimeframe;
    activeModalDataset = dataset;
    bindModalChartInteractions();
    const modal = document.getElementById('ticker-modal');
    if (!modal)
        return;
    const sym = dataset.sym || 'TOKEN';
    let pool = dataset.pool || '';
    const token = dataset.token || '';
    const entryPx = Number(dataset.entry || 0);
    let curPx = Number(dataset.cur || 0);
    const tpPx = Number(dataset.tp || 0);
    const slPx = Number(dataset.sl || 0);
    const ts = dataset.ts || '';
    const clickedEpoch = ts ? Date.parse(ts) / 1000 : 0;
    const markers = getExecutionMarkersForMarket(token, pool, entryPx, dataset.cur ? clickedEpoch : 0);
    const lastSellMarker = markers.slice().reverse().find((m) => !m.isBuy && (!ts || m.epochSec === clickedEpoch));
    if (!curPx && lastSellMarker) {
        curPx = lastSellMarker.price;
    }
    const focusEpoch = clickedEpoch ||
        (markers.length > 0 ? markers[markers.length - 1].epochSec : 0);
    modalState = { entryPx, curPx, tpPx, slPx, focusEpoch, markers };
    modalAllCandles = [];
    modalViewStart = 0;
    modalViewEnd = 0;
    const timeDesc = ts ? ` · ${fmtShortUtc(ts)}` : '';
    const isHlModal = dataset.chain === 'hyperliquid' ||
        pool.startsWith('HL_PERP:') ||
        token.startsWith('HL:');
    const isShortModal = dataset.side === 'SHORT' || (tpPx > 0 && slPx > tpPx);
    setText('modal-sym-title', isHlModal
        ? `${sym}-PERP · ${activeModalTimeframe}${timeDesc}`
        : `${sym} / SOL · ${activeModalTimeframe}${timeDesc}`);
    setText('modal-entry-pill', `${isShortModal ? 'Short Entry' : 'Buy In'}: ${fmtPx(entryPx)}`);
    setText('modal-cur-pill', `Sell / Mark: ${fmtPx(curPx || entryPx)}`);
    setText('modal-tp-pill', `Target (TP): ${fmtPx(tpPx)}`);
    setText('modal-sl-pill', `Stop-Loss: ${fmtPx(slPx)}`);
    redrawModalViewport();
    const target = pool || token;
    const extLink = document.getElementById('modal-dex-ext');
    if (extLink) {
        extLink.textContent = isHlModal ? 'Hyperliquid ↗' : 'DexScreener ↗';
        extLink.href = isHlModal
            ? `https://app.hyperliquid.xyz/trade/${encodeURIComponent(sym)}`
            : target
                ? `https://dexscreener.com/solana/${encodeURIComponent(target)}`
                : `https://dexscreener.com/solana?q=${encodeURIComponent(sym)}`;
    }
    modal.classList.add('open');
    try {
        if (isHlModal) {
            const barSec = timeframe === '1h'
                ? 3600
                : timeframe === '15m'
                    ? 900
                    : timeframe === '1m'
                        ? 60
                        : 300;
            const nowSec = Math.floor(Date.now() / 1000);
            const beforeTs = focusEpoch > 0
                ? Math.min(nowSec + 60, Math.floor(focusEpoch + 55 * barSec))
                : nowSec + 60;
            const hlRes = await fetch(`/api/v5/candles?coin=${encodeURIComponent(sym)}&interval=${encodeURIComponent(timeframe)}&end_ts=${beforeTs}`);
            if (hlRes.ok) {
                const hlJson = (await hlRes.json());
                if (requestId !== modalRequestId)
                    return;
                const candles = hlJson.candles || [];
                if (candles.length >= 2) {
                    if (!curPx)
                        curPx = candles[candles.length - 1][4];
                    modalState.curPx = curPx;
                    modalAllCandles = candles;
                    setText('modal-cur-pill', `Sell / Mark: ${fmtPx(curPx || entryPx)}`);
                    centerViewportOnEpoch(candles, focusEpoch, 56);
                    redrawModalViewport();
                }
            }
            return;
        }
        if (!pool && token) {
            const q = token;
            const dsRes = await fetch(`https://api.dexscreener.com/latest/dex/search?q=${encodeURIComponent(q)}`);
            if (dsRes.ok) {
                const dsJson = (await dsRes.json());
                if (requestId !== modalRequestId)
                    return;
                const pair = (dsJson.pairs || []).find((p) => p.chainId === 'solana' &&
                    p.baseToken?.address === token);
                if (pair?.pairAddress) {
                    pool = pair.pairAddress;
                    if (!curPx && pair.priceUsd)
                        curPx = Number(pair.priceUsd);
                    modalState.curPx = curPx;
                    setText('modal-cur-pill', `Sell / Mark: ${fmtPx(curPx || entryPx)}`);
                    if (extLink) {
                        extLink.href = `https://dexscreener.com/solana/${encodeURIComponent(pool)}`;
                    }
                }
            }
        }
        if (pool) {
            const barSec = timeframe === '1h'
                ? 3600
                : timeframe === '15m'
                    ? 900
                    : timeframe === '1m'
                        ? 60
                        : 300;
            const nowSec = Math.floor(Date.now() / 1000);
            const beforeTs = focusEpoch > 0
                ? Math.min(nowSec + 60, Math.floor(focusEpoch + 55 * barSec))
                : nowSec + 60;
            const tfEndpoint = timeframe === '1h'
                ? `hour?aggregate=1&limit=160&before_timestamp=${beforeTs}`
                : timeframe === '15m'
                    ? `minute?aggregate=15&limit=160&before_timestamp=${beforeTs}`
                    : timeframe === '1m'
                        ? `minute?aggregate=1&limit=160&before_timestamp=${beforeTs}`
                        : `minute?aggregate=5&limit=160&before_timestamp=${beforeTs}`;
            const ohlcRes = await fetch(`https://api.geckoterminal.com/api/v2/networks/solana/pools/${encodeURIComponent(pool)}/ohlcv/${tfEndpoint}`);
            if (ohlcRes.ok) {
                const ohlcJson = (await ohlcRes.json());
                if (requestId !== modalRequestId)
                    return;
                const rawList = ohlcJson.data?.attributes?.ohlcv_list || [];
                const candles = rawList.slice().reverse();
                if (candles.length >= 2) {
                    if (!curPx)
                        curPx = candles[candles.length - 1][4];
                    modalState.curPx = curPx;
                    modalAllCandles = candles;
                    setText('modal-cur-pill', `Sell / Mark: ${fmtPx(curPx || entryPx)}`);
                    centerViewportOnEpoch(candles, focusEpoch, 56);
                    redrawModalViewport();
                }
            }
        }
    }
    catch {
        // keep static barrier chart on network error
    }
}
export function closeTickerModal() {
    ++modalRequestId;
    const modal = document.getElementById('ticker-modal');
    if (modal)
        modal.classList.remove('open');
}
function closestBandGapBps(c) {
    const du = typeof c.dist_upper_bps === 'number' && Number.isFinite(c.dist_upper_bps) ? Math.abs(c.dist_upper_bps) : 99999;
    const dl = typeof c.dist_lower_bps === 'number' && Number.isFinite(c.dist_lower_bps) ? Math.abs(c.dist_lower_bps) : 99999;
    return Math.min(du, dl);
}
function renderHlScannerRows(hl) {
    const tbody = document.getElementById('hl-scanner-tbody');
    if (!tbody)
        return;
    let list = (hl.coins || []).slice();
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
            .filter((c) => c.zarattini_upper != null || c.zarattini_lower != null)
            .sort((a, b) => closestBandGapBps(a) - closestBandGapBps(b));
    }
    setText('tab-scanner-cnt', String(list.length));
    if (!list.length) {
        tbody.innerHTML =
            '<tr><td colspan="11" style="color:var(--muted);text-align:center;">No perpetuals match the selected filter</td></tr>';
        return;
    }
    tbody.innerHTML = list
        .map((c) => {
        const symHtml = renderTokenLink({
            symbol: c.coin,
            chain: 'hyperliquid',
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
        const volText = `${fmtCompactUsd(c.day_ntl_vlm_usd)} · ${fmtCompactUsd(c.open_interest_usd)}`;
        const fund = finiteNumber(c.funding_1h_bps);
        const prem = finiteNumber(c.premium_bps);
        const fundHtml = fund !== null && prem !== null
            ? `<span class="${fund > 0.2 ? 'amber' : fund < -0.05 ? 'neg' : ''}">${fund >= 0 ? '+' : ''}${fund.toFixed(2)}/h</span> · <span>${prem >= 0 ? '+' : ''}${prem.toFixed(1)}bp</span>`
            : '—';
        let bandHtml = '<span style="color:var(--muted);">Warming 15m...</span>';
        if (c.zarattini_upper != null &&
            c.zarattini_lower != null &&
            c.mid_px != null &&
            c.zarattini_upper > c.zarattini_lower) {
            const u = c.zarattini_upper;
            const l = c.zarattini_lower;
            const m = c.mid_px;
            const posPct = Math.max(0, Math.min(100, ((m - l) / (u - l)) * 100));
            const du = finiteNumber(c.dist_upper_bps) ?? 0;
            const dl = finiteNumber(c.dist_lower_bps) ?? 0;
            const dotColor = du >= 0 ? 'var(--green)' : dl >= 0 ? 'var(--red)' : 'var(--blue)';
            const nearText = du >= 0
                ? `<span class="pos">+${du.toFixed(0)}bp ABOVE U</span>`
                : dl >= 0
                    ? `<span class="neg">+${dl.toFixed(0)}bp BELOW L</span>`
                    : `<span>U ${du.toFixed(0)}bp · L ${dl.toFixed(0)}bp</span>`;
            bandHtml = `<div class="band-cell"><div style="display:flex;justify-content:space-between;font-size:11px;">${nearText}<span style="color:var(--muted-dim);">VWAP ${escapeHtml(fmtPx(c.vwap_00z))}</span></div><div class="band-track"><div class="band-dot" style="left:${posPct.toFixed(1)}%;background:${dotColor};"></div></div></div>`;
        }
        const zEma = finiteNumber(c.z_ema24);
        const zPct = zEma !== null ? Math.min(100, (zEma / 0.75) * 100) : 0;
        const midPx = finiteNumber(c.mid_px);
        const ema24 = finiteNumber(c.ema24_15m);
        const atr15 = finiteNumber(c.atr15_pct);
        const z24Log = midPx !== null && ema24 !== null && atr15 !== null && midPx > 0 && ema24 > 0 && atr15 > 0
            ? Math.abs(Math.log(midPx / ema24)) / Math.max(1e-6, atr15 * Math.sqrt(96.0))
            : zEma;
        const acc10h = finiteNumber(c.ema_acc_10h_bps);
        const psGam = finiteNumber(c.ps_gam_24h);
        const lmswC2 = finiteNumber(c.lmsw_c2_24h);
        const jklNc2 = finiteNumber(c.jkl_nc2_24h);
        const aoibPbdBeta = finiteNumber(c.aoib_pbd_beta4_72h);
        const jpaBetaExc = finiteNumber(c.dlnt_dglrng1h_aprm_exc_70h);
        const v1042Add = finiteNumber(c.v1042_s_add_72h);
        const v1050Vwhip = finiteNumber(c.v1050_v_whip_z12_24h);
        const v1070Z4 = finiteNumber(c.v1070_z4_72h);
        const v1080Sacc = finiteNumber(c.v1080_s_acc_72h);
        const v1090Z6Burst = finiteNumber(c.v1090_z6_burst);
        const v1090Z24Orth = finiteNumber(c.v1090_z24_orth);
        const v1010Ws6Orth = finiteNumber(c.v1010_ws6_orth);
        const v1010WsAdj = finiteNumber(c.v1010_ws_adj);
        const v1011Vr6Orth = finiteNumber(c.v1011_vr6_orth);
        const cFadeTag = c.sleeve_c_eligible && zEma !== null && zEma >= 0.85 ? ' · C≥0.85' : '';
        const rollDampTag = (c.trend_15m === 'BULL' || c.trend_15m === 'BEAR') && acc10h !== null && acc10h < -42.0
            ? ' · R0.3x'
            : '';
        let psTiltTag = '';
        if (rollDampTag === '' && (c.trend_15m === 'BULL' || c.trend_15m === 'BEAR') && psGam !== null) {
            if (lmswC2 !== null) {
                const baseW = psGam < 0 ? (lmswC2 < 0 ? 1.29 : 1.02) : lmswC2 < 0 ? 0.80 : 0.65;
                let effW = baseW;
                if (jklNc2 !== null) {
                    const rawJklW = jklNc2 < 0.03
                        ? psGam < 0
                            ? baseW * (1.0 + 0.28 * 0.18)
                            : baseW
                        : Math.max(0.25, baseW * (1.0 - 0.80 * 0.18));
                    effW = Math.round(rawJklW * 10000) / 10000;
                }
                if (aoibPbdBeta !== null && aoibPbdBeta > 950.0) {
                    effW = Math.round(Math.max(0.25, effW * (1.0 - 0.32)) * 10000) / 10000;
                }
                if (jpaBetaExc !== null && jpaBetaExc > 13.0) {
                    effW = Math.round(Math.max(0.25, effW * (1.0 - 0.50)) * 10000) / 10000;
                }
                if (v1042Add !== null && v1042Add > 67.81) {
                    const uRamp = Math.min(1.0, Math.max(0.0, (v1042Add - 67.81) / 22.8));
                    effW = Math.round((Math.max(0.25, effW * (1.0 - 0.54 * uRamp)) + 1e-12) * 10000) / 10000;
                }
                if (v1042Add !== null) {
                    const vz12 = v1050Vwhip !== null ? v1050Vwhip : 0.0;
                    const wc72 = Math.max(0.0, v1042Add + 0.65 * vz12);
                    const inNotch = vz12 <= 0.5 && v1042Add >= 45.0 && v1042Add < 55.5;
                    if (!inNotch) {
                        const eps = (vz12 > 0.5 && wc72 >= 28.0) ||
                            (v1042Add >= 28.0 && v1042Add < 41.5) ||
                            v1042Add >= 55.5
                            ? 0.0003
                            : 0.0002;
                        effW = Math.round((Math.max(0.25, effW - eps) + 1e-12) * 10000) / 10000;
                    }
                    if (v1070Z4 !== null) {
                        const w60 = effW;
                        const zEff = v1070Z4 * Math.min(1.0, wc72 / 12.0);
                        const eHi = Math.min(1.0, Math.max(0.0, (v1070Z4 - 17.8) / 4.0));
                        const t302 = 0.018 * Math.min(1.0, Math.max(0.0, (zEff - 30.2) / 2.4));
                        const epsZ = 0.00034 * eHi + t302;
                        const dEnt = zEff > 29.5 ? 0.067 : 0.0;
                        const accD = v1080Sacc !== null && wc72 >= 14.0 && v1070Z4 >= 2.5 && -v1080Sacc > 16.5
                            ? 0.035
                            : 0.0;
                        const extD = psGam >= 0.05 &&
                            v1080Sacc !== null &&
                            v1080Sacc <= 100.0 &&
                            v1090Z6Burst !== null &&
                            v1090Z6Burst <= 0.24 &&
                            v1090Z24Orth !== null &&
                            v1090Z24Orth <= 0.82 &&
                            z24Log !== null &&
                            z24Log > 0.726
                            ? 0.0018 * Math.min(1.0, Math.max(0.0, (z24Log - 0.726) / (0.03 * 0.726)))
                            : 0.0;
                        const gFlr = Math.min(1.0, Math.max(0.0, (w60 - 0.26) / 0.04));
                        effW =
                            Math.round((Math.max(0.25, w60 * (1.0 - gFlr * (epsZ + dEnt + accD + extD))) + 1e-12) *
                                10000) / 10000;
                        if (v1070Z4 < 8.0) {
                            const inW60 = (wc72 >= 25.0 && wc72 < 32.0) || (wc72 >= 32.0 && w60 <= 0.6);
                            const inSv56 = v1042Add >= 56.0;
                            const lowEps = v1070Z4 < 1.0 && inW60 ? 0.0004 : inW60 || inSv56 ? 0.0001 : 0.0;
                            if (lowEps > 0.0) {
                                effW = Math.round((Math.max(0.25, effW - lowEps) + 1e-12) * 10000) / 10000;
                            }
                        }
                        if (v1080Sacc !== null) {
                            const inClimax = effW >= 1.2 &&
                                wc72 >= 45.0 &&
                                v1070Z4 >= 2.5 &&
                                v1070Z4 < 4.0 &&
                                v1080Sacc >= 120.0;
                            const inUdecel = effW >= 0.55 &&
                                wc72 >= 27.0 &&
                                v1080Sacc < 0.0 &&
                                (v1070Z4 < 3.0 || (v1070Z4 >= 8.0 && v1070Z4 < 12.0));
                            const inEna1 = effW >= 0.75 &&
                                effW <= 0.85 &&
                                v1042Add < 2.0 &&
                                wc72 >= 27.0 &&
                                wc72 < 30.0 &&
                                v1070Z4 < 0.5 &&
                                v1080Sacc < 35.0;
                            const inB8 = (effW >= 1.0315 &&
                                effW <= 1.0355 &&
                                wc72 >= 32.89 &&
                                wc72 <= 35.89 &&
                                v1070Z4 >= 3.42 &&
                                v1070Z4 <= 4.12 &&
                                v1080Sacc >= -34.3 &&
                                v1080Sacc <= -23.9) ||
                                (effW >= 1.3049 &&
                                    effW <= 1.3089 &&
                                    wc72 >= 30.67 &&
                                    wc72 <= 33.07 &&
                                    v1070Z4 >= 2.51 &&
                                    v1070Z4 <= 3.11 &&
                                    v1080Sacc >= -40.2 &&
                                    v1080Sacc <= -9.8) ||
                                (effW >= 0.5539 &&
                                    effW <= 0.5579 &&
                                    wc72 >= 29.22 &&
                                    wc72 <= 31.62 &&
                                    v1070Z4 >= 7.02 &&
                                    v1070Z4 <= 7.62 &&
                                    v1080Sacc >= 55.8 &&
                                    v1080Sacc <= 80.8) ||
                                (effW >= 1.3498 &&
                                    effW <= 1.3598 &&
                                    wc72 >= 7.45 &&
                                    wc72 < 9.0 &&
                                    v1070Z4 < 0.3 &&
                                    v1080Sacc >= 140.0 &&
                                    v1080Sacc < 150.0) ||
                                (effW >= 1.3 &&
                                    effW < 1.32 &&
                                    wc72 >= 60.0 &&
                                    wc72 < 63.0 &&
                                    v1070Z4 >= 22.0 &&
                                    v1070Z4 < 25.0 &&
                                    v1080Sacc >= -45.0 &&
                                    v1080Sacc < -35.0) ||
                                (effW >= 0.5511 &&
                                    effW < 0.5611 &&
                                    wc72 >= 85.07 &&
                                    wc72 < 86.27 &&
                                    v1070Z4 >= 9.79 &&
                                    v1070Z4 < 10.39 &&
                                    v1080Sacc >= 3.57 &&
                                    v1080Sacc < 11.57) ||
                                (effW >= 1.35 &&
                                    wc72 >= 1.8 &&
                                    wc72 < 2.3 &&
                                    v1070Z4 >= 1.2 &&
                                    v1070Z4 < 1.8 &&
                                    v1080Sacc >= -6.0 &&
                                    v1080Sacc < -3.0) ||
                                (effW >= 1.0692 &&
                                    effW <= 1.0732 &&
                                    wc72 <= 0.63 &&
                                    v1070Z4 >= 0.06 &&
                                    v1070Z4 <= 0.56 &&
                                    v1080Sacc >= 181.57 &&
                                    v1080Sacc <= 187.57);
                            if (inClimax || inUdecel || inEna1 || inB8) {
                                effW = Math.round((Math.max(0.25, effW - 0.0003) + 1e-12) * 10000) / 10000;
                            }
                            else if ((effW >= 1.25 && v1042Add >= 56.0 && v1070Z4 < 4.0) ||
                                (effW >= 0.55 && wc72 >= 27.0 && v1070Z4 >= 3.0 && v1070Z4 < 8.0)) {
                                effW = Math.round((Math.max(0.25, effW - 0.0001) + 1e-12) * 10000) / 10000;
                            }
                            if (effW >= 1.33 &&
                                wc72 >= 4.55 &&
                                wc72 <= 7.55 &&
                                v1070Z4 < 1.0 &&
                                v1080Sacc >= 10.4 &&
                                v1080Sacc <= 26.4) {
                                effW = Math.round((Math.max(0.25, effW - 0.0002) + 1e-12) * 10000) / 10000;
                            }
                            if ((effW < 0.5 && wc72 < 1.0 && v1070Z4 >= 14.0 && v1070Z4 < 16.0) ||
                                (effW >= 1.25 &&
                                    wc72 < 3.5 &&
                                    v1070Z4 >= 1.0 &&
                                    v1070Z4 < 2.0 &&
                                    -v1080Sacc > 3.5)) {
                                effW = Math.round((Math.max(0.25, effW - 0.0004) + 1e-12) * 10000) / 10000;
                            }
                        }
                    }
                }
                const w90 = effW;
                if (psGam >= 0.05 &&
                    v1080Sacc !== null &&
                    v1080Sacc <= 100.0 &&
                    v1090Z6Burst !== null &&
                    v1090Z6Burst <= 0.24 &&
                    v1090Z24Orth !== null &&
                    v1090Z24Orth <= 0.82 &&
                    z24Log !== null &&
                    z24Log > 0.727) {
                    const g1 = Math.min(1.0, Math.max(0.0, (z24Log - 0.727) / (0.03 * 0.727)));
                    effW = Math.min(effW, Math.round((Math.max(0.25, effW - 0.0003 * g1) + 1e-12) * 10000) / 10000);
                }
                if (v1010Ws6Orth !== null &&
                    v1010WsAdj !== null &&
                    v1010Ws6Orth >= 0.09 &&
                    v1010WsAdj > 0.352) {
                    const g2 = Math.min(1.0, Math.max(0.0, (v1010WsAdj - 0.352) / (0.08 * 0.352)));
                    effW = Math.min(effW, Math.round((Math.max(0.25, effW * (1.0 - 0.04 * g2)) + 1e-12) * 10000) / 10000);
                }
                effW = Math.min(effW, w90);
                const w1010 = effW;
                if (v1011Vr6Orth !== null && v1011Vr6Orth > 0.96) {
                    const gVro = Math.min(1.0, Math.max(0.0, (v1011Vr6Orth - 0.96) / (0.15 * 0.96)));
                    effW = Math.max(0.25, Math.min(w1010, Math.round((Math.max(0.25, w1010 - 0.0001 * gVro) + 1e-12) * 10000) / 10000));
                }
                const w1011 = effW;
                if (v1042Add !== null && v1070Z4 !== null && v1070Z4 > 31.0) {
                    const gZ4 = Math.min(1.0, Math.max(0.0, (v1070Z4 - 31.0) / (0.15 * 31.0)));
                    effW = Math.max(0.25, Math.min(w1011, Math.round((Math.max(0.25, w1011 - 0.00025 * gZ4) + 1e-12) * 10000) / 10000));
                }
                psTiltTag = ` · PS${effW.toFixed(2)}x`;
            }
            else {
                psTiltTag = psGam < 0 ? ' · PS1.2x' : ' · PS0.8x';
            }
        }
        const zHtml = zEma !== null
            ? `<div style="min-width:88px;"><div style="font-size:11px;" class="${zEma <= 0.75 ? '' : 'amber'}">${zEma.toFixed(2)} / 0.75${cFadeTag}${rollDampTag}${psTiltTag}</div><div class="meter-track" style="height:4px;margin-top:3px;"><div class="meter-fill" style="width:${zPct.toFixed(0)}%;background:${zEma <= 0.75 ? 'var(--green)' : 'var(--amber)'};"></div></div></div>`
            : '—';
        const beta = finiteNumber(c.beta_lead);
        const r2 = finiteNumber(c.r2_lead);
        const lag = finiteNumber(c.lag_15m_bps);
        const betaHtml = c.coin === 'BTC' || c.coin === 'SOL'
            ? '<span class="badge badge-blue mono">LEADER</span>'
            : beta !== null && r2 !== null
                ? `<span class="${c.sleeve_a_eligible ? 'pos' : ''}">${beta.toFixed(2)}&beta; · ${r2.toFixed(2)}</span>${lag !== null ? ` <span style="color:var(--muted);">(${lag >= 0 ? '+' : ''}${lag.toFixed(0)}bp)</span>` : ''}`
                : '—';
        let gateBadge = '<span class="badge mono">SCANNING</span>';
        if (c.held_side) {
            const cls = c.held_side === 'SHORT' ? 'badge-red' : 'badge-green';
            gateBadge = `<span class="badge ${cls} mono">HELD ${escapeHtml(c.held_side)}</span>`;
        }
        else if (c.cooldown_rem_sec > 0) {
            gateBadge = `<span class="badge badge-amber mono">CD ${fmtDuration(c.cooldown_rem_sec)}</span>`;
        }
        else if (c.day_ntl_vlm_usd != null && c.day_ntl_vlm_usd < 5_000_000) {
            gateBadge = '<span class="badge mono">VOL &lt; $5M</span>';
        }
        else if (!c.sleeve_b_eligible && !c.sleeve_a_eligible) {
            gateBadge = '<span class="badge badge-amber mono">SPR &gt; 3bp</span>';
        }
        else if (c.sleeve_b_eligible &&
            ((c.dist_upper_bps != null && c.dist_upper_bps >= 10 && c.dist_upper_bps <= 120 && c.trend_15m === 'BULL') ||
                (c.dist_lower_bps != null && c.dist_lower_bps >= 10 && c.dist_lower_bps <= 120 && c.trend_15m === 'BEAR'))) {
            gateBadge = '<span class="badge badge-green mono">BAND PIERCE</span>';
        }
        else if (c.sleeve_a_eligible && c.sleeve_b_eligible) {
            gateBadge = '<span class="badge badge-green mono">A + B READY</span>';
        }
        else if (c.sleeve_b_eligible) {
            gateBadge = '<span class="badge badge-blue mono">B READY</span>';
        }
        else if (c.sleeve_a_eligible) {
            gateBadge = '<span class="badge badge-blue mono">A READY</span>';
        }
        return `<tr>
        <td class="mono">${symHtml}</td>
        <td class="mono num">${escapeHtml(fmtPx(c.mid_px))}</td>
        <td>${trendBadge}</td>
        <td class="mono num ${sprColor}">${escapeHtml(sprText)} · <span style="color:var(--muted);">${escapeHtml(depthText)}</span></td>
        <td class="mono num">${obiHtml}</td>
        <td class="mono num" style="color:var(--muted);">${escapeHtml(volText)}</td>
        <td class="mono num">${fundHtml}</td>
        <td class="mono">${bandHtml}</td>
        <td class="mono">${zHtml}</td>
        <td class="mono num">${betaHtml}</td>
        <td>${gateBadge}</td>
      </tr>`;
    })
        .join('');
}
function renderHlStrategyPanels(hl) {
    const nowDate = new Date();
    const nowIso = nowDate.toISOString().slice(11, 19);
    const secIntoDay = nowDate.getUTCHours() * 3600 + nowDate.getUTCMinutes() * 60 + nowDate.getUTCSeconds();
    const rem00z = Math.max(0, 86400 - secIntoDay);
    const h00 = Math.floor(rem00z / 3600);
    const m00 = Math.floor((rem00z % 3600) / 60);
    setText('utc-bar-clock', `${nowIso} UTC · 5m ${fmtCountdownSec(hl.next_5m_close_in_sec)} · 15m ${fmtCountdownSec(hl.next_15m_close_in_sec)} · 00Z ${h00}h${m00 < 10 ? '0' : ''}${m00}m`);
    const lev = finiteNumber(hl.iso_margin_leverage) ?? 1.0;
    const ddTag = hl.dd_guard_active ? ' · DD Guard 0.75x' : '';
    const scTag = typeof hl.sleeve_c_max_slots === 'number' && hl.sleeve_c_max_slots > 0
        ? ` · C: ${hl.sleeve_c_open_slots ?? 0}/${hl.sleeve_c_max_slots} (${fmtCompactUsd(hl.sleeve_c_slot_usd ?? 0)} Ntl)`
        : '';
    setText('kpi-slots-sub', `A: ${hl.sleeve_a_open_slots}/${hl.sleeve_a_max_slots} (${fmtCompactUsd(hl.sleeve_a_slot_usd)} Ntl) · B: ${hl.sleeve_b_open_slots}/${hl.sleeve_b_max_slots} (${fmtCompactUsd(hl.sleeve_b_slot_usd)} Ntl)${scTag} · ${lev.toFixed(2)}x Iso${ddTag}`);
    setText('sa-card-title', `Sleeve A · 5m Lead-Lag (${fmtCompactUsd(hl.sleeve_a_slot_usd)} Ntl / $${hl.sleeve_a_risk_usd.toFixed(0)} Risk)`);
    setText('sb-card-title', `Sleeve B · 15m Zarattini 00Z (${fmtCompactUsd(hl.sleeve_b_slot_usd)} Ntl / $${hl.sleeve_b_risk_usd.toFixed(0)} Risk)`);
    if (hl.sleeve_c_slot_usd && hl.sleeve_c_risk_usd != null) {
        setText('sc-card-title', `Sleeve C · 15m Climax Fade (${fmtCompactUsd(hl.sleeve_c_slot_usd)} Ntl / $${hl.sleeve_c_risk_usd.toFixed(0)} Risk)`);
    }
    setText('kpi-books-sub', `Books ${hl.fresh_books_count}/${hl.total_universe_count} Live · Warm 5m ${hl.warm_5m_count}/${hl.total_universe_count} · 15m ${hl.warm_15m_count}/${hl.total_universe_count}`);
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
    const eligA = (hl.coins || []).filter((c) => c.sleeve_a_eligible).length;
    if (saBadge) {
        if (hl.lead_g1_pass && zLead !== null && Math.abs(zLead) >= 2.2) {
            saBadge.textContent = `IMPULSE ACTIVE · ${hl.sleeve_a_open_slots}/${hl.sleeve_a_max_slots}`;
            saBadge.className = 'badge badge-green mono';
        }
        else {
            saBadge.textContent = `${hl.warmup_ready ? 'ARMED' : 'WARMING'} · ${hl.sleeve_a_open_slots}/${hl.sleeve_a_max_slots} Slots`;
            saBadge.className = `badge ${hl.warmup_ready ? 'badge-blue' : ''} mono`;
        }
    }
    const leadRet = finiteNumber(hl.lead_15m_ret_pct);
    setText('sa-lead-ret', leadRet !== null
        ? `${leadRet >= 0 ? '+' : ''}${leadRet.toFixed(2)}% (${hl.lead_synced ? 'BTC+SOL Synced' : 'Divergent'})`
        : '—');
    setText('sa-zlead-val', zLead !== null ? `${Math.abs(zLead).toFixed(2)}σ / 2.20σ (${zLead >= 0 ? '+' : '−'})` : '— / 2.20σ');
    const zBar = document.getElementById('sa-zlead-bar');
    if (zBar && zLead !== null) {
        const zPct = Math.min(100, (Math.abs(zLead) / 2.2) * 100);
        zBar.style.width = `${zPct.toFixed(1)}%`;
        zBar.style.background = Math.abs(zLead) >= 2.2 ? 'var(--green)' : 'var(--blue)';
    }
    setText('sa-vol-val', volRatio !== null ? `${volRatio.toFixed(2)}x / 1.80x · ${eligA} Followers` : '— / 1.80x');
    const vBar = document.getElementById('sa-vol-bar');
    if (vBar && volRatio !== null) {
        const vPct = Math.min(100, (volRatio / 1.8) * 100);
        vBar.style.width = `${vPct.toFixed(1)}%`;
        vBar.style.background = volRatio >= 1.8 ? 'var(--green)' : 'var(--blue)';
    }
    // Sleeve B card
    const sbBadge = document.getElementById('sleeve-b-badge');
    const isBActive = hl.utc_session_phase.startsWith('ACTIVE');
    if (sbBadge) {
        sbBadge.textContent = `${isBActive && hl.warmup_ready ? 'ARMED' : 'STANDBY'} · ${hl.sleeve_b_open_slots}/${hl.sleeve_b_max_slots} Slots`;
        sbBadge.className = `badge ${isBActive && hl.warmup_ready ? 'badge-green' : 'badge-amber'} mono`;
    }
    setText('sb-session-phase', hl.utc_session_phase);
    const eligB = (hl.coins || []).filter((c) => c.sleeve_b_eligible).length;
    setText('sb-elig-count', `${eligB} / ${hl.total_universe_count} Perps`);
    const nearCandidates = (hl.coins || [])
        .filter((c) => c.sleeve_b_eligible && (c.dist_upper_bps != null || c.dist_lower_bps != null))
        .sort((a, b) => closestBandGapBps(a) - closestBandGapBps(b));
    if (nearCandidates.length > 0) {
        const top = nearCandidates[0];
        const du = finiteNumber(top.dist_upper_bps) ?? -9999;
        const dl = finiteNumber(top.dist_lower_bps) ?? -9999;
        const isUpperCloser = Math.abs(du) <= Math.abs(dl);
        const gap = isUpperCloser ? du : dl;
        const sideLbl = isUpperCloser ? 'Upper' : 'Lower';
        setText('sb-closest-watch', `${top.coin} (${gap >= 0 ? `+${gap.toFixed(0)}bp past` : `${gap.toFixed(0)}bp to`} ${sideLbl})`);
    }
    else {
        setText('sb-closest-watch', 'Warming bands...');
    }
    // Sleeve C card (15m Shooting-Star Climax Fade + R0.3x Rollover Count)
    const scBadge = document.getElementById('sleeve-c-badge');
    const maxC = hl.sleeve_c_max_slots ?? 1;
    const openC = hl.sleeve_c_open_slots ?? 0;
    const coins = hl.coins || [];
    const eligC = coins.filter((c) => Boolean(c.sleeve_c_eligible));
    const hotC = eligC.filter((c) => (finiteNumber(c.z_ema24) ?? 0) >= 0.85);
    if (scBadge) {
        if (openC > 0) {
            scBadge.textContent = `SHORT ACTIVE · ${openC}/${maxC}`;
            scBadge.className = 'badge badge-red mono';
        }
        else if (hotC.length > 0) {
            scBadge.textContent = `${hotC.length} OVEREXT · ${openC}/${maxC}`;
            scBadge.className = 'badge badge-amber mono';
        }
        else {
            scBadge.textContent = `${hl.warmup_ready ? 'ARMED 24/7' : 'WARMING'} · ${openC}/${maxC} Slot`;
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
    const rollDamped = coins.filter((c) => (c.trend_15m === 'BULL' || c.trend_15m === 'BEAR') &&
        (finiteNumber(c.ema_acc_10h_bps) ?? 0) < -42.0);
    setText('sc-roll-count', rollDamped.length > 0
        ? `${rollDamped.length} Active (${rollDamped.slice(0, 2).map((c) => c.coin).join(', ')})`
        : `0 / ${hl.total_universe_count} Damped`);
    renderHlScannerRows(hl);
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
    tradesTbody.innerHTML = trades.length
        ? trades
            .map((t) => {
            const isBuy = isHftEntry(t.action);
            const pnlNum = finiteNumber(t.diagnostics?.position_realized_pnl_usd) ?? finiteNumber(t.realized_pnl_usd);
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
            const netRoundTripSub = !isBuy &&
                t.diagnostics?.position_realized_pnl_usd != null &&
                t.realized_pnl_usd != null &&
                Math.abs(Number(t.diagnostics.position_realized_pnl_usd) - Number(t.realized_pnl_usd)) >= 0.01
                ? `<br><small class="${Number(t.diagnostics.position_realized_pnl_usd) >= 0 ? 'pos' : 'neg'}">Net ${fmtUsd(t.diagnostics.position_realized_pnl_usd, true)}</small>`
                : '';
            const fp = t.fee_paid_usd != null ? '-' + fmtUsd(t.fee_paid_usd) : '-';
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
            const actLabel = formatActionLabel(t.action, t.realized_pnl_usd, tSide);
            const entryTimeTag = t.entry_timestamp ? ` (${fmtShortUtc(t.entry_timestamp)})` : '';
            const isShortT = tSide === 'SHORT' || t.action === 'HL_PERP_SHORT_OPEN';
            const entryRef = !isBuy && t.entry_px_usd != null
                ? `${isShortT ? 'Shorted' : 'Buy In'}: ${escapeHtml(fmtPx(t.entry_px_usd))}${escapeHtml(entryTimeTag)} → `
                : '';
            const detailStr = (isBuy
                ? `${isShortT ? 'Shorted' : 'Bought'} ${fmtUsd(t.bullet_usd || 0)} @ ${escapeHtml(fmtPx(t.entry_px_usd))} · Score ${escapeHtml(t.impulse_score ?? '-')}`
                : t.proceeds_usd != null
                    ? `${entryRef}${isShortT ? 'Covered' : 'Sold'} for ${fmtUsd(t.proceeds_usd)} (${escapeHtml(fmtShortUtc(t.timestamp))})`
                    : '') + (t.reason ? ` · ${escapeHtml(t.reason)}` : '');
            const diagnosticParts = [];
            const diagnostics = t.diagnostics;
            if (diagnostics) {
                const age = diagnostics.quote_age_seconds;
                if (typeof age === 'number' && Number.isFinite(age) && age >= 0) {
                    diagnosticParts.push(`Quote ${age.toFixed(2)}s old`);
                }
                const source = diagnostics.quote_source;
                if (source) {
                    diagnosticParts.push(source === 'YELLOWSTONE_TRANSACTION'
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
                    diagnosticParts.push(`Modeled swap fee ${swapFee.toFixed(2)} bps`);
                }
                const economics = diagnostics.entry_economics;
                if (economics &&
                    Number.isFinite(economics.modeled_stop_loss_usd) &&
                    Number.isFinite(economics.modeled_profit_floor_pnl_usd)) {
                    diagnosticParts.push(`Entry estimate: stop loss ${fmtUsd(economics.modeled_stop_loss_usd)}; net at +1.7% floor ${fmtUsd(economics.modeled_profit_floor_pnl_usd, true)} (before gaps)`);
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
}
export function applySnapshot(d) {
    if (!d || typeof d !== 'object' || d.error) {
        throw new Error('Snapshot unavailable');
    }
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
    const capFmt = `$${Math.round(initialCapital).toLocaleString('en-US')}`;
    const capShort = initialCapital >= 1000 ? `$${(initialCapital / 1000).toFixed(0)}k` : capFmt;
    const levLbl = d.hl_telemetry?.iso_margin_leverage && d.hl_telemetry.iso_margin_leverage > 1.05
        ? `${d.hl_telemetry.iso_margin_leverage.toFixed(2)}x Iso`
        : '1.0x Cash';
    setText('equity-card-label', `Trading Equity (${capShort} Base · ${levLbl})`);
    setText('pnl-base-label', `Trading Net PnL (${capShort} Base · 1%/d Goal)`);
    setText('chart-benchmark-title', `Recorded Equity vs. ${capFmt} Benchmark`);
    if (d.version) {
        setText('version-badge', `v${String(d.version)}`);
    }
    if (d.mode) {
        setText('mode-badge', String(d.mode));
    }
    const sc = d.quant_scorecard;
    if (sc &&
        Number.isFinite(sc.net_profit_factor) &&
        Number.isFinite(sc.win_rate_pct) &&
        Number.isFinite(sc.payoff_ratio) &&
        Number.isFinite(sc.wave_tp_hit_rate_pct) &&
        Number.isFinite(sc.max_drawdown_pct) &&
        Number.isFinite(sc.ema_tick_latency_us)) {
        setText('sc-pf', `${sc.net_profit_factor.toFixed(2)}x`);
        setText('sc-wr', `${sc.win_rate_pct.toFixed(1)}% · ${sc.winning_exits} / ${sc.losing_exits}`);
        setText('sc-payoff', `+${fmtUsd(sc.avg_win_usd)} / -${fmtUsd(Math.abs(sc.avg_loss_usd))} (${sc.payoff_ratio.toFixed(2)}x)`);
        setText('sc-wavetp', `${sc.wave_tp_hit_rate_pct.toFixed(1)}% · ${sc.wave_tp_hits} / ${sc.completed_round_trips}`);
        setText('sc-feedrag', typeof sc.fee_drag_pct === 'number' && Number.isFinite(sc.fee_drag_pct)
            ? `${sc.fee_drag_pct.toFixed(0)}%` : 'N/A');
        setText('sc-dd', `-${fmtUsd(Math.abs(sc.max_drawdown_usd))} (${sc.max_drawdown_pct.toFixed(2)}%) · ${sc.ema_tick_latency_us.toFixed(2)} µs`);
    }
    else {
        for (const id of ['pf', 'wr', 'payoff', 'wavetp', 'feedrag', 'dd'])
            setText(`sc-${id}`, '—');
    }
    setText('kpi-equity', knownUsd(tradingEquity));
    setText('kpi-pnl', `Cash ${knownUsd(cashUsd)} · Reserved ${knownUsd(reserve)}`);
    setText('kpi-reported-total', `Reported total ${knownUsd(finiteNumber(d.total_equity_usd))} · includes modeled sweep`);
    const desk = computeDeskNumbers(d);
    setText('kpi-buying-power', desk.buyingPowerUsd !== null
        ? `Buying Power ${fmtUsd(desk.buyingPowerUsd)} (${desk.isoMaxLeverage.toFixed(2)}x) · Margin ${desk.marginUtilPct !== null ? `${desk.marginUtilPct.toFixed(1)}%` : '0.0%'}`
        : 'Buying Power —');
    // Card 3: Daily +1% Goal & 0.94x HWM Drawdown Guard Buffer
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
        ? `Rolling 24h Δ ${fmtUsd(desk.rolling24hDeltaUsd, true)} · Goal ${desk.dailyTargetProgressPct !== null ? `${desk.dailyTargetProgressPct.toFixed(1)}%` : '0.0%'}`
        : 'Rolling 24h Δ —');
    setText('kpi-dd-buffer', d.hl_telemetry?.dd_guard_active
        ? `0.94x DD GUARD ACTIVE (0.75x Throttle)${desk.peakTradingEquityUsd !== null ? ` · Est. Peak ${fmtUsd(desk.peakTradingEquityUsd)}` : ''}`
        : desk.ddBufferUsd !== null && desk.peakTradingEquityUsd !== null
            ? `Est. 0.94x Guard Buffer ${fmtUsd(desk.ddBufferUsd)} · Peak ${fmtUsd(desk.peakTradingEquityUsd)}`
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
    setText('kpi-modeled-accrual', `Modeled carry accrual ${knownUsd(finiteNumber(b.accrued_yield_usd), true)}`);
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
    const hl = d.hl_telemetry || null;
    const isHlPerpMode = hl !== null || String(d.architecture || '').includes('Hyperliquid Perp CLOB');
    if (hl) {
        latestHlTelemetry = hl;
        renderHlStrategyPanels(hl);
    }
    const regBadge = document.getElementById('sensor-status-badge');
    if (regBadge) {
        if (isHlPerpMode && hl) {
            const btcStr = hl.btc_mid_px ? `BTC $${hl.btc_mid_px.toFixed(1)}` : 'BTC —';
            const solStr = solMid > 0 ? `SOL $${solMid.toFixed(2)}` : 'SOL —';
            if (!hl.warmup_ready) {
                regBadge.textContent = `Warming Candles (${hl.warm_5m_count}/${hl.total_universe_count}) · ${btcStr}`;
                regBadge.className = 'badge badge-blue mono';
            }
            else if (hl.fresh_books_count < 3) {
                regBadge.textContent = `HL L2 Feed Stale (${hl.fresh_books_count}/${hl.total_universe_count} fresh)`;
                regBadge.className = 'badge badge-red mono';
            }
            else {
                regBadge.textContent = `${hl.fresh_books_count}/${hl.total_universe_count} Books Live · ${btcStr} · ${solStr}`;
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
    setText('kpi-hft-eq', `${hfts.length} Open (${fmtUsd(investedUsd)})`);
    setText('kpi-hft-sub', `Open uPnL: ${knownUsd(combUpnl, true)} · Cap: 100% (No Reserve)`);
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
        flatWatchEl.innerHTML = renderFlatWatch(hl, hfts.length);
    }
    const eps = Number(d.ws_stream_telemetry?.events_per_second || 0);
    const procUs = (Number(d.ws_stream_telemetry?.last_tick_processing_ns || 0) / 1000).toFixed(2);
    const rttMs = Number(d.ws_stream_telemetry?.http_keepalive_latency_ms ??
        d.ws_stream_telemetry?.network_rtt_ms ??
        lastMeasuredRttMs ??
        0).toFixed(1);
    setText('kpi-sweep-eq', `${eps.toFixed(1)} ticks/s`);
    setText('kpi-spot-sub', `Rust: ${procUs} µs · RTT: ${rttMs} ms`);
    const enrichedTrades = enrichTradeHistory(d.trade_log || []);
    latestEnrichedTrades = enrichedTrades;
    const allTrades = enrichedTrades.slice().reverse();
    setText('tab-hft-cnt', String(hfts.length));
    const blotter = computeTradeBlotterStats(enrichedTrades);
    const roundTrips = sc && Number.isFinite(sc.completed_round_trips) ? sc.completed_round_trips : blotter.completedExits;
    setText('ledger-trips', `${roundTrips} Exits · ${blotter.entriesCount} Opens`);
    setText('ledger-split', blotter.winRatePct !== null
        ? `${blotter.wins}W / ${blotter.losses}L (${blotter.winRatePct.toFixed(1)}%)`
        : sc && Number.isFinite(sc.win_rate_pct)
            ? `${sc.winning_exits}W / ${sc.losing_exits}L (${sc.win_rate_pct.toFixed(1)}%)`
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
    const chartSnapshot = JSON.stringify(d.equity_history || []);
    if (chartSnapshot !== lastChartSnapshot) {
        const hist = d.equity_history || [];
        setRawEquityHistory(hist);
        renderChart(hist);
        lastChartSnapshot = chartSnapshot;
    }
    const posEl = document.getElementById('overview-hft-tbody');
    if (posEl)
        posEl.innerHTML = renderPositionRows(hfts, tradingEquity, renderTokenLink);
    renderTradeBlotterRows(allTrades);
    setText('hft-refresh-status', `Updated ${new Date().toLocaleTimeString()}`);
}
function connectDashboard() {
    if (typeof WebSocket === 'undefined' || !window.location || !window.location.host)
        return;
    const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const status = document.getElementById('ws-status');
    const connectStart = typeof performance !== 'undefined' ? performance.now() : Date.now();
    try {
        dashboardSocket = new WebSocket(`${scheme}//${window.location.host}/ws`);
    }
    catch {
        if (status)
            status.textContent = 'HTTP fallback';
        reconnectTimer = setTimeout(connectDashboard, 2000);
        reconnectTimer?.unref?.();
        return;
    }
    const socket = dashboardSocket;
    socket.onopen = () => {
        const now = typeof performance !== 'undefined' ? performance.now() : Date.now();
        lastMeasuredRttMs = Math.max(0.1, now - connectStart);
        if (status)
            status.textContent = 'Live WebSocket';
    };
    socket.onmessage = (event) => {
        if (socket !== dashboardSocket)
            return;
        try {
            const payload = JSON.parse(event.data);
            applySnapshot(payload);
        }
        catch {
            setText('hft-refresh-status', 'Snapshot unavailable — showing last snapshot');
            if (socket.readyState === 1)
                socket.close();
        }
    };
    socket.onerror = () => {
        if (socket.readyState === 1)
            socket.close();
    };
    socket.onclose = () => {
        if (socket !== dashboardSocket)
            return;
        if (status)
            status.textContent = 'HTTP fallback · reconnecting';
        if (reconnectTimer !== null)
            clearTimeout(reconnectTimer);
        reconnectTimer = setTimeout(connectDashboard, 2000);
        reconnectTimer?.unref?.();
        void refresh();
    };
}
async function refresh() {
    if (refreshInFlight ||
        typeof fetch === 'undefined' ||
        !window.location ||
        !window.location.host ||
        (dashboardSocket && dashboardSocket.readyState === 1)) {
        return;
    }
    refreshInFlight = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    timeout?.unref?.();
    const t0 = typeof performance !== 'undefined' ? performance.now() : Date.now();
    try {
        const res = await fetch('/api/v5/status', {
            credentials: 'same-origin',
            signal: controller.signal,
        });
        const t1 = typeof performance !== 'undefined' ? performance.now() : Date.now();
        lastMeasuredRttMs = Math.max(0.1, t1 - t0);
        if (res.status === 401) {
            window.location.reload();
            return;
        }
        if (!res.ok)
            throw new Error(`Status HTTP ${res.status}`);
        const d = (await res.json());
        if (!dashboardSocket || dashboardSocket.readyState !== 1) {
            applySnapshot(d);
        }
    }
    catch {
        setText('hft-refresh-status', 'Refresh failed — showing last snapshot');
    }
    finally {
        clearTimeout(timeout);
        refreshInFlight = false;
    }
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
        connectDashboard();
        void refresh();
        const timer = setInterval(() => {
            void refresh();
        }, 1000);
        timer?.unref?.();
    }
}
initDashboard();
//# sourceMappingURL=app.js.map