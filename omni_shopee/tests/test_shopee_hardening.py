# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import timedelta
from unittest.mock import Mock, patch
import requests

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase

from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, is_expired_timestamp, is_transient_error
from odoo.addons.omni_shopee.product_code import build_product_code, pick_sku, split_product_code
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeeProductCode(TransactionCase):

    def test_build_product_code(self):
        self.assertEqual(build_product_code(100, 7), '100-7')
        self.assertEqual(build_product_code(100, 0), '100-0')
        self.assertEqual(build_product_code(100), '100-0')

    def test_split_product_code_round_trip(self):
        self.assertEqual(split_product_code('100-7'), (100, 7))
        self.assertEqual(split_product_code('100-0'), (100, 0))
        self.assertEqual(split_product_code('100'), (100, 0))

    def test_split_product_code_rejects_malformed(self):
        for code in ('abc', '12-x', ''):
            with self.assertRaises(ValueError):
                split_product_code(code)

    def test_pick_sku_precedence(self):
        self.assertEqual(pick_sku({'model_sku': ' M ', 'variation_sku': 'V', 'item_sku': 'I'}), 'M')
        self.assertEqual(pick_sku({'model_sku': '', 'variation_sku': 'V', 'item_sku': 'I'}), 'V')
        self.assertEqual(pick_sku({'item_sku': 'I'}), 'I')
        self.assertEqual(pick_sku({}), '')


class TestShopeeErrorClassification(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({'name': 'Err', 'channel': 'shopee'})

    def test_is_transient_error_table(self):
        transient = [
            RetryableJobError('x'),
            requests.exceptions.Timeout(),
            requests.exceptions.ConnectionError(),
            ShopeeAPIError('op', 'error_server', 'm'),
            ShopeeAPIError('op', 'error_rate_limit', 'm'),
            ShopeeAPIError('op', 'common.error_server', 'm'),
        ]
        permanent = [
            ShopeeAPIError('op', 'error_param', 'm'),
            ShopeeAPIError('op', 'common.error_param', 'm'),
            ShopeeAPIError('op', 'error_server_x', 'm'),
            UserError('x'),
            ValueError('x'),
        ]
        for ex in transient:
            self.assertTrue(is_transient_error(ex), ex)
        for ex in permanent:
            self.assertFalse(is_transient_error(ex), ex)

    def test_a_numeric_error_code_is_classified_not_crashed_on(self):
        """Shopee sometimes answers with a numeric ``error`` (seen on get_order_detail): reading its base
        code used to raise AttributeError ('int' object has no attribute 'rpartition') and fail the job."""
        error = ShopeeAPIError('get_order_detail', 500, 'm')
        self.assertEqual(error.base_code, '500')
        self.assertFalse(is_expired_timestamp(error))
        self.assertFalse(is_transient_error(error))

    def test_get_locations_transient_error_is_retried(self):
        adapter = self.integration.with_context(job_uuid='job-err').adapter
        with patch.object(ShopeeAPIClient, 'get_warehouse_detail',
                          side_effect=ShopeeAPIError('op', 'error_server', 'busy')):
            with self.assertRaises(RetryableJobError):
                adapter.get_locations()

    def test_get_categories_transient_error_is_retried(self):
        adapter = self.integration.with_context(job_uuid='job-err').adapter
        with patch.object(ShopeeAPIClient, 'get_category',
                          side_effect=ShopeeAPIError('op', 'error_server', 'busy')):
            with self.assertRaises(RetryableJobError):
                adapter.get_categories()

    def test_get_locations_permanent_error_falls_back(self):
        with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as cm:
            with patch.object(ShopeeAPIClient, 'get_warehouse_detail',
                              side_effect=ShopeeAPIError('op', 'error_not_found', 'n/a')):
                self.assertEqual(self.integration.adapter.get_locations()[0]['id'], 'default')
        self.assertTrue(any('falling back to default warehouse' in msg for msg in cm.output))


class TestShopeeTransientRequestErrors(TransactionCase):
    """Errors that pass once the next attempt is made are retried, not left as failed jobs."""

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Clock',
            'channel': 'shopee',
            'shopee_shop_id': '1',
            'shopee_partner_id': '2',
            'shopee_partner_key': 'k',
        })
        self.integration._shopee_store_tokens({'key': 'token'})

    def _request(self, integration, error, message):
        response = Mock(status_code=200, headers={'Content-Type': 'application/json'})
        response.json.return_value = {'error': error, 'message': message, 'request_id': 'r'}
        with patch.object(ShopeeAPIClient, 'check_and_refresh_token', return_value=True), \
                patch('odoo.addons.omni_shopee.shopee_api.requests.get', return_value=response):
            return integration.adapter._shopee_request('get_order_detail', params={'order_sn_list': 'X'})

    def test_expired_timestamp_is_retried(self):
        """2026-10-06 05:51: eight order jobs failed at once on a clock drift of the server."""
        with self.assertRaises(RetryableJobError):
            self._request(self.integration.with_context(job_uuid='clock'), 'error_param', 'Timestamp is expired.')
        with self.assertRaises(UserError):
            self._request(self.integration, 'error_param', 'Timestamp is expired.')

    def test_other_parameter_errors_are_not_retried(self):
        with self.assertRaises(ShopeeAPIError):
            self._request(self.integration.with_context(job_uuid='clock'), 'error_param', 'order_sn_list is invalid')


class TestShopeeHardening(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Shopee Hardening Store',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'shopee_partner_id': '2000001',
            'shopee_partner_key': 'test_primary_partner_key',
        })
        self.integration._shopee_store_tokens({
            'refresh_token': 'old_refresh_token',
            'key': 'old_access_token',
        })

    def _job_adapter(self):
        return self.integration.with_context(job_uuid='job-hardening').adapter

    # -- Token refresh ---------------------------------------------------------

    def test_token_refresh_is_persisted_in_independent_cursor(self):
        """Shopee rotates the refresh token, so it must be committed outside the job transaction."""
        self.integration._shopee_store_tokens({
            'access_token_expiration_date': fields.Datetime.to_string(fields.Datetime.now() - timedelta(minutes=10)),
        })
        token_resp = Mock(status_code=200)
        token_resp.json.return_value = {'response': {
            'access_token': 'new_access_token',
            'refresh_token': 'new_refresh_token',
            'expire_in': 14400,
        }}

        with self.enter_registry_test_mode():
            with patch.object(self.env.registry, 'cursor', wraps=self.env.registry.cursor) as cursor_spy, \
                    patch('odoo.addons.omni_shopee.shopee_api.requests.post', return_value=token_resp):
                self.assertTrue(self.integration.adapter.check_and_refresh_token())
            cursor_spy.assert_called()

        self.integration.invalidate_recordset()
        token = self.integration._shopee_ensure_token()
        self.assertEqual(token.refresh_token, 'new_refresh_token')
        self.assertEqual(token.access_token, 'new_access_token')

    def test_token_refresh_connection_error_in_job_is_retryable(self):
        self.integration._shopee_store_tokens({
            'access_token_expiration_date': fields.Datetime.to_string(fields.Datetime.now() - timedelta(minutes=10)),
        })
        with self.enter_registry_test_mode(), \
                patch('odoo.addons.omni_shopee.shopee_api.requests.post',
                      side_effect=requests.exceptions.ConnectionError('network down')):
            with self.assertRaises(RetryableJobError):
                self._job_adapter().check_and_refresh_token()

    # -- Retryable errors must not be swallowed ---------------------------------

    def test_escrow_transient_error_is_not_swallowed(self):
        with patch.object(ShopeeAPIClient, '_shopee_request', side_effect=RetryableJobError('HTTP 503')):
            with self.assertRaises(RetryableJobError):
                self._job_adapter()._fetch_order_escrow('SN-ESCROW')

    def test_escrow_namespaced_server_error_is_retried(self):
        """Shopee prefixes some codes with a namespace ("common.error_server: Something wrong."); read as
        "escrow not available yet", two orders were imported without their vouchers."""
        with patch.object(ShopeeAPIClient, '_shopee_request',
                          side_effect=ShopeeAPIError('get_escrow_detail', 'common.error_server', 'Something wrong.')):
            with self.assertRaises(RetryableJobError):
                self._job_adapter()._fetch_order_escrow('SN-ESCROW')


class TestShopeeTokenSession(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Tok',
            'channel': 'shopee',
            'shopee_shop_id': '1',
            'shopee_partner_id': '2',
            'shopee_partner_key': 'k',
        })
        self.integration._shopee_store_tokens({
            'key': 'old_access',
            'refresh_token': 'old_refresh',
            'access_token_expiration_date': fields.Datetime.to_string(
                fields.Datetime.now() - timedelta(minutes=10)
            ),
        })

    def test_refresh_reuses_token_refreshed_elsewhere(self):
        adapter = self.integration.adapter           # in-memory: expired old token
        self.integration._shopee_store_tokens({
            'key': 'fresh_access',
            'access_token_expiration_date': fields.Datetime.to_string(
                fields.Datetime.now() + timedelta(hours=3)
            ),
        })
        with self.enter_registry_test_mode(), \
                patch('odoo.addons.omni_shopee.shopee_api.requests.post') as mock_post:
            self.assertTrue(adapter.check_and_refresh_token())
            mock_post.assert_not_called()
        self.assertEqual(adapter.get_settings_value('key'), 'fresh_access')

    def test_auth_error_forces_one_refresh_and_replays(self):
        adapter = self.integration.adapter
        with patch.object(ShopeeAPIClient, '_shopee_request_once', side_effect=[
                ShopeeAPIError('get_order_detail', 'error_auth', 'expired'), {'ok': 1}]) as once, \
                patch.object(ShopeeAPIClient, 'check_and_refresh_token') as refresh, \
                self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as cm:
            self.assertEqual(adapter._shopee_request('get_order_detail'), {'ok': 1})
        refresh.assert_called_once_with(force=True)
        self.assertEqual(once.call_count, 2)
        self.assertTrue(any('rejected the access token' in log for log in cm.output))

    def test_second_auth_error_propagates(self):
        adapter = self.integration.adapter
        err = ShopeeAPIError('get_order_detail', 'error_auth', 'expired')
        with patch.object(ShopeeAPIClient, '_shopee_request_once', side_effect=[err, err]), \
                patch.object(ShopeeAPIClient, 'check_and_refresh_token') as refresh, \
                self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as cm:
            with self.assertRaises(ShopeeAPIError):
                adapter._shopee_request('get_order_detail')
        refresh.assert_called_once_with(force=True)
        self.assertTrue(any('rejected the access token' in log for log in cm.output))


class TestShopeeWizardTokens(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Wiz',
            'channel': 'shopee',
            'shopee_partner_id': '1',
            'shopee_partner_key': 'k',
        })
        self.integration._shopee_store_tokens({
            'key': 'newer_access',
            'refresh_token': 'newer_refresh',
        })

    def test_wizard_done_keeps_newer_token(self):
        wizard = self.env['omni.shopee.auth.wizard'].create({
            'store_id': self.integration.id,
            'partner_id': '1',
            'partner_key': 'k',
            'key': 'stale_access',
            'refresh_token': 'stale_refresh',
            'shop_id': '9',
            'access_granted': True,
        })
        wizard.save_credentials()
        token = self.integration._shopee_ensure_token()
        self.assertEqual(token.access_token, 'newer_access')
        self.assertEqual(token.refresh_token, 'newer_refresh')
        self.assertEqual(self.integration.shopee_shop_id, '9')

    def test_reset_clears_tokens(self):
        wizard = self.env['omni.shopee.auth.wizard'].create({
            'store_id': self.integration.id,
            'partner_id': '1',
            'partner_key': 'k',
        })
        with self.enter_registry_test_mode():
            wizard.reset_credentials()
        token = self.integration._shopee_ensure_token()
        self.assertFalse(token.access_token)
        self.assertFalse(token.refresh_token)
        self.assertFalse(token.token_expire_datetime)
