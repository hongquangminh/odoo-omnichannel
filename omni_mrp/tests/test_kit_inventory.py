# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods
"""Kit quantity export, parent-kit expansion and company scoping."""

from odoo.fields import Command
from odoo.tests.common import tagged

from odoo.addons.omni_core.tests.common import (  # pylint: disable=import-error,no-name-in-module
    FakeOmniAdapter,
    InventoryDispatchCase,
)


class KitInventoryCase(InventoryDispatchCase):
    """Phantom kit fixtures on the dispatcher fake clock."""

    def setUp(self):  # pylint: disable=missing-function-docstring
        super().setUp()
        self._ensure_eligible(self.store)

    @classmethod
    def setUpClass(cls):  # pylint: disable=missing-function-docstring
        super().setUpClass()
        cls.warehouse = cls.env["stock.warehouse"].search(
            [("company_id", "=", cls.company.id)], limit=1,
        )
        cls.stock_location = cls.warehouse.lot_stock_id
        cls.company_b_location = cls.env["stock.location"].create({
            "name": "Kit Company B Stock",
            "usage": "internal",
            "company_id": cls.company_b.id,
        })
        cls.partner = cls.env["res.partner"].create({"name": "Kit Customer"})

    def _storable(self, name, is_storable=True, company=None):
        return self.create_product(name, is_storable=is_storable, company=company)

    def _phantom_bom(self, kit, components, company=None, qty=1.0):
        return self.env["mrp.bom"].create({
            "product_tmpl_id": kit.product_tmpl_id.id,
            "product_id": kit.id,
            "type": "phantom",
            "product_qty": qty,
            "company_id": (company or self.company).id,
            "bom_line_ids": [
                Command.create({
                    "product_id": product.id,
                    "product_qty": component_qty,
                    "uom_id": product.uom_id.id,
                })
                for product, component_qty in components
            ],
        })

    def _ensure_eligible(self, store=None):
        store = store or self.store
        if not store.location_ids:
            self.create_store_location(store)
        if not store.inventory_export_enabled:
            store.write({"inventory_export_enabled": True})
        return store

    def _kit_qty(self, kit, store=None):
        store = store or self.store
        loc = self.store_location(store)
        field = store.inventory_qty_field or "free_qty"
        return kit.with_context(location=loc.ids)[field]

    def _export_codes(self, store=None):
        store = self._ensure_eligible(store)
        self.env["omni.store"]._omni_inventory_ingest()
        FakeOmniAdapter.reset()
        self.run_dispatch()
        if not FakeOmniAdapter.shared_exported_inventory:
            return {}
        return FakeOmniAdapter.shared_exported_inventory[0]

    def _push_logged_change(self, product, store=None, code=None):
        store = self._ensure_eligible(store)
        if code:
            self.create_mapping(product, store, code)
        self.log_change(product, self.clock.now)
        return self._export_codes(store)

    def _payload_qty(self, exports, code):
        self.assertIn(code, exports)
        return exports[code][0]["qty"]


@tagged("post_install", "-at_install")
class TestKitInventory(KitInventoryCase):
    """Kit inventory export scenarios from the Task 5 plan."""

    def test_kit_qty_pushed_from_components(self):
        """Kit on-hand derived from components is pushed as that quantity."""
        comp_a = self._storable("Kit Comp A")
        comp_b = self._storable("Kit Comp B")
        kit = self._storable("Kit Product")
        self._phantom_bom(kit, [(comp_a, 1), (comp_b, 1)])
        loc = self.store_location(self._ensure_eligible(self.store))
        self.set_qty(comp_a, 10, loc, log=False)
        self.set_qty(comp_b, 10, loc, log=False)
        exports = self._push_logged_change(kit, code="KIT-10")
        self.assertEqual(self._payload_qty(exports, "KIT-10"), 10.0)

    def test_kit_rounds_down_multi_components(self):
        """Kit quantity rounds down to the limiting component ratio."""
        comp_a = self._storable("Round Comp A")
        comp_b = self._storable("Round Comp B")
        kit = self._storable("Round Kit")
        self._phantom_bom(kit, [(comp_a, 1), (comp_b, 2)])
        loc = self.store_location(self._ensure_eligible(self.store))
        self.set_qty(comp_a, 10, loc, log=False)
        self.set_qty(comp_b, 15, loc, log=False)
        self.assertEqual(self._kit_qty(kit), 7)
        exports = self._push_logged_change(kit, code="ROUND-KIT")
        self.assertEqual(self._payload_qty(exports, "ROUND-KIT"), 7.0)

    def test_nested_kit(self):
        """A nested phantom kit pushes the parent quantity."""
        inner_c = self._storable("Nested Inner C")
        mid_b = self._storable("Nested Mid B")
        outer_a = self._storable("Nested Outer A")
        self._phantom_bom(mid_b, [(inner_c, 2)])
        self._phantom_bom(outer_a, [(mid_b, 1)])
        loc = self.store_location(self._ensure_eligible(self.store))
        self.set_qty(inner_c, 20, loc, log=False)
        self.assertEqual(self._kit_qty(mid_b), 10)
        self.assertEqual(self._kit_qty(outer_a), 10)
        exports = self._push_logged_change(outer_a, code="NEST-A")
        self.assertEqual(self._payload_qty(exports, "NEST-A"), 10.0)

    def test_component_out_kit_zero(self):
        """When one component is out of stock the kit exports zero."""
        comp = self._storable("Zero Comp")
        kit = self._storable("Zero Kit")
        self._phantom_bom(kit, [(comp, 1)])
        loc = self.store_location(self._ensure_eligible(self.store))
        self.set_qty(comp, 0, loc, log=False)
        self.assertEqual(self._kit_qty(kit), 0)
        exports = self._push_logged_change(kit, code="ZERO-KIT")
        self.assertEqual(self._payload_qty(exports, "ZERO-KIT"), 0.0)

    def test_kit_storable_or_not_both_pushed(self):
        """Mapped storable and non-storable kits both reach the adapter."""
        comp = self._storable("Both Comp")
        kit_store = self._storable("Both Storable Kit")
        kit_no = self._storable("Both Non-storable Kit", is_storable=False)
        self._phantom_bom(kit_store, [(comp, 1)])
        self._phantom_bom(kit_no, [(comp, 1)])
        loc = self.store_location(self._ensure_eligible(self.store))
        self.set_qty(comp, 5, loc, log=False)
        for kit, code in (kit_store, "BOTH-S"), (kit_no, "BOTH-NS"):
            self.create_mapping(kit, self.store, code)
        self.log_change(comp, self.clock.now)
        exports = self._export_codes()
        self.assertEqual(self._payload_qty(exports, "BOTH-S"), 5.0)
        self.assertEqual(self._payload_qty(exports, "BOTH-NS"), 5.0)

    def test_unmapped_kit_not_pushed(self):
        """A kit without mapping never appears in the adapter payload."""
        comp = self._storable("Unmapped Comp")
        kit = self._storable("Unmapped Kit")
        self._phantom_bom(kit, [(comp, 1)])
        loc = self.store_location(self._ensure_eligible(self.store))
        self.set_qty(comp, 3, loc, log=False)
        self.create_mapping(comp, self.store, "UNMAP-C")
        exports = self._push_logged_change(comp, code="UNMAP-C")
        self.assertNotIn("UNMAP-KIT", exports)
        self.assertEqual(self._payload_qty(exports, "UNMAP-C"), 3.0)

    def test_sale_pushes_components_and_all_parent_kits(self):
        """Selling a kit logs every component and every parent kit for export."""
        comp_b = self._storable("Sale Comp B")
        comp_c = self._storable("Sale Comp C")
        combo_a = self._storable("Sale Combo A")
        combo_d = self._storable("Sale Combo D")
        self._phantom_bom(combo_a, [(comp_b, 1), (comp_c, 1)])
        self._phantom_bom(combo_d, [(comp_b, 1)])
        store = self._ensure_eligible(self.store)
        for product, code in (
            (comp_b, "SALE-B"), (comp_c, "SALE-C"), (combo_a, "SALE-A"), (combo_d, "SALE-D"),
        ):
            self.create_mapping(product, store, code)
        loc = self.store_location(store)
        self.set_qty(comp_b, 20, loc, log=False)
        self.set_qty(comp_c, 20, loc, log=False)
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "warehouse_id": self.warehouse.id,
            "company_id": self.company.id,
            "order_line": [Command.create({
                "product_id": combo_a.id,
                "product_uom_qty": 1,
            })],
        })
        order.action_confirm()
        self.env["omni.store"]._omni_inventory_ingest()
        queued = self.env["omni.inventory.queue"].search([("store_id", "=", store.id)])
        queued_codes = {
            product._omni_to_external(store)
            for product in queued.product_id
        }
        self.assertEqual(queued_codes, {"SALE-A", "SALE-B", "SALE-C", "SALE-D"})

    def test_combo_only_store_with_unmapped_intermediate(self):
        """Only the mapped combo is exported when intermediate kits stay unmapped."""
        comp_b = self._storable("Only Combo B")
        mid = self._storable("Only Combo Mid")
        combo = self._storable("Only Combo A")
        self._phantom_bom(mid, [(comp_b, 1)])
        self._phantom_bom(combo, [(mid, 1)])
        store = self._ensure_eligible(self.store)
        self.create_mapping(combo, store, "ONLY-A")
        loc = self.store_location(store)
        self.set_qty(comp_b, 4, loc, log=False)
        self.log_change(comp_b, self.clock.now)
        exports = self._export_codes(store)
        self.assertIn("ONLY-A", exports)
        self.assertNotIn("ONLY-B", exports)

    def test_parent_kits_by_company(self):
        """Parent kits are queued only for shops in the component's BoM company."""
        shared_a = self.env["product.product"].create({
            "name": "Parent Shared A", "is_storable": True, "company_id": False,
        })
        comp_b = self._storable("Parent Comp B")
        comp_c = self._storable("Parent Comp C", company=self.company_b)
        self._phantom_bom(shared_a, [(comp_b, 1)], company=self.company)
        self.env["mrp.bom"].with_company(self.company_b).create({
            "product_tmpl_id": shared_a.product_tmpl_id.id,
            "product_id": shared_a.id,
            "type": "phantom",
            "product_qty": 1,
            "company_id": self.company_b.id,
            "bom_line_ids": [Command.create({
                "product_id": comp_c.id,
                "product_qty": 1,
                "uom_id": comp_c.uom_id.id,
            })],
        })
        store_a = self._ensure_eligible(self.store)
        store_b = self.env["omni.store"].create({
            "name": "Parent Company B Shop",
            "channel": "none",
            "state": "active",
            "company_id": self.company_b.id,
        })
        self.create_store_location(store_b, location=self.company_b_location, external_id="parent-b")
        store_b.write({"inventory_export_enabled": True})
        self.create_mapping(shared_a, store_a, "PAR-A")
        self.create_mapping(shared_a, store_b, "PAR-B")
        self.create_mapping(comp_b, store_a, "PAR-C1")
        self.create_mapping(comp_c, store_b, "PAR-C2")
        self.set_qty(comp_b, 5, self.store_location(store_a), log=False)
        self.set_qty(comp_c, 5, self.store_location(store_b), log=False)
        self.env.cr.execute("DELETE FROM omni_inventory_change")
        self.env["omni.inventory.change"].invalidate_model(flush=False)
        self.env["omni.inventory.queue"].search([]).unlink()
        store_a.write({"inventory_full_sync_requested_at": False})
        store_b.write({"inventory_full_sync_requested_at": False})
        self.log_change(comp_b, self.clock.now)
        self.env["omni.store"]._omni_inventory_ingest()
        self.assertTrue(self.queue_row(store_a, shared_a))
        self.assertFalse(self.queue_row(store_b, shared_a))

    def test_shared_parent_company_specific_child_bom(self):
        """Each shop exports the nested kit quantity from its own company BoM."""
        shared_n = self.env["product.product"].create({
            "name": "Shared N", "is_storable": True, "company_id": False,
        })
        comp_b = self._storable("Shared B")
        comp_c = self._storable("Shared C", company=self.company_b)
        shared_a = self.env["product.product"].create({
            "name": "Shared A", "is_storable": True, "company_id": False,
        })
        self._phantom_bom(shared_n, [(comp_b, 1)], company=self.company)
        self.env["mrp.bom"].with_company(self.company_b).create({
            "product_tmpl_id": shared_n.product_tmpl_id.id,
            "product_id": shared_n.id,
            "type": "phantom",
            "product_qty": 1,
            "company_id": self.company_b.id,
            "bom_line_ids": [Command.create({
                "product_id": comp_c.id,
                "product_qty": 1,
                "uom_id": comp_c.uom_id.id,
            })],
        })
        self._phantom_bom(shared_a, [(shared_n, 1)], company=self.company)
        self.env["mrp.bom"].with_company(self.company_b).create({
            "product_tmpl_id": shared_a.product_tmpl_id.id,
            "product_id": shared_a.id,
            "type": "phantom",
            "product_qty": 1,
            "company_id": self.company_b.id,
            "bom_line_ids": [Command.create({
                "product_id": shared_n.id,
                "product_qty": 1,
                "uom_id": shared_n.uom_id.id,
            })],
        })
        store_a = self._ensure_eligible(self.store)
        store_b = self.env["omni.store"].create({
            "name": "Shared Company B Shop",
            "channel": "none",
            "state": "active",
            "company_id": self.company_b.id,
        })
        self.create_store_location(store_b, location=self.company_b_location, external_id="parent-b")
        store_b.write({"inventory_export_enabled": True})
        for store, code in ((store_a, "SH-A"), (store_b, "SH-B")):
            self.create_mapping(shared_a, store, code)
        self.set_qty(comp_b, 8, self.store_location(store_a), log=False)
        self.set_qty(comp_c, 3, self.store_location(store_b), log=False)
        exports_a = self._push_logged_change(comp_b, store=store_a, code="SH-B8")
        exports_b = self._push_logged_change(comp_c, store=store_b, code="SH-C3")
        self.assertEqual(self._payload_qty(exports_a, "SH-A"), 8.0)
        self.assertEqual(self._payload_qty(exports_b, "SH-B"), 3.0)

        order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "warehouse_id": self.warehouse.id,
            "company_id": self.company.id,
            "order_line": [Command.create({"product_id": shared_a.id, "product_uom_qty": 1})],
        })
        order.action_confirm()
        moves = order.picking_ids.move_ids.filtered(lambda move: move.product_id == comp_b)
        self.assertTrue(moves)
