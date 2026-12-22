# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,invalid-name,import-error,no-name-in-module,missing-function-docstring
"""Fixtures of the profit and loss report: real sales, stock moves, escrows and wallet rows, no marketplace call."""
from odoo.fields import Command
from odoo.tests import tagged

from odoo.addons.omni_shopee_wallet.tests.common import ShopeeWalletCase


@tagged('post_install', '-at_install')
class PnlCase(ShopeeWalletCase):
    """Build orders the way the importer does and read them back through the report."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.stock_product = cls.env['product.product'].create({
            'name': 'Report stock item', 'is_storable': True, 'categ_id': cls.category.id,
            'standard_price': 63000, 'list_price': 110000, 'invoice_policy': 'delivery',
            'company_id': cls.company.id, 'taxes_id': [Command.clear()], 'supplier_taxes_id': [Command.clear()],
        })
        cls.Report = cls.env['omni.shopee.pnl.report']

    def row(self, order):
        """The single report row of a sale order. The view is read from the database: flush what the test wrote and
        drop what an earlier read cached, since a database view tells the ORM nothing about what changed it."""
        self.env.flush_all()
        self.env.invalidate_all()
        rows = self.Report.search([('order_id', '=', order.id)])
        self.assertEqual(len(rows), 1, 'one row per sold order')
        return rows

    def receive_stock(self, quantity, unit_cost, product=None):
        """Receive a storable product (the report stock item by default) at an explicit cost (the shared ``receive``
        serves the service product)."""
        product = product or self.stock_product
        move = self.env['stock.move'].create({
            'product_id': product.id, 'product_uom_qty': quantity,
            'uom_id': product.uom_id.id, 'quantity': quantity,
            'location_id': self.env.ref('stock.stock_location_suppliers').id,
            'location_dest_id': self.warehouse.lot_stock_id.id,
            'picking_type_id': self.warehouse.in_type_id.id, 'company_id': self.company.id,
            'value_manual': quantity * unit_cost, 'price_unit': unit_cost,
        })
        move._action_confirm()
        move.picked = True
        move._action_done()
        return move

    def stock_order(self, order_sn, qty=2, price=110000, deliver=True, pricelist=None):
        """A confirmed sale of the storable product, delivered from stock at its standard cost."""
        self.receive_stock(10, self.stock_product.standard_price)
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'company_id': self.company.id,
            'warehouse_id': self.warehouse.id, 'omni_store_id': self.shopee_store.id,
            'pricelist_id': (pricelist or self.company_pricelist).id,
            'order_line': [Command.create({
                'product_id': self.stock_product.id, 'product_uom_qty': qty, 'price_unit': price,
                'tax_ids': [Command.clear()],
            })],
        })
        order.action_confirm()
        order._omni_create_mapping(self.shopee_store, order_sn)
        if deliver:
            self.validate_picking(order.picking_ids)
        return order

    def partial_return(self, order, qty):
        """Take ``qty`` of the sold product back: a confirmed return order with its receipt done."""
        line = order.order_line
        ret = self.env['sale.order'].create({
            'partner_id': order.partner_id.id, 'company_id': order.company_id.id,
            'pricelist_id': order.pricelist_id.id, 'warehouse_id': order.warehouse_id.id,
            'omni_is_return': True, 'omni_return_origin_id': order.id,
            'order_line': [Command.create({
                'product_id': line.product_id.id, 'product_uom_qty': -qty, 'price_unit': line.price_unit,
                'tax_ids': [Command.clear()], 'omni_origin_line_id': line.id,
            })],
        })
        ret.action_confirm()
        for picking in ret.picking_ids.filtered(lambda p: p.state not in ('done', 'cancel')):
            self.validate_picking(picking)
        return ret
