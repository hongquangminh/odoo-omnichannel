# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods
"""Kit return receipt: the credit note waits for every snapshot component, per return line."""
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests.common import new_test_user, tagged

from .common import KitReturnCase

POLICIES = ("order", "delivery")


@tagged("post_install", "-at_install")
class TestKitReturnReceipt(KitReturnCase):
    """A kit return is invoiced only when the stored recipe is fully back, whatever the invoicing policy."""

    def setUp(self):  # pylint: disable=invalid-name
        """Stock the components and create a user who only belongs to the warehouse group."""
        super().setUp()
        self.comp_plain = self._make_component("Plain Item", 30000)
        for product, quantity in ((self.comp_b, 24), (self.comp_c, 48), (self.comp_plain, 10)):
            self.receive_stock(product, quantity, product.standard_price)
        self.wh_user = new_test_user(self.env, login="kit_wh_user", groups="stock.group_stock_user")

    # --- helpers ---------------------------------------------------------------------------

    def _return(self, origin, sn, quantities=None):
        """Confirmed return order whose refund Shopee already settled."""
        order = self.make_return(origin, quantities or {origin.order_line: 1}, confirm=False)
        order.write({
            "omni_shopee_return_sn": sn, "omni_shopee_return_status": "REFUND_PAID",
            "omni_shopee_return_solution": "RETURN_AND_REFUND",
        })
        order.action_confirm()
        return order

    def _receive(self, order, quantities, user=None):
        """Validate the open receipt; a key is a product, or (return line id, product) for one line."""
        picking = order.picking_ids.filtered(lambda item: item.state not in ("done", "cancel"))
        self.assertEqual(len(picking), 1)
        picking = picking.with_user(user or self.env.user)
        for move in picking.move_ids:
            quantity = quantities.get((move.sale_line_id.id, move.product_id), quantities.get(move.product_id, 0.0))
            move.write({"quantity": quantity, "picked": quantity > 0})
        picking.with_context(cancel_backorder=False)._action_done()
        return picking

    def _refunds(self, order):
        return order.invoice_ids.filtered(lambda move: move.move_type == "out_refund" and move.state != "cancel")

    def _missing_activities(self, order):
        return order.activity_ids.filtered(lambda act: act.omni_alert_key == f"omni_kit_missing:{order.id}")

    def _missing(self, order):
        return {(line.id, product): quantity for line, product, quantity in order._omni_kit_missing()}

    # --- tests -----------------------------------------------------------------------------

    def test_missing_component_blocks_both_policies(self):
        """Two kits returned, 2 B and 2 C back: no credit note, one activity, done when 2 C arrive."""
        for policy in POLICIES:
            with self.subTest(policy=policy):
                combo = self._make_combo(f"Missing {policy}", self.comp_b, self.comp_c)
                self._set_invoice_policy(combo, policy)
                origin, _invoice = self.make_kit_origin(product=combo, qty=2)
                return_so = self._return(origin, f"RET-MISS-{policy}", {origin.order_line: 2})
                self._receive(return_so, {self.comp_b: 2, self.comp_c: 2}, user=self.wh_user)

                self.assertFalse(self._refunds(return_so))
                return_so._shopee_credit_note_safely()
                self.assertFalse(self._refunds(return_so))
                with self.assertRaises(UserError):
                    return_so.action_shopee_create_credit_note()
                activity = self._missing_activities(return_so)
                self.assertEqual(len(activity), 1)
                self.assertIn("Kit Component C", activity.note)
                self.assertNotIn("Kit Component B", activity.note)

                self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
                self.assertEqual(self._missing_activities(return_so), activity)
                # The compensation path restores an activity that was lost (receipt hook never ran).
                activity.unlink()
                self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
                self.assertEqual(len(self._missing_activities(return_so)), 1)

                self._receive(return_so, {self.comp_c: 2})
                self.assertFalse(self._missing_activities(return_so))
                self.assertEqual(len(self._refunds(return_so)), 1)

    def test_successive_returns(self):
        """The second return of one kit needs its own 1 B + 2 C; earlier received goods are not reused."""
        for policy in POLICIES:
            with self.subTest(policy=policy):
                combo = self._make_combo(f"Successive {policy}", self.comp_b, self.comp_c)
                self._set_invoice_policy(combo, policy)
                origin, _invoice = self.make_kit_origin(product=combo, qty=2)
                first = self._return(origin, f"RET-SUCC1-{policy}")
                self._receive(first, {self.comp_b: 1, self.comp_c: 2})
                self.assertEqual(len(self._refunds(first)), 1)

                second = self._return(origin, f"RET-SUCC2-{policy}")
                line = second.order_line
                self.assertEqual(line._omni_kit_required(), {self.comp_b.id: 1.0, self.comp_c.id: 2.0})
                self.assertEqual(line._omni_kit_received(), {})
                self.assertEqual(self._missing(second), {(line.id, self.comp_b): 1.0, (line.id, self.comp_c): 2.0})
                second._shopee_credit_note_safely()
                self.assertFalse(self._refunds(second))
                self._receive(second, {self.comp_b: 1, self.comp_c: 2})
                self.assertEqual(len(self._refunds(second)), 1)

    def test_snapshot_requirements_after_bom_edit(self):
        """A return after a BoM edit still needs the sold recipe (2 B + 4 C) and stays held in draft."""
        for policy in POLICIES:
            with self.subTest(policy=policy):
                combo = self._make_combo(f"Snapshot {policy}", self.comp_b, self.comp_c)
                self._set_bom_qty(combo, self.comp_b, 2)
                self._set_bom_qty(combo, self.comp_c, 4)
                self._set_invoice_policy(combo, policy)
                origin, _invoice = self.make_kit_origin(product=combo, qty=2)
                self._set_bom_qty(combo, self.comp_b, 1)
                self._set_bom_qty(combo, self.comp_c, 2)
                return_so = self.make_kit_return(origin, 1, confirm=False)
                self.assertEqual(
                    return_so.order_line._omni_kit_required(), {self.comp_b.id: 2.0, self.comp_c.id: 4.0},
                )
                with self.assertRaises(UserError), self.env.cr.savepoint():
                    return_so.action_confirm()
                self.assertEqual(return_so.state, "draft")
                self.assertFalse(self._refunds(return_so))

    def test_mixed_kit_and_plain_return(self):
        """Only the kit line is checked by component; the plain line keeps the slice-2 rule."""
        for policy in POLICIES:
            with self.subTest(policy=policy):
                combo = self._make_combo(f"Mixed {policy}", self.comp_b, self.comp_c)
                self._set_invoice_policy(combo, policy)
                self.comp_plain.invoice_policy = policy
                origin = self.env["sale.order"].create({
                    "partner_id": self.partner.id, "company_id": self.company.id,
                    "warehouse_id": self.warehouse.id, "omni_store_id": self.shopee_store.id,
                    "order_line": [
                        Command.create({"product_id": combo.id, "product_uom_qty": 1, "price_unit": 100000,
                                        "tax_ids": [Command.clear()]}),
                        Command.create({"product_id": self.comp_plain.id, "product_uom_qty": 1,
                                        "price_unit": 30000, "tax_ids": [Command.clear()]}),
                    ],
                })
                origin.action_confirm()
                self.validate_picking(origin.picking_ids)
                invoice = origin._create_invoices()
                invoice.write({"journal_id": self.sale_journal.id, "invoice_date": origin.date_order.date()})
                invoice.action_post()
                kit_line, plain_line = origin.order_line
                return_so = self._return(origin, f"RET-MIXED-{policy}", {kit_line: 1, plain_line: 1})

                self._receive(return_so, {self.comp_b: 1, self.comp_c: 1})
                self.assertEqual(
                    self._missing(return_so), {(return_so.order_line[0].id, self.comp_c): 1.0},
                )
                self.assertFalse(self._refunds(return_so))
                self._receive(return_so, {self.comp_c: 1})
                self.assertEqual(self._missing(return_so), {})
                self.assertFalse(self._missing_activities(return_so))
                blocker = return_so._shopee_credit_note_blocker()
                self.assertNotIn("Kit Component", blocker or "")
                self._receive(return_so, {self.comp_plain: 1})
                self.assertEqual(len(self._refunds(return_so)), 1)

    def test_two_lines_same_kit_counted_per_line(self):
        """Components received for one return line never count for the other line of the same kit."""
        for policy in POLICIES:
            with self.subTest(policy=policy):
                combo = self._make_combo(f"Two Lines {policy}", self.comp_b, self.comp_c)
                self._set_invoice_policy(combo, policy)
                origin = self.env["sale.order"].create({
                    "partner_id": self.partner.id, "company_id": self.company.id,
                    "warehouse_id": self.warehouse.id, "omni_store_id": self.shopee_store.id,
                    "order_line": [Command.create({
                        "product_id": combo.id, "product_uom_qty": 1, "price_unit": 100000,
                        "tax_ids": [Command.clear()],
                    }) for _index in range(2)],
                })
                origin.action_confirm()
                self.validate_picking(origin.picking_ids)
                invoice = origin._create_invoices()
                invoice.write({"journal_id": self.sale_journal.id, "invoice_date": origin.date_order.date()})
                invoice.action_post()
                first, second = origin.order_line
                return_so = self._return(origin, f"RET-TWO-{policy}", {first: 1, second: 1})
                return_first, return_second = return_so.order_line

                self._receive(return_so, {
                    (return_first.id, self.comp_b): 1, (return_first.id, self.comp_c): 2,
                })
                self.assertEqual(return_first._omni_kit_received(), {self.comp_b.id: 1.0, self.comp_c.id: 2.0})
                self.assertEqual(return_second._omni_kit_received(), {})
                self.assertEqual(
                    self._missing(return_so),
                    {(return_second.id, self.comp_b): 1.0, (return_second.id, self.comp_c): 2.0},
                )
                self.assertFalse(self._refunds(return_so))
                self._receive(return_so, {self.comp_b: 1, self.comp_c: 2})
                self.assertEqual(self._missing(return_so), {})
                self.assertEqual(len(self._refunds(return_so)), 1)

    def test_received_converted_to_stored_component_uom(self):
        """A receipt in another UoM than the one stored at sale time is converted before it is counted."""
        unit, dozen = self.env.ref("uom.product_uom_unit"), self.env.ref("uom.product_uom_dozen")
        comp = self._make_component("Dozen B", 1000)
        self.receive_stock(comp, 24, 1000)
        combo = self._make_combo("Dozen Kit", comp, self.comp_c)
        combo.bom_ids.bom_line_ids.filtered(lambda bom_line: bom_line.product_id == comp).uom_id = dozen
        origin, _invoice = self.make_kit_origin(product=combo)
        stored = origin.order_line.omni_kit_recipe["components"][str(comp.id)]
        self.assertEqual((stored["uom_id"], stored["qty"]), (unit.id, 12.0))
        self.env["ir.config_parameter"].sudo().set_bool("stock.propagate_uom", True)
        return_so = self._return(origin, "RET-UOM")
        self.assertEqual(return_so.picking_ids.move_ids.filtered(lambda move: move.product_id == comp).uom_id, dozen)

        self._receive(return_so, {comp: 1, self.comp_c: 2})
        self.assertEqual(return_so.order_line._omni_kit_received()[comp.id], 12.0)
        self.assertEqual(return_so._omni_kit_missing(), [])

    def test_activity_sudo_scope(self):
        """A warehouse-only user cannot read the store yet the activity appears; nothing else is writable."""
        self.assertFalse(self.shopee_store.with_user(self.wh_user).has_access("read"))
        origin, _invoice = self.make_kit_origin(qty=2)
        return_so = self._return(origin, "RET-SCOPE", {origin.order_line: 2})
        self._receive(return_so, {self.comp_b: 2, self.comp_c: 2}, user=self.wh_user)
        activity = self._missing_activities(return_so)
        self.assertEqual(len(activity), 1)
        self.assertEqual(activity.user_id, origin.user_id or self.shopee_store.user_id or self.env.user)
        with self.assertRaises(AccessError):
            origin.invoice_ids.with_user(self.wh_user).write({"ref": "not allowed"})

        self._receive(return_so, {self.comp_c: 2}, user=self.wh_user)
        self.assertFalse(self._missing_activities(return_so))
        self.assertFalse(self._refunds(return_so))
        return_so._shopee_credit_note_safely()
        self.assertEqual(len(self._refunds(return_so)), 1)

    def test_activity_recipient_prefers_store_alert_user(self):
        """The store's alert user gets the activity before the salesperson."""
        alert_user = new_test_user(self.env, login="kit_alert_user", groups="stock.group_stock_user")
        self.shopee_store.alert_user_ids = [Command.set(alert_user.ids)]
        origin, _invoice = self.make_kit_origin(qty=2)
        return_so = self._return(origin, "RET-RECIPIENT", {origin.order_line: 2})
        self._receive(return_so, {self.comp_b: 2, self.comp_c: 2})
        self.assertEqual(self._missing_activities(return_so).user_id, alert_user)

    def test_picking_hook_failure_is_swallowed(self):
        """A failing activity never blocks the receipt; only the exception class reaches the log."""
        origin, _invoice = self.make_kit_origin(qty=2)
        return_so = self._return(origin, "RET-HOOK", {origin.order_line: 2})
        logger = "odoo.addons.omni_shopee_return_mrp.models.stock_picking"
        with patch.object(type(return_so), "_omni_kit_missing_activity", side_effect=RuntimeError("tok-123")), \
                self.assertLogs(logger, "WARNING") as logs:
            picking = self._receive(return_so, {self.comp_b: 2, self.comp_c: 4}, user=self.wh_user)
        self.assertEqual(picking.state, "done")
        self.assertTrue(any("RuntimeError" in line for line in logs.output))
        self.assertFalse(any("tok-123" in line for line in logs.output))
