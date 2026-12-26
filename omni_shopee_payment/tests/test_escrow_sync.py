# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long

from unittest import TestCase
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tools import mute_logger

# pylint: disable=import-error,no-name-in-module
from odoo.addons.queue_job.exception import RetryableJobError

from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeResponseFormatError
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient
from odoo.addons.omni_shopee.tests.ship_cutoff_common import B5_CUTOFF_UTC, B5_LOCAL_DAY, B5_PREVIOUS_DAY

from .common import ShopeePaymentCase


class TestEscrowSync(ShopeePaymentCase):

    def test_detail_without_release_stays_pending(self):
        order = self.make_order('SYN-ORDER-16', self.invoice_amount('SYN-ORDER-16'))
        escrow = self.sync('SYN-ORDER-16', released=False)
        self.assertEqual(escrow.state, 'pending')
        self.assertFalse(escrow.release_time)
        self.assertEqual(escrow.order_id, order)
        self.assertEqual(escrow.escrow_amount, 278080)

    def test_invalid_escrow_details_leave_pending_record_unchanged(self):
        sn = 'TEST-ORDER'
        good = {'order_sn': sn, 'order_income': {'escrow_amount': 12, 'escrow_amount_after_adjustment': 12}}
        escrow = self.sync(sn, detail=good, released=False)
        bad_details = [
            dict(good, order_sn='OTHER-ORDER'),
            dict(good, order_income=[]),
            dict(good, order_income={}),
            dict(good, order_income={'unexpected': 1}),
            dict(good, order_income={'escrow_amount': 'broken'}),
            dict(good, order_income={'escrow_amount': float('inf')}),
            dict(good, order_income={'escrow_amount': 10**20}),
            dict(good, order_income={'cost_of_goods_sold': -1}),
        ]
        for detail in bad_details:
            with self.subTest(detail=detail), self.assertRaises(ShopeeResponseFormatError):
                self.sync(sn, detail=detail)
        self.assertEqual(escrow.raw_data, good)
        self.assertEqual(escrow.state, 'pending')
        self.assertFalse(escrow.release_time)
        new_sn = 'NEW-ESCROW'
        # Catch the job error without using the Odoo test helper's own rollback.
        with TestCase.assertRaises(self, ShopeeResponseFormatError):
            self.sync(new_sn, detail=dict(good, order_sn=new_sn, order_income={'escrow_amount': 'broken'}))
        self.assertFalse(self.escrow(new_sn))

    def test_release_moves_pending_to_ready_once(self):
        self.make_order('SYN-ORDER-16', 1)
        self.sync('SYN-ORDER-16', released=False)
        with patch.object(type(self.env['omni.shopee.escrow']), '_try_post', return_value=None):
            escrow = self.sync('SYN-ORDER-16')
        self.assertEqual(escrow.state, 'ready')
        first = escrow.ready_since
        with patch.object(type(self.env['omni.shopee.escrow']), '_try_post', return_value=None):
            self.sync('SYN-ORDER-16')
        self.assertEqual(escrow.ready_since, first)

    def test_to_review_is_refreshed_but_keeps_state(self):
        self.make_order('SYN-ORDER-16', 1)
        escrow = self.sync('SYN-ORDER-16', released=False)
        escrow.write({'state': 'to_review', 'review_reason': 'x'})
        detail = self.fixture('SYN-ORDER-16')
        detail['order_income']['escrow_amount'] = 1
        self.sync('SYN-ORDER-16', detail=detail)
        self.assertEqual(escrow.state, 'to_review')
        self.assertEqual(escrow.escrow_amount, 1)

    def test_manual_skip_untouched(self):
        self.make_order('SYN-ORDER-16', 1)
        escrow = self.sync('SYN-ORDER-16', released=False)
        escrow.write({'state': 'skipped', 'skip_reason': 'manual'})
        with patch.object(ShopeeAPIClient, 'get_escrow_detail_full') as api:
            self.shopee_store._shopee_sync_escrow('SYN-ORDER-16')
            api.assert_not_called()
        self.assertEqual((escrow.state, escrow.skip_reason), ('skipped', 'manual'))

    def test_sync_after_post_keeps_state(self):
        self.make_order('SYN-ORDER-16', 1)
        escrow = self.sync('SYN-ORDER-16', released=False)
        escrow._write_posted_settlement({})
        with patch.object(ShopeeAPIClient, 'get_escrow_detail_full') as api:
            self.shopee_store._shopee_sync_escrow('SYN-ORDER-16')
            api.assert_not_called()
        self.assertEqual(escrow.state, 'posted')

    def test_no_order_then_order_appears(self):
        with patch.object(type(self.env['omni.shopee.escrow']), '_try_post', autospec=True,
                          side_effect=lambda rec: rec.write({'state': 'skipped', 'skip_reason': 'no_order'})):
            escrow = self.sync('SYN-ORDER-11')
        self.assertEqual(escrow.skip_reason, 'no_order')
        order = self.make_order('SYN-ORDER-11', 1)
        with patch.object(type(self.env['omni.shopee.escrow']), '_try_post', return_value=None):
            self.sync('SYN-ORDER-11')
        self.assertEqual(escrow.state, 'ready')
        self.assertEqual(escrow.order_id, order)

    def test_currency_from_shopee_not_from_order(self):
        usd_pl = self.env['product.pricelist'].create({
            'name': 'USD Pricelist',
            'currency_id': self.env.ref('base.USD').id,
        })
        order = self.make_order('SYN-ORDER-16', 1, pricelist=usd_pl)
        escrow = self.sync('SYN-ORDER-16', released=False, shopee_currency='VND')
        self.assertEqual(escrow.currency_id.name, 'VND')
        self.assertNotEqual(escrow.currency_id, order.currency_id)

    def test_currency_set_when_order_appears_later(self):
        escrow = self.sync('SYN-ORDER-11', released=False, shopee_currency='VND')
        self.assertFalse(escrow.order_id)
        self.assertEqual(escrow.currency_id.name, 'VND')
        self.make_order('SYN-ORDER-11', 1)
        self.sync('SYN-ORDER-11', released=False, shopee_currency='USD')  # not re-fetched once known
        self.assertEqual(escrow.currency_id.name, 'VND')

    def test_unknown_currency_left_empty(self):
        escrow = self.sync('SYN-ORDER-11', released=False, shopee_currency='XXX')
        self.assertFalse(escrow.currency_id)

    @mute_logger('odoo.sql_db')
    def test_concurrent_create_is_transient(self):
        self.sync('SYN-ORDER-11', released=False)
        Escrow = type(self.env['omni.shopee.escrow'])
        real_search = Escrow.search

        def blind_search(records, domain, *args, **kwargs):  # simulates the other transaction's row being invisible
            if domain and ('order_sn', '=', 'SYN-ORDER-11') in domain:
                return records.browse()
            return real_search(records, domain, *args, **kwargs)

        with patch.object(Escrow, 'search', autospec=True, side_effect=blind_search), \
             patch.object(ShopeeAPIClient, 'get_escrow_detail_full', return_value=self.fixture('SYN-ORDER-11')), \
             patch.object(ShopeeAPIClient, 'get_order_detail', return_value={'currency': 'USD'}), \
             self.assertRaises(RetryableJobError):
            self.perform_job(self.shopee_store._shopee_sync_escrow, 'SYN-ORDER-11')

    def test_business_error_logged_transient_raised(self):
        err = ShopeeAPIError('get_escrow_detail', 'error_not_found', 'no escrow')
        with patch.object(ShopeeAPIClient, 'get_escrow_detail_full', side_effect=err):
            self.assertIsNone(self.shopee_store._shopee_sync_escrow('NOPE'))
            with self.assertRaises(ShopeeResponseFormatError):
                self.shopee_store._shopee_sync_escrow('NOPE', release_time=fields.Datetime.now())
        self.assertFalse(self.escrow('NOPE'))
        transient = ShopeeAPIError('get_escrow_detail', 'error_server', 'boom')  # in TRANSIENT_ERROR_CODES
        with patch.object(ShopeeAPIClient, 'get_escrow_detail_full', side_effect=transient), \
             self.assertRaises(Exception):
            self.shopee_store._shopee_sync_escrow('NOPE2')


class TestEscrowCutover(ShopeePaymentCase):
    """Reuse the payment fixtures so a rejected release cannot create accounting records."""

    def setUp(self):
        super().setUp()
        self.shopee_store.write({
            'orders_cut_off_datetime': B5_CUTOFF_UTC,
            'shopee_escrow_start_date': B5_LOCAL_DAY,
        })

    def test_discovery_batches_details_and_queues_only_in_scope(self):
        """Classify a three-order batch before requesting any escrow details."""
        before, boundary, after = 'B5-OLD-RELEASE', 'B5-AT-RELEASE', 'B5-NEW-RELEASE'
        details = [{'order_sn': sn, 'create_time': ts}
                   for sn, ts in zip((before, boundary, after), (1798736399, 1798736400, 1798736401))]
        items = [{'order_sn': detail['order_sn'], 'escrow_release_time': 1798736410} for detail in details]
        with patch.object(ShopeeAPIClient, '_fetch_order_details', return_value=details) as detail_api, \
             patch.object(ShopeeAPIClient, 'get_escrow_detail_full') as escrow_api:
            self.assertTrue(self.shopee_store._shopee_enqueue_escrows(items))
            self.assertFalse(self.shopee_store._shopee_sync_escrow(before))
            detail_api.assert_called_once_with(sorted((before, boundary, after)))
            escrow_api.assert_not_called()
        jobs = self.env['queue.job'].search([('method_name', '=', '_shopee_sync_escrow')])
        self.assertCountEqual(jobs.mapped('identity_key'),
                              [f'shopee_escrow:{self.shopee_store.id}:{sn}' for sn in (boundary, after)])
        self.assertFalse(self.escrow(before))
        self.assertEqual(self._skipped(before).reason, 'before_cutover')

    def _skipped(self, sn):
        return self.env['omni.shopee.order.skipped'].search([
            ('store_id', '=', self.shopee_store.id), ('order_sn', '=', sn)])

    def test_queued_legacy_release_without_prior_skip_creates_no_documents(self):
        """Protect the sync job even when the legacy audit row is absent."""
        sn = 'B5-OLD-QUEUED'
        store = self.shopee_store
        domain = [('company_id', '=', store.company_id.id)]
        moves = self.env['account.move'].search_count(domain)
        payments = self.env['account.payment'].search_count(domain)
        with patch.object(ShopeeAPIClient, '_fetch_order_details',
                          return_value=[{'order_sn': sn, 'create_time': 1798736399}]), \
             patch.object(ShopeeAPIClient, 'get_escrow_detail_full') as escrow_api:
            self.assertFalse(store._shopee_sync_escrow(sn))
            escrow_api.assert_not_called()
        self.assertEqual(self._skipped(sn).reason, 'before_cutover')
        self.assertFalse(self.escrow(sn))
        self.assertEqual(self.env['account.move'].search_count(domain), moves)
        self.assertEqual(self.env['account.payment'].search_count(domain), payments)

    def test_unknown_release_does_not_queue_and_existing_job_retries(self):
        """Retain the release for retry when its order details are missing."""
        store = self.shopee_store
        sn = 'B5-UNKNOWN-RELEASE'
        with patch.object(ShopeeAPIClient, '_fetch_order_details', return_value=[]), \
             patch.object(ShopeeAPIClient, 'get_escrow_detail_full') as escrow_api:
            self.assertFalse(store._shopee_enqueue_escrows([{'order_sn': sn, 'escrow_release_time': 1798736410}]))
            self.assertEqual(self._skipped(sn).reason, 'unknown_create_time')
            with self.assertRaises(RetryableJobError):
                store.with_context(job_uuid='b5-retry')._shopee_sync_escrow(sn)
            escrow_api.assert_not_called()
        self.assertFalse(self.escrow(sn))
        self.assertFalse(self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_escrow:{store.id}:{sn}'),
        ]))

    def test_transient_detail_failure_is_a_retryable_job(self):
        """A temporary Shopee error never turns into a no-order settlement."""
        sn = 'B5-DETAIL-RETRY'
        with patch.object(ShopeeAPIClient, '_fetch_order_details',
                          side_effect=ShopeeAPIError('get_order_detail', 'error_server', 'Synthetic error')), \
             self.assertRaises(RetryableJobError):
            self.shopee_store.with_context(job_uuid='b5-retry')._shopee_sync_escrow(sn)
        self.assertFalse(self.escrow(sn))

    def test_boundary_release_is_reopened_when_order_arrives(self):
        """Retain the existing accounting pipeline for in-scope releases that arrive first."""
        sn = 'B5-ESCROW-AT'
        detail = {'order_sn': sn, 'order_income': {'escrow_amount': 11, 'escrow_amount_after_adjustment': 11}}
        with patch.object(ShopeeAPIClient, '_fetch_order_details',
                          return_value=[{'order_sn': sn, 'create_time': 1798736400}]):
            escrow = self.sync(sn, detail=detail)
        self.assertEqual((escrow.state, escrow.skip_reason), ('skipped', 'no_order'))
        order = self.make_order(sn, 11)
        with patch.object(ShopeeAPIClient, '_fetch_order_details') as order_api:
            self.sync(sn, detail=detail)
            order_api.assert_not_called()
        self.assertEqual((escrow.state, escrow.order_id), ('ready', order))

    def test_escrow_start_date_uses_local_day(self):
        """Validate the escrow start in the shop timezone."""
        with self.assertRaises(ValidationError):
            self.shopee_store.shopee_escrow_start_date = B5_PREVIOUS_DAY
