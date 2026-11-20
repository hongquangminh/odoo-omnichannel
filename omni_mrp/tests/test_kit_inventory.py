# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods
"""Kit quantity export, parent-kit expansion and company scoping."""

from odoo import fields
from odoo.fields import Command
from odoo.tests.common import tagged

from odoo.addons.omni_core.tests.common import (  # pylint: disable=import-error,no-name-in-module
    FakeOmniAdapter,
    InventoryDispatchCase,
)


class KitInventoryCase(InventoryDispatchCase):
    """Phantom kit fixtures on the dispatcher fake clock."""

    def setUp(self):  # pylint: disable=missing-function-docstring,invalid-name
        super().setUp()
        self._ensure_eligible(self.store)

    @classmethod
    def setUpClass(cls):  # pylint: disable=missing-function-docstring,invalid-name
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

    def _phantom_bom_sql(self, kit, components, company=None):
        """Phantom BoM via SQL when ORM constraints block the fixture (cycle test)."""
        company = company or self.company
        now = fields.Datetime.now()
        self.env.cr.execute(
            """
            INSERT INTO mrp_bom (
                product_tmpl_id, product_id, uom_id, type, product_qty, company_id,
                ready_to_produce, active, create_uid, write_uid, create_date, write_date
            ) VALUES (%s, %s, %s, 'phantom', 1, %s, 'all_available', true, 1, 1, %s, %s)
            RETURNING id
            """,
            (kit.product_tmpl_id.id, kit.id, kit.uom_id.id, company.id, now, now),
        )
        bom_id = self.env.cr.fetchone()[0]
        for product, component_qty in components:
            self.env.cr.execute(
                """
                INSERT INTO mrp_bom_line (
                    bom_id, product_id, product_qty, company_id, uom_id,
                    create_uid, write_uid, create_date, write_date
                ) VALUES (%s, %s, %s, %s, %s, 1, 1, %s, %s)
                """,
                (
                    bom_id, product.id, component_qty, company.id,
                    product.uom_id.id, now, now,
                ),
            )
        self.env["mrp.bom"].invalidate_model()
        return self.env["mrp.bom"].browse(bom_id)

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

    def _clear_inventory_log_and_queue(self, stores=None):
        """Drop BoM-setup noise and full-sync flags so only later changes drive ingest."""
        self.env.cr.execute("DELETE FROM omni_inventory_change")
        self.env["omni.inventory.change"].invalidate_model(flush=False)
        self.env["omni.inventory.queue"].search([]).unlink()
        (stores or self.store).write({"inventory_full_sync_requested_at": False})

    @classmethod
    def _warehouse_for(cls, company):
        warehouse = cls.env["stock.warehouse"].search([
            ("company_id", "=", company.id),
        ], limit=1)
        if warehouse:
            return warehouse
        code = f"W{company.id}"[:5]
        return cls.env["stock.warehouse"].create({
            "name": f"{company.name} Stock",
            "code": code,
            "company_id": company.id,
        })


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
        self._clear_inventory_log_and_queue()
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "warehouse_id": self.warehouse.id,
            "company_id": self.company.id,
            "order_line": [Command.create({
                "product_id": combo_a.id,
                "product_uom_qty": 1,
            })],
        })
        self.assertFalse(self.env["omni.inventory.queue"].search([("store_id", "=", store.id)]))
        order.action_confirm()
        exports = self._export_codes(store)
        self.assertEqual(
            {code: self._payload_qty(exports, code) for code in ("SALE-A", "SALE-B", "SALE-C", "SALE-D")},
            {"SALE-A": 19.0, "SALE-B": 19.0, "SALE-C": 19.0, "SALE-D": 19.0},
        )

    def test_reserved_component_sends_zero_then_unreserve_restores_stock(self):
        """The dispatcher sends free kit stock per mapped warehouse after reservation changes."""
        comp_a = self._storable("Reserved Component A")
        comp_b = self._storable("Reserved Component B")
        kit = self._storable("Reserved Kit")
        self._phantom_bom(kit, [(comp_a, 1), (comp_b, 2)])
        other = self._warehouse_for(self.company)
        separate = self.env["stock.warehouse"].create({
            "name": "Secondary Kit Warehouse", "code": "KIT2", "company_id": self.company.id,
        })
        self.create_store_location(self.store, separate.lot_stock_id, external_id="secondary")
        self.create_mapping(kit, self.store, "RESERVED-KIT")
        self.set_qty(comp_a, 2, other.lot_stock_id)
        self.set_qty(comp_b, 2, other.lot_stock_id)
        self.set_qty(comp_a, 5, separate.lot_stock_id)
        self.set_qty(comp_b, 8, separate.lot_stock_id)
        self._clear_inventory_log_and_queue()

        order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "warehouse_id": other.id,
            "order_line": [Command.create({"product_id": kit.id, "product_uom_qty": 2})],
        })
        order.action_confirm()
        self.assertEqual(comp_b.with_context(location=other.lot_stock_id.id).qty_available, 2)
        for expected in (0, 1):
            exports = self._export_codes()
            self.assertEqual(
                {line["external_location_id"]: line["qty"] for line in exports["RESERVED-KIT"]},
                {"default": expected, "secondary": 4},
            )
            if expected == 0:
                order.action_cancel()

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
        self._clear_inventory_log_and_queue()
        self.log_change(comp_b, self.clock.now)
        self.env["omni.store"]._omni_inventory_ingest()
        self.assertTrue(
            self.queue_row(store, combo),
            "parent-kit walk must queue the mapped combo after a component change",
        )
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
        self._clear_inventory_log_and_queue(store_a | store_b)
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

    def _shared_nested_kit_fixture(self):
        shared_n = self.env["product.product"].create({
            "name": "Launch Shared N", "is_storable": True, "company_id": False,
        })
        comp_b = self._storable("Launch Shared B")
        comp_c = self._storable("Launch Shared C", company=self.company_b)
        shared_a = self.env["product.product"].create({
            "name": "Launch Shared A", "is_storable": True, "company_id": False,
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
        loc_b = self._warehouse_for(self.company_b).lot_stock_id
        self.set_qty(comp_c, 5, loc_b, log=False)
        return shared_a, comp_b, comp_c

    def test_launch_stock_rule_uses_line_company_not_env(self):
        """Regression: Odoo 20 procurement uses line.company_id BoM even when env.company is A."""
        shared_a, comp_b, comp_c = self._shared_nested_kit_fixture()
        warehouse_b = self._warehouse_for(self.company_b)
        partner_b = self.env["res.partner"].create({
            "name": "Partner B", "company_id": self.company_b.id,
        })
        order_b = self.env["sale.order"].create({
            "partner_id": partner_b.id,
            "warehouse_id": warehouse_b.id,
            "company_id": self.company_b.id,
            "order_line": [Command.create({
                "product_id": shared_a.id,
                "product_uom_qty": 1,
            })],
        })
        order_b.with_context(skip_procurement=True).action_confirm()
        lines = order_b.order_line.with_context(
            allowed_company_ids=[self.company.id, self.company_b.id],
            company_id=self.company.id,
        )
        lines._action_launch_stock_rule()
        moves = order_b.picking_ids.move_ids
        self.assertIn(comp_c, moves.product_id)
        self.assertNotIn(comp_b, moves.product_id)

    def test_launch_stock_rule_groups_mixed_companies(self):
        """Regression: Odoo 20 runs each mixed-company line's BoM under its own line company."""
        shared_a, comp_b, comp_c = self._shared_nested_kit_fixture()
        warehouse_b = self._warehouse_for(self.company_b)
        partner_b = self.env["res.partner"].create({
            "name": "Partner B2", "company_id": self.company_b.id,
        })
        loc_a = self.store_location(self._ensure_eligible(self.store))
        self.set_qty(comp_b, 5, loc_a, log=False)
        order_a = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "warehouse_id": self.warehouse.id,
            "company_id": self.company.id,
            "order_line": [Command.create({
                "product_id": shared_a.id,
                "product_uom_qty": 1,
            })],
        })
        order_b = self.env["sale.order"].create({
            "partner_id": partner_b.id,
            "warehouse_id": warehouse_b.id,
            "company_id": self.company_b.id,
            "order_line": [Command.create({
                "product_id": shared_a.id,
                "product_uom_qty": 1,
            })],
        })
        (order_a | order_b).with_context(skip_procurement=True).action_confirm()
        lines = (order_a.order_line | order_b.order_line).with_context(
            allowed_company_ids=[self.company.id, self.company_b.id],
            company_id=self.company.id,
        )
        lines._action_launch_stock_rule()
        self.assertIn(comp_b, order_a.picking_ids.move_ids.product_id)
        self.assertNotIn(comp_c, order_a.picking_ids.move_ids.product_id)
        self.assertIn(comp_c, order_b.picking_ids.move_ids.product_id)
        self.assertNotIn(comp_b, order_b.picking_ids.move_ids.product_id)

    def test_phantom_component_cycle_queues_both_kits(self):
        """A component cycle still queues every parent kit exactly once."""
        kit_a = self._storable("Cycle Kit A")
        kit_b = self._storable("Cycle Kit B")
        self._phantom_bom(kit_a, [(kit_b, 1)])
        self._phantom_bom_sql(kit_b, [(kit_a, 1)])
        store = self._ensure_eligible(self.store)
        self.create_mapping(kit_a, store, "CYC-A")
        self.create_mapping(kit_b, store, "CYC-B")
        loc = self.store_location(store)
        self.set_qty(kit_a, 0, loc, log=False)
        self.set_qty(kit_b, 0, loc, log=False)
        self._clear_inventory_log_and_queue()
        self.log_change(kit_a, self.clock.now)
        self.env["omni.store"]._omni_inventory_ingest()
        self.assertTrue(self.queue_row(store, kit_a))
        self.assertTrue(self.queue_row(store, kit_b))

    def test_template_bom_pushes_every_variant(self):
        """A template phantom BoM queues and exports every variant."""
        attribute = self.env["product.attribute"].create({
            "name": "Kit Size", "create_variant": "always",
        })
        value_s = self.env["product.attribute.value"].create({
            "name": "S", "attribute_id": attribute.id,
        })
        value_l = self.env["product.attribute.value"].create({
            "name": "L", "attribute_id": attribute.id,
        })
        template = self.env["product.template"].create({
            "name": "Template Kit",
            "is_storable": True,
            "attribute_line_ids": [Command.create({
                "attribute_id": attribute.id,
                "value_ids": [Command.set([value_s.id, value_l.id])],
            })],
        })
        comp = self._storable("Template Comp")
        self.env["mrp.bom"].create({
            "product_tmpl_id": template.id,
            "type": "phantom",
            "product_qty": 1,
            "company_id": self.company.id,
            "bom_line_ids": [Command.create({
                "product_id": comp.id,
                "product_qty": 1,
                "uom_id": comp.uom_id.id,
            })],
        })
        variants = template.product_variant_ids
        self.assertGreaterEqual(len(variants), 2)
        store = self._ensure_eligible(self.store)
        codes = {}
        for index, variant in enumerate(variants):
            code = f"TPL-{index}"
            codes[variant.id] = code
            self.create_mapping(variant, store, code)
        loc = self.store_location(store)
        self.set_qty(comp, 6, loc, log=False)
        self._clear_inventory_log_and_queue()
        self.log_change(comp, self.clock.now)
        self.env["omni.store"]._omni_inventory_ingest()
        for variant in variants:
            self.assertTrue(
                self.queue_row(store, variant),
                "template BoM must queue every kit variant",
            )
        exports = self._export_codes(store)
        for code in codes.values():
            self.assertIn(code, exports)

    def test_bom_walk_queries_do_not_grow_with_components(self):
        """Finding the parent kits of many components costs the same few queries as of a few."""
        def walk_queries(count):
            components = self.env["product.product"]
            for index in range(count):
                component = self._storable(f"Walk Component {count}-{index}")
                self._phantom_bom(self._storable(f"Walk Kit {count}-{index}"), [(component, 1)])
                components |= component
            self.env.flush_all()
            self.env.invalidate_all()
            before = self.env.cr.sql_log_count
            affected = components._omni_inventory_affected_products()
            used = self.env.cr.sql_log_count - before
            self.assertEqual(len(affected - components), count, "every parent kit is still found")
            return used

        few = walk_queries(5)
        many = walk_queries(40)
        self.assertLessEqual(many, few + 3, f"{many} queries for 40 components, {few} for 5")
