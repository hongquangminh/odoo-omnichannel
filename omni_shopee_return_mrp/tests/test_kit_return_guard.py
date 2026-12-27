# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods
"""Kit return guard: hold before procurement and the historical returnable basis."""
from contextlib import nullcontext
from unittest.mock import patch

from odoo import fields
from odoo.fields import Command
from odoo.exceptions import UserError, ValidationError
from odoo.tests.common import tagged

from .common import KitReturnCase


@tagged("post_install", "-at_install", "omni_i18n")
class TestKitReturnGuard(KitReturnCase):
    """A kit return is held before any receipt move when its stored recipe cannot be honoured."""

    def setUp(self):  # pylint: disable=invalid-name
        """Stock the components and turn on the real return auto-confirm path."""
        super().setUp()
        self.receive_stock(self.comp_b, 24, 50000)
        self.receive_stock(self.comp_c, 48, 20000)
        self.shopee_store.write({
            "shopee_auto_confirm_returns": True,
            "shopee_return_dest_location_id": self.warehouse.lot_stock_id.id,
        })

    # --- helpers ---------------------------------------------------------------------------

    def _draft_return(self, origin, sn, qty=1):
        """Draft Shopee return order for the kit line, with the return reference set."""
        order = self.make_kit_return(origin, qty, confirm=False)
        order.omni_shopee_return_sn = sn
        return order

    def _hold_activities(self, order):
        return order.activity_ids.filtered(
            lambda activity: activity.omni_alert_key == f"omni_kit_hold:{order.id}",
        )

    def _confirm_in_savepoint(self, order):
        """Confirm like the auto-import path: a business error rolls the request back."""
        with self.assertRaises(UserError) as caught:
            with self.env.cr.savepoint():
                order.action_confirm()
        self.env.invalidate_all()
        return str(caught.exception)

    def _assert_no_credit_note(self, order):
        self.assertFalse(order.invoice_ids.filtered(lambda move: move.move_type == "out_refund"))

    def _assert_manual_hold(self, order, expected):
        """A manual confirm errors before creating moves and leaves no credit note."""
        message = self._confirm_in_savepoint(order)
        self.assertIn(expected, message)
        self.assertEqual(order.state, "draft")
        self.assertFalse(order.picking_ids)
        self.assertFalse(order.order_line.move_ids)
        self._assert_no_credit_note(order)

    def _assert_auto_hold(self, order, expected):
        """The auto-import path keeps the draft with one keyed hold activity."""
        self.assertEqual(order.state, "draft")
        self.assertFalse(order.picking_ids)
        self.assertFalse(order.order_line.move_ids)
        activities = self._hold_activities(order)
        self.assertEqual(len(activities), 1)
        self.assertIn(expected, activities.note)
        self.assertFalse(order.activity_ids.filtered(
            lambda activity: activity.summary and "Confirmation Error" in activity.summary,
        ))
        self._assert_no_credit_note(order)

    def _assert_return_moves(self, order, expected):
        moves = order.picking_ids.move_ids
        self.assertEqual(len(moves), len(expected))
        for product, quantity in expected.items():
            self.assertEqual(moves.filtered_domain([("product_id", "=", product.id)]).product_uom_qty, quantity)

    def _import_return(self, origin, sn, qty=1, expect_hold_log=True, status="ACCEPTED"):
        """Run the real store return import with the Shopee detail endpoint faked."""
        product = origin.order_line.filtered(lambda line: not line.display_type)[:1].product_id
        code = f"kit{product.id}-0"
        product._omni_create_mapping(self.shopee_store, code)
        origin._omni_create_mapping(self.shopee_store, f"ORDER-{sn}")
        detail = {
            "order_sn": f"ORDER-{sn}", "status": status, "return_solution": "RETURN_AND_REFUND",
            "item": [{"item_id": f"kit{product.id}", "model_id": 0, "amount": qty}],
        }
        logs = self.assertLogs("odoo.addons.omni_shopee_return.models.omni_store_return", "WARNING")
        with patch(
            "odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail",
            return_value=detail,
        ), (logs if expect_hold_log else nullcontext()):
            return self.shopee_store._shopee_process_return(sn)

    # --- tests -----------------------------------------------------------------------------

    def test_bom_changed_after_sale_holds_draft(self):
        """Auto import keeps the return in draft with one hold activity that an update refreshes."""
        for policy in ("order", "delivery"):
            with self.subTest(policy=policy):
                combo = self._make_combo("Bom Changed", self.comp_b, self.comp_c)
                self._set_invoice_policy(combo, policy)
                origin, _invoice = self.make_kit_origin(product=combo)
                self._set_bom_qty(combo, self.comp_c, 3)
                return_so = self._import_return(origin, f"RET-BOMCHANGED-{policy}")
                self._assert_auto_hold(return_so, "current kit recipe differs")

                activity = self._hold_activities(return_so)
                self.assertFalse(return_so.activity_ids.filtered_domain(
                    [("omni_alert_key", "=", f"omni_kit_missing:{return_so.id}")],
                ))
                origin.order_line.sudo().omni_kit_recipe_mixed = True
                replayed = self._import_return(origin, f"RET-BOMCHANGED-{policy}", expect_hold_log=False)
                self.assertEqual(replayed, return_so)
                self.assertEqual(self._hold_activities(replayed), activity)
                self.assertIn("mixed over several deliveries", activity.note)

    def test_confirm_error_survives_when_hold_reason_is_gone(self):
        """Closing a stale kit hold must not hide the confirm error that triggered the call."""
        combo = self._make_combo("Hold Gone", self.comp_b, self.comp_c)
        origin, _invoice = self.make_kit_origin(product=combo)
        self._set_bom_qty(combo, self.comp_c, 3)
        return_so = self._import_return(origin, "RET-HOLDGONE")
        self._assert_auto_hold(return_so, "current kit recipe differs")

        def generic():
            return return_so.activity_ids.filtered(
                lambda activity: activity.summary and "Confirmation Error" in activity.summary,
            )

        return_so._omni_auto_confirm_failed_activity("RET-HOLDGONE", "Not enough stock")
        self.assertEqual(len(self._hold_activities(return_so)), 1, "a standing hold reason keeps its hold")
        self.assertFalse(generic(), "and adds no second error activity")

        self._set_bom_qty(combo, self.comp_c, 2)
        return_so._omni_auto_confirm_failed_activity("RET-HOLDGONE", "Not enough stock")

        self.assertFalse(self._hold_activities(return_so), "the hold reason is gone, so the hold is closed")
        self.assertEqual(len(generic()), 1, "the real confirm failure is reported")
        self.assertIn("Not enough stock", generic().note)

    def _restore_held_return(self):
        combo = self._make_combo("Hold Restored", self.comp_b, self.comp_c)
        origin, _invoice = self.make_kit_origin(product=combo)
        self._set_bom_qty(combo, self.comp_c, 3)
        return_so = self._import_return(origin, "RET-RESTORED")
        self._assert_auto_hold(return_so, "current kit recipe differs")

        self._set_bom_qty(combo, self.comp_c, 2)
        self._import_return(origin, "RET-RESTORED", expect_hold_log=False)
        self.assertEqual(len(return_so.activity_ids), 1)
        reminder = return_so.activity_ids
        self.assertEqual(reminder.omni_alert_key, f"omni_kit_confirm:{return_so.id}")
        self.assertEqual(reminder.summary, "Kit recipe matches again; please confirm the return")
        self.assertIn("RET-RESTORED", reminder.note)
        return origin, return_so, reminder

    def test_replay_after_bom_restored_closes_hold_without_blank_activity(self):
        """Three replays keep one reminder until manual confirmation creates the receipt."""
        origin, order, reminder = self._restore_held_return()
        for _ in range(2):
            self._import_return(origin, "RET-RESTORED", expect_hold_log=False)
            self.assertEqual(order.activity_ids, reminder)
        self.assertEqual(order.state, "draft")
        self.assertFalse(order.picking_ids)
        self._assert_no_credit_note(order)
        order.action_confirm()
        self.assertFalse(reminder.active)
        self.assertEqual(order.state, "sale")
        self.assertEqual(order.picking_ids.picking_type_code, "incoming")
        self._assert_return_moves(order, {self.comp_b: 1.0, self.comp_c: 2.0})

    def test_cancel_restored_return(self):
        """Cancellation closes the reminder without creating a receipt."""
        _origin, order, reminder = self._restore_held_return()
        order.action_cancel()
        self.assertEqual(order.state, "cancel")
        self.assertFalse(reminder.active)
        self.assertFalse(order.picking_ids)

    def test_replay_after_second_bom_change(self):
        """Another mismatch replaces the reminder with the current hold reason."""
        origin, order, reminder = self._restore_held_return()
        self._set_bom_qty(origin.order_line.product_id, self.comp_c, 3)
        self._import_return(origin, "RET-RESTORED", expect_hold_log=False)
        self.assertFalse(reminder.active)
        self._assert_auto_hold(order, "current kit recipe differs")

    def test_sent_kit_reminder_in_vietnamese(self):
        """A sent quotation also needs manual confirmation after the hold clears."""
        self.env["res.lang"]._activate_lang("vi_VN")
        self.env["ir.module.module"]._load_module_terms(["omni_shopee_return_mrp"], ["vi_VN"], overwrite=True)
        origin, _invoice = self.make_kit_origin()
        self._set_bom_qty(self.combo_a, self.comp_c, 3)
        order = self._import_return(origin, "RET-SENT")
        order.state = "sent"
        self._set_bom_qty(self.combo_a, self.comp_c, 2)
        self.shopee_store._shopee_after_return_sync(order.with_context(lang="vi_VN"))
        self.assertEqual(order.state, "sent")
        self.assertEqual(order.activity_ids.summary, "Công thức combo đã khớp lại; vui lòng xác nhận đơn trả")

    def test_uneven_delivery_return_cap(self):
        """The cap is the floored delivered kit count, also after the current BoM changes."""
        for policy in ("order", "delivery"):
            with self.subTest(policy=policy):
                self._set_invoice_policy(self.combo_a, policy)
                origin, _invoice = self.make_kit_origin(qty=2, deliver=False, invoice=False)
                self._deliver(origin, {self.comp_b: 2.0, self.comp_c: 2.0})
                invoice = origin._create_invoices()
                invoice.write({"journal_id": self.sale_journal.id, "invoice_date": fields.Date.today()})
                invoice.action_post()
                line = origin.order_line
                self.assertEqual(line._omni_kit_delivered_count(), 1.0)
                self.assertEqual(line.omni_qty_returnable, 1.0)
                with self.assertRaisesRegex(
                    ValidationError, r"Delivered: 1\.0; already returned: 0(?:\.0)?; returnable: 1\.0\.",
                ):
                    self.make_kit_return(origin, 2, confirm=False)
                return_so = self._draft_return(origin, f"RET-UNEVEN-{policy}", qty=1)
                return_so.action_confirm()
                self.assertEqual(return_so.state, "sale")
                self._assert_return_moves(return_so, {self.comp_b: 1.0, self.comp_c: 2.0})
                self._assert_no_credit_note(return_so)

                # The credit note waits for the 1 B + 2 C the delivered kit is made of.
                return_so.omni_shopee_return_solution = "RETURN_AND_REFUND"
                return_so._shopee_set_return_status("REFUND_PAID", abs(return_so.amount_total))
                self.assertTrue(return_so._shopee_credit_note_blocker())
                return_so._shopee_credit_note_safely()
                self._assert_no_credit_note(return_so)
                self.receive(return_so, {self.comp_b: 1, self.comp_c: 2})
                self.assertEqual(len(return_so.invoice_ids.filtered(lambda move: move.move_type == "out_refund")), 1)

        # The current BoM now yields two kits while the delivery only made one: the historical
        # basis still caps the draft, so a two-kit return must be refused before confirmation.
        combo = self._make_combo("Uneven Cap", self.comp_b, self.comp_c)
        origin, _invoice = self.make_kit_origin(product=combo, qty=2, deliver=False, invoice=False)
        self._deliver(origin, {self.comp_b: 2.0, self.comp_c: 2.0})
        self._set_bom_qty(combo, self.comp_c, 1)
        line = origin.order_line
        self.assertEqual(line._omni_kit_delivered_count(), 1.0)
        self.assertEqual(line.qty_delivered, 2.0)
        self.assertEqual(line.omni_qty_returnable, 1.0)
        with self.assertRaisesRegex(
            ValidationError, r"Delivered: 1\.0; already returned: 0(?:\.0)?; returnable: 1\.0\.",
        ):
            self.make_kit_return(origin, 2, confirm=False)

    def test_returnable_follows_later_delivery(self):
        """The cached returnable count refreshes when a later delivery raises the historical basis."""
        combo = self._make_combo("Late Delivery", self.comp_b, self.comp_c)
        origin, _invoice = self.make_kit_origin(product=combo, qty=2, deliver=False, invoice=False)
        picking = origin.picking_ids
        for move in picking.move_ids:
            move.write({"quantity": 2.0, "picked": True})
        picking.with_context(cancel_backorder=False)._action_done()
        # Current BoM needs one C per kit, so qty_delivered stays 2 while the stored recipe says 1 kit.
        self._set_bom_qty(combo, self.comp_c, 1)
        line = origin.order_line
        self.assertEqual(line.omni_qty_returnable, 1.0)
        backorder = origin.picking_ids.filtered(lambda item: item.state not in ("done", "cancel"))
        for move in backorder.move_ids:
            move.write({"quantity": move.product_uom_qty, "picked": True})
        backorder._action_done()
        self.assertEqual(line._omni_kit_delivered_count(), 2.0)
        self.assertEqual(line.omni_qty_returnable, 2.0)

    def test_bom_archived_or_deleted_holds(self):
        """Archived, deleted, missing and mixed recipes hold; a restored recipe confirms again."""
        for policy in ("order", "delivery"):
            with self.subTest(policy=policy):
                self._set_invoice_policy(self.combo_a, policy)

                combo = self._make_combo("Held Archived", self.comp_b, self.comp_c)
                origin, _invoice = self.make_kit_origin(product=combo)
                bom = combo.bom_ids
                bom.active = False
                held = self._import_return(origin, f"RET-ARCH-{policy}")
                self._assert_auto_hold(held, "current kit recipe differs")
                self._assert_manual_hold(held, "current kit recipe differs")
                bom.active = True
                held.action_confirm()
                self.assertEqual(held.state, "sale")
                self._assert_return_moves(held, {self.comp_b: 1.0, self.comp_c: 2.0})

                combo = self._make_combo("Held Deleted", self.comp_b, self.comp_c)
                origin, _invoice = self.make_kit_origin(product=combo)
                combo.bom_ids.unlink()
                held = self._import_return(origin, f"RET-DEL-{policy}")
                self._assert_auto_hold(held, "current kit recipe differs")
                self._assert_manual_hold(held, "current kit recipe differs")

                combo = self._make_combo("Held No Recipe", self.comp_b, self.comp_c)
                origin, _invoice = self.make_kit_origin(product=combo)
                origin.order_line.sudo().omni_kit_recipe = False
                held = self._import_return(origin, f"RET-NORECIPE-{policy}")
                self._assert_auto_hold(held, "delivered before kit recipe snapshots")
                self._assert_manual_hold(held, "delivered before kit recipe snapshots")

                combo = self._make_combo("Held Mixed", self.comp_b, self.comp_c)
                origin, _invoice = self.make_kit_origin(product=combo)
                origin.order_line.sudo().omni_kit_recipe_mixed = True
                bom = combo.bom_ids
                bom.active = False
                bom.active = True
                held = self._import_return(origin, f"RET-MIXED-{policy}")
                self._assert_auto_hold(held, "mixed over several deliveries")
                self._assert_manual_hold(held, "mixed over several deliveries")

    def test_incompatible_batch_held_before_procurement(self):
        """GitHub #248: unchanged batch BoM allows partial return; a real BoM edit holds before procurement."""
        self.env["decimal.precision"].search([("name", "=", "Product Unit")]).digits = 2
        combo = self._make_combo("Batch Hold", self.comp_b, self.comp_c)
        combo.bom_ids.product_qty = 3.0
        origin, _invoice = self.make_kit_origin(product=combo, qty=3, deliver=False, invoice=False)
        line = origin.order_line
        stored_b = line.omni_kit_recipe["components"][str(self.comp_b.id)]["qty"]
        self.assertAlmostEqual(stored_b, 1.0 / 3.0, places=6)
        self._deliver(origin, {self.comp_b: 1.0, self.comp_c: 2.0})
        self.assertEqual(line._omni_kit_delivered_count(), 3.0)
        self.assertTrue(line._omni_kit_bom_matches_snapshot())

        unchanged_return = self._draft_return(origin, "RET-BATCH-OK")
        unchanged_return.action_confirm()
        self.assertEqual(unchanged_return.state, "sale")

        self._set_bom_qty(combo, self.comp_b, 1.04)
        self.assertFalse(line._omni_kit_bom_matches_snapshot())
        held = self._draft_return(origin, "RET-BATCH")
        self._assert_manual_hold(held, "current kit recipe differs")

    def test_unit_vs_box_blocks(self):
        """A historical unit count must be converted to the line's box UoM before capping a return."""
        unit = self.env.ref("uom.product_uom_unit")
        pair = self.env["uom.uom"].create({
            "name": "Kit Pair", "relative_factor": 2.0, "relative_uom_id": unit.id,
        })
        origin, _invoice = self.make_kit_origin(deliver=False, invoice=False)
        line = origin.order_line
        line.write({"product_uom_id": pair.id, "product_uom_qty": 0.5})
        self.validate_picking(origin.picking_ids)
        self.assertEqual(line._omni_kit_delivered_count(), 1.0)
        self.assertAlmostEqual(line.omni_qty_returnable, 0.5, places=6)
        with self.assertRaisesRegex(
            ValidationError,
            r"Delivered: 0\.5; already returned: 0(?:\.0)?; returnable: 0\.5\.",
        ):
            self.make_kit_return(origin, 1, confirm=False)

    def test_manual_confirm_and_qty_increase_blocked(self):
        """A manual confirm and a quantity increase after confirmation both raise the guard."""
        origin, _invoice = self.make_kit_origin(qty=3)
        approved = self._draft_return(origin, "RET-APPROVED", qty=1)
        approved.action_confirm()
        moves_before = len(approved.picking_ids.move_ids)
        self.assertEqual(approved.state, "sale")
        self._set_bom_qty(self.combo_a, self.comp_c, 3)

        # Increasing the return quantity re-runs the stock-rule hook, so the guard blocks the
        # replacement procurement (Odoo's own quantity guard raises first on the write path).
        with self.assertRaises(UserError) as caught:
            with self.env.cr.savepoint():
                approved.order_line._action_launch_stock_rule(previous_product_uom_qty=False)
        self.assertIn("current kit recipe differs", str(caught.exception))
        self.assertEqual(len(approved.picking_ids.move_ids), moves_before)

        late = self._draft_return(origin, "RET-LATE", qty=1)
        self._assert_manual_hold(late, "current kit recipe differs")

    def test_assigned_native_return_holds_until_cancelled(self):
        """A reserved warehouse receipt holds the Shopee return until cancellation."""
        origin, _invoice = self.make_kit_origin()
        native = origin.picking_ids._create_return()
        for move in native.move_ids:
            move.product_uom_qty = move.origin_returned_move_id.quantity
        native.action_confirm()
        native.action_assign()
        self.assertEqual(set(native.move_ids.mapped("state")), {"assigned"})

        order = self._draft_return(origin, "RET-NATIVE-OPEN")
        self._assert_manual_hold(order, "outside Omnichannel")
        native.action_cancel()
        order.action_confirm()
        self._assert_return_moves(order, {self.comp_b: 1, self.comp_c: 2})

    def test_native_return_holds_shopee_return(self):
        """A warehouse return already received holds the Shopee return for reconciliation."""
        for policy in ("order", "delivery"):
            with self.subTest(policy=policy):
                self._set_invoice_policy(self.combo_a, policy)
                origin, _invoice = self.make_kit_origin()
                native = origin.picking_ids._create_return()
                for move in native.move_ids:
                    move.write({"product_uom_qty": move.origin_returned_move_id.quantity})
                native.action_confirm()
                for move in native.move_ids:
                    move.write({"quantity": move.product_uom_qty, "picked": True})
                native.with_context(cancel_backorder=True)._action_done()
                self.assertEqual(native.state, "done")
                self.assertEqual(set(native.move_ids.mapped("sale_line_id")), {origin.order_line})

                held = self._import_return(origin, f"RET-NATIVE-{policy}")
                self._assert_auto_hold(held, "outside Omnichannel")
                self._assert_manual_hold(held, "outside Omnichannel")
                self.assertEqual(native.state, "done")
                self.assertEqual(held.picking_ids, origin.picking_ids.browse())

    def test_plain_sale_later_defined_as_kit_has_distinct_hold(self):
        """An ordinary historic shipment must not yield component moves or a kit-snapshot hold."""
        plain = self._make_component("Later Kit", 30000)
        self.receive_stock(plain, 1, 30000)
        origin, _invoice = self.make_kit_origin(product=plain)
        self.assertFalse(origin.order_line.move_ids.bom_line_id)
        self.env["mrp.bom"].create({
            "product_tmpl_id": plain.product_tmpl_id.id, "product_id": plain.id,
            "type": "phantom", "company_id": self.company.id,
            "bom_line_ids": [Command.create({"product_id": self.comp_b.id, "product_qty": 1})],
        })
        order = self._import_return(origin, "RET-LATEKIT")
        plain_reason = "The original order shipped a regular product"
        self._assert_manual_hold(order, plain_reason)
        self._assert_auto_hold(order, plain_reason)
        self.assertIn("defined as a kit after delivery", self._hold_activities(order).note)

        kit_origin, _invoice = self.make_kit_origin()
        self.assertTrue(kit_origin.order_line.move_ids.bom_line_id)
        kit_origin.order_line.sudo().omni_kit_recipe = False
        legacy = self._import_return(kit_origin, "RET-LEGACY-DISTINCT")
        self._assert_auto_hold(legacy, "delivered before kit recipe snapshots")
        self.assertNotEqual(self._confirm_in_savepoint(order), self._confirm_in_savepoint(legacy))

    def test_legacy_kit_hold_in_vietnamese(self):
        """Warehouse users get the snapshot reason in the error and in the activity note."""
        self.env["res.lang"]._activate_lang("vi_VN")
        self.env["ir.module.module"]._load_module_terms(["omni_shopee_return_mrp"], ["vi_VN"], overwrite=True)
        origin, _invoice = self.make_kit_origin()
        origin.order_line.sudo().omni_kit_recipe = False
        order = self._draft_return(origin, "RET-LEGACY-VI").with_context(lang="vi_VN")
        reason = "Đơn kit giao trước khi có snapshot công thức"
        self._assert_manual_hold(order, reason)
        order._omni_auto_confirm_failed_activity(order.omni_shopee_return_sn, reason)
        self._assert_auto_hold(order, reason)

    def test_cancel_sale_closes_hold_with_feedback(self):
        """The normal sale action also archives an already scheduled kit hold."""
        order, _invoice = self.make_kit_origin(deliver=False, invoice=False)
        activity = order.activity_schedule("mail.mail_activity_data_todo", omni_alert_key=f"omni_kit_hold:{order.id}")
        self.env["res.lang"]._activate_lang("vi_VN")
        self.env["ir.module.module"]._load_module_terms(["omni_shopee_return_mrp"], ["vi_VN"], overwrite=True)
        order.with_context(lang="vi_VN").action_cancel()
        self.assertFalse(activity.active)
        self.assertEqual(activity.feedback, "Tự đóng do đơn bị huỷ")
        self.assertTrue(order.message_ids.filtered(lambda msg: activity.feedback in msg.body))

    def test_shopee_cancel_closes_hold(self):
        """A remote cancellation reaches the low-level sale cancellation action."""
        origin, _invoice = self.make_kit_origin()
        self._set_bom_qty(self.combo_a, self.comp_c, 3)
        order = self._import_return(origin, "RET-CANCEL-HOLD")
        activity = self._hold_activities(order)
        self.assertEqual(len(activity), 1)
        self._import_return(origin, "RET-CANCEL-HOLD", expect_hold_log=False, status="CANCELLED")
        self.assertEqual(order.state, "cancel")
        self.assertFalse(activity.active)
        self.assertIn("Automatically closed", activity.feedback)
