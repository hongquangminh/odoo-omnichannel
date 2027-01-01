# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods
"""Kit return receipt: the credit note waits for every snapshot component, per return line."""
from datetime import timedelta
import runpy
from unittest.mock import patch

from psycopg2 import OperationalError

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests.common import new_test_user, tagged
from odoo.tools import file_path

from .common import KitReturnCase

POLICIES = ("order", "delivery")


@tagged("post_install", "-at_install")
class TestKitReturnReceipt(KitReturnCase):
    """A kit return is invoiced only when the stored recipe is fully back, whatever the invoicing policy."""

    @classmethod
    def setUpClass(cls):  # pylint: disable=invalid-name
        """Create a user who only belongs to the warehouse group."""
        super().setUpClass()
        cls.wh_user = new_test_user(cls.env, login="kit_wh_user", groups="stock.group_stock_user")

    def setUp(self):  # pylint: disable=invalid-name
        """Stock the components independently for each receipt scenario."""
        super().setUp()
        self.comp_plain = self._make_component("Plain Item", 30000)
        for product, quantity in ((self.comp_b, 24), (self.comp_c, 48), (self.comp_plain, 10)):
            self.receive_stock(product, quantity, product.standard_price)

    # --- helpers ---------------------------------------------------------------------------

    def _return(self, origin, sn, quantities=None):
        """Confirmed return order whose refund Shopee already settled."""
        order = self.make_return(origin, quantities or {origin.order_line: 1}, confirm=False)
        order.write({
            "omni_shopee_return_sn": sn,
            "omni_shopee_return_solution": "RETURN_AND_REFUND",
        })
        order._shopee_set_return_status("REFUND_PAID", abs(order.amount_total))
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

    def test_standard_invoice_waits_for_full_kit_receipt(self):
        """Standard Sales invoicing waits for the last component even under ordered invoicing."""
        self._set_invoice_policy(self.combo_a, "order")
        origin, invoice = self.make_kit_origin()
        order = self.make_kit_return(origin, 1, confirm=False)
        order.write({
            "omni_shopee_return_sn": "RET-STANDARD",
            "omni_shopee_return_solution": "RETURN_AND_REFUND",
        })
        order.action_confirm()
        self._receive(order, {self.comp_b: 1, self.comp_c: 1})
        with self.assertRaisesRegex(UserError, "Kit components not received yet"):
            order._create_invoices(final=True)
        self.assertFalse(self._refunds(order))

        self._receive(order, {self.comp_c: 1})
        credit = order._create_invoices(final=True)
        self.assertEqual(credit.move_type, "out_refund")
        self.assertEqual(credit.omni_return_origin_invoice_id, invoice)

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
                self.assertIn("Kit Component C: 2", activity.note)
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

    def test_imported_return_receives_into_configured_sublocation(self):
        """A return destination below the selling warehouse counts toward the kit receipt."""
        location = self.env["stock.location"].create({
            "name": "Kit Returns Inspection",
            "usage": "internal",
            "location_id": self.warehouse.lot_stock_id.id,
            "company_id": self.company.id,
        })
        self.shopee_store.write({
            "shopee_auto_confirm_returns": True,
            "shopee_return_dest_location_id": location.id,
        })
        origin, _invoice = self.make_kit_origin()
        origin._omni_create_mapping(self.shopee_store, "ORDER-INSPECTION")
        self.combo_a._omni_create_mapping(self.shopee_store, "220-0")
        detail = {
            "order_sn": "ORDER-INSPECTION",
            "status": "ACCEPTED", "return_solution": "RETURN_AND_REFUND",
            "item": [{"item_id": 220, "model_id": 0, "amount": 1}],
        }
        with patch("odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail", side_effect=[
            detail, dict(detail, status="REFUND_PAID", refund_amount=100000),
        ]):
            order = self.shopee_store._shopee_process_return("RET-INSPECTION")
            self.assertEqual(self.shopee_store._shopee_process_return("RET-INSPECTION"), order)
        self.assertEqual(order.state, "sale")
        self.assertEqual(order.picking_ids.move_ids.location_dest_id, location)
        self._receive(order, {self.comp_b: 1, self.comp_c: 2})
        self.assertFalse(self._missing(order))
        self.assertEqual(len(self._refunds(order)), 1)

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

    def test_shopee_sale_payload_to_kit_credit_note(self):
        """Import a Shopee sale and return, then post the credit note after the kit arrives."""
        self.fake_adapter_patcher.stop()
        store = self.shopee_store.with_context(queue_job__no_delay=True)
        shipping = self.env["product.product"].create({
            "name": "Marketplace Shipping", "type": "service", "taxes_id": [Command.clear()],
        })
        store.write({
            "warehouse_id": self.warehouse.id, "shipping_product_id": shipping.id,
            "shopee_auto_confirm_returns": True,
        })
        self.combo_a._omni_create_mapping(store, "221-0")
        self.partner._omni_create_mapping(store, "555")
        sale_payload = {
            "order_sn": "KIT-PIPELINE-SALE",
            "order_status": "READY_TO_SHIP",
            "currency": self.company.currency_id.name,
            "buyer_user_id": 555,
            "payment_method": "Cash on Delivery",
            "buyer_username": "kit-pipeline-buyer",
            "total_amount": 100000,
            "item_list": [{
                "item_id": 221, "model_id": 0, "item_name": self.combo_a.name,
                "model_quantity_purchased": 1,
                "model_original_price": 100000, "model_discounted_price": 100000,
            }],
        }
        api = "odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient"
        with patch(f"{api}.receive_order", return_value=sale_payload):
            origin = store._omni_create_input_record(sale_payload).order_id
        self.assertTrue(origin)
        kit_line = origin.order_line.filtered(lambda line: not line.is_delivery)
        self.assertEqual(kit_line.product_id, self.combo_a)
        if origin.state == "draft":
            origin.action_confirm()
        self.assertTrue(kit_line.omni_kit_recipe)
        self.validate_picking(origin.picking_ids)
        invoice = origin._create_invoices()
        invoice.write({"journal_id": self.sale_journal.id, "invoice_date": fields.Date.today()})
        invoice.action_post()

        return_payload = {
            "order_sn": sale_payload["order_sn"], "status": "ACCEPTED",
            "return_solution": "RETURN_AND_REFUND",
            "item": [{"item_id": 221, "model_id": 0, "amount": 1}],
        }
        with patch(f"{api}.get_return_detail", side_effect=[
            return_payload, dict(return_payload, status="REFUND_PAID", refund_amount=100000),
        ]):
            order = store._shopee_process_return("KIT-PIPELINE-RETURN")
            self.assertEqual(store._shopee_process_return("KIT-PIPELINE-RETURN"), order)
        self.assertEqual(order.omni_return_origin_id, origin)
        self.assertEqual(order.state, "sale")
        self.assertFalse(self._refunds(order))
        self._receive(order, {self.comp_b: 1, self.comp_c: 2})
        credit_note = self._refunds(order)
        self.assertEqual(credit_note.state, "posted")
        self.assertEqual(credit_note.omni_return_origin_invoice_id, invoice)
        self.assertEqual(credit_note.invoice_line_ids.product_id, self.combo_a)

    def test_snapshot_requirements_after_bom_edit(self):
        """A return after a BoM edit still needs the sold recipe (2 B + 4 C) and stays held in draft."""
        for policy in POLICIES:
            with self.subTest(policy=policy):
                combo = self._make_combo(f"Snapshot {policy}", self.comp_b, self.comp_c)
                self._set_bom_qty(combo, self.comp_b, 2)
                self._set_bom_qty(combo, self.comp_c, 4)
                self._set_invoice_policy(combo, policy)
                origin, _invoice = self.make_kit_origin(product=combo, qty=2, deliver=False, invoice=False)
                first = origin.picking_ids
                for move in first.move_ids:
                    quantity = 2.0 if move.product_id == self.comp_b else 4.0
                    move.write({"quantity": quantity, "picked": True})
                first.with_context(cancel_backorder=False)._action_done()
                self.assertEqual(origin.order_line._omni_kit_delivered_count(), 1.0)
                self._set_bom_qty(combo, self.comp_b, 1)
                self._set_bom_qty(combo, self.comp_c, 2)
                self.validate_picking(first.backorder_ids)
                self.assertEqual(origin.order_line._omni_kit_delivered_count(), 2.0)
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
        # The salesperson here is the archived OdooBot, so the confirming user is the last resort.
        self.assertFalse(origin.user_id.active)
        self.assertEqual(activity.user_id, self.wh_user)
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

    def test_activity_assignee_skips_archived_users(self):
        """An archived salesperson or store user never receives the activity; the confirming user is last."""
        salesperson = new_test_user(self.env, login="kit_archived_sales", groups="sales_team.group_sale_salesman")
        store_user = new_test_user(self.env, login="kit_store_owner", groups="stock.group_stock_user")
        self.shopee_store.user_id = store_user
        origin, _invoice = self.make_kit_origin(qty=4)
        origin.user_id = salesperson
        salesperson.active = False

        first = self._return(origin, "RET-ARCH-1", {origin.order_line: 2})
        self._receive(first, {self.comp_b: 2, self.comp_c: 2}, user=self.wh_user)
        self.assertEqual(self._missing_activities(first).user_id, store_user)

        store_user.active = False
        second = self._return(origin, "RET-ARCH-2", {origin.order_line: 2})
        self._receive(second, {self.comp_b: 2, self.comp_c: 2}, user=self.wh_user)
        self.assertEqual(self._missing_activities(second).user_id, self.wh_user)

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

    def test_confirmed_kit_without_snapshot_cannot_be_credited(self):
        """Upgrade-era kits without evidence need reconciliation even after confirmation."""
        for policy in POLICIES:
            with self.subTest(policy=policy):
                combo = self._make_combo(f"Legacy {policy}", self.comp_b, self.comp_c)
                self._set_invoice_policy(combo, policy)
                origin, _invoice = self.make_kit_origin(product=combo, qty=2)
                order = self._return(origin, f"RET-LEGACY-{policy}", {origin.order_line: 2})
                origin.order_line.sudo().omni_kit_recipe = False
                self._receive(order, {self.comp_b: 2, self.comp_c: 2}, user=self.wh_user)
                order._shopee_credit_note_safely()
                self.assertFalse(self._refunds(order))
                with self.assertRaisesRegex(UserError, "delivered before kit recipe snapshots"):
                    order.action_shopee_create_credit_note()

    def test_complete_snapshot_receipt_survives_a_later_bom_edit(self):
        """The historical receipt produces exactly one credit for the returned kit."""
        for policy in POLICIES:
            with self.subTest(policy=policy):
                combo = self._make_combo(f"Late Edit {policy}", self.comp_b, self.comp_c)
                self._set_invoice_policy(combo, policy)
                origin, _invoice = self.make_kit_origin(product=combo)
                order = self._return(origin, f"RET-LATE-EDIT-{policy}")
                self._set_bom_qty(combo, self.comp_c, 1)
                self._receive(order, {self.comp_b: 1, self.comp_c: 2})
                self.assertEqual(order._omni_kit_missing(), [])
                self.assertEqual(order.order_line.qty_delivered, -1.0)
                refunds = self._refunds(order)
                self.assertEqual(len(refunds), 1)
                self.assertEqual(refunds.invoice_line_ids.quantity, 1.0)

    def test_activity_failure_leaves_origin_invoice_posted(self):
        """An activity failure never aborts posting of the origin invoice."""
        origin, _invoice = self.make_kit_origin(invoice=False)
        order = self._return(origin, "RET-ACTIVITY-FAIL")
        invoice = origin._create_invoices()
        invoice.write({"journal_id": self.sale_journal.id, "invoice_date": origin.date_order.date()})
        logger = "odoo.addons.omni_shopee_return_mrp.models.sale_order"
        with patch.object(type(order), "_omni_kit_missing_activity", side_effect=UserError("privileged detail")), \
                self.assertLogs(logger, "WARNING") as logs:
            invoice.action_post()
        self.assertEqual(invoice.state, "posted")
        self.assertFalse(self._refunds(order))
        self.assertIn("UserError", logs.output[0])
        self.assertNotIn("privileged detail", logs.output[0])

    def test_activity_transient_error_is_reraised(self):
        """A transient database error must reach the job runner for a retry, not be swallowed."""
        origin, _invoice = self.make_kit_origin()
        order = self._return(origin, "RET-TRANSIENT")
        with patch.object(
            type(order), "_omni_kit_missing_activity", side_effect=OperationalError("serialization"),
        ), patch.object(
            type(self.shopee_store), "_omni_reraise_if_transient", side_effect=RuntimeError("reraised"),
        ), self.assertRaisesRegex(RuntimeError, "reraised"):
            order._shopee_credit_note_safely()

    def test_one_unit_cannot_satisfy_one_dozen_in_the_snapshot(self):
        """Spec 5.2.9b opposite direction: one unit received against one required dozen is short."""
        unit, dozen = self.env.ref("uom.product_uom_unit"), self.env.ref("uom.product_uom_dozen")
        for policy in POLICIES:
            with self.subTest(policy=policy):
                comp = self._make_component(f"Pack {policy}", 1000)
                self.receive_stock(comp, 24, 1000)
                combo = self._make_combo(f"Pack Kit {policy}", comp, self.comp_c)
                self._set_invoice_policy(combo, policy)
                combo.bom_ids.bom_line_ids.filtered_domain([("product_id", "=", comp.id)]).uom_id = dozen
                settings = self.env["ir.config_parameter"].sudo()
                settings.set_bool("stock.propagate_uom", True)
                origin, _invoice = self.make_kit_origin(product=combo)
                stored = origin.order_line.omni_kit_recipe["components"][str(comp.id)]
                self.assertEqual((stored["uom_id"], stored["qty"]), (dozen.id, 1.0))
                settings.set_bool("stock.propagate_uom", False)
                order = self._return(origin, f"RET-ONE-UNIT-{policy}")
                move = order.picking_ids.move_ids.filtered_domain([("product_id", "=", comp.id)])
                self.assertEqual(move.uom_id, unit)
                self._receive(order, {comp: 1, self.comp_c: 2})
                order._shopee_credit_note_safely()
                self.assertFalse(self._refunds(order))
                with self.assertRaises(UserError):
                    order.action_shopee_create_credit_note()
                self._receive(order, {comp: 11})
                self.assertEqual(len(self._refunds(order)), 1)

    def test_draft_return_gets_no_missing_activity(self):
        """A draft return has no receipt to wait for, so no missing-components activity is opened."""
        origin, _invoice = self.make_kit_origin()
        order = self.make_return(origin, {origin.order_line: 1}, confirm=False)
        order.write({"omni_shopee_return_sn": "RET-DRAFT", "omni_shopee_return_solution": "RETURN_AND_REFUND"})
        order._shopee_set_return_status("REFUND_PAID", abs(order.amount_total))
        self.assertEqual(order.state, "draft")
        order._omni_kit_missing_activity()
        self.assertFalse(self._missing_activities(order))

    def test_picking_hook_skips_plain_receipts(self):
        """A plain (non-kit) return receipt never touches the keyed activity."""
        origin = self.env["sale.order"].create({
            "partner_id": self.partner.id, "company_id": self.company.id,
            "warehouse_id": self.warehouse.id, "omni_store_id": self.shopee_store.id,
            "order_line": [Command.create({
                "product_id": self.comp_plain.id, "product_uom_qty": 1, "price_unit": 30000,
                "tax_ids": [Command.clear()],
            })],
        })
        origin.action_confirm()
        self.validate_picking(origin.picking_ids)
        invoice = origin._create_invoices()
        invoice.write({"journal_id": self.sale_journal.id, "invoice_date": origin.date_order.date()})
        invoice.action_post()
        order = self._return(origin, "RET-PLAIN-HOOK", {origin.order_line: 1})
        with patch.object(type(order), "_omni_kit_missing_activity") as hook:
            self._receive(order, {self.comp_plain: 1}, user=self.wh_user)
        hook.assert_not_called()

    def test_received_respects_accrual_cutoff(self):
        """Odoo's dated delivered-quantity caller passes a string cutoff; later receipts stay out of it."""
        origin, _invoice = self.make_kit_origin()
        order = self._return(origin, "RET-CUTOFF")
        self._receive(order, {self.comp_b: 1, self.comp_c: 2})
        line = order.order_line
        yesterday = fields.Date.to_string(fields.Date.today() - timedelta(days=1))
        self.assertEqual(line.with_context(accrual_entry_date=yesterday)._omni_kit_received(), {})
        today = fields.Date.to_string(fields.Date.today())
        self.assertEqual(
            line.with_context(accrual_entry_date=today)._omni_kit_received(),
            {self.comp_b.id: 1.0, self.comp_c.id: 2.0},
        )

    def test_partial_receipts_update_the_one_activity(self):
        """A later partial receipt rewrites the note of the same activity instead of adding a second one."""
        origin, _invoice = self.make_kit_origin(qty=2)
        order = self._return(origin, "RET-NOTE", {origin.order_line: 2})
        self._receive(order, {self.comp_b: 2, self.comp_c: 2}, user=self.wh_user)
        activity = self._missing_activities(order)
        self.assertIn("Kit Component C: 2", activity.note)
        self._receive(order, {self.comp_c: 1}, user=self.wh_user)
        self.assertEqual(self._missing_activities(order), activity)
        self.assertIn("Kit Component C: 1", activity.note)
        self.assertNotIn("Kit Component C: 2", activity.note)

    def test_cancel_return_closes_missing_and_is_idempotent(self):
        """Cancelling twice archives one activity and records feedback once."""
        origin, _invoice = self.make_kit_origin()
        order = self._return(origin, "RET-CANCEL-MISSING")
        order._omni_kit_missing_activity()
        activity = self._missing_activities(order)
        self.assertEqual(len(activity), 1)
        order.action_cancel()
        order.action_cancel()
        self.assertFalse(self._missing_activities(order))
        self.assertFalse(activity.active)
        self.assertEqual(activity.feedback, "Automatically closed because the order was cancelled.")
        self.assertEqual(len(order.message_ids.filtered(lambda msg: activity.feedback in msg.body)), 1)

    def test_reconfirm_return_recreates_missing_activity(self):
        """Returning to draft and confirming again schedules a fresh open activity."""
        origin, _invoice = self.make_kit_origin()
        order = self._return(origin, "RET-RECONFIRM")
        order._omni_kit_missing_activity()
        old = self._missing_activities(order)
        order.action_cancel()
        order.action_draft()
        order.action_confirm()
        self.assertFalse(old.active)
        active = self._missing_activities(order)
        self.assertEqual(len(active), 1)
        self.assertNotEqual(active, old)

    def test_shopee_cancel_closes_missing_activity(self):
        """A synced CANCELLED closes the active receipt warning before any goods come back."""
        origin, _invoice = self.make_kit_origin()
        order = self._return(origin, "RET-SHOPEE-CANCEL-MISSING")
        order._omni_kit_missing_activity()
        activity = self._missing_activities(order)
        self.assertEqual(len(activity), 1)
        self.shopee_store._shopee_safe_cancel(order, order.omni_shopee_return_sn)
        self.assertEqual(order.state, "cancel")
        self.assertFalse(activity.active)
        self.assertIn("Automatically closed", activity.feedback)

    def _replay_paid_kit(self, *, sparse=True, auto_credit=True):
        store = self.shopee_store
        store.write({"shopee_auto_confirm_returns": True, "shopee_auto_credit_note": auto_credit})
        self._set_invoice_policy(self.combo_a, "order")
        origin, invoice = self.make_kit_origin()
        self.assertEqual(invoice.state, "posted")
        origin._omni_create_mapping(store, "ORDER-SPARSE")
        self.combo_a._omni_create_mapping(store, "220-0")
        identity = {"return_sn": "RET-SPARSE", "order_sn": "ORDER-SPARSE"}
        detail = {
            **identity,
            "status": "ACCEPTED",
            "return_solution": "RETURN_AND_REFUND",
            "return_refund_type": "RRAOC",
            "reverse_logistics_status": "LOGISTICS_REQUEST_CREATED",
            "item": [{"item_id": 220, "model_id": 0, "amount": 1}],
        }
        order = store._shopee_process_return("RET-SPARSE", detail=detail)
        self.assertEqual(order.state, "sale")
        self.assertTrue(self._missing(order))
        self.assertFalse(self._refunds(order))

        paid = dict(identity if sparse else detail, status="REFUND_PAID", refund_amount=100000)
        self.assertEqual(store._shopee_process_return("RET-SPARSE", detail=paid), order)
        self.assertTrue(order.omni_shopee_refund_paid)
        self.assertEqual(order.order_line._omni_kit_received(), {})
        self.assertFalse(self._refunds(order))
        self.assertEqual(order.omni_shopee_return_solution, "RETURN_AND_REFUND")
        self.assertEqual(order.omni_shopee_return_refund_type, "RRAOC")
        self.assertEqual(order.omni_shopee_reverse_logistics_status, "LOGISTICS_REQUEST_CREATED")
        self.assertTrue(self._missing(order))
        return order

    def test_audit_sparse_replay_cannot_credit_missing_kit(self):
        """A sparse refund waits for receipt, then credits the complete kit once."""
        order = self._replay_paid_kit()
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertFalse(self._refunds(order))
        self._receive(order, {self.comp_b: 1, self.comp_c: 2})
        self.assertEqual(len(self._refunds(order)), 1)
        self.assertEqual(self._refunds(order).state, "posted")

    def test_control_full_payload_waits_for_receipt(self):
        """Full refund details retain the receipt requirement."""
        self._replay_paid_kit(sparse=False)

    def test_control_sparse_auto_credit_disabled(self):
        """The backlog respects disabled automatic credits after a sparse replay."""
        order = self._replay_paid_kit(auto_credit=False)
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertFalse(self._refunds(order))

    def _replay_quantity(self, quantity=None):
        detail = {
            "return_sn": "RET-SPARSE", "order_sn": "ORDER-SPARSE",
            "status": "REFUND_PAID", "refund_amount": 100000,
        }
        if quantity is not None:
            detail["items"] = [{"item_id": 220, "model_id": 0, "amount": quantity}]
        return self.shopee_store._shopee_process_return("RET-SPARSE", detail=detail)

    def test_invalid_quantity_holds_kit_credit_until_corrected(self):
        """Receiving the old quantity and retrying without items cannot resolve an invalid replay."""
        order = self._replay_paid_kit()
        self.assertEqual(self._replay_quantity(1.5), order)
        alert = order.activity_ids.filtered(
            lambda activity: activity.omni_alert_key == "shopee_return_quantity_mismatch:RET-SPARSE")
        self.assertEqual(len(alert), 1)
        alert.action_feedback()
        order.invalidate_recordset()
        self._receive(order, {self.comp_b: 1, self.comp_c: 2})
        self.assertFalse(self._refunds(order))
        self.assertEqual(self._replay_quantity(), order)
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertFalse(self._refunds(order))
        self.assertEqual(self._replay_quantity(1), order)
        self.assertEqual(self._refunds(order).state, "posted")

    def test_confirmed_quantity_conflict_requires_accounting_review(self):
        """A valid but different quantity must also prevent automatic posting after receipt."""
        order = self._replay_paid_kit()
        self.assertEqual(self._replay_quantity(2), order)
        self._receive(order, {self.comp_b: 1, self.comp_c: 2})
        self.assertFalse(self._refunds(order))
        order.action_shopee_create_credit_note()
        self.assertEqual(self._refunds(order).state, "posted")
        self.assertFalse(order.omni_shopee_return_quantity_hold)

    def _upgrade_quantity_hold(self, order):
        """Apply the legacy migration and reload fields changed by SQL."""
        migrate = runpy.run_path(file_path(
            "omni_shopee_return/migrations/20.0.1.0.4/post-quantity-hold.py"))["migrate"]
        self.env.flush_all()
        migrate(self.env.cr, "20.0.1.0.3")
        order.invalidate_recordset()

    def test_upgrade_archived_review_blocks_backlog(self):
        """A completed reminder survives upgrade as evidence of a disputed kit quantity."""
        order = self._replay_paid_kit(auto_credit=False)
        self._replay_quantity(2)
        alert = order.activity_ids.filtered(
            lambda activity: activity.omni_alert_key == "shopee_return_quantity_mismatch:RET-SPARSE")
        alert.ensure_one()
        alert.action_feedback()
        self.assertTrue(alert.exists())
        self.assertFalse(alert.active)
        self._receive(order, {self.comp_b: 1, self.comp_c: 2})
        # The old version recorded the activity but had no hold column.
        self.env.flush_all()
        self.env.cr.execute("UPDATE sale_order SET omni_shopee_return_quantity_hold = NULL WHERE id = %s", [order.id])
        self._upgrade_quantity_hold(order)
        self.shopee_store.shopee_auto_credit_note = True
        self.assertFalse(self._refunds(order))
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertFalse(self._refunds(order))
        self.assertTrue(order.omni_shopee_return_quantity_hold)
        self._replay_quantity(1)
        self.assertFalse(order.omni_shopee_return_quantity_hold)
        self.assertEqual(self._refunds(order).state, "posted")
