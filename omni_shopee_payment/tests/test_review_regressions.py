# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,import-error,no-name-in-module,too-many-locals
"""PR #20: preserve settled accounting and isolate recovery failures."""
from contextlib import ExitStack
from datetime import datetime
from functools import partial
from unittest.mock import Mock, patch

from odoo.exceptions import UserError
from odoo.tests.common import new_test_user

from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.omni_shopee.api.transport import TransportMixin
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient

from .common import ShopeePaymentCase


LOGGER = 'odoo.addons.omni_shopee_payment.models.omni_store_payment'
SN = 'SYN-ORDER-16'


class TestReviewRegressions(ShopeePaymentCase):
    """Exercise the accounting boundaries using actual ORM records and queued jobs."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.operator = new_test_user(
            cls.env, login='sp_task12_operator',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=cls.company.id, company_ids=[(6, 0, cls.company.ids)])

    def test_sync_rereads_posted_state_after_api(self):
        """A fresh API reply cannot replace amounts frozen by a backlog settlement."""
        self.make_order(SN, 1)
        escrow = self.sync(SN)
        self.assertEqual(escrow.state, 'ready')
        before = escrow.read(['escrow_amount', 'raw_data', 'release_time'])[0]
        detail = self.fixture(SN)
        detail['order_income']['escrow_amount'] = 123

        def posted_during_api(_client, _sn):
            # A database-side transition leaves the sync's prefetched state stale.
            self.env.flush_all()
            self.env.cr.execute("UPDATE omni_shopee_escrow SET state = 'posted' WHERE id = %s", [escrow.id])
            return detail

        with patch.object(ShopeeAPIClient, 'get_escrow_detail_full', autospec=True,
                          side_effect=posted_during_api):
            self.shopee_store._shopee_sync_escrow(SN)
        self.assertEqual(escrow.state, 'posted')
        self.assertEqual(escrow.read(['escrow_amount', 'raw_data', 'release_time'])[0], before)
        self.assertEqual(escrow.refund_evidence, detail)

    def test_escrow_cron_transient_keeps_other_shops_and_stages(self):
        """A failed stage rolls back its jobs; every other shop and stage keeps theirs."""
        stores = self.shopee_store
        for suffix in ('failing', 'after'):
            stores |= self.shopee_store.copy({'name': suffix, 'shopee_shop_id': 'task12-' + suffix})
        stages = ('_shopee_escrow_discovery', '_shopee_escrow_backlog',
                  '_shopee_return_credit_note_backlog', '_shopee_post_release_recheck')

        def run(store, stage, failed):
            store.with_delay(identity_key=f'task12:{store.id}:{stage}', channel='root.shopee'
                             )._shopee_sync_escrow(stage)
            if store.id == stores[1].id and stage == failed:
                raise RetryableJobError('private API details must not be logged')

        for failed in stages:
            self.env['queue.job'].search([('identity_key', '=like', 'task12:%')]).unlink()
            with self.subTest(stage=failed), ExitStack() as stack:
                stack.enter_context(patch.object(type(stores), 'search', return_value=stores.with_user(self.operator)))
                for stage in stages:
                    stack.enter_context(patch.object(
                        type(stores), stage, autospec=True, side_effect=partial(run, stage=stage, failed=failed)))
                with self.assertLogs(LOGGER, level='WARNING') as logged:
                    self.env['omni.store'].with_user(self.operator)._cron_shopee_escrow()
            self.assertEqual(len(logged.records), 1)
            self.assertNotIn('private API details', logged.output[0])
            jobs = self.env['queue.job'].search([('identity_key', '=like', 'task12:%')])
            self.assertEqual(set(jobs.mapped('identity_key')), {
                f'task12:{store.id}:{stage}' for store in stores for stage in stages
                if not (store == stores[1] and stage == failed)})

    def test_malformed_listing_envelope_holds_the_discovery_cursor(self):
        """A failed list response cannot mark the discovery slice as complete."""
        state = self.shopee_store._shopee_escrow_sync_state()
        before = datetime.combine(self.shopee_store.shopee_escrow_start_date, datetime.min.time())
        state.last_release_time = before
        missing_response = Mock(headers={'Content-Type': 'application/json'})
        missing_response.json.return_value = {'error': '', 'escrow_list': [], 'more': False}
        with patch.object(ShopeeAPIClient, '_shopee_request_once', new=TransportMixin._shopee_request_once), \
             patch.object(ShopeeAPIClient, 'check_and_refresh_token', return_value=False), \
             patch('odoo.addons.omni_shopee.shopee_api.requests.get', return_value=missing_response), \
             self.assertLogs(LOGGER, level='WARNING') as logged:
            self.assertFalse(self.shopee_store._shopee_escrow_discovery())
        self.assertEqual(state.last_release_time, before)
        self.assertIn('ShopeeResponseFormatError', logged.output[0])

    def test_malformed_page_holds_the_cursor_until_a_valid_empty_page(self):
        """Only a well-formed empty page proves that a slice has no releases."""
        state = self.shopee_store._shopee_escrow_sync_state()
        before = datetime(2026, 10, 1)
        state.last_release_time = before
        for page in ({}, {'escrow_list': []}, {'escrow_list': [{}], 'more': False}):
            with self.subTest(page=page), \
                 patch.object(ShopeeAPIClient, '_shopee_request', return_value=page), \
                 self.assertLogs(LOGGER, level='WARNING') as logged:
                self.assertFalse(self.shopee_store._shopee_escrow_discovery())
            self.assertIn('ShopeeResponseFormatError', logged.output[0])
            self.assertEqual(state.last_release_time, before)
        with patch.object(ShopeeAPIClient, '_shopee_request', return_value={'escrow_list': [], 'more': False}):
            self.assertTrue(self.shopee_store._shopee_escrow_discovery())
        self.assertGreater(state.last_release_time, before)

    def test_discovery_queues_valid_neighbours_of_invalid_release_times_and_holds_cursor(self):
        """Malformed releases do not block their valid neighbours, but the slice is scanned again."""
        state = self.shopee_store._shopee_escrow_sync_state()
        before = datetime(2026, 10, 1)
        state.last_release_time = before
        items = [{'order_sn': 'NO-TIME'}] + [
            {'order_sn': 'BAD-TIME', 'escrow_release_time': value}
            for value in (None, False, 0, -1, 'bad', 'inf', [], 10 ** 100)] + [
            {'order_sn': 'GOOD-TIME', 'escrow_release_time': 1790916131}]
        with patch.object(ShopeeAPIClient, 'get_escrow_list', return_value=(items, False)), \
             self.assertLogs(LOGGER, level='WARNING') as logged:
            self.assertFalse(self.shopee_store._shopee_escrow_discovery())
        self.assertTrue(all('invalid release time' in record.getMessage() for record in logged.records))
        jobs = self.env['queue.job'].search([('method_name', '=', '_shopee_sync_escrow')])
        self.assertEqual(jobs.mapped('identity_key'), [f'shopee_escrow:{self.shopee_store.id}:GOOD-TIME'])
        self.assertEqual(state.last_release_time, before)

    def test_backlog_business_error_creates_one_accounting_activity(self):
        """A failed posting rolls back its writes and leaves one task for its accounting user."""
        escrow = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'ACTIVITY', 'state': 'ready'})

        def fail(record):
            record.review_reason = 'must roll back'
            raise UserError(self.env._('private details'))

        logger = 'odoo.addons.omni_shopee_payment.models.omni_shopee_escrow'
        with patch.object(type(escrow), '_try_post', autospec=True, side_effect=fail), \
             self.assertLogs(logger, level='WARNING') as logged:
            for _ in range(2):
                self.perform_job(escrow.with_user(self.accountant)._shopee_post_from_backlog)
        self.assertEqual(len(escrow.activity_ids), 1)
        self.assertEqual(escrow.activity_ids.user_id, self.accountant)
        self.assertFalse(escrow.review_reason)
        self.assertNotIn('private details', ' '.join(logged.output))
        self.assertNotIn('private details', escrow.activity_ids.note)

    def test_backlog_unexpected_error_moves_to_review_and_schedules_activity(self):
        """Unexpected non-transient errors must move the escrow to review and notify accounting."""
        logger = 'odoo.addons.omni_shopee_payment.models.omni_shopee_escrow'
        for error in (KeyError('secret_key'), ValueError('secret_value')):
            with self.subTest(error=type(error).__name__):
                escrow = self.env['omni.shopee.escrow'].create({
                    'store_id': self.shopee_store.id,
                    'order_sn': f'UNEXPECTED-{type(error).__name__}',
                    'state': 'ready',
                })
                with patch.object(type(escrow), '_try_post', autospec=True, side_effect=error), \
                     self.assertLogs(logger, level='WARNING') as logged:
                    self.perform_job(escrow.with_user(self.accountant)._shopee_post_from_backlog)
                self.assertEqual(escrow.state, 'to_review')
                self.assertIn(type(error).__name__, escrow.review_reason)
                self.assertEqual(len(escrow.activity_ids), 1)
                self.assertEqual(escrow.activity_ids.user_id, self.accountant)
                self.assertNotIn('secret_', escrow.review_reason)
                self.assertNotIn('secret_', escrow.activity_ids.note)
                self.assertNotIn('secret_', ' '.join(logged.output))

    def test_backlog_activity_goes_to_a_real_owner_not_the_cron_user(self):
        """README step 4 runs the backlog as a dedicated cron user: its tasks must reach real people."""
        cron_user = new_test_user(
            self.env, login='sp_task12_cron', groups='account.group_account_user',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        salesperson = new_test_user(
            self.env, login='sp_task12_sales', groups='sales_team.group_sale_salesman',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        store_salesperson = new_test_user(
            self.env, login='sp_task12_store_sales', groups='sales_team.group_sale_salesman',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        order = self.make_order(SN, 1)
        order.user_id = salesperson
        logger = 'odoo.addons.omni_shopee_payment.models.omni_shopee_escrow'
        cases = (
            ('alert user', self.accountant, store_salesperson, order, self.accountant),
            ('order salesperson', False, store_salesperson, order, salesperson),
            ('store salesperson', False, store_salesperson, False, store_salesperson),
        )
        for name, alert, store_user, sale, expected in cases:
            with self.subTest(owner=name):
                self.shopee_store.write({'alert_user_ids': [(6, 0, alert.ids if alert else [])],
                                         'user_id': store_user.id})
                escrow = self.env['omni.shopee.escrow'].create({
                    'store_id': self.shopee_store.id, 'order_sn': 'OWNER-' + name, 'state': 'ready',
                    'order_id': sale.id if sale else False})
                with patch.object(type(escrow), '_try_post', autospec=True,
                                  side_effect=UserError(self.env._('failed'))), \
                     self.assertLogs(logger, level='WARNING'):
                    self.perform_job(escrow.with_user(cron_user)._shopee_post_from_backlog)
                self.assertEqual(escrow.activity_ids.user_id, expected)
                self.assertNotEqual(escrow.activity_ids.user_id, cron_user)

    def test_archived_accounting_owners_and_service_user_fallback(self):
        """Archived owners fall through to the cron user, who receives the activity."""
        cron = new_test_user(
            self.env, login='sp_38_cron', groups='account.group_account_user',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        archived = new_test_user(
            self.env, login='sp_38_archived', groups='sales_team.group_sale_salesman',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        order = self.make_order('ARCHIVED-OWNER', 1)
        order.user_id = archived
        self.shopee_store.write({'alert_user_ids': archived.ids, 'user_id': archived.id})
        escrow = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'ARCHIVED-OWNER', 'order_id': order.id})
        archived.active = False
        self.assertEqual(escrow.with_user(cron)._accounting_alert_user(), cron)
        self.shopee_store.write({'alert_user_ids': False, 'user_id': False})
        order.user_id = False
        with patch.object(type(escrow), '_try_post', side_effect=UserError('failed')), \
             self.assertLogs('odoo.addons.omni_shopee_payment.models.omni_shopee_escrow', level='WARNING'):
            self.perform_job(escrow.with_user(cron)._shopee_post_from_backlog)
        self.assertEqual(escrow.activity_ids.user_id, cron)

    def test_retry_pending_has_no_ready_since(self):
        """Retry without a release must not start the invoice waiting timeout."""
        escrow = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'RETRY-PENDING', 'state': 'to_review',
            'ready_since': '2026-01-01'})
        escrow.with_user(self.accountant).action_retry()
        self.assertEqual(escrow.state, 'pending')
        self.assertFalse(escrow.ready_since)

    def test_reopen_pending_has_no_ready_since(self):
        """Reopening without a release clears a stale ready timestamp."""
        escrow = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'REOPEN-PENDING', 'state': 'skipped',
            'skip_reason': 'manual', 'ready_since': '2026-01-01'})
        escrow.with_user(self.manager).action_reopen()
        self.assertEqual(escrow.state, 'pending')
        self.assertFalse(escrow.ready_since)
