# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,missing-function-docstring,c-extension-no-member
"""Tests for Shopee Account selection and the authorization entry points."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from lxml import etree

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.service.model import call_kw
from odoo.tests.common import TransactionCase, new_test_user

from ..shopee_api import ShopeeAPIClient


class TestIntegrationAuthShopee(TransactionCase):
    """Authorization wizard actions and restrictions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Account = cls.env['omni.channel.account']
        cls.Wizard = cls.env['omni.shopee.auth.wizard']
        cls.account = cls.Account.create({
            'channel': 'shopee', 'partner_id': '67', 'partner_key': 'synthetic-key', 'api_endpoint': 'test',
        })
        cls.store = cls.env['omni.store'].create({
            'name': 'Shopee Store Wizard Test', 'channel': 'shopee', 'channel_account_id': cls.account.id,
        })

    def test_no_redirect_without_data_agreement(self):
        wizard = self.Wizard.create({'store_id': self.store.id})
        account = self.account.with_context(shopee_auth_wizard_id=wizard.id)
        for action in (wizard.start_oauth, account.action_shopee_save_and_authorize):
            with self.subTest(action=action), self.assertRaisesRegex(UserError, 'data sharing'):
                action()
            self.assertFalse(wizard.oauth_state)

    def test_start_oauth_uses_current_account_and_callback(self):
        self.env['ir.config_parameter'].sudo().set_str('web.base.url', 'http://localhost:8069/')
        wizard = self.Wizard.create({'store_id': self.store.id})
        wizard = wizard.with_context(shopee_data_agreed=True)
        action = wizard.start_oauth()
        self.assertEqual(action['type'], 'ir.actions.act_url')
        self.assertTrue(wizard.oauth_state_created_at)
        params = parse_qs(urlsplit(action['url']).query)
        self.assertEqual(params['partner_id'], ['67'])
        self.assertEqual(
            params['redirect'], [f'http://localhost:8069/omni/shopee/oauth/callback?state={wizard.oauth_state}'],
        )
        previous_state = wizard.oauth_state
        wizard.start_oauth()
        self.assertNotEqual(wizard.oauth_state, previous_state)

    def test_start_oauth_rejects_incomplete_or_inactive_account(self):
        wizard = self.Wizard.with_context(shopee_data_agreed=True).create({'store_id': self.store.id})
        self.account.partner_key = False
        with self.assertRaises(UserError):
            wizard.start_oauth()
        self.account.write({'partner_key': 'synthetic-key', 'active': False})
        with self.assertRaises(UserError):
            wizard.start_oauth()
        self.assertFalse(wizard.oauth_state)

    def test_selection_is_limited_to_shopee_accounts_in_current_company(self):
        other = self.env['res.company'].create({'name': 'Other test company'})
        manager = new_test_user(self.env, login='oauth-company-manager', groups='omni_core.group_omni_manager')
        manager.company_ids = [fields.Command.link(other.id)]
        other_account = self.Account.create({
            'channel': 'shopee', 'company_id': other.id, 'api_endpoint': 'test',
        })
        wizard_model = self.Wizard.with_user(manager)
        self.assertEqual(wizard_model.default_get(['channel_account_id'])['channel_account_id'], self.account.id)
        with self.assertRaises(UserError), self.cr.savepoint():
            wizard_model.create({'channel_account_id': other_account.id})
        self.assertEqual(wizard_model.with_company(other).create({}).channel_account_id, other_account)
        self.assertIn('company_id', self.Wizard._fields['channel_account_id'].domain)

    def test_list_kanban_account_and_store_entry_points(self):
        stores = self.env['omni.store']
        action = self.env.ref('omni_shopee.action_omni_shopee_auth_wizard')
        for view in ('list', 'kanban'):
            arch = etree.fromstring(stores.get_view(view_type=view)['arch'])
            self.assertTrue(arch.xpath(f'./header/button[@name="{action.id}"]'))
        account_action = self.account.action_shopee_authorize_new_store()
        self.assertEqual(account_action['context']['default_channel_account_id'], self.account.id)
        store_action = self.store.action_shopee_authorize()
        self.assertEqual(store_action['context']['default_channel_account_id'], self.account.id)
        self.assertEqual(store_action['context']['default_store_id'], self.store.id)
        self.assertFalse(any('key' in key for key in store_action['context']))

    def test_quick_create_save_selects_account_and_save_authorize_redirects(self):
        wizard = self.Wizard.create({'store_id': self.store.id})
        popup = wizard.action_new_account()
        self.assertEqual(popup['target'], 'new')
        self.assertEqual(popup['context']['default_company_id'], self.env.company.id)
        account = self.Account.with_context(**popup['context']).create({
            'partner_id': '79', 'partner_key': 'synthetic-quick-key',
        })
        action = account.action_shopee_save_account()
        self.assertEqual(account.company_id, self.env.company)
        self.assertEqual(account.name, 'Shopee - 79')
        self.assertEqual(wizard.channel_account_id, account)
        self.assertEqual(action['res_id'], wizard.id)
        self.assertFalse(wizard.oauth_state)
        agreed = account.with_context(shopee_data_agreed=True)
        self.assertEqual(agreed.action_shopee_save_and_authorize()['type'], 'ir.actions.act_url')
        self.assertTrue(wizard.oauth_state)

    def test_reset_clears_token_and_shop_without_editing_legacy_credentials(self):
        store = self.env['omni.store'].create({
            'name': 'Migrated Store', 'channel': 'shopee', 'channel_account_id': self.account.id,
            'shopee_partner_key': 'legacy-key', 'shopee_shop_id': '78',
        })
        store._shopee_store_tokens({'key': 'synthetic-access', 'refresh_token': 'synthetic-refresh'})
        wizard = self.Wizard.create({'store_id': store.id, 'access_granted': True})
        wizard.reset_credentials()
        self.assertFalse(wizard.access_granted)
        self.assertFalse(store.shopee_shop_id)
        self.assertFalse(store._shopee_ensure_token().access_token)
        self.assertFalse(store._shopee_ensure_token().refresh_token)
        self.assertEqual(store.channel_account_id, self.account)
        self.assertEqual(store.shopee_partner_key, 'legacy-key')

    def test_changing_account_invalidates_outstanding_authorization(self):
        wizard = self.Wizard.create({'store_id': self.store.id})
        wizard.with_context(shopee_data_agreed=True).start_oauth()
        self.assertTrue(wizard.oauth_state)
        wizard.channel_account_id = self.account.copy()
        self.assertFalse(wizard.oauth_state)
        self.assertFalse(wizard.oauth_state_created_at)

    def test_manage_accounts_action_is_available_from_the_wizard(self):
        view = self.Wizard.get_view(view_type='form')['arch']
        action = self.env.ref('omni_shopee.action_manage_shopee_channel_accounts')
        self.assertTrue(etree.fromstring(view).xpath(f'.//button[@name="{action.id}"]'))
        self.assertEqual(action.res_model, 'omni.channel.account')
        self.assertIn("('channel', '=', 'shopee')", action.domain)
        self.assertIn("('company_id', '=', allowed_company_ids[0])", action.domain)

    def test_done_leaves_token_and_returns_to_store(self):
        self.store._shopee_store_tokens({'key': 'synthetic-newer'})
        wizard = self.Wizard.create({'store_id': self.store.id, 'access_granted': True})
        self.assertEqual(wizard.close_form()['res_id'], self.store.id)
        self.assertEqual(self.store._shopee_ensure_token().access_token, 'synthetic-newer')

    def test_ordinary_user_denied_wizard_crud_and_rpc(self):
        user = new_test_user(self.env, login='shopee_norm_wizard_user', groups='omni_core.group_omni_user')
        wizard = self.Wizard.create({'store_id': self.store.id})
        with self.assertRaises(AccessError):
            self.Wizard.with_user(user).create({'store_id': self.store.id})
        for name in ('start_oauth', 'close_form', 'reset_credentials', 'action_new_account'):
            with self.subTest(name=name), self.assertRaises(AccessError):
                call_kw(self.Wizard.with_user(user), name, [[wizard.id]], {})
        with self.assertRaises(AccessError):
            self.store.with_user(user).action_shopee_authorize()

    def test_paste_token_requires_manager_and_debug_even_via_rpc(self):
        with self.assertRaises(AccessError):
            self.store.action_shopee_paste_token()
        user = new_test_user(self.env, login='uat-user', groups='omni_core.group_omni_user,base.group_no_one')
        with patch('odoo.addons.base.models.res_users.request', SimpleNamespace(session=SimpleNamespace(debug='1'))):
            with self.assertRaises(AccessError):
                self.store.with_user(user).action_shopee_paste_token()

    def test_paste_token_manager_cannot_read_other_company_wizard(self):
        company_b = self.env['res.company'].create({'name': 'Paste Token Company B'})
        manager_a = new_test_user(self.env, login='paste-token-a', groups='omni_core.group_omni_manager')
        manager_b = new_test_user(
            self.env, login='paste-token-b', groups='omni_core.group_omni_manager',
            company_id=company_b.id, company_ids=[fields.Command.set(company_b.ids)],
        )
        wizard = self.env['omni.shopee.paste.token'].with_user(manager_a).create({
            'store_id': self.store.id, 'shopee_shop_id': '11', 'access_token': 'plaintext-secret-token',
        })
        paste_model = self.env['omni.shopee.paste.token']
        self.assertEqual(paste_model.with_user(manager_a).search([('id', '=', wizard.id)]), wizard)
        self.assertFalse(paste_model.with_user(manager_b).search_read([('id', '=', wizard.id)], ['access_token']))
        with self.assertRaises(AccessError):
            wizard.with_user(manager_b).read(['access_token'])

    def test_paste_token_verifies_supplied_shop_and_saves_token(self):
        manager = new_test_user(
            self.env, login='uat-manager', groups='omni_core.group_omni_manager,base.group_no_one',
        )
        with patch('odoo.addons.base.models.res_users.request', SimpleNamespace(session=SimpleNamespace(debug='1'))):
            action = self.store.with_user(manager).action_shopee_paste_token()
            wizard = self.env[action['res_model']].with_user(manager).with_context(**action['context']).create({
                'shopee_shop_id': '89', 'access_token': 'synthetic-access', 'refresh_token': 'synthetic-refresh',
            })
            self.assertTrue(wizard.verify_with_shopee)
        with self.assertRaises(AccessError):
            call_kw(wizard, 'action_save', [wizard.ids], {})
        with patch('odoo.addons.base.models.res_users.request', SimpleNamespace(session=SimpleNamespace(debug='1'))):
            with patch.object(ShopeeAPIClient, '_shopee_request_once') as request:
                with self.assertRaisesRegex(UserError, 'data sharing'):
                    wizard.action_save()
                request.assert_not_called()
                self.assertFalse(self.store.shopee_shop_id)
            wizard = wizard.with_context(shopee_data_agreed=True)
            with patch.object(ShopeeAPIClient, '_shopee_request_once', return_value={}):
                with self.assertRaisesRegex(UserError, 'Shopee could not verify'):
                    wizard.action_save()
                self.assertFalse(self.store.shopee_shop_id)
                self.assertFalse(self.store._shopee_ensure_token().access_token)
            with patch.object(ShopeeAPIClient, '_shopee_request_once', autospec=True,
                              return_value={'shop_name': 'Verified synthetic shop'}) as verify:
                wizard.action_save()
        client, operation = verify.call_args.args
        self.assertEqual(operation, 'get_shop_info')
        self.assertEqual(client.get_settings_value('key'), 'synthetic-access')
        self.assertEqual(client.get_settings_value('shop_id'), '89')
        self.assertEqual(self.store.shopee_shop_name, 'Verified synthetic shop')
        self.assertEqual(self.store.shopee_shop_id, '89')
        token = self.store._shopee_ensure_token()
        self.assertEqual(token.access_token, 'synthetic-access')
        self.assertEqual(token.refresh_token, 'synthetic-refresh')
        expected_expiry = fields.Datetime.now() + timedelta(hours=4)
        self.assertLessEqual(abs(token.token_expire_datetime - expected_expiry), timedelta(seconds=5))
        self.assertFalse(wizard.exists())

    def test_linked_store_token_status_tracks_expiry_and_removal(self):
        self.assertEqual(self.store.shopee_token_state, 'missing')
        self.store._shopee_store_tokens({'key': 'synthetic-status'})
        self.assertEqual(self.store.shopee_token_state, 'unknown')
        expiry = fields.Datetime.now() + timedelta(minutes=5)
        self.store._shopee_store_tokens({'token_expire_datetime': expiry})
        self.assertEqual(self.store.shopee_token_expiry, expiry)
        self.assertEqual(self.store.shopee_token_state, 'valid')
        self.store._shopee_store_tokens({'token_expire_datetime': fields.Datetime.now() - timedelta(minutes=1)})
        self.assertEqual(self.store.shopee_token_state, 'expired')
        self.store._shopee_store_tokens({'key': False, 'token_expire_datetime': False})
        self.assertEqual(self.store.shopee_token_state, 'missing')

    def test_paste_token_offline_rejects_duplicates_and_requires_active_account(self):
        self.env.user.group_ids = [fields.Command.link(self.env.ref('base.group_no_one').id)]
        other = self.env['omni.store'].create({
            'name': 'Duplicate synthetic shop', 'channel': 'shopee', 'shopee_shop_id': '90',
        })
        with patch('odoo.addons.base.models.res_users.request', SimpleNamespace(session=SimpleNamespace(debug='1'))):
            action = self.store.action_shopee_paste_token()
            wizard = self.env[action['res_model']].with_context(**action['context']).create({
                'shopee_shop_id': other.shopee_shop_id, 'access_token': 'synthetic-offline',
                'verify_with_shopee': False,
            })
            with self.assertRaisesRegex(UserError, 'data sharing'):
                wizard.action_save()
            wizard = wizard.with_context(shopee_data_agreed=True)
            with self.assertRaises(UserError):
                wizard.action_save()
            wizard.shopee_shop_id = '91'
            self.account.active = False
            with self.assertRaises(UserError):
                wizard.action_save()
            self.account.active = True
            wizard.access_token = ' '
            with self.assertRaisesRegex(UserError, 'Enter a Shopee access token'):
                wizard.action_save()
            wizard.access_token = 'synthetic-offline'
            with patch.object(ShopeeAPIClient, '_shopee_request_once') as verify:
                wizard.action_save()
        verify.assert_not_called()
        self.assertEqual(self.store.shopee_shop_id, '91')
        self.assertEqual(self.store._shopee_ensure_token().access_token, 'synthetic-offline')
        self.assertFalse(self.store._shopee_ensure_token().refresh_token)

    def test_paste_token_blank_refresh_preserves_existing_refresh_token(self):
        """GitHub #147 (item 1): leaving refresh_token blank in the paste wizard keeps the existing one."""
        self.env.user.group_ids = [fields.Command.link(self.env.ref('base.group_no_one').id)]
        self.store.write({'shopee_shop_id': '92', 'shopee_shop_name': 'Keep Refresh Shop'})
        self.store._shopee_store_tokens({'key': 'old-access', 'refresh_token': 'keep-this-refresh'})
        with patch('odoo.addons.base.models.res_users.request', SimpleNamespace(session=SimpleNamespace(debug='1'))):
            action = self.store.action_shopee_paste_token()
            wizard = self.env[action['res_model']].with_context(
                **action['context'], shopee_data_agreed=True,
            ).create({
                'shopee_shop_id': '92', 'access_token': 'new-access', 'refresh_token': '   ',
                'verify_with_shopee': False,
            })
            wizard.action_save()
        token = self.store._shopee_ensure_token()
        self.assertEqual(token.access_token, 'new-access')
        self.assertEqual(token.refresh_token, 'keep-this-refresh')
