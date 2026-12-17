# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
"""Tests for Shopee product sync, category hierarchy, and low-level API operations."""

from unittest.mock import patch
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase
from .. import const
from ..exceptions import ShopeeAPIError, ShopeeResponseFormatError
from ..shopee_api import ShopeeAPIClient


class TestShopeeProductSync(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Test Shopee Product Store',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
        })
        self.adapter = self.integration.adapter

    def test_01_product_api_operations_registered(self):
        """Verify product operations and constants are registered in const.py."""
        self.assertEqual(const.ITEM_CHUNK_SIZE, 50)
        self.assertEqual(const.ITEM_LIST_PAGE_SIZE, 100)

        for op in ('get_category', 'get_item_list', 'get_item_base_info', 'get_model_list'):
            self.assertIn(op, const.API_OPERATIONS_MAPPING)
            self.assertEqual(const.API_OPERATIONS_MAPPING[op]['api_type'], 'product')
            self.assertTrue(const.API_OPERATIONS_MAPPING[op]['url_path'].startswith('/api/v2/product/'))

    def test_02_low_level_api_methods(self):
        """Verify low-level API client methods invoke _shopee_request with correct arguments."""
        with patch.object(ShopeeAPIClient, '_shopee_request') as mock_req:
            mock_req.return_value = {}

            # get_category
            self.adapter.get_category()
            mock_req.assert_called_with('get_category', method='GET')

            # get_item_list
            self.adapter.get_item_list(offset=50, page_size=100, item_status_list=['NORMAL', 'UNLIST'])
            mock_req.assert_called_with(
                'get_item_list',
                method='GET',
                params={'offset': 50, 'page_size': 100, 'item_status': ['NORMAL', 'UNLIST']},
            )

            # get_item_base_info
            self.adapter.get_item_base_info([123, 456])
            mock_req.assert_called_with(
                'get_item_base_info',
                method='GET',
                params={'item_id_list': '123,456'},
            )

            # get_model_list
            self.adapter.get_model_list(789)
            mock_req.assert_called_with(
                'get_model_list',
                method='GET',
                params={'item_id': 789},
            )

    def test_03_get_categories_hierarchy_and_id_parent(self):
        """Verify get_categories maps category list and populates id_parent correctly."""
        with patch.object(ShopeeAPIClient, 'get_category') as mock_cat:
            mock_cat.return_value = {
                'category_list': [
                    {
                        'category_id': 100,
                        'original_category_name': 'Electronics',
                        'display_category_name': 'Thiet bi dien tu',
                        'parent_category_id': 0,
                        'has_children': True,
                    },
                    {
                        'category_id': 101,
                        'original_category_name': 'Phones',
                        'display_category_name': 'Dien thoai',
                        'parent_category_id': 100,
                        'has_children': False,
                    },
                ]
            }
            cats = self.adapter.get_categories()
            self.assertEqual(len(cats), 2)
            self.assertEqual(cats[0]['id'], '100')
            self.assertEqual(cats[0]['name'], 'Thiet bi dien tu')
            self.assertFalse(cats[0]['id_parent'])
            self.assertFalse(cats[0]['parent_id'])

            self.assertEqual(cats[1]['id'], '101')
            self.assertEqual(cats[1]['name'], 'Dien thoai')
            self.assertEqual(cats[1]['id_parent'], '100')
            self.assertEqual(cats[1]['parent_id'], '100')

    def test_04_get_categories_api_error_fallback(self):
        """Verify get_categories handles API exceptions gracefully and returns empty list."""
        with patch.object(ShopeeAPIClient, 'get_category') as mock_cat:
            mock_cat.side_effect = Exception('Shopee network timeout')
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING'):
                cats = self.adapter.get_categories()
            self.assertEqual(cats, [])

    def test_05_get_product_template_ids_pagination(self):
        """Verify get_product_template_ids paginates through multiple pages using next_offset."""
        with patch.object(ShopeeAPIClient, 'get_item_list') as mock_list:
            mock_list.side_effect = [
                {
                    'item': [{'item_id': 1001}, {'item_id': 1002}],
                    'has_next_page': True,
                    'next_offset': 2,
                },
                {
                    'item': [{'item_id': 1003}],
                    'has_next_page': False,
                    'next_offset': 3,
                },
            ]
            ids = self.adapter.get_product_template_ids()
            self.assertEqual(ids, ['1001', '1002', '1003'])
            self.assertEqual(mock_list.call_count, 2)
            mock_list.assert_any_call(offset=0, page_size=100, item_status_list=['NORMAL', 'UNLIST'])
            mock_list.assert_any_call(offset=2, page_size=100, item_status_list=['NORMAL', 'UNLIST'])

    def test_get_product_template_ids_rejects_invalid_next_offset(self):
        first_page = {'item': [{'item_id': 1}], 'has_next_page': True}
        last_page = {'item': [], 'has_next_page': False}
        cases = (
            ('repeated', [{'next_offset': 0}]),
            ('missing', [{}]),
            ('null', [{'next_offset': None}]),
            ('backward', [{'next_offset': 2}, {'next_offset': 1}]),
            ('fractional', [{'next_offset': 1.5}]),
        )
        for case, offsets in cases:
            pages = [first_page | offset_fields for offset_fields in offsets]
            with self.subTest(case=case), patch.object(
                ShopeeAPIClient, '_shopee_request', side_effect=[*pages, last_page],
            ), self.assertRaises(ShopeeResponseFormatError):
                self.adapter.get_product_template_ids()

    def test_06_get_product_template_ids_empty(self):
        """Verify get_product_template_ids handles empty item list gracefully."""
        with patch.object(ShopeeAPIClient, 'get_item_list') as mock_list:
            mock_list.return_value = {'item': [], 'has_next_page': False}
            ids = self.adapter.get_product_template_ids()
            self.assertEqual(ids, [])

    def test_07_get_product_templates_simple_product_contract(self):
        """Verify simple product contract contains barcode='' and empty variants."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info') as mock_info:
            mock_info.return_value = {
                'item_list': [
                    {
                        'item_id': 2001,
                        'item_name': 'Xe Dap The Thao',
                        'item_sku': 'SKU-BIKE-01',
                        'description': 'Mo ta xe dap',
                        'category_id': 500,
                        'image': {'image_url_list': ['https://img.shopee.vn/1.jpg']},
                        'weight': 12.5,
                        'dimension': {'package_length': 120, 'package_width': 30, 'package_height': 70},
                        'price_info': [{'original_price': 5000000.0}],
                        'has_model': False,
                    }
                ],
                'failure_list': [],
            }
            templates, failed_ids, errors = self.adapter.get_product_templates(['2001'])
            self.assertEqual(len(templates), 1)
            self.assertEqual(failed_ids, [])
            self.assertEqual(errors, [])

            tmpl = templates['2001']
            self.assertEqual(tmpl['id'], '2001')
            self.assertEqual(tmpl['name'], 'Xe Dap The Thao')
            self.assertEqual(tmpl['external_reference'], 'SKU-BIKE-01')
            self.assertEqual(tmpl['barcode'], '')  # Mandatory C1
            self.assertEqual(tmpl['price'], 5000000.0)
            self.assertEqual(tmpl['variants'], [])

    def test_08_get_product_templates_variant_tier_variation_contract(self):
        """Verify variant product parses 2-tier variations and includes all mandatory keys."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info') as mock_info, \
                patch.object(ShopeeAPIClient, 'get_model_list') as mock_model:
            mock_info.return_value = {
                'item_list': [
                    {
                        'item_id': 3001,
                        'item_name': 'Mu Bao Hiem',
                        'item_sku': 'SKU-HELMET',
                        'price_info': [{'original_price': 300000.0}],
                        'has_model': True,
                    }
                ],
            }
            mock_model.return_value = {
                'tier_variation': [
                    {'name': 'Mau sac', 'option_list': [{'option': 'Do'}, {'option': 'Den'}]},
                    {'name': 'Size', 'option_list': [{'option': 'L'}, {'option': 'XL'}]},
                ],
                'model': [
                    {
                        'model_id': 9001,
                        'model_sku': 'HELMET-RED-L',
                        'tier_index': [0, 0],
                        'price_info': [{'original_price': 320000.0}],
                    },
                    {
                        'model_id': 9002,
                        'model_sku': 'HELMET-BLACK-XL',
                        'tier_index': [1, 1],
                        'price_info': [{'original_price': 350000.0}],
                    },
                ],
            }
            templates, _failed_ids, _errors = self.adapter.get_product_templates(['3001'])
            self.assertEqual(len(templates), 1)
            tmpl = templates['3001']
            self.assertEqual(tmpl['barcode'], '')  # Mandatory C1
            self.assertEqual(len(tmpl['variants']), 2)

            v1 = tmpl['variants'][0]
            self.assertEqual(v1['id'], '3001-9001')
            self.assertEqual(v1['name'], 'Mu Bao Hiem (Do, L)')
            self.assertEqual(v1['external_reference'], 'HELMET-RED-L')
            self.assertEqual(v1['barcode'], '')  # Mandatory C1
            self.assertEqual(v1['ext_product_template_id'], '3001')  # Mandatory C1
            self.assertEqual(v1['price'], 320000.0)
            self.assertEqual(v1['attribute_value_ids'],
                             ['shopee-attr-value-mau sac-do', 'shopee-attr-value-size-l'])

    def test_09_get_product_templates_chunking_over_50(self):
        """Verify input template_ids > 50 are chunked into 50-item batches."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info') as mock_info:
            mock_info.return_value = {'item_list': [], 'failure_list': []}
            input_ids = [str(1000 + i) for i in range(75)]
            self.adapter.get_product_templates(input_ids)
            self.assertEqual(mock_info.call_count, 2)
            first_chunk = mock_info.call_args_list[0][0][0]
            second_chunk = mock_info.call_args_list[1][0][0]
            self.assertEqual(len(first_chunk), 50)
            self.assertEqual(len(second_chunk), 25)

    def test_10_get_product_templates_partial_failure_isolation(self):
        """Verify failure_list entries are recorded in failed_ids without breaking healthy items."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info') as mock_info:
            mock_info.return_value = {
                'item_list': [
                    {'item_id': 4001, 'item_name': 'Good Item', 'has_model': False}
                ],
                'failure_list': [
                    {'item_id': 4002, 'failed_reason': 'Item is banned or deleted'}
                ],
            }
            templates, failed_ids, errors = self.adapter.get_product_templates(['4001', '4002'])
            self.assertIn('4001', templates)
            self.assertIn('4002', failed_ids)
            self.assertTrue(any('Item is banned or deleted' in err for err in errors))

    def test_11_get_product_templates_transient_error_retry(self):
        """Verify transient server or network errors trigger raise_transient_error."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info') as mock_info:
            mock_info.side_effect = ShopeeAPIError('get_item_base_info', 'error_server', 'Gateway timeout')
            with self.assertRaises(UserError):
                self.adapter.get_product_templates(['5001'])

    def test_12_import_external_product_auto_mapping_by_sku(self):
        """Verify _import_external_product maps Odoo product by matching default_code (SKU)."""
        odoo_product = self.env['product.product'].create({
            'name': 'Existing Odoo Bike',
            'default_code': 'SKU-EXISTING-01',
        })

        mock_template = {
            'id': '8888',
            'name': 'Existing Odoo Bike',
            'sku': 'SKU-EXISTING-01',
            'external_reference': 'SKU-EXISTING-01',
            'barcode': '',
            'price': 100.0,
            'weight': 0.0,
        }

        with patch.object(ShopeeAPIClient, 'get_product_for_import', return_value=(mock_template, [], [], [])):
            ext_tmpls, _ext_vars, errors, failed_ids = self.integration._import_external_product(['8888'])

            self.assertEqual(len(ext_tmpls), 1)
            self.assertEqual(ext_tmpls.code, '8888')
            self.assertEqual(errors, [])
            self.assertEqual(failed_ids, [])

            mapping = self.env['omni.external.mapping'].search([
                ('store_id', '=', self.integration.id),
                ('res_model', '=', 'product.template'),
                ('code', '=', '8888'),
            ])
            self.assertTrue(mapping)
            self.assertEqual(mapping.res_id, odoo_product.product_tmpl_id.id)

    def test_13_get_product_templates_model_list_transient_error(self):
        """Verify transient error in get_model_list triggers raise_transient_error."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info') as mock_info, \
                patch.object(ShopeeAPIClient, 'get_model_list') as mock_model:
            mock_info.return_value = {
                'item_list': [
                    {'item_id': 6001, 'item_name': 'Multi-model Bike', 'has_model': True}
                ],
                'failure_list': [],
            }
            mock_model.side_effect = ShopeeAPIError('get_model_list', 'error_server', 'Gateway timeout')
            with self.assertRaises(UserError):
                self.adapter.get_product_templates(['6001'])

    def test_14_get_item_list_repeats_item_status_on_the_wire(self):
        """F3: Shopee rejects item_status_list; item_status must be a repeated query key."""
        with patch('odoo.addons.omni_shopee.shopee_api.requests.get') as mock_get, \
                patch.object(ShopeeAPIClient, 'check_and_refresh_token'):
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {
                'error': '', 'message': '', 'response': {'item': [], 'has_next_page': False}}
            mock_get.return_value.raise_for_status.return_value = None
            self.adapter.get_item_list(offset=0, page_size=100, item_status_list=['NORMAL', 'UNLIST'])
            params = mock_get.call_args[1]['params']
            self.assertEqual(params.get('item_status'), ['NORMAL', 'UNLIST'])
            self.assertNotIn('item_status_list', params)

    def test_15_import_variant_item_does_not_crash(self):
        """F4: importing an item with models must not raise TypeError in the import wizard."""
        odoo_product = self.env['product.product'].create({
            'name': 'Helmet Red L', 'default_code': 'HELMET-RED-L'})
        mock_template = {
            'id': '3001', 'name': 'Mu Bao Hiem', 'external_reference': 'SKU-HELMET',
            'price': 300000.0, 'weight': 0.0,
        }
        mock_variants = [{
            'id': '3001-9001', 'name': 'Mu Bao Hiem (Do, L)',
            'external_reference': 'HELMET-RED-L', 'price': 320000.0,
            'attribute_value_ids': [],
        }]
        with patch.object(
            ShopeeAPIClient, 'get_product_for_import', return_value=(mock_template, mock_variants, [], [])
        ):
            _ext_tmpls, ext_vars, errors, _failed = self.integration._import_external_product(
                ['3001'], raise_error=False)
        self.assertNotIn('unhashable', ' '.join(errors))
        self.assertEqual(ext_vars.code, '3001-9001')
        self.assertTrue(odoo_product)

    def test_16_model_list_permanent_error_fails_the_item(self):
        """F5: a permanent get_model_list error must not import the item as a simple product."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info') as mock_info, \
                patch.object(ShopeeAPIClient, 'get_model_list') as mock_model:
            mock_info.return_value = {
                'item_list': [{'item_id': 7001, 'item_name': 'Bike', 'has_model': True}],
                'failure_list': [],
            }
            mock_model.side_effect = ShopeeAPIError('get_model_list', 'error_param', 'Invalid item')
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING'):
                templates, failed_ids, errors = self.adapter.get_product_templates(['7001'])
        self.assertNotIn('7001', templates)
        self.assertIn('7001', failed_ids)
        self.assertTrue(any('7001' in e for e in errors))
