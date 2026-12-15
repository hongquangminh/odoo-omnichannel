# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring,duplicate-code,c-extension-no-member
"""Channel account model, security, and migration checks."""

from contextlib import nullcontext
from datetime import timedelta
from runpy import run_path
from unittest.mock import patch

from lxml import etree

from odoo import fields, modules
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests.common import TransactionCase, new_test_user

from .. import const


class TestChannelAccount(TransactionCase):
    """Regression checks for accounts and the existing store/token models."""

    def _account(self, **overrides):
        return self.env['omni.channel.account'].create({
            'channel': 'shopee', 'partner_id': 'app-a', 'partner_key': 'account-secret',
            'api_endpoint': 'test', **overrides,
        })

    def _store(self, **overrides):
        return self.env['omni.store'].create({'name': 'Test store', 'channel': 'shopee', **overrides})

    def test_manager_crud_and_user_account_access(self):
        """AC-01/02/03/18/27: the store exposes the name and account access stays manager-only."""
        manager = new_test_user(self.env, login='account-manager', groups='omni_core.group_omni_manager')
        reader = new_test_user(self.env, login='account-reader', groups='omni_core.group_omni_user')
        account = self.env['omni.channel.account'].with_user(manager).create({
            'channel': 'shopee', 'partner_id': 'app-a', 'partner_key': 'account-secret', 'api_endpoint': 'test',
        })
        self.assertEqual(account.name, 'Shopee - app-a')
        self.assertEqual(account.partner_key, 'account-secret')
        form = etree.fromstring(account.get_view(view_type='form')['arch'])
        for name in ['partner_key', 'push_partner_key']:
            self.assertEqual(form.find(f".//field[@name='{name}']").get('password'), 'True')
        stores = self._store(channel_account_id=account.id) | self._store(channel_account_id=account.id)
        self.assertEqual(account.store_count, 2)
        self.assertEqual(account.store_ids.ids, stores.ids)
        account.name = 'Renamed account'
        self.assertEqual(stores.with_user(reader).mapped('channel_account_display_name'), ['Renamed account'] * 2)
        with self.assertRaises(AccessError):
            account.with_user(reader).read(['name', 'partner_id', 'api_endpoint', 'partner_key', 'push_partner_key'])
        with self.assertRaises(AccessError):
            account.with_user(reader).search([])
        account.active = False
        self.assertFalse(account.active)
        spare = account.copy()
        spare.unlink()
        self.assertFalse(spare.exists())

    def test_company_and_channel_consistency(self):
        """AC-19: enforce isolation in searches, direct links and company changes."""
        manager = new_test_user(self.env, login='company-manager', groups='omni_core.group_omni_manager')
        other = self.env['res.company'].create({'name': 'Other test company'})
        account = self._account(company_id=other.id)
        accounts = self.env['omni.channel.account'].with_user(manager)
        self.assertFalse(accounts.search([('id', '=', account.id)]))
        with self.assertRaises(AccessError):
            account.with_user(manager).read(['name'])
        store = self._store()
        with self.assertRaises(UserError), self.cr.savepoint():
            store.channel_account_id = account
        with self.assertRaises(UserError), self.cr.savepoint():
            store.company_id = other
        with self.assertRaises(ValidationError), self.cr.savepoint():
            store.write({'channel': 'none', 'channel_account_id': self._account().id})

    def test_linked_store_rejects_legacy_credentials(self):
        account = self._account()
        store = self._store(shopee_partner_key='legacy-secret')
        store.channel_account_id = account
        for field, value in (
            ('shopee_partner_id', 'other-app'),
            ('shopee_partner_key', 'other-key'),
            ('shopee_push_partner_key', 'other-push-key'),
            ('shopee_endpoint', 'test_china'),
        ):
            with self.assertRaises(UserError), self.cr.savepoint():
                store.write({field: value})
        self.assertEqual(store.shopee_partner_key, 'legacy-secret')

    def test_store_timezone_and_language_defaults(self):
        """AC-16: use the user, selected company, then fallback defaults."""
        user = new_test_user(self.env, login='store-defaults', groups='omni_core.group_omni_manager', tz='Asia/Tokyo')
        company = self.env['res.company'].create({'name': 'Timezone test company'})
        company.partner_id.tz = 'Asia/Bangkok'
        user.company_ids = [fields.Command.link(company.id)]
        stores = self.env['omni.store'].with_user(user)
        self.assertEqual(stores.create({'name': 'User defaults', 'company_id': company.id}).shop_tz, 'Asia/Tokyo')
        user.tz = False
        store = stores.create({'name': 'Company defaults', 'company_id': company.id})
        self.assertEqual(store.shop_tz, 'Asia/Bangkok')
        self.assertEqual(store.lang_id.code, 'en_US')
        company.partner_id.tz = False
        self.assertEqual(stores.create({'name': 'UTC fallback', 'company_id': company.id}).shop_tz, 'UTC')
        lang = self.env.ref('base.lang_vi_VN').sudo()
        lang.active = True
        user.lang = lang.code
        store = stores.create({'name': 'User language', 'shop_tz': 'Asia/Seoul'})
        self.assertEqual((store.lang_id, store.shop_tz), (lang, 'Asia/Seoul'))

    def test_endpoint_validation(self):
        """AC-24: reject missing and cross-channel endpoints at the ORM."""
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self._account(api_endpoint=False)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self._account(channel='none')

    def test_reset_only_changed_accounts(self):
        """AC-04: mixed batch writes invalidate only tokens tied to changed configuration."""
        first = self._account()
        second = self._account(api_endpoint='test_china')
        stores = self._store(channel_account_id=first.id) | self._store(channel_account_id=second.id)
        tokens = self.env['omni.shopee.token'].search([('store_id', 'in', stores.ids)], order='store_id')
        expires = fields.Datetime.now() + timedelta(days=1)
        tokens.write({
            'access_token': 'fake-access', 'refresh_token': 'fake-refresh', 'token_expire_datetime': expires,
        })
        stores.shopee_auth_expire_datetime = expires
        stale_adapter = stores[0].adapter
        self.assertIn('warning', first._onchange_connection_credentials())
        (first | second).write({'api_endpoint': 'test_china'})
        self.assertEqual(tokens.mapped('access_token'), [False, 'fake-access'])
        self.assertEqual(tokens.mapped('refresh_token'), [False, 'fake-refresh'])
        self.assertEqual(tokens.mapped('token_expire_datetime'), [False, expires])
        self.assertEqual(stores.mapped('shopee_auth_expire_datetime'), [False, expires])
        with patch.object(type(stores), '_shopee_token_session', return_value=nullcontext(tokens[0])), \
                patch.object(stale_adapter, '_request_token_refresh', return_value={}) as refresh:
            self.assertFalse(stale_adapter.check_and_refresh_token(force=True))
            refresh.assert_not_called()
            self.assertFalse(stale_adapter.get_settings_value('refresh_token'))
            self.assertFalse(stale_adapter.get_settings_value('key'))
        second.write({'partner_id': 'app-a', 'partner_key': 'rotated-secret'})
        self.assertEqual(tokens[1].access_token, 'fake-access')
        second.partner_id = 'app-b'
        self.assertFalse(tokens[1].access_token)

        legacy_account = self._account(partner_id=False)
        legacy_store = self._store(channel_account_id=legacy_account.id)
        legacy_token = legacy_store._shopee_ensure_token()
        legacy_token._write_tokens({'access_token': 'existing-legacy-token'})
        legacy_account.write({'partner_id': False})
        self.assertEqual(legacy_token.access_token, 'existing-legacy-token')

    def test_reset_holds_token_refresh_lock_until_transaction_ends(self):
        account = self._account()
        store = self._store(channel_account_id=account.id)

        account.partner_id = 'replacement-app'

        self.cr.execute("""
            SELECT 1 FROM pg_locks
            WHERE pid = pg_backend_pid() AND locktype = 'advisory' AND granted
              AND classid = %s AND objid = %s AND objsubid = 2
        """, (const.TOKEN_LOCK_NAMESPACE, store.id))
        self.assertTrue(self.cr.fetchone())

    def test_credential_precedence_and_archive_guard(self):
        """AC-14/21/25: linked getters, legacy fallback, and fail-closed archive."""
        store = self._store(state='active', shopee_partner_id='legacy-app', shopee_partner_key='legacy-secret')
        self.assertEqual(store._omni_adapter_settings()['partner_id'], 'legacy-app')
        self.assertEqual(store._shopee_push_secret(), 'legacy-secret')
        account = self._account()
        store.channel_account_id = account
        self.assertEqual(store._omni_adapter_settings()['partner_id'], 'app-a')
        self.assertEqual(store._omni_adapter_settings()['api_endpoint'], 'test')
        self.assertEqual(store._omni_adapter_settings()['partner_key'], 'account-secret')
        self.assertEqual(store._shopee_push_secret(), 'account-secret')
        account.push_partner_key = 'account-push'
        self.assertEqual(store._shopee_push_secret(), 'account-push')
        with self.assertRaises(UserError), self.cr.savepoint():
            account.action_archive()
        store.state = 'inactive'
        account.action_archive()
        self.assertEqual(store._shopee_push_secret(), '')
        self.assertEqual(store._omni_adapter_settings()['partner_key'], '')

    def test_upgrade_groups_legacy_credentials_and_runs_twice(self):
        """AC-13/23: run the actual migration twice with matching, split and empty legacy credentials."""
        path = modules.get_module_path('omni_shopee') + '/migrations/20.0.1.0.4/post-channel-account.py'
        migrate = run_path(path)['migrate']
        common = {'shopee_partner_id': 'legacy-app', 'shopee_partner_key': 'legacy-secret'}
        first = self._store(**common)
        second = self._store(**common)
        split = self._store(**common, shopee_push_partner_key='legacy-push')
        draft = self._store()
        partial = self._store(shopee_partner_key='legacy-only', shopee_endpoint=False)
        linked = self._store(**common, channel_account_id=self._account().id)
        token = first._shopee_ensure_token()
        token._write_tokens({'access_token': 'existing-token'})
        before = linked.channel_account_id
        migrate(self.cr, '20.0.1.0.3')
        self.assertEqual(first.channel_account_id, second.channel_account_id)
        self.assertNotEqual(first.channel_account_id, split.channel_account_id)
        self.assertEqual(split.channel_account_id.name, 'Shopee - legacy-app #2')
        self.assertFalse(draft.channel_account_id)
        self.assertEqual(linked.channel_account_id, before)
        self.assertEqual(first._omni_adapter_settings()['partner_key'], 'legacy-secret')
        self.assertEqual(first._omni_adapter_settings()['key'], 'existing-token')
        self.assertEqual(split._shopee_push_secret(), 'legacy-push')
        self.assertEqual(partial._shopee_push_secret(), 'legacy-only')
        logs = self.env['ir.logging'].search([('name', '=', 'omni_shopee.channel_account_migration')])
        activities = split.channel_account_id.activity_ids
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs.level.upper(), 'WARNING')
        self.assertNotIn('legacy-secret', logs.message)
        self.assertEqual(len(activities), 1)
        accounts = self.env['omni.channel.account'].search([])
        migrate(self.cr, '20.0.1.0.3')
        self.assertEqual(self.env['omni.channel.account'].search([]), accounts)
        self.assertEqual(self.env['ir.logging'].search([
            ('name', '=', 'omni_shopee.channel_account_migration'),
        ]), logs)
        self.assertEqual(split.channel_account_id.activity_ids, activities)
