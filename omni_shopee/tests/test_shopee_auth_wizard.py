# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=missing-class-docstring,missing-function-docstring
"""Tests for Shopee authentication wizard."""

import traceback
from unittest.mock import Mock, patch

import requests
from odoo.exceptions import AccessError, UserError
from odoo.service.model import call_kw
from odoo.tests.common import TransactionCase, new_test_user


class TestIntegrationAuthShopee(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Shopee Store Wizard Test',
            'channel': 'shopee',
        })
        self.wizard = self.env['omni.shopee.auth.wizard'].create({
            'store_id': self.integration.id,
            'partner_id': '112233',
            'partner_key': 'key_445566',
            'api_endpoint': 'production_singapore',
        })

    def test_start_oauth_success(self):
        action = self.wizard.start_oauth()
        self.assertEqual(action['type'], 'ir.actions.act_url')
        self.assertTrue(self.wizard.oauth_state)
        self.assertTrue(self.wizard.oauth_state_created_at)
        self.assertIn('auth_partner', action['url'])
        self.assertIn('partner_id=112233', action['url'])

    def test_start_oauth_missing_credentials(self):
        self.wizard.partner_id = False
        with self.assertRaises(UserError):
            self.wizard.start_oauth()

    def test_build_and_test_client_success(self):
        self.wizard.key = 'mock_valid_token'
        self.wizard.shop_id = '99999'

        with patch('requests.get') as mock_get:
            mock_resp = Mock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                'response': {
                    'shop_name': 'My Official Shopee Store',
                    'region': 'VN',
                    'status': 'NORMAL',
                }
            }
            mock_get.return_value = mock_resp

            res = self.wizard._build_and_test_client_from_wizard()
            self.assertTrue(res)
            self.assertEqual(self.wizard.shop_name, 'My Official Shopee Store')

    def test_build_and_test_client_connection_error_hides_the_token(self):
        self.wizard.key = 'mock_valid_token'
        self.wizard.shop_id = '99999'
        with patch('requests.get', side_effect=requests.exceptions.ConnectionError(
                'Failed to connect to https://partner.shopeemobile.com/x?access_token=SECRET_TOKEN_12345')):
            with self.assertRaises(UserError) as cm:
                self.wizard._build_and_test_client_from_wizard()
        formatted = ''.join(traceback.format_exception(cm.exception))
        self.assertNotIn('SECRET_TOKEN_12345', str(cm.exception))
        self.assertNotIn('SECRET_TOKEN_12345', formatted)

    def test_build_and_test_client_success_root_payload(self):
        self.wizard.key = 'mock_valid_token'
        self.wizard.shop_id = '99999'

        with patch('requests.get') as mock_get:
            mock_resp = Mock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                'shop_name': 'Root Level Shopee Store',
                'region': 'VN',
                'status': 'NORMAL',
                'error': '',
                'message': '',
            }
            mock_get.return_value = mock_resp

            res = self.wizard._build_and_test_client_from_wizard()
            self.assertTrue(res)
            self.assertEqual(self.wizard.shop_name, 'Root Level Shopee Store')

    def test_build_and_test_client_empty_or_error(self):
        self.wizard.key = 'mock_valid_token'
        self.wizard.shop_id = '99999'

        with patch('requests.get') as mock_get:
            mock_resp = Mock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {'error': 'error_auth', 'message': 'Invalid token'}
            mock_get.return_value = mock_resp

            with self.assertRaises(UserError):
                self.wizard._build_and_test_client_from_wizard()

    def test_build_and_test_client_missing_shop_id(self):
        self.wizard.key = 'mock_valid_token'
        self.wizard.shop_id = False
        with self.assertRaises(UserError) as cm:
            self.wizard._build_and_test_client_from_wizard()
        self.assertIn('Shopee Shop ID is missing', str(cm.exception))

    def test_redirect_uri_sanitizes_trailing_slash(self):
        self.env['ir.config_parameter'].sudo().set_str('web.base.url', 'http://localhost:8069/')
        self.wizard._compute_oauth_fields()
        self.assertFalse(self.wizard.redirect_uri.startswith('http://localhost:8069//'))
        self.assertTrue(self.wizard.redirect_uri.startswith('http://localhost:8069/omni/shopee/oauth/callback'))

    def test_save_and_reset_credentials(self):
        self.wizard.key = 'token_abc'
        self.wizard.refresh_token = 'refresh_xyz'
        self.wizard.shop_id = '12345'
        self.wizard.shop_name = 'Saved Shop'
        self.wizard.access_granted = True

        res = self.wizard.save_credentials()
        self.assertEqual(res.get('type'), 'ir.actions.act_window')
        self.assertEqual(res.get('res_model'), 'omni.store')
        self.assertEqual(res.get('res_id'), self.integration.id)
        self.assertEqual(res.get('target'), 'current')

        self.assertEqual(self.integration.shopee_partner_id, '112233')
        self.assertEqual(self.integration.shopee_shop_id, '12345')
        self.assertEqual(self.integration.shopee_shop_name, 'Saved Shop')

        with self.enter_registry_test_mode():
            self.wizard.reset_credentials()
        self.assertFalse(self.wizard.key)
        self.assertFalse(self.wizard.shop_id)
        self.assertFalse(self.wizard.access_granted)

    def test_reset_credentials_clears_stored_partner_key(self):
        self.wizard.key = 'token_abc'
        self.wizard.refresh_token = 'refresh_xyz'
        self.wizard.access_granted = True
        self.wizard.save_credentials()
        self.assertEqual(self.integration.shopee_partner_key, 'key_445566')

        with self.enter_registry_test_mode():
            self.wizard.reset_credentials()
        self.assertFalse(self.integration.shopee_partner_key)

    def test_close_form_redirects_to_integration_form(self):
        res = self.wizard.close_form()
        self.assertEqual(res.get('type'), 'ir.actions.act_window')
        self.assertEqual(res.get('res_model'), 'omni.store')
        self.assertEqual(res.get('res_id'), self.integration.id)
        self.assertEqual(res.get('view_mode'), 'form')
        self.assertEqual(res.get('target'), 'current')

    def test_default_get_respects_store_endpoint_china_and_sandbox(self):
        store_china = self.env['omni.store'].create({
            'name': 'Shopee China Store',
            'channel': 'shopee',
            'shopee_endpoint': 'production_china',
            'shopee_partner_id': '8877',
        })
        defaults_china = self.env['omni.shopee.auth.wizard'].with_context(
            default_store_id=store_china.id
        ).default_get(['api_endpoint', 'partner_id', 'store_id'])
        self.assertEqual(defaults_china.get('api_endpoint'), 'production_china')
        wiz_china = self.env['omni.shopee.auth.wizard'].create(defaults_china)
        wiz_china.save_credentials()
        self.assertEqual(store_china.shopee_endpoint, 'production_china')

        store_test = self.env['omni.store'].create({
            'name': 'Shopee Sandbox Store',
            'channel': 'shopee',
            'shopee_endpoint': 'test',
            'shopee_partner_id': '8878',
        })
        defaults_test = self.env['omni.shopee.auth.wizard'].with_context(
            default_store_id=store_test.id
        ).default_get(['api_endpoint', 'partner_id', 'store_id'])
        self.assertEqual(defaults_test.get('api_endpoint'), 'test')
        wiz_test = self.env['omni.shopee.auth.wizard'].create(defaults_test)
        wiz_test.save_credentials()
        self.assertEqual(store_test.shopee_endpoint, 'test')

    def test_ordinary_user_denied_wizard_crud_and_rpc(self):
        norm_user = new_test_user(
            self.env, login='shopee_norm_wizard_user', groups='omni_core.group_omni_user'
        )
        # 1. Normal user cannot create wizard
        with self.assertRaises(AccessError):
            self.env['omni.shopee.auth.wizard'].with_user(norm_user).create({
                'store_id': self.integration.id,
            })

        # 2. Normal user cannot read wizard secret fields
        with self.assertRaises(AccessError):
            call_kw(
                self.env['omni.shopee.auth.wizard'].with_user(norm_user),
                'read',
                [[self.wizard.id], ['partner_key', 'key', 'refresh_token']],
                {},
            )

        # 3. Normal user cannot call save_credentials over RPC
        with self.assertRaises(AccessError):
            call_kw(
                self.env['omni.shopee.auth.wizard'].with_user(norm_user),
                'save_credentials',
                [[self.wizard.id]],
                {},
            )

        # 4. Normal user cannot call reset_credentials over RPC
        with self.assertRaises(AccessError):
            call_kw(
                self.env['omni.shopee.auth.wizard'].with_user(norm_user),
                'reset_credentials',
                [[self.wizard.id]],
                {},
            )

        # 5. Normal user cannot call action_shopee_authorize on store
        with self.assertRaises(AccessError):
            self.integration.with_user(norm_user).action_shopee_authorize()

    def test_smoke_test_error_does_not_leak_upstream_message(self):
        self.wizard.key = 'mock_valid_token'
        self.wizard.shop_id = '99999'
        fake_secret = 'SECRET_TOKEN_LEAK_IN_MESSAGE_456'
        with patch('requests.get') as mock_get:
            mock_resp = Mock(status_code=200)
            mock_resp.json.return_value = {
                'error': 'error_auth',
                'message': f'Upstream error containing {fake_secret}',
                'request_id': 'req_clean_123',
            }
            mock_get.return_value = mock_resp
            with self.assertRaises(UserError) as cm:
                self.wizard._build_and_test_client_from_wizard()

        self.assertIn('error_auth', str(cm.exception))
        self.assertIn('req_clean_123', str(cm.exception))
        self.assertNotIn(fake_secret, str(cm.exception))
