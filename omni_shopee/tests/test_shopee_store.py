# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods,invalid-name
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import timedelta
from unittest.mock import Mock, patch
import psycopg2.errors
from psycopg2 import IntegrityError

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.service.model import call_kw
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger

from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.omni_core.tests.common import OmniCase, create_store_without_default_products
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

        # Outside job: surfaces as UserError with no "Retrying..." wording
        with self.assertRaises(UserError) as cm:
            self.shopee_store._omni_reraise_if_transient(err)
        self.assertNotIn("Retrying...", str(cm.exception))

    def test_shopee_token_session_updates_token(self):
        # Create store on independent committed cursor so token session cursor can see it
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store = create_store_without_default_products(setup_env, {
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
        self.assertEqual(token.access_token, 'SESSION_ACC_TOKEN')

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

    def test_ordinary_user_can_run_job_and_adapter_fetches_keys(self):
        """User in omni user group (not manager) can run an import job:
        adapter reads keys via _omni_adapter_settings.
        """
        adapter = self.shopee_store.with_user(self.user_a).adapter
        self.assertEqual(adapter.get_settings_value('partner_id'), '2001')
        self.assertEqual(adapter.get_settings_value('partner_key'), 'KEY_2001')

    def test_token_refresh_in_user_job_persists_across_rollback(self):
        """Token expired in normal user job refreshes via _shopee_token_session;
        new token persists when job rolls back.
        """
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        user = new_test_user(
            setup_env,
            login='job_worker_user_test_unique',
            groups='omni_core.group_omni_user',
            company_id=self.company.id,
            company_ids=[self.company.id],
        )
        store = create_store_without_default_products(setup_env, {
            'name': 'Shopee Rollback Job Store',
            'channel': 'shopee',
            'company_id': self.company.id,
            'shopee_shop_id': '55667788',
            'shopee_partner_id': '2001',
            'shopee_partner_key': 'KEY_2001',
        })
        store._shopee_store_tokens({
            'key': 'INITIAL_ACCESS',
            'refresh_token': 'INITIAL_REFRESH',
            'access_token_expiration_date': fields.Datetime.to_string(fields.Datetime.now() - timedelta(minutes=10)),
        })
        setup_cr.commit()
        store_id = store.id
        user_id = user.id

        def cleanup_committed():
            clean_cr = self.registry.cursor()
            self.addCleanup(clean_cr.close)
            clean_env = self.env(cr=clean_cr)
            s = clean_env['omni.store'].browse(store_id)
            if s.exists():
                s.unlink()
            u = clean_env['res.users'].browse(user_id)
            if u.exists():
                u.unlink()
            clean_cr.commit()
        self.addCleanup(cleanup_committed)

        token_resp = Mock(status_code=200)
        token_resp.json.return_value = {'response': {
            'access_token': 'NEW_COMMITTED_ACCESS',
            'refresh_token': 'NEW_COMMITTED_REFRESH',
            'expire_in': 14400,
        }}

        job_cr = self.registry.cursor()
        self.addCleanup(job_cr.close)
        job_env = self.env(cr=job_cr, user=user_id, context=dict(self.env.context, job_uuid='job-rollback-test'))
        job_store = job_env['omni.store'].browse(store_id)

        try:
            with job_cr.savepoint():
                job_store._omni_write_checkpoint({
                    'last_receive_orders_datetime': fields.Datetime.now(),
                })
                with patch('odoo.addons.omni_shopee.shopee_api.requests.post', return_value=token_resp):
                    job_store.adapter.check_and_refresh_token(force=True)
                raise ValueError('Simulated job failure after token rotation')
        except ValueError:
            job_cr.rollback()

        verify_cr = self.registry.cursor()
        self.addCleanup(verify_cr.close)
        verify_env = self.env(cr=verify_cr)
        token = verify_env['omni.shopee.token'].sudo().search([('store_id', '=', store_id)], limit=1)
        store_verify = verify_env['omni.store'].browse(store_id)

        self.assertEqual(token.access_token, 'NEW_COMMITTED_ACCESS')
        self.assertEqual(token.refresh_token, 'NEW_COMMITTED_REFRESH')
        self.assertFalse(store_verify.last_receive_orders_datetime)

    def test_two_cursor_checkpoint_lock_does_not_block_token_session(self):
        """Cursor 1 holds uncommitted lock on omni.store; cursor 2 refreshes token without lock contention."""
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store = create_store_without_default_products(setup_env, {
            'name': 'Shopee Two Cursor Store',
            'channel': 'shopee',
            'company_id': self.company.id,
            'shopee_shop_id': '99112233',
            'shopee_partner_id': '2001',
            'shopee_partner_key': 'KEY_2001',
        })
        store._shopee_store_tokens({'key': 'OLD_TOKEN', 'refresh_token': 'OLD_REFRESH'})
        setup_cr.commit()
        store_id = store.id

        def cleanup_two_cursor_store():
            clean_cr = self.registry.cursor()
            self.addCleanup(clean_cr.close)
            clean_env = self.env(cr=clean_cr)
            s = clean_env['omni.store'].browse(store_id)
            if s.exists():
                s.unlink()
                clean_cr.commit()
        self.addCleanup(cleanup_two_cursor_store)

        token_resp = Mock(status_code=200)
        token_resp.json.return_value = {'response': {
            'access_token': 'ROTATED_TWO_CR_ACCESS',
            'refresh_token': 'ROTATED_TWO_CR_REFRESH',
            'expire_in': 14400,
        }}

        # Cursor 1 (job) updates store checkpoint and flushes (holds row lock on omni.store)
        cr1 = self.registry.cursor()
        self.addCleanup(cr1.close)
        env1 = self.env(cr=cr1)
        store1 = env1['omni.store'].browse(store_id)

        try:
            with cr1.savepoint():
                store1._omni_write_checkpoint({
                    'last_receive_orders_datetime': fields.Datetime.now(),
                })
                env1.flush_all()

                # Refresh token via token session (cursor 2) while cursor 1 holds store lock
                with patch('odoo.addons.omni_shopee.shopee_api.requests.post', return_value=token_resp):
                    store1.adapter.check_and_refresh_token(force=True)

                # Cursor 1 aborts
                raise RuntimeError('Rollback cursor 1')
        except RuntimeError:
            cr1.rollback()

        # Verify on cursor 3: token was updated and committed, store checkpoint was rolled back
        cr3 = self.registry.cursor()
        self.addCleanup(cr3.close)
        env3 = self.env(cr=cr3)
        store3 = env3['omni.store'].browse(store_id)
        token3 = env3['omni.shopee.token'].sudo().search([('store_id', '=', store_id)], limit=1)

        self.assertFalse(store3.last_receive_orders_datetime)
        self.assertEqual(token3.access_token, 'ROTATED_TWO_CR_ACCESS')
        self.assertEqual(token3.refresh_token, 'ROTATED_TWO_CR_REFRESH')

    def test_cross_company_token_session_forbidden(self):
        """User of Company B calling _shopee_token_session on store of Company A gets AccessError."""
        with patch('odoo.addons.omni_shopee.shopee_api.requests.post') as mock_post:
            with self.assertRaises(AccessError):
                with self.shopee_store.with_user(self.user_b)._shopee_token_session():
                    pass
            mock_post.assert_not_called()

    def test_wizard_company_isolation(self):
        """Shopee auth wizard is isolated to the store's company."""
        wizard = self.env['omni.shopee.auth.wizard'].create({
            'store_id': self.shopee_store.id,
        })
        self.assert_company_isolated(wizard, user=self.manager_b)
