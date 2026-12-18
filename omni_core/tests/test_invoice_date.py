# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code
"""Tests covering invoice date source resolution across omnichannel order statuses."""
from odoo import fields
from odoo.fields import Command
from odoo.tests.common import tagged

from .common import OmniCase


@tagged("post_install", "-at_install")
class TestOmniInvoiceDate(OmniCase):
    """Verify invoice date source resolution and invoice values for omnichannel orders."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.invoice_journal = cls.env["account.journal"].search([
            ("type", "=", "sale"),
            ("company_id", "=", cls.company.id),
        ], limit=1)
        if not cls.invoice_journal:
            cls.invoice_journal = cls.env["account.journal"].create({
                "name": "Omnichannel Sales Journal",
                "code": "OMS1",
                "type": "sale",
                "company_id": cls.company.id,
            })

        cls.partner = cls.env["res.partner"].create({
            "name": "Invoice Date Verification Partner",
            "company_id": cls.company.id,
        })
        cls.product = cls.env["product.product"].create({
            "name": "Invoice Test Item",
            "type": "consu",
            "company_id": cls.company.id,
            "taxes_id": [Command.clear()],
        })

    def setUp(self):
        super().setUp()
        test_order_datetime = fields.Datetime.to_datetime("2026-05-15 10:00:00")
        self.order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "omni_store_id": self.store.id,
            "company_id": self.company.id,
            "date_order": test_order_datetime,
            "order_line": [Command.create({
                "product_id": self.product.id,
                "product_uom_qty": 1.0,
                "price_unit": 100.0,
                "tax_ids": [Command.clear()],
            })],
        })

    def _create_status(self, code: str, **kwargs):
        vals = {
            "store_id": self.store.id,
            "code": code,
            "name": f"Status {code}",
            **kwargs,
        }
        return self.env["omni.order.state"].create(vals)

    def test_order_date_uses_sales_order_date(self):
        """When invoice_date_source is order_date, invoice_date matches the sale order date."""
        status = self._create_status(
            "TEST_ORDER_DATE",
            create_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
            invoice_date_source="order_date",
        )
        self.order._omni_set_status(status.code, None)

        self.assertEqual(self.order._omni_invoice_date_source(), "order_date")
        invoice_vals = self.order._prepare_invoice()
        tz_order = self.order.with_context(tz=self.store.shop_tz or "UTC")
        expected = fields.Date.context_today(tz_order, self.order.date_order)
        self.assertEqual(invoice_vals["invoice_date"], expected)

    def test_invoice_creation_date_uses_today(self):
        """When invoice_date_source is invoice_creation_date, invoice_date uses current context date."""
        historical_date = fields.Datetime.to_datetime("2020-03-10 09:30:00")
        self.order.write({"date_order": historical_date})
        status = self._create_status(
            "TEST_CREATION_DATE",
            create_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
            invoice_date_source="invoice_creation_date",
        )
        self.order._omni_set_status(status.code, None)

        self.assertEqual(self.order._omni_invoice_date_source(), "invoice_creation_date")
        invoice_vals = self.order._prepare_invoice()
        today = fields.Date.context_today(self.order)
        self.assertEqual(invoice_vals["invoice_date"], today)
        self.assertTrue(invoice_vals["invoice_date"] > fields.Date.to_date("2020-03-10"))

    def test_pipeline_defaults_to_order_date_without_sub_status(self):
        """An order with no applied status defaults invoice date source to order_date."""
        self.assertFalse(self.order.omni_state_ids)
        self.assertEqual(self.order._omni_invoice_date_source(), "order_date")
        invoice_vals = self.order._prepare_invoice()
        tz_order = self.order.with_context(tz=self.store.shop_tz or "UTC")
        expected = fields.Date.context_today(tz_order, self.order.date_order)
        self.assertEqual(invoice_vals["invoice_date"], expected)

    def test_invoice_date_uses_store_shop_tz_across_midnight_boundary(self):
        """An order at 18:00 UTC in Asia/Ho_Chi_Minh (01:00 next day) gets the next local day even with UTC user."""
        self.store.write({"shop_tz": "Asia/Ho_Chi_Minh"})
        self.order.write({"date_order": fields.Datetime.to_datetime("2026-05-31 18:00:00")})
        invoice_vals = self.order.with_context(tz="UTC")._prepare_invoice()
        self.assertEqual(invoice_vals["invoice_date"], fields.Date.to_date("2026-06-01"))

    def test_earlier_statuses_of_the_pipeline_do_not_hide_the_invoice_status(self):
        """Earlier statuses without invoicing do not mask the status that creates the invoice."""
        early_status = self._create_status("EARLY_INTENT")
        invoicing_status = self._create_status(
            "INVOICING_INTENT",
            create_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
            invoice_date_source="invoice_creation_date",
        )
        self.assertLess(early_status.id, invoicing_status.id)

        self.order._omni_set_status(early_status.code, None)
        self.order._omni_set_status(invoicing_status.code, None)

        self.assertEqual(self.order._omni_invoice_date_source(), "invoice_creation_date")
        invoice_vals = self.order._prepare_invoice()
        self.assertEqual(invoice_vals["invoice_date"], fields.Date.context_today(self.order))

    def test_a_status_without_an_invoice_step_does_not_set_the_source(self):
        """A status that has no active invoice step cannot dictate the invoice date source."""
        early_status = self._create_status(
            "LEFTOVER_STEP",
            create_invoice=False,
            invoice_date_source="order_date",
        )
        billing_status = self._create_status(
            "BILLING_STEP",
            create_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
            invoice_date_source="invoice_creation_date",
        )
        self.order._omni_set_status(early_status.code, None)
        self.order._omni_set_status(billing_status.code, None)

        self.assertEqual(self.order._omni_invoice_date_source(), "invoice_creation_date")

    def test_statuses_added_while_the_order_moves_on_keep_the_invoice_source(self):
        """When an order moves through successive statuses, the invoice source updates accordingly."""
        early_status = self._create_status("STAGE_ONE")
        later_status = self._create_status(
            "STAGE_TWO",
            create_invoice=True,
            invoice_journal_id=self.invoice_journal.id,
            invoice_date_source="invoice_creation_date",
        )

        self.order._omni_set_status(early_status.code, None)
        self.assertEqual(self.order._omni_invoice_date_source(), "order_date")

        self.order._omni_set_status(later_status.code, None)
        self.assertEqual(self.order.omni_state_ids, early_status | later_status)
        self.assertEqual(self.order._omni_invoice_date_source(), "invoice_creation_date")

    def test_the_source_defaults_to_order_date_when_no_status_creates_an_invoice(self):
        """If none of the applied order statuses create invoices, the source defaults to order_date."""
        single_status = self._create_status("NO_INVOICE_CONFIGURED", create_invoice=False)
        self.order._omni_set_status(single_status.code, None)

        self.assertEqual(self.order._omni_invoice_date_source(), "order_date")
