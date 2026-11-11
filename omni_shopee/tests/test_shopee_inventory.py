# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
"""Tests for Shopee inventory operations and warehouse integration."""

from unittest.mock import patch
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase
from .. import const
from ..exceptions import ShopeeAPIError
from ..shopee_api import ShopeeAPIClient


class TestShopeeInventory(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Test Shopee Store',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
        })
        self.adapter = self.integration.adapter

    def test_01_api_operations_registered(self):
        """Verify warehouse and stock endpoints are properly registered in const.py."""
        self.assertIn('get_warehouse_detail', const.API_OPERATIONS_MAPPING)
        self.assertEqual(
            const.API_OPERATIONS_MAPPING['get_warehouse_detail'],
            {'url_path': '/api/v2/shop/get_warehouse_detail', 'api_type': 'shop'},
        )
        self.assertIn('update_stock', const.API_OPERATIONS_MAPPING)
        self.assertEqual(
            const.API_OPERATIONS_MAPPING['update_stock'],
            {'url_path': '/api/v2/product/update_stock', 'api_type': 'product'},
        )
        self.assertEqual(const.DEFAULT_LOCATION_ID, 'default')
        self.assertEqual(const.STOCK_CHUNK_SIZE, 50)

    def test_02_get_warehouse_detail_api(self):
        """Verify get_warehouse_detail invokes GET /api/v2/shop/get_warehouse_detail."""
        with patch.object(ShopeeAPIClient, '_shopee_request') as mock_request:
            mock_request.return_value = {
                'warehouse_list': [{'location_id': 'WH01', 'warehouse_name': 'Main WH'}]
            }
            res = self.adapter.get_warehouse_detail()
            mock_request.assert_called_once_with('get_warehouse_detail', method='GET')
            self.assertEqual(res['warehouse_list'][0]['location_id'], 'WH01')

    def test_03_update_stock_api(self):
        """Verify update_stock serializes item_id and stock_list to POST /api/v2/product/update_stock."""
        with patch.object(ShopeeAPIClient, '_shopee_request') as mock_request:
            mock_request.return_value = {'success_stock': []}
            stock_list = [{'model_id': 0, 'normal_stock': 15}]
            self.adapter.update_stock(123456, stock_list)
            mock_request.assert_called_once_with(
                'update_stock',
                method='POST',
                body={'item_id': 123456, 'stock_list': stock_list},
            )

    def test_04_get_locations_multi_warehouse(self):
        """Verify get_locations parses Shopee multi-warehouse list into framework location dicts."""
        with patch.object(ShopeeAPIClient, 'get_warehouse_detail') as mock_wh:
            mock_wh.return_value = {
                'warehouse_list': [
                    {'location_id': 'WH_NORTH_01', 'warehouse_name': 'Kho Ha Noi'},
                    {'location_id': 'WH_SOUTH_01', 'warehouse_name': 'Kho TP HCM'},
                ]
            }
            locations = self.adapter.get_locations()
            self.assertEqual(len(locations), 2)
            self.assertEqual(locations[0], {'id': 'WH_NORTH_01', 'name': 'Kho Ha Noi'})
            self.assertEqual(locations[1], {'id': 'WH_SOUTH_01', 'name': 'Kho TP HCM'})

    def test_05_get_locations_single_warehouse_fallback(self):
        """Verify get_locations falls back to default warehouse if warehouse_list is empty."""
        with patch.object(ShopeeAPIClient, 'get_warehouse_detail') as mock_wh:
            mock_wh.return_value = {'warehouse_list': []}
            locations = self.adapter.get_locations()
            self.assertEqual(locations, [{'id': 'default', 'name': 'Shopee Default Warehouse'}])

    def test_06_get_locations_api_error_fallback(self):
        """Verify get_locations falls back gracefully to default warehouse if API raises an error."""
        with patch.object(ShopeeAPIClient, 'get_warehouse_detail') as mock_wh:
            mock_wh.side_effect = ShopeeAPIError('get_warehouse_detail', 'error_not_found', 'Feature not supported')
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING'):
                locations = self.adapter.get_locations()
            self.assertEqual(locations, [{'id': 'default', 'name': 'Shopee Default Warehouse'}])

    def test_07_export_inventory_simple_product(self):
        """Verify export_inventory correctly handles simple product and omits default location_id."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': [{'model_id': 0, 'normal_stock': 20}]}
            inventory = {
                '123456': [
                    {'qty': 20.0, 'external_reference': 'SKU-SIMPLE', 'external_location_id': 'default'},
                ]
            }
            results = self.adapter.export_inventory(inventory)
            self.assertEqual(len(results), 1)
            ext_code, success_data, err_msg = results[0]
            self.assertEqual(ext_code, '123456')
            self.assertTrue(success_data)
            self.assertEqual(err_msg, '')
            mock_update.assert_called_once_with(
                123456,
                [{'model_id': 0, 'normal_stock': 20}],
            )

    def test_08_export_inventory_variants_grouped(self):
        """Verify export_inventory groups multiple variants of same item into 1 API call."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': []}
            inventory = {
                '1000-1': [{'qty': 10.0, 'external_reference': 'VAR-1', 'external_location_id': 'default'}],
                '1000-2': [{'qty': 15.0, 'external_reference': 'VAR-2', 'external_location_id': 'default'}],
            }
            results = self.adapter.export_inventory(inventory)
            self.assertEqual(len(results), 2)
            mock_update.assert_called_once_with(
                1000,
                [
                    {'model_id': 1, 'normal_stock': 10},
                    {'model_id': 2, 'normal_stock': 15},
                ],
            )

    def test_09_export_inventory_negative_and_float_stock(self):
        """Verify negative stock is clamped to 0 and float quantities are truncated to int."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': []}
            inventory = {
                '2000': [{'qty': -5.5, 'external_reference': 'NEG', 'external_location_id': 'default'}],
                '3000': [{'qty': 8.9, 'external_reference': 'FLT', 'external_location_id': 'default'}],
            }
            self.adapter.export_inventory(inventory)
            mock_update.assert_any_call(2000, [{'model_id': 0, 'normal_stock': 0}])
            mock_update.assert_any_call(3000, [{'model_id': 0, 'normal_stock': 8}])

    def test_10_export_inventory_multi_warehouse_location_id(self):
        """Verify non-default external_location_id is included in the stock_list payload."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': []}
            inventory = {
                '4000': [{'qty': 30.0, 'external_reference': 'SBS', 'external_location_id': 'WH_SBS_VN'}],
            }
            self.adapter.export_inventory(inventory)
            mock_update.assert_called_once_with(
                4000,
                [{'model_id': 0, 'normal_stock': 30, 'location_id': 'WH_SBS_VN'}],
            )

    def test_11_export_inventory_chunking_over_50_models(self):
        """Verify items with >50 models are chunked into batches of 50."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': []}
            inventory = {}
            for i in range(1, 75):
                inventory[f'5000-{i}'] = [{
                    'qty': 1.0,
                    'external_reference': f'M-{i}',
                    'external_location_id': 'default',
                }]
            results = self.adapter.export_inventory(inventory)
            self.assertEqual(len(results), 74)
            self.assertEqual(mock_update.call_count, 2)
            first_call_stock_list = mock_update.call_args_list[0][0][1]
            second_call_stock_list = mock_update.call_args_list[1][0][1]
            self.assertEqual(len(first_call_stock_list), 50)
            self.assertEqual(len(second_call_stock_list), 24)

    def test_12_export_inventory_api_exception_return_contract(self):
        """Verify API exceptions return (external_code, False, error_msg) 3-tuple."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.side_effect = ShopeeAPIError('update_stock', 'error_item_not_found', 'Item not found')
            inventory = {
                '6000-1': [{'qty': 5.0, 'external_reference': 'VAR-E1', 'external_location_id': 'default'}],
            }
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='ERROR'):
                results = self.adapter.export_inventory(inventory)
            self.assertEqual(len(results), 1)
            ext_code, success_data, err_msg = results[0]
            self.assertEqual(ext_code, '6000-1')
            self.assertFalse(success_data)
            self.assertTrue('error_item_not_found' in err_msg or 'Item not found' in err_msg)

    def test_13_export_inventory_failure_stock_handling(self):
        """Verify failure_stock entries in API response are mapped to failure 3-tuples."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {
                'success_stock': [{'model_id': 10, 'normal_stock': 5}],
                'failure_stock': [{'model_id': 20, 'failed_reason': 'Promotion stock locked'}],
            }
            inventory = {
                '7000-10': [{'qty': 5.0, 'external_reference': 'VAR-OK', 'external_location_id': 'default'}],
                '7000-20': [{'qty': 10.0, 'external_reference': 'VAR-LOCK', 'external_location_id': 'default'}],
            }
            results = self.adapter.export_inventory(inventory)
            self.assertEqual(len(results), 2)
            res_dict = {r[0]: (r[1], r[2]) for r in results}
            self.assertTrue(res_dict['7000-10'][0])
            self.assertEqual(res_dict['7000-10'][1], '')
            self.assertFalse(res_dict['7000-20'][0])
            self.assertEqual(res_dict['7000-20'][1], 'Promotion stock locked')

    def test_14_export_inventory_malformed_external_code(self):
        """Verify malformed non-integer external_code does not crash and returns failure tuple."""
        with patch.object(ShopeeAPIClient, 'update_stock'):
            inventory = {
                'INVALID_CODE': [{'qty': 10.0, 'external_reference': 'BAD', 'external_location_id': 'default'}],
            }
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='ERROR'):
                results = self.adapter.export_inventory(inventory)
            self.assertEqual(len(results), 1)
            ext_code, success_data, err_msg = results[0]
            self.assertEqual(ext_code, 'INVALID_CODE')
            self.assertFalse(success_data)
            self.assertIn('Invalid external_code format', err_msg)

    def test_15_export_inventory_deduplicates_multi_location_results(self):
        """Verify each external_code produces exactly one result entry even with multiple locations."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': [{'model_id': 0, 'normal_stock': 10}]}
            inventory = {
                '8000': [
                    {'qty': 10.0, 'external_reference': 'LOC1', 'external_location_id': 'WH_A'},
                    {'qty': 20.0, 'external_reference': 'LOC2', 'external_location_id': 'WH_B'},
                ],
            }
            results = self.adapter.export_inventory(inventory)
            self.assertEqual(len(results), 1)
            ext_code, success_data, err_msg = results[0]
            self.assertEqual(ext_code, '8000')
            self.assertTrue(success_data)
            self.assertEqual(err_msg, '')

    def test_16_export_inventory_promotion_collision_non_blocking(self):
        """Verify promotion reserved stock error logs a warning and yields non-blocking result."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.side_effect = ShopeeAPIError(
                'update_stock',
                'error_param',
                'normal_stock cannot be less than promotion reserved_stock',
            )
            inventory = {
                '6000': [{'qty': 2.0, 'external_reference': 'PROMO', 'external_location_id': 'default'}],
            }
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING'):
                results = self.adapter.export_inventory(inventory)
            self.assertEqual(len(results), 1)
            ext_code, success_data, err_msg = results[0]
            self.assertEqual(ext_code, '6000')
            self.assertTrue(success_data)
            self.assertIn('promotion', str(success_data))
            self.assertEqual(err_msg, '')

    def test_17_export_inventory_transient_error_retry(self):
        """Verify transient server or network error triggers raise_transient_error."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.side_effect = ShopeeAPIError('update_stock', 'error_server', 'Shopee Gateway Timeout')
            inventory = {
                '7000': [{'qty': 10.0, 'external_reference': 'TIMEOUT', 'external_location_id': 'default'}],
            }
            with self.assertRaises(UserError):
                self.adapter.export_inventory(inventory)
