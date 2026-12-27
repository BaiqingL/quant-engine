import { fmtUsd } from './chart.js';
import { isExecution, isPartialExit } from './trades.js';
import { escapeHtml } from './html.js';
import { unavailableMarket } from './scanner.js';
import type {
  Balances,
  EquityPoint,
  HftPosition,
  HlDashboardTelemetry,
  PortfolioSummary,
  TradeEvent,
} from './types.js';

export interface TokenLinkInput {
  levels?: 'bands' | 'trade';
  symbol?: string | null;
  chain?: string | null;
  side?: string | null;
  poolAddress?: string | null;
  tokenAddress?: string | null;
  entryPx?: number | null;
  currentPx?: number | null;
  tpPx?: number | null;
  slPx?: number | null;
  timestamp?: string | null;
}

export interface DeskNumbers {
  initialCapital: number | null;
  tradingEquity: number | null;
  tradingPnl: number | null;
  tradingRoiPct: number | null;
  realizedPnl: number | null;
  openUpnl: number | null;
  cashUsd: number | null;
  investedMarginUsd: number | null;
  reserveUsd: number | null;
  feesPaidUsd: number | null;
  buyingPowerUsd: number | null;
  isoMaxLeverage: number;
  openCount: number;
  longCount: number;
  shortCount: number;
  longNotionalUsd: number;
  shortNotionalUsd: number;
  grossNotionalUsd: number;
  netDeltaUsd: number;
  effectiveLeverage: number | null;
  marginUtilPct: number | null;
  totalRiskToStopUsd: number;
  totalLockedProfitUsd: number;
  totalRewardToTpUsd: number;
  cumFundingUsd: number;
  dailyTargetUsd: number | null;
  todayUtcPnlUsd: number | null;
  dailyPnlEstimated: boolean;
  dailyTargetProgressPct: number | null;
  rolling24hDeltaUsd: number | null;
  peakTradingEquityUsd: number | null;
  currentDdPct: number | null;
  guardReferenceUsd: number | null;
  ddGuardTriggerUsd: number | null;
  ddBufferUsd: number | null;
}

export interface TradeBlotterStats {
  completedExits: number;
  entriesCount: number;
  wins: number;
  losses: number;
  winRatePct: number | null;
  netRealizedUsd: number | null;
  totalFeesUsd: number | null;
  avgNetPnlUsd: number | null;
  bestWinUsd: number | null;
  worstLossUsd: number | null;
  avgHoldSec: number | null;
}

type Num = number | null;
type Side = 'LONG' | 'SHORT';

const DASH = '—';
const DAY_MS = 86_400_000;

function finite(v: unknown): Num {
  return typeof v === 'number' && Number.isFinite(v) ? v : null;
}

function positive(v: unknown): Num {
  const n = finite(v);
  return n !== null && n > 0 ? n : null;
}

function nonnegative(v: unknown): Num {
  const n = finite(v);
  return n !== null && n >= 0 ? n : null;
}

function round2(n: number): number {
  return Math.round((n + Number.EPSILON) * 100) / 100;
}

export function isEntryEvent(action?: string | null): boolean {
  const a = String(action || '').toUpperCase();
  return (
    a.includes('BUY') ||
    a.endsWith('_LONG') ||
    a.endsWith('_SHORT') ||
    a.endsWith('_OPEN') ||
    a.endsWith('_ENTRY')
  );
}

interface PositionModel {
  side: Side;
  size: Num;
  entry: Num;
  mark: Num;
  stop: Num;
  tp: Num;
  margin: number;
  notional: number;
  effLev: Num;
  locked: boolean;
  stopFromEntryUsd: Num;
  riskFromMarkUsd: Num;
  targetFromEntryUsd: Num;
  targetFromMarkUsd: Num;
}

function buildPositionModel(h: HftPosition): PositionModel {
  const rawSide = String(h.side || '').toUpperCase();
  const entry = positive(h.entry_px_usd);
  const mark = positive(h.current_px_usd) ?? entry;
  const stop = positive(h.stop_loss_px_usd);
  const tp = positive(h.resting_tp_px_usd) ?? positive(h.target_wave_tp_px_usd);

  const side: Side =
    rawSide === 'SHORT'
      ? 'SHORT'
      : rawSide === 'LONG'
        ? 'LONG'
        : tp !== null && stop !== null && stop > tp
          ? 'SHORT'
          : 'LONG';

  const explicitQty = positive(h.size_coins);
  const margin = nonnegative(h.remaining_cost_usd) ?? 0;
  const size =
    explicitQty !== null
      ? explicitQty
      : entry !== null && margin > 0
        ? margin / entry
        : null;

  const notional =
    size !== null && mark !== null
      ? round2(size * mark)
      : positive(h.current_value_usd) ?? margin;

  const effLev = margin > 0 ? notional / margin : null;

  const sign = side === 'LONG' ? 1 : -1;
  const locked =
    entry !== null && stop !== null
      ? side === 'LONG'
        ? stop > entry
        : stop < entry
      : false;

  const stopFromEntryUsd =
    size !== null && entry !== null && stop !== null
      ? round2(sign * (stop - entry) * size)
      : null;

  const riskFromMarkUsd =
    size !== null && mark !== null && stop !== null
      ? round2(Math.max(0, sign * (mark - stop) * size))
      : null;

  const targetFromEntryUsd =
    size !== null && entry !== null && tp !== null
      ? round2(sign * (tp - entry) * size)
      : null;

  const targetFromMarkUsd =
    size !== null && mark !== null && tp !== null
      ? round2(sign * (tp - mark) * size)
      : null;

  return {
    side,
    size,
    entry,
    mark,
    stop,
    tp,
    margin,
    notional,
    effLev,
    locked,
    stopFromEntryUsd,
    riskFromMarkUsd,
    targetFromEntryUsd,
    targetFromMarkUsd,
  };
}

function fmtPxCompact(px: Num): string {
  if (px === null || px <= 0) return DASH;
  if (px >= 1000) {
    return `$${px.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }
  if (px >= 1) return `$${px.toFixed(4)}`;
  if (px >= 0.01) return `$${px.toFixed(6)}`;
  return `$${px.toFixed(7)}`;
}

function fmtSize(sz: Num): string {
  if (sz === null || sz <= 0) return DASH;
  if (sz >= 100) return sz.toLocaleString('en-US', { maximumFractionDigits: 2 });
  if (sz >= 1) return sz.toLocaleString('en-US', { maximumFractionDigits: 4 });
  return sz.toFixed(5);
}

function fmtHold(sec: Num): string {
  if (sec === null || sec < 0) return DASH;
  const s = Math.floor(sec);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

/** Prefer a recorded trading mark near midnight. On legacy ledgers sum the
 * day's cash-flow legs once. A cumulative position PnL can span prior days. */
function computeTodayUtcTradingPnl(
  d: PortfolioSummary, tradingEquity: Num, openUpnl: Num, midnightMs: number, nowMs: number
): { value: Num; estimated: boolean } {
  const history = d.equity_history || [];
  for (let i = history.length - 1; i >= 0; i--) {
    const point = history[i];
    if (point.epoch * 1000 > midnightMs) continue;
    if (point.epoch * 1000 < midnightMs - 120_000) break;
    const baseline = finite(point.trading_equity_usd);
    if (baseline !== null && tradingEquity !== null) {
      return { value: round2(tradingEquity - baseline), estimated: false };
    }
  }
  const unknown = { value: null, estimated: true };
  if (!Array.isArray(d.trade_log)) return unknown;
  if (d.trade_log.length >= 300 && !d.trade_log.some(t => Date.parse(t.timestamp) < midnightMs)) return unknown;
  // An overnight position's opening mark is unknown without a midnight sample.
  if ((d.hft_positions || []).some(p => {
    const op = positive(p.opened_at_epoch);
    const opened = op !== null ? op * 1000 : Date.parse(p.opened_at || '');
    return Number.isFinite(opened) && opened < midnightMs;
  })) return unknown;
  let realized = 0;
  for (const t of d.trade_log) {
    if (!isExecution(t)) continue;
    const ts = Date.parse(t.timestamp);
    if (!Number.isFinite(ts) || ts < midnightMs || ts > nowMs + 60_000) continue;
    if (isEntryEvent(t.action)) {
      const fee = finite(t.fee_paid_usd) ?? finite(t.diagnostics?.entry_economics?.entry_fee_usd);
      if (fee === null) return unknown;
      realized -= fee;
    } else {
      const leg = finite(t.realized_pnl_usd);
      if (leg === null) return unknown;
      realized += leg;
    }
  }
  return { value: round2(realized + (openUpnl ?? 0)), estimated: true };
}

function computeEquityWindowDelta(history: EquityPoint[], cutoffMs: number, nowMs: number): Num {
  let baseline: EquityPoint | null = null;
  let latest: EquityPoint | null = null;
  for (const p of history) {
    const ep = finite(p.epoch);
    const eq = finite(p.total_equity_usd);
    if (ep === null || eq === null) continue;
    const ms = ep * 1000;
    if (ms > nowMs + 60_000) continue;
    if (ms <= cutoffMs && (!baseline || ep >= baseline.epoch)) baseline = p;
    if (ms > cutoffMs && (!latest || ep >= latest.epoch)) latest = p;
  }
  if (baseline && latest) {
    return round2(latest.total_equity_usd - baseline.total_equity_usd);
  }
  return null;
}

export function computeDeskNumbers(d: PortfolioSummary): DeskNumbers {
  const initialCapital = positive(d.initial_capital_usd);
  const b: Partial<Balances> = d.balances || {};
  const hft = d.strategy_pods?.find((pod) => pod.pod_id === 'HFT_ENGINE');

  const openUpnl =
    finite(d.unrealized_hft_pnl_usd) ??
    finite(hft?.unrealized_pnl_usd) ??
    (Array.isArray(d.hft_positions)
      ? round2((d.hft_positions || []).reduce((acc, p) => acc + (finite(p.unrealized_pnl_usd) ?? 0), 0))
      : null);
  const realizedPnl = finite(b.realized_pnl_usd) ?? finite(hft?.realized_pnl_usd);
  const cashUsd = finite(b.hft_cash_usd);
  const investedMarginUsd = finite(b.hft_invested_usd);
  const reserveUsd = finite(b.profit_reserve_usd);
  const feesPaidUsd = finite(d.total_fees_paid_usd);

  let tradingPnl = finite(d.trading_net_pnl_usd) ?? finite(hft?.net_pnl_usd);
  if (tradingPnl === null && realizedPnl !== null && openUpnl !== null) {
    tradingPnl = round2(realizedPnl + openUpnl);
  }

  let tradingEquity = finite(d.trading_equity_usd);
  const podEquity = finite(hft?.current_equity_usd);
  if (tradingEquity === null && podEquity !== null && reserveUsd !== null) {
    tradingEquity = round2(podEquity + reserveUsd);
  }
  if (
    tradingEquity === null &&
    cashUsd !== null &&
    investedMarginUsd !== null &&
    openUpnl !== null &&
    reserveUsd !== null
  ) {
    tradingEquity = round2(cashUsd + investedMarginUsd + openUpnl + reserveUsd);
  }

  const tradingRoiPct =
    tradingPnl !== null && initialCapital !== null && initialCapital > 0
      ? (tradingPnl / initialCapital) * 100
      : null;

  const isoMaxLeverage = positive(d.hl_telemetry?.iso_margin_leverage) ?? 2.5;
  const buyingPowerUsd = cashUsd !== null ? round2(cashUsd * isoMaxLeverage) : null;

  const positions = d.hft_positions || [];
  const models = positions.map(buildPositionModel);
  let longCount = 0;
  let shortCount = 0;
  let longNotionalUsd = 0;
  let shortNotionalUsd = 0;
  let totalRiskToStopUsd = 0;
  let totalLockedProfitUsd = 0;
  let totalRewardToTpUsd = 0;
  let cumFundingUsd = 0;

  positions.forEach((p, idx) => {
    const m = models[idx];
    if (m.side === 'LONG') {
      longCount++;
      longNotionalUsd += m.notional;
    } else {
      shortCount++;
      shortNotionalUsd += m.notional;
    }
    if (m.locked && m.stopFromEntryUsd !== null && m.stopFromEntryUsd > 0) {
      totalLockedProfitUsd += m.stopFromEntryUsd;
    } else if (m.stopFromEntryUsd !== null && m.stopFromEntryUsd < 0) {
      totalRiskToStopUsd += Math.abs(m.stopFromEntryUsd);
    } else if (m.riskFromMarkUsd !== null) {
      totalRiskToStopUsd += m.riskFromMarkUsd;
    }
    if (m.targetFromEntryUsd !== null && m.targetFromEntryUsd > 0) {
      totalRewardToTpUsd += m.targetFromEntryUsd;
    }
    cumFundingUsd += finite(p.cum_funding_pnl_usd) ?? 0;
  });

  longNotionalUsd = round2(longNotionalUsd);
  shortNotionalUsd = round2(shortNotionalUsd);
  const grossNotionalUsd = round2(longNotionalUsd + shortNotionalUsd);
  const netDeltaUsd = round2(longNotionalUsd - shortNotionalUsd);
  totalRiskToStopUsd = round2(totalRiskToStopUsd);
  totalLockedProfitUsd = round2(totalLockedProfitUsd);
  totalRewardToTpUsd = round2(totalRewardToTpUsd);
  cumFundingUsd = round2(cumFundingUsd);

  const effectiveLeverage =
    tradingEquity !== null && tradingEquity > 0 ? grossNotionalUsd / tradingEquity : null;
  const marginUtilPct =
    tradingEquity !== null && tradingEquity > 0 && investedMarginUsd !== null
      ? (investedMarginUsd / tradingEquity) * 100
      : null;

  const nowMs = Date.now();
  const midnightMs = Math.floor(nowMs / DAY_MS) * DAY_MS;
  const dailyTargetUsd = initialCapital !== null ? round2(initialCapital * 0.01) : null;
  const { value: todayUtcPnlUsd, estimated: dailyPnlEstimated } = computeTodayUtcTradingPnl(
    d, tradingEquity, openUpnl, midnightMs, nowMs
  );
  const dailyTargetProgressPct =
    todayUtcPnlUsd !== null && dailyTargetUsd !== null && dailyTargetUsd > 0
      ? (todayUtcPnlUsd / dailyTargetUsd) * 100
      : null;
  const rolling24hDeltaUsd = computeEquityWindowDelta(d.equity_history || [], nowMs - DAY_MS, nowMs);

  // Apples-to-apples pure trading peak equity (stripping passive sweep carry offset from total_equity_usd)
  const totalEq = finite(d.total_equity_usd);
  const sweepOffset =
    totalEq !== null && tradingEquity !== null ? Math.max(0, totalEq - tradingEquity) : nonnegative(b.sweep_cash_usd) ?? 0;

  let peakTradingEquityUsd: Num = null;
  if (tradingEquity !== null) {
    peakTradingEquityUsd = Math.max(tradingEquity, initialCapital ?? 0);
    for (const pt of d.equity_history || []) {
      const ptTot = finite(pt.total_equity_usd);
      if (ptTot !== null) {
        peakTradingEquityUsd = Math.max(peakTradingEquityUsd, finite(pt.trading_equity_usd) ?? ptTot - sweepOffset);
      }
    }
    peakTradingEquityUsd = round2(peakTradingEquityUsd);
  }

  const currentDdPct =
    peakTradingEquityUsd !== null && peakTradingEquityUsd > 0 && tradingEquity !== null
      ? Math.max(0, ((peakTradingEquityUsd - tradingEquity) / peakTradingEquityUsd) * 100)
      : null;
  // In V10.15 only the canary tier uses a reference below $10k. This
  // affects the risk collar, while observed drawdown uses the actual peak.
  const guardReferenceUsd = peakTradingEquityUsd === null ? null
    : initialCapital !== null && initialCapital >= 5000
      ? Math.max(10_000, peakTradingEquityUsd) : peakTradingEquityUsd;
  const ddGuardTriggerUsd = guardReferenceUsd !== null ? round2(guardReferenceUsd * 0.94) : null;
  const ddBufferUsd =
    tradingEquity !== null && ddGuardTriggerUsd !== null
      ? round2(tradingEquity - ddGuardTriggerUsd)
      : null;

  return {
    initialCapital,
    tradingEquity,
    tradingPnl,
    tradingRoiPct,
    realizedPnl,
    openUpnl,
    cashUsd,
    investedMarginUsd,
    reserveUsd,
    feesPaidUsd,
    buyingPowerUsd,
    isoMaxLeverage,
    openCount: positions.length,
    longCount,
    shortCount,
    longNotionalUsd,
    shortNotionalUsd,
    grossNotionalUsd,
    netDeltaUsd,
    effectiveLeverage,
    marginUtilPct,
    totalRiskToStopUsd,
    totalLockedProfitUsd,
    totalRewardToTpUsd,
    cumFundingUsd,
    dailyTargetUsd,
    todayUtcPnlUsd,
    dailyPnlEstimated,
    dailyTargetProgressPct,
    rolling24hDeltaUsd,
    peakTradingEquityUsd,
    currentDdPct,
    guardReferenceUsd,
    ddGuardTriggerUsd,
    ddBufferUsd,
  };
}

function renderBarrierGaugeSvg(m: PositionModel): string {
  const { stop, entry, mark, tp, side } = m;
  if (stop === null || entry === null || mark === null || tp === null) return DASH;
  const lo = Math.min(stop, entry, mark, tp);
  const hi = Math.max(stop, entry, mark, tp);
  const toX = (px: number): number => {
    if (hi <= lo) return 62;
    const f = (px - lo) / (hi - lo);
    const oriented = side === 'SHORT' ? 1 - f : f;
    return 6 + 112 * Math.max(0, Math.min(1, oriented));
  };
  const xSl = toX(stop).toFixed(1);
  const xEn = toX(entry).toFixed(1);
  const xMk = toX(mark).toFixed(1);
  const xTp = toX(tp).toFixed(1);
  const span = Math.abs(tp - stop);
  const progPct =
    span > 0
      ? Math.max(0, Math.min(100, ((side === 'SHORT' ? stop - mark : mark - stop) / span) * 100))
      : 50;
  const label = `SL ${fmtPxCompact(stop)} | Entry ${fmtPxCompact(entry)} | Mark ${fmtPxCompact(mark)} | TP ${fmtPxCompact(tp)}`;
  return `<div class="barrier-cell" title="${escapeHtml(label)}">
    <svg width="124" height="22" viewBox="0 0 124 22" role="img" aria-label="${escapeHtml(label)}">
      <line x1="6" y1="11" x2="118" y2="11" stroke="#232f45" stroke-width="3" stroke-linecap="round"/>
      <line x1="${xSl}" y1="11" x2="${xMk}" y2="11" stroke="${Number(xMk) >= Number(xEn) ? '#10b981' : '#f43f5e'}" stroke-width="3" opacity="0.55"/>
      <line x1="${xSl}" y1="5" x2="${xSl}" y2="17" stroke="#f43f5e" stroke-width="2.4"/>
      <line x1="${xTp}" y1="5" x2="${xTp}" y2="17" stroke="#10b981" stroke-width="2.4"/>
      <line x1="${xEn}" y1="3" x2="${xEn}" y2="19" stroke="#94a3b8" stroke-width="1.4" stroke-dasharray="2 2"/>
      <circle cx="${xMk}" cy="11" r="4" fill="#38bdf8" stroke="#06080d" stroke-width="1.6"/>
    </svg>
    <small class="mono">${progPct.toFixed(0)}% SL→TP</small>
  </div>`;
}

export function renderPositionRows(
  hfts: HftPosition[],
  tradingEquity: Num,
  renderTokenLinkFn: (meta: TokenLinkInput) => string
): string {
  if (!hfts.length) {
    return '<tr><td colspan="11" class="empty-row">0 open positions in the ledger · Check exchange sync for live exposure</td></tr>';
  }

  return hfts
    .map((h) => {
      const m = buildPositionModel(h);
      const sym = h.symbol || h.coin || 'TOKEN';
      const symHtml = renderTokenLinkFn({
        symbol: sym,
        chain: h.chain,
        side: m.side,
        poolAddress: h.pool_address,
        tokenAddress: h.token_address,
        entryPx: h.entry_px_usd,
        currentPx: h.current_px_usd,
        tpPx: m.tp ?? h.target_wave_tp_px_usd,
        slPx: h.stop_loss_px_usd,
        timestamp: h.opened_at,
      });

      const stratTag =
        h.strategy_id === 'HL_SLEEVE_A_LEAD_LAG'
          ? '<span class="badge badge-blue mono">SLEEVE A · 5m</span>'
          : h.strategy_id === 'HL_SLEEVE_B_ZARATTINI'
            ? '<span class="badge badge-blue mono">SLEEVE B · 15m</span>'
            : h.strategy_id === 'HL_SLEEVE_C_SHOOTING_STAR'
              ? '<span class="badge badge-red mono">SLEEVE C · 15m FADE</span>'
              : h.impulse_score
                ? `<span class="badge mono">SCORE ${Number(h.impulse_score).toFixed(1)}</span>`
                : '';

      const eqShare =
        tradingEquity !== null && tradingEquity > 0
          ? ` · ${((m.notional / tradingEquity) * 100).toFixed(1)}% eq`
          : '';
      const levTag = m.effLev !== null ? `${m.effLev.toFixed(2)}x` : '1.00x';
      const sizeSub =
        m.size !== null
          ? `<br><small>${escapeHtml(fmtSize(m.size))} ${escapeHtml(sym)} · Iso ${fmtUsd(m.margin)} (${levTag}${eqShare})</small>`
          : `<br><small>Cost ${fmtUsd(m.margin)}</small>`;

      const quoteAge = h.quote_age_seconds;
      const quoteAgeText =
        typeof quoteAge === 'number' && Number.isFinite(quoteAge) && quoteAge >= 0
          ? ` · ${quoteAge.toFixed(1)}s old`
          : '';
      const quoteWarning = h.quote_stale
        ? `<br><span class="badge badge-red">Stale quote${quoteAgeText}</span>`
        : '';
      const securityWarning = h.security_exit_pending
        ? `<br><span class="badge badge-red" title="${escapeHtml(h.pending_security_check?.verdict || 'Awaiting a fresh quote to execute the security exit')}">Security exit pending</span>`
        : '';
      const macroWarning = h.pending_cross_chain_exit
        ? '<br><span class="badge badge-red">SOL crash exit pending</span>'
        : '';
      const blockedWarning = h.execution_blocked_reason
        ? `<br><span class="badge badge-red" title="${escapeHtml(h.execution_blocked_reason)}">Execution blocked</span>`
        : '';
      const oracleLine =
        positive(h.oracle_px_usd) !== null
          ? `<br><small>Ora ${escapeHtml(fmtPxCompact(positive(h.oracle_px_usd)))}</small>`
          : '';
      const bandLine =
        positive(h.dynamic_band_px_usd) !== null
          ? `<br><small>Band ${escapeHtml(fmtPxCompact(positive(h.dynamic_band_px_usd)))}</small>`
          : '';

      const slDistPct =
        m.mark !== null && m.stop !== null
          ? ((m.stop - m.mark) / m.mark) * 100
          : null;
      const slDistStr =
        slDistPct !== null ? ` (${slDistPct >= 0 ? '+' : ''}${slDistPct.toFixed(2)}%)` : '';
      const slLockHtml =
        m.locked && m.stopFromEntryUsd !== null
          ? `<br><span class="badge badge-green mono">RAT. LOCKED ${fmtUsd(m.stopFromEntryUsd, true)}</span>`
          : m.stopFromEntryUsd !== null
            ? `<br><small class="neg">At SL: ${fmtUsd(m.stopFromEntryUsd, true)}</small>`
            : '';

      const tpDistPct =
        m.mark !== null && m.tp !== null
          ? ((m.tp - m.mark) / m.mark) * 100
          : null;
      const tpDistStr =
        tpDistPct !== null ? ` (${tpDistPct >= 0 ? '+' : ''}${tpDistPct.toFixed(2)}%)` : '';
      const restingTag =
        positive(h.resting_tp_px_usd) !== null ? ' · 1.5bp Resting' : ' · 1.5bp Maker';
      const tpTone = (m.targetFromEntryUsd ?? 0) >= 0 ? 'pos' : 'neg';
      const tpSub =
        m.targetFromEntryUsd !== null
          ? `<br><small class="${tpTone}">At TP: ${fmtUsd(m.targetFromEntryUsd, true)}${restingTag}</small>`
          : '';

      const gain = Number(h.gain_pct || 0);
      const peak = Number(h.peak_gain_pct || 0);

      const fundVal = finite(h.cum_funding_pnl_usd);
      const feeVal = nonnegative(h.fees_paid_usd);
      const fundHtml =
        fundVal !== null
          ? `<span class="${fundVal >= 0 ? 'pos' : 'neg'}">${fmtUsd(fundVal, true)}</span>`
          : '$0.00';
      const feeHtml = feeVal !== null ? `<br><small class="neg">Fee -${fmtUsd(feeVal)}</small>` : '';

      const holdSec = nonnegative(h.hold_seconds) ?? 0;
      const maxHold = positive(h.max_hold_seconds);
      let effRemSec: Num = maxHold !== null ? Math.max(0, maxHold - holdSec) : null;
      if (h.strategy_id === 'HL_SLEEVE_B_ZARATTINI') {
        const nowD = new Date();
        const secOfDay =
          nowD.getUTCHours() * 3600 + nowD.getUTCMinutes() * 60 + nowD.getUTCSeconds();
        const eodSec = 23 * 3600 + 45 * 60;
        const secToEod = secOfDay < eodSec ? eodSec - secOfDay : 86400 - secOfDay + eodSec;
        effRemSec = effRemSec !== null ? Math.min(effRemSec, secToEod) : secToEod;
      }
      const remHtml =
        effRemSec !== null
          ? `<br><small>${fmtHold(effRemSec)} rem${h.strategy_id === 'HL_SLEEVE_B_ZARATTINI' ? ' · 23:45Z EOD' : ''}</small>`
          : '';

      const up = Number(h.unrealized_pnl_usd || 0);
      const roeMrg =
        m.margin > 0
          ? `<br><small class="${up >= 0 ? 'pos' : 'neg'}">${up >= 0 ? '+' : ''}${((up / m.margin) * 100).toFixed(2)}% mrg</small>`
          : '';

      return `<tr>
      <td class="mono">${symHtml}${stratTag ? `<div class="pos-strat-wrap">${stratTag}</div>` : ''}</td>
      <td class="mono num ${up >= 0 ? 'pos' : 'neg'}"><b class="upnl-val">${fmtUsd(up, true)}</b>${roeMrg}</td>
      <td class="mono num"><b>${fmtUsd(m.notional)}</b>${sizeSub}</td>
      <td class="mono num">${escapeHtml(fmtPxCompact(m.entry))}</td>
      <td class="mono num"><b>${escapeHtml(fmtPxCompact(m.mark))}</b>${oracleLine}${bandLine}${quoteWarning}${securityWarning}${macroWarning}${blockedWarning}</td>
      <td class="mono num neg">${escapeHtml(fmtPxCompact(m.stop))}<small>${slDistStr}</small>${slLockHtml}</td>
      <td class="num">${renderBarrierGaugeSvg(m)}</td>
      <td class="mono num ${tpTone}">${escapeHtml(fmtPxCompact(m.tp))}<small>${tpDistStr}</small>${tpSub}</td>
      <td class="mono num ${gain >= 0 ? 'pos' : 'neg'}">${gain >= 0 ? '+' : ''}${gain.toFixed(2)}%<br><small>MFE ${peak >= 0 ? '+' : ''}${peak.toFixed(2)}%</small></td>
      <td class="mono num">${fundHtml}${feeHtml}</td>
      <td class="mono num">${fmtHold(holdSec)}${remHtml}</td>
    </tr>`;
    })
    .join('');
}

export function renderFlatWatch(hl: HlDashboardTelemetry | null, openCount: number): string {
  if (!hl || ![
    hl.sleeve_a_max_slots, hl.sleeve_a_open_slots, hl.sleeve_a_slot_usd, hl.sleeve_a_risk_usd,
    hl.sleeve_b_max_slots, hl.sleeve_b_open_slots, hl.sleeve_b_slot_usd, hl.sleeve_b_risk_usd,
  ].every(Number.isFinite)) return 'Waiting for Hyperliquid sleeve capacity…';
  const freeA = Math.max(0, hl.sleeve_a_max_slots - hl.sleeve_a_open_slots);
  const freeB = Math.max(0, hl.sleeve_b_max_slots - hl.sleeve_b_open_slots);
  const maxC = hl.sleeve_c_max_slots ?? 0;
  const freeC = Math.max(0, maxC - (hl.sleeve_c_open_slots ?? maxC));

  const capParts: string[] = [
    `A ${freeA}/${hl.sleeve_a_max_slots} × ${fmtUsd(hl.sleeve_a_slot_usd)} Ntl (${fmtUsd(hl.sleeve_a_risk_usd)} risk)`,
    `B ${freeB}/${hl.sleeve_b_max_slots} × ${fmtUsd(hl.sleeve_b_slot_usd)} Ntl (${fmtUsd(hl.sleeve_b_risk_usd)} risk)`,
  ];
  if (maxC > 0 && hl.sleeve_c_slot_usd && hl.sleeve_c_risk_usd != null && hl.sleeve_c_open_slots != null) {
    capParts.push(
      `C ${freeC}/${maxC} × ${fmtUsd(hl.sleeve_c_slot_usd)} Ntl (${fmtUsd(hl.sleeve_c_risk_usd)} risk)`
    );
  }

  const macroSide =
    hl.macro_regime === 'BULL_ARMED'
      ? 'BULL'
      : hl.macro_regime === 'BEAR_ARMED'
        ? 'BEAR'
        : 'COIL';

  const isBActive = hl.utc_session_phase?.startsWith('ACTIVE');
  const watchItems: Array<{ distAbs: number; text: string }> = [];
  for (const c of hl.coins || []) {
    if (c.held_side || unavailableMarket(c)) continue;
    const z = finite(c.z_ema24);
    if (freeB > 0 && isBActive && c.sleeve_b_eligible && c.cooldown_rem_sec <= 0 && z !== null && z <= 0.75) {
      const du = finite(c.dist_upper_bps);
      const dl = finite(c.dist_lower_bps);
      if (macroSide === 'BULL' && c.trend_15m === 'BULL' && du !== null && du <= 120) {
        const rem = Math.max(0, 10 - du);
        watchItems.push({
          distAbs: rem,
          text: `${c.coin} B-LONG ${du >= 10 ? `+${du.toFixed(0)}bp IN ZONE` : `${rem.toFixed(0)}bp to trigger`} (z=${z.toFixed(2)})`,
        });
      } else if (macroSide === 'BEAR' && c.trend_15m === 'BEAR' && dl !== null && dl <= 120) {
        const rem = Math.max(0, 10 - dl);
        watchItems.push({
          distAbs: rem,
          text: `${c.coin} B-SHORT ${dl >= 10 ? `+${dl.toFixed(0)}bp IN ZONE` : `${rem.toFixed(0)}bp to trigger`} (z=${z.toFixed(2)})`,
        });
      }
    }
    if (freeC > 0 && c.sleeve_c_eligible && !(c.sleeve_c_cooldown_rem_sec && c.sleeve_c_cooldown_rem_sec > 0) && z !== null && z >= 0.60) {
      watchItems.push({
        distAbs: Math.max(0, (0.85 - z) * 400),
        text: `${c.coin} C-FADE z=${z.toFixed(2)}/0.85`,
      });
    }
  }
  watchItems.sort((a, b) => a.distAbs - b.distAbs);
  const topWatch = watchItems
    .slice(0, 3)
    .map((w) => escapeHtml(w.text))
    .join(' · ');

  const prefix = openCount > 0 ? 'Remaining capacity' : 'Sleeve capacity';
  const empty = hl.warmup_ready ? 'No nearby setups' : 'Warming 15m bands…';
  return `<span class="watch-cap"><b>${prefix}</b> ${escapeHtml(capParts.join('  |  '))}</span><span class="watch-sep">·</span><span class="watch-trig"><b>Closest setups</b> ${topWatch || empty}</span>`;
}

export function computeTradeBlotterStats(trades: TradeEvent[]): TradeBlotterStats {
  let completedExits = 0;
  let entriesCount = 0;
  let wins = 0;
  let losses = 0;
  let netRealizedSum = 0;
  let hasRealized = false;
  let feesSum = 0;
  let hasFees = false;
  let bestWin: Num = null;
  let worstLoss: Num = null;
  let holdSum = 0;
  let holdCount = 0;

  for (const t of trades) {
    if (!isExecution(t)) continue;
    const fee = finite(t.fee_paid_usd);
    if (fee !== null) {
      feesSum += fee;
      hasFees = true;
    }
    if (isEntryEvent(t.action)) {
      entriesCount++;
      continue;
    }
    if (isPartialExit(t.action)) continue;
    const roundTripPnl = finite(t.diagnostics?.position_realized_pnl_usd) ?? finite(t.round_trip_pnl_usd);
    if (roundTripPnl === null) continue;
    completedExits++;
    netRealizedSum += roundTripPnl;
    hasRealized = true;
    if (roundTripPnl > 0) {
      wins++;
      bestWin = bestWin === null ? roundTripPnl : Math.max(bestWin, roundTripPnl);
    } else if (roundTripPnl < 0) {
      losses++;
      worstLoss = worstLoss === null ? roundTripPnl : Math.min(worstLoss, roundTripPnl);
    }
    const h = nonnegative(t.hold_seconds);
    if (h !== null) {
      holdSum += h;
      holdCount++;
    }
  }

  const netRealizedUsd = hasRealized ? round2(netRealizedSum) : null;
  return {
    completedExits,
    entriesCount,
    wins,
    losses,
    winRatePct: completedExits > 0 ? (wins / completedExits) * 100 : null,
    netRealizedUsd,
    totalFeesUsd: hasFees ? round2(feesSum) : null,
    avgNetPnlUsd:
      netRealizedUsd !== null && completedExits > 0 ? round2(netRealizedUsd / completedExits) : null,
    bestWinUsd: bestWin !== null ? round2(bestWin) : null,
    worstLossUsd: worstLoss !== null ? round2(worstLoss) : null,
    avgHoldSec: holdCount > 0 ? holdSum / holdCount : null,
  };
}
