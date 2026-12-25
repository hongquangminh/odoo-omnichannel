# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger

from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job

from .. import ship_cutoff
from .ship_cutoff_common import B5_CUTOFF_UTC, ShipCutoffCase
from .test_import_two_transactions import TestImportTwoTransactions

AUTO = ship_cutoff.Decision(False, 'shipped_before_cutoff', 'auto_legacy')
REVIEW = ship_cutoff.Decision(False, 'unknown_ship_time', 'pending_review')


class TestShipCutoffSkipped(ShipCutoffCase):

    def record(self, sn, decision, status='SHIPPED', pickup=None, row=None):
        detail = self.order(sn, status, pickup=self.before if pickup is None else pickup)['data']
        return self.Skipped._shopee_record_skip(self.integration, sn, detail, decision, row=row)

    def test_record_creates_row(self):
        row = self.record('SN1', AUTO)
        self.assertRecordValues(row, [{
            'order_sn': 'SN1', 'reason': 'shipped_before_cutoff', 'state': 'auto_legacy', 'order_status': 'SHIPPED',
            'store_id': self.integration.id}])
        self.assertEqual(row.pickup_done_time,
                         datetime.fromtimestamp(self.before, tz=timezone.utc).replace(tzinfo=None))
        self.assertEqual(row.first_seen, row.last_seen)

    def test_record_again_updates_the_same_row(self):
        row = self.record('SN1', AUTO)
        two_days_ago = fields.Datetime.now() - timedelta(days=2)
        row.first_seen = two_days_ago
        again = self.record('SN1', REVIEW, status='COMPLETED', pickup=0, row=row)
        self.assertEqual(again, row)
        self.assertEqual(len(self.row('SN1')), 1)
        self.assertRecordValues(row, [{'state': 'pending_review', 'reason': 'unknown_ship_time',
                                       'order_status': 'COMPLETED', 'pickup_done_time': False}])
        self.assertEqual(row.first_seen, two_days_ago.replace(microsecond=0))

    def test_record_keeps_decided_states(self):
        for state in ('confirmed_legacy', 'import_requested'):
            with self.subTest(state=state):
                row = self.make_row(f'SN_{state}', state)
                self.record(row.order_sn, REVIEW, status='COMPLETED', pickup=0, row=row)
                self.assertEqual(row.state, state)
                self.assertEqual(row.order_status, 'COMPLETED')

    @mute_logger('odoo.sql_db')
    def test_concurrent_insert_updates_the_existing_row(self):
        existing = self.make_row('SN2', 'auto_legacy')
        row = self.record('SN2', REVIEW, status='COMPLETED', pickup=0)  # row=None: the insert collides
        self.assertEqual(row, existing)
        self.assertEqual(len(self.row('SN2')), 1)
        self.assertEqual(existing.state, 'pending_review')

    @mute_logger('odoo.sql_db')
    def test_concurrent_insert_not_visible_yet_retries(self):
        self.make_row('SN3', 'auto_legacy')
        with patch.object(type(self.Skipped), 'search', return_value=self.Skipped.browse()):
            with self.assertRaises(UserError):
                self.record('SN3', AUTO)

        # In a real queue job performed via Job.load(...).perform(), RetryableJobError is raised
        order_detail = self.order('SN3', 'SHIPPED', pickup=self.before)
        with patch.object(type(self.integration), '_omni_get_adapter') as mock_adapter_cls:
            mock_adapter = mock_adapter_cls.return_value
            mock_adapter.receive_order.return_value = order_detail
            self.integration.with_delay()._omni_import_order('SN3')
            job_record = self.env['queue.job'].search(
                [('method_name', '=', '_omni_import_order')], order='id desc', limit=1
            )
            self.assertTrue(job_record)
            job = Job.load(self.env, job_record.uuid)
            with patch.object(type(self.Skipped), 'search', return_value=self.Skipped.browse()):
                with self.assertRaises(RetryableJobError):
                    job.perform()

    def test_acl_roles_omni_user_and_manager(self):
        row = self.make_row('SN_ACL', 'auto_legacy')
        omni_user = new_test_user(
            self.env, login='omni_u', groups='base.group_user,omni_core.group_omni_user'
        )
        manager = new_test_user(
            self.env, login='omni_m', groups='base.group_user,omni_core.group_omni_manager'
        )
        accountant = new_test_user(
            self.env, login='kt_u', groups='base.group_user,account.group_account_user'
        )

        # 1. Omni User can read and import, but cannot confirm legacy
        self.assertEqual(row.with_user(omni_user).order_sn, 'SN_ACL')
        with self.assertRaises(AccessError):
            row.with_user(omni_user)._shopee_confirm_legacy('evidence')
        with self.assertRaises(AccessError):
            row.with_user(omni_user).action_open_confirm_wizard()

        # 2. Accountant can confirm legacy, but cannot import/retry
        with self.assertRaises(AccessError):
            row.with_user(accountant).action_import_order()
        with self.assertRaises(AccessError):
            row.with_user(accountant).action_retry_import()
        row.with_user(accountant)._shopee_confirm_legacy('evidence-kt')
        self.assertEqual(row.state, 'confirmed_legacy')

        # 3. Manager can unconfirm legacy and import/retry
        row.with_user(manager)._shopee_unconfirm_legacy('undo')
        self.assertEqual(row.state, 'pending_review')
        with patch.object(type(self.integration), '_omni_get_adapter') as mock_adapter_cls:
            mock_adapter = mock_adapter_cls.return_value
            mock_adapter.receive_order.return_value = self.order('SN_ACL', 'SHIPPED', pickup=self.after)
            row.with_user(manager).action_import_order()
        self.assertEqual(row.state, 'import_requested')

        # 4. Direct write refused for all
        for user in (omni_user, accountant, manager):
            with self.assertRaises(AccessError):
                row.with_user(user).write({'state': 'auto_legacy'})

    def test_input_file_link_is_looked_up(self):
        row = self.make_row('SN4', 'import_requested')
        self.assertFalse(row.input_file_id)
        input_file = self.InputFile.with_context(omni_skip_create_order=True).create({
            'store_id': self.integration.id, 'name': 'SN4', 'raw_data': {}})
        row.invalidate_recordset(['input_file_id', 'input_record_id'])
        self.assertEqual(row.input_file_id, input_file)
        self.assertEqual(row.input_record_id, input_file)

    def test_review_overdue(self):
        old = self.make_row('OLD', 'pending_review')
        old.first_seen = fields.Datetime.now() - timedelta(days=8)
        new = self.make_row('NEW', 'pending_review')
        old_auto = self.make_row('OLD_AUTO', 'auto_legacy')
        old_auto.first_seen = fields.Datetime.now() - timedelta(days=8)
        self.assertEqual([old.is_review_overdue, new.is_review_overdue, old_auto.is_review_overdue],
                         [True, False, False])

    def test_compute_is_review_overdue_null_first_seen(self):
        row = self.Skipped.new({'state': 'pending_review', 'first_seen': False})
        row._compute_is_review_overdue()
        self.assertFalse(row.is_review_overdue)

    def test_list_columns_and_date_filter(self):
        list_arch = self.Skipped.get_view(
            self.env.ref('omni_shopee.view_omni_shopee_order_skipped_list').id, 'list')['arch']
        for name in ('order_sn', 'pickup_done_time', 'reason', 'state', 'first_seen'):
            self.assertIn(f'name="{name}"', list_arch)
        search_arch = self.Skipped.get_view(
            self.env.ref('omni_shopee.view_omni_shopee_order_skipped_search').id, 'search')['arch']
        self.assertIn('date="first_seen"', search_arch)

    def test_access(self):
        row = self.make_row('SN5', 'auto_legacy')
        accountant = new_test_user(self.env, login='kt_skip', groups='base.group_user,account.group_account_user')
        self.assertEqual(row.with_user(accountant).order_sn, 'SN5')
        with self.assertRaises(AccessError):
            self.Skipped.with_user(accountant).create({
                'store_id': self.integration.id, 'order_sn': 'X', 'reason': 'multi_package',
                'state': 'pending_review'})
        plain = new_test_user(self.env, login='plain_skip', groups='base.group_user')
        with self.assertRaises(AccessError):
            row.with_user(plain).read(['order_sn'])

    def test_direct_write_is_refused(self):
        row = self.make_row('SN6', 'auto_legacy')
        accountant = new_test_user(self.env, login='kt_write', groups='base.group_user,account.group_account_user')
        manager = new_test_user(self.env, login='mgr_write',
                                groups='base.group_user,omni_core.group_omni_manager')
        for user in (accountant, manager):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                row.with_user(user).write({'state': 'confirmed_legacy', 'legacy_evidence': 'x'})
        self.assertRecordValues(row, [{'state': 'auto_legacy', 'legacy_evidence': False}])

    def test_other_company_cannot_see_the_row(self):
        row = self.make_row('SN7', 'auto_legacy')
        other = self.env['res.company'].create({'name': 'Other Co (ship cutoff)'})
        outsider = new_test_user(self.env, login='kt_other', groups='base.group_user,account.group_account_user',
                                 company_id=other.id, company_ids=[(6, 0, other.ids)])
        self.assertFalse(self.Skipped.with_user(outsider).search([('id', '=', row.id)]))
        with self.assertRaises(AccessError):
            row.with_user(outsider).read(['order_sn'])

    def test_bulk_import_and_retry_refuse_above_cap(self):
        """GitHub #242: Import/Retry buttons refuse selections above MAX_BULK_ACTION without touching rows."""
        rows = self.make_row('SN_CAP_1', 'pending_review') | self.make_row('SN_CAP_2', 'pending_review') | \
            self.make_row('SN_CAP_3', 'pending_review')
        cap_path = 'odoo.addons.omni_shopee.models.omni_shopee_order_skipped.MAX_BULK_ACTION'
        with patch(cap_path, 2):
            with self.assertRaisesRegex(UserError, 'At most 2 skipped orders can be processed at once; 3 are selected'):
                rows.action_import_order()
            with self.assertRaisesRegex(UserError, 'At most 2 skipped orders can be processed at once; 3 are selected'):
                rows.action_retry_import()
            self.assertEqual(set(rows.mapped('state')), {'pending_review'})
            result = rows[:2].action_retry_import()
        self.assertEqual(result['tag'], 'display_notification')


class TestTwoSkippedRows(TestImportTwoTransactions):

    def _cleanup_committed_store(self, env, store_id):
        env['omni.shopee.order.skipped'].search([('store_id', '=', store_id)]).unlink()

    # Drop inherited Task 10 tests so they do not run a second time
    test_stale_page_cannot_commit_after_a_new_run = None
    test_two_input_files_for_one_order = None
    test_two_recovery_starts_leave_one_chain = None
    test_running_step_of_an_old_chain_cannot_commit_after_a_new_chain = None
    test_two_lines_resolved_at_the_same_time_release_the_hold = None

    @mute_logger('odoo.sql_db')
    def test_two_skipped_rows_for_one_order(self):
        """3.4 b: two transactions record the same skipped order: one row, the other one retries."""
        with self.committed_store() as store_id:
            with self.cursor_env({'job_uuid': 'tx-b'}) as env_b, self.cursor_env() as env_c:
                env_b.cr.execute('SELECT 1')  # B's snapshot before C commits
                store_c = env_c['omni.store'].browse(store_id)
                decision = ship_cutoff.Decision(False, 'shipped_before_cutoff', 'auto_legacy')
                env_c['omni.shopee.order.skipped']._shopee_record_skip(store_c, 'SAME', {'order_sn': 'SAME'}, decision)
                env_c.cr.commit()
                store_b = env_b['omni.store'].browse(store_id)
                with self.assertRaises(RetryableJobError):
                    env_b['omni.shopee.order.skipped']._shopee_record_skip(
                        store_b, 'SAME', {'order_sn': 'SAME'}, decision)
            with self.cursor_env() as env:
                self.assertEqual(env['omni.shopee.order.skipped'].search_count(
                    [('store_id', '=', store_id), ('order_sn', '=', 'SAME')]), 1)

    @mute_logger('odoo.sql_db')
    def test_creation_cutover_race_retries_and_converges(self):
        detail = {'order_sn': 'B5-RACE', 'create_time': 1798736399, 'order_status': 'READY_TO_SHIP'}
        with self.committed_store() as store_id:
            with self.cursor_env() as setup:
                setup['omni.store'].browse(store_id).write({
                    'orders_cut_off_datetime': B5_CUTOFF_UTC, 'import_enabled': True,
                })
                setup.cr.commit()
            with self.cursor_env({'job_uuid': 'b5-race'}) as first, self.cursor_env() as second:
                first.cr.execute('SELECT 1')
                second_store = second['omni.store'].browse(store_id)
                self.assertFalse(second_store._omni_filter_received_orders([detail]))
                second.cr.commit()
                first_store = first['omni.store'].browse(store_id)
                with self.assertRaises(RetryableJobError):
                    first_store._omni_import_order_if_eligible('B5-RACE', 'READY_TO_SHIP', order_detail=detail)
            with self.cursor_env() as retry:
                store = retry['omni.store'].browse(store_id)
                outcome, _input, reason = store._omni_import_order_if_eligible(
                    'B5-RACE', 'READY_TO_SHIP', order_detail=detail)
                self.assertEqual((outcome, reason), ('rejected', 'before_cutover'))
                self.assertEqual(len(store._shopee_lookup_skipped_rows(['B5-RACE'])), 1)
