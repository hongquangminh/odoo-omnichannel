# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from unittest.mock import Mock, patch
import requests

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
