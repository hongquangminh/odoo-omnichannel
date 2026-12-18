# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
"""Tests for Shopee order product matching, discount lines, and fulfillment persistence."""

from unittest.mock import patch
from odoo.tests.common import TransactionCase
from odoo.addons.queue_job.job import Job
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
        self.shipping_product = self.env['product.product'].create({
            'name': 'Shipping Product',
            'type': 'service',
        })
        self.integration.discount_product_id = self.discount_product.id
        self.integration.fallback_product_id = self.fallback_product.id
        self.integration.shipping_product_id = self.shipping_product.id

    def test_seven_orders_import_multiple_listings_per_sku(self):
        """TC-106-01: seven synthetic orders share three physical SKUs."""
        skus = ("42559", "42551", "98144")
        products = {
            sku: self.env["product.product"].create({"name": f"Fixture {sku}", "default_code": sku})
            for sku in skus
        }
        orders = self.env["sale.order"]
        expected_codes = {}
        for i, sku in enumerate(skus):
            code = f"{501 + i}-0"
            products[sku]._omni_create_mapping(self.integration, code, reference=sku)
            expected_codes[sku] = [code]
        for i in range(7):
            sku = skus[i % len(skus)]
            item_id = 601 + i
            model_id = i % 2
            code = f"{item_id}-{model_id}"
            expected_codes[sku].append(code)
            order_sn = f"LISTING-ORDER-{i}"
            record = self.integration._omni_create_input_record({
                "id": order_sn,
                "data": {
                    "order_sn": order_sn,
                    "order_status": "UNPAID",
                    "total_amount": 10.0,
                    "payment_method": "Shopee",
                    "create_time": 1700000000,
                    "currency": self.integration.company_id.currency_id.name,
                    "recipient_address": {"name": "Fixture Buyer"},
                    "item_list": [{
                        "item_id": item_id, "model_id": model_id, "item_name": "Fixture Item",
                        "item_sku": sku if not model_id else "", "model_sku": sku if model_id else "",
                        "model_quantity_purchased": 1, "model_original_price": 10.0,
                    }],
                },
            })
            record.update_required = False
            order = self.integration._omni_create_order_from_input(record)
            item_line = order.order_line.filtered_domain([("omni_external_id", "=", code)])
            self.assertEqual(item_line.product_id, products[sku])
            orders |= order
        self.assertEqual(len(orders), 7)
        for sku, product in products.items():
            mappings = self.env["omni.external.mapping"].search([
                ("store_id", "=", self.integration.id),
                ("res_model", "=", "product.product"),
                ("res_id", "=", product.id),
            ])
            self.assertCountEqual(mappings.mapped("code"), expected_codes[sku])
            self.assertEqual(set(mappings.mapped("reference")), {sku})

    def test_order_with_ambiguous_sku_never_chooses_a_variant(self):
        """TC-106-06: an ambiguous SKU remains unresolved for manual handling."""
        sku = "98144"
        self.env["product.product"].create([
            {"name": "Ambiguous product A", "default_code": sku},
            {"name": "Ambiguous product B", "default_code": sku},
        ])
        self.integration.write({"auto_create_products": False, "fallback_product_id": False})
        record = self.integration._omni_create_input_record({
            "id": "ORDER-AMBIGUOUS-SKU",
            "data": {
                "order_sn": "ORDER-AMBIGUOUS-SKU",
                "order_status": "UNPAID",
                "total_amount": 10.0,
                "payment_method": "Shopee",
                "currency": self.integration.company_id.currency_id.name,
                "recipient_address": {"name": "Fixture Buyer"},
                "item_list": [{
                    "item_id": 701, "item_name": "Ambiguous item", "item_sku": sku,
                    "model_quantity_purchased": 1, "model_original_price": 10.0,
                }],
            },
        })
        record.update_required = False
        self.assertIsNone(self.integration._omni_find_product("701-0", sku))
        self.assertEqual(record.state, "pending")
        with self.assertRaises(OmniProductNotFound), self.env.cr.savepoint():
            Job.load(self.env, record.job_uuid).perform()
        self.assertFalse(record.order_id)
        self.assertFalse(self.env["product.product"]._omni_from_external(self.integration, "701-0"))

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
        self.assertEqual(order.omni_shopee_fulfillment_type, 'fbm')
        self.assertFalse(order.omni_shopee_tracking_ref)

        order._apply_values_from_external({'shopee_fulfillment_type': 'fbs'})
        self.assertEqual(order.omni_shopee_fulfillment_type, 'fbs')

    def test_fallback_product_warnings_scope_to_single_order_build(self):
        """F3: When Order A's first line falls back and second line raises, warnings do not leak
        to Order B on the same cursor; normal fallback order still gets chatter warning."""
        prod_valid = self.env['product.product'].create({
            'name': 'Valid Product',
            'default_code': 'VALID-SKU',
            'type': 'consu',
        })
        prod_valid._omni_create_mapping(self.integration, code='999-0', reference='VALID-SKU')

        order_a_raw = {
            'id': 'ORDER_A',
            'order_sn': 'ORDER_A',
            'order_status': 'READY_TO_SHIP',
            'payment_method': 'Shopee',
            'create_time': 1700000000,
            'update_time': 1700000100,
            'total_amount': 200.0,
            'currency': self.integration.company_id.currency_id.name,
            'recipient_address': {'name': 'Buyer A', 'full_address': 'Addr A', 'phone': '0901', 'city': 'Hanoi'},
            'item_list': [
                {
                    'item_id': 111,
                    'item_name': 'Item A1 Fallback',
                    'model_sku': 'UNKNOWN-SKU-A1',
                    'model_quantity_purchased': 1,
                    'model_discounted_price': 100.0,
                },
                {
                    'item_id': 222,
                    'item_name': 'Item A2 Error',
                    'model_sku': 'ERROR-SKU-A2',
                    'model_quantity_purchased': 1,
                    'model_discounted_price': 100.0,
                },
            ],
        }
        rec_a = self.integration._omni_create_input_record({'id': 'ORDER_A', 'data': order_a_raw})
        rec_a.update_required = False

        orig_prepare_line_vals = type(self.integration)._omni_prepare_order_line_vals

        def side_effect_order_a(store, line, data):
            if '222' in str(line.get('id') or line.get('product_code')):
                raise ValueError("Simulated build error on line 2")
            return orig_prepare_line_vals(store, line, data)

        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING') as cm_a:
            with patch.object(type(self.integration), '_omni_prepare_order_line_vals', side_effect_order_a):
                with self.assertRaises(ValueError):
                    self.integration._omni_create_order_from_input(rec_a)
        self.assertTrue(any('cannot create product 111-0, using the fallback' in m for m in cm_a.output))

        order_b_raw = {
            'id': 'ORDER_B',
            'order_sn': 'ORDER_B',
            'order_status': 'READY_TO_SHIP',
            'payment_method': 'Shopee',
            'create_time': 1700000000,
            'update_time': 1700000100,
            'total_amount': 100.0,
            'currency': self.integration.company_id.currency_id.name,
            'recipient_address': {'name': 'Buyer B', 'full_address': 'Addr B', 'phone': '0902', 'city': 'Hanoi'},
            'item_list': [
                {
                    'item_id': 999,
                    'item_name': 'Valid Product',
                    'item_sku': 'VALID-SKU',
                    'model_quantity_purchased': 1,
                    'model_discounted_price': 100.0,
                },
            ],
        }
        rec_b = self.integration._omni_create_input_record({'id': 'ORDER_B', 'data': order_b_raw})
        rec_b.update_required = False

        order_b = self.integration._omni_create_order_from_input(rec_b)
        self.assertTrue(order_b)

        fallback_msgs_b = order_b.message_ids.filtered(lambda m: 'fallback product' in (m.body or '').lower())
        self.assertFalse(fallback_msgs_b, "Order B should not receive Order A's leaked fallback warning")

        order_c_raw = {
            'id': 'ORDER_C',
            'order_sn': 'ORDER_C',
            'order_status': 'READY_TO_SHIP',
            'payment_method': 'Shopee',
            'create_time': 1700000000,
            'update_time': 1700000100,
            'total_amount': 100.0,
            'currency': self.integration.company_id.currency_id.name,
            'recipient_address': {'name': 'Buyer C', 'full_address': 'Addr C', 'phone': '0903', 'city': 'Hanoi'},
            'item_list': [
                {
                    'item_id': 333,
                    'item_name': 'Item C Fallback',
                    'model_sku': 'UNKNOWN-SKU-C',
                    'model_quantity_purchased': 1,
                    'model_discounted_price': 100.0,
                },
            ],
        }
        rec_c = self.integration._omni_create_input_record({'id': 'ORDER_C', 'data': order_c_raw})
        rec_c.update_required = False

        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING') as cm_c:
            order_c = self.integration._omni_create_order_from_input(rec_c)
        self.assertTrue(order_c)
        self.assertTrue(any('cannot create product 333-0, using the fallback' in m for m in cm_c.output))
        fallback_msgs_c = order_c.message_ids.filtered(lambda m: 'fallback product' in (m.body or '').lower())
        self.assertTrue(fallback_msgs_c, "Order C should receive a fallback product warning in chatter")

    def test_line_product_resolved_once_per_line(self):
        """F4: _omni_get_line_product is called once per order line during line preparation."""
        order_raw = {
            'id': 'ORDER_PERF_1',
            'order_sn': 'ORDER_PERF_1',
            'order_status': 'READY_TO_SHIP',
            'payment_method': 'Shopee',
            'create_time': 1700000000,
            'update_time': 1700000100,
            'total_amount': 200.0,
            'currency': self.integration.company_id.currency_id.name,
            'recipient_address': {'name': 'Buyer Perf', 'full_address': 'Addr', 'phone': '0901', 'city': 'Hanoi'},
            'item_list': [
                {
                    'item_id': 101,
                    'item_name': 'Item 1',
                    'item_sku': 'SKU-PERF-1',
                    'model_quantity_purchased': 1,
                    'model_discounted_price': 100.0,
                },
                {
                    'item_id': 102,
                    'item_name': 'Item 2',
                    'item_sku': 'SKU-PERF-2',
                    'model_quantity_purchased': 1,
                    'model_discounted_price': 100.0,
                },
            ],
        }
        rec = self.integration._omni_create_input_record({'id': 'ORDER_PERF_1', 'data': order_raw})
        rec.update_required = False

        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING') as cm_perf:
            with patch.object(
                type(self.integration), '_omni_get_line_product', side_effect=self.integration._omni_get_line_product
            ) as spy:
                order = self.integration._omni_create_order_from_input(rec)
                self.assertTrue(order)
                self.assertEqual(
                    spy.call_count, 2, f"_omni_get_line_product was called {spy.call_count} times; expected 2"
                )
        self.assertTrue(any('cannot create product 101-0, using the fallback' in m for m in cm_perf.output))
        self.assertTrue(any('cannot create product 102-0, using the fallback' in m for m in cm_perf.output))

    def test_reference_conflict_message_retains_shopee_wording(self):
        """F5: omni_shopee retains Shopee-specific reference conflict message."""
        msg = self.integration._omni_reference_conflict_message("product.product", "SKU-SHOPEE-123", "PARENT-01")
        self.assertIn("SKU-SHOPEE-123", msg)
        self.assertIn("another Shopee listing", msg)
