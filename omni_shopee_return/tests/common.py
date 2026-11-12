# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-instance-attributes
"""Minimal accounting and stock fixtures for the return valuation gate."""
from odoo import fields
from odoo.fields import Command

from odoo.addons.omni_core.tests.common import OmniCase  # pylint: disable=import-error,no-name-in-module
from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module


class ReturnCase(OmniCase):
    """Exercise real stock moves and accounting, without marketplace calls."""

    @classmethod
    def setUpClass(cls):  # pylint: disable=invalid-name
        """Build AVCO stock and the minimum accounts without a localization dependency."""
        super().setUpClass()
        cls.company.anglo_saxon_accounting = True
        cls.company.account_fiscal_country_id = cls.env.ref("base.vn")
        cls.shopee_store = cls.env["omni.store"].create({
            "name": "Return Gate Shopee", "channel": "shopee", "state": "active",
            "company_id": cls.company.id, "shopee_shop_id": "return-gate",
        })
        cls.accountant_b = cls.env["res.users"].create({
            "name": "Return Accountant B", "login": "return_accountant_b",
            "company_id": cls.company_b.id,
            "company_ids": [Command.set(cls.company_b.ids)],
            "group_ids": [Command.set([
                cls.env.ref("base.group_user").id,
                cls.env.ref("account.group_account_user").id,
            ])],
        })
        cls.receivable = cls._make_account("RTREC", "Return Gate Receivable", "asset_receivable", reconcile=True)
        cls.payable = cls._make_account("RTPAY", "Return Gate Payable", "liability_payable", reconcile=True)
        cls.stock_account = cls._make_account("RTSTK", "Return Gate Stock Valuation", "asset_current")
        cls.expense_account = cls._make_account("RTCOG", "Return Gate Cost of Goods Sold", "expense_direct_cost")
        cls.income_account = cls._make_account("RTINC", "Return Gate Sales", "income")
        cls.sale_journal = cls.env["account.journal"].create({
            "name": "Return Gate Sales", "code": "RTS", "type": "sale",
            "company_id": cls.company.id, "default_account_id": cls.income_account.id,
        })
        cls.stock_journal = cls.env["account.journal"].create({
            "name": "Return Gate Stock", "code": "RTK", "type": "general", "company_id": cls.company.id,
        })
        cls.category = cls.env["product.category"].create({
            "name": "Return Gate AVCO", "property_cost_method": "average", "property_valuation": "real_time",
            "property_stock_valuation_account_id": cls.stock_account.id,
            "property_account_expense_categ_id": cls.expense_account.id,
            "property_account_income_categ_id": cls.income_account.id,
            "property_stock_journal": cls.stock_journal.id,
        })
        cls.product = cls.env["product.product"].create({
            "name": "Return Gate Item", "is_storable": True, "categ_id": cls.category.id,
            "standard_price": 60000, "list_price": 100000, "invoice_policy": "delivery",
            "company_id": cls.company.id, "taxes_id": [Command.clear()],
            "supplier_taxes_id": [Command.clear()],
        })
        cls.partner = cls.env["res.partner"].create({
            "name": "Return Gate Customer", "property_account_receivable_id": cls.receivable.id,
            "property_account_payable_id": cls.payable.id,
        })
        cls.warehouse = cls.env["stock.warehouse"].search([("company_id", "=", cls.company.id)], limit=1)
        cls.customer_location = cls.env.ref("stock.stock_location_customers")

    @classmethod
    def _make_account(cls, code, name, account_type, **values):
        return cls.env["account.account"].create({
            "code": code, "name": name, "account_type": account_type,
            "company_ids": [Command.set(cls.company.ids)], **values,
        })

    def receive(self, quantity, unit_cost):
        """Receive actual stock at an explicit cost, as in Odoo's valuation fixtures."""
        move = self.env["stock.move"].create({
            "product_id": self.product.id, "product_uom_qty": quantity,
            "uom_id": self.product.uom_id.id, "quantity": quantity,
            "location_id": self.env.ref("stock.stock_location_suppliers").id,
            "location_dest_id": self.warehouse.lot_stock_id.id,
            "picking_type_id": self.warehouse.in_type_id.id,
            "company_id": self.company.id,
            "value_manual": quantity * unit_cost, "price_unit": unit_cost,
        })
        move._action_confirm()
        move.picked = True
        move._action_done()
        return move

    def validate_picking(self, picking):
        """Validate all demanded quantities using the normal picking action."""
        for move in picking.move_ids:
            move.write({"quantity": move.product_uom_qty, "picked": True})
        picking.button_validate()
        self.assertEqual(picking.state, "done")

    def make_origin(self, lines, deliver=True, invoice=True):
        """Create an original sale, optionally delivering and posting its invoice."""
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id, "company_id": self.company.id,
            "warehouse_id": self.warehouse.id, "omni_store_id": self.shopee_store.id,
            "order_line": [Command.create({
                "product_id": self.product.id, "product_uom_qty": quantity,
                "price_unit": price, "tax_ids": [Command.clear()],
            }) for price, quantity in lines],
        })
        order.action_confirm()
        if deliver:
            self.validate_picking(order.picking_ids)
        move = self.env["account.move"]
        if invoice:
            move = order._create_invoices()
            move.write({"journal_id": self.sale_journal.id, "invoice_date": fields.Date.today()})
            move.action_post()
        return order, move

    def make_return(self, origin, qtys, confirm=False):
        """Create a separate negative order linked to original sale lines."""
        order = self.env["sale.order"].create({
            "partner_id": origin.partner_id.id, "company_id": origin.company_id.id,
            "pricelist_id": origin.pricelist_id.id, "warehouse_id": origin.warehouse_id.id,
            "omni_is_return": True, "omni_return_origin_id": origin.id,
            "order_line": [Command.create({
                "product_id": line.product_id.id, "product_uom_qty": -abs(quantity),
                "product_uom_id": line.product_uom_id.id, "price_unit": line.price_unit,
                "tax_ids": [Command.set(line.tax_ids.ids)], "omni_origin_line_id": line.id,
            }) for line, quantity in qtys.items()],
        })
        if confirm:
            order.action_confirm()
        return order


class ShopeeReturnCase(ReturnCase):
    """Reuse the gate fixtures with the Shopee adapter and slice 1 mapping API."""

    def setUp(self):  # pylint: disable=invalid-name
        """Use the Shopee adapter, with network methods mocked by each test."""
        super().setUp()
        self.fake_adapter_patcher.stop()

    def _create_order(self, values):
        return self.env["sale.order"].create({
            "company_id": self.company.id, "warehouse_id": self.warehouse.id, **values,
        })

    def _create_product_mapping(self, product, code):
        return product._omni_create_mapping(self.shopee_store, code)

    def _create_order_mapping(self, order, code):
        return order._omni_create_mapping(self.shopee_store, code)

    def _perform_job(self, method, *args):
        job = Job(getattr(self.shopee_store, method), args=args, channel="root.shopee")
        job.store()
        return job.perform()
