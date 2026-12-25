# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
"""Tests for Shopee product sync, category hierarchy, and low-level API operations."""

from unittest.mock import patch
from odoo.tests.common import TransactionCase
from .. import const
from ..exceptions import ShopeeResponseFormatError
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

        for op in ('get_item_list', 'get_item_base_info', 'get_model_list'):
            self.assertIn(op, const.API_OPERATIONS_MAPPING)
            self.assertEqual(const.API_OPERATIONS_MAPPING[op]['api_type'], 'product')
            self.assertTrue(const.API_OPERATIONS_MAPPING[op]['url_path'].startswith('/api/v2/product/'))

    def test_02_low_level_api_methods(self):
        """Verify low-level API client methods invoke _shopee_request with correct arguments."""
        with patch.object(ShopeeAPIClient, '_shopee_request') as mock_req:
            mock_req.return_value = {}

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
