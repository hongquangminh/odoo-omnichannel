# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import new_test_user

from ..shopee_api import ShopeeAPIClient
from .ship_cutoff_common import ShipCutoffCase, fake_create_order_from_input


class TestShipCutoffImport(ShipCutoffCase):

    def setUp(self):
        super().setUp()
        self.accountant = new_test_user(self.env, login='kt_import',
                                        groups='base.group_user,account.group_account_user')

    def skipped(self, sn, state='auto_legacy'):
        return self.make_row(sn, state).with_user(self.accountant)

    def press(self, row, returned):
        with patch.object(ShopeeAPIClient, 'receive_order', return_value=returned):
            row.action_import_order()
        row.invalidate_recordset()

    def create_jobs(self, sn):
        return self.jobs('_omni_create_order_from_input').filtered(
            lambda j: j.args and j.args[0] == self.input_file(sn)
        )

    def status(self, row):
        row.env.invalidate_all()
        return row.import_status

    def test_import_button(self):
        row = self.skipped('IMP')
        self.press(row, self.order('IMP', 'SHIPPED', pickup=self.before))
        self.assertRecordValues(row, [{'state': 'import_requested', 'import_requested_by': self.accountant.id,
                                       'import_fetch_error': False}])
        self.assertEqual(row.input_file_id, self.input_file('IMP'))
        self.assertEqual(len(self.create_jobs('IMP')), 1)
        self.assertEqual(self.status(row), 'in_progress')
        # the next update of that order is not skipped any more (it has an input record)
        kept = self.integration._omni_filter_received_orders([self.order('IMP', 'COMPLETED', pickup=self.before)])
        self.assertEqual([o['id'] for o in kept], ['IMP'])

    def test_status_is_empty_before_a_request(self):
        self.assertFalse(self.skipped('NOREQ').import_status)

    def test_import_refused_on_confirmed_row(self):
        row = self.skipped('CONF', 'confirmed_legacy')
        with self.assertRaises(UserError):
            self.press(row, self.order('CONF', 'SHIPPED', pickup=self.before))

    def test_import_needs_an_accountant_of_the_company(self):
        sales = new_test_user(self.env, login='sales_import', groups='base.group_user,sales_team.group_sale_salesman')
        row = self.make_row('NOPE', 'auto_legacy')
        with self.assertRaises(AccessError):
            row.with_user(sales).action_import_order()
        other = self.env['res.company'].create({'name': 'Other Co (import)'})
        outsider = new_test_user(self.env, login='kt_other_import',
                                 groups='base.group_user,account.group_account_user',
                                 company_id=other.id, company_ids=[(6, 0, other.ids)])
        with self.assertRaises(AccessError):
            row.with_user(outsider).action_import_order()
        self.assertEqual(row.state, 'auto_legacy')

    def test_fetch_failure_then_polling_imports_the_order(self):
        row = self.skipped('LATER')
        self.press(row, {})
        self.assertEqual(self.status(row), 'fetch_failed')
        self.assertTrue(row.import_fetch_error)
        with patch.object(ShopeeAPIClient, 'receive_orders',
                          return_value=([self.order('LATER', 'SHIPPED', pickup=self.before)], None)):
            self.integration._omni_receive_orders_page()
        self.assertTrue(self.input_file('LATER'))
        self.assertEqual(self.status(row), 'in_progress')

    def test_auto_import_after_data_change_shows_progress(self):
        row = self.skipped('FIXED')
        with patch.object(ShopeeAPIClient, 'receive_orders',
                          return_value=([self.order('FIXED', 'SHIPPED', pickup=self.after)], None)):
            self.integration._omni_receive_orders_page()
        self.assertEqual(row.state, 'import_requested')
        self.assertEqual(self.status(row), 'in_progress')

    def test_retry_after_fetch_failure(self):
        row = self.skipped('RETRY_FETCH')
        self.press(row, {})
        with patch.object(ShopeeAPIClient, 'receive_order', return_value=self.order('RETRY_FETCH')):
            row.action_retry_import()
        self.assertTrue(self.input_file('RETRY_FETCH'))
        self.assertEqual(self.status(row), 'in_progress')

    def test_failed_create_order_retry_runs_the_job(self):
        row = self.skipped('RETRY_CREATE')
        self.press(row, self.order('RETRY_CREATE', 'SHIPPED', pickup=self.before))
        old_job = self.create_jobs('RETRY_CREATE')
        old_job.write({'state': 'failed'})
        self.assertEqual(self.status(row), 'failed_create_order')
        row.action_retry_import()
        jobs = self.create_jobs('RETRY_CREATE')
        self.assertEqual(len(jobs), 2)
        self.assertEqual(self.status(row), 'in_progress')  # the newest job decides, the failed one is history
        with patch.object(type(self.integration), '_omni_create_order_from_input', fake_create_order_from_input):
            self.perform(jobs - old_job)
        self.assertEqual(self.status(row), 'imported')
        self.assertEqual(old_job.state, 'failed')

    def test_retry_does_nothing_while_in_progress(self):
        row = self.skipped('BUSY')
        self.press(row, self.order('BUSY', 'SHIPPED', pickup=self.before))
        row.action_retry_import()
        self.assertEqual(len(self.create_jobs('BUSY')), 1)

    def test_failed_pipeline_wins_and_retry_runs_the_step_to_the_end(self):
        row = self.skipped('PIPE')
        self.press(row, self.order('PIPE', 'SHIPPED', pickup=self.before))
        with patch.object(type(self.integration), '_omni_create_order_from_input', fake_create_order_from_input):
            self.perform(self.create_jobs('PIPE'))
        self.assertEqual(self.status(row), 'imported')
        input_record = self.input_file('PIPE')
        order = input_record.order_id
        self.assertTrue(order)
        order.write({'omni_state_error': 'Failed step validation error'})
        self.assertEqual(self.status(row), 'failed_pipeline')
        with patch.object(
            type(order), 'action_omni_retry_status', side_effect=lambda: order.write({'omni_state_error': False})
        ):
            row.action_retry_import()
        self.assertFalse(order.omni_state_error)
        self.assertEqual(self.status(row), 'imported')

    def test_webhook_code_3_skipped_before_cutoff(self):
        """Webhook code 3 for new order shipped before cutoff -> no input record, has skipped row."""
        self.integration.receive_orders_cron_id_active = True
        ordersn = 'HOOK_NEW_CUTOFF'
        with patch.object(type(self.integration), '_omni_get_adapter') as mock_adapter_cls:
            mock_adapter = mock_adapter_cls.return_value
            mock_adapter.receive_order.return_value = self.order(ordersn, 'SHIPPED', pickup=self.before)
            self.integration._shopee_process_order_status_webhook(ordersn, 'READY_TO_SHIP')
            self.perform_jobs(method_name='_omni_import_order')

        self.assertFalse(self.input_file(ordersn))
        row = self.row(ordersn)
        self.assertTrue(row)
        self.assertEqual(row.reason, 'shipped_before_cutoff')
        self.assertEqual(row.state, 'auto_legacy')

    def test_reimport_skipped_order_via_omni_import_order(self):
        """Re-importing a skipped order goes through _omni_import_order."""
        row = self.skipped('REIMP')
        with patch.object(type(self.integration), '_omni_import_order') as mock_import:
            mock_import.return_value = self.InputFile
            row.action_import_order()
            mock_import.assert_called_once_with('REIMP')

    def test_assert_company_isolated_skipped_and_wizard(self):
        """assert_company_isolated for omni.shopee.order.skipped and confirm wizard."""
        user_b = new_test_user(
            self.env, login='kt_user_b',
            groups='base.group_user,account.group_account_user',
            company_id=self.company_b.id,
            company_ids=[(6, 0, self.company_b.ids)],
        )
        row = self.make_row('ISO_ROW', 'auto_legacy')
        self.assert_company_isolated(row, user=user_b)

        wizard = self.env['omni.shopee.order.skipped.confirm'].create({
            'skipped_ids': [(6, 0, row.ids)],
            'note': 'PXK-ISO',
        })
        self.assert_company_isolated(wizard, user=user_b)
