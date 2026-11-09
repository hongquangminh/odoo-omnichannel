# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from odoo.exceptions import AccessError, UserError
from odoo.tests.common import new_test_user

from .. import const, order_sweep
from .import_reliability_common import NOW, ImportCase


class TestImportDense(ImportCase):

    def hold(self):
        return self.env['omni.shopee.import.hold'].search([('store_id', '=', self.integration.id)])

    def test_dense_second_split_by_status_imports_everything(self):
        """Criterion 7: over 100 orders in one second, no status over 100."""
        def scenario(_b, _o):
            self.set_resume(NOW - 3600)
            for i in range(150):
                self.fake.add(f'D{i:03d}', NOW - 1800, status='READY_TO_SHIP' if i % 2 else 'PROCESSED')
            self.run_import()
            self.assert_all_received()
            self.assertFalse(self.hold().line_ids)
            self.assertEqual(self.resume_ts(), NOW - const.ORDER_LIST_RUN_END_MARGIN)
            self.assertTrue(all(not p.get('cursor') for p in self.fake.list_params()))
        self.for_each_variant(scenario)

    def test_dense_second_split_lists_to_confirm_receive_and_to_return_under_shipped(self):
        """Probe 16/10: Shopee rejects TO_CONFIRM_RECEIVE and TO_RETURN as list filters; SHIPPED lists them."""
        def scenario(_b, _o):
            self.set_resume(NOW - 3600)
            for i in range(110):        # over 100 in one second, but only 40 of them listed under SHIPPED
                status = ('TO_CONFIRM_RECEIVE', 'TO_RETURN', 'SHIPPED', 'READY_TO_SHIP')[i % 4 if i < 40 else 3]
                self.fake.add(f'D{i:03d}', NOW - 1800, status=status)
            self.run_import()
            self.assert_all_received()
            self.assertFalse(self.hold().line_ids)
            filters = {p.get('order_status') for p in self.fake.list_params()}
            self.assertFalse(filters & {'TO_CONFIRM_RECEIVE', 'TO_RETURN'}, filters)
        self.for_each_variant(scenario)

    def test_dense_status_in_the_middle_holds_the_resume_date(self):
        """Criterion 7b / scenario 9b: older seconds and other statuses of the dense second are still read."""
        def scenario(_b, _o):
            self.set_resume(NOW - 100)
            for ts in (NOW - 90, NOW - 80, NOW - 70):
                self.fake.add(f'OLD{ts}', ts)
            for i in range(150):
                self.fake.add(f'D{i:03d}', NOW - 50, status='READY_TO_SHIP')
            self.fake.add('OTHER', NOW - 50, status='SHIPPED')
            resume = self.resume_ts()
            self.run_import_held()
            for sn in ('OLD' + str(NOW - 90), 'OLD' + str(NOW - 80), 'OLD' + str(NOW - 70), 'OTHER'):
                self.assertTrue(self.input_file(sn), sn)
            self.assertEqual(self.resume_ts(), resume)
            hold = self.hold()
            self.assertEqual(hold.state, 'held')
            self.assertEqual(len(hold.line_ids), 1)       # windows sharing the dense second are merged
            self.assertEqual(hold.line_ids.order_status, 'READY_TO_SHIP')
            self.assertLessEqual(hold.line_ids.lo, NOW - 50)
            self.assertGreaterEqual(hold.line_ids.hi, NOW - 50)
            self.assertLessEqual(hold.line_ids.hi - hold.line_ids.lo, 2 * order_sweep.MIN_WIDTH)
            self.assertFalse(self.integration.shopee_import_run_id)
            self.assertTrue(self.env['mail.activity'].search_count([
                ('res_model', '=', 'omni.store'), ('res_id', '=', self.integration.id)]))
            self.assertFalse(self.integration._omni_receive_orders_start())   # no new run
            with self.assertRaises(UserError):
                self.integration.action_omni_import_orders_now()
            self.assert_no_loss()
        self.for_each_variant(scenario)

    def test_dense_window_with_updates_between_pages(self):
        """Scenario 9: 150 orders of one status in one second, some updated between pages."""
        self.set_resume(NOW - 3600)
        for i in range(150):
            self.fake.add(f'D{i:03d}', NOW - 1800)
        self.fake.before_call(4, lambda f: [f.update(f'D{i:03d}', NOW + 2) for i in range(10)])
        self.run_import_held()
        self.assertEqual(self.hold().state, 'held')
        self.assert_no_loss()

    def test_new_run_abandons_scanning_records(self):
        hold = self.env['omni.shopee.import.hold'].sudo().create({
            'store_id': self.integration.id, 'run_id': 'old', 't0': NOW, 'time_from': NOW - 10})
        self.integration._omni_receive_orders_start()
        self.assertEqual(hold.state, 'abandoned')

    def test_overlapping_dense_windows_make_one_line(self):
        """Consecutive windows share one second: the same dense second can overflow in two or three narrowed
        windows. They are one line (union); another status or a disjoint window is another line."""
        hold = self.env['omni.shopee.import.hold'].sudo().create({
            'store_id': self.integration.id, 'run_id': 'merge', 't0': NOW, 'time_from': NOW - 100})
        for lo, hi in ((100, 102), (101, 103), (99, 101)):
            hold._shopee_add_line(lo, hi, 'READY_TO_SHIP')
        hold._shopee_add_line(200, 202, 'READY_TO_SHIP')
        hold._shopee_add_line(100, 102, 'PROCESSED')
        lines = {(line.lo, line.hi, line.order_status) for line in hold.line_ids}
        self.assertEqual(lines, {(99, 103, 'READY_TO_SHIP'), (200, 202, 'READY_TO_SHIP'),
                                 (100, 102, 'PROCESSED')})

    def test_hold_is_read_only_for_users(self):
        manager = new_test_user(self.env, login='p95b_manager',
                                groups='base.group_user,omni_core.group_omni_manager')
        hold = self.env['omni.shopee.import.hold'].sudo().create({
            'store_id': self.integration.id, 'run_id': 'x', 't0': NOW, 'time_from': NOW - 10,
            'state': 'held'})
        hold.with_user(manager).read(['state'])
        with self.assertRaises(AccessError):
            hold.with_user(manager).write({'state': 'resolved'})

    def test_other_company_cannot_see_the_hold(self):
        other = self.env['res.company'].create({'name': 'Other Co (import hold)'})
        store = self.env['omni.store'].create({'name': 'Other Co Store', 'channel': 'shopee',
                                               'company_id': other.id})
        hold = self.env['omni.shopee.import.hold'].sudo().create({
            'store_id': store.id, 'run_id': 'y', 't0': NOW, 'time_from': NOW - 10, 'state': 'held'})
        line = hold._shopee_add_line(NOW - 5, NOW - 3, 'READY_TO_SHIP')
        manager = new_test_user(self.env, login='p95b_manager_a',
                                groups='base.group_user,omni_core.group_omni_manager')
        self.assertNotIn(other, manager.company_ids)
        for record in (hold, line):
            with self.assertRaises(AccessError):
                record.with_user(manager).read(['state'])
        self.assertFalse(self.env['omni.shopee.import.hold'].with_user(manager).search([('id', '=', hold.id)]))
