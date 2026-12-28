# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from unittest.mock import MagicMock, patch

import psycopg2
import requests

from odoo import api
from odoo.exceptions import UserError
from odoo.tests.common import BaseCase, TransactionCase

from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.exceptions import (
    ShopeeAPIError, ShopeeAuthError, ShopeeHTTPError, ShopeeResponseFormatError,
)
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeeEscrowApi(BaseCase):

    def setUp(self):
        super().setUp()
        # Same settings shape as tests/test_shopee_api_client.py; _shopee_request is mocked.
        self.client = ShopeeAPIClient({
            'partner_id': '123456', 'partner_key': 'k',
            'api_endpoint': 'production_singapore', 'key': 't',
            'refresh_token': 'r', 'access_token_expiration_date': '',
            'shop_id': '998877', 'shop_name': 'S', 'adapter_version': '1',
            'access_granted': 'True', 'process_order_delay': '0',
            'export_template_delay': '0', 'receive_webhook_gap': '60',
        })

    @patch.object(ShopeeAPIClient, '_shopee_request')
    def test_get_escrow_list(self, mock_request):
        mock_request.return_value = {
            'escrow_list': [{'order_sn': 'SN1', 'escrow_release_time': 1790916131, 'payout_amount': 1}],
            'more': True,
        }
        items, more = self.client.get_escrow_list(100, 200, page_no=2)
        self.assertEqual(items[0]['order_sn'], 'SN1')
        self.assertTrue(more)
        mock_request.assert_called_once_with('get_escrow_list', method='GET', params={
            'release_time_from': 100, 'release_time_to': 200,
            'page_no': 2, 'page_size': const.ESCROW_LIST_PAGE_SIZE,
        }, strict_envelope=True)

    @patch.object(ShopeeAPIClient, '_shopee_request')
    def test_get_escrow_list_empty(self, mock_request):
        mock_request.return_value = {'escrow_list': [], 'more': False}
        self.assertEqual(self.client.get_escrow_list(1, 2), ([], False))

    def test_get_escrow_list_rejects_malformed_pages(self):
        valid = {'order_sn': 'TEST-SN', 'escrow_release_time': 1790916131}
        for page, field in (
            ([], 'response'),
            ({}, 'more'),
            ({'escrow_list': []}, 'more'),
            ({'escrow_list': [], 'more': None}, 'more'),
            ({'escrow_list': [], 'more': 0}, 'more'),
            ({'escrow_list': [], 'more': 'false'}, 'more'),
            ({'more': False}, 'escrow_list'),
            ({'escrow_list': None, 'more': False}, 'escrow_list'),
            ({'escrow_list': {}, 'more': False}, 'escrow_list'),
            ({'escrow_list': [valid, None], 'more': False}, 'escrow_list'),
            ({'escrow_list': [valid, {'escrow_release_time': 1790916131}], 'more': False}, 'order_sn'),
            ({'escrow_list': [valid, {'order_sn': ''}], 'more': False}, 'order_sn'),
            ({'escrow_list': [valid, {'order_sn': 1}], 'more': False}, 'order_sn'),
        ):
            with self.subTest(page=page), \
                    patch.object(ShopeeAPIClient, '_shopee_request', return_value=page), \
                    self.assertRaises(ShopeeResponseFormatError) as caught:
                self.client.get_escrow_list(1, 2)
            self.assertEqual((caught.exception.operation, caught.exception.field), ('get_escrow_list', field))

    @patch.object(ShopeeAPIClient, '_shopee_request')
    def test_get_escrow_detail_full(self, mock_request):
        mock_request.return_value = {'order_sn': 'SN1', 'order_income': {'escrow_amount': 5},
                                     'return_order_sn_list': ['R1']}
        res = self.client.get_escrow_detail_full('SN1')
        self.assertEqual(res['return_order_sn_list'], ['R1'])
        mock_request.assert_called_once_with('get_escrow_detail', method='GET', params={'order_sn': 'SN1'},
                                             strict_envelope=True)

    def test_operation_registered(self):
        self.assertEqual(const.API_OPERATIONS_MAPPING['get_escrow_list']['url_path'],
                         '/api/v2/payment/get_escrow_list')

    def test_fetch_order_escrow_raises_and_alerts_on_bad_payload(self):
        """Only ``error_not_found`` means "escrow not generated yet"; every other failure must fail the job."""
        mock_store = MagicMock()
        response = MagicMock()
        response.status_code = 200
        response.headers = {'Content-Type': 'text/html'}
        response.json.side_effect = ValueError('bad json')
        failures = (
            ShopeeResponseFormatError('get_escrow_detail', 'order_sn'),
            ShopeeHTTPError('Shopee API HTTP 403 (get_escrow_detail)'),
            ShopeeAPIError('get_escrow_detail', 'error_param', 'Wrong parameters'),
        )
        for ex in failures:
            with self.subTest(error=type(ex).__name__), \
                    patch.object(ShopeeAPIClient, 'get_escrow_detail_full', side_effect=ex), \
                    patch.object(self.client, 'store', new=mock_store):
                mock_store._omni_alert.reset_mock()
                with self.assertRaises(type(ex)):
                    self.client._fetch_order_escrow('SN1')
                mock_store._omni_alert.assert_called_once()

        with patch.object(ShopeeAPIClient, 'check_and_refresh_token', return_value=True), \
                patch('odoo.addons.omni_shopee.api.transport.requests.get', return_value=response), \
                patch.object(self.client, 'store', new=mock_store):
            mock_store._omni_alert.reset_mock()
            with self.assertRaises(ShopeeResponseFormatError):
                self.client._fetch_order_escrow('SN1')
            mock_store._omni_alert.assert_called_once()

    @patch.object(ShopeeAPIClient, '_fetch_order_details')
    def test_attach_order_escrow_raises_without_zeroing_fields(self, mock_details):
        """A failing escrow fetch must not leave ``order_income``/``buyer_payment_info`` at zero."""
        mock_details.return_value = [{
            'order_sn': 'SN001',
            'order_status': 'READY_TO_SHIP',
            'update_time': 1726568000,
            'create_time': 1726567200,
        }]
        errors = (
            ShopeeAPIError('get_escrow_detail', 'error_param', 'Wrong parameters'),
            ShopeeResponseFormatError('get_escrow_detail', 'order_sn'),
            ShopeeHTTPError('Shopee API HTTP 403 (get_escrow_detail)'),
        )
        for ex in errors:
            with self.subTest(error=type(ex).__name__), \
                    patch.object(ShopeeAPIClient, 'get_escrow_detail_full', side_effect=ex):
                with self.assertRaises(type(ex)):
                    self.client.receive_order('SN001')

    @patch.object(ShopeeAPIClient, '_shopee_request')
    def test_error_not_found_allows_provisional_order_and_reimport(self, mock_request):
        """``error_not_found`` is the one API error that means "escrow not generated yet"."""
        order = {
            'order_sn': 'SN001', 'order_status': 'READY_TO_SHIP',
            'update_time': 1726568000, 'create_time': 1726567200,
        }
        # The first import proceeds with no escrow. After escrow is generated, a subsequent
        # import fetches the actual fee/subsidy details for the same order identifier.
        mock_request.side_effect = [
            ShopeeAPIError('get_escrow_detail', 'error_not_found', 'Escrow not ready'),
            {'order_sn': 'SN001', 'order_income': {'coins': 300.0},
             'buyer_payment_info': {'shopeevip_subtotal': 79000.0}},
        ]
        with patch.object(ShopeeAPIClient, '_fetch_order_details', side_effect=lambda *_a, **_kw: [dict(order)]):
            provisional = self.client.receive_order('SN001')
            enriched = self.client.receive_order('SN001')
        self.assertEqual(provisional['id'], enriched['id'])
        self.assertEqual(provisional['data']['order_income'], {})
        self.assertEqual(enriched['data']['order_income'], {'coins': 300.0})
        self.assertEqual(enriched['data']['buyer_payment_info'], {'shopeevip_subtotal': 79000.0})

    def test_fetch_order_escrow_still_reraises_transient_error(self):
        mock_store = MagicMock()
        busy = {'error': 'error_server', 'message': 'Server busy'}
        for status_code, body in ((503, None), (200, busy)):
            response = MagicMock()
            response.status_code = status_code
            response.headers = {'Content-Type': 'application/json'}
            response.json.return_value = body or {}
            if body is None:
                response.raise_for_status.side_effect = requests.HTTPError(response=response)
            with self.subTest(status_code=status_code), \
                    patch.object(ShopeeAPIClient, 'check_and_refresh_token', return_value=True), \
                    patch('odoo.addons.omni_shopee.api.transport.requests.get', return_value=response), \
                    patch.object(self.client, 'store', new=mock_store), \
                    self.assertRaises(UserError):
                mock_store._omni_alert.reset_mock()
                self.client._fetch_order_escrow('SN1')
            mock_store._omni_alert.assert_not_called()

    def test_fetch_order_escrow_reraises_auth_error(self):
        mock_store = MagicMock()
        auth_error = ShopeeAuthError('error_auth', 'Revoked')
        with patch.object(ShopeeAPIClient, 'check_and_refresh_token', side_effect=auth_error), \
                patch.object(self.client, 'store', new=mock_store), \
                self.assertRaises(ShopeeAuthError):
            self.client._fetch_order_escrow('SN1')
        mock_store._omni_alert.assert_not_called()


class TestShopeeEscrowAlertRollback(TransactionCase):

    def test_failed_escrow_fetch_alert_survives_rollback_and_store_row_lock(self):
        """Permanent escrow fetch alerts commit independently, survive rollback, and ignore store locks."""
        with self.registry.cursor() as setup_cr:
            setup_env = api.Environment(setup_cr, self.env.uid, dict(self.env.context))
            store = setup_env['omni.store'].create({
                'name': 'Shopee Escrow Rollback Alert Store',
                'channel': 'shopee',
                'shopee_shop_id': 'shop_escrow_rollback_357',
            })
            store_id = store.id
            setup_cr.commit()

        key = f'shopee-escrow-error-{store_id}'

        def _cleanup():
            with self.registry.cursor() as clean_cr:
                clean_env = api.Environment(clean_cr, self.env.uid, dict(self.env.context))
                clean_env['mail.activity'].search([
                    ('res_model', '=', 'omni.store'),
                    ('res_id', '=', store_id),
                    ('omni_alert_key', '=', key),
                ]).unlink()
                clean_env['omni.store'].browse(store_id).exists().unlink()
                clean_cr.commit()

        self.addCleanup(_cleanup)

        err = ShopeeAPIError('get_escrow_detail', 'error_param', 'Wrong parameters')
        with self.registry.cursor() as job_cr:
            job_env = api.Environment(job_cr, self.env.uid, dict(self.env.context))
            job_store = job_env['omni.store'].browse(store_id)
            # Hold a row lock on the store in the failing transaction to prove the alert does not deadlock.
            job_cr.execute('SELECT id FROM omni_store WHERE id = %s FOR UPDATE', [store_id])
            adapter = job_store.adapter
            with patch.object(ShopeeAPIClient, 'get_escrow_detail_full', side_effect=err), \
                    self.assertRaises(ShopeeAPIError):
                adapter._fetch_order_escrow('SN-ROLLBACK-357')
            job_cr.rollback()

        with self.registry.cursor() as verify_cr:
            verify_env = api.Environment(verify_cr, self.env.uid, dict(self.env.context))
            alerts = verify_env['mail.activity'].search([
                ('res_model', '=', 'omni.store'),
                ('res_id', '=', store_id),
                ('omni_alert_key', '=', key),
            ])
            self.assertEqual(len(alerts), 1)
            self.assertIn('SN-ROLLBACK-357', alerts.note)

    def test_failed_escrow_fetch_skips_caller_cursor_fallback_on_lock_timeout(self):
        """A lock timeout on the independent alert cursor logs and returns without blocking the caller."""
        with self.registry.cursor() as setup_cr:
            setup_env = api.Environment(setup_cr, self.env.uid, dict(self.env.context))
            store = setup_env['omni.store'].create({
                'name': 'Shopee Escrow Lock Timeout Store',
                'channel': 'shopee',
                'shopee_shop_id': 'shop_escrow_lock_timeout_357',
            })
            store_id = store.id
            setup_cr.commit()

        def _cleanup():
            with self.registry.cursor() as clean_cr:
                clean_env = api.Environment(clean_cr, self.env.uid, dict(self.env.context))
                clean_env['omni.store'].browse(store_id).exists().unlink()
                clean_cr.commit()

        self.addCleanup(_cleanup)

        err = ShopeeAPIError('get_escrow_detail', 'error_param', 'Wrong parameters')
        calls = []

        def _timeout_on_alert_cursor(record, **kwargs):
            calls.append((record.env.cr, kwargs))
            raise psycopg2.errors.QueryCanceled('canceling statement due to lock timeout')

        with self.registry.cursor() as job_cr:
            job_env = api.Environment(job_cr, self.env.uid, dict(self.env.context))
            job_store = job_env['omni.store'].browse(store_id)
            adapter = job_store.adapter
            with patch.object(ShopeeAPIClient, 'get_escrow_detail_full', side_effect=err), \
                    patch.object(type(job_store), '_omni_alert', autospec=True,
                                 side_effect=_timeout_on_alert_cursor), \
                    self.assertRaises(ShopeeAPIError):
                adapter._fetch_order_escrow('SN-LOCK-TIMEOUT-357')
            # Called once on the independent cursor; never retried on job_cr.
            self.assertEqual(len(calls), 1)
            self.assertIsNot(calls[0][0], job_cr)
