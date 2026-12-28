# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
"""Tests for omnichannel order builder, contract parsing, delivery, discounts, and diff lines."""
from datetime import datetime
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command
from odoo.tests.common import tagged

from ..exceptions import OmniError
from .common import OmniCase


@tagged("post_install", "-at_install")
class TestOmniOrderBuilder(OmniCase):
    """Test building sale.order from normalized contract dictionary via queue_job."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.sync_user = cls.env.ref("omni_core.user_omni_sync")
        cls.shopee_bot = cls.env["res.users"].create({
            "name": "Shopee import test bot",
            "login": "shopee-import-test-bot",
            "company_id": cls.company.id,
            "company_ids": [Command.set(cls.company.ids)],
            "group_ids": [Command.set(cls.sync_user.group_ids.ids)],
        })
        cls.env["ir.config_parameter"].set_int("omni_core.shopee_sync_user_id", cls.shopee_bot.id)
        cls.fallback_product = cls.env["product.product"].create({
            "name": "Default Fallback Product",
            "type": "service",
            "company_id": cls.company.id,
            "taxes_id": [Command.clear()],
        })
        cls.discount_product = cls.env["product.product"].create({
            "name": "Default Discount Product",
            "type": "service",
            "company_id": cls.company.id,
            "taxes_id": [Command.clear()],
        })
        cls.shipping_product = cls.env["product.product"].create({
            "name": "Default Shipping Product",
            "type": "service",
            "company_id": cls.company.id,
            "taxes_id": [Command.clear()],
        })
        cls.pos_diff_product = cls.env["product.product"].create({
            "name": "Price Difference Positive",
            "type": "service",
            "company_id": cls.company.id,
            "taxes_id": [Command.clear()],
        })
        cls.neg_diff_product = cls.env["product.product"].create({
            "name": "Price Difference Negative",
            "type": "service",
            "company_id": cls.company.id,
            "taxes_id": [Command.clear()],
        })

        cls.store.write({
            "fallback_product_id": cls.fallback_product.id,
            "discount_product_id": cls.discount_product.id,
            "shipping_product_id": cls.shipping_product.id,
            "positive_price_difference_product_id": cls.pos_diff_product.id,
            "negative_price_difference_product_id": cls.neg_diff_product.id,
        })

        cls.product_1 = cls.env["product.product"].create({
            "name": "Product 1 Test",
            "default_code": "SKU-PROD-1",
            "type": "consu",
            "company_id": cls.company.id,
            "taxes_id": [Command.clear()],
        })
        cls.product_2 = cls.env["product.product"].create({
            "name": "Product 2 Test",
            "default_code": "SKU-PROD-2",
            "type": "consu",
            "company_id": cls.company.id,
            "taxes_id": [Command.clear()],
        })

        cls.currency_usd = cls.env["res.currency"].with_context(
            active_test=False
        ).search([("name", "=", "USD")], limit=1)
        if not cls.currency_usd:
            cls.currency_usd = cls.env["res.currency"].create({
                "name": "USD",
                "symbol": "$",
                "rounding": 0.01,
            })
        cls.currency_usd.active = True
        cls.pricelist_usd = cls.env["product.pricelist"].search([
            ("currency_id", "=", cls.currency_usd.id),
            ("company_id", "in", [cls.company.id, False]),
        ], limit=1)
        if not cls.pricelist_usd:
            cls.pricelist_usd = cls.env["product.pricelist"].create({
                "name": "USD Pricelist",
                "currency_id": cls.currency_usd.id,
                "company_id": cls.company.id,
            })

    def test_sync_bots_create_carrier_with_only_expected_values(self):
        """Both configured identities can create a fixed carrier within the store company."""
        carrier_model = self.env["delivery.carrier"]
        for bot in (self.sync_user, self.shopee_bot):
            with self.subTest(bot=bot.login):
                self.assertFalse(carrier_model.with_user(bot).has_access("create"))
                name = f"Import carrier {bot.id}"
                store = self.store.with_user(bot).with_context(default_active=False)
                model_class = type(carrier_model)
                with patch.object(model_class, "create", autospec=True, side_effect=model_class.create) as create:
                    carrier = store._omni_get_or_create_carrier(name)
                create.assert_called_once()
                elevated_model, values = create.call_args.args
                self.assertTrue(elevated_model.env.su)
                self.assertEqual(values, {
                    "name": name,
                    "delivery_type": "fixed",
                    "product_id": self.shipping_product.id,
                    "company_id": self.company.id,
                })
                self.assertTrue(carrier.active)
                self.assertFalse(carrier.env.su)

    def test_sync_bot_import_contacts_are_company_scoped(self):
        """The other company's user cannot find or read either imported contact."""
        partner_model = self.env["res.partner"].with_user(self.shopee_bot)
        store = self.store.with_user(self.shopee_bot)
        parent = partner_model._omni_find_or_create_partner(store, {"id": "fixture-buyer", "name": "Imported buyer"})
        delivery = partner_model._omni_find_or_create_partner(
            store, {"street": "Fixture delivery address"}, parent_partner=parent, contact_type="delivery",
        )

        for partner in (parent, delivery):
            with self.subTest(partner=partner.type):
                self.assert_company_isolated(partner)
                self.assertEqual(partner.company_id, store.company_id)
        self.assertEqual(delivery.parent_id, parent)

    def test_import_delivery_contact_checks_parent_company(self):
        """Reject another company's parent and keep a shared parent usable by the store."""
        partner_model = self.env["res.partner"]
        delivery = {"street": "Fixture delivery address"}
        other_parent = partner_model.create({"name": "Other company buyer", "company_id": self.company_b.id})
        with self.assertRaises(AccessError):
            partner_model._omni_find_or_create_partner(
                self.store, delivery, parent_partner=other_parent, contact_type="delivery",
            )

        shared_parent = partner_model.create({"name": "Legacy shared buyer", "company_id": False})
        child = partner_model._omni_find_or_create_partner(
            self.store, delivery, parent_partner=shared_parent, contact_type="delivery",
        )
        self.assertEqual(child.parent_id, shared_parent)
        self.assertEqual(child.company_id, self.company)
        self.assertFalse(shared_parent.company_id)
        self.assert_company_isolated(child)

    def test_import_default_contact_is_company_scoped_and_reused(self):
        """Use the same company-specific placeholder for successive anonymous orders."""
        partner_model = self.env["res.partner"].with_user(self.shopee_bot)
        store = self.store.with_user(self.shopee_bot)
        self.env["res.partner"].create({"name": self.env._("Channel Customer"), "company_id": False})

        default = partner_model._omni_find_or_create_partner(store, {})
        self.assertEqual(default.company_id, self.company)
        self.assertEqual(partner_model._omni_find_or_create_partner(store, {}), default)

    def test_sync_bot_reuses_existing_carrier(self):
        """A readable carrier is reused by either bot."""
        name = "Legacy ＳＰＸ carrier"
        carrier = self.env["delivery.carrier"].create({
            "name": name,
            "delivery_type": "fixed",
            "product_id": self.shipping_product.id,
            "company_id": self.company.id,
        })
        for bot in (self.sync_user, self.shopee_bot):
            with self.subTest(bot=bot.login):
                self.assertEqual(self.store.with_user(bot)._omni_get_or_create_carrier(name), carrier)
        names = [name, "Legacy SPX carrier"]
        self.assertEqual(self.env["delivery.carrier"].search_count([("name", "in", names)]), 1)

    def test_omni_user_cannot_create_carrier(self):
        """Group membership alone is insufficient for privileged creation."""
        self.user_a.group_ids = [Command.link(self.env.ref("sales_team.group_sale_salesman").id)]
        self.assertTrue(self.env["delivery.carrier"].with_user(self.user_a).has_access("read"))
        with self.assertRaisesRegex(AccessError, "not allowed to create"):
            self.store.with_user(self.user_a)._omni_get_or_create_carrier("Forbidden import carrier")

    def test_sync_bot_cannot_read_other_company_store_for_carrier(self):
        """Even a sudoed caller must pass the store read check with its own user."""
        other_store = self.env["omni.store"].with_company(self.company_b).create({
            "name": "Other carrier company store",
            "company_id": self.company_b.id,
        })
        carrier = other_store._omni_get_or_create_carrier("Other company carrier")
        self.assertTrue(carrier)
        with self.assertRaises(AccessError):
            other_store.with_user(self.shopee_bot).sudo()._omni_get_or_create_carrier(carrier.name)

    def test_carrier_name_is_normalized_before_lookup_and_creation(self):
        """Unicode normalization, control removal and length limits apply before lookup."""
        store = self.store.with_user(self.sync_user)
        name = "  ＳＰＸ\t\x00\u202e " + "x" * 150
        carrier = store._omni_get_or_create_carrier(name)
        self.assertEqual(carrier.name, "SPX " + "x" * 124)
        self.assertEqual(store._omni_get_or_create_carrier(name), carrier)

    def test_sync_bot_without_delivery_product_gets_omni_error(self):
        """Import reports missing shipping and fallback products."""
        self.store.write({"shipping_product_id": False, "fallback_product_id": False})
        with self.assertRaisesRegex(OmniError, "No shipping product configured"):
            self.store.with_user(self.shopee_bot)._omni_get_or_create_carrier("Missing shipping product")

    def test_sync_bots_cannot_modify_existing_carrier(self):
        """Records returned by the helper remain subject to normal write and unlink ACLs."""
        carrier = self.store._omni_get_or_create_carrier("Protected import carrier")
        for bot in (self.sync_user, self.shopee_bot):
            with self.subTest(bot=bot.login):
                reused = self.store.with_user(bot)._omni_get_or_create_carrier(carrier.name)
                self.assertEqual(reused, carrier)
                with self.assertRaises(AccessError):
                    reused.write({"name": "Forbidden rename"})
                with self.assertRaises(AccessError):
                    reused.unlink()

    def test_01_full_order_lines_discounts_delivery_price_difference(self):
        """Order with multiple lines, line discount, order discount, carrier fee, and positive difference."""
        contract = {
            "id": "ORD_FULL_01",
            "ref": "REF_FULL_01",
            "date_order": "2026-11-04 10:00:00",
            "currency": "USD",
            "payment_method": "ShopeePay",
            "status": "READY_TO_SHIP",
            "is_cancelled": False,
            "customer": {
                "id": "buyer_01",
                "name": "Customer Full 01",
                "street": "123 Main St",
                "city": "Metropolis",
                "country_code": "VN",
            },
            "lines": [
                {
                    "id": "line_01",
                    "product_code": "PCODE_01",
                    "sku": "SKU-PROD-1",
                    "name": "Product 1 Test",
                    "qty": 2.0,
                    "price_unit": 100.0,
                    "discount_amount": 20.0,
                },
                {
                    "id": "line_02",
                    "product_code": "PCODE_02",
                    "sku": "SKU-PROD-2",
                    "name": "Product 2 Test",
                    "qty": 1.0,
                    "price_unit": 50.0,
                    "discount_amount": 0.0,
                },
            ],
            "delivery": {
                "carrier": "Shopee Express",
                "amount": 30.0,
            },
            "discounts": [
                {
                    "name": 'Shopee Seller Voucher',
                    "amount": 10.0,
                }
            ],
            "amount_total": 255.0,
        }

        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        self.assertEqual(record.state, "done")
        self.assertTrue(record.order_id)
        order = record.order_id

        self.assertEqual(order.omni_store_id, self.store)
        self.assertEqual(order.omni_external_ref, "REF_FULL_01")
        self.assertEqual(order.omni_payment_method, "ShopeePay")
        self.assertFalse(order.omni_state_error)
        self.assertEqual(order.carrier_id.name, "Shopee Express")
        self.assertEqual(order.currency_id, self.currency_usd)

        # Verify lines
        prod_line_1 = order.order_line.filtered(lambda line: line.product_id == self.product_1)
        self.assertEqual(len(prod_line_1), 1)
        self.assertEqual(prod_line_1.product_uom_qty, 2.0)
        self.assertEqual(prod_line_1.price_unit, 100.0)
        self.assertEqual(prod_line_1.omni_external_id, "line_01")

        prod_line_2 = order.order_line.filtered(lambda line: line.product_id == self.product_2)
        self.assertEqual(len(prod_line_2), 1)
        self.assertEqual(prod_line_2.product_uom_qty, 1.0)
        self.assertEqual(prod_line_2.price_unit, 50.0)
        self.assertEqual(prod_line_2.omni_external_id, "line_02")

        # Line discount (20.0 negative) and Order discount (10.0 negative)
        disc_lines = order.order_line.filtered(lambda line: line.product_id == self.discount_product)
        self.assertEqual(len(disc_lines), 2)
        self.assertIn(-20.0, disc_lines.mapped("price_unit"))
        self.assertIn(-10.0, disc_lines.mapped("price_unit"))

        # Delivery line
        delivery_line = order.order_line.filtered(lambda line: line.is_delivery)
        self.assertEqual(len(delivery_line), 1)
        self.assertEqual(delivery_line.price_unit, 30.0)

        # Price difference:
        # Sum before diff: (2 * 100 - 20) + 50 - 10 + 30 = 250.0.
        # Target amount_total: 255.0 -> difference: +5.0
        diff_line = order.order_line.filtered(lambda line: line.product_id == self.pos_diff_product)
        self.assertEqual(len(diff_line), 1)
        self.assertEqual(diff_line.price_unit, 5.0)
        self.assertFalse(diff_line.tax_ids)

        self.assertAlmostEqual(order.amount_total, 255.0, places=2)

        # Verify sale.order external mapping
        mapped_order = self.env["sale.order"]._omni_from_external(self.store, "ORD_FULL_01")
        self.assertEqual(mapped_order, order)
        self.assertEqual(order.company_id, self.company)

    def test_02_negative_price_difference(self):
        """Order whose calculated lines total exceeds amount_total books negative difference."""
        contract = {
            "id": "ORD_NEG_DIFF_01",
            "ref": "ORD_NEG_DIFF_01",
            "amount_total": 95.0,
            "lines": [
                {
                    "id": "l1",
                    "product_code": "PCODE_01",
                    "sku": "SKU-PROD-1",
                    "name": "Product 1 Test",
                    "qty": 1.0,
                    "price_unit": 100.0,
                    "discount_amount": 0.0,
                }
            ],
        }

        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        order = record.order_id
        self.assertTrue(order)

        # Line is 100.0, expected total is 95.0 -> diff is -5.0
        neg_diff_line = order.order_line.filtered(lambda line: line.product_id == self.neg_diff_product)
        self.assertEqual(len(neg_diff_line), 1)
        self.assertEqual(neg_diff_line.price_unit, -5.0)
        self.assertFalse(neg_diff_line.tax_ids)
        self.assertAlmostEqual(order.amount_total, 95.0, places=2)

    def test_03_cancelled_order(self):
        """Cancelled order is created and immediately set to cancel state without workflow."""
        contract = {
            "id": "ORD_CANCEL_01",
            "ref": "ORD_CANCEL_01",
            "is_cancelled": True,
            "status": "CANCELLED",
            "amount_total": 100.0,
            "lines": [
                {
                    "id": "l_cancel",
                    "sku": "SKU-PROD-1",
                    "qty": 1.0,
                    "price_unit": 100.0,
                }
            ],
        }

        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        self.assertEqual(record.state, "done")
        order = record.order_id
        self.assertTrue(order)
        self.assertEqual(order.state, "cancel")

        mapped_order = self.env["sale.order"]._omni_from_external(self.store, "ORD_CANCEL_01")
        self.assertEqual(mapped_order, order)

    def test_sync_user_assigns_salesperson_after_cancel_and_status(self):
        """Own-documents salesman ACL: assign store.user_id only after cancel/status/mapping."""
        salesperson = self.env["res.users"].create({
            "name": "Store Salesperson",
            "login": "store_salesperson_omni",
            "email": "store_salesperson_omni@example.com",
            "company_id": self.company.id,
            "company_ids": [Command.set([self.company.id])],
            "group_ids": [Command.set([
                self.env.ref("base.group_user").id,
                self.env.ref("sales_team.group_sale_salesman").id,
            ])],
        })
        self.store.user_id = salesperson
        store = self.store.with_user(self.sync_user)
        cases = [
            ("ORD_SYNC_ASSIGN_CANCEL", {"is_cancelled": True, "status": "CANCELLED"}, "cancel"),
            ("ORD_SYNC_ASSIGN_STATUS", {"is_cancelled": False, "status": "READY_TO_SHIP"}, "draft"),
        ]
        for code, extra, expected_state in cases:
            with self.subTest(code=code):
                contract = {
                    "id": code,
                    "ref": code,
                    "amount_total": 100.0,
                    "lines": [{
                        "id": f"{code}-l1",
                        "sku": "SKU-PROD-1",
                        "qty": 1.0,
                        "price_unit": 100.0,
                    }],
                    **extra,
                }
                self.fake_adapter.orders = [contract]
                record = self.store._omni_create_input_record(contract)
                order = store._omni_create_order_from_input(record.with_user(self.sync_user))
                self.assertEqual(order.state, expected_state)
                self.assertEqual(order.user_id, salesperson)

    def test_04_missing_product_with_fallback(self):
        """Line with missing product uses fallback product and prefix [ref] name."""
        contract = {
            "id": "ORD_FALLBACK_01",
            "ref": "ORD_FALLBACK_01",
            "amount_total": 120.0,
            "lines": [
                {
                    "id": "l_unmapped",
                    "product_code": "UNKNOWN_CODE_99",
                    "sku": "UNKNOWN-SKU-99",
                    "name": "Custom Unmapped Item",
                    "qty": 1.0,
                    "price_unit": 120.0,
                }
            ],
        }

        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        order = record.order_id
        self.assertTrue(order)
        line = order.order_line
        self.assertEqual(len(line), 1)
        self.assertEqual(line.product_id, self.fallback_product)
        self.assertEqual(line.name, "[UNKNOWN-SKU-99] Custom Unmapped Item")

    def test_05_missing_product_without_fallback(self):
        """Missing product without fallback raises OmniProductNotFound and fails job."""
        self.store.fallback_product_id = False

        contract = {
            "id": "ORD_NO_FALLBACK_01",
            "ref": "ORD_NO_FALLBACK_01",
            "amount_total": 100.0,
            "lines": [
                {
                    "id": "l_fail",
                    "product_code": "UNKNOWN_NO_FALLBACK",
                    "sku": "NO-SKU",
                    "name": "Should Fail",
                    "qty": 1.0,
                    "price_unit": 100.0,
                }
            ],
        }

        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        order_count = self.env["sale.order"].search_count([])
        partner_count = self.env["res.partner"].search_count([])

        self.perform_jobs(catch_exceptions=True)

        self.assertEqual(record.state, "failed")
        self.assertFalse(record.order_id)
        self.assertIn("Product not found", record.last_error or "")
        self.assertEqual(self.env["sale.order"].search_count([]), order_count)
        self.assertEqual(self.env["res.partner"].search_count([]), partner_count)

    def test_06_job_idempotency_two_runs_one_order(self):
        """Running order creation job twice on the same record produces exactly one order and mapping."""
        contract = {
            "id": "ORD_IDEMP_01",
            "ref": "ORD_IDEMP_01",
            "amount_total": 100.0,
            "lines": [
                {
                    "id": "l_idemp",
                    "sku": "SKU-PROD-1",
                    "qty": 1.0,
                    "price_unit": 100.0,
                }
            ],
        }

        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        initial_order_count = self.env["sale.order"].search_count([])

        # First run via perform_jobs
        self.perform_jobs()
        self.assertEqual(record.state, "done")
        order_1 = record.order_id
        self.assertTrue(order_1)
        self.assertEqual(self.env["sale.order"].search_count([]), initial_order_count + 1)

        # Second run calling record.process() again to enqueue another job and perform it
        record.process()
        self.perform_jobs()
        self.assertEqual(record.order_id, order_1)
        self.assertEqual(self.env["sale.order"].search_count([]), initial_order_count + 1)

        # Third run calling the job method directly on the same record
        order_2 = self.store._omni_create_order_from_input(record)
        self.assertEqual(order_1, order_2)
        self.assertEqual(self.env["sale.order"].search_count([]), initial_order_count + 1)

        # External mapping should be unique
        mappings = self.env["omni.external.mapping"].search([
            ("store_id", "=", self.store.id),
            ("res_model", "=", "sale.order"),
            ("code", "=", "ORD_IDEMP_01"),
        ])
        self.assertEqual(len(mappings), 1)

    def test_07_reload_order_with_fresh_adapter_data(self):
        """When update_required is True, adapter.receive_order loads fresh data before building order."""
        initial_raw = {
            "id": "ORD_RELOAD_01",
            "ref": "ORD_RELOAD_01",
            "amount_total": 100.0,
            "lines": [
                {
                    "id": "l_init",
                    "sku": "SKU-PROD-1",
                    "qty": 1.0,
                    "price_unit": 100.0,
                }
            ],
        }

        complete_raw = {
            "id": "ORD_RELOAD_01",
            "ref": "ORD_RELOAD_01",
            "amount_total": 120.0,
            "lines": [
                {
                    "id": "l_init",
                    "sku": "SKU-PROD-1",
                    "qty": 1.0,
                    "price_unit": 100.0,
                    "discount_amount": 10.0,
                }
            ],
            "delivery": {
                "carrier": "Shopee Standard",
                "amount": 30.0,
            },
        }

        # Adapter returns complete_raw on receive_order("ORD_RELOAD_01")
        self.fake_adapter.orders = [complete_raw]

        record = self.store._omni_create_input_record(initial_raw)
        self.assertTrue(record.update_required)

        self.perform_jobs()

        self.assertEqual(record.state, "done")
        self.assertFalse(record.update_required)
        self.assertEqual(record.raw_data, complete_raw)

        order = record.order_id
        self.assertTrue(order)
        # Should have line discount and delivery line from the fresh data
        disc_lines = order.order_line.filtered(lambda line: line.product_id == self.discount_product)
        self.assertEqual(len(disc_lines), 1)
        self.assertEqual(disc_lines.price_unit, -10.0)

        delivery_line = order.order_line.filtered(lambda line: line.is_delivery)
        self.assertEqual(len(delivery_line), 1)
        self.assertEqual(delivery_line.price_unit, 30.0)
        self.assertAlmostEqual(order.amount_total, 120.0, places=2)

    def test_staff_import_and_retry_use_channel_data(self):
        """A staff import still builds the order, and a retry reloads it instead of trusting stored data."""
        staff = self.shopee_bot
        self.assertFalse(staff.has_group("omni_core.group_omni_manager"))

        def contract(code, price):
            return {"id": code, "ref": code, "amount_total": price, "lines": [
                {"id": f"{code}-l1", "sku": "SKU-PROD-1", "qty": 1.0, "price_unit": price}]}

        self.fake_adapter.orders = [contract("ORD_STAFF_NEW", 100.0), contract("ORD_STAFF_RETRY", 100.0)]
        imported = self.store.with_user(staff)._omni_create_input_record(contract("ORD_STAFF_NEW", 100.0))
        self.assertEqual((imported.env.uid, imported.env.su), (staff.id, False))
        stale = self.env["omni.input.record"].create({
            "store_id": self.store.id, "name": "ORD_STAFF_RETRY",
            "raw_data": contract("ORD_STAFF_RETRY", 1.0), "update_required": False,
        }).with_user(staff)
        self.assertTrue(stale.action_retry())
        self.perform_jobs()
        for record in (imported, stale):
            with self.subTest(order=record.name):
                self.assertEqual(record.state, "done")
                self.assertEqual(record.sudo().order_id.amount_total, 100.0)
                self.assertEqual(record.sudo().order_id.create_uid, staff)

    def test_07b_reload_order_unwraps_wrapped_adapter_payload(self):
        """When adapter.receive_order returns wrapped payload {'id': ..., 'data': detail},
        input record raw_data is stored unwrapped and order_status is preserved."""
        initial_raw = {
            "id": "ORD_WRAPPED_01",
            "ref": "ORD_WRAPPED_01",
            "order_status": "READY_TO_SHIP",
            "amount_total": 100.0,
            "lines": [
                {
                    "id": "l_w1",
                    "sku": "SKU-PROD-1",
                    "qty": 1.0,
                    "price_unit": 100.0,
                }
            ],
        }
        detail_raw = {
            "id": "ORD_WRAPPED_01",
            "ref": "ORD_WRAPPED_01",
            "order_status": "PROCESSED",
            "amount_total": 100.0,
            "lines": [
                {
                    "id": "l_w1",
                    "sku": "SKU-PROD-1",
                    "qty": 1.0,
                    "price_unit": 100.0,
                }
            ],
        }
        wrapped_payload = {
            "id": "ORD_WRAPPED_01",
            "data": detail_raw,
            "updated_at": 1700000000,
            "created_at": 1699990000,
        }
        self.fake_adapter.orders = [wrapped_payload]
        record = self.store._omni_create_input_record(initial_raw)
        self.assertTrue(record.update_required)

        self.perform_jobs()

        self.assertEqual(record.state, "done")
        self.assertFalse(record.update_required)
        self.assertNotIn("data", record.raw_data)
        self.assertEqual(record.raw_data, detail_raw)
        self.assertEqual(record._to_dict().get("order_status"), "PROCESSED")

    def test_08_reload_order_not_found_on_channel_fails_job(self):
        """When update_required is True and order is missing on adapter, job fails."""
        initial_raw = {
            "id": "ORD_GONE_01",
            "ref": "ORD_GONE_01",
            "amount_total": 100.0,
            "lines": [],
        }

        self.fake_adapter.orders = []  # No order returned by adapter

        record = self.store._omni_create_input_record(initial_raw)
        self.assertTrue(record.update_required)
        order_count = self.env["sale.order"].search_count([])
        partner_count = self.env["res.partner"].search_count([])

        self.perform_jobs(catch_exceptions=True)

        self.assertEqual(record.state, "failed")
        self.assertFalse(record.order_id)
        self.assertIn("no longer exists on the channel", record.last_error or "")
        self.assertEqual(self.env["sale.order"].search_count([]), order_count)
        self.assertEqual(self.env["res.partner"].search_count([]), partner_count)

    def test_09_auto_create_products_hook(self):
        """When auto_create_products is True, _omni_create_product hook is invoked."""
        self.store.auto_create_products = True
        new_prod = self.env["product.product"].create({
            "name": "Auto Created Product",
            "default_code": "SKU-AUTO-PROD",
            "type": "consu",
            "company_id": self.company.id,
            "taxes_id": [Command.clear()],
        })
        contract = {
            "id": "ORD_AUTO_PROD_01",
            "ref": "ORD_AUTO_PROD_01",
            "amount_total": 80.0,
            "lines": [
                {
                    "id": "l_auto",
                    "product_code": "PCODE_AUTO_UNKNOWN",
                    "sku": "SKU-UNKNOWN-UNMAPPED",
                    "name": "Auto Created Product",
                    "qty": 1.0,
                    "price_unit": 80.0,
                }
            ],
        }
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)

        def create_prod_and_map(line_dict):
            new_prod._omni_create_mapping(self.store, code=line_dict["product_code"], reference=line_dict["sku"])
            return new_prod

        with patch.object(type(self.store), "_omni_create_product", side_effect=create_prod_and_map) as mock_create:
            self.perform_jobs()
            mock_create.assert_called_once()

        self.assertEqual(record.state, "done")
        self.assertEqual(record.order_id.order_line.product_id, new_prod)

    def test_10_post_create_order_hook_invoked(self):
        """Hook _omni_post_create_order is called with created sale.order and contract dict."""
        contract = {
            "id": "ORD_HOOK_01",
            "ref": "ORD_HOOK_01",
            "amount_total": 50.0,
            "lines": [
                {
                    "id": "l_hook",
                    "sku": "SKU-PROD-1",
                    "qty": 1.0,
                    "price_unit": 50.0,
                }
            ],
        }
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)

        with patch.object(type(self.store), "_omni_post_create_order") as mock_post:
            self.perform_jobs()
            mock_post.assert_called_once()
            called_order, called_data = mock_post.call_args[0]
            self.assertEqual(called_order, record.order_id)
            self.assertEqual(called_data["id"], "ORD_HOOK_01")

    def test_11_order_line_and_discount_taxes(self):
        """Order line taxes are applied and line discount shares parent line taxes."""
        tax_10 = self.env["account.tax"].create({
            "name": "Tax 10%",
            "amount": 10.0,
            "amount_type": "percent",
            "type_tax_use": "sale",
            "company_id": self.company.id,
        })
        taxed_product = self.env["product.product"].create({
            "name": "Taxed Product",
            "default_code": "SKU-TAXED",
            "type": "consu",
            "company_id": self.company.id,
            "taxes_id": [Command.set([tax_10.id])],
        })
        contract = {
            "id": "ORD_TAX_01",
            "ref": "ORD_TAX_01",
            "amount_total": 99.0,  # 100 + 10 tax - 10 disc - 1 disc tax = 99
            "lines": [
                {
                    "id": "l_tax",
                    "sku": "SKU-TAXED",
                    "qty": 1.0,
                    "price_unit": 100.0,
                    "discount_amount": 10.0,
                }
            ],
        }
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        self.assertEqual(record.state, "done")
        order = record.order_id
        prod_line = order.order_line.filtered(lambda line: line.product_id == taxed_product)
        disc_line = order.order_line.filtered(lambda line: line.product_id == self.discount_product)
        self.assertEqual(prod_line.tax_ids, tax_10)
        self.assertEqual(disc_line.tax_ids, tax_10)
        self.assertAlmostEqual(order.amount_total, 99.0, places=2)

    def test_12_date_order_parsing(self):
        """Order date supports integer timestamps."""
        contract = {
            "id": "ORD_DATE_01",
            "ref": "ORD_DATE_01",
            "date_order": 1730713800,  # 2024-11-04 09:50:00 UTC
            "amount_total": 50.0,
            "lines": [{"id": "l1", "sku": "SKU-PROD-1", "qty": 1.0, "price_unit": 50.0}],
        }
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        self.assertEqual(record.state, "done")
        self.assertEqual(record.order_id.date_order, datetime(2024, 11, 4, 9, 50, 0))

    def test_13_zero_amount_total_reconciliation(self):
        """Order with 100-unit line and amount_total=0 creates -100 diff line making order total 0."""
        contract = {
            "id": "ORD_ZERO_TOTAL_01",
            "ref": "ORD_ZERO_TOTAL_01",
            "amount_total": 0.0,
            "lines": [
                {
                    "id": "l_zero",
                    "sku": "SKU-PROD-1",
                    "qty": 1.0,
                    "price_unit": 100.0,
                }
            ],
        }
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        self.assertEqual(record.state, "done")
        order = record.order_id
        self.assertTrue(order)
        self.assertAlmostEqual(order.amount_total, 0.0, places=2)
        diff_line = order.order_line.filtered(lambda line: line.product_id == self.neg_diff_product)
        self.assertEqual(len(diff_line), 1)
        self.assertEqual(diff_line.price_unit, -100.0)
        self.assertFalse(diff_line.tax_ids)

    def test_14_missing_pricelist_for_currency_fails_job(self):
        """When contract currency has no matching pricelist for store company, job fails with OmniError."""
        vnd_currency = self.env["res.currency"].with_context(
            active_test=False
        ).search([("name", "=", "VND")], limit=1)
        if not vnd_currency:
            vnd_currency = self.env["res.currency"].create({
                "name": "VND",
                "symbol": "₫",
                "rounding": 1.0,
            })
        vnd_currency.active = True
        self.env["product.pricelist"].search([
            ("currency_id", "=", vnd_currency.id),
            ("company_id", "in", [self.company.id, False]),
        ]).unlink()

        contract = {
            "id": "ORD_NO_PRICELIST_01",
            "ref": "ORD_NO_PRICELIST_01",
            "currency": "VND",
            "amount_total": 100000.0,
            "lines": [
                {
                    "id": "l_curr",
                    "sku": "SKU-PROD-1",
                    "qty": 1.0,
                    "price_unit": 100000.0,
                }
            ],
        }
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        order_count = self.env["sale.order"].search_count([])

        self.perform_jobs(catch_exceptions=True)

        self.assertEqual(record.state, "failed")
        self.assertFalse(record.order_id)
        self.assertEqual(self.env["sale.order"].search_count([]), order_count)
        self.assertIn("No pricelist found for currency 'VND'", record.last_error or "")

    def test_15_store_check_company_on_sale_order(self):
        """Assigning a store of Company B to an order of Company A raises ValidationError."""
        store_b = self.env["omni.store"].create({
            "name": "Store Company B Check",
            "channel": "none",
            "company_id": self.company_b.id,
        })
        order_a = self.env["sale.order"].create({
            "partner_id": self.env["res.partner"].create({"name": "Cust Check Co"}).id,
            "company_id": self.company.id,
        })
        with self.assertRaises((UserError, ValidationError)):
            order_a.omni_store_id = store_b

    def test_16_company_currency_order_without_pricelist_succeeds(self):
        """When contract currency equals company currency and no pricelist exists, order uses company currency."""
        # Enable pricelist group for test user
        pricelist_group = self.env.ref("product.group_product_pricelist", raise_if_not_found=False)
        if pricelist_group:
            self.env.user.write({"group_ids": [Command.link(pricelist_group.id)]})

        company_currency = self.store.company_id.currency_id
        foreign_curr_name = "EUR" if company_currency.name == "USD" else "USD"
        foreign_currency = self.env["res.currency"].with_context(active_test=False).search(
            [("name", "=", foreign_curr_name)], limit=1
        )
        if not foreign_currency:
            foreign_currency = self.env["res.currency"].create({
                "name": foreign_curr_name,
                "symbol": "€" if foreign_curr_name == "EUR" else "$",
                "rounding": 0.01,
            })
        foreign_currency.active = True

        foreign_pricelist = self.env["product.pricelist"].create({
            "name": f"Foreign {foreign_curr_name} Pricelist",
            "currency_id": foreign_currency.id,
            "company_id": self.store.company_id.id,
        })

        # Archive any pricelists for company in company_currency
        existing_pricelists = self.env["product.pricelist"].search([
            ("currency_id", "=", company_currency.id),
            ("company_id", "in", [self.store.company_id.id, False]),
        ])
        existing_pricelists.write({"active": False})
        self.addCleanup(lambda: existing_pricelists.write({"active": True}))

        # Pre-create mapped buyer with foreign pricelist assigned
        buyer_partner = self.env["res.partner"].create({
            "name": "Buyer With Foreign Pricelist",
            "property_product_pricelist": foreign_pricelist.id,
        })
        buyer_partner._omni_create_mapping(self.store, code="buyer_comp_curr_01")

        contract = {
            "id": "ORD_COMP_CURR_NO_PL_01",
            "ref": "ORD_COMP_CURR_NO_PL_01",
            "currency": company_currency.name,
            "customer": {
                "id": "buyer_comp_curr_01",
                "name": "Buyer With Foreign Pricelist",
            },
            "amount_total": 100.0,
            "lines": [
                {
                    "id": "l_comp_curr",
                    "sku": "SKU-PROD-1",
                    "qty": 1.0,
                    "price_unit": 100.0,
                }
            ],
        }
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()

        self.assertEqual(record.state, "done")
        order = record.order_id
        self.assertTrue(order)
        self.assertEqual(order.currency_id, company_currency)
        self.assertFalse(order.pricelist_id)

    def test_line_product_resolved_once_per_line(self):
        """F4: _omni_get_line_product is called once per order line in core order build."""
        contract = {
            "id": "ORD_PERF_CORE_01",
            "ref": "ORD_PERF_CORE_01",
            "amount_total": 200.0,
            "lines": [
                {"id": "l_perf_1", "sku": "SKU-PROD-1", "qty": 1.0, "price_unit": 100.0},
                {"id": "l_perf_2", "sku": "SKU-PROD-2", "qty": 1.0, "price_unit": 100.0},
            ],
        }
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)

        with patch.object(
            type(self.store), "_omni_get_line_product", side_effect=self.store._omni_get_line_product
        ) as spy:
            order = self.store._omni_create_order_from_input(record)
            self.assertTrue(order)
            self.assertEqual(spy.call_count, 2, f"_omni_get_line_product was called {spy.call_count} times; expected 2")

    def test_hook_discount_line_vals_default_unchanged(self):
        """The default order-discount hook returns one untaxed-by-default line per discount, as before TAX-01."""
        order = self.env["sale.order"].new({})
        data = {"discounts": [{"amount": 10.0, "name": "Voucher"}, {"amount": 0.0}, {"amount": 4.0}]}
        result = self.store._omni_create_order_discount_line_vals(order, data, [])
        self.assertEqual([vals["price_unit"] for vals in result], [-10.0, -4.0])
        for vals in result:
            self.assertEqual(vals["product_id"], self.discount_product.id)
            self.assertEqual(vals["product_uom_qty"], 1.0)
        self.assertEqual(self.store._omni_create_order_discount_line_vals(order, {}, []), [])

    def test_hook_price_difference_vals_default_ignores_tolerance(self):
        """The default difference hook always returns a line, whatever the tolerance of the store."""
        order = self.env["sale.order"].new({})
        self.assertEqual(self.store.price_difference_tolerance, 10.0)
        vals = self.store._omni_prepare_price_difference_vals(order, 3.0, {})
        self.assertEqual((vals["product_id"], vals["price_unit"]), (self.pos_diff_product.id, 3.0))
        self.assertEqual(vals["tax_ids"], [Command.clear()])
        vals = self.store._omni_prepare_price_difference_vals(order, -3.0, {})
        self.assertEqual((vals["product_id"], vals["price_unit"]), (self.neg_diff_product.id, -3.0))
