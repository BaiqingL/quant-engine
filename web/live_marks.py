"""Overlay fresh exchange marks on a private snapshot, never on persisted state."""
import calendar
import json
import math
import time


def overlay_live_marks(state, live_path, now=None):
    now = time.time() if now is None else now
    mids = {}
    try:
        with open(live_path, 'rb') as handle:
            live = json.load(handle)
        age = now - float(live.get('updated_at_epoch', 0))
        if 0 <= age <= 10 and isinstance(live.get('mids'), dict):
            mids = live['mids']
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    for group in ('perp_positions', 'hft_positions'):
        for key, pos in (state.get(group) or {}).items():
            try:
                opened = float(pos.get('opened_at_epoch') or 0)
                if not opened:
                    opened = calendar.timegm(time.strptime(pos['opened_at'], '%Y-%m-%dT%H:%M:%SZ'))
                if math.isfinite(opened) and opened > 0:
                    pos['hold_seconds'] = round(max(0, now - opened), 1)
            except (KeyError, ValueError, TypeError, OverflowError):
                pass
            if group == 'hft_positions' and pos.get('scalp_type') != 'L2_OFI_SCALP':
                continue
            try:
                price = float(mids.get(pos.get('coin') or key.removeprefix('L2:'), 0))
                entry = float(pos.get('entry_px' if group == 'perp_positions' else 'entry_px_usd', 0))
                margin = float(pos.get('margin_usd' if group == 'perp_positions' else 'remaining_cost_usd', 0))
                lev = float(pos.get('leverage', 1))
                size = float(pos.get('size_coins', margin * lev / entry))
                if not all(math.isfinite(x) and x > 0 for x in (price, entry, margin, lev, size)):
                    continue
                direction = -1 if pos.get('side') == 'SHORT' else 1
                pnl = (price - entry) * size * direction
                pos['unrealized_pnl_usd'] = round(pnl, 2)
                if group == 'perp_positions':
                    pos.update(mark_px=price, margin_roi_pct=round(pnl / margin * 100, 2))
                else:
                    pos.update(current_px_usd=price, current_value_usd=round(margin + pnl, 2),
                               gain_pct=round(pnl / margin * 100, 2))
            except (ValueError, TypeError, ZeroDivisionError, OverflowError):
                continue
