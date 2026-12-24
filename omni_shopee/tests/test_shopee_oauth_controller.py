# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=missing-class-docstring,missing-function-docstring,no-name-in-module
# pylint: disable=too-many-locals,broad-exception-caught
"""Tests for the Shopee OAuth callback and its transaction boundaries."""

from datetime import timedelta
import hmac
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests
from werkzeug.exceptions import BadRequest, Forbidden

from odoo import fields
from odoo.tests.common import HttpCase, TransactionCase, new_test_user
from odoo.tests import tagged
from odoo.tools import mute_logger

from ..controllers.oauth import ShopeeOAuth


class TestShopeeOAuthController(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Account = cls.env['omni.channel.account']
        cls.Store = cls.env['omni.store']
        cls.Wizard = cls.env['omni.shopee.auth.wizard']
        cls.account = cls.Account.create({
            'channel': 'shopee', 'partner_id': '0067', 'partner_key': 'synthetic-kéy', 'api_endpoint': 'test',
        })
        cls.controller = ShopeeOAuth()

    def _wizard(self, **values):
        wizard = self.Wizard.create({'channel_account_id': self.account.id, **values})
        wizard.with_context(shopee_data_agreed=True).start_oauth()
        return wizard

    def _store(self, **values):
        return self.Store.create({'name': 'Synthetic Store', 'channel': 'shopee', **values})

    def _callback(self, wizard, shop_id='71', **kwargs):
        params = {'code': 'synthetic-authorization', 'shop_id': shop_id, 'state': wizard.oauth_state, **kwargs}
        return self.controller._process_callback(wizard.env, **params)

    @staticmethod
    def _response(payload):
        return Mock(**{'json.return_value': payload})

    def _token(self, **values):
        return self._response({
            'response': {'access_token': 'synthetic-access', 'refresh_token': 'synthetic-refresh', **values},
        })

    def _shop_info(self, name='Authorized shop'):
        return self._response({'shop_name': name, 'expire_time': 1893456000})

    def _assert_token(self, store):
        token = store._shopee_ensure_token()
        self.assertEqual(token.access_token, 'synthetic-access')
        self.assertEqual(token.refresh_token, 'synthetic-refresh')
        self.assertTrue(token.token_expire_datetime)

    def test_missing_state_rejected(self):
        self.assertIsInstance(self._callback(self._wizard(), state=False), BadRequest)

    def test_mismatched_state_rejected(self):
        self.assertIsInstance(self._callback(self._wizard(), state='invalid-state'), BadRequest)

    def test_expired_state_rejected(self):
        wizard = self._wizard()
        wizard.oauth_state_created_at -= timedelta(minutes=11)
        self.assertIsInstance(self._callback(wizard), BadRequest)

    def test_replayed_state_rejected(self):
        wizard = self._wizard()
        state = wizard.oauth_state
        self._callback(wizard, code=False)
        self.assertFalse(wizard.oauth_state)
        self.assertIsInstance(self._callback(wizard, state=state), BadRequest)

    def test_state_user_company_and_callback_permissions(self):
        other = self.env['res.company'].create({'name': 'Other OAuth Company'})
        first = new_test_user(self.env, login='oauth-author', groups='omni_core.group_omni_manager')
        second = new_test_user(self.env, login='oauth-other', groups='omni_core.group_omni_manager')
        reader = new_test_user(self.env, login='oauth-reader', groups='omni_core.group_omni_user')
        first.company_ids = [fields.Command.link(other.id)]
        wizard = self.Wizard.with_user(first).create({'channel_account_id': self.account.id})
        wizard.with_context(shopee_data_agreed=True).start_oauth()
        state = wizard.oauth_state
        for env in (self.env(user=second), wizard.with_company(other).env):
            result = self.controller._process_callback(env, code='synthetic-code', shop_id='71', state=state)
            self.assertIsInstance(result, BadRequest)
        result = self.controller._process_callback(self.env(user=reader), state=state)
        self.assertIsInstance(result, Forbidden)
        self.assertEqual(wizard.oauth_state, state)

    def test_missing_code_records_error_without_creating_store(self):
        wizard = self._wizard()
        result = self._callback(wizard, code=False)
        self.assertIn(str(wizard.id), result)
        self.assertIn('Shopee did not return an authorization code', wizard.error_message)
        self.assertFalse(wizard.access_granted)
        self.assertFalse(wizard.store_id)

    def test_successful_token_exchange(self):
        manager = new_test_user(self.env, login='oauth-token-manager', groups='omni_core.group_omni_manager')
        wizard = self.Wizard.with_user(manager).create({'channel_account_id': self.account.id})
        authorize_url = wizard.with_context(shopee_data_agreed=True).start_oauth()['url']
        authorize_params = parse_qs(urlsplit(authorize_url).query)
        self.assertEqual(authorize_params['sign'], [hmac.digest(
            'synthetic-kéy'.encode(), f"0067/api/v2/shop/auth_partner{authorize_params['timestamp'][0]}".encode(),
            'sha256',
        ).hex()])
        self.assertEqual(parse_qs(urlsplit(authorize_params['redirect'][0]).query), {'state': [wizard.oauth_state]})
        with patch('requests.post', return_value=self._token()) as post, \
                patch('requests.get', return_value=self._shop_info()) as get:
            result = self._callback(wizard)
        self.assertIn(str(wizard.id), result)
        store = wizard.store_id
        self.assertTrue(wizard.access_granted)
        self.assertFalse(wizard.oauth_state)
        self.assertEqual(store.channel_account_id, self.account)
        self.assertEqual(store.state, 'draft')
        self.assertEqual(store.shopee_shop_id, '71')
        self.assertEqual(store.shopee_shop_name, 'Authorized shop')
        self.assertEqual(store.alert_user_ids, manager)
        self.assertTrue(store.shop_tz and store.lang_id and store.shopee_auth_expire_datetime)
        self._assert_token(store)
        token_params = post.call_args.kwargs['params']
        shop_params = get.call_args.kwargs['params']
        self.assertEqual(post.call_args.kwargs['json']['shop_id'], 71)
        self.assertEqual(token_params['sign'], hmac.digest(
            'synthetic-kéy'.encode(), f"0067/api/v2/auth/token/get{token_params['timestamp']}".encode(),
            'sha256',
        ).hex())
        self.assertEqual(shop_params['sign'], hmac.digest(
            'synthetic-kéy'.encode(),
            (f"0067/api/v2/shop/get_shop_info{shop_params['timestamp']}synthetic-access71").encode(),
            'sha256',
        ).hex())

    def test_case_a_renewal_keeps_legacy_credentials(self):
        store = self._store(shopee_shop_id='71', channel_account_id=self.account.id,
                            shopee_partner_id='legacy-partner', shopee_partner_key='legacy-partner-key')
        wizard = self._wizard(store_id=store.id)
        with patch('requests.post', return_value=self._token()), \
                patch('requests.get', return_value=self._shop_info()):
            self._callback(wizard)
        self.assertTrue(wizard.access_granted)
        self.assertEqual(wizard.store_id, store)
        self.assertEqual(store.shopee_partner_id, 'legacy-partner')
        self.assertEqual(store.shopee_partner_key, 'legacy-partner-key')
        self._assert_token(store)

    def test_case_a_can_link_store_without_shop(self):
        store = self._store()
        wizard = self._wizard(store_id=store.id)
        with patch('requests.post', return_value=self._token()), \
                patch('requests.get', return_value=self._shop_info()):
            self._callback(wizard)
        self.assertTrue(wizard.access_granted)
        self.assertEqual(store.shopee_shop_id, '71')
        self.assertEqual(store.channel_account_id, self.account)

    def test_case_b_preserves_state_and_posts_account_change(self):
        previous = self.account.copy({'name': 'Previous account'})
        for index, state in enumerate(('draft', 'inactive'), start=1):
            identifier = str(index)
            with self.subTest(state=state):
                store = self._store(shopee_shop_id=identifier, channel_account_id=previous.id, state=state)
                wizard = self._wizard()
                with patch('requests.post', return_value=self._token()), \
                        patch('requests.get', return_value=self._shop_info()):
                    self._callback(wizard, shop_id=identifier)
                self.assertEqual(wizard.store_id, store)
                self.assertEqual(store.state, state)
                self.assertEqual(store.channel_account_id, self.account)
                self._assert_token(store)
                messages = store.message_ids.filtered(lambda m: 'Shopee authorization linked by' in m.body)
                self.assertEqual(len(messages), 1)
                for item in (previous.name, self.account.name, self.env.user.name, ' UTC'):
                    self.assertIn(item, messages.body)

    def test_target_store_cannot_take_existing_shop(self):
        existing = self._store(shopee_shop_id='71')
        target = self._store()
        wizard = self._wizard(store_id=target.id)
        with patch('requests.post', return_value=self._token()), patch('requests.get') as get:
            self._callback(wizard)
        self.assertIn(existing.name, wizard.error_message)
        self.assertFalse(target.shopee_shop_id)
        self.assertFalse(target._shopee_ensure_token().access_token)
        get.assert_not_called()

    def test_case_c_rejects_cross_company_without_disclosure(self):
        other = self.env['res.company'].create({'name': 'Confidential company'})
        store = self._store(shopee_shop_id='71', company_id=other.id, name='Confidential shop')
        wizard = self._wizard()
        with patch('requests.post', return_value=self._token()), patch('requests.get') as get, \
                self.assertLogs(self.controller.__module__, 'WARNING') as logs:
            self._callback(wizard)
        get.assert_not_called()
        self.assertIn('in another company', wizard.error_message)
        self.assertNotIn(store.name, wizard.error_message)
        self.assertNotIn(other.name, wizard.error_message)
        self.assertNotIn(store.name, str(logs.output))
        self.assertFalse(store.channel_account_id)
        self.assertFalse(store._shopee_ensure_token().access_token)

    def test_multi_shop_creates_and_updates_then_redirects_to_account_stores(self):
        previous = self.account.copy({'name': 'Previous account'})
        existing = self._store(shopee_shop_id='71', state='inactive', channel_account_id=previous.id)
        wizard = self._wizard()
        with patch('requests.post', return_value=self._token(shop_id_list=[71, 72, 72])) as post, \
                patch('requests.get', side_effect=[self._shop_info(), self._shop_info(False)]) as get:
            result = self._callback(wizard, main_account_id='99')
        self.assertEqual(post.call_args.kwargs['json']['main_account_id'], 99)
        self.assertNotIn('shop_id', post.call_args.kwargs['json'])
        self.assertEqual(get.call_count, 2)
        self.assertIn(f'/{self.account.id}/action-omni_shopee.action_channel_account_stores', result)
        self.assertTrue(wizard.access_granted)
        self.assertEqual(existing.state, 'inactive')
        self.assertEqual(existing.channel_account_id, self.account)
        created = self.Store.search([('shopee_shop_id', '=', '72')])
        self.assertEqual(created.channel_account_id, self.account)
        self.assertEqual(created.name, 'Shopee Shop #72')
        self.assertEqual(created.state, 'draft')
        for store in created | existing:
            self._assert_token(store)

    def test_multi_shop_rejects_non_numeric_main_account_id(self):
        wizard = self._wizard()
        with patch('requests.post') as post, patch('requests.get') as get:
            self._callback(wizard, main_account_id='not-an-id')
        post.assert_not_called()
        get.assert_not_called()
        self.assertIn('main account', wizard.error_message)
        self.assertFalse(wizard.access_granted)

    def test_multi_shop_target_renews_only_the_linked_store(self):
        store = self._store(shopee_shop_id='72')
        wizard = self._wizard(store_id=store.id)
        with patch('requests.post', return_value=self._token(shop_id_list=[71, 72])), \
                patch('requests.get', return_value=self._shop_info()) as get:
            self._callback(wizard, main_account_id='99')
        self.assertTrue(wizard.access_granted)
        self.assertEqual(get.call_args.kwargs['params']['shop_id'], 72)
        self.assertFalse(self.Store.search_count([('shopee_shop_id', '=', '71')]))
        self._assert_token(store)

    def test_multi_shop_target_requires_the_linked_shop(self):
        store = self._store(shopee_shop_id='72')
        wizard = self._wizard(store_id=store.id)
        with patch('requests.post', return_value=self._token(shop_id_list=[71, 73])), patch('requests.get') as get:
            self._callback(wizard, main_account_id='99')
        get.assert_not_called()
        self.assertIn('did not authorize the shop linked to this Store', wizard.error_message)
        self.assertFalse(store.channel_account_id)
        self.assertFalse(store._shopee_ensure_token().access_token)

    def test_multi_shop_rejects_entire_batch_with_a_cross_company_shop(self):
        other = self.env['res.company'].create({'name': 'Other shop owner'})
        self._store(shopee_shop_id='72', company_id=other.id)
        wizard = self._wizard()
        with patch('requests.post', return_value=self._token(shop_id_list=[71, 72])), \
                patch('requests.get') as get, self.assertLogs(self.controller.__module__, 'WARNING') as logs:
            self._callback(wizard, main_account_id='99')
        self.assertIn('cross-company shop link', str(logs.output))
        self.assertIn('in another company', wizard.error_message)
        self.assertFalse(wizard.access_granted)
        self.assertFalse(self.Store.search_count([('shopee_shop_id', '=', '71')]))
        get.assert_not_called()

    def test_multi_shop_rolls_back_earlier_stores_and_tokens_on_api_failure(self):
        store = self._store(shopee_shop_id='71')
        wizard = self._wizard()
        with patch('requests.post', return_value=self._token(shop_id_list=[71, 72])), \
                patch('requests.get', side_effect=[self._shop_info(), requests.HTTPError('synthetic-secret-url')]):
            self._callback(wizard, main_account_id='99')
        self.assertIn('HTTPError', wizard.error_message)
        self.assertNotIn('synthetic-secret-url', wizard.error_message)
        self.assertFalse(wizard.access_granted)
        self.assertFalse(store.channel_account_id)
        self.assertFalse(store._shopee_ensure_token().access_token)
        self.assertFalse(self.Store.search_count([('shopee_shop_id', '=', '72')]))

    def test_token_exchange_error_does_not_leak_sensitive_url(self):
        wizard = self._wizard()
        with patch('requests.post', side_effect=requests.HTTPError('https://example.invalid/sign=secret-sign')):
            self._callback(wizard)
        self.assertIn('HTTPError', wizard.error_message)
        self.assertNotIn('secret-sign', wizard.error_message)
        self.assertFalse(wizard.store_id)

    def test_shop_info_connection_error_hides_the_sensitive_url(self):
        wizard = self._wizard()
        with patch('requests.post', return_value=self._token()), patch(
            'requests.get', side_effect=requests.ConnectionError('https://example.invalid/access_token=secret-value'),
        ):
            self._callback(wizard)
        self.assertIn('ConnectionError', wizard.error_message)
        self.assertNotIn('secret-value', wizard.error_message)
        self.assertFalse(wizard.store_id)

    def test_missing_token_does_not_create_store(self):
        wizard = self._wizard()
        with patch('requests.post', return_value=self._response({'expire_in': 10})):
            self._callback(wizard)
        self.assertIn('did not return an access token', wizard.error_message)
        self.assertFalse(wizard.store_id)

    def test_multi_shop_missing_list_does_not_create_store(self):
        wizard = self._wizard()
        with patch('requests.post', return_value=self._token()), patch('requests.get') as get:
            self._callback(wizard, main_account_id='99')
        get.assert_not_called()
        self.assertIn('did not return any authorized shops', wizard.error_message)
        self.assertFalse(wizard.store_id)

    def test_renewal_refuses_to_replace_shop_with_an_unbound_identifier(self):
        store = self._store(shopee_shop_id='72')
        wizard = self._wizard(store_id=store.id)
        with patch('requests.post', return_value=self._token()), patch('requests.get') as get:
            self._callback(wizard)
        get.assert_not_called()
        self.assertIn('did not authorize the shop linked to this Store', wizard.error_message)
        self.assertEqual(store.shopee_shop_id, '72')

    def test_provider_error_fields_do_not_leak_secrets(self):
        wizard = self._wizard()
        payload = {'error': 'secret-error', 'message': 'secret-message', 'request_id': 'secret-request-id'}
        with patch('requests.post', return_value=self._response(payload)):
            self._callback(wizard)
        self.assertIn('Shopee rejected the authorization request', wizard.error_message)
        self.assertNotIn('secret-', wizard.error_message)
        self.assertFalse(wizard.store_id)

    def test_atomic_state_claim_two_cursors(self):
        with self.registry.cursor() as setup_cr:
            setup_env = self.env(cr=setup_cr)
            account = setup_env['omni.channel.account'].create({
                'channel': 'shopee', 'partner_id': '79', 'partner_key': 'synthetic-concurrent', 'api_endpoint': 'test',
            })
            wizard = setup_env['omni.shopee.auth.wizard'].create({'channel_account_id': account.id})
            wizard.with_context(shopee_data_agreed=True).start_oauth()
            wizard_id, account_id, state = wizard.id, account.id, wizard.oauth_state
            setup_cr.commit()

        def cleanup():
            with self.registry.cursor() as cr:
                env = self.env(cr=cr)
                env['omni.shopee.auth.wizard'].browse(wizard_id).unlink()
                env['omni.channel.account'].browse(account_id).unlink()

        self.addCleanup(cleanup)
        with self.registry.cursor() as cr_a, self.registry.cursor() as cr_b, mute_logger('odoo.sql_db'):
            env_a, env_b = self.env(cr=cr_a), self.env(cr=cr_b)
            first = self.controller._process_callback(env_a, state=state)
            self.assertIn(str(wizard_id), first)
            self.assertIsInstance(self.controller._process_callback(env_b, state=state), BadRequest)
            cr_a.commit()
            cr_b.rollback()
            self.assertIsInstance(self.controller._process_callback(env_b, state=state), BadRequest)


@tagged('post_install', '-at_install')
class TestShopeeOAuthHttp(HttpCase):
    """HTTP entry point restores the selected Odoo company on redirect."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.other = cls.env['res.company'].create({'name': 'Selected OAuth Company'})
        cls.manager = new_test_user(cls.env, login='http-oauth-manager', groups='omni_core.group_omni_manager')
        cls.reader = new_test_user(cls.env, login='http-oauth-reader', groups='omni_core.group_omni_user')
        cls.manager.company_ids = [fields.Command.link(cls.other.id)]
        company_env = cls.env['omni.channel.account'].with_user(cls.manager).with_company(cls.other).env
        cls.account = company_env['omni.channel.account'].create({
            'channel': 'shopee', 'api_endpoint': 'test', 'partner_id': '81', 'partner_key': 'synthetic-http-key',
        })
        cls.wizard = company_env['omni.shopee.auth.wizard'].create({'channel_account_id': cls.account.id})

    def test_http_callback_rejects_wrong_company_and_accepts_selected_company(self):
        self.wizard.with_context(shopee_data_agreed=True).start_oauth()
        state = self.wizard.oauth_state
        self.authenticate(self.manager.login, self.manager.login)
        path = f'/omni/shopee/oauth/callback?state={state}'
        self.opener.cookies.set('cids', str(self.manager.company_id.id))
        self.assertEqual(self.url_open(path, allow_redirects=False).status_code, 400)
        self.opener.cookies.set('cids', f'{self.other.id}-{self.manager.company_id.id}')
        response = self.url_open(path, allow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertIn(
            f'/action-omni_shopee.action_omni_shopee_auth_wizard/{self.wizard.id}', response.headers['Location'],
        )

    def test_http_callback_forbids_users_without_manager_group(self):
        self.authenticate(self.reader.login, self.reader.login)
        self.assertEqual(self.url_open('/omni/shopee/oauth/callback', allow_redirects=False).status_code, 403)
