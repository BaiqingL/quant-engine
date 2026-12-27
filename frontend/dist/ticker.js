import { fmtUsd } from './chart.js';
import { escapeHtml, fmtPx, fmtShortUtc, rememberMarketFocus, selectPill, setText } from './html.js';
import { isEntryEvent } from './positions.js';
import { exitMarkPrice, matchesMarket } from './trades.js';
let latestEnrichedTrades = [];
let marketHost = 'app.hyperliquid.xyz';
export function setMarketNetwork(mainnet) {
    marketHost = mainnet ? 'app.hyperliquid.xyz' : 'app.hyperliquid-testnet.xyz';
}
function perpMarketUrl(symbol) {
    return `https://${marketHost}/trade/${encodeURIComponent(symbol)}`;
}
export function setTickerHistory(events) {
    latestEnrichedTrades = events;
}
export function renderTokenLink(meta) {
    const sym = (meta.symbol || '').trim();
    if (!sym || sym === '-')
        return '<b>-</b>';
    const target = (meta.poolAddress || meta.tokenAddress || '').trim();
    const isHl = meta.chain === 'hyperliquid' ||
        target.startsWith('HL_PERP:') ||
        target.startsWith('HL:');
    const href = isHl
        ? perpMarketUrl(sym)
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
    const bands = meta.levels === 'bands';
    const titleHint = bands ? `View ${sym} session VWAP and breakout bands` : entryStr
        ? `Click to view ${sym} chart with Entry @ ${fmtPx(entryStr)}`
        : `Click to view ${sym} market ticker`;
    return `<a class="token-link" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(titleHint)}" data-levels="${bands ? 'bands' : 'trade'}" data-sym="${escapeHtml(sym)}" data-chain="${escapeHtml(isHl ? 'hyperliquid' : meta.chain || '')}" data-side="${escapeHtml(sideStr)}" data-pool="${escapeHtml(meta.poolAddress || '')}" data-token="${escapeHtml(meta.tokenAddress || '')}" data-entry="${escapeHtml(entryStr)}" data-cur="${escapeHtml(curStr)}" data-tp="${escapeHtml(tpStr)}" data-sl="${escapeHtml(slStr)}" data-ts="${escapeHtml(meta.timestamp || '')}" ${target ? 'onclick="if(!event.metaKey&&!event.ctrlKey){event.preventDefault();openTickerModal(this.dataset);}"' : ''}><b>${escapeHtml(sym)}</b><span class="token-link-arrow">↗</span></a>${sideBadge}`;
}
export function getExecutionMarkersForMarket(token, pool, fallbackEntryPx, fallbackEntryEpoch, fallbackShort = false) {
    const markers = [];
    for (const t of latestEnrichedTrades) {
        if (!matchesMarket(t, token, pool))
            continue;
        const ep = t.timestamp ? Date.parse(t.timestamp) / 1000 : 0;
        if (!Number.isFinite(ep) || ep <= 0)
            continue;
        const timeTag = fmtShortUtc(t.timestamp);
        if (isEntryEvent(t.action)) {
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
                    isExit: false,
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
            const exitVerb = isWave ? 'SELL 60% TP' : t.action === 'HL_PERP_PARTIAL_EXIT'
                ? 'PARTIAL EXIT' : isShortExit ? 'COVER EXIT' : 'SELL EXIT';
            if (sellPx !== null) {
                markers.push({
                    epochSec: ep,
                    price: sellPx,
                    isBuy: isShortExit,
                    isExit: true,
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
            isBuy: !fallbackShort,
            isExit: false,
            label: `${fallbackShort ? 'SHORT' : 'BUY IN'} @ ${fmtPx(fallbackEntryPx)} (${fallbackTag})`,
            subLabel: fallbackTag,
            color: '#3b82f6',
        });
    }
    return markers;
}
function levelLabels(bands, short, perp) {
    if (bands)
        return { entry: '00Z VWAP', current: 'Mid', tp: 'Upper band', sl: 'Lower band' };
    return {
        entry: short ? 'Short entry' : perp ? 'Long entry' : 'Buy in',
        current: short ? 'Cover / Mark' : 'Sell / Mark',
        tp: 'Target (TP)',
        sl: 'Stop-loss',
    };
}
function renderEntryBarrierSvg(entryPx, curPx, tpPx, slPx, candles, markers, labels, w, h) {
    if (candles.length >= 2) {
        const step = Math.max(1, candles[1][0] - candles[0][0]);
        markers = markers.filter(m => m.epochSec >= candles[0][0]
            && m.epochSec < candles[candles.length - 1][0] + step);
    }
    const compact = w < 680;
    const padL = compact ? 9 : 18;
    const padR = compact ? 112 : 235;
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
        return '<div style="color:#a1a1aa;padding:210px 0;text-align:center;">No price levels available</div>';
    }
    const minP = Math.min(...prices);
    const maxP = Math.max(...prices);
    const span = Math.max((maxP - minP) * 1.32, (entryPx || minP) * 0.001, 1e-9);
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
      <line x1="${padL}" y1="${gy.toFixed(1)}" x2="${w - padR}" y2="${gy.toFixed(1)}" stroke="#1c2536" stroke-width="1" />`;
        if (![tpPx, entryPx, curPx, slPx].some(px => px > 0 && Math.abs(toY(px) - gy) < 18)) {
            gridHtml += `<text x="${w - padR + 20}" y="${(gy + 3.5).toFixed(1)}" fill="#899ab2" font-size="11" font-family="JetBrains Mono, monospace">${escapeHtml(fmtPx(gPrice))}</text>`;
        }
    }
    let candlesHtml = '';
    let emaHtml = '';
    let xAxisHtml = '';
    let markersHtml = '';
    if (candles.length >= 2) {
        const xStep = plotW / (candles.length - 1);
        const bodyW = Math.max(1, Math.min(11, xStep * 0.62));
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
        const tickCount = Math.min(candles.length, 6, Math.max(2, Math.floor(plotW / 112)));
        for (let t = 0; t < tickCount; t++) {
            const idx = Math.round((t / Math.max(tickCount - 1, 1)) * (candles.length - 1));
            const tx = padL + idx * xStep;
            const anchor = t === 0 ? 'start' : t === tickCount - 1 ? 'end' : 'middle';
            const iso = new Date(candles[idx][0] * 1000).toISOString();
            const tsStr = plotW < 210 ? iso.slice(11, 16) : iso.slice(5, 16).replace('T', ' ');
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
                const label = compact ? (m.isExit ? 'Exit' : 'Entry') + ' ' + fmtPx(m.price) : m.label;
                const boxW = Math.min(plotW - 12, label.length * 6.8 + 32);
                const boxX = Math.min(w - padR - boxW - 6, Math.max(padL + 6, mx - boxW * 0.5));
                const arrow = m.isBuy ? '▲' : '▼';
                markersHtml += `
          <line x1="${mx.toFixed(1)}" y1="${padT}" x2="${mx.toFixed(1)}" y2="${padT + plotH}" stroke="${m.color}" stroke-width="1.3" stroke-dasharray="3,3" opacity="0.75" />
          <circle cx="${mx.toFixed(1)}" cy="${my.toFixed(1)}" r="6" fill="${m.color}" stroke="#09090b" stroke-width="2" />
          <rect x="${boxX.toFixed(1)}" y="${(badgeY - 14).toFixed(1)}" width="${boxW.toFixed(1)}" height="20" rx="4" fill="rgba(9,9,11,0.92)" stroke="${m.color}" stroke-width="1.2" />
          <text x="${(boxX + 8).toFixed(1)}" y="${badgeY.toFixed(1)}" fill="${m.color}" font-size="10.8" font-family="JetBrains Mono, monospace" font-weight="600"><title>${escapeHtml(m.label)}</title>${arrow} ${escapeHtml(label)}</text>`;
            }
        });
    }
    // Technical-indicator style right-axis barrier lines & tags
    const rawLevels = [
        { px: tpPx, label: labels.tp.toUpperCase(), color: '#10b981', bg: 'rgba(16,185,129,0.16)', dash: '6,4' },
        { px: entryPx, label: labels.entry.toUpperCase(), color: '#60a5fa', bg: 'rgba(59,130,246,0.18)', dash: '6,3' },
        { px: curPx, label: labels.current.toUpperCase(), color: '#fafafa', bg: 'rgba(255,255,255,0.12)', dash: '2,3' },
        { px: slPx, label: labels.sl.toUpperCase(), color: '#f43f5e', bg: 'rgba(244,63,94,0.16)', dash: '6,4' },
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
      <text x="${w - padR + 20}" y="${(l.labelY + 4).toFixed(1)}" fill="${l.color}" font-size="11" letter-spacing="0.2" font-family="JetBrains Mono, monospace" font-weight="600">${compact ? '' : escapeHtml(l.label) + ' '}${escapeHtml(fmtPx(l.px))}</text>`)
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
let restoreFocus;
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
    labels: levelLabels(false, false, true),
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
    chartBox.innerHTML = renderEntryBarrierSvg(modalState.entryPx, modalState.curPx, modalState.tpPx, modalState.slPx, visible, modalState.markers, modalState.labels, chartBox.clientWidth || 1050, chartBox.clientHeight || 500);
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
export function zoomModalChart(factor) {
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
export function panModalChart(deltaBars) {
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
export function resetModalZoom() {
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
    if (typeof ResizeObserver !== 'undefined') {
        new ResizeObserver(() => {
            if (chartBox.clientWidth)
                redrawModalViewport();
        }).observe(chartBox);
    }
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
export function setModalTimeframe(tf, btn) {
    activeModalTimeframe = tf;
    selectPill(btn);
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
    const bands = dataset.levels === 'bands';
    const isHlModal = dataset.chain === 'hyperliquid' || pool.startsWith('HL_PERP:') || token.startsWith('HL:');
    const short = dataset.side === 'SHORT' || (tpPx > 0 && slPx > tpPx);
    const labels = levelLabels(bands, short, isHlModal);
    const markers = getExecutionMarkersForMarket(token, pool, entryPx, dataset.cur ? clickedEpoch : 0, short);
    // Short opens are sells and covers are buys. Match the clicked exit by event time.
    const exit = markers.find(m => m.isExit && m.epochSec === clickedEpoch);
    if (!curPx && exit)
        curPx = exit.price;
    const focusEpoch = bands ? 0 : clickedEpoch || markers.at(-1)?.epochSec || 0;
    modalState = { entryPx, curPx, tpPx, slPx, focusEpoch, markers, labels };
    modalAllCandles = [];
    modalViewStart = 0;
    modalViewEnd = 0;
    const timeDesc = ts ? ` · ${fmtShortUtc(ts)}` : '';
    setText('modal-sym-title', isHlModal
        ? `${sym}-PERP · ${activeModalTimeframe}${timeDesc}`
        : `${sym} / SOL · ${activeModalTimeframe}${timeDesc}`);
    setText('modal-entry-pill', `${labels.entry}: ${fmtPx(entryPx)}`);
    setText('modal-cur-pill', `${labels.current}: ${fmtPx(curPx)}`);
    setText('modal-tp-pill', `${labels.tp}: ${fmtPx(tpPx)}`);
    setText('modal-sl-pill', `${labels.sl}: ${fmtPx(slPx)}`);
    setText('modal-status', 'Loading candles…');
    const target = pool || token;
    const extLink = document.getElementById('modal-dex-ext');
    if (extLink) {
        extLink.textContent = isHlModal ? 'Hyperliquid ↗' : 'DexScreener ↗';
        extLink.href = isHlModal
            ? perpMarketUrl(sym)
            : target
                ? `https://dexscreener.com/solana/${encodeURIComponent(target)}`
                : `https://dexscreener.com/solana?q=${encodeURIComponent(sym)}`;
    }
    if (!modal.open) {
        restoreFocus = rememberMarketFocus();
        modal.showModal?.();
    }
    redrawModalViewport();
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
                    setText('modal-cur-pill', `${labels.current}: ${fmtPx(curPx)}`);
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
                    setText('modal-cur-pill', `${labels.current}: ${fmtPx(curPx)}`);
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
                    setText('modal-cur-pill', `${labels.current}: ${fmtPx(curPx)}`);
                    centerViewportOnEpoch(candles, focusEpoch, 56);
                    redrawModalViewport();
                }
            }
        }
    }
    catch {
        // Keep the reference levels visible on a network failure.
    }
    finally {
        if (requestId === modalRequestId) {
            setText('modal-status', modalAllCandles.length >= 2
                ? 'UTC · EMA 9 · Volume'
                : 'Candle history unavailable · Reference levels only');
        }
    }
}
export function closeTickerModal() {
    ++modalRequestId;
    const modal = document.getElementById('ticker-modal');
    if (modal?.open)
        modal.close();
    activeModalDataset = null;
    restoreFocus?.();
    restoreFocus = undefined;
}
//# sourceMappingURL=ticker.js.map