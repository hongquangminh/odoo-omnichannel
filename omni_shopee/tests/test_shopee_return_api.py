# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests.common import BaseCase, TransactionCase

from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeeReturnAPI(BaseCase):

    def setUp(self):
        super().setUp()
        future_exp = fields.Datetime.to_string(fields.Datetime.now() + timedelta(hours=3))
        self.settings = {
            'fields': {
                'partner_id': {'value': '123456'},
                'partner_key': {'value': 'test_partner_key_secret'},
                'api_endpoint': {'value': 'production_singapore'},
                'key': {'value': 'test_access_token'},
                'refresh_token': {'value': 'test_refresh_token'},
                'access_token_expiration_date': {'value': future_exp},
                'shop_id': {'value': '998877'},
                'shop_name': {'value': 'Test Shopee Store'},
            }
        }
        self.client = ShopeeAPIClient(self.settings)

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient._shopee_request')
    def test_get_return_list(self, mock_request):
        mock_request.return_value = {
            'return': [{'return_sn': 'RET123'}],
            'more': False,
        }

        returns, more = self.client.get_return_list(
            page_no=0, page_size=100, update_time_from=1000, update_time_to=2000
        )

        self.assertEqual(returns, [{'return_sn': 'RET123'}])
        self.assertFalse(more)
        mock_request.assert_called_once_with(
            'get_return_list',
            method='GET',
            params={
                'page_no': 0,
                'page_size': 100,
                'update_time_from': 1000,
                'update_time_to': 2000
            }
        )

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient._shopee_request')
    def test_get_return_detail(self, mock_request):
        mock_request.return_value = {
            'return_sn': 'RET123',
            'status': 'PROCESSING',
        }

        res = self.client.get_return_detail('RET123')

        self.assertEqual(res, {'return_sn': 'RET123', 'status': 'PROCESSING'})
        mock_request.assert_called_once_with(
            'get_return_detail',
            method='GET',
            params={'return_sn': 'RET123'}
        )

    def test_get_return_detail_empty(self):
        with self.assertRaises(UserError):
            self.client.get_return_detail('')

    @patch('odoo.addons.omni_shopee.shopee_api.requests.get')
    def test_return_endpoints_url_and_signature(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {'error': '', 'message': '', 'response': {'more': False}}
        mock_get.return_value.raise_for_status.return_value = None

        with patch.object(self.client, 'check_and_refresh_token'):
            self.client._shopee_request_once('get_return_list', method='GET')
            call_url = mock_get.call_args[0][0]
            call_params = mock_get.call_args[1]['params']
            self.assertTrue(call_url.endswith('/api/v2/returns/get_return_list'))
            self.assertNotIn('.comreturns', call_url)
            self.assertTrue(call_params.get('sign'))

            self.client._shopee_request_once('get_return_detail', method='GET', params={'return_sn': 'RET123'})
            call_url_detail = mock_get.call_args[0][0]
            self.assertTrue(call_url_detail.endswith('/api/v2/returns/get_return_detail'))
            self.assertNotIn('.comreturns', call_url_detail)


class TestShopeeReturnCancelMessages(TransactionCase):

    def test_shopee_cancel_messages_format(self):
        # T17: Verify that _shopee_cancel_messages returns a dictionary with the expected keys
        integration = self.env['omni.store'].create({
            'name': 'Test Shopee Cancel',
            'channel': 'shopee',
        })
        order = self.env['sale.order'].create({
            'partner_id': self.env.ref('base.partner_admin').id,
        })
        reference = 'TESTREF123'

        messages = integration._shopee_cancel_messages(order, reference)

        self.assertIn('blocked_body', messages)
        self.assertIn('blocked_note', messages)
        self.assertIn('blocked_summary', messages)
        self.assertIn('cancelled_body', messages)

        self.assertIn(reference, messages['blocked_summary'])
        self.assertIn(reference, messages['cancelled_body'])
