# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods,invalid-name
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from unittest.mock import patch
import psycopg2.errors
from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, ValidationError
from odoo.service.model import call_kw
from odoo.tools import mute_logger

from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.omni_core.tests.common import OmniCase
from odoo.addons.omni_shopee.exceptions import ShopeeAPIError
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeeStore(OmniCase):

    def setUp(self):
        super().setUp()
        if hasattr(self, 'fake_adapter_patcher'):
            self.fake_adapter_patcher.stop()
        self.shopee_store = self.env['omni.store'].create({
            'name': 'Shopee Store A',
            'channel': 'shopee',
            'company_id': self.company.id,
            'shopee_shop_id': '11223344',
            'shopee_partner_id': '2001',
            'shopee_partner_key': 'KEY_2001',
            'shopee_push_partner_key': 'PUSH_KEY_2001',
            'shopee_shop_name': 'Shop A',
            'shopee_endpoint': 'production_singapore',
        })

    def test_shopee_store_channel_and_adapter_class(self):
        self.assertEqual(self.shopee_store.channel, 'shopee')
        self.assertIs(self.shopee_store._omni_adapter_class(), ShopeeAPIClient)
        adapter = self.shopee_store._omni_get_adapter()
        self.assertIsInstance(adapter, ShopeeAPIClient)

    def test_shopee_token_created_and_company_isolated(self):
        token = self.env['omni.shopee.token'].sudo().search([('store_id', '=', self.shopee_store.id)], limit=1)
        self.assertTrue(token, 'Token record must be created for the shopee store')
        # Manager A of Company A can read token
        token_read = token.with_user(self.manager_a).read(['access_token'])
        self.assertTrue(isinstance(token_read, list))

        # Manager B in Company B cannot read Company A's token
        self.assert_company_isolated(token, user=self.manager_b)

    def test_shopee_token_acl_for_normal_users(self):
        token = self.env['omni.shopee.token'].sudo().search([('store_id', '=', self.shopee_store.id)], limit=1)

        # Normal User A in Company A (omni user group, not manager) gets AccessError on read and search_read
        with self.assertRaises(AccessError):
            token.with_user(self.user_a).read(['access_token'])
        with self.assertRaises(AccessError):
            token.with_user(self.user_a).search_read([('id', '=', token.id)])

        # Normal User B in Company B gets AccessError
        with self.assertRaises(AccessError):
            token.with_user(self.user_b).read(['access_token'])

    def test_shopee_shop_id_unique_constraint(self):
        expected_errors = (IntegrityError, psycopg2.errors.UniqueViolation, ValidationError)
        with mute_logger('odoo.sql_db'), self.assertRaises(expected_errors):
            with self.env.cr.savepoint():
                self.env['omni.store'].create({
                    'name': 'Duplicate Shopee Store',
                    'channel': 'shopee',
                    'company_id': self.company.id,
                    'shopee_shop_id': '11223344',
                })
                self.env['omni.store'].flush_model()

    def test_shopee_token_cascade_delete(self):
        token = self.env['omni.shopee.token'].sudo().search([('store_id', '=', self.shopee_store.id)], limit=1)
        token_id = token.id
        self.shopee_store.unlink()
        remaining = self.env['omni.shopee.token'].sudo().search([('id', '=', token_id)])
        self.assertFalse(remaining, 'Deleting store must cascade delete its token')

    def test_shopee_adapter_settings_and_token_storage(self):
        self.shopee_store._shopee_store_tokens({
            'key': 'ACC_TOK_1',
            'refresh_token': 'REF_TOK_1',
            'access_token_expiration_date': '2026-12-01 12:00:00',
        })
        settings = self.shopee_store._omni_adapter_settings()
        self.assertEqual(settings['partner_id'], '2001')
        self.assertEqual(settings['partner_key'], 'KEY_2001')
        self.assertEqual(settings['push_partner_key'], 'PUSH_KEY_2001')
        self.assertEqual(settings['shop_id'], '11223344')
        self.assertEqual(settings['key'], 'ACC_TOK_1')
        self.assertEqual(settings['refresh_token'], 'REF_TOK_1')
        self.assertEqual(settings['access_token_expiration_date'], '2026-12-01 12:00:00')

    def test_shopee_store_tokens_delegates_to_token_write_tokens(self):
        token = self.shopee_store._shopee_ensure_token()
        with patch.object(type(token), '_write_tokens', wraps=token._write_tokens) as mock_write:
            self.shopee_store._shopee_store_tokens({
                'key': 'ACC_TOK_DELEGATED',
                'refresh_token': 'REF_TOK_DELEGATED',
            })
            mock_write.assert_called_once_with({
                'key': 'ACC_TOK_DELEGATED',
                'refresh_token': 'REF_TOK_DELEGATED',
            })
        self.assertEqual(token.access_token, 'ACC_TOK_DELEGATED')
        self.assertEqual(token.refresh_token, 'REF_TOK_DELEGATED')

    def test_shopee_reraise_if_transient_job_boundary(self):
        err = ShopeeAPIError('get_order_detail', 'error_server', 'Shopee busy')
        # Inside job: RetryableJobError
        with self.assertRaises(RetryableJobError):
            self.shopee_store.with_context(job_uuid='job-uuid-abc')._omni_reraise_if_transient(err)

        # Outside job: re-raised unchanged as ShopeeAPIError
        with self.assertRaises(ShopeeAPIError):
            self.shopee_store._omni_reraise_if_transient(err)

    def test_shopee_token_session_updates_token(self):
        # Create store on independent committed cursor so token session cursor can see it
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store = setup_env['omni.store'].create({
            'name': 'Shopee Token Session Store',
            'channel': 'shopee',
            'company_id': self.company.id,
            'shopee_shop_id': '88889999',
        })
        setup_cr.commit()
        store_id = store.id

        def cleanup_committed_store():
            clean_cr = self.registry.cursor()
            self.addCleanup(clean_cr.close)
            clean_env = self.env(cr=clean_cr)
            clean_store = clean_env['omni.store'].browse(store_id)
            if clean_store.exists():
                clean_store.unlink()
                clean_cr.commit()
        self.addCleanup(cleanup_committed_store)

        with store._shopee_token_session() as token_rec:
            token_rec._write_tokens({
                'key': 'SESSION_ACC_TOKEN',
                'refresh_token': 'SESSION_REF_TOKEN',
                'access_token_expiration_date': '2026-12-05 08:00:00',
            })

        verify_cr = self.registry.cursor()
        self.addCleanup(verify_cr.close)
        verify_env = self.env(cr=verify_cr)
        token = verify_env['omni.shopee.token'].sudo().search([('store_id', '=', store_id)], limit=1)
        self.assertEqual(token.access_token, 'SESSION_ACC_TOKEN')
        self.assertEqual(token.refresh_token, 'SESSION_REF_TOKEN')
        self.assertEqual(token._get_settings_value('key'), 'SESSION_ACC_TOKEN')

    def test_shopee_reraise_if_transient_preserves_retryable_job_error(self):
        orig = RetryableJobError("Shopee delay", seconds=300, ignore_retry=True)
        # Inside job: preserved unchanged
        with self.assertRaises(RetryableJobError) as cm:
            self.shopee_store.with_context(job_uuid="test-uuid")._omni_reraise_if_transient(orig)
        self.assertIs(cm.exception, orig)
        self.assertEqual(cm.exception.seconds, 300)
        self.assertTrue(cm.exception.ignore_retry)

        # Outside job: preserved unchanged
        with self.assertRaises(RetryableJobError) as cm:
            self.shopee_store._omni_reraise_if_transient(orig)
        self.assertIs(cm.exception, orig)
        self.assertEqual(cm.exception.seconds, 300)
        self.assertTrue(cm.exception.ignore_retry)

    def test_ordinary_user_cannot_read_or_write_shopee_secrets_or_call_shims_rpc(self):
        # 1. get_settings_value and set_settings_value do not exist as public methods
        self.assertFalse(hasattr(self.env['omni.store'], 'get_settings_value'))
        self.assertFalse(hasattr(self.env['omni.store'], 'set_settings_value'))
        self.assertFalse(hasattr(self.env['omni.shopee.token'], 'get_settings_value'))
        self.assertFalse(hasattr(self.env['omni.shopee.token'], 'set_settings_value'))

        # 1b. get_settings_value cannot be called over RPC
        with self.assertRaises(AttributeError):
            call_kw(
                self.env['omni.store'].with_user(self.user_a),
                'get_settings_value',
                [[self.shopee_store.id], 'partner_key'],
                {},
            )

        # 2. _shopee_ensure_token is private and cannot be called over RPC
        with self.assertRaises(AccessError):
            call_kw(
                self.env['omni.store'].with_user(self.user_a),
                '_shopee_ensure_token',
                [[self.shopee_store.id]],
                {},
            )

        # 3. Store sensitive fields are restricted to omni manager (reading raises AccessError)
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.user_a).read(['shopee_partner_key'])
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.user_a).read(['shopee_partner_id'])
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.user_a).read(['shopee_push_partner_key'])

        # Ordinary user can read non-sensitive store fields
        store_user_read = self.shopee_store.with_user(self.user_a).read(['name'])[0]
        self.assertEqual(store_user_read.get('name'), self.shopee_store.name)

        # 4. Ordinary user cannot read omni.shopee.token
        token = self.env['omni.shopee.token'].sudo().search([('store_id', '=', self.shopee_store.id)], limit=1)
        with self.assertRaises(AccessError):
            token.with_user(self.user_a).read(['access_token', 'refresh_token'])

        # 5. Ordinary user cannot alter shopee_shop_id or store configuration
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.user_a).write({'shopee_shop_id': '999999'})
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.user_a).write({'shopee_partner_key': 'HACKED'})
