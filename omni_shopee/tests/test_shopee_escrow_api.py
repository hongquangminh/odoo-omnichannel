# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from unittest.mock import patch

from odoo.tests.common import TransactionCase

from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeeEscrowApi(TransactionCase):

    def setUp(self):
        super().setUp()
        # Same settings shape as tests/test_shopee_api_client.py; _shopee_request is mocked.
        self.client = ShopeeAPIClient({'fields': {
            'partner_id': {'value': '123456'}, 'partner_key': {'value': 'k'},
            'api_endpoint': {'value': 'production_singapore'}, 'key': {'value': 't'},
            'refresh_token': {'value': 'r'}, 'access_token_expiration_date': {'value': ''},
            'shop_id': {'value': '998877'}, 'shop_name': {'value': 'S'}, 'adapter_version': {'value': '1'},
            'access_granted': {'value': 'True'}, 'process_order_delay': {'value': '0'},
            'export_template_delay': {'value': '0'}, 'receive_webhook_gap': {'value': '60'},
        }})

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
        })

    @patch.object(ShopeeAPIClient, '_shopee_request')
    def test_get_escrow_list_empty(self, mock_request):
        mock_request.return_value = {}
        self.assertEqual(self.client.get_escrow_list(1, 2), ([], False))

    @patch.object(ShopeeAPIClient, '_shopee_request')
    def test_get_escrow_detail_full(self, mock_request):
        mock_request.return_value = {'order_sn': 'SN1', 'order_income': {'escrow_amount': 5},
                                     'return_order_sn_list': ['R1']}
        res = self.client.get_escrow_detail_full('SN1')
        self.assertEqual(res['return_order_sn_list'], ['R1'])
        mock_request.assert_called_once_with('get_escrow_detail', method='GET', params={'order_sn': 'SN1'})

    def test_operation_registered(self):
        self.assertEqual(const.API_OPERATIONS_MAPPING['get_escrow_list']['url_path'],
                         '/api/v2/payment/get_escrow_list')
