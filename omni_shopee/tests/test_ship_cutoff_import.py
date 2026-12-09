# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import new_test_user

from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job

from ..exceptions import ShopeeAPIError
from ..shopee_api import ShopeeAPIClient
from .ship_cutoff_common import ShipCutoffCase, fake_create_order_from_input


class TestShipCutoffImport(ShipCutoffCase):

    def setUp(self):
        super().setUp()
        self.omni_user = new_test_user(
            self.env, login='omni_import',
            groups='base.group_user,omni_core.group_omni_user,sales_team.group_sale_salesman'
        )
        self.accountant = new_test_user(
            self.env, login='kt_import', groups='base.group_user,account.group_account_user'
        )

    def skipped(self, sn, state='auto_legacy'):
        return self.make_row(sn, state).with_user(self.omni_user)

    def press(self, row, returned):
        if isinstance(returned, Exception):
            with patch.object(ShopeeAPIClient, 'receive_order', side_effect=returned):
                row.action_import_order()
        else:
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
        self.assertRecordValues(row, [{'state': 'import_requested', 'import_requested_by': self.omni_user.id,
                                       'import_fetch_error': False}])
        self.assertEqual(row.input_file_id, self.input_file('IMP'))
        jobs = self.create_jobs('IMP')
        self.assertEqual(len(jobs), 1)
        # Test that enqueued job's recordset is not superuser
        self.assertFalse(jobs[0].records.env.su)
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

    def test_import_needs_an_operational_user_of_the_company(self):
        sales = new_test_user(self.env, login='sales_import', groups='base.group_user,sales_team.group_sale_salesman')
        row = self.make_row('NOPE', 'auto_legacy')
        with self.assertRaises(AccessError):
            row.with_user(sales).action_import_order()
        other = self.env['res.company'].create({'name': 'Other Co (import)'})
        outsider = new_test_user(self.env, login='omni_other_import',
                                 groups='base.group_user,omni_core.group_omni_user',
                                 company_id=other.id, company_ids=[(6, 0, other.ids)])
        with self.assertRaises(AccessError):
            row.with_user(outsider).action_import_order()
        # An accountant without omni user permissions cannot import
        with self.assertRaises(AccessError):
            row.with_user(self.accountant).action_import_order()
        self.assertEqual(row.state, 'auto_legacy')

    def test_fetch_failure_then_polling_imports_the_order(self):
        row = self.skipped('LATER')
        self.press(row, {})
        self.assertEqual(self.status(row), 'fetch_failed')
        self.assertTrue(row.import_fetch_error)
        with patch.object(ShopeeAPIClient, 'receive_orders',
                          return_value=([self.order('LATER', 'SHIPPED', pickup=self.before)], None)):
            run = self.integration._omni_import_open_run()
            run._omni_import_run_page(1)
        self.assertTrue(self.input_file('LATER'))
        self.assertEqual(self.status(row), 'in_progress')

    def test_auto_import_after_data_change_shows_progress(self):
        row = self.skipped('FIXED')
        with patch.object(ShopeeAPIClient, 'receive_orders',
                          return_value=([self.order('FIXED', 'SHIPPED', pickup=self.after)], None)):
            run = self.integration._omni_import_open_run()
            run._omni_import_run_page(1)
        self.assertEqual(row.state, 'import_requested')
        self.assertEqual(self.status(row), 'in_progress')

    def test_retry_after_fetch_failure(self):
        row = self.skipped('RETRY_FETCH')
        self.press(row, {})
        with patch.object(ShopeeAPIClient, 'receive_order', return_value={}):
            failed_action = row.action_retry_import()
        self.assertEqual(failed_action['params']['type'], 'warning')
        self.assertTrue(failed_action['params']['sticky'])
        self.assertIn('0 order(s) retried; 1 failed; 0 skipped.', failed_action['params']['message'])
        with patch.object(ShopeeAPIClient, 'receive_order', return_value=self.order('RETRY_FETCH')):
            action = row.action_retry_import()
        self.assertEqual(action['tag'], 'display_notification')
        self.assertEqual(action['params']['type'], 'success')
        self.assertIn('1 order(s) retried; 0 failed; 0 skipped.', action['params']['message'])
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
        action = row.action_retry_import()
        self.assertEqual(action['tag'], 'display_notification')
        self.assertEqual(action['params']['type'], 'warning')
        self.assertIn('0 order(s) retried; 0 failed; 1 skipped.', action['params']['message'])
        self.assertEqual(len(self.create_jobs('BUSY')), 1)

    def test_failed_pipeline_wins_and_retry_runs_the_step_to_the_end(self):
        st = self.env['omni.order.state'].search([
            ('store_id', '=', self.integration.id), ('code', '=', 'SHIPPED')
        ], limit=1)
        if st:
            st.confirm_order = True
        else:
            self.env['omni.order.state'].create({
                'name': 'Shipped Status',
                'store_id': self.integration.id,
                'code': 'SHIPPED',
                'confirm_order': True,
            })
        row = self.skipped('PIPE')
        self.press(row, self.order('PIPE', 'SHIPPED', pickup=self.before))
        with patch.object(type(self.integration), '_omni_create_order_from_input', fake_create_order_from_input):
            self.perform(self.create_jobs('PIPE'))
        self.assertEqual(self.status(row), 'imported')
        input_record = self.input_file('PIPE')
        order = input_record.order_id
        self.assertTrue(order)
        order.write({
            'omni_status_code': 'SHIPPED',
            'omni_state_error': 'Failed step validation error',
            'state': 'draft',
            'omni_status_applied_code': False,
        })
        self.assertEqual(self.status(row), 'failed_pipeline')
        # Calling row.action_retry_import() invokes order.action_omni_retry_status()
        row.action_retry_import()
        self.assertFalse(order.omni_state_error)
        self.assertEqual(order.state, 'sale')
        self.assertEqual(self.status(row), 'imported')

    def test_already_sudoed_caller_import_drops_elevation(self):
        """Re-importing with an already-sudoed caller drops elevation on enqueued job."""
        row = self.skipped('SUDO_IMP').sudo()
        self.assertTrue(row.env.su)
        self.assertEqual(row.env.uid, self.omni_user.id)
        self.press(row, self.order('SUDO_IMP', 'SHIPPED', pickup=self.before))
        jobs = self.create_jobs('SUDO_IMP')
        self.assertTrue(jobs)
        self.assertFalse(jobs[0].records.env.su)
        self.assertEqual(jobs[0].records.env.uid, self.omni_user.id)

    def test_already_sudoed_caller_input_record_retry_drops_elevation(self):
        """Input-record retry with an already-sudoed caller enqueues non-elevated job."""
        row = self.skipped('SUDO_RETRY_REC')
        self.press(row, self.order('SUDO_RETRY_REC', 'SHIPPED', pickup=self.before))
        old_job = self.create_jobs('SUDO_RETRY_REC')
        old_job.write({'state': 'failed'})
        self.assertEqual(self.status(row), 'failed_create_order')
        sudo_row = row.sudo()
        self.assertTrue(sudo_row.env.su)
        sudo_row.action_retry_import()
        new_jobs = self.create_jobs('SUDO_RETRY_REC') - old_job
        self.assertTrue(new_jobs)
        self.assertFalse(new_jobs[0].records.env.su)
        self.assertEqual(new_jobs[0].records.env.uid, self.omni_user.id)

    def test_already_sudoed_caller_status_retry_drops_elevation(self):
        """Status retry with an already-sudoed caller executes status method without sudo."""
        st = self.env['omni.order.state'].search([
            ('store_id', '=', self.integration.id), ('code', '=', 'SHIPPED')
        ], limit=1)
        if st:
            st.confirm_order = True
        else:
            self.env['omni.order.state'].create({
                'name': 'Shipped Status',
                'store_id': self.integration.id,
                'code': 'SHIPPED',
                'confirm_order': True,
            })
        row = self.skipped('SUDO_PIPE')
        self.press(row, self.order('SUDO_PIPE', 'SHIPPED', pickup=self.before))
        with patch.object(type(self.integration), '_omni_create_order_from_input', fake_create_order_from_input):
            self.perform(self.create_jobs('SUDO_PIPE'))
        input_record = self.input_file('SUDO_PIPE')
        order = input_record.order_id
        order.write({
            'omni_status_code': 'SHIPPED',
            'omni_state_error': 'Transient workflow failure',
            'state': 'draft',
            'omni_status_applied_code': False,
        })
        self.assertEqual(self.status(row), 'failed_pipeline')

        orig_action = type(order).action_omni_retry_status
        spy_calls = []

        def spy_retry_status(order_self):
            spy_calls.append((order_self.env.uid, order_self.env.su))
            return orig_action(order_self)

        sudo_row = row.sudo()
        self.assertTrue(sudo_row.env.su)
        with patch.object(type(order), 'action_omni_retry_status', side_effect=spy_retry_status, autospec=True):
            sudo_row.action_retry_import()

        self.assertEqual(spy_calls, [(self.omni_user.id, False)])
        self.assertFalse(order.omni_state_error)
        self.assertEqual(order.state, 'sale')
        self.assertEqual(self.status(row), 'imported')

    def test_transient_error_inside_job_propagates_as_retryable_job_error(self):
        row = self.skipped('TRANS_JOB')
        row.with_delay()._shopee_fetch_order()
        job_record = self.env['queue.job'].search(
            [('method_name', '=', '_shopee_fetch_order')], order='id desc', limit=1
        )
        self.assertTrue(job_record)
        job = Job.load(self.env, job_record.uuid)
        err = ShopeeAPIError('get_order_detail', 'error_server', 'Shopee busy')
        with patch.object(ShopeeAPIClient, 'receive_order', side_effect=err):
            with self.assertRaises(RetryableJobError):
                job.perform()

    def test_existing_retryable_job_error_passes_through(self):
        row = self.skipped('RETRY_PASS')
        orig = RetryableJobError('Shopee retry', seconds=120)
        with patch.object(ShopeeAPIClient, 'receive_order', side_effect=orig):
            with self.assertRaises(RetryableJobError) as cm:
                row.action_import_order()
            self.assertIs(cm.exception, orig)

    def test_transient_error_outside_job_recorded_on_row(self):
        row = self.skipped('TRANS_UI')
        err = ShopeeAPIError('get_order_detail', 'error_server', 'Shopee busy')
        with self.assertLogs('odoo.addons.omni_shopee.models.omni_shopee_order_skipped', level='WARNING'):
            self.press(row, err)
        self.assertEqual(self.status(row), 'fetch_failed')
        self.assertIn('error_server', row.import_fetch_error)

    def test_failure_diagnostics_exposed_for_both_stages(self):
        """Accountant without input record ACL can view failure diagnostics."""
        # Stage 1: failed_create_order exposes input_record_last_error
        row1 = self.skipped('DIAG1')
        self.press(row1, self.order('DIAG1', 'SHIPPED', pickup=self.before))
        job1 = self.create_jobs('DIAG1')
        job1.write({'state': 'failed', 'exc_message': 'Product barcode missing on line 1'})
        row1.env.invalidate_all()
        self.assertEqual(row1.import_status, 'failed_create_order')
        self.assertIn('Product barcode missing on line 1', row1.with_user(self.accountant).input_record_last_error)

        # Stage 2: failed_pipeline exposes order_state_error
        row2 = self.skipped('DIAG2')
        self.press(row2, self.order('DIAG2', 'SHIPPED', pickup=self.before))
        with patch.object(type(self.integration), '_omni_create_order_from_input', fake_create_order_from_input):
            self.perform(self.create_jobs('DIAG2'))
        input_record = self.input_file('DIAG2')
        order = input_record.order_id
        self.assertTrue(order)
        order.write({'omni_state_error': 'Invoice date outside fiscal period'})
        row2.env.invalidate_all()
        self.assertEqual(row2.import_status, 'failed_pipeline')
        self.assertEqual(row2.with_user(self.accountant).order_state_error, 'Invoice date outside fiscal period')

    def test_webhook_code_3_skipped_before_cutoff(self):
        """Webhook code 3 for new order shipped before cutoff -> no input record, has skipped row."""
        self.integration.import_enabled = True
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
