import { escapeHtml } from './html.js';
let initialCapital = 10000;
let currentChartRange = 'ALL';
let rawEquityHistory = [];
let activeChartGeom = null;
let lastHoverClientX = null;
export function setChartContext(ctx) {
    if (ctx.initialCapital != null && Number.isFinite(ctx.initialCapital)) {
        initialCapital = ctx.initialCapital;
    }
    // Legacy callers may supply current PnL. Historical tooltips use only
    // components stored on the selected point.
}
export function setRawEquityHistory(hist) {
    rawEquityHistory = Array.isArray(hist) ? hist : [];
}
export function fmtUsd(v, signed = false) {
    const raw = Number(v ?? 0);
    const n = Number.isFinite(raw) ? raw : 0;
    const s = Math.abs(n).toLocaleString('en-US', {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });
    if (n < 0)
        return '-$' + s;
    return (signed ? '+$' : '$') + s;
}
function fmtTimeShort(ts) {
    if (!ts)
        return '';
    const clean = String(ts).replace('T', ' ').replace('Z', '');
    return clean.length >= 19 ? clean.slice(11, 19) : clean;
}
function fmtAxisLabel(ts, spanSec) {
    if (!ts)
        return '';
    const clean = String(ts).replace('T', ' ').replace('Z', '');
    if (spanSec > 86400 && clean.length >= 16) {
        // Multi-day ranges (7D / ALL): show MM-DD HH:MM (e.g. "12-09 21:00")
        return clean.slice(5, 16);
    }
    return fmtTimeShort(ts);
}
function fmtTimeFull(ts) {
    if (!ts)
        return 'Live UTC';
    return String(ts).replace('T', ' ').replace('Z', '') + ' UTC';
}
function filterHistoryByRange(hist, range) {
    if (!Array.isArray(hist) || hist.length <= 2 || range === 'ALL')
        return hist || [];
    const windowSec = range === '15M'
        ? 900
        : range === '1H'
            ? 3600
            : range === '6H'
                ? 21600
                : range === '24H'
                    ? 86400
                    : 7 * 86400;
    const lastEp = Number(hist[hist.length - 1]?.epoch || 0);
    if (!lastEp)
        return hist;
    const filtered = hist.filter((p) => lastEp - Number(p.epoch || 0) <= windowSec);
    if (filtered.length >= 2)
        return filtered;
    return hist.slice(-Math.min(hist.length, 2));
}
function downsampleForPlot(hist, maxBuckets = 320) {
    if (hist.length <= maxBuckets * 2)
        return hist;
    const minEp = Number(hist[0].epoch || 0);
    const maxEp = Number(hist[hist.length - 1].epoch || 0);
    const span = maxEp - minEp;
    if (!(span > 0))
        return hist.slice(-maxBuckets);
    const bucketWidth = span / maxBuckets;
    const out = [hist[0]];
    let i = 1;
    while (i < hist.length - 1) {
        const bId = Math.floor((Number(hist[i].epoch || 0) - minEp) / bucketWidth);
        let j = i + 1;
        while (j < hist.length - 1 &&
            Math.floor((Number(hist[j].epoch || 0) - minEp) / bucketWidth) === bId) {
            j++;
        }
        let minIdx = i;
        let maxIdx = i;
        for (let k = i; k < j; k++) {
            const v = Number(hist[k].total_equity_usd ?? initialCapital);
            if (v < Number(hist[minIdx].total_equity_usd ?? initialCapital))
                minIdx = k;
            if (v > Number(hist[maxIdx].total_equity_usd ?? initialCapital))
                maxIdx = k;
        }
        const lastIdx = j - 1;
        const picks = Array.from(new Set([minIdx, maxIdx, lastIdx])).sort((a, b) => a - b);
        for (const pk of picks)
            out.push(hist[pk]);
        i = j;
    }
    out.push(hist[hist.length - 1]);
    return out;
}
function buildSmoothPath(pts) {
    if (!pts.length)
        return '';
    if (pts.length === 1)
        return `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
    if (pts.length === 2) {
        return `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)} L ${pts[1].x.toFixed(1)} ${pts[1].y.toFixed(1)}`;
    }
    let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
    for (let i = 0; i < pts.length - 1; i++) {
        const p0 = pts[Math.max(0, i - 1)];
        const p1 = pts[i];
        const p2 = pts[i + 1];
        const p3 = pts[Math.min(pts.length - 1, i + 2)];
        const rawCp1x = p1.x + (p2.x - p0.x) / 6;
        const cp1y = p1.y + (p2.y - p0.y) / 6;
        const rawCp2x = p2.x - (p3.x - p1.x) / 6;
        const cp2y = p2.y - (p3.y - p1.y) / 6;
        // Clamp X control points to [p1.x, p2.x] so irregular time spacing never loops backward in X
        const cp1x = Math.min(p2.x, Math.max(p1.x, rawCp1x));
        const cp2x = Math.min(p2.x, Math.max(p1.x, rawCp2x));
        d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`;
    }
    return d;
}
export function setChartRange(range, btn) {
    currentChartRange = range;
    if (btn && btn.parentElement) {
        btn.parentElement.querySelectorAll('.range-pill').forEach((el) => el.classList.remove('active'));
        btn.classList.add('active');
    }
    else if (typeof document !== 'undefined') {
        document.querySelectorAll('[aria-label="Chart Time Range"] .range-pill, [aria-label="Chart range"] .range-pill').forEach((el) => el.classList.remove('active'));
        if (btn)
            btn.classList.add('active');
    }
    renderChart(rawEquityHistory);
}
export function renderChart(fullHist) {
    const box = document.getElementById('chart-box');
    if (!box)
        return;
    const validPoints = (fullHist || []).filter((p) => {
        const ep = Number(p?.epoch ?? 0);
        const eq = Number(p?.total_equity_usd ?? initialCapital);
        return Number.isFinite(ep) && ep >= 0 && ep <= 253402300799 && Number.isFinite(eq);
    });
    const rawFiltered = filterHistoryByRange(validPoints, currentChartRange);
    if (!rawFiltered || rawFiltered.length < 2) {
        activeChartGeom = null;
        box.innerHTML =
            '<div style="color:#a1a1aa;padding:65px 0;text-align:center;">Collecting live equity data points...</div>';
        return;
    }
    const hist = downsampleForPlot(rawFiltered).map((p) => ({
        ...p,
        timestamp: p.timestamp || new Date(Number(p.epoch || 0) * 1000).toISOString(),
    }));
    const w = Math.max(box.clientWidth || 920, 320);
    const h = 270;
    const padL = 82;
    const padR = 82;
    const padT = 20;
    const padB = 34;
    const plotW = Math.max(w - padL - padR, 100);
    const plotH = h - padT - padB;
    const bottomY = padT + plotH;
    const eqs = hist.map((p) => Number(p.total_equity_usd ?? initialCapital));
    const benchmarks = hist.map((p) => Number(p.btc_benchmark_usd ?? initialCapital));
    const legEq = document.getElementById('leg-eq');
    if (legEq)
        legEq.textContent = fmtUsd(eqs[eqs.length - 1]);
    const legBenchmark = document.getElementById('leg-benchmark');
    if (legBenchmark)
        legBenchmark.textContent = fmtUsd(benchmarks[benchmarks.length - 1]);
    const all = eqs.concat(benchmarks);
    const rawMin = Math.min(...all);
    const rawMax = Math.max(...all);
    const padVal = Math.max((rawMax - rawMin) * 0.18, 12);
    const minV = rawMin - padVal;
    const maxV = rawMax + padVal;
    const span = Math.max(maxV - minV, 1);
    const minEp = Number(hist[0]?.epoch ?? 0);
    const maxEp = Number(hist[hist.length - 1]?.epoch ?? 0);
    const spanEp = maxEp - minEp;
    const useTimeX = Number.isFinite(spanEp) && spanEp > 1;
    const xStep = plotW / Math.max(hist.length - 1, 1);
    const toX = (i) => {
        if (useTimeX) {
            const ep = Number(hist[i]?.epoch ?? minEp);
            return padL + Math.min(1, Math.max(0, (ep - minEp) / spanEp)) * plotW;
        }
        return padL + i * xStep;
    };
    const toY = (v) => padT + plotH - ((v - minV) / span) * plotH;
    const ptsEq = eqs.map((v, i) => ({ x: toX(i), y: toY(v), v }));
    const ptsBenchmark = benchmarks.map((v, i) => ({
        x: toX(i),
        y: toY(v),
        v,
    }));
    const pathEq = buildSmoothPath(ptsEq);
    const pathBenchmark = buildSmoothPath(ptsBenchmark);
    const areaEq = `${pathEq} L ${ptsEq[ptsEq.length - 1].x.toFixed(1)} ${bottomY} L ${ptsEq[0].x.toFixed(1)} ${bottomY} Z`;
    const areaBenchmark = `${pathBenchmark} L ${ptsBenchmark[ptsBenchmark.length - 1].x.toFixed(1)} ${bottomY} L ${ptsBenchmark[0].x.toFixed(1)} ${bottomY} Z`;
    const gridLevels = 4;
    let gridSvg = '';
    for (let g = 0; g <= gridLevels; g++) {
        const frac = g / gridLevels;
        const gy = (padT + frac * plotH).toFixed(1);
        const gVal = maxV - frac * span;
        const lbl = fmtUsd(gVal);
        gridSvg += `
      <line x1="${padL}" y1="${gy}" x2="${w - padR}" y2="${gy}" stroke="#27272a" stroke-width="1" stroke-dasharray="3 3" />
      <text x="${padL - 10}" y="${Number(gy) + 4}" text-anchor="end" fill="#a1a1aa" font-size="11" letter-spacing="0.2" font-family="JetBrains Mono, monospace">${escapeHtml(lbl)}</text>
      <text x="${w - padR + 10}" y="${Number(gy) + 4}" text-anchor="start" fill="#a1a1aa" font-size="11" letter-spacing="0.2" font-family="JetBrains Mono, monospace">${escapeHtml(lbl)}</text>
    `;
    }
    let xTicksSvg = '';
    if (useTimeX && spanEp > 86400) {
        const tickCount = 5;
        const ticks = [];
        for (let t = 0; t < tickCount; t++) {
            const frac = t / (tickCount - 1);
            const px = (padL + frac * plotW).toFixed(1);
            const anchor = t === 0 ? 'start' : t === tickCount - 1 ? 'end' : 'middle';
            const targetEp = minEp + frac * spanEp;
            const iso = new Date(targetEp * 1000).toISOString();
            const lbl = fmtAxisLabel(iso, spanEp);
            ticks.push(`<text x="${px}" y="${h - 8}" text-anchor="${anchor}" fill="#71717a" font-size="10.5" font-family="JetBrains Mono, monospace">${escapeHtml(lbl)}</text>`);
        }
        xTicksSvg = ticks.join('');
    }
    else {
        const xTickIndices = [];
        const tickCount = Math.min(hist.length, 5);
        for (let t = 0; t < tickCount; t++) {
            const idx = Math.round((t / Math.max(tickCount - 1, 1)) * (hist.length - 1));
            if (!xTickIndices.includes(idx))
                xTickIndices.push(idx);
        }
        xTicksSvg = xTickIndices
            .map((idx, k) => {
            const px = ptsEq[idx].x.toFixed(1);
            const anchor = k === 0 ? 'start' : k === xTickIndices.length - 1 ? 'end' : 'middle';
            const lbl = fmtAxisLabel(hist[idx].timestamp, spanEp) || `#${idx + 1}`;
            return `<text x="${px}" y="${h - 8}" text-anchor="${anchor}" fill="#71717a" font-size="10.5" font-family="JetBrains Mono, monospace">${escapeHtml(lbl)}</text>`;
        })
            .join('');
    }
    activeChartGeom = {
        w,
        hist,
        ptsEq,
        ptsBenchmark,
    };
    box.innerHTML = `
    <svg id="equity-svg" width="100%" height="${h}" viewBox="0 0 ${w} ${h}" style="display:block;overflow:visible;">
      <defs>
        <linearGradient id="eq-grad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#10b981" stop-opacity="0.24"/>
          <stop offset="100%" stop-color="#10b981" stop-opacity="0.0"/>
        </linearGradient>
        <linearGradient id="benchmark-grad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#71717a" stop-opacity="0.12"/>
          <stop offset="100%" stop-color="#71717a" stop-opacity="0.0"/>
        </linearGradient>
      </defs>
      ${gridSvg}
      <path d="${areaBenchmark}" fill="url(#benchmark-grad)" />
      <path d="${areaEq}" fill="url(#eq-grad)" />
      <path d="${pathBenchmark}" fill="none" stroke="#71717a" stroke-width="1.6" stroke-dasharray="4 4" />
      <path d="${pathEq}" fill="none" stroke="#10b981" stroke-width="2.25" />
      ${xTicksSvg}
      <line id="chart-crosshair" x1="0" y1="${padT}" x2="0" y2="${bottomY}" stroke="#52525b" stroke-width="1" stroke-dasharray="3 3" visibility="hidden" />
      <circle id="chart-halo-benchmark" cx="0" cy="0" r="8" fill="rgba(161, 161, 170, 0.18)" visibility="hidden" />
      <circle id="chart-halo-eq" cx="0" cy="0" r="9" fill="rgba(16, 185, 129, 0.22)" visibility="hidden" />
      <circle id="chart-dot-benchmark" cx="0" cy="0" r="4" fill="#a1a1aa" stroke="#09090b" stroke-width="2" visibility="hidden" />
      <circle id="chart-dot-eq" cx="0" cy="0" r="4.5" fill="#10b981" stroke="#09090b" stroke-width="2" visibility="hidden" />
    </svg>
    <div id="chart-tooltip" class="chart-tooltip"></div>
  `;
    if (lastHoverClientX !== null) {
        handleChartPointer(lastHoverClientX);
    }
}
export function handleChartPointer(clientX) {
    lastHoverClientX = clientX;
    if (!activeChartGeom)
        return;
    const box = document.getElementById('chart-box');
    const cross = document.getElementById('chart-crosshair');
    const haloEq = document.getElementById('chart-halo-eq');
    const haloBenchmark = document.getElementById('chart-halo-benchmark');
    const dotEq = document.getElementById('chart-dot-eq');
    const dotBenchmark = document.getElementById('chart-dot-benchmark');
    const tt = document.getElementById('chart-tooltip');
    if (!box || !cross || !dotEq || !dotBenchmark || !tt)
        return;
    const rect = box.getBoundingClientRect();
    const relX = ((clientX - rect.left) / Math.max(rect.width, 1)) * activeChartGeom.w;
    const { ptsEq, ptsBenchmark, hist, w } = activeChartGeom;
    let bestIdx = 0;
    let bestDist = Infinity;
    for (let i = 0; i < ptsEq.length; i++) {
        const d = Math.abs(ptsEq[i].x - relX);
        if (d < bestDist) {
            bestDist = d;
            bestIdx = i;
        }
    }
    const pEq = ptsEq[bestIdx];
    const pBenchmark = ptsBenchmark[bestIdx];
    const item = hist[bestIdx] || {};
    const eqVal = Number(item.total_equity_usd ?? pEq.v);
    const benchmarkVal = Number(item.btc_benchmark_usd ?? pBenchmark.v);
    const netPnl = item.net_pnl_usd != null ? Number(item.net_pnl_usd) : eqVal - initialCapital;
    const upnlVal = item.unrealized_pnl_usd;
    const rpnlVal = item.realized_pnl_usd;
    const netAlpha = eqVal - benchmarkVal;
    cross.setAttribute('x1', pEq.x.toFixed(1));
    cross.setAttribute('x2', pEq.x.toFixed(1));
    cross.setAttribute('visibility', 'visible');
    if (haloEq) {
        haloEq.setAttribute('cx', pEq.x.toFixed(1));
        haloEq.setAttribute('cy', pEq.y.toFixed(1));
        haloEq.setAttribute('visibility', 'visible');
    }
    if (haloBenchmark) {
        haloBenchmark.setAttribute('cx', pBenchmark.x.toFixed(1));
        haloBenchmark.setAttribute('cy', pBenchmark.y.toFixed(1));
        haloBenchmark.setAttribute('visibility', 'visible');
    }
    dotEq.setAttribute('cx', pEq.x.toFixed(1));
    dotEq.setAttribute('cy', pEq.y.toFixed(1));
    dotEq.setAttribute('visibility', 'visible');
    dotBenchmark.setAttribute('cx', pBenchmark.x.toFixed(1));
    dotBenchmark.setAttribute('cy', pBenchmark.y.toFixed(1));
    dotBenchmark.setAttribute('visibility', 'visible');
    const openPnlRow = typeof upnlVal === 'number' && Number.isFinite(upnlVal) ? `
    <div class="tt-row">
      <span class="tt-label">Recorded Open PnL</span>
      <span class="mono ${upnlVal >= 0 ? 'pos' : 'neg'}">${fmtUsd(upnlVal, true)}</span>
    </div>` : '';
    const realizedPnlRow = typeof rpnlVal === 'number' && Number.isFinite(rpnlVal) ? `
    <div class="tt-row">
      <span class="tt-label">Recorded Realized PnL</span>
      <span class="mono ${rpnlVal >= 0 ? 'pos' : 'neg'}">${fmtUsd(rpnlVal, true)}</span>
    </div>` : '';
    tt.innerHTML = `
    <div class="tt-time mono">${escapeHtml(fmtTimeFull(item.timestamp))}</div>
    <div class="tt-row">
      <span class="tt-label"><span class="legend-dot" style="background:var(--green);"></span>Recorded Portfolio Equity</span>
      <span class="mono"><b>${fmtUsd(eqVal)}</b></span>
    </div>
    <div class="tt-row">
      <span class="tt-label"><span class="legend-dot" style="background:#a1a1aa;"></span>Benchmark (${fmtUsd(initialCapital)})</span>
      <span class="mono">${fmtUsd(benchmarkVal)}</span>
    </div>
    <div class="tt-divider"></div>
    <div class="tt-row">
      <span class="tt-label">Recorded Difference vs. Benchmark</span>
      <span class="mono ${netAlpha >= 0 ? 'pos' : 'neg'}"><b>${fmtUsd(netAlpha, true)}</b></span>
    </div>${openPnlRow}${realizedPnlRow}
    <div class="tt-row">
      <span class="tt-label">Recorded Total Net PnL</span>
      <span class="mono ${netPnl >= 0 ? 'pos' : 'neg'}"><b>${fmtUsd(netPnl, true)}</b></span>
    </div>
  `;
    tt.classList.add('visible');
    const pixelX = (pEq.x / w) * rect.width;
    const ttWidth = tt.offsetWidth || 235;
    let leftPx = pixelX + 16;
    if (leftPx + ttWidth > rect.width - 12) {
        leftPx = Math.max(12, pixelX - ttWidth - 16);
    }
    tt.style.left = `${leftPx}px`;
}
function hideChartPointer() {
    lastHoverClientX = null;
    const cross = document.getElementById('chart-crosshair');
    const haloEq = document.getElementById('chart-halo-eq');
    const haloBenchmark = document.getElementById('chart-halo-benchmark');
    const dotEq = document.getElementById('chart-dot-eq');
    const dotBenchmark = document.getElementById('chart-dot-benchmark');
    const tt = document.getElementById('chart-tooltip');
    if (cross)
        cross.setAttribute('visibility', 'hidden');
    if (haloEq)
        haloEq.setAttribute('visibility', 'hidden');
    if (haloBenchmark)
        haloBenchmark.setAttribute('visibility', 'hidden');
    if (dotEq)
        dotEq.setAttribute('visibility', 'hidden');
    if (dotBenchmark)
        dotBenchmark.setAttribute('visibility', 'hidden');
    if (tt)
        tt.classList.remove('visible');
}
export function bindChartEvents() {
    const box = document.getElementById('chart-box');
    if (!box)
        return;
    box.addEventListener('mousemove', (e) => handleChartPointer(e.clientX));
    box.addEventListener('touchmove', (e) => {
        if (e.touches && e.touches[0])
            handleChartPointer(e.touches[0].clientX);
    }, { passive: true });
    box.addEventListener('mouseleave', hideChartPointer);
    box.addEventListener('touchend', hideChartPointer);
    window.addEventListener('resize', () => {
        if (rawEquityHistory.length)
            renderChart(rawEquityHistory);
    });
}
//# sourceMappingURL=chart.js.map