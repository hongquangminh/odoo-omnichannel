# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long

from unittest import TestCase
from unittest.mock import patch

from odoo import fields
from odoo.tools import mute_logger

# pylint: disable=import-error,no-name-in-module
from odoo.addons.queue_job.exception import RetryableJobError

from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeResponseFormatError
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient

from .common import ShopeePaymentCase


class TestEscrowSync(ShopeePaymentCase):

    def test_detail_without_release_stays_pending(self):
        order = self.make_order('26092879W52MN8', self.invoice_amount('26092879W52MN8'))
        escrow = self.sync('26092879W52MN8', released=False)
        self.assertEqual(escrow.state, 'pending')
        self.assertFalse(escrow.release_time)
        self.assertEqual(escrow.order_id, order)
        self.assertEqual(escrow.escrow_amount, 267123)

    def test_invalid_escrow_details_leave_pending_record_unchanged(self):
        sn = 'TEST-ORDER'
        good = {'order_sn': sn, 'order_income': {'escrow_amount': 12}}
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
        self.make_order('26092879W52MN8', 1)
        self.sync('26092879W52MN8', released=False)
        with patch.object(type(self.env['omni.shopee.escrow']), '_try_post', return_value=None):
            escrow = self.sync('26092879W52MN8')
        self.assertEqual(escrow.state, 'ready')
        first = escrow.ready_since
        with patch.object(type(self.env['omni.shopee.escrow']), '_try_post', return_value=None):
            self.sync('26092879W52MN8')
        self.assertEqual(escrow.ready_since, first)

    def test_to_review_is_refreshed_but_keeps_state(self):
        self.make_order('26092879W52MN8', 1)
        escrow = self.sync('26092879W52MN8', released=False)
        escrow.write({'state': 'to_review', 'review_reason': 'x'})
        detail = self.fixture('26092879W52MN8')
        detail['order_income']['escrow_amount'] = 1
        self.sync('26092879W52MN8', detail=detail)
        self.assertEqual(escrow.state, 'to_review')
        self.assertEqual(escrow.escrow_amount, 1)

    def test_manual_skip_untouched(self):
        self.make_order('26092879W52MN8', 1)
        escrow = self.sync('26092879W52MN8', released=False)
        escrow.write({'state': 'skipped', 'skip_reason': 'manual'})
        with patch.object(ShopeeAPIClient, 'get_escrow_detail_full') as api:
            self.shopee_store._shopee_sync_escrow('26092879W52MN8')
            api.assert_not_called()
        self.assertEqual((escrow.state, escrow.skip_reason), ('skipped', 'manual'))

    def test_sync_after_post_keeps_state(self):
        self.make_order('26092879W52MN8', 1)
        escrow = self.sync('26092879W52MN8', released=False)
        escrow._write_posted_settlement({})
        with patch.object(ShopeeAPIClient, 'get_escrow_detail_full') as api:
            self.shopee_store._shopee_sync_escrow('26092879W52MN8')
            api.assert_not_called()
        self.assertEqual(escrow.state, 'posted')

    def test_no_order_then_order_appears(self):
        with patch.object(type(self.env['omni.shopee.escrow']), '_try_post', autospec=True,
                          side_effect=lambda rec: rec.write({'state': 'skipped', 'skip_reason': 'no_order'})):
            escrow = self.sync('2609263QV1C078')
        self.assertEqual(escrow.skip_reason, 'no_order')
        order = self.make_order('2609263QV1C078', 1)
        with patch.object(type(self.env['omni.shopee.escrow']), '_try_post', return_value=None):
            self.sync('2609263QV1C078')
        self.assertEqual(escrow.state, 'ready')
        self.assertEqual(escrow.order_id, order)

    def test_currency_from_shopee_not_from_order(self):
        usd_pl = self.env['product.pricelist'].create({
            'name': 'USD Pricelist',
            'currency_id': self.env.ref('base.USD').id,
        })
        order = self.make_order('26092879W52MN8', 1, pricelist=usd_pl)
        escrow = self.sync('26092879W52MN8', released=False, shopee_currency='VND')
        self.assertEqual(escrow.currency_id.name, 'VND')
        self.assertNotEqual(escrow.currency_id, order.currency_id)

    def test_currency_set_when_order_appears_later(self):
        escrow = self.sync('2609263QV1C078', released=False, shopee_currency='VND')
        self.assertFalse(escrow.order_id)
        self.assertEqual(escrow.currency_id.name, 'VND')
        self.make_order('2609263QV1C078', 1)
        self.sync('2609263QV1C078', released=False, shopee_currency='USD')  # not re-fetched once known
        self.assertEqual(escrow.currency_id.name, 'VND')

    def test_unknown_currency_left_empty(self):
        escrow = self.sync('2609263QV1C078', released=False, shopee_currency='XXX')
        self.assertFalse(escrow.currency_id)

    @mute_logger('odoo.sql_db')
    def test_concurrent_create_is_transient(self):
        self.sync('2609263QV1C078', released=False)
        Escrow = type(self.env['omni.shopee.escrow'])
        real_search = Escrow.search

        def blind_search(records, domain, *args, **kwargs):  # simulates the other transaction's row being invisible
            if domain and ('order_sn', '=', '2609263QV1C078') in domain:
                return records.browse()
            return real_search(records, domain, *args, **kwargs)

        with patch.object(Escrow, 'search', autospec=True, side_effect=blind_search), \
             patch.object(ShopeeAPIClient, 'get_escrow_detail_full', return_value=self.fixture('2609263QV1C078')), \
             patch.object(ShopeeAPIClient, 'get_order_detail', return_value={'currency': 'USD'}), \
             self.assertRaises(RetryableJobError):
            self.perform_job(self.shopee_store._shopee_sync_escrow, '2609263QV1C078')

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
