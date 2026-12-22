# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from unittest.mock import MagicMock, patch

from odoo.exceptions import UserError
from odoo.tests.common import BaseCase

from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeResponseFormatError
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

    def test_fetch_order_escrow_returns_empty_and_alerts_on_bad_payload(self):
        mock_store = MagicMock()
        for ex in (
            ShopeeResponseFormatError('get_escrow_detail', 'order_sn'),
            UserError('Shopee API HTTP 403 (get_escrow_detail)'),
            ValueError('bad json'),
        ):
            with self.subTest(error=type(ex).__name__), \
                    patch.object(ShopeeAPIClient, 'get_escrow_detail_full', side_effect=ex), \
                    patch.object(self.client, 'store', new=mock_store):
                mock_store._omni_alert.reset_mock()
                self.assertEqual(self.client._fetch_order_escrow('SN1'), {})
                mock_store._omni_alert.assert_called_once()

    def test_fetch_order_escrow_still_reraises_transient_error(self):
        mock_store = MagicMock()
        err = ShopeeAPIError('get_escrow_detail', 'error_server', 'Server busy')
        with patch.object(ShopeeAPIClient, 'get_escrow_detail_full', side_effect=err), \
                patch.object(self.client, 'store', new=mock_store), \
                self.assertRaises(UserError):
            self.client._fetch_order_escrow('SN1')
        mock_store._omni_alert.assert_not_called()
