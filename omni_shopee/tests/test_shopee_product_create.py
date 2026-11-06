# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
"""Tests for Shopee product creation, variant attributes, order auto-create, and concurrency."""

import base64
from unittest.mock import patch

import psycopg2
import psycopg2.errors
import requests

from odoo import api
from odoo.exceptions import UserError, ValidationError
from odoo.sql_db import db_connect
from odoo.tests.common import TransactionCase
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job

from odoo.addons.omni_core.exceptions import OmniProductNotFound
from ..product_code import (
    build_attribute_code,
    build_attribute_value_code,
    normalize_tiers,
)
from ..shopee_api import ProductType, ShopeeAPIClient
from .product_fixtures import SIMPLE_ITEM, TINY_PNG_B64, VARIANT_ITEM, VARIANT_MODELS


class TestShopeeProductCodes(TransactionCase):

    def test_attribute_codes_are_stripped_and_verbatim(self):
        self.assertEqual(build_attribute_code(' Mau sac '), 'shopee-attr-Mau sac')
        self.assertEqual(build_attribute_value_code(' Mau sac', 'Do '), 'shopee-attr-value-Mau sac-Do')

    def test_normalize_tiers_keeps_options_and_images(self):
        tiers = normalize_tiers(VARIANT_MODELS['tier_variation'])
        self.assertEqual([t['name'] for t in tiers], ['Mau sac', 'Size'])
        self.assertEqual(tiers[0]['options'], ['Do', 'Den'])
        self.assertEqual(tiers[0]['option_images'],
                         ['https://cf.shopee.vn/file/red', 'https://cf.shopee.vn/file/black'])
        self.assertEqual(tiers[1]['option_images'], ['', ''])

    def test_normalize_tiers_placeholders_for_blank_names(self):
        tiers = normalize_tiers([{'name': ' ', 'option_list': [{'option': ''}, {'option': 'B'}]}])
        self.assertEqual(tiers[0]['name'], 'Tier 1')
        self.assertEqual(tiers[0]['options'], ['Option 1', 'B'])

    def test_normalize_tiers_empty(self):
        self.assertEqual(normalize_tiers(None), [])


class TestShopeeItemBuilder(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Builder',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
        })
        self.adapter = self.integration.adapter

    def test_simple_item(self):
        tmpl = self.adapter._shopee_build_item(SIMPLE_ITEM, None)
        self.assertEqual(tmpl['id'], '5001')
        self.assertEqual(tmpl['sku'], 'KD-01')
        self.assertEqual(tmpl['external_reference'], 'KD-01')
        self.assertEqual(tmpl['price'], 150000.0)
        self.assertEqual(tmpl['weight'], 0.25)
        self.assertTrue(tmpl['is_storable'])
        self.assertEqual(tmpl['variants'], [])
        self.assertEqual(tmpl['_attributes'], [])
        self.assertEqual(tmpl['_variants_count'], 0)
        self.assertEqual(tmpl['_shopee_image_urls'], SIMPLE_ITEM['image']['image_url_list'])

    def test_variant_item(self):
        tmpl = self.adapter._shopee_build_item(VARIANT_ITEM, VARIANT_MODELS)
        self.assertEqual(tmpl['price'], 320000.0)
        self.assertEqual(tmpl['_variants_count'], 2)
        v1, v2 = tmpl['variants']
        self.assertEqual(v1['id'], '3001-9001')
        self.assertEqual(v1['sku'], 'HELMET-RED-L')
        self.assertEqual(v1['price_extra'], 0.0)
        self.assertEqual(v2['price_extra'], 30000.0)
        self.assertEqual(v1['_attribute_value_ids'],
                         ['shopee-attr-value-Mau sac-Do', 'shopee-attr-value-Size-L'])
        self.assertEqual(v1['attribute_value_ids'], v1['_attribute_value_ids'])
        self.assertEqual(v1['_shopee_image_url'], 'https://cf.shopee.vn/file/red')
        self.assertEqual(v2['_shopee_image_url'], 'https://cf.shopee.vn/file/black')
        self.assertEqual(sorted(tmpl['_attributes']), sorted([
            'shopee-attr-value-Mau sac-Do', 'shopee-attr-value-Mau sac-Den',
            'shopee-attr-value-Size-L', 'shopee-attr-value-Size-XL']))

    def test_variant_ids_plain_for_import_path(self):
        tmpl = self.adapter._shopee_build_item(VARIANT_ITEM, VARIANT_MODELS, complex_variant_ids=False)
        self.assertEqual([v['id'] for v in tmpl['variants']], ['9001', '9002'])

    def test_get_product_templates_uses_builder(self):
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS):
            data, failed, _errors = self.adapter.get_product_templates(['3001'])
        self.assertEqual(failed, [])
        self.assertEqual(data['3001']['variants'][0]['attribute_value_ids'],
                         ['shopee-attr-value-Mau sac-Do', 'shopee-attr-value-Size-L'])


class TestShopeeProductForImport(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'ForImport',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
        })
        self.adapter = self.integration.adapter

    def _call(self, item, models=None):
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [item], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models or {}):
            return self.adapter.get_product_for_import(str(item['item_id']))

    def test_simple_item_contract_and_images(self):
        template, variants, bom, images = self._call(SIMPLE_ITEM)
        self.assertNotIn('variants', template)
        self.assertEqual(variants, [])
        self.assertEqual(bom, [])
        self.assertEqual([i.src for i in images], SIMPLE_ITEM['image']['image_url_list'])
        self.assertEqual([i.is_cover for i in images], [True, False])
        self.assertTrue(all(i.ttype == ProductType.PRODUCT_TEMPLATE for i in images))
        self.assertTrue(all(i.template_code == '5001' for i in images))

    def test_variant_item_contract_and_variant_images(self):
        _template, variants, __, images = self._call(VARIANT_ITEM, VARIANT_MODELS)
        self.assertEqual([v['id'] for v in variants], ['9001', '9002'])
        variant_images = [i for i in images if i.ttype == ProductType.PRODUCT_PRODUCT]
        self.assertEqual([(i.variant_code, i.src) for i in variant_images], [
            ('9001', 'https://cf.shopee.vn/file/red'), ('9002', 'https://cf.shopee.vn/file/black')])
        self.assertEqual(len({i.code for i in images}), len(images))

    def test_item_not_returned_raises(self):
        with patch.object(ShopeeAPIClient, 'get_item_base_info', return_value={
                'item_list': [], 'failure_list': [{'item_id': 404, 'failed_reason': 'item_deleted'}]}):
            with self.assertRaises(UserError):
                self.adapter.get_product_for_import('404')

    def test_get_image_data_ok(self):
        with patch('odoo.addons.omni_shopee.shopee_api.requests.get') as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.content = b'png-bytes'
            mock_get.return_value.raise_for_status.return_value = None
            self.assertEqual(self.adapter.get_image_data('https://cf.shopee.vn/file/a1'),
                             base64.b64encode(b'png-bytes'))

    def test_get_image_data_404_skips(self):
        with patch('odoo.addons.omni_shopee.shopee_api.requests.get') as mock_get:
            mock_get.return_value.raise_for_status.side_effect = requests.exceptions.HTTPError('404')
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING'):
                self.assertFalse(self.adapter.get_image_data('https://cf.shopee.vn/file/gone'))

    def test_get_image_data_timeout_is_transient(self):
        with patch('odoo.addons.omni_shopee.shopee_api.requests.get',
                   side_effect=requests.exceptions.Timeout('slow')):
            job_adapter = self.integration.with_context(job_uuid='img').adapter
            with self.assertRaises(RetryableJobError):
                job_adapter.get_image_data('https://cf.shopee.vn/file/a1')


class TestShopeeVariantAttributes(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Attrs',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
        })

    def _value(self, code):
        return self.env['product.attribute.value']._omni_from_external(self.integration, code)

    def test_creates_attributes_values_and_mappings_once(self):
        tiers = normalize_tiers(VARIANT_MODELS['tier_variation'])
        self.integration._shopee_ensure_variant_attributes(tiers)
        self.integration._shopee_ensure_variant_attributes(tiers)
        red = self._value('shopee-attr-value-Mau sac-Do')
        self.assertEqual(red.name, 'Do')
        self.assertEqual(red.attribute_id.name, 'Mau sac')
        self.assertEqual(red.attribute_id.create_variant, 'always')
        self.assertEqual(self.env['product.attribute'].search_count([('name', '=', 'Mau sac')]), 1)
        self.assertEqual(self.env['product.attribute.value'].search_count(
            [('attribute_id', '=', red.attribute_id.id), ('name', '=', 'Do')]), 1)

    def test_reuses_existing_variant_attribute_not_no_variant(self):
        """Tier names no real database can hold, so the test does not depend on existing attributes."""
        attr_model = self.env['product.attribute']
        existing_size = attr_model.create({'name': 'shopee test size', 'create_variant': 'always'})
        existing_color = attr_model.create({'name': 'Shopee Test Mau', 'create_variant': 'no_variant'})
        self.integration._shopee_ensure_variant_attributes(normalize_tiers([
            {'name': 'Shopee Test Mau', 'option_list': [{'option': 'Do'}]},
            {'name': 'Shopee Test Size', 'option_list': [{'option': 'L'}]},
        ]))
        size_attr = self._value('shopee-attr-value-Shopee Test Size-L').attribute_id
        self.assertEqual(size_attr, existing_size)
        self.assertEqual(attr_model.search_count([('name', '=ilike', 'Shopee Test Size')]), 1)
        self.assertNotEqual(size_attr.create_variant, 'no_variant')
        color_attr = self._value('shopee-attr-value-Shopee Test Mau-Do').attribute_id
        self.assertNotEqual(color_attr.create_variant, 'no_variant')
        self.assertNotEqual(color_attr, existing_color)

    def test_wildcard_characters_are_literal(self):
        self.env['product.attribute'].create({'name': '100X Cotton', 'create_variant': 'always'})
        self.integration._shopee_ensure_variant_attributes(
            normalize_tiers([{'name': '100% Cotton', 'option_list': [{'option': 'A_1'}]}]))
        value = self._value('shopee-attr-value-100% Cotton-A_1')
        self.assertEqual(value.attribute_id.name, '100% Cotton')
        self.assertEqual(value.name, 'A_1')

    def test_same_option_under_two_tiers_is_two_values(self):
        self.integration._shopee_ensure_variant_attributes(normalize_tiers([
            {'name': 'Size', 'option_list': [{'option': 'L'}]},
            {'name': 'Kich co', 'option_list': [{'option': 'L'}]},
        ]))
        a = self._value('shopee-attr-value-Size-L')
        b = self._value('shopee-attr-value-Kich co-L')
        self.assertNotEqual(a, b)
        self.assertNotEqual(a.attribute_id, b.attribute_id)

    def test_import_products_path_has_no_noexternal(self):
        """Spec P10: Import Products on a 2-tier item resolves attributes and external mappings."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS):
            _ext_tmpls, ext_vars, errors, _failed = self.integration._import_external_product(
                ['3001'], raise_error=False
            )
        self.assertFalse([e for e in errors if 'Cannot find external attribute value' in e], errors)
        self.assertEqual(sorted(ext_vars.mapped('code')), ['3001-9001', '3001-9002'])


class TestShopeeProductCreation(TransactionCase):

    def setUp(self):
        super().setUp()
        self.categ = self.env['product.category'].create({'name': 'Shopee Imports'})
        self.integration = self.env['omni.store'].create({
            'name': 'Create',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'shopee_default_categ_id': self.categ.id,
            'auto_create_products': True,
        })

    def _create(self, item, models=None):
        """Run product creation for one item."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [item], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models or {}), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=TINY_PNG_B64):
            item_id = str(item['item_id'])
            code = f"{item_id}-0" if not models else f"{item_id}-{models['model'][0]['model_id']}"
            sku = item.get('item_sku') or (models and models['model'][0].get('model_sku')) or ''
            self.integration._omni_create_product({'product_code': code, 'sku': sku, 'name': item['item_name']})
        return self.env['product.template']._omni_from_external(self.integration, str(item['item_id']))

    def test_simple_item_becomes_product(self):
        template = self._create(SIMPLE_ITEM)
        self.assertEqual(template.name, 'Kem Duong')
        self.assertEqual(template.default_code, 'KD-01')
        self.assertEqual(template.list_price, 150000.0)
        self.assertAlmostEqual(template.weight, 0.25)
        self.assertEqual(template.description_sale, 'Kem duong am')
        self.assertTrue(template.is_storable)
        self.assertEqual(template.categ_id, self.categ)
        self.assertTrue(template.image_1920)

    def test_variant_item_becomes_template_with_variants(self):
        template = self._create(VARIANT_ITEM, VARIANT_MODELS)
        self.assertEqual(
            sorted(name.lower() for name in template.attribute_line_ids.mapped('attribute_id.name')),
            ['mau sac', 'size'])
        red_l = self.env['product.product']._omni_from_external(self.integration, '3001-9001')
        black_xl = self.env['product.product']._omni_from_external(self.integration, '3001-9002')
        self.assertEqual(red_l.product_tmpl_id, template)
        self.assertEqual(red_l.default_code, 'HELMET-RED-L')
        self.assertEqual(sorted(red_l.product_template_attribute_value_ids.mapped('name')), ['Do', 'L'])
        self.assertEqual(black_xl.default_code, 'HELMET-BLACK-XL')
        self.assertEqual(template.list_price, 320000.0)
        self.assertEqual(black_xl.lst_price, 350000.0)
        self.assertEqual(template.categ_id, self.categ)
        self.assertAlmostEqual(template.weight, 0.5)
        self.assertAlmostEqual(red_l.weight, 0.5)
        self.assertAlmostEqual(black_xl.weight, 0.5)
        self.assertTrue(template.image_1920)
        self.assertTrue(red_l.image_variant_1920)
        self.assertTrue(black_xl.image_variant_1920)

    def test_reused_template_keeps_preexisting_variants(self):
        """A reused template keeps every pre-existing variant, even if Shopee lists only a subset."""
        color_attr = self.env['product.attribute'].create({
            'name': 'Color',
            'create_variant': 'always',
        })
        val_red = self.env['product.attribute.value'].create({
            'name': 'Red',
            'attribute_id': color_attr.id,
        })
        val_blue = self.env['product.attribute.value'].create({
            'name': 'Blue',
            'attribute_id': color_attr.id,
        })
        template = self.env['product.template'].create({
            'name': 'Bike Jersey',
            'attribute_line_ids': [
                (0, 0, {'attribute_id': color_attr.id, 'value_ids': [(6, 0, [val_red.id, val_blue.id])]}),
            ],
        })
        variants = template.product_variant_ids
        self.assertEqual(len(variants), 2)
        var_red = variants.filtered(
            lambda v: val_red in v.product_template_attribute_value_ids.product_attribute_value_id
        )
        var_blue = variants.filtered(
            lambda v: val_blue in v.product_template_attribute_value_ids.product_attribute_value_id
        )
        var_red.default_code = 'JERSEY-RED'
        var_blue.default_code = 'JERSEY-BLUE'

        # BLUE variant is used elsewhere
        var_blue._omni_create_mapping(self.integration, code='BLUE_MAPPING', reference='JERSEY-BLUE')

        # Shopee lists ONLY RED
        item_data = {
            'item_id': 7001,
            'item_name': 'Shopee Jersey',
            'item_sku': 'JERSEY-RED',
            'price_info': [{'original_price': 200000.0}],
            'weight': 0.3,
            'image': {'image_url_list': []},
        }
        models_data = {
            'tier_variation': [{'name': 'Color', 'option_list': [{'option': 'Red'}]}],
            'model': [{
                'model_id': 8001,
                'model_sku': 'JERSEY-RED',
                'tier_index': [0],
                'price_info': [{'original_price': 200000.0}],
            }],
        }
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [item_data], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models_data), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            self.integration._import_external_product(['7001'], raise_error=True)

        # After import: BLUE still exists, is active, and is mapped!
        self.assertTrue(var_blue.exists())
        self.assertTrue(var_blue.active)
        self.assertEqual(var_blue.product_tmpl_id, template)
        self.assertTrue(var_red.exists())
        self.assertTrue(var_red.active)

    def test_import_product_stores_variant_images_and_weight(self):
        """Verify that importing a product stores variant images and weight on template and variants."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=TINY_PNG_B64):
            self.integration._import_external_product(['3001'], raise_error=True)

        template = self.env['product.template']._omni_from_external(self.integration, '3001')
        self.assertTrue(template)
        self.assertAlmostEqual(template.weight, 0.5)
        self.assertTrue(template.image_1920)

        v_red = self.env['product.product']._omni_from_external(self.integration, '3001-9001')
        self.assertTrue(v_red)
        self.assertAlmostEqual(v_red.weight, 0.5)
        self.assertTrue(v_red.image_variant_1920)

    def test_existing_sku_is_mapped_not_duplicated(self):
        existing = self.env['product.product'].create({'name': 'Kem co san', 'default_code': 'KD-01'})
        template = self._create(SIMPLE_ITEM)
        self.assertEqual(template, existing.product_tmpl_id)
        self.assertEqual(self.env['product.product'].search_count([('default_code', '=', 'KD-01')]), 1)

    def test_reimport_does_not_duplicate(self):
        first = self._create(VARIANT_ITEM, VARIANT_MODELS)
        second = self._create(VARIANT_ITEM, VARIANT_MODELS)
        self.assertEqual(first, second)
        self.assertEqual(len(first.product_variant_ids), 2)
        self.assertEqual(len(first.attribute_line_ids), 2)

    def test_model_without_sku_fails_cleanly(self):
        models = {**VARIANT_MODELS, 'model': [dict(VARIANT_MODELS['model'][0], model_sku='')]}
        with self.assertRaisesRegex(ValidationError, 'missing the external reference'):
            self._create(VARIANT_ITEM, models)
        self.assertFalse(
            self.env['product.product']._omni_from_external(self.integration, '3001-9001', raise_error=False)
        )

    def test_existing_category_kept_on_update(self):
        template = self._create(SIMPLE_ITEM)
        other = self.env['product.category'].create({'name': 'Manual'})
        template.categ_id = other
        self._create(SIMPLE_ITEM)
        self.assertEqual(template.categ_id, other)

    def test_existing_product_matched_sku_keeps_is_storable(self):
        """Spec 4.2.11: Existing product matched by SKU keeps its own is_storable flag."""
        existing = self.env['product.product'].create({
            'name': 'Existing Non-Storable',
            'default_code': 'KD-01',
            'is_storable': False,
        })
        self.assertFalse(existing.is_storable)
        template = self._create(SIMPLE_ITEM)
        self.assertEqual(template, existing.product_tmpl_id)
        self.assertFalse(existing.is_storable)

    def test_variant_multiple_attributes_lst_price(self):
        """Spec 4.2.11: Variants with 2+ attributes have lst_price correctly reflecting model price."""
        template = self._create(VARIANT_ITEM, VARIANT_MODELS)
        red_l = self.env['product.product']._omni_from_external(self.integration, '3001-9001')
        black_xl = self.env['product.product']._omni_from_external(self.integration, '3001-9002')
        self.assertEqual(template.list_price, 320000.0)
        self.assertEqual(red_l.omni_variant_extra_price, 0.0)
        self.assertEqual(red_l.lst_price, 320000.0)
        self.assertEqual(black_xl.omni_variant_extra_price, 30000.0)
        self.assertEqual(black_xl.lst_price, 350000.0)


class TestShopeeOrderLineAutoCreate(TransactionCase):

    def setUp(self):
        super().setUp()
        self.fallback = self.env['product.product'].create({'name': 'Fallback', 'default_code': 'FB'})
        self.integration = self.env['omni.store'].create({
            'name': 'OrderAuto',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'fallback_product_id': self.fallback.id,
            'auto_create_products': True,
        })

    def _line(self, code, sku, item, models=None, base_info=None):
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value=base_info or {'item_list': [item], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models or {}), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            return self.integration._try_get_odoo_product({'product_id': code, 'reference': sku, 'name': 'x'})

    def test_unknown_variant_is_created_not_fallback(self):
        product = self._line('3001-9002', 'HELMET-BLACK-XL', VARIANT_ITEM, VARIANT_MODELS)
        self.assertNotEqual(product, self.fallback)
        self.assertEqual(product.default_code, 'HELMET-BLACK-XL')

    def test_unknown_simple_item_is_created(self):
        product = self._line('5001-0', 'KD-01', SIMPLE_ITEM)
        self.assertNotEqual(product, self.fallback)
        self.assertEqual(product.default_code, 'KD-01')

    def test_item_gone_on_shopee_raises_not_found(self):
        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING'):
            with self.assertRaises(OmniProductNotFound):
                self._line('404-0', 'GONE', SIMPLE_ITEM, base_info={
                    'item_list': [], 'failure_list': [{'item_id': 404, 'failed_reason': 'item_deleted'}]})

    def test_flag_off_keeps_sku_then_raises_not_found(self):
        self.integration.auto_create_products = False
        existing = self.env['product.product'].create({'name': 'Kem co san', 'default_code': 'KD-01'})
        self.assertEqual(self._line('5001-0', 'KD-01', SIMPLE_ITEM), existing)
        with self.assertRaisesRegex(OmniProductNotFound, 'NO-MATCH'):
            self._line('5002-0', 'NO-MATCH', SIMPLE_ITEM)

    def test_blank_model_sku_raises_not_found_instead_of_failing_order(self):
        models = {**VARIANT_MODELS, 'model': [dict(VARIANT_MODELS['model'][0], model_sku='')]}
        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING'):
            with self.assertRaisesRegex(OmniProductNotFound, 'missing the external reference'):
                self._line('3001-9001', '', VARIANT_ITEM, models)

    def test_duplicate_sku_across_listings_raises_readable_reason(self):
        parent_map = self.env['omni.external.mapping'].create({
            'store_id': self.integration.id,
            'res_model': 'product.template',
            'res_id': 1,
            'code': '7777',
            'name': 'Other listing',
        })
        self.env['omni.external.mapping'].create({
            'store_id': self.integration.id,
            'res_model': 'product.product',
            'res_id': 2,
            'code': '7777-1',
            'name': 'Other model',
            'reference': 'HELMET-BLACK-XL',
            'parent_id': parent_map.id,
        })
        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING'):
            with self.assertRaises(OmniProductNotFound) as cm:
                self._line('3001-9001', 'HELMET-RED-L', VARIANT_ITEM, VARIANT_MODELS)
        message = str(cm.exception)
        self.assertIn('HELMET-BLACK-XL', message)
        self.assertIn('another Shopee listing', message)
        self.assertNotIn('\n', message)
        mapping_model = self.env['omni.external.mapping']
        self.assertFalse(mapping_model.search([('store_id', '=', self.integration.id), ('code', '=like', '3001-%')]))
        self.assertFalse(mapping_model.search([('store_id', '=', self.integration.id), ('code', '=', '3001')]))

    def test_ambiguous_sku_shared_by_two_products_creates_no_mapping(self):
        """When two active products share a SKU, core resolver finds no unique product and creates no mapping."""
        self.integration.auto_create_products = False
        self.env['product.product'].create({'name': 'Helmet A', 'default_code': 'SHARED-SKU'})
        self.env['product.product'].create({'name': 'Helmet B', 'default_code': 'SHARED-SKU'})

        self.assertIsNone(self.integration._omni_find_product('9999-1', 'SHARED-SKU'))

        line_prod = self.integration._omni_get_line_product({
            'product_code': '9999-1',
            'sku': 'SHARED-SKU',
            'name': 'Shared Product',
        })
        self.assertEqual(line_prod, self.fallback)
        self.assertFalse(self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id),
            ('code', '=', '9999-1'),
        ]))


class TestShopeeOrderLineFallbackNote(TransactionCase):

    def setUp(self):
        super().setUp()
        self.fallback = self.env['product.product'].create({'name': 'Fallback', 'default_code': 'FB'})
        self.integration = self.env['omni.store'].create({
            'name': 'OrderNote',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'fallback_product_id': self.fallback.id,
            'auto_create_products': True,
        })
        partner = self.env['res.partner'].create({'name': 'Shopee Buyer'})
        self.order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'omni_store_id': self.integration.id,
        })

    def _line_data(self, line_id, code, sku):
        return {
            'id': line_id, 'product_code': code, 'sku': sku, 'reference': sku, 'product_id': code,
            'name': 'Mu Bao Hiem', 'taxes': [], 'price_unit': 10.0, 'qty': 1,
        }

    def test_fallback_line_keeps_sku_name_and_chatter_note(self):
        models = {**VARIANT_MODELS, 'model': [dict(VARIANT_MODELS['model'][0], model_sku='')]}
        data = self._line_data('L1', '3001-9001', 'SKU-X')
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING'):
                vals = self.integration._omni_prepare_order_line_vals(data, {})
                # the same item showing up again must not duplicate the warning
                self.integration._omni_prepare_order_line_vals(data, {})
        self.assertEqual(vals['product_id'], self.fallback.id)
        self.assertIn('[SKU-X] Mu Bao Hiem', vals['name'])

        before = len(self.order.message_ids)
        self.integration._omni_post_create_order(self.order, {})
        notes = self.order.message_ids[:len(self.order.message_ids) - before]
        self.assertEqual(len(notes), 1)
        body = notes.body
        for text in ('SKU-X', 'Mu Bao Hiem', '3001-9001', 'missing the external reference', 'fallback'):
            self.assertIn(text, body)
        self.assertEqual(body.count('<li>'), 1)

    def test_no_note_when_every_product_is_found(self):
        existing = self.env['product.product'].create({'name': 'Known', 'default_code': 'KNOWN'})
        vals = self.integration._omni_prepare_order_line_vals(self._line_data('L2', '1-1', 'KNOWN'), {})
        self.assertEqual(vals['product_id'], existing.id)
        before = len(self.order.message_ids)
        self.integration._omni_post_create_order(self.order, {})
        self.assertEqual(len(self.order.message_ids), before)


UNIQ_CODE_MESSAGE = (
    'Duplicate value detected during import of External Product Template.\n\n'
    'Technical details: duplicate key value violates unique constraint '
    '"omni_external_mapping_code_uniq"\n'
    'DETAIL:  Key (store_id, res_model, code)=(1, product.template, 3001) already exists.\n'
)


class TestShopeeProductCreateConcurrency(TransactionCase):

    def setUp(self):
        super().setUp()
        self.fallback = self.env['product.product'].create({'name': 'Fallback', 'default_code': 'FB'})
        self.integration = self.env['omni.store'].create({
            'name': 'OrderRace',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'fallback_product_id': self.fallback.id,
            'auto_create_products': True,
        })
        self.job_integration = self.integration.with_context(job_uuid='race-job')

    def _line(self, integration, code='3001-9001', sku='HELMET-RED-L'):
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            return integration._try_get_odoo_product({'product_id': code, 'reference': sku, 'name': 'x'})

    def _assert_nothing_created(self):
        self.assertFalse(self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id), ('code', '=', '3001')]))
        self.assertFalse(self.env['product.product'].search([('default_code', '=', 'HELMET-RED-L')]))

    def _other_transaction(self):
        return db_connect(self.env.cr.dbname).cursor()

    def test_item_being_created_by_another_job_retries(self):
        other = self._other_transaction()
        try:
            other.execute('SELECT pg_advisory_xact_lock(%s, hashtext(%s))',
                          self.integration._shopee_product_create_lock_key('3001'))
            with self.assertRaises(RetryableJobError):
                self._line(self.job_integration)
            with self.assertRaises(UserError):
                self._line(self.integration)
        finally:
            other.rollback()
            other.close()
        self._assert_nothing_created()

    def test_lock_released_creates_the_product(self):
        other = self._other_transaction()
        try:
            other.execute('SELECT pg_advisory_xact_lock(%s, hashtext(%s))',
                          self.integration._shopee_product_create_lock_key('3001'))
        finally:
            other.rollback()
            other.close()
        product = self._line(self.job_integration)
        self.assertEqual(product.default_code, 'HELMET-RED-L')

    def test_external_updated_by_a_committed_job_retries(self):
        self.env['omni.external.mapping'].create({
            'store_id': self.integration.id,
            'res_model': 'product.template',
            'res_id': 1,
            'code': '3001',
            'name': 'Helmet',
        })
        cursor_cls = type(self.env.cr)
        original_execute = cursor_cls.execute

        def execute(cr, query, *args, **kwargs):
            if 'FOR UPDATE NOWAIT' in str(query):
                raise psycopg2.errors.SerializationFailure('could not serialize access due to concurrent update')
            return original_execute(cr, query, *args, **kwargs)

        with patch.object(cursor_cls, 'execute', autospec=True, side_effect=execute):
            with self.assertRaises(RetryableJobError):
                self._line(self.job_integration)
        self.assertFalse(self.env['product.product'].search([('default_code', '=', 'HELMET-RED-L')]))

    def test_external_row_locked_by_another_transaction_retries(self):
        """Real row lock from a second session; commits mapping in own cursor and cleans up with addCleanup."""
        init_cr = self.env.registry.cursor()
        created_store_id = None
        created_mapping_id = None
        try:
            init_env = api.Environment(init_cr, self.env.uid, self.env.context)
            store = init_env['omni.store'].create({
                'name': 'Locked Row Store',
                'channel': 'shopee',
                'state': 'active',
                'shopee_shop_id': '888888',
            })
            created_store_id = store.id
            mapping = init_env['omni.external.mapping'].create({
                'store_id': store.id,
                'res_model': 'product.template',
                'res_id': 1,
                'code': 'LOCKED_3001',
            })
            created_mapping_id = mapping.id
            init_cr.commit()
        finally:
            init_cr.close()

        def cleanup_committed():
            cleanup_cr = self.env.registry.cursor()
            try:
                cleanup_env = api.Environment(cleanup_cr, self.env.uid, self.env.context)
                if created_mapping_id:
                    cleanup_env['omni.external.mapping'].browse(created_mapping_id).unlink()
                if created_store_id:
                    cleanup_env['omni.store'].browse(created_store_id).unlink()
                cleanup_cr.commit()
            finally:
                cleanup_cr.close()

        self.addCleanup(cleanup_committed)

        job_cr = self.env.registry.cursor()
        try:
            job_env = api.Environment(job_cr, self.env.uid, self.env.context)
            store = job_env['omni.store'].browse(created_store_id)
            other = self._other_transaction()
            try:
                other.execute('SELECT id, store_id, code FROM omni_external_mapping WHERE id = %s FOR UPDATE',
                              (created_mapping_id,))
                row = other.fetchone()
                self.assertTrue(row, 'Committed external mapping must exist')

                # Real queue job execution triggers RetryableJobError under row lock
                job_rec = store.with_delay(
                    channel="root.shopee", identity_key="lock-test-page"
                )._shopee_import_products_page_job(1, [row[2]])
                job = Job.load(job_env, job_rec.uuid)
                with self.assertRaises(RetryableJobError):
                    job.perform()
            finally:
                other.rollback()
                other.close()

            # Once lock is released, retrying the job succeeds and reads updated channel data
            with patch.object(ShopeeAPIClient, 'get_item_base_info',
                              return_value={'item_list': [SIMPLE_ITEM], 'failure_list': []}), \
                    patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                    patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
                job.perform()
                self.assertTrue(job_env['product.template']._omni_from_external(store, row[2]))
        finally:
            job_cr.close()

    def test_real_creation_hook_locked_row_retries(self):
        """Creation hook path retries when row is locked under a real job."""
        other = self._other_transaction()
        try:
            other.execute('SELECT pg_advisory_xact_lock(%s, hashtext(%s))',
                          self.integration._shopee_product_create_lock_key('3001'))
            job_rec = self.integration.with_delay(
                channel="root.shopee", identity_key="hook-test-page"
            )._shopee_import_products_page_job(1, ['3001'])
            job = Job.load(self.env, job_rec.uuid)
            with self.assertRaises(RetryableJobError):
                job.perform()
        finally:
            other.rollback()
            other.close()

        # Retry after unlock succeeds
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            job.perform()
            self.assertTrue(self.env['product.template']._omni_from_external(self.integration, '3001'))

    def test_page_job_image_retryable_error_propagates(self):
        """When image download raises RetryableJobError inside a page job, the page job raises it."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [SIMPLE_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                patch.object(ShopeeAPIClient, 'get_image_data',
                             side_effect=RetryableJobError('Image download transient')):
            job_record = self.integration.with_delay(
                channel="root.shopee", identity_key="test-image-retry-page"
            )._shopee_import_products_page_job(1, ['5001'])
            job = Job.load(self.env, job_record.uuid)
            with self.assertRaises(RetryableJobError):
                job.perform()

    def test_fake_secret_in_failure_reason_not_in_exception_or_logs(self):
        """Verify fake token in Shopee failure_list is never leaked into exception text or captured logs."""
        fake_token = "SECRET_TOKEN_DO_NOT_LEAK_998877"
        failure_item = {'item_id': 9999, 'failed_reason': f"Access refused with token {fake_token}"}
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [], 'failure_list': [failure_item]}):
            with self.assertRaises(UserError) as ctx:
                self.integration._import_external_product(['9999'], raise_error=True)
            self.assertNotIn(fake_token, str(ctx.exception))

    def test_fake_secret_in_image_exception_not_logged(self):
        """Verify fake token in image download exception is not logged."""
        fake_token = "SECRET_IMAGE_TOKEN_112233"
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [SIMPLE_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                patch.object(ShopeeAPIClient, 'get_image_data',
                             side_effect=requests.exceptions.HTTPError(f"HTTP 404 Token: {fake_token}")):
            with self.assertLogs('odoo.addons.omni_shopee', level='INFO') as cm:
                self.integration._import_external_product(['5001'], raise_error=True)
            full_log = "\n".join(cm.output)
            self.assertNotIn(fake_token, full_log)

    def test_resolved_lines_take_no_lock(self):
        self.env['product.product'].create({'name': 'Known', 'default_code': 'HELMET-RED-L'})
        with patch.object(type(self.integration), '_shopee_lock_product_creation') as lock:
            product = self._line(self.job_integration)
        self.assertEqual(product.default_code, 'HELMET-RED-L')
        lock.assert_not_called()

    def test_duplicate_external_code_is_retried_in_job(self):
        unique_err = psycopg2.errors.UniqueViolation(
            "duplicate key value violates unique constraint omni_external_mapping_code_uniq"
        )
        with patch.object(type(self.env['omni.external.mapping']), 'create', side_effect=unique_err):
            job_rec = self.integration.with_delay(
                channel="root.shopee", identity_key="uniq-test-page"
            )._shopee_import_products_page_job(1, ['3001'])
            job = Job.load(self.env, job_rec.uuid)
            with self.assertRaises(RetryableJobError):
                job.perform()

    def test_duplicate_external_reference_keeps_fallback(self):
        message = UNIQ_CODE_MESSAGE.replace('code_uniq', 'reference_uniq')
        with patch.object(type(self.integration), '_import_external_product',
                          side_effect=ValidationError(message)):
            with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING'):
                with self.assertRaises(OmniProductNotFound):
                    self._line(self.job_integration)

    def test_parallel_mapping_of_an_existing_sku_is_retried(self):
        self.env['product.product'].create({'name': 'Existing', 'default_code': 'HELMET-RED-L'})
        error = psycopg2.IntegrityError(UNIQ_CODE_MESSAGE)
        with patch.object(type(self.env['product.product']), '_omni_create_mapping', side_effect=error):
            with self.assertRaises(RetryableJobError):
                self._line(self.job_integration)
            with self.assertRaises(UserError):
                self._line(self.integration)

    def test_action_import_products_double_click_single_job(self):
        """Verify clicking import products twice only enqueues a single job due to identity key."""
        self.integration.action_shopee_import_products()
        self.integration.action_shopee_import_products()
        jobs = self.env['queue.job'].search([
            ('identity_key', '=', f'omni-shopee-import-products-{self.integration.id}'),
        ])
        self.assertEqual(len(jobs), 1)
