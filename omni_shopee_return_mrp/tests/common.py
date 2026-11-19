# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-instance-attributes,duplicate-code
"""Kit fixtures for the phantom BoM return gate."""
from odoo import fields
from odoo.fields import Command

from odoo.addons.omni_shopee_return.tests.common import ReturnCase  # pylint: disable=import-error,no-name-in-module


class KitReturnCase(ReturnCase):
    """Sell, deliver and return a phantom kit through the real Odoo chain."""

    @classmethod
    def setUpClass(cls):  # pylint: disable=invalid-name
        """Build two storable components and the storable Combo A kit (1 B + 2 C)."""
        super().setUpClass()
        cls.comp_b = cls._make_component("Kit Component B", 50000)
        cls.comp_c = cls._make_component("Kit Component C", 20000)
        cls.combo_a = cls._make_combo("Combo A", cls.comp_b, cls.comp_c)

    @classmethod
    def _make_component(cls, name, standard_price, uom=None):
        values = {
            "name": name, "is_storable": True, "categ_id": cls.category.id,
            "standard_price": standard_price, "list_price": standard_price,
            "invoice_policy": "delivery", "company_id": cls.company.id,
            "taxes_id": [Command.clear()], "supplier_taxes_id": [Command.clear()],
        }
        if uom:
            values["uom_id"] = uom.id
        return cls.env["product.product"].create(values)

    @classmethod
    def _make_combo(cls, name, component_b, component_c, is_storable=True):
        combo = cls.env["product.product"].create({
            "name": name, "is_storable": is_storable, "categ_id": cls.category.id,
            "list_price": 100000, "invoice_policy": "delivery",
            "company_id": cls.company.id, "taxes_id": [Command.clear()],
            "supplier_taxes_id": [Command.clear()],
        })
        cls.env["mrp.bom"].create({
            "product_tmpl_id": combo.product_tmpl_id.id, "product_id": combo.id,
            "type": "phantom", "product_qty": 1, "company_id": cls.company.id,
            "bom_line_ids": [
                Command.create({
                    "product_id": component_b.id, "product_qty": 1,
                    "uom_id": component_b.uom_id.id,
                }),
                Command.create({
                    "product_id": component_c.id, "product_qty": 2,
                    "uom_id": component_c.uom_id.id,
                }),
            ],
        })
        return combo

    def receive_stock(self, product, quantity, unit_cost):
        """Receive physical stock at an explicit cost, as in Odoo's valuation fixtures."""
        move = self.env["stock.move"].create({
            "product_id": product.id, "product_uom_qty": quantity,
            "uom_id": product.uom_id.id, "quantity": quantity,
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

    def make_kit_origin(self, product=None, qty=1, deliver=True, invoice=True):
        """Create, deliver and optionally invoice a sale of one kit product."""
        product = product or self.combo_a
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id, "company_id": self.company.id,
            "warehouse_id": self.warehouse.id, "omni_store_id": self.shopee_store.id,
            "order_line": [Command.create({
                "product_id": product.id, "product_uom_qty": qty,
                "price_unit": 100000, "tax_ids": [Command.clear()],
            })],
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

    def make_kit_return(self, origin, qty, confirm=True):
        """Create the slice-2 return order for one kit line."""
        return self.make_return(origin, {origin.order_line: qty}, confirm=confirm)

    def receive(self, return_so, quantities):
        """Validate the open return receipt with these quantities, leaving the rest on a backorder."""
        picking = return_so.picking_ids.filtered(lambda item: item.state not in ("done", "cancel"))
        self.assertEqual(len(picking), 1)
        for move in picking.move_ids:
            quantity = quantities.get(move.product_id, 0)
            move.write({"quantity": quantity, "picked": quantity > 0})
        picking.with_context(cancel_backorder=False)._action_done()
        self.assertEqual(picking.state, "done")
        return picking

    def _set_invoice_policy(self, product, policy):
        (product | self.comp_b | self.comp_c).write({"invoice_policy": policy})

    def _set_bom_qty(self, product, component, quantity):
        product.bom_ids.bom_line_ids.filtered(
            lambda bom_line: bom_line.product_id == component,
        ).product_qty = quantity

    def _deliver(self, order, quantities):
        picking = order.picking_ids.filtered(lambda item: item.state not in ("done", "cancel"))
        for move in picking.move_ids:
            move.write({"quantity": quantities.get(move.product_id, 0.0), "picked": True})
        picking.with_context(cancel_backorder=True)._action_done()
        self.assertEqual(picking.state, "done")
        return picking
