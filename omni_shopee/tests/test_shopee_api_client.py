# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import timedelta
import traceback
from unittest.mock import MagicMock, Mock, patch
import requests

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase

from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeeAPIClient(TransactionCase):

    def setUp(self):
        super().setUp()
        self.settings = {
            'fields': {
                'partner_id': {'value': '123456'},
                'partner_key': {'value': 'test_partner_key_secret'},
                'api_endpoint': {'value': 'production_singapore'},
                'key': {'value': 'test_access_token'},
                'refresh_token': {'value': 'test_refresh_token'},
                'access_token_expiration_date': {'value': ''},
                'shop_id': {'value': '998877'},
                'shop_name': {'value': 'Test Shopee Store'},
                'adapter_version': {'value': '1'},
                'access_granted': {'value': 'True'},
                'process_order_delay': {'value': '0'},
                'export_template_delay': {'value': '0'},
                'receive_webhook_gap': {'value': '60'},
            }
        }

    def test_client_instantiation(self):
        client = ShopeeAPIClient(self.settings)
        self.assertIsNotNone(client)

    def test_hmac_signing(self):
        client = ShopeeAPIClient(self.settings)

        # Public signing
        path = '/api/v2/shop/auth_partner'
        timestamp = 1600000000
        sign = client._generate_sign(path, timestamp)
        self.assertIsInstance(sign, str)
        self.assertEqual(len(sign), 64)

        # Shop signing
        shop_path = '/api/v2/shop/get_shop_info'
        shop_sign = client._generate_sign(
            shop_path,
            timestamp,
            access_token='my_token',
            shop_id='12345'
        )
        self.assertIsInstance(shop_sign, str)
        self.assertEqual(len(shop_sign), 64)
        self.assertNotEqual(sign, shop_sign)

    def test_urls_and_uoms(self):
        client = ShopeeAPIClient(self.settings)

        self.assertEqual(client.get_api_resources(), None)
        self.assertEqual(
            client.get_order_url('ORD123'),
            'https://banhang.shopee.vn/portal/sale/order/ORD123'
        )
        self.assertEqual(
            client.get_product_url('PROD456'),
            'https://banhang.shopee.vn/portal/product/PROD456'
        )

    def test_check_and_refresh_token_valid(self):
        future_date = fields.Datetime.to_string(fields.Datetime.now() + timedelta(hours=3))
        self.settings['fields']['access_token_expiration_date']['value'] = future_date

        client = ShopeeAPIClient(self.settings)
        with patch('requests.post') as mock_post:
            refreshed = client.check_and_refresh_token()
            self.assertFalse(refreshed)
            mock_post.assert_not_called()

    def test_check_and_refresh_token_expired(self):
        past_date = fields.Datetime.to_string(fields.Datetime.now() - timedelta(minutes=10))
        self.settings['fields']['access_token_expiration_date']['value'] = past_date

        client = ShopeeAPIClient(self.settings)
        mock_integration = MagicMock()
        mock_integration._shopee_token_session.return_value.__enter__.return_value = mock_integration
        mock_integration.get_settings_value.side_effect = client.get_settings_value
        client._integration_id = 1
        with patch.object(ShopeeAPIClient, 'integration', new=mock_integration):
            with patch('requests.post') as mock_post:
                mock_resp = Mock()
                mock_resp.status_code = 200
                mock_resp.json.return_value = {
                    'response': {
                        'access_token': 'new_access_token_123',
                        'refresh_token': 'new_refresh_token_456',
                        'expire_in': 14400,
                    }
                }
                mock_post.return_value = mock_resp

                refreshed = client.check_and_refresh_token()
                self.assertTrue(refreshed)
                mock_post.assert_called_once()
                mock_integration.set_settings_value.assert_any_call('key', 'new_access_token_123')
                mock_integration.set_settings_value.assert_any_call('refresh_token', 'new_refresh_token_456')
                # Verify in-memory settings cache synchronization
                self.assertEqual(client.get_settings_value('key'), 'new_access_token_123')
                self.assertEqual(client.get_settings_value('refresh_token'), 'new_refresh_token_456')
                # Verify shop_id is included when present
                self.assertEqual(mock_post.call_args.kwargs['json'].get('shop_id'), 998877)

    def test_token_refresh_connection_error_hides_the_signature(self):
        client = ShopeeAPIClient(self.settings)
        with patch('requests.post', side_effect=requests.exceptions.ConnectionError(
                'Failed to connect to https://partner.shopeemobile.com/x?sign=SECRET_SIGN_12345')):
            with self.assertRaises(UserError) as cm:
                client._request_token_refresh('test_refresh_token')
        self.assertIn('ConnectionError', str(cm.exception))
        self.assertNotIn('SECRET_SIGN_12345', str(cm.exception))

    def test_token_refresh_http_error_hides_the_signature(self):
        client = ShopeeAPIClient(self.settings)
        resp = Mock(status_code=403)
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            '403 Client Error for url: https://partner.shopeemobile.com/x?sign=SECRET_SIGN_12345', response=resp)
        with patch('requests.post', return_value=resp):
            with self.assertRaises(UserError) as cm:
                client._request_token_refresh('test_refresh_token')
        self.assertIn('403', str(cm.exception))
        self.assertNotIn('SECRET_SIGN_12345', str(cm.exception))

    def test_check_and_refresh_token_expired_without_shop_id(self):
        past_date = fields.Datetime.to_string(fields.Datetime.now() - timedelta(minutes=10))
        self.settings['fields']['access_token_expiration_date']['value'] = past_date
        self.settings['fields']['shop_id']['value'] = ''

        client = ShopeeAPIClient(self.settings)
        mock_integration = MagicMock()
        mock_integration._shopee_token_session.return_value.__enter__.return_value = mock_integration
        mock_integration.get_settings_value.side_effect = client.get_settings_value
        client._integration_id = 1
        with patch.object(ShopeeAPIClient, 'integration', new=mock_integration):
            with patch('requests.post') as mock_post:
                mock_resp = Mock()
                mock_resp.status_code = 200
                mock_resp.json.return_value = {
                    'response': {
                        'access_token': 'new_access_token_789',
                        'expire_in': 14400,
                    }
                }
                mock_post.return_value = mock_resp

                refreshed = client.check_and_refresh_token()
                self.assertTrue(refreshed)
                mock_post.assert_called_once()
                # Verify shop_id is omitted when empty/falsy
                self.assertNotIn('shop_id', mock_post.call_args.kwargs['json'])
                self.assertEqual(client.get_settings_value('key'), 'new_access_token_789')

    def test_order_sync_constants(self):
        self.assertEqual(const.ORDER_LIST_PAGE_SIZE, 100)
        self.assertEqual(const.ORDER_DETAIL_BATCH_SIZE, 50)
        self.assertEqual(const.ORDER_LIST_MAX_DAYS_RANGE, 15)
        self.assertIn(
            'actual_shipping_fee_confirmed', const.ORDER_OPTIONAL_FIELDS
        )
        self.assertIn('fulfillment_flag', const.ORDER_OPTIONAL_FIELDS)
        self.assertIn('READY_TO_SHIP', const.ORDER_STATUSES_TO_SYNC)
        self.assertNotIn('UNPAID', const.ORDER_STATUSES_TO_SYNC)
        self.assertTrue(len(const.SHOPEE_ORDER_STATUSES) >= 6)
        for st in const.SHOPEE_ORDER_STATUSES:
            self.assertIn('id', st)
            self.assertIn('name', st)
            self.assertEqual(st.get('external_reference'), False)

    def test_adapter_lang_property(self):
        client = ShopeeAPIClient(self.settings)
        self.assertEqual(client.lang, 'en_US')

    def test_http_403_error_does_not_leak_access_token_in_traceback(self):
        client = ShopeeAPIClient(self.settings)
        fake_secret = 'SECRET_TOKEN_XYZ_403'
        secret_url = f'https://partner.shopeemobile.com/api/v2/shop/get_shop_info?access_token={fake_secret}'
        mock_resp = Mock()
        mock_resp.status_code = 403
        mock_resp.text = '{"error": "error_auth", "message": "Invalid access_token."}'
        mock_resp.url = secret_url
        http_err = requests.exceptions.HTTPError(
            f'403 Client Error: Forbidden for url: {secret_url}',
            response=mock_resp,
        )
        with patch.object(client, 'check_and_refresh_token', return_value=True), \
                patch('requests.get', side_effect=http_err):
            with self.assertRaises(UserError) as cm:
                client._shopee_request('get_shop_info', 'GET')
        self.assertIsNone(cm.exception.__cause__)
        tb_str = ''.join(traceback.format_exception(type(cm.exception), cm.exception, cm.exception.__traceback__))
        self.assertNotIn(fake_secret, tb_str)
        self.assertNotIn(fake_secret, str(cm.exception))
