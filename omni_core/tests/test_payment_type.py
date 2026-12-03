# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,missing-function-docstring
"""COD-01: the payment type of an order is classified by the channel parser, never defaulted (AC-SA1)."""
from odoo.fields import Command
from odoo.tests.common import tagged

from .common import OmniCase


@tagged("post_install", "-at_install")
class TestOmniPaymentType(OmniCase):
    """``omni_payment_type`` stays False until a channel classifies the order; "unknown" is a parser verdict."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.fallback_product = cls.env["product.product"].create({
            "name": "Payment Type Fallback", "type": "service", "company_id": cls.company.id,
            "taxes_id": [Command.clear()],
        })
        cls.store.fallback_product_id = cls.fallback_product

    def contract(self, order_id, **extra):
        return {"id": order_id, "ref": order_id, "amount_total": 10.0, "payment_method": "Some label",
                "lines": [{"id": f"l-{order_id}", "sku": "NO-SUCH-SKU", "qty": 1.0, "price_unit": 10.0}], **extra}

    def imported(self, order_id, **extra):
        contract = self.contract(order_id, **extra)
        self.fake_adapter.orders = [contract]
        record = self.store._omni_create_input_record(contract)
        self.perform_jobs()
        return record.order_id

    def test_field_has_no_default(self):
        field = self.env["sale.order"]._fields["omni_payment_type"]
        self.assertFalse(field.default)
        self.assertNotIn("omni_payment_type", self.env["sale.order"].default_get(["omni_payment_type"]))
        self.assertIs(self.env["sale.order"].new({}).omni_payment_type, False)
        self.assertEqual([key for key, _label in field.selection], ["cod", "online", "unknown"])
        self.assertTrue(field.index)
        self.assertFalse(field.copy)

    def test_an_order_created_by_hand_is_not_classified(self):
        order = self.env["sale.order"].create({"partner_id": self.env.user.partner_id.id})
        self.assertIs(order.omni_payment_type, False)

    def test_imported_order_takes_the_parser_value(self):
        for index, payment_type in enumerate(("cod", "online", "unknown")):
            with self.subTest(payment_type=payment_type):
                order = self.imported(f"PT-{index}", payment_type=payment_type)
                self.assertEqual(order.omni_payment_type, payment_type)
                self.assertEqual(order.omni_payment_method, "Some label", "the raw label is kept")

    def test_a_parser_without_payment_type_leaves_the_order_unclassified(self):
        order = self.imported("PT-NONE")
        self.assertIs(order.omni_payment_type, False)

    def test_an_invalid_value_is_ignored_with_a_warning(self):
        with self.assertLogs("odoo.addons.omni_core.models.omni_store_order", level="WARNING") as logs:
            order = self.imported("PT-BAD", payment_type="cash")
        self.assertIs(order.omni_payment_type, False)
        self.assertTrue(any("payment_type" in line for line in logs.output))

    def test_copy_does_not_carry_the_classification(self):
        order = self.imported("PT-COPY", payment_type="cod")
        self.assertIs(order.copy().omni_payment_type, False)

    def test_views(self):
        views = self.env["sale.order"].get_views([(False, "list"), (False, "form"), (False, "search")])["views"]
        for view_type in ("list", "form"):
            self.assertIn('name="omni_payment_type"', views[view_type]["arch"], view_type)
        for name in ("omni_payment_cod", "omni_payment_online", "omni_group_payment_type"):
            self.assertIn(f'name="{name}"', views["search"]["arch"])
