# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from unittest.mock import patch

from odoo.tests.common import TransactionCase

from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeeWalletApi(TransactionCase):

    def setUp(self):
        super().setUp()
        # Same settings shape as tests/test_shopee_escrow_api.py; _shopee_request is mocked.
        self.client = ShopeeAPIClient({'fields': {
            'partner_id': {'value': '123456'}, 'partner_key': {'value': 'k'},
            'api_endpoint': {'value': 'production_singapore'}, 'key': {'value': 't'},
            'refresh_token': {'value': 'r'}, 'access_token_expiration_date': {'value': ''},
            'shop_id': {'value': '998877'}, 'shop_name': {'value': 'S'}, 'adapter_version': {'value': '1'},
            'access_granted': {'value': 'True'}, 'process_order_delay': {'value': '0'},
            'export_template_delay': {'value': '0'}, 'receive_webhook_gap': {'value': '60'},
        }})

    @patch.object(ShopeeAPIClient, '_shopee_request')
    def test_page_and_ids_as_strings(self, mock_request):
        mock_request.return_value = {
            'transaction_list': [{'transaction_id': 239040185302651638, 'withdrawal_id': 239040185302520566,
                                  'root_withdrawal_id': 0, 'amount': -299962113}],
            'more': True,
        }
        items, more = self.client.get_wallet_transaction_list(100, 200, page_no=2)
        self.assertTrue(more)
        self.assertEqual(items[0]['transaction_id'], '239040185302651638')
        self.assertEqual(items[0]['withdrawal_id'], '239040185302520566')
        self.assertEqual(items[0]['root_withdrawal_id'], '0')
        self.assertEqual(items[0]['amount'], -299962113)
        mock_request.assert_called_once_with('get_wallet_transaction_list', method='GET', params={
            'create_time_from': 100, 'create_time_to': 200,
            'page_no': 2, 'page_size': const.WALLET_LIST_PAGE_SIZE,
        })

    @patch.object(ShopeeAPIClient, '_shopee_request')
    def test_first_page_is_one(self, mock_request):
        mock_request.return_value = {}
        self.assertEqual(self.client.get_wallet_transaction_list(1, 2), ([], False))
        self.assertEqual(mock_request.call_args.kwargs['params']['page_no'], 1)

    def test_operation_registered(self):
        self.assertEqual(const.API_OPERATIONS_MAPPING['get_wallet_transaction_list']['url_path'],
                         '/api/v2/payment/get_wallet_transaction_list')
        self.assertEqual(const.WALLET_LIST_MAX_WINDOW_DAYS, 14)
