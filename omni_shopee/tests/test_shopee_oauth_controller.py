# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=missing-class-docstring,missing-function-docstring,no-name-in-module
# pylint: disable=too-many-locals,broad-exception-caught
"""Tests for Shopee OAuth controller."""

from datetime import timedelta
import hmac
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
import requests
from werkzeug.exceptions import BadRequest

from odoo import SUPERUSER_ID, fields
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import mute_logger

from ..controllers.oauth import ShopeeOAuth
from ..shopee_api import ShopeeAPIClient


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
        with self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='WARNING'):
            res = self.controller._process_callback(
                self.env, self.integration.id, code='code123', shop_id='9988', state=None
            )
        self.assertIsInstance(res, BadRequest)

    def test_invalid_integration_returns_bad_request(self):
        with self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='WARNING'):
            res = self.controller._process_callback(
                self.env, 99999999, code='code123', shop_id='9988', state='valid_test_state_123'
            )
        self.assertIsInstance(res, BadRequest)

    def test_state_mismatch_returns_bad_request(self):
        with self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='WARNING'):
            res = self.controller._process_callback(
                self.env, self.integration.id, code='code123', shop_id='9988', state='wrong_state'
            )
        self.assertIsInstance(res, BadRequest)

    def test_expired_state_returns_bad_request(self):
        self.wizard.oauth_state_created_at = fields.Datetime.now() - timedelta(minutes=15)
        with self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='WARNING'):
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
        with self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='WARNING'):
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
        self.wizard.write({'partner_id': '0888999', 'partner_key': 'test-kéy'})
        with patch.object(ShopeeAPIClient, '_generate_sign', autospec=True,
                          side_effect=ShopeeAPIClient._generate_sign) as signer, \
                patch('requests.post') as mock_post, \
                patch('requests.get') as mock_get, \
                patch.object(type(self.wizard), '_store_tokens') as mock_store:
            authorize_url = urlsplit(self.wizard.authorize_url)
            authorize_params = parse_qs(authorize_url.query)
            authorize_timestamp = authorize_params['timestamp'][0]
            self.assertEqual(authorize_params['sign'], [hmac.digest(
                'test-kéy'.encode(), f'0888999/api/v2/shop/auth_partner{authorize_timestamp}'.encode(), 'sha256',
            ).hex()])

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
                self.env, self.integration.id, code='valid_code_abc', shop_id='0554433', state='valid_test_state_123'
            )
            self.assertEqual(res.id, self.wizard.id)
            self.assertTrue(res.access_granted)
            # M7: tokens on wizard row are cleared after storing
            self.assertFalse(res.key)
            self.assertFalse(res.refresh_token)
            mock_store.assert_called_once()
            self.assertEqual(mock_store.call_args[0][0]['key'], 'auth_token_received_123')
            self.assertEqual(mock_store.call_args[0][0]['refresh_token'], 'refresh_token_received_456')
            self.assertEqual(res.shop_id, '0554433')
            self.assertEqual(res.shop_name, 'Successfully Authorized Shop')

            token_params = mock_post.call_args.kwargs['params']
            shop_params = mock_get.call_args.kwargs['params']
            self.assertEqual(token_params['partner_id'], 888999)
            self.assertEqual(shop_params['shop_id'], 554433)
            self.assertEqual(token_params['sign'], hmac.digest(
                'test-kéy'.encode(), f"0888999/api/v2/auth/token/get{token_params['timestamp']}".encode(), 'sha256',
            ).hex())
            self.assertEqual(shop_params['sign'], hmac.digest(
                'test-kéy'.encode(),
                (f"0888999/api/v2/shop/get_shop_info{shop_params['timestamp']}"
                 "auth_token_received_1230554433").encode(),
                'sha256',
            ).hex())
            self.assertEqual(signer.call_count, 3)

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

        self.assertEqual(self.integration.alert_user_ids, alert_user)
        self.assertFalse(self.wizard.key, "Wizard access token must be cleared after storing")
        self.assertFalse(self.wizard.refresh_token, "Wizard refresh token must be cleared after storing")

    def test_failed_token_exchange_logs_and_sets_error(self):
        with patch('requests.post', side_effect=Exception('Connection error')):
            with self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='ERROR') as cm:
                res = self.controller._process_callback(
                    self.env, self.integration.id, code='valid_code_abc', shop_id='554433', state='valid_test_state_123'
                )
            self.assertEqual(res.id, self.wizard.id)
            self.assertFalse(res.access_granted)
            self.assertIn('Exception', res.error_message)
            self.assertTrue(any('Shopee OAuth token exchange failed for store' in log for log in cm.output))

    def test_controller_route_registered(self):
        self.assertTrue(hasattr(ShopeeOAuth, 'shopee_oauth_callback'))
        self.assertTrue(callable(ShopeeOAuth.shopee_oauth_callback))

    def test_business_error_message_does_not_leak_secret(self):
        fake_secret = 'FAKE_AUTH_CODE_AND_TOKEN_123'
        error_json = {
            'error': 'error_auth',
            'message': f'Invalid authorization {fake_secret}',
            'request_id': 'req_safe_999',
        }
        with patch('requests.post') as mock_post:
            mock_post.return_value = Mock(status_code=200, json=lambda: error_json)
            with self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='ERROR') as cm:
                res = self.controller._process_callback(
                    self.env, self.integration.id, code='code123', shop_id='9988', state='valid_test_state_123'
                )
        self.assertFalse(res.access_granted)
        self.assertNotIn(fake_secret, res.error_message)
        self.assertNotIn(fake_secret, res.error_traceback)
        for log in cm.output:
            self.assertNotIn(fake_secret, log)
        self.assertIn('error_auth', res.error_message)
        self.assertIn('req_safe_999', res.error_message)

    def test_callback_never_echoes_code_in_logs_or_response(self):
        secret_code = 'SUPER_SECRET_AUTH_CODE_7788'
        with patch('requests.post', side_effect=Exception('Connection aborted')):
            with self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='ERROR') as cm:
                res = self.controller._process_callback(
                    self.env, self.integration.id, code=secret_code, shop_id='9988', state='valid_test_state_123'
                )
        self.assertFalse(res.access_granted)
        self.assertNotIn(secret_code, res.error_message)
        self.assertNotIn(secret_code, res.error_traceback)
        for log in cm.output:
            self.assertNotIn(secret_code, log)

    def test_atomic_state_claim_two_cursors(self):
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store = setup_env['omni.store'].create({
            'name': 'Atomic Claim Store',
            'channel': 'shopee',
            'shopee_partner_id': '9090',
            'shopee_partner_key': 'KEY_9090',
            'shopee_shop_id': '88223344',
        })
        wizard = setup_env['omni.shopee.auth.wizard'].create({
            'store_id': store.id,
            'partner_id': '9090',
            'partner_key': 'KEY_9090',
            'api_endpoint': 'production_singapore',
            'oauth_state': 'atomic_state_claim_token_123',
            'oauth_state_created_at': fields.Datetime.now(),
        })
        setup_cr.commit()
        store_id = store.id
        wizard_id = wizard.id

        def cleanup_atomic_test():
            clean_cr = self.registry.cursor()
            self.addCleanup(clean_cr.close)
            clean_env = self.env(cr=clean_cr)
            w = clean_env['omni.shopee.auth.wizard'].browse(wizard_id)
            if w.exists():
                w.unlink()
            s = clean_env['omni.store'].browse(store_id)
            if s.exists():
                s.unlink()
            clean_cr.commit()
        self.addCleanup(cleanup_atomic_test)

        cr_a = self.registry.cursor()
        self.addCleanup(cr_a.close)
        env_a = self.env(cr=cr_a)

        cr_b = self.registry.cursor()
        self.addCleanup(cr_b.close)
        env_b = self.env(cr=cr_b)

        token_mock = Mock(status_code=200)
        token_mock.json.return_value = {
            'response': {'access_token': 'new_acc', 'refresh_token': 'new_ref', 'expire_in': 14400}
        }
        shop_mock = Mock(status_code=200)
        shop_mock.json.return_value = {'response': {'shop_name': 'Atomic Shop'}}

        with patch('requests.post', return_value=token_mock) as mock_post, \
                patch('requests.get', return_value=shop_mock):
            res_a = self.controller._process_callback(
                env_a, store_id, code='code_a', shop_id='88223344', state='atomic_state_claim_token_123'
            )
            self.assertTrue(res_a.access_granted)
            self.assertEqual(mock_post.call_count, 1)

            with mute_logger('odoo.sql_db'), \
                    self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='WARNING') as cm:
                res_b = self.controller._process_callback(
                    env_b, store_id, code='code_b', shop_id='88223344', state='atomic_state_claim_token_123'
                )
            self.assertIsInstance(res_b, BadRequest)
            self.assertEqual(mock_post.call_count, 1)
            self.assertTrue(any('is invalid' in log for log in cm.output))

            cr_a.commit()
            cr_b.rollback()

            with self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='WARNING'):
                res_b2 = self.controller._process_callback(
                    env_b, store_id, code='code_b', shop_id='88223344', state='atomic_state_claim_token_123'
                )
            self.assertIsInstance(res_b2, BadRequest)
            self.assertEqual(mock_post.call_count, 1)

    def test_wizard_token_session_persists_across_save_credentials_rollback(self):
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)

        store_existing = setup_env['omni.store'].create({
            'name': 'Existing Store For Dup',
            'channel': 'shopee',
            'shopee_partner_id': '8881',
            'shopee_partner_key': 'KEY_8881',
            'shopee_shop_id': '88776655',
        })
        store_target = setup_env['omni.store'].create({
            'name': 'Target Store For Rollback',
            'channel': 'shopee',
            'shopee_partner_id': '8882',
            'shopee_partner_key': 'KEY_8882',
        })
        wizard = setup_env['omni.shopee.auth.wizard'].create({
            'store_id': store_target.id,
            'partner_id': '8882',
            'partner_key': 'KEY_8882',
            'api_endpoint': 'production_singapore',
            'oauth_state': 'rollback_token_state_xyz',
            'oauth_state_created_at': fields.Datetime.now(),
        })
        setup_cr.commit()
        store_target_id = store_target.id
        store_existing_id = store_existing.id
        wizard_id = wizard.id

        def cleanup_rollback_test():
            clean_cr = self.registry.cursor()
            self.addCleanup(clean_cr.close)
            clean_env = self.env(cr=clean_cr)
            w = clean_env['omni.shopee.auth.wizard'].browse(wizard_id)
            if w.exists():
                w.unlink()
            st = clean_env['omni.store'].browse(store_target_id)
            if st.exists():
                st.unlink()
            se = clean_env['omni.store'].browse(store_existing_id)
            if se.exists():
                se.unlink()
            clean_cr.commit()
        self.addCleanup(cleanup_rollback_test)

        cr_test = self.registry.cursor()
        self.addCleanup(cr_test.close)
        env_test = self.env(cr=cr_test)

        token_mock = Mock(status_code=200)
        token_mock.json.return_value = {
            'response': {
                'access_token': 'PERSISTED_NEW_ACCESS_TOKEN',
                'refresh_token': 'PERSISTED_NEW_REFRESH_TOKEN',
                'expire_in': 14400,
            }
        }
        shop_mock = Mock(status_code=200)
        shop_mock.json.return_value = {'response': {'shop_name': 'Dup Shop'}}

        with patch('requests.post', return_value=token_mock), \
                patch('requests.get', return_value=shop_mock), \
                mute_logger('odoo.sql_db'), \
                self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='ERROR') as cm:
            res = self.controller._process_callback(
                env_test,
                store_target_id,
                code='code123',
                shop_id='88776655',
                state='rollback_token_state_xyz',
            )
            env_test.flush_all()

        self.assertFalse(res.access_granted)
        self.assertIn('already connected to another store', res.error_message)
        self.assertTrue(any('already connected to another store' in log for log in cm.output))

        verify_cr = self.registry.cursor()
        self.addCleanup(verify_cr.close)
        verify_env = self.env(cr=verify_cr)
        store_after = verify_env['omni.store'].browse(store_target_id)
        token_after = verify_env['omni.shopee.token'].sudo().search([('store_id', '=', store_target_id)], limit=1)

        self.assertFalse(store_after.shopee_shop_id)
        self.assertFalse(token_after.access_token)
        self.assertFalse(token_after.refresh_token)

    def test_cross_company_duplicate_shop_rejected_without_leaking_store_name(self):
        """Cross-company regression:
        Manager in Company A authorizes shop_id bound to Store in Company B;
        rejected before token storage; B's store name appears nowhere in error or logs;
        wizard has no token left.
        """
        company_a = self.env['res.company'].create({'name': 'Company A OAuth'})
        company_b = self.env['res.company'].create({'name': 'Company B OAuth'})
        manager_a = new_test_user(
            self.env,
            login='manager_a_oauth',
            groups='omni_core.group_omni_manager',
            company_id=company_a.id,
            company_ids=[fields.Command.set([company_a.id])],
        )

        secret_store_name = 'Confidential Store Company B 999'
        self.env['omni.store'].sudo().create({
            'name': secret_store_name,
            'channel': 'shopee',
            'company_id': company_b.id,
            'shopee_partner_id': '5001',
            'shopee_partner_key': 'KEY_5001',
            'shopee_shop_id': '99112233',
        })

        store_a = self.env['omni.store'].sudo().create({
            'name': 'Store Company A',
            'channel': 'shopee',
            'company_id': company_a.id,
            'shopee_partner_id': '5002',
            'shopee_partner_key': 'KEY_5002',
        })
        wizard_a = self.env['omni.shopee.auth.wizard'].sudo().create({
            'store_id': store_a.id,
            'partner_id': '5002',
            'partner_key': 'KEY_5002',
            'api_endpoint': 'production_singapore',
            'oauth_state': 'cross_company_oauth_state_123',
            'oauth_state_created_at': fields.Datetime.now(),
        })

        env_a = self.env(user=manager_a, context=dict(self.env.context, allowed_company_ids=[company_a.id]))

        token_mock = Mock(status_code=200)
        token_mock.json.return_value = {
            'response': {
                'access_token': 'SECRET_OAUTH_TOKEN_NEVER_SAVED',
                'refresh_token': 'SECRET_REFRESH_NEVER_SAVED',
                'expire_in': 14400,
            }
        }
        shop_mock = Mock(status_code=200)
        shop_mock.json.return_value = {'response': {'shop_name': 'Shop In B'}}

        with patch('requests.post', return_value=token_mock), \
                patch('requests.get', return_value=shop_mock), \
                self.assertLogs('odoo.addons.omni_shopee.controllers.oauth', level='ERROR') as cm:
            res = self.controller._process_callback(
                env_a,
                store_a.id,
                code='code_cross_a',
                shop_id='99112233',
                state='cross_company_oauth_state_123',
            )

        self.assertFalse(res.access_granted)
        self.assertEqual(res.error_message, 'This Shopee shop is already connected to another store.')
        self.assertNotIn(secret_store_name, res.error_message)
        self.assertNotIn(secret_store_name, res.error_traceback or '')
        for log_line in cm.output:
            self.assertNotIn(secret_store_name, log_line)
        self.assertFalse(res.key)
        self.assertFalse(res.refresh_token)
        self.assertFalse(wizard_a.key)
        self.assertFalse(wizard_a.refresh_token)
        token_rec = self.env['omni.shopee.token'].sudo().search([('store_id', '=', store_a.id)], limit=1)
        self.assertFalse(token_rec.access_token)
