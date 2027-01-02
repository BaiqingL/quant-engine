import { escapeHtml, setText, updateMarkup } from './html.js';
import { recentEntries } from './ioc.js';
const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
export function currentBalance(t, now = Date.now() / 1000) {
    const epoch = t?.last_clearinghouse_sync_epoch;
    const value = t?.exchange_account_value_usd;
    if (t?.active_mode !== 'LIVE' || typeof epoch !== 'number' || !Number.isFinite(epoch) ||
        epoch <= 0 || now < epoch || now - epoch > 60 || Math.floor(epoch / 86400) !== Math.floor(now / 86400) ||
        typeof value !== 'number' || !Number.isFinite(value))
        return undefined;
    return { epoch, value_usd: value };
}
/** Only actual account observations belong on a LIVE curve. A transfer
 * changes this series without necessarily changing the strategy's PnL. */
export function balanceSeries(history, latest, base) {
    const series = [];
    function append(mark) {
        if (!mark || !Number.isFinite(mark.epoch) || mark.epoch <= 0 || mark.epoch > 253402300799 ||
            !Number.isFinite(mark.value_usd) || mark.epoch <= (series.at(-1)?.epoch ?? 0))
            return;
        series.push({
            epoch: mark.epoch, exchange: mark, total_equity_usd: mark.value_usd, net_pnl_usd: mark.value_usd - base,
        });
    }
    for (const point of history)
        append(point?.exchange);
    append(latest);
    return series;
}
function mask(value) {
    return typeof value === 'string' && /^0x[\da-f]{4}(?:[\da-f]{32}|\.\.\.)[\da-f]{4}$/i.test(value)
        ? value.slice(0, 6) + '…' + value.slice(-4) : '—';
}
export function readiness(t, now = Date.now() / 1000) {
    if (!['PAPER', 'LIVE'].includes(t.active_mode) || typeof t.requested_mode !== 'string' ||
        typeof t.mainnet !== 'boolean' || typeof t.wallet_configured !== 'boolean' ||
        typeof t.kill_switch_active !== 'boolean' || !Number.isFinite(t.max_daily_loss_pct)) {
        throw new Error('Incomplete readiness response');
    }
    const live = t.active_mode === 'LIVE';
    const blocked = t.requested_mode === 'LIVE' && !live;
    const sample = t.last_clearinghouse_sync_epoch;
    const age = now - (sample ?? 0);
    const synced = !!sample && Number.isFinite(sample) && age >= 0 && age <= 60;
    const loss = t.daily_loss_pct;
    const sameDay = synced && Math.floor(sample / 86400) === Math.floor(now / 86400);
    const observedLoss = sameDay && typeof loss === 'number' && Number.isFinite(loss) && loss >= 0
        ? loss : null;
    const reference = t.daily_loss_reference_usd;
    const trigger = t.daily_loss_trigger_usd;
    // Withdrawable cash and the ledger base can both differ from the day's
    // first observation. Never infer this threshold from either one.
    const levels = live && observedLoss !== null &&
        typeof reference === 'number' && Number.isFinite(reference) &&
        typeof trigger === 'number' && Number.isFinite(trigger) && trigger > 0 && trigger < reference
        ? 'UTC reference ' + usd.format(reference) + ' · Halt at ≈' + usd.format(trigger)
        : '';
    const value = t.exchange_account_value_usd;
    const available = t.exchange_withdrawable_usd;
    const unified = t.account_mode === 'UNIFIED';
    const balances = synced && typeof value === 'number' && Number.isFinite(value)
        ? (unified ? 'Unified USDC ' : 'Exchange value ') + usd.format(value) +
            (typeof available === 'number' && Number.isFinite(available)
                ? (unified ? ' · Available ' : ' · Withdrawable ') + usd.format(available) : '')
        : '';
    const base = t.ledger_capital_usd;
    const ref = t.depth_reference_usd;
    const share = t.depth_share_pct;
    const shareLabel = sameDay && !t.entries_blocked && !t.kill_switch_active &&
        typeof share === 'number' && Number.isFinite(share) && share > 0 && share <= 100
        ? share.toFixed(2) + '% of eligible depth' : 'Proportional depth cap';
    const depth = live && typeof ref === 'number' && Number.isFinite(ref) && ref >= 100
        ? shareLabel + ' · ' + usd.format(ref).replace(/\.00$/, '') + ' reference' : '';
    const baseKnown = typeof base === 'number' && Number.isFinite(base) && base >= 100;
    // The previous daemon does not report the base and may floor it at $10k.
    const checkSizing = live && synced && !baseKnown && typeof value === 'number' && Number.isFinite(value) && value < 10_000;
    const state = t.kill_switch_active ? 'Halted' : blocked ? 'Live blocked'
        : live && (!sameDay || !t.wallet_configured) ? 'Check sync'
            : t.entries_blocked ? 'Entries paused'
                : checkSizing ? 'Check sizing' : live ? 'Live' : 'Paper';
    return {
        state, mode: t.active_mode, halted: t.kill_switch_active,
        network: t.mainnet ? 'Mainnet' : 'Testnet',
        account: mask(t.account_address_masked), agent: mask(t.agent_address),
        balances: [baseKnown && 'Ledger base ' + usd.format(base), balances].filter(Boolean).join(' · '),
        wallet: t.wallet_configured ? 'Configured' : 'Incomplete',
        breaker: t.max_daily_loss_pct.toFixed(2).replace(/0$/, '') + '% daily',
        levels, depth, entries: live ? recentEntries(t.recent_entry_attempts) : [],
        loss: observedLoss === null ? 'No current reading' : observedLoss.toFixed(2) + '% loss',
        sync: synced ? Math.floor(age) + 's ago · ' + (t.exchange_open_positions ?? '—') + ' open'
            : t.last_clearinghouse_sync_epoch ? 'Stale' : 'No sync',
        note: t.kill_switch_active ? t.kill_switch_reason || 'Entries halted. Verify orders and positions.'
            : state === 'Check sizing' ? 'This executor may use a $10,000 ledger floor. Verify the order size before trading.'
                : state === 'Check sync' ? t.blocker_reason || 'No current account confirmation. Verify exposure on Hyperliquid.'
                    : state === 'Entries paused' ? t.blocker_reason || 'Reconcile the ledger and exchange before resuming entries.'
                        : t.blocker_reason?.startsWith('Awaiting funded') ? 'Live execution needs a funded account and an approved agent wallet.'
                            : t.blocker_reason || (live ? 'Verify balances and protection on Hyperliquid.' : 'Live entries disabled.'),
    };
}
export function haltFeedback(report) {
    const durable = report.halt_persisted === false ? ' Halt is process-local. Do not restart.' : '';
    if (report.wallet_configured === false)
        return 'Halted. No wallet configured. No exchange actions sent.' + durable;
    if (report.exchange_clear === true)
        return 'Halted. Exchange reported no open orders or positions. Verify on Hyperliquid.' + durable;
    if (report.exchange_clear === false) {
        const count = (n) => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0 ? n : 'unknown';
        return `Halted. Remaining orders ${count(report.remaining_orders)} · positions ${count(report.remaining_positions)}. Check Hyperliquid immediately.` + durable;
    }
    return 'Halt acknowledged. Verify cancellations and fills on Hyperliquid.' + durable;
}
export async function requestHalt(confirmed, send = fetch, acknowledge) {
    if (!confirmed)
        return false;
    const response = await send('/api/v5/kill_switch', {
        method: 'POST', credentials: 'same-origin', redirect: 'error', signal: AbortSignal.timeout(30000),
    });
    if (response.status === 401)
        throw new Error('Sign in again to use the kill switch.');
    const report = response.ok ? await response.json() : null;
    if (report?.kill_switch_active !== true) {
        throw new Error('Halt unconfirmed. Check Hyperliquid immediately.');
    }
    acknowledge?.(report);
    return true;
}
let revision = 0;
let pending = false;
let halted = false;
// A halt is an entry latch. Only venue reconciliation can confirm that the
// position and order book are clear. Keep the last confirmed halt on screen
// through a disconnect, including when a POST succeeds before the next poll.
function markHalt(active, reason) {
    if (halted && !active) {
        setText('kill-feedback', 'Kill switch was engaged. The executor now reports it clear. Verify mode and exposure.');
    }
    halted = active;
    const banner = document.getElementById('kill-banner');
    const link = document.getElementById('execution-link');
    const cause = typeof reason === 'string' ? reason : '';
    setText('kill-cause', !active ? '' : cause.startsWith('Daily loss circuit breaker')
        ? 'Daily loss limit reached. ' : cause.startsWith('Manual') ? 'Manual halt. ' : '');
    if (banner)
        banner.hidden = !active;
    if (link && link.dataset.halted !== String(active)) {
        link.dataset.halted = String(active);
        link.title = active ? 'Kill switch engaged. View execution details.' : '';
        setText('execution-link', active ? 'Halted' : 'Execution');
    }
    if (active) {
        const dialog = document.getElementById('kill-dialog');
        if (dialog?.open)
            dialog.close();
    }
}
export function showExecution(data) {
    // A buffered summary may predate the POST. Only a fresh direct read can
    // confirm that an operator has cleared a previously observed latch.
    if (halted && data?.kill_switch_active === false)
        return;
    renderExecution(data);
}
function renderExecution(data) {
    const open = document.getElementById('kill-open');
    if (!open)
        return;
    ++revision;
    let view;
    try {
        view = data && readiness(data);
    }
    catch {
        view = null;
    }
    if (view)
        markHalt(view.halted, data?.kill_switch_reason);
    const state = document.getElementById('live-state');
    if (state)
        state.dataset.tone = !view || !['Paper', 'Live'].includes(view.state) ? 'alert' : 'normal';
    open.disabled = pending || halted;
    open.textContent = halted ? 'Halted' : pending ? 'Halting…' : 'Kill switch';
    setText('mode-badge', view?.mode ?? 'Unknown');
    setText('live-balances', view?.balances ?? '');
    setText('live-levels', view?.levels ?? '');
    setText('live-depth', view?.depth ?? '');
    const attempts = document.getElementById('live-attempts');
    if (attempts) {
        const entries = view?.entries ?? [];
        const latest = entries[0];
        attempts.hidden = !latest;
        setText('live-attempt-summary', latest ? latest.title + ' · ' + latest.time : '');
        const list = document.getElementById('live-attempt-list');
        if (list)
            updateMarkup(list, entries.map(r => `<li><span>${escapeHtml(r.title)}</span><time>${escapeHtml(r.time)}</time><div>${escapeHtml(r.details)}</div></li>`).join(''));
    }
    for (const key of ['state', 'network', 'account', 'agent', 'wallet', 'breaker', 'sync', 'loss']) {
        setText('live-' + key, view?.[key] ?? '—');
    }
    setText('live-note', view?.note ?? 'Readiness unavailable. Check your session and exchange account.');
}
async function refreshReadiness() {
    const start = revision;
    try {
        const res = await fetch('/api/v5/live_readiness', {
            credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(6000),
        });
        if (!res.ok)
            throw new Error();
        const data = await res.json();
        if (revision === start)
            renderExecution(data);
    }
    catch {
        if (revision === start)
            showExecution(null);
    }
}
export function bindExecution() {
    const open = document.querySelector('#kill-open');
    const dialog = document.querySelector('#kill-dialog');
    if (!open || !dialog)
        return;
    open.onclick = () => {
        if (!pending && !halted)
            dialog.showModal();
    };
    dialog.querySelector('#kill-cancel').onclick = () => dialog.close();
    dialog.querySelector('#kill-confirm').onclick = async () => {
        if (!dialog.open || pending)
            return;
        if (halted)
            return dialog.close();
        dialog.close();
        pending = true;
        open.disabled = true;
        setText('kill-feedback', 'Waiting for the executor…');
        try {
            await requestHalt(true, fetch, report => {
                ++revision;
                markHalt(true, report.reason ?? 'Manual');
                setText('live-state', 'Halted');
                setText('kill-feedback', haltFeedback(report));
            });
        }
        catch (err) {
            setText('kill-feedback', err instanceof Error && err.message.startsWith('Sign in')
                ? err.message : 'Halt unconfirmed. Check Hyperliquid immediately.');
        }
        finally {
            pending = false;
            open.disabled = halted;
            open.textContent = halted ? 'Halted' : 'Kill switch';
            void refreshReadiness();
        }
    };
    void refreshReadiness();
    window.setInterval(refreshReadiness, 15000);
}
//# sourceMappingURL=live.js.map