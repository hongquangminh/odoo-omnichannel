# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods,too-many-instance-attributes
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
"""In-memory Shopee order store behind ShopeeAPIClient._shopee_request (spec 2026-10-14, 6.1).

Configurable bound reading ('[]', '[)', '(]', '()') and answer order ('desc' by update_time, or 'shuffle' with a
seed: every call shuffles again, so orders of one second have no fixed order between calls); the cursor is a
position, like the real one (probe 13/10), so a cursor walk over a shuffled or changing list slides: it skips some
orders and repeats others. Hooks run before a given call number, so a test can update orders in the middle of a
run; ``on_list(fake, params)`` runs before every get_order_list call."""
import math
import random
from unittest.mock import patch

from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.exceptions import ShopeeAPIError
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient

DAY = 86400
# Probe 16/10/2026 (task0-results.md): get_order_list rejects TO_CONFIRM_RECEIVE, TO_RETURN and INVOICE_PENDING as
# order_status ("order_status is invalid"); the SHIPPED filter lists orders whose detail status is SHIPPED,
# TO_CONFIRM_RECEIVE or TO_RETURN. Written out here on purpose: the fake must not follow the code under test.
LISTED_UNDER = {
    'UNPAID': {'UNPAID'},
    'READY_TO_SHIP': {'READY_TO_SHIP'},
    'PROCESSED': {'PROCESSED'},
    'SHIPPED': {'SHIPPED', 'TO_CONFIRM_RECEIVE', 'TO_RETURN'},
    'COMPLETED': {'COMPLETED'},
    'IN_CANCEL': {'IN_CANCEL'},
    'CANCELLED': {'CANCELLED'},
}


class FakeShopee:

    def __init__(self, bounds='[]', order='desc', seed=0, page_size=100):
        self.bounds, self.order, self.page_size = bounds, order, page_size
        self.rng = random.Random(seed)
        self.orders = {}
        self.calls = []
        self.hooks = {}
        self.drop_details = {}
        self.history_floor = None   # create_time before it is silently left out (A2 counterexample, criterion 7e)
        self.cursor_blind = set()   # left out of every update_time listing: "every cursor walk missed X" (7e premise)
        self.on_list = None         # callable(fake, params) before every get_order_list call
        self.answers = []           # order_sn lists in the order each get_order_list call answered them

    # -- store --------------------------------------------------------------------------------------------
    def add(self, sn, update_time, status='READY_TO_SHIP', create_time=None):
        self.orders[sn] = {'order_sn': sn, 'update_time': int(update_time), 'order_status': status,
                           'create_time': int(create_time if create_time is not None else update_time - 600)}
        return self.orders[sn]

    def update(self, sn, update_time, status=None):
        order = self.orders[sn]
        order['update_time'] = int(update_time)
        statuses = const.ORDER_STATUSES_TO_SYNC
        order['order_status'] = status or statuses[(statuses.index(order['order_status']) + 1) % len(statuses)]

    def pending_hooks(self):
        """Call numbers whose hook never ran: the test never made that many Shopee calls."""
        return sorted(number for number, funcs in self.hooks.items() if funcs)

    def before_call(self, number, func):
        """Run ``func(self)`` just before the ``number``-th Shopee call (1-based, all operations)."""
        self.hooks.setdefault(number, []).append(func)

    def count(self, operation):
        return sum(1 for op, _params in self.calls if op == operation)

    def list_params(self):
        return [params for op, params in self.calls if op == 'get_order_list']

    # -- Shopee -------------------------------------------------------------------------------------------
    def _in(self, value, lo, hi):
        low_ok = value >= lo if self.bounds[0] == '[' else value > lo
        high_ok = value <= hi if self.bounds[1] == ']' else value < hi
        return low_ok and high_ok

    def request(self, client, operation, method='GET', params=None, body=None, is_file=False, **kwargs):
        for func in self.hooks.pop(len(self.calls) + 1, []):
            func(self)
        params = dict(params or {})
        self.calls.append((operation, params))
        if method.upper() != 'GET' or not operation.startswith('get_'):
            raise AssertionError(f'unexpected Shopee write {method} {operation}')
        if operation == 'get_order_list':
            return self._list(params)
        if operation == 'get_order_detail':
            return self._detail(params)
        if operation == 'get_escrow_detail':
            return {'order_sn': params['order_sn']}
        raise AssertionError(f'unexpected Shopee call {operation}')

    def _list(self, p):
        if self.on_list:
            self.on_list(self, p)
        lo, hi = int(p['time_from']), int(p['time_to'])
        if hi - lo > const.ORDER_LIST_MAX_DAYS_RANGE * DAY:
            raise AssertionError(f'window over 15 days: {lo}..{hi}')
        field, status = p['time_range_field'], p.get('order_status')
        if status and status not in LISTED_UNDER:
            raise ShopeeAPIError('get_order_list', 'error_param', 'Wrong parameters, detail: order_status is invalid.')
        rows = [o for o in self.orders.values()
                if self._in(o[field], lo, hi) and (not status or o['order_status'] in LISTED_UNDER[status])
                and not (field == 'create_time' and self.history_floor and o['create_time'] < self.history_floor)
                and not (field == 'update_time' and o['order_sn'] in self.cursor_blind)]
        rows.sort(key=lambda o: (-o['update_time'], o['order_sn']))
        if self.order == 'shuffle':
            self.rng.shuffle(rows)
        start = int(p.get('cursor') or 0)
        page = rows[start:start + self.page_size]
        self.answers.append([(o['order_sn'], o['update_time']) for o in page])
        more = start + self.page_size < len(rows)
        return {'order_list': [{'order_sn': o['order_sn']} for o in page], 'more': more,
                'next_cursor': str(start + self.page_size) if more else ''}

    def _detail(self, p):
        out = []
        for sn in p['order_sn_list'].split(','):
            if sn not in self.orders:
                continue
            left = self.drop_details.get(sn, 0)
            if left:
                self.drop_details[sn] = left - 1 if left != math.inf else left
                continue
            out.append(dict(self.orders[sn]))
        return {'order_list': out}

    def patch(self):
        return patch.object(ShopeeAPIClient, '_shopee_request', autospec=True, side_effect=self.request)
