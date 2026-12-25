# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods
"""Tests for kit recipe snapshot at procurement on sale order lines."""

from odoo.exceptions import AccessError
from odoo.fields import Command
from odoo.tests.common import tagged

from .test_kit_inventory import KitInventoryCase


@tagged("post_install", "-at_install", "omni_mrp")
class TestKitRecipe(KitInventoryCase):
    """Snapshot kit recipe at procurement and count delivered kits."""

    def _create_sale_order(self, product, qty, *, uom=None, company=None, confirm=True):
        company = company or self.company
        warehouse = self.warehouse if company == self.company else self._warehouse_for(company)
        partner = self.partner
        if company != self.company:
            partner = self.env["res.partner"].with_context(
                allowed_company_ids=[self.company.id, company.id],
            ).create({"name": f"Recipe Partner {company.name}", "company_id": company.id})
        line_vals = {
            "product_id": product.id,
            "product_uom_qty": qty,
        }
        if uom is not None:
            line_vals["product_uom_id"] = uom.id
        order = self.env["sale.order"].with_company(company).with_context(
            allowed_company_ids=[self.company.id, company.id],
        ).create({
            "partner_id": partner.id,
            "warehouse_id": warehouse.id,
            "company_id": company.id,
            "order_line": [Command.create(line_vals)],
        })
        if confirm:
            order.with_context(allowed_company_ids=[self.company.id, company.id]).action_confirm()
        return order

    def _deliver_picking(self, picking, quantities=None):
        """Validate picking with optional per-product quantities (creating backorder if partial)."""
        picking.action_assign()
        for move in picking.move_ids:
            if quantities is not None and move.product_id in quantities:
                move.quantity = quantities[move.product_id]
            else:
                move.quantity = move.product_uom_qty
            move.picked = True
        res = picking.button_validate()
        if isinstance(res, dict) and res.get("res_model") == "stock.backorder.confirmation":
            wizard = self.env["stock.backorder.confirmation"].with_context(**res["context"]).create({})
            wizard.process()

    def test_recipe_snapshot_matches_new_moves(self):
        """Confirming a kit sale order snapshots component UoMs and per-kit quantities."""
        comp_b = self._storable("Recipe B")
        comp_c = self._storable("Recipe C")
        kit_a = self._storable("Recipe Kit A")
        self._phantom_bom(kit_a, [(comp_b, 2), (comp_c, 4)])
        self.set_qty(comp_b, 10, self.stock_location, log=False)
        self.set_qty(comp_c, 20, self.stock_location, log=False)

        order = self._create_sale_order(kit_a, 2)
        line = order.order_line
        self.assertTrue(line.omni_kit_recipe)
        self.assertFalse(line.omni_kit_recipe_mixed)
        self.assertEqual(line.omni_kit_recipe["kit_uom_id"], kit_a.uom_id.id)
        self.assertEqual(
            line.omni_kit_recipe["components"],
            {
                str(comp_b.id): {"uom_id": comp_b.uom_id.id, "qty": 2.0},
                str(comp_c.id): {"uom_id": comp_c.uom_id.id, "qty": 4.0},
            },
        )
        self.assertTrue(line._omni_kit_recipe_matches({comp_b.id: 2.0, comp_c.id: 4.0}))
        self.assertFalse(line._omni_kit_recipe_matches({comp_b.id: 1.0, comp_c.id: 4.0}))
        self.assertEqual(line._omni_kit_current_recipe(), {comp_b.id: 2.0, comp_c.id: 4.0})

    def test_duplicate_component_lines_are_aggregated_in_snapshot(self):
        """Two phantom BoM lines for one component contribute their total quantity."""
        component = self._storable("Repeated Component")
        kit = self._storable("Kit With Repeated Component")
        self._phantom_bom(kit, [(component, 1), (component, 2)])
        self.set_qty(component, 6, self.stock_location)
        order = self._create_sale_order(kit, 2)
        line = order.order_line
        self.assertEqual(line.omni_kit_recipe["components"], {
            str(component.id): {"uom_id": component.uom_id.id, "qty": 3.0},
        })
        self._deliver_picking(order.picking_ids)
        self.assertEqual(line._omni_kit_delivered_count(), 2)

    def test_bom_edit_between_deliveries_keeps_recipe(self):
        """Editing the BoM between partial deliveries preserves snapshot and delivered count."""
        comp_b = self._storable("Edit B")
        comp_c = self._storable("Edit C")
        kit_a = self._storable("Edit Kit A")
        bom = self._phantom_bom(kit_a, [(comp_b, 2), (comp_c, 4)])
        self.set_qty(comp_b, 10, self.stock_location, log=False)
        self.set_qty(comp_c, 20, self.stock_location, log=False)

        order = self._create_sale_order(kit_a, 2)
        line = order.order_line
        picking_1 = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(picking_1, {comp_b: 2.0, comp_c: 4.0})
        self.assertEqual(line._omni_kit_delivered_count(), 1.0)

        bom.bom_line_ids.filtered(lambda bom_line: bom_line.product_id == comp_b).product_qty = 1.0
        bom.bom_line_ids.filtered(lambda bom_line: bom_line.product_id == comp_c).product_qty = 2.0

        picking_2 = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(picking_2)

        self.assertEqual(
            line.omni_kit_recipe["components"],
            {
                str(comp_b.id): {"uom_id": comp_b.uom_id.id, "qty": 2.0},
                str(comp_c.id): {"uom_id": comp_c.uom_id.id, "qty": 4.0},
            },
        )
        self.assertEqual(line._omni_kit_delivered_count(), 2.0)
        self.assertNotEqual(line.qty_delivered, 2.0)

    def test_uneven_delivery_count(self):
        """Delivered kit count takes the floored minimum component ratio."""
        comp_b = self._storable("Uneven B")
        comp_c = self._storable("Uneven C")
        kit_a = self._storable("Uneven Kit A")
        self._phantom_bom(kit_a, [(comp_b, 1), (comp_c, 2)])
        self.set_qty(comp_b, 10, self.stock_location, log=False)
        self.set_qty(comp_c, 10, self.stock_location, log=False)

        order = self._create_sale_order(kit_a, 4)
        line = order.order_line
        picking = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(picking, {comp_b: 2.0, comp_c: 2.0})
        self.assertEqual(line._omni_kit_delivered_count(), 1.0)

        backorder = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(backorder, {comp_b: 0.0, comp_c: 1.0})
        self.assertEqual(line._omni_kit_delivered_count(), 1.0)

        # 4 B + 3 C: ratios 4 and 1.5; the minimum floors to 1, a mean would floor to 2.
        backorder = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(backorder, {comp_b: 2.0, comp_c: 0.0})
        self.assertEqual(line._omni_kit_delivered_count(), 1.0)

    def test_qty_increase_after_bom_change_marks_mixed(self):
        """Increasing line qty after a BoM edit marks omni_kit_recipe_mixed even on merged moves."""
        comp_b = self._storable("Mixed B")
        comp_c = self._storable("Mixed C")
        kit_a = self._storable("Mixed Kit A")
        bom = self._phantom_bom(kit_a, [(comp_b, 1), (comp_c, 2)])
        self.set_qty(comp_b, 10, self.stock_location, log=False)
        self.set_qty(comp_c, 20, self.stock_location, log=False)

        order = self._create_sale_order(kit_a, 1)
        line = order.order_line
        initial_move_count = len(line.move_ids)
        self.assertFalse(line.omni_kit_recipe_mixed)

        bom.bom_line_ids.filtered(lambda bom_line: bom_line.product_id == comp_c).product_qty = 3.0
        line.write({"product_uom_qty": 2})

        self.assertEqual(len(line.move_ids), initial_move_count)
        self.assertTrue(line.omni_kit_recipe_mixed)

    def test_stocked_unit_after_bom_archive_marks_mixed(self):
        """Selling a stocked unit on the original kit line preserves and flags its recipe."""
        component = self._storable("Archive Component")
        kit = self._storable("Archive Kit")
        bom = self._phantom_bom(kit, [(component, 1)])
        self.set_qty(component, 1, self.stock_location, log=False)
        order = self._create_sale_order(kit, 1)
        line = order.order_line
        recipe = line.omni_kit_recipe
        self.assertTrue(recipe)
        self.assertFalse(line.omni_kit_recipe_mixed)

        self._deliver_picking(order.picking_ids)
        order._create_invoices().action_post()
        bom.active = False
        self.set_qty(kit, 1, self.stock_location, log=False)
        line.product_uom_qty = 2
        self.assertEqual(line.move_ids.filtered(lambda m: not m.bom_line_id).product_id, kit)
        self.assertEqual(line.omni_kit_recipe, recipe)
        self.assertTrue(line.omni_kit_recipe_mixed)

    def test_batch_rounding_snapshot(self):
        """Snapshot divides actual batch demand by kit qty instead of exploding 1 unit."""
        comp_b = self._storable("Batch B")
        kit_a = self._storable("Batch Kit A")
        self._phantom_bom(kit_a, [(comp_b, 1)], qty=3.0)
        self.set_qty(comp_b, 10, self.stock_location, log=False)

        order = self._create_sale_order(kit_a, 3)
        line = order.order_line
        stored_qty = line.omni_kit_recipe["components"][str(comp_b.id)]["qty"]
        self.assertAlmostEqual(stored_qty, 1.0 / 3.0, places=6)
        self.assertNotAlmostEqual(stored_qty, 0.34, places=2)
        self.assertEqual(line._omni_kit_current_recipe(kit_qty=3), {comp_b.id: 1.0 / 3.0})

        picking = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(picking, {comp_b: 1.0})
        self.assertEqual(line._omni_kit_delivered_count(), 3.0)

    def test_fractional_component_rounding_does_not_flag_mixed_or_mismatch(self):
        """GitHub #248: exploding at the recorded snapshot kit_qty avoids false mismatch and catches real edits."""
        kg_uom = self.env.ref("uom.product_uom_kgm")
        comp = self.env["product.product"].create({
            "name": "Fractional Kg Comp", "is_storable": True, "uom_id": kg_uom.id,
        })
        kit = self._storable("Fractional Kg Kit")
        bom = self._phantom_bom(kit, [(comp, 1.0)], qty=8.0)
        self.set_qty(comp, 50.0, self.stock_location, log=False)

        order = self._create_sale_order(kit, 3)
        line = order.order_line
        self.assertEqual(line.omni_kit_recipe["kit_qty"], 3.0)
        self.assertTrue(line._omni_kit_bom_matches_snapshot())

        # Repeated quantity increases (1 -> 11 -> 21) on an unchanged BoM must not set mixed.
        inc_order = self._create_sale_order(kit, 1)
        inc_line = inc_order.order_line
        self.assertEqual(inc_line.omni_kit_recipe["kit_qty"], 1.0)
        inc_line.product_uom_qty = 11
        self.assertFalse(inc_line.omni_kit_recipe_mixed)
        inc_line.product_uom_qty = 21
        self.assertFalse(inc_line.omni_kit_recipe_mixed)
        self.assertTrue(inc_line._omni_kit_bom_matches_snapshot())

        # 1 kg / 9 kits: selling 9 then increasing to 10 must not set mixed.
        kit_9 = self._storable("Fractional 9 Kit")
        self._phantom_bom(kit_9, [(comp, 1.0)], qty=9.0)
        order_9 = self._create_sale_order(kit_9, 9)
        order_9.order_line.product_uom_qty = 10
        self.assertFalse(order_9.order_line.omni_kit_recipe_mixed)

        # Legacy snapshot without kit_qty falls back to order quantity, including on qty increase.
        legacy = {k: v for k, v in line.omni_kit_recipe.items() if k != "kit_qty"}
        line.sudo().omni_kit_recipe = legacy
        self.assertTrue(line._omni_kit_bom_matches_snapshot())
        line.product_uom_qty = 4
        self.assertFalse(line.omni_kit_recipe_mixed)

        # Even a small real BoM edit (1.0 -> 1.04 kg / 8 kits) is detected on the 3-kit snapshot.
        bom.bom_line_ids.product_qty = 1.04
        self.assertFalse(line._omni_kit_bom_matches_snapshot())
        line.product_uom_qty = 5
        self.assertTrue(line.omni_kit_recipe_mixed)
        bom.bom_line_ids.product_qty = 1.05
        self.assertFalse(inc_line._omni_kit_bom_matches_snapshot())

    def test_rounded_increases_across_backorders(self):
        """Count each procurement at its original rounding, without consulting a later BoM."""
        comp = self._storable("Measured Component")
        kit = self._storable("Batch Kit")
        bom = self._phantom_bom(kit, [(comp, 1)], qty=8)
        self.set_qty(comp, 2, self.stock_location, log=False)
        order = self._create_sale_order(kit, 1)
        line = order.order_line
        first = line.omni_kit_recipe
        line.product_uom_qty = 3
        line.product_uom_qty = 5
        self._deliver_picking(order.picking_ids, {comp: 0.38})
        self.assertEqual(line._omni_kit_delivered_count(), 3)
        self._deliver_picking(order.picking_ids.filtered(lambda picking: picking.state != "done"))
        bom.bom_line_ids.product_qty = 2
        self.assertEqual(line._omni_kit_delivered_count(), 5)

        # Neither historical format proves how the later batches were rounded.
        line.sudo().omni_kit_recipe = first
        self.assertEqual(line._omni_kit_delivered_count(), 4)
        line.sudo().omni_kit_recipe = {key: value for key, value in first.items() if key != "kit_qty"}
        self.assertEqual(line._omni_kit_delivered_count(), 4)

    def test_increase_with_component_rounded_to_zero(self):
        """One extra kit needs a unit but its 2.5 g round to zero in the stock UoM."""
        comp = self._storable("Bulk")
        comp.uom_id = self.env.ref("uom.product_uom_kgm")
        unit = self._storable("Single")
        kit = self._storable("Tiny increment")
        bom = self._phantom_bom(kit, [(comp, 2.5), (unit, 1)])
        bom.bom_line_ids.filtered(lambda item: item.product_id == comp).uom_id = self.env.ref("uom.product_uom_gram")
        self.set_qty(comp, 1, self.stock_location, log=False)
        self.set_qty(unit, 10, self.stock_location, log=False)
        order = self._create_sale_order(kit, 4)
        line = order.order_line
        line.product_uom_qty = 5
        self.assertFalse(line.omni_kit_recipe_mixed)
        line.product_uom_qty = 9
        self._deliver_picking(order.picking_ids)
        self.assertEqual(line._omni_kit_delivered_count(), 9)

    def test_increase_covered_by_previous_rounding(self):
        """Three rounded 0.01 demands cover seven kits without a fourth procurement."""
        comp = self._storable("Rounded Component")
        kit = self._storable("Rounded Kit")
        self._phantom_bom(kit, [(comp, 0.01)], qty=3)
        self.set_qty(comp, 1, self.stock_location, log=False)
        for delivered, expected in ((0.03, 7), (0.04, 10)):
            with self.subTest(delivered=delivered):
                order = self._create_sale_order(kit, 3)
                line = order.order_line
                line.product_uom_qty = 4
                line.product_uom_qty = 5
                line.product_uom_qty = 7
                self.assertAlmostEqual(line.move_ids.product_uom_qty, 0.03)
                self._deliver_picking(order.picking_ids, {comp: delivered})
                self.assertEqual(line._omni_kit_delivered_count(), expected)

    def test_product_uom_change_after_snapshot(self):
        """Changing component UoM after snapshot keeps stored UoM id and delivered count."""
        unit_uom = self.env.ref("uom.product_uom_unit")
        dozen_uom = self.env.ref("uom.product_uom_dozen")
        comp_b = self._storable("UoM B")
        kit_a = self._storable("UoM Kit A")
        self._phantom_bom(kit_a, [(comp_b, 12)])
        self.set_qty(comp_b, 24, self.stock_location, log=False)

        order = self._create_sale_order(kit_a, 1)
        line = order.order_line
        self.assertEqual(line.omni_kit_recipe["components"][str(comp_b.id)]["uom_id"], unit_uom.id)

        comp_b.product_tmpl_id.write({"uom_id": dozen_uom.id})
        picking = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(picking, {comp_b: 1.0})

        self.assertEqual(line.omni_kit_recipe["components"][str(comp_b.id)]["uom_id"], unit_uom.id)
        self.assertEqual(line._omni_kit_delivered_count(), 1.0)

    def test_shared_parent_company_specific_child_bom_recipe(self):
        """Shared parent kit snapshots and computes current recipe using the origin line company."""
        shared_n = self.env["product.product"].create({
            "name": "Recipe Shared N", "is_storable": True, "company_id": False,
        })
        comp_b = self._storable("Recipe Shared B")
        comp_c = self._storable("Recipe Shared C", company=self.company_b)
        shared_a = self.env["product.product"].create({
            "name": "Recipe Shared A", "is_storable": True, "company_id": False,
        })
        self._phantom_bom(shared_n, [(comp_b, 1)], company=self.company)
        self._phantom_bom(shared_n, [(comp_c, 1)], company=self.company_b)
        self._phantom_bom(shared_a, [(shared_n, 1)], company=self.company)
        self._phantom_bom(shared_a, [(shared_n, 1)], company=self.company_b)
        order_b = self._create_sale_order(shared_a, 1, company=self.company_b)
        line_b = order_b.order_line.with_context(
            allowed_company_ids=[self.company.id, self.company_b.id],
            company_id=self.company.id,
        )
        self.assertEqual(
            line_b.omni_kit_recipe["components"],
            {str(comp_c.id): {"uom_id": comp_c.uom_id.id, "qty": 1.0}},
        )
        self.assertEqual(line_b._omni_kit_current_recipe(), {comp_c.id: 1.0})
        self.assertNotIn(comp_b.id, line_b._omni_kit_current_recipe())

    def test_propagated_uom_and_line_uom(self):
        """Propagated BoM-line UoM and different sale-line UoM convert cleanly in snapshot and count."""
        unit_uom = self.env.ref("uom.product_uom_unit")
        dozen_uom = self.env.ref("uom.product_uom_dozen")
        self.env["ir.config_parameter"].sudo().set_bool("stock.propagate_uom", True)

        comp_b = self._storable("Prop B")
        kit_a = self._storable("Prop Kit A")
        self.env["mrp.bom"].create({
            "product_tmpl_id": kit_a.product_tmpl_id.id,
            "product_id": kit_a.id,
            "type": "phantom",
            "product_qty": 1.0,
            "uom_id": unit_uom.id,
            "company_id": self.company.id,
            "bom_line_ids": [Command.create({
                "product_id": comp_b.id,
                "product_qty": 1.0,
                "uom_id": dozen_uom.id,
            })],
        })
        self.set_qty(comp_b, 24, self.stock_location, log=False)

        order = self._create_sale_order(kit_a, 1, uom=dozen_uom)
        line = order.order_line
        self.assertEqual(line.omni_kit_recipe["kit_uom_id"], dozen_uom.id)
        self.assertEqual(
            line.omni_kit_recipe["components"],
            {str(comp_b.id): {"uom_id": dozen_uom.id, "qty": 12.0}},
        )
        self.assertEqual(line._omni_kit_current_recipe(), {comp_b.id: 12.0})

        picking = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(picking, {comp_b: 6.0})
        self.assertEqual(line._omni_kit_delivered_count(), 0.0)

        backorder = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(backorder, {comp_b: 6.0})
        self.assertEqual(line._omni_kit_delivered_count(), 1.0)

    def _dozen_line_bom(self, kit, comp):
        """Phantom BoM of one dozen of comp per unit of kit."""
        return self.env["mrp.bom"].create({
            "product_tmpl_id": kit.product_tmpl_id.id,
            "product_id": kit.id,
            "type": "phantom",
            "product_qty": 1.0,
            "uom_id": self.env.ref("uom.product_uom_unit").id,
            "company_id": self.company.id,
            "bom_line_ids": [Command.create({
                "product_id": comp.id,
                "product_qty": 1.0,
                "uom_id": self.env.ref("uom.product_uom_dozen").id,
            })],
        })

    def test_line_uom_differs_from_procurement_uom(self):
        """Without propagate_uom the procurement runs in the product UoM; the kit stays in the line UoM."""
        dozen_uom = self.env.ref("uom.product_uom_dozen")
        unit_uom = self.env.ref("uom.product_uom_unit")
        comp_b = self._storable("LineUoM B")
        kit_a = self._storable("LineUoM Kit A")
        self._phantom_bom(kit_a, [(comp_b, 1)])
        self.set_qty(comp_b, 24, self.stock_location, log=False)

        order = self._create_sale_order(kit_a, 1, uom=dozen_uom)
        line = order.order_line
        self.assertEqual(line.omni_kit_recipe["kit_uom_id"], dozen_uom.id)
        self.assertEqual(
            line.omni_kit_recipe["components"],
            {str(comp_b.id): {"uom_id": unit_uom.id, "qty": 12.0}},
        )
        self.assertEqual(line._omni_kit_current_recipe(), {comp_b.id: 12.0})

        picking = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(picking, {comp_b: 12.0})
        self.assertEqual(line._omni_kit_delivered_count(), 1.0)

    def test_stored_uom_kept_when_propagation_changes(self):
        """The current recipe is expressed in the stored component UoM even if procurement UoM rules change."""
        dozen_uom = self.env.ref("uom.product_uom_dozen")
        param = self.env["ir.config_parameter"].sudo()
        param.set_bool("stock.propagate_uom", True)
        comp_b = self._storable("PropOff B")
        kit_a = self._storable("PropOff Kit A")
        self._dozen_line_bom(kit_a, comp_b)
        self.set_qty(comp_b, 24, self.stock_location, log=False)

        line = self._create_sale_order(kit_a, 1, uom=dozen_uom).order_line
        self.assertEqual(
            line.omni_kit_recipe["components"],
            {str(comp_b.id): {"uom_id": dozen_uom.id, "qty": 12.0}},
        )
        param.set_bool("stock.propagate_uom", False)
        self.assertEqual(line._omni_kit_current_recipe(), {comp_b.id: 12.0})

    def _batch_kit_line(self, name):
        """One BoM yields 500 kits from 1 B and 500 C; sell 500 kits (per kit: B=0.002, C=1.0)."""
        comp_b = self._storable(f"{name} B")
        comp_c = self._storable(f"{name} C")
        kit = self._storable(f"{name} Kit")
        self._phantom_bom(kit, [(comp_b, 1), (comp_c, 500)], qty=500.0)
        self.set_qty(comp_b, 10, self.stock_location, log=False)
        self.set_qty(comp_c, 1000, self.stock_location, log=False)
        order = self._create_sale_order(kit, 500)
        return order, order.order_line, comp_b, comp_c

    def test_delivered_count_keeps_sub_precision_component(self):
        """A positive per-kit ratio below UoM precision still limits the delivered kit count."""
        order, line, comp_b, comp_c = self._batch_kit_line("SubPrec")
        self.assertEqual(line.omni_kit_recipe["components"][str(comp_b.id)]["qty"], 0.002)
        picking = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(picking, {comp_b: 0.0, comp_c: 500.0})
        self.assertEqual(line._omni_kit_delivered_count(), 0.0)
        backorder = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(backorder)
        self.assertEqual(line._omni_kit_delivered_count(), 500.0)

    def test_recipe_matches_tells_sub_precision_ratios_apart(self):
        """Per-kit ratios 0.002 and 0.003 are different recipes."""
        _order, line, comp_b, comp_c = self._batch_kit_line("SubMatch")
        self.assertTrue(line._omni_kit_recipe_matches({comp_b.id: 0.002, comp_c.id: 1.0}))
        self.assertFalse(line._omni_kit_recipe_matches({comp_b.id: 0.003, comp_c.id: 1.0}))

    def _tiny_ratio_kit_line(self, name):
        """Product Unit precision 6; 100,000 kits from 0.00001 B and 100,000 C (per kit: B=1e-10)."""
        self.env["decimal.precision"].search([("name", "=", "Product Unit")]).digits = 6
        comp_b = self._storable(f"{name} B")
        comp_c = self._storable(f"{name} C")
        kit = self._storable(f"{name} Kit")
        self._phantom_bom(kit, [(comp_b, 0.00001), (comp_c, 100000)], qty=100000.0)
        self.set_qty(comp_b, 10, self.stock_location, log=False)
        self.set_qty(comp_c, 200000, self.stock_location, log=False)
        order = self._create_sale_order(kit, 100000)
        return order, order.order_line, comp_b, comp_c

    def test_delivered_count_keeps_ratio_below_nine_decimals(self):
        """A per-kit ratio of 1e-10 still limits the delivered kit count."""
        order, line, comp_b, comp_c = self._tiny_ratio_kit_line("Tiny")
        self.assertEqual(line.omni_kit_recipe["components"][str(comp_b.id)]["qty"], 1e-10)
        picking = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(picking, {comp_b: 0.0, comp_c: 100000.0})
        self.assertEqual(line._omni_kit_delivered_count(), 0.0)
        backorder = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        self._deliver_picking(backorder)
        self.assertEqual(line._omni_kit_delivered_count(), 100000.0)

    def test_recipe_matches_tells_ratios_below_nine_decimals_apart(self):
        """Per-kit ratios 1e-10 and 2e-10 are different recipes."""
        _order, line, comp_b, comp_c = self._tiny_ratio_kit_line("TinyMatch")
        self.assertTrue(line._omni_kit_recipe_matches({comp_b.id: 1e-10, comp_c.id: 1.0}))
        self.assertFalse(line._omni_kit_recipe_matches({comp_b.id: 2e-10, comp_c.id: 1.0}))

    def test_optional_zero_quantity_component_keeps_recipe_unchanged(self):
        """A zero-quantity BoM line procures nothing, so an unchanged BoM still matches."""
        comp_b = self._storable("Optional B")
        comp_c = self._storable("Optional C")
        kit = self._storable("Optional Kit")
        self._phantom_bom(kit, [(comp_b, 1), (comp_c, 0)])
        self.set_qty(comp_b, 10, self.stock_location, log=False)
        line = self._create_sale_order(kit, 1).order_line
        self.assertEqual(
            line.omni_kit_recipe["components"],
            {str(comp_b.id): {"uom_id": comp_b.uom_id.id, "qty": 1.0}},
        )
        self.assertEqual(line._omni_kit_current_recipe(), {comp_b.id: 1.0})
        self.assertTrue(line._omni_kit_recipe_matches(line._omni_kit_current_recipe()))

    def _neutral_parent_fixture(self):
        """One company-neutral parent BoM over a shared sub-kit with company-specific child BoMs."""
        product = self.env["product.product"]
        shared_n = product.create({"name": "Neutral N", "is_storable": True, "company_id": False})
        shared_a = product.create({"name": "Neutral A", "is_storable": True, "company_id": False})
        comp_b = self._storable("Neutral B")
        comp_c = self._storable("Neutral C", company=self.company_b)
        self._phantom_bom(shared_n, [(comp_b, 1)], company=self.company)
        self._phantom_bom(shared_n, [(comp_c, 1)], company=self.company_b)
        self.env["mrp.bom"].create({
            "product_tmpl_id": shared_a.product_tmpl_id.id,
            "product_id": shared_a.id,
            "type": "phantom",
            "product_qty": 1.0,
            "company_id": False,
            "bom_line_ids": [Command.create({
                "product_id": shared_n.id, "product_qty": 1.0, "uom_id": shared_n.uom_id.id,
            })],
        })
        self.set_qty(comp_b, 5, self.stock_location, log=False)
        self.set_qty(comp_c, 5, self._warehouse_for(self.company_b).lot_stock_id, log=False)
        return shared_a, comp_b, comp_c

    def test_current_recipe_neutral_parent_uses_line_company(self):
        """The current recipe of a company-B line explodes company-B child BoMs from an A-first env.

        Confirming this order fails in plain Odoo (no omni module), so the line stays a draft quote.
        """
        shared_a, comp_b, comp_c = self._neutral_parent_fixture()
        line = self._create_sale_order(shared_a, 1, company=self.company_b, confirm=False).order_line
        line = line.with_context(
            allowed_company_ids=[self.company.id, self.company_b.id], company_id=self.company.id,
        )
        self.assertEqual(line._omni_kit_current_recipe(), {comp_c.id: 1.0})
        self.assertNotIn(comp_b.id, line._omni_kit_current_recipe())

    def _salesperson_kit_order(self, name, confirm=True):
        """Draft or confirmed kit order, plus a user that only has the salesperson group."""
        comp_b = self._storable(f"{name} B")
        kit = self._storable(f"{name} Kit")
        self._phantom_bom(kit, [(comp_b, 2)])
        self.set_qty(comp_b, 10, self.stock_location, log=False)
        user = self.env["res.users"].create({
            "name": f"{name} Salesperson",
            "login": f"{name.lower()}-salesperson",
            "group_ids": [Command.set([
                self.env.ref("base.group_user").id,
                self.env.ref("sales_team.group_sale_salesman").id,
            ])],
        })
        order = self._create_sale_order(kit, 1, confirm=False)
        order.user_id = user
        if confirm:
            order.with_user(user).action_confirm()
        return order, user

    def test_salesperson_cannot_overwrite_recipe_evidence(self):
        """Ordinary sale-line access cannot rewrite the snapshot or clear the mixed marker."""
        order, user = self._salesperson_kit_order("Guard Write")
        line = order.order_line
        snapshot = dict(line.omni_kit_recipe)
        self.assertTrue(snapshot)
        line.omni_kit_recipe_mixed = True
        for vals in ({"omni_kit_recipe": {"components": {}}}, {"omni_kit_recipe_mixed": False}):
            with self.assertRaises(AccessError):
                line.with_user(user).write(vals)
        self.assertEqual(line.omni_kit_recipe, snapshot)
        self.assertTrue(line.omni_kit_recipe_mixed)
        line.write({"omni_kit_recipe_mixed": False})
        self.assertFalse(line.omni_kit_recipe_mixed)

    def test_salesperson_cannot_create_line_with_recipe_evidence(self):
        """Create vals and creation defaults cannot carry a recipe, and a copied order starts clean."""
        order, user = self._salesperson_kit_order("Guard Create")
        kit = order.order_line.product_id
        fake = {"kit_uom_id": kit.uom_id.id, "components": {}}
        line_model = self.env["sale.order.line"].with_user(user)
        for vals in ({"omni_kit_recipe": fake}, {"omni_kit_recipe_mixed": True}):
            with self.assertRaises(AccessError):
                line_model.create({"order_id": order.id, "product_id": kit.id, **vals})
        with self.assertRaises(AccessError):
            line_model.with_context(default_omni_kit_recipe=fake).create(
                {"order_id": order.id, "product_id": kit.id},
            )
        copied = order.with_user(user).copy().order_line
        self.assertFalse(copied.omni_kit_recipe)
        self.assertFalse(copied.omni_kit_recipe_mixed)

    def test_salesperson_personal_default_cannot_set_recipe_evidence(self):
        """A personal ir.default is resolved inside create, yet it cannot persist recipe evidence."""
        order, user = self._salesperson_kit_order("Guard Default")
        kit = order.order_line.product_id
        fake = {"kit_uom_id": kit.uom_id.id, "components": {}}
        line_model = self.env["sale.order.line"].with_user(user)
        for name, value in (("omni_kit_recipe", fake), ("omni_kit_recipe_mixed", True)):
            self.env["ir.default"].set("sale.order.line", name, value, user_id=user.id)
            with self.assertRaises(AccessError):
                line_model.create({"order_id": order.id, "product_id": kit.id})
        self.assertEqual(len(order.order_line), 1)

    def test_salesperson_confirmation_still_records_snapshot(self):
        """The procurement path stores the recipe and the mixed marker under a plain salesperson."""
        order, user = self._salesperson_kit_order("Guard Confirm")
        line = order.order_line
        self.assertTrue(line.omni_kit_recipe)
        self.assertFalse(line.omni_kit_recipe_mixed)
        line.product_id.bom_ids.bom_line_ids.product_qty = 3.0
        line.with_user(user).write({"product_uom_qty": 2})
        self.assertTrue(line.omni_kit_recipe_mixed)
