"""Refresh displayed holding age on a private Solana snapshot.

SOL sensor prices must never be used as prices for DEX pool tokens.
"""
import calendar
import math
import time


def overlay_live_marks(state, live_path=None, now=None):
    now = time.time() if now is None else now
    for pos in (state.get('hft_positions') or {}).values():
        try:
            opened = float(pos.get('opened_at_epoch') or 0)
            if not opened:
                opened = calendar.timegm(time.strptime(pos['opened_at'], '%Y-%m-%dT%H:%M:%SZ'))
            if math.isfinite(opened) and opened > 0:
                pos['hold_seconds'] = round(max(0, now - opened), 1)
        except (KeyError, ValueError, TypeError, OverflowError):
            pass
