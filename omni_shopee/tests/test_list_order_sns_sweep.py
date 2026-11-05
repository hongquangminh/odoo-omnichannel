# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from ..exceptions import DenseWindowError
from .import_reliability_common import DAY, NOW, ImportCase


class TestListOrderSnsSweep(ImportCase):

    def test_every_unchanged_order_by_create_time_without_cursor(self):
        def scenario(_b, _o):
            for i in range(500):
                self.fake.add(f'C{i:04d}', NOW - i * 3000, status='COMPLETED' if i % 3 else 'READY_TO_SHIP',
                              create_time=NOW - 20 * DAY + i * 3000)
            movers = [f'C{i:04d}' for i in range(0, 500, 50)]
            self.fake.before_call(3, lambda f: [f.update(sn, NOW + 5, status='SHIPPED') for sn in movers])
            sns, calls = self.integration.adapter.list_order_sns(
                NOW - 20 * DAY, NOW, time_range_field='create_time', order_status='COMPLETED'
            )
            expected = {o['order_sn'] for o in self.fake.orders.values()
                        if o['order_status'] == 'COMPLETED' and o['order_sn'] not in movers}
            self.assertTrue(expected <= set(sns))
            self.assertEqual(len(sns), len(set(sns)))
            self.assertEqual(calls, self.fake.count('get_order_list'))
            self.assertTrue(all(not p.get('cursor') for p in self.fake.list_params()))
        self.for_each_variant(scenario)

    def test_without_status_filter_returns_every_status(self):
        self.fake.add('U1', NOW - 100, status='UNPAID')
        self.fake.add('R1', NOW - 100, status='READY_TO_SHIP')
        sns, _calls = self.integration.adapter.list_order_sns(NOW - DAY, NOW)
        self.assertEqual(set(sns), {'U1', 'R1'})

    def test_dense_window_raises_instead_of_a_partial_list(self):
        for i in range(100):
            self.fake.add(f'R{i:03d}', NOW - 100, status='READY_TO_SHIP')
        self.fake.add('U1', NOW - 100, status='UNPAID')
        with self.assertRaises(DenseWindowError):
            self.integration.adapter.list_order_sns(NOW - DAY, NOW)
