# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-function-docstring,missing-class-docstring,except-pass
"""Cursor-free sweep of get_order_list.

A sweep walks [time_from, t0] from the newest second down, one window per call, and only trusts a call that
returned its whole window (more = false). Consecutive windows share one second, so every second is covered
whether Shopee reads time_from/time_to as inclusive or exclusive, and the order of the answer does not matter.
"""
from dataclasses import dataclass, replace
from datetime import datetime, time as dt_time, timezone
import time
from zoneinfo import ZoneInfo

from . import const

MAX_WIDTH = const.ORDER_LIST_MAX_DAYS_RANGE * 86400
MIN_WIDTH = 2
TARGET_PER_WINDOW = 80   # aim below the page size of 100 so the next window rarely overflows
TOKEN_PREFIX = 'v2:'
START_PREFIX = 'v2s:'


class LegacyTokenError(ValueError):
    """A page token this version does not issue (a Shopee cursor or garbage)."""


@dataclass(frozen=True)
class SweepState:
    run_id: str
    seq: int
    time_from: int
    t0: int
    hi: int
    width: int

    @property
    def is_terminal(self):
        """The page after the last window of a run that recorded dense windows: it only holds the resume date."""
        return self.width == 0


def now_ts():
    return int(time.time())


def utc_ts(dt):
    """Odoo naive UTC datetime -> epoch seconds."""
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def shop_day_start_ts(day, shop_tz=None):
    """Store-local midnight -> epoch seconds; an unset timezone defaults to Vietnam."""
    return int(datetime.combine(day, dt_time.min, tzinfo=ZoneInfo(shop_tz or 'Asia/Ho_Chi_Minh')).timestamp())


def first_state(run_id, time_from, t0):
    time_from, t0 = int(time_from), int(t0)
    hi = t0 + 1
    return SweepState(run_id, 1, time_from, t0, hi, max(MIN_WIDTH, min(MAX_WIDTH, hi - (time_from - 1))))


def window(state):
    return max(state.time_from - 1, state.hi - state.width), state.hi


def is_dense(lo, hi):
    return hi - lo <= MIN_WIDTH


def after_overflow(state, lo):
    """Narrow a window that did not fit one page; None when it cannot be narrowed (dense window)."""
    if is_dense(lo, state.hi):
        return None
    return replace(state, seq=state.seq + 1, width=max(MIN_WIDTH, (state.hi - lo) // 2))


def after_complete(state, lo, found):
    """The window below a whole one, sized from the density just seen; None once time_from is covered."""
    if lo <= state.time_from - 1:
        return None
    width = state.width * TARGET_PER_WINDOW // max(found, 1)
    return replace(state, seq=state.seq + 1, hi=lo + 1, width=min(MAX_WIDTH, max(MIN_WIDTH, width)))


def terminal(state):
    return replace(state, seq=state.seq + 1, width=0)


def start_token(run_id):
    return START_PREFIX + run_id


def encode(state):
    values = (state.run_id, state.seq, state.time_from, state.t0, state.hi, state.width)
    return TOKEN_PREFIX + ':'.join(str(v) for v in values)


def decode(token):
    """('start', run_id) for a first-page token, ('page', SweepState) for a later page."""
    token = token if isinstance(token, str) else ''
    if token.startswith(START_PREFIX) and len(token) > len(START_PREFIX):
        return 'start', token[len(START_PREFIX):]
    if token.startswith(TOKEN_PREFIX):
        parts = token[len(TOKEN_PREFIX):].split(':')
        if len(parts) == 6 and parts[0]:
            try:
                seq, time_from, t0, hi, width = (int(p) for p in parts[1:])
            except ValueError:
                pass
            else:
                return 'page', SweepState(parts[0], seq, time_from, t0, hi, width)
    raise LegacyTokenError(token)
