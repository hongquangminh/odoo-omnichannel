# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=missing-class-docstring,missing-function-docstring,no-name-in-module
"""Tests for Shopee OAuth controller."""

from datetime import timedelta
from unittest.mock import Mock, patch
import requests
from werkzeug.exceptions import BadRequest

from odoo import SUPERUSER_ID, fields
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import mute_logger

from ..controllers.oauth import ShopeeOAuth


class TestShopeeOAuthController(TransactionCase):

    def setUp(self):
        super().setUp()
        self.controller = ShopeeOAuth()
        self.integration = self.env['omni.store'].create({
            'name': 'Shopee Controller Test Store',
            'channel': 'shopee',
        })
        self.wizard = self.env['omni.shopee.auth.wizard'].create({
            'store_id': self.integration.id,
            'partner_id': '888999',
            'partner_key': 'key_secret_abc',
            'api_endpoint': 'production_singapore',
            'oauth_state': 'valid_test_state_123',
            'oauth_state_created_at': fields.Datetime.now(),
        })

    def test_missing_state_returns_bad_request(self):
        res = self.controller._process_callback(
            self.env, self.integration.id, code='code123', shop_id='9988', state=None
        )
        self.assertIsInstance(res, BadRequest)

    def test_invalid_integration_returns_bad_request(self):
        res = self.controller._process_callback(
            self.env, 99999999, code='code123', shop_id='9988', state='valid_test_state_123'
        )
        self.assertIsInstance(res, BadRequest)

    def test_state_mismatch_returns_bad_request(self):
        res = self.controller._process_callback(
            self.env, self.integration.id, code='code123', shop_id='9988', state='wrong_state'
        )
        self.assertIsInstance(res, BadRequest)

    def test_expired_state_returns_bad_request(self):
        self.wizard.oauth_state_created_at = fields.Datetime.now() - timedelta(minutes=15)
        res = self.controller._process_callback(
            self.env, self.integration.id, code='code123', shop_id='9988', state='valid_test_state_123'
        )
        self.assertIsInstance(res, BadRequest)

    def test_replay_state_rejected(self):
        # First call clears state
        with patch('requests.post'), patch('requests.get'):
            self.controller._process_callback(
                self.env, self.integration.id, code=None, shop_id='9988', state='valid_test_state_123'
            )
        # Second call with same state must be rejected
        res2 = self.controller._process_callback(
            self.env, self.integration.id, code='code123', shop_id='9988', state='valid_test_state_123'
        )
        self.assertIsInstance(res2, BadRequest)

    def test_missing_code_records_error_on_wizard(self):
        res = self.controller._process_callback(
            self.env, self.integration.id, code=None, shop_id='9988', state='valid_test_state_123'
        )
        self.assertEqual(res.id, self.wizard.id)
        self.assertFalse(res.access_granted)
        self.assertIn('Shopee did not return an authorization code', res.error_message)

    def test_successful_token_exchange(self):
        with patch('requests.post') as mock_post, patch('requests.get') as mock_get:
            token_resp = Mock()
            token_resp.status_code = 200
            token_resp.json.return_value = {
                'response': {
                    'access_token': 'auth_token_received_123',
                    'refresh_token': 'refresh_token_received_456',
                    'expire_in': 14400,
                }
            }
            mock_post.return_value = token_resp

            shop_resp = Mock()
            shop_resp.status_code = 200
            shop_resp.json.return_value = {
                'response': {
                    'shop_name': 'Successfully Authorized Shop',
                    'region': 'VN',
                    'status': 'NORMAL',
                }
            }
            mock_get.return_value = shop_resp

            res = self.controller._process_callback(
                self.env, self.integration.id, code='valid_code_abc', shop_id='554433', state='valid_test_state_123'
            )
            self.assertEqual(res.id, self.wizard.id)
            self.assertTrue(res.access_granted)
            self.assertEqual(res.key, 'auth_token_received_123')
            self.assertEqual(res.refresh_token, 'refresh_token_received_456')
            self.assertEqual(res.shop_id, '554433')
            self.assertEqual(res.shop_name, 'Successfully Authorized Shop')

    @mute_logger('odoo.addons.omni_shopee.controllers.oauth')
    def test_shop_info_connection_error_does_not_store_the_token(self):
        secret_url = 'https://partner.shopeemobile.com/api/v2/shop/get_shop_info?access_token=SECRET_TOKEN_12345'
        with patch('requests.post') as mock_post, patch('requests.get') as mock_get:
            mock_post.return_value.json.return_value = {
                'response': {'access_token': 'auth_token_received_123', 'refresh_token': 'r', 'expire_in': 14400},
            }
            mock_get.side_effect = requests.exceptions.ConnectionError('Failed to connect to ' + secret_url)
            res = self.controller._process_callback(
                self.env, self.integration.id, code='valid_code_abc', shop_id='554433', state='valid_test_state_123'
            )
        self.assertFalse(res.access_granted)
        self.assertIn('ConnectionError', res.error_message)
        self.assertNotIn('SECRET_TOKEN_12345', res.error_message)
        self.assertNotIn('SECRET_TOKEN_12345', res.error_traceback)

    @mute_logger('odoo.addons.omni_shopee.controllers.oauth')
    def test_token_exchange_error_does_not_leak_sensitive_url(self):
        secret_url = (
            'https://partner.shopeemobile.com/api/v2/public/auth/token/create'
            '?partner_id=123&sign=SECRET_SIGN_999'
        )
        with patch('requests.post') as mock_post:
            mock_resp = Mock(status_code=403, url=secret_url)
            mock_post.side_effect = requests.exceptions.HTTPError(
                f'403 Client Error for url: {secret_url}',
                response=mock_resp,
            )
            res = self.controller._process_callback(
                self.env, self.integration.id, code='valid_code_abc', shop_id='554433', state='valid_test_state_123'
            )
        self.assertFalse(res.access_granted)
        self.assertNotIn('SECRET_SIGN_999', res.error_message)
        self.assertNotIn('SECRET_SIGN_999', res.error_traceback)
        self.assertNotIn('sign=', res.error_traceback)

    @mute_logger('odoo.addons.omni_shopee.controllers.oauth')
    def test_shop_info_http_403_error_does_not_leak_access_token(self):
        fake_secret = 'SECRET_TOKEN_XYZ_403'
        secret_url = f'https://partner.shopeemobile.com/api/v2/shop/get_shop_info?access_token={fake_secret}'
        with patch('requests.post') as mock_post, patch('requests.get') as mock_get:
            mock_post.return_value.json.return_value = {
                'response': {'access_token': fake_secret, 'refresh_token': 'r', 'expire_in': 14400},
            }
            mock_resp = Mock(
                status_code=403,
                text='{"error": "error_auth", "message": "Invalid access_token."}',
                url=secret_url,
            )
            mock_get.side_effect = requests.exceptions.HTTPError(
                f'403 Client Error: Forbidden for url: {secret_url}',
                response=mock_resp,
            )
            res = self.controller._process_callback(
                self.env, self.integration.id, code='valid_code_abc', shop_id='554433', state='valid_test_state_123'
            )
        self.assertFalse(res.access_granted)
        self.assertNotIn(fake_secret, res.error_message)
        self.assertNotIn(fake_secret, res.error_traceback)

    def test_callback_as_superuser_alerts_the_user_who_started_the_connection(self):
        alert_user = new_test_user(self.env, login='shopee_oauth_alert', groups='base.group_user')
        self.env.cr.execute(
            "UPDATE omni_shopee_auth_wizard SET create_uid=%s WHERE id=%s",
            (alert_user.id, self.wizard.id),
        )
        self.wizard.invalidate_recordset()

        with patch('requests.post') as mock_post, patch('requests.get') as mock_get:
            token_resp = Mock()
            token_resp.status_code = 200
            token_resp.json.return_value = {
                'response': {
                    'access_token': 'auth_token_received_123',
                    'refresh_token': 'refresh_token_received_456',
                    'expire_in': 14400,
                }
            }
            mock_post.return_value = token_resp

            shop_resp = Mock()
            shop_resp.status_code = 200
            shop_resp.json.return_value = {
                'response': {
                    'shop_name': 'Successfully Authorized Shop',
                    'region': 'VN',
                    'status': 'NORMAL',
                    'expire_time': 1893456000,
                }
            }
            mock_get.return_value = shop_resp

            self.controller._process_callback(
                self.env(user=SUPERUSER_ID),
                self.integration.id,
                code='valid_code_abc',
                shop_id='554433',
                state='valid_test_state_123',
            )

        self.assertEqual(self.integration.shopee_alert_user_id, alert_user)

    def test_failed_token_exchange_logs_and_sets_error(self):
        with patch('requests.post', side_effect=Exception('Connection error')):
            with self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='ERROR') as cm:
                res = self.controller._process_callback(
                    self.env, self.integration.id, code='valid_code_abc', shop_id='554433', state='valid_test_state_123'
                )
            self.assertEqual(res.id, self.wizard.id)
            self.assertFalse(res.access_granted)
            self.assertIn('Connection error', res.error_message)
            self.assertTrue(any('Shopee OAuth token exchange failed for store' in log for log in cm.output))

    def test_controller_route_registered(self):
        self.assertTrue(hasattr(ShopeeOAuth, 'shopee_oauth_callback'))
        self.assertTrue(callable(ShopeeOAuth.shopee_oauth_callback))
