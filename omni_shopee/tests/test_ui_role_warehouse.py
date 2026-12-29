# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Exercise the resolved transfer form with only warehouse privileges."""
from odoo.fields import Command
from odoo.tests.common import TransactionCase, new_test_user, tagged

from .ui_view_common import view_arch_and_specification


@tagged('post_install', '-at_install')
class TestWarehousePickingView(TransactionCase):
    """Warehouse users can open deliveries without access to the Omni app."""

    def test_warehouse_reads_picking_form(self):
        """Read both delivery variants with a cold cache and verify their Shopee flag."""
        warehouse_user = new_test_user(self.env, login='ui_warehouse', groups='stock.group_stock_user')
        store = self.env['omni.store'].create({
            'name': 'Warehouse UI Shopee', 'channel': 'shopee', 'shopee_shop_id': 'warehouse-ui',
        })
        partner = self.env['res.partner'].create({'name': 'Warehouse UI Customer'})
        orders = self.env['sale.order'].create([
            {'partner_id': partner.id, 'omni_store_id': store.id},
            {'partner_id': partner.id},
        ])
        product = self.env['product.product'].create({'name': 'Warehouse UI Item', 'is_storable': True})
        pickings = self.env['stock.picking'].create([{
            'picking_type_id': self.env.ref('stock.picking_type_out').id,
            'location_id': self.env.ref('stock.stock_location_stock').id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'sale_id': order.id,
            'move_ids': [Command.create({'product_id': product.id, 'product_uom_qty': 1})],
        } for order in orders])
        self.assertEqual(len(pickings.exists()), 2)

        model = pickings.with_user(warehouse_user)
        view = self.env.ref('stock.view_picking_form')
        _arch, spec = view_arch_and_specification(model, view.id, 'form')
        field = 'omni_shopee_is_picking'
        for required in (field, 'omni_shopee_label_status', 'omni_shopee_awb_attachment_id'):
            self.assertIn(required, spec, f'Warehouse picking form is missing {required}')

        self.env.flush_all()
        self.env.invalidate_all()
        rows = model.web_read(spec)
        self.assertEqual({row['id']: row[field] for row in rows}, {
            pickings[0].id: True,
            pickings[1].id: False,
        })
        menus = self.env['ir.ui.menu'].with_user(warehouse_user).load_web_menus(debug=False)
        self.assertNotIn(self.env.ref('omni_core.menu_omni_root').id, menus)
