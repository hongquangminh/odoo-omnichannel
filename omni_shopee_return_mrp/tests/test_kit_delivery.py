# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member
"""Kit sales use the same Shopee delivery paths as plain products."""

from unittest.mock import MagicMock, patch

from odoo.fields import Command
from odoo.tests.common import tagged

from .common import KitReturnCase


@tagged("post_install", "-at_install")
class TestKitDelivery(KitReturnCase):
    """Kit-only and mixed orders on FBM and FBS fulfillment paths."""

    def _plain_product(self):
        return self.env["product.product"].create({
            "name": "Plain add-on",
            "is_storable": True,
            "categ_id": self.category.id,
            "list_price": 10000,
            "company_id": self.company.id,
            "taxes_id": [Command.clear()],
        })

    def _confirm_and_get_out_picking(self, order):
        order.action_confirm()
        picking = order.picking_ids.filtered(lambda item: item.picking_type_code == "outgoing")
        self.assertTrue(picking)
        self.validate_picking(picking)
        return picking

    def test_kit_only_and_mixed_delivery_paths(self):
        """Kit-only and mixed orders export tracking on FBM and sync FBS tracking."""
        self.receive_stock(self.comp_b, 2, 50000)
        self.receive_stock(self.comp_c, 4, 20000)
        plain = self._plain_product()
        self.receive_stock(plain, 2, 1000)
        mock_adapter = MagicMock()
        mock_adapter.export_tracking.return_value = [{"tracking": "FBM-KIT-001", "carrier": "SPX"}]
        mock_adapter.get_tracking_number.return_value = {"tracking_number": "FBS-KIT-001"}

        with patch.object(type(self.shopee_store), "_omni_get_adapter", return_value=mock_adapter):
            kit_order = self.env["sale.order"].create({
                "partner_id": self.partner.id,
                "warehouse_id": self.warehouse.id,
                "omni_store_id": self.shopee_store.id,
                "omni_shopee_fulfillment_type": "fbm",
                "order_line": [Command.create({
                    "product_id": self.combo_a.id,
                    "product_uom_qty": 1,
                    "tax_ids": [Command.clear()],
                })],
            })
            kit_order._omni_create_mapping(self.shopee_store, "KIT-ONLY-01")
            kit_picking = self._confirm_and_get_out_picking(kit_order)
            kit_picking.action_shopee_ship_order()
            self.assertEqual(kit_picking.carrier_tracking_ref, "FBM-KIT-001")

            mixed_order = self.env["sale.order"].create({
                "partner_id": self.partner.id,
                "warehouse_id": self.warehouse.id,
                "omni_store_id": self.shopee_store.id,
                "omni_shopee_fulfillment_type": "fbm",
                "order_line": [
                    Command.create({
                        "product_id": self.combo_a.id,
                        "product_uom_qty": 1,
                        "tax_ids": [Command.clear()],
                    }),
                    Command.create({
                        "product_id": plain.id,
                        "product_uom_qty": 1,
                        "tax_ids": [Command.clear()],
                    }),
                ],
            })
            mixed_order._omni_create_mapping(self.shopee_store, "KIT-MIX-01")
            mixed_picking = self._confirm_and_get_out_picking(mixed_order)
            mixed_picking.action_shopee_ship_order()
            self.assertEqual(mixed_picking.carrier_tracking_ref, "FBM-KIT-001")

            fbs_order = self.env["sale.order"].create({
                "partner_id": self.partner.id,
                "warehouse_id": self.warehouse.id,
                "omni_store_id": self.shopee_store.id,
                "omni_shopee_fulfillment_type": "fbs",
                "order_line": [Command.create({
                    "product_id": self.combo_a.id,
                    "product_uom_qty": 1,
                    "tax_ids": [Command.clear()],
                })],
            })
            fbs_order._omni_create_mapping(self.shopee_store, "KIT-FBS-01")
            fbs_picking = self._confirm_and_get_out_picking(fbs_order)
            fbs_order._omni_set_status("SHIPPED")
            self.assertEqual(fbs_order.omni_shopee_tracking_ref, "FBS-KIT-001")
            self.assertEqual(fbs_picking.carrier_tracking_ref, "FBS-KIT-001")

    def test_mixed_fbs_delivery_syncs_tracking(self):
        """A kit plus a plain product on FBS gets its Shopee tracking on order and picking."""
        self.receive_stock(self.comp_b, 1, 50000)
        self.receive_stock(self.comp_c, 2, 20000)
        plain = self._plain_product()
        self.receive_stock(plain, 1, 1000)
        mock_adapter = MagicMock()
        mock_adapter.get_tracking_number.return_value = {"tracking_number": "FBS-MIX-001"}
        with patch.object(type(self.shopee_store), "_omni_get_adapter", return_value=mock_adapter):
            order = self.env["sale.order"].create({
                "partner_id": self.partner.id,
                "warehouse_id": self.warehouse.id,
                "omni_store_id": self.shopee_store.id,
                "omni_shopee_fulfillment_type": "fbs",
                "order_line": [
                    Command.create({
                        "product_id": product.id,
                        "product_uom_qty": 1,
                        "tax_ids": [Command.clear()],
                    })
                    for product in (self.combo_a, plain)
                ],
            })
            order._omni_create_mapping(self.shopee_store, "KIT-FBS-MIX-01")
            picking = self._confirm_and_get_out_picking(order)
            order._omni_set_status("SHIPPED")
        self.assertEqual(order.omni_shopee_tracking_ref, "FBS-MIX-001")
        self.assertEqual(picking.carrier_tracking_ref, "FBS-MIX-001")
        self.assertEqual(len(picking.move_ids), 3)
