# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import date, datetime
import itertools

from odoo.tests.common import TransactionCase

from odoo.addons.omni_shopee import order_sweep as sw

DAY = 86400


def covered(lo, hi, bounds):
    """Seconds a call [lo, hi] really covers under one reading of Shopee's bounds."""
    first = lo if bounds[0] == '[' else lo + 1
    last = hi if bounds[1] == ']' else hi - 1
    return set(range(first, last + 1))


class TestOrderSweep(TransactionCase):

    def walk(self, time_from, t0, found_per_window=50):
        state, windows = sw.first_state('r', time_from, t0), []
        while state:
            lo, hi = sw.window(state)
            self.assertLessEqual(hi - lo, sw.MAX_WIDTH)
            windows.append((lo, hi))
            state = sw.after_complete(state, lo, found_per_window)
        return windows

    def test_windows_cover_every_second_under_every_bound_reading(self):
        for time_from, t0, found in [(1000, 1000 + 40 * DAY, 3), (1000, 1010, 500), (5, 5, 1), (1000, 1003, 0)]:
            windows = self.walk(time_from, t0, found)
            for bounds in ('[]', '[)', '(]', '()'):
                seen = set().union(*(covered(lo, hi, bounds) for lo, hi in windows))
                self.assertTrue(set(range(time_from, t0 + 1)) <= seen, (time_from, t0, found, bounds))

    def test_hi_strictly_decreases_and_the_walk_ends(self):
        windows = self.walk(0, 30 * DAY, found_per_window=10_000)
        his = [hi for _lo, hi in windows]
        self.assertTrue(all(a > b for a, b in itertools.pairwise(his)))
        self.assertEqual(windows[-1][0], -1)

    def test_overflow_narrows_until_dense(self):
        state = sw.first_state('r', 0, 10 * DAY)
        while True:
            lo, hi = sw.window(state)
            nxt = sw.after_overflow(state, lo)
            if nxt is None:
                self.assertTrue(sw.is_dense(lo, hi))
                self.assertLessEqual(hi - lo, 2)
                break
            self.assertEqual(nxt.hi, state.hi)
            self.assertLess(nxt.width, state.width)
            self.assertEqual(nxt.seq, state.seq + 1)
            state = nxt

    def test_next_width_follows_density(self):
        state = sw.SweepState('r', 3, 0, 10 * DAY, 10 * DAY + 1, 1000)
        lo = state.hi - 1000
        nxt = sw.after_complete(state, lo, 40)
        self.assertEqual((nxt.hi, nxt.width, nxt.seq), (lo + 1, 2000, 4))
        self.assertEqual(sw.after_complete(state, lo, 0).width, 80_000)
        self.assertEqual(sw.after_complete(state, lo, 10_000_000).width, sw.MIN_WIDTH)

    def test_tokens_round_trip_and_differ(self):
        state = sw.first_state('a1b2', 100, 200)
        kind, decoded = sw.decode(sw.encode(state))
        self.assertEqual((kind, decoded), ('page', state))
        self.assertEqual(sw.decode(sw.start_token('a1b2')), ('start', 'a1b2'))
        nxt = sw.after_complete(state, sw.window(state)[0], 1)
        self.assertIsNone(nxt)  # [99, 201] reaches time_from - 1
        self.assertNotEqual(sw.encode(state), sw.encode(sw.terminal(state)))
        self.assertTrue(sw.terminal(state).is_terminal)

    def test_legacy_and_garbage_tokens_are_refused(self):
        for token in ('cursor_page_2', '12345', 'v2:', 'v2:x:1:2', 'v2s:', 'v2:x:a:1:2:3:4', None):
            with self.assertRaises(sw.LegacyTokenError, msg=token):
                sw.decode(token)

    def test_time_conversions(self):
        self.assertEqual(sw.utc_ts(datetime(2026, 12, 1, 0, 0)), 1796083200)
        self.assertEqual(sw.shop_day_start_ts(date(2026, 12, 1)), 1796083200 - 7 * 3600)

    def test_future_resume_date_gives_a_valid_first_window(self):
        state = sw.first_state('r', 2000, 1000)
        self.assertGreaterEqual(state.width, sw.MIN_WIDTH)

    def test_shop_day_start_uses_timezone_and_vietnam_fallback(self):
        day = date(2026, 12, 1)
        midnight_utc = 1796083200
        self.assertEqual(sw.shop_day_start_ts(day, 'America/Sao_Paulo'), midnight_utc + 3 * 3600)
        self.assertEqual(sw.shop_day_start_ts(day, False), midnight_utc - 7 * 3600)
