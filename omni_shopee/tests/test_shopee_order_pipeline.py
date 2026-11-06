# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
"""Tests for Shopee order product matching, discount lines, and fulfillment persistence."""

from odoo.tests.common import TransactionCase
from odoo.addons.omni_core.exceptions import OmniProductNotFound


class TestShopeeOrderPipeline(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Test Shopee Store',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
        })
        self.discount_product = self.env['product.product'].create({
            'name': 'Discount Product',
            'default_code': 'DISC-TEST',
            'type': 'service',
        })
        self.fallback_product = self.env['product.product'].create({
            'name': 'Fallback Product',
            'default_code': 'FALLBACK-TEST',
            'type': 'consu',
        })
        self.integration.discount_product_id = self.discount_product.id
        self.integration.fallback_product_id = self.fallback_product.id

    def test_try_get_odoo_product_shopee_discount(self):
        prod_data = {
            'product_id': 'SHOPEE_DISCOUNT',
            'reference': 'SHOPEE_DISCOUNT',
            'name': 'Voucher Shopee',
        }
        product = self.integration._try_get_odoo_product(prod_data)
        self.assertEqual(product, self.discount_product)

    def test_try_get_odoo_product_auto_match_and_create_mapping(self):
        sku_prod = self.env['product.product'].create({
            'name': 'Shopee Helmet Model 1',
            'default_code': 'SKU-SHP-HELMET-01',
            'type': 'consu',
        })

        complex_code = '112233-445566'
        prod_data = {
            'product_id': complex_code,
            'reference': 'SKU-SHP-HELMET-01',
            'name': 'Shopee Helmet Model 1',
        }

        # Verify no mapping exists prior to execution
        mapping_model = self.env['omni.external.mapping']
        mapping = mapping_model.search([
            ('store_id', '=', self.integration.id),
            ('res_model', '=', 'product.product'),
            ('code', '=', complex_code),
        ])
        self.assertFalse(mapping)

        # Call method
        product = self.integration._try_get_odoo_product(prod_data)
        self.assertEqual(product, sku_prod)

        # Verify auto-mapping was created with product_id
        mapping = mapping_model.search([
            ('store_id', '=', self.integration.id),
            ('res_model', '=', 'product.product'),
            ('code', '=', complex_code),
        ])
        self.assertTrue(mapping)
        self.assertEqual(mapping.res_id, sku_prod.id)

    def test_try_get_odoo_product_fallback(self):
        prod_data = {
            'product_id': '999999',
            'reference': 'NON_EXISTENT_SKU',
            'name': 'Unknown Product',
        }
        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING'):
            with self.assertRaises(OmniProductNotFound):
                self.integration._try_get_odoo_product(prod_data)

    def test_try_get_odoo_product_auto_match_without_complex_code(self):
        sku_prod = self.env['product.product'].create({
            'name': 'Shopee Helmet No Complex Code',
            'default_code': 'SKU-SHP-HELMET-NO-ID',
            'type': 'consu',
        })

        mapping_model = self.env['omni.external.mapping']

        for empty_product_id in ['', None]:
            prod_data = {
                'product_id': empty_product_id,
                'reference': 'SKU-SHP-HELMET-NO-ID',
                'name': 'Shopee Helmet No Complex Code',
            }
            product = self.integration._try_get_odoo_product(prod_data)
            self.assertEqual(product, sku_prod)

            mapping = mapping_model.search([
                ('store_id', '=', self.integration.id),
                ('res_model', '=', 'product.product'),
                ('res_id', '=', sku_prod.id),
            ])
            self.assertFalse(
                mapping,
                f"No mapping should be created when product_id is {empty_product_id!r}",
            )

    def test_shopee_fulfillment_type_persisted_on_order_create_and_update(self):
        """Verify prepare order vals sets fulfillment_type and order applies updates."""
        vals = self.integration._omni_prepare_order_vals({
            'id': 'ORD-TEST-001',
            'shopee_fulfillment_type': 'fbs',
            'customer': {'id': 'CUST-001', 'name': 'Shopee Customer Test'},
        })
        self.assertEqual(vals.get('omni_shopee_fulfillment_type'), 'fbs')

        partner = self.env['res.partner'].create({'name': 'Shopee Customer Test'})
        order = self.env['sale.order'].create({
            'name': 'SO-TEST-SHP-001',
            'partner_id': partner.id,
            'omni_store_id': self.integration.id,
            'omni_shopee_fulfillment_type': 'fbm',
        })
        self.assertEqual(order.shopee_fulfillment_type, 'fbm')
        self.assertFalse(order.shopee_tracking_ref)

        order._apply_values_from_external({'shopee_fulfillment_type': 'fbs'})
        self.assertEqual(order.shopee_fulfillment_type, 'fbs')
