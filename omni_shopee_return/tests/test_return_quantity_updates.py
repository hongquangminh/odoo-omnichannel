# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Regression tests for changed item quantities on Shopee return sync."""
import runpy

from odoo import fields
from odoo.tests import tagged
from odoo.tools import file_path

from .common import ShopeeReturnCase


@tagged("post_install", "-at_install")
class TestReturnQuantityUpdates(ShopeeReturnCase):
    """Reprocess an existing return after Shopee increases its item quantity."""

    def _sync(self, quantity, item_key="item"):
        detail = {
            "return_sn": "QTY-UPDATE-RETURN",
            "order_sn": "QTY-UPDATE-ORIGIN",
            "status": "ACCEPTED",
            "return_solution": "RETURN_AND_REFUND",
            item_key: [{"item_id": 97, "model_id": 0, "amount": quantity}],
        }
        return self.shopee_store._shopee_process_return(  # pylint: disable=protected-access
            "QTY-UPDATE-RETURN", detail=detail,
        )

    def _prepare_origin(self):
        self.receive(2, 10)
        origin, _invoice = self.make_origin([(20, 2)], invoice=False)
        self._create_order_mapping(origin, "QTY-UPDATE-ORIGIN")
        self._create_product_mapping(self.product, "97-0")
        return origin

    def _create_draft_return(self):
        origin = self._prepare_origin()
        return_order = self._sync(1)
        self.assertEqual(return_order.state, "draft")
        self.assertEqual(return_order.order_line.omni_origin_line_id, origin.order_line)
        self.assertEqual(return_order.order_line.product_uom_qty, -1)
        return return_order

    def test_draft_return_quantity_is_updated_on_resync(self):
        """An updated payload increases the existing draft line to two returned units."""
        return_order = self._create_draft_return()
        line = return_order.order_line

        self.assertEqual(self._sync(2), return_order)
        self.assertEqual(return_order.order_line, line)
        self.assertEqual(line.product_uom_qty, -2)

    def test_confirmed_return_quantity_discrepancy_creates_one_activity(self):
        """A confirmed line keeps its quantity and receives one alert across identical syncs."""
        return_order = self._create_draft_return()
        return_order.action_confirm()
        self.assertEqual(return_order.state, "sale")
        line = return_order.order_line
        baseline_activities = return_order.activity_ids

        self.assertEqual(self._sync(1), return_order)
        self.assertEqual(return_order.activity_ids, baseline_activities)

        self.assertEqual(self._sync(2), return_order)
        self.assertEqual(return_order.order_line, line)
        self.assertEqual(line.product_uom_qty, -1)
        discrepancy = return_order.activity_ids - baseline_activities
        self.assertEqual(len(discrepancy), 1)
        activity_text = f"{discrepancy.summary or ''} {discrepancy.note or ''}".lower()
        self.assertRegex(activity_text, r"\bquantit(?:y|ies)\b")

        self.assertEqual(self._sync(2), return_order)
        self.assertEqual(return_order.order_line, line)
        self.assertEqual(line.product_uom_qty, -1)
        self.assertEqual(return_order.activity_ids - baseline_activities, discrepancy)

    def test_multi_line_product_draft_return_quantity_reduction_and_increase(self):
        """Reducing qty from 2 to 1 on a 2-line product removes the extra draft line before confirmation."""
        self.receive(2, 10)
        origin, _invoice = self.make_origin([(20, 1), (20, 1)], invoice=False)
        self._create_order_mapping(origin, "QTY-UPDATE-ORIGIN")
        self._create_product_mapping(self.product, "97-0")

        return_order = self._sync(2)
        self.assertEqual(return_order.state, "draft")
        self.assertEqual(len(return_order.order_line), 2)
        self.assertEqual(sum(return_order.order_line.mapped("product_uom_qty")), -2)

        # Shopee reduces returned quantity from 2 to 1: extra line is dropped so receipt is 1, not 2.
        self.assertEqual(self._sync(1), return_order)
        self.assertEqual(len(return_order.order_line), 1)
        self.assertEqual(return_order.order_line.product_uom_qty, -1)

        # Increasing back to 2 reallocates across both origin lines.
        self.assertEqual(self._sync(2), return_order)
        self.assertEqual(len(return_order.order_line), 2)
        self.assertEqual(sum(return_order.order_line.mapped("product_uom_qty")), -2)

        # Reduce again to 1, confirm, and verify incoming picking requests 1 unit.
        self.assertEqual(self._sync(1), return_order)
        return_order.action_confirm()
        self.assertEqual(sum(return_order.picking_ids.move_ids.mapped("product_uom_qty")), 1)

    def test_draft_return_unresolvable_quantity_change_creates_activity(self):
        """If a draft return cannot be safely updated in place, schedule a deduplicated review activity."""
        return_order = self._create_draft_return()
        baseline_activities = return_order.activity_ids

        self.assertEqual(self._sync("invalid"), return_order)
        self.assertEqual(return_order.order_line.product_uom_qty, -1)
        discrepancy = return_order.activity_ids - baseline_activities
        self.assertEqual(len(discrepancy), 1)

        self.assertEqual(self._sync("invalid"), return_order)
        self.assertEqual(return_order.activity_ids - baseline_activities, discrepancy)

        self.assertTrue(return_order.omni_shopee_return_quantity_hold)
        self.assertEqual(self._sync(2), return_order)
        self.assertFalse(return_order.omni_shopee_return_quantity_hold)
        self.assertEqual(return_order.activity_ids, baseline_activities)

    def test_audit_plural_items_follow_same_quantity_contract(self):
        """The items alias accepted for creation must also update a draft."""
        self._prepare_origin()
        order = self._sync(2, "items")
        self.assertEqual(order.state, "draft")
        self.assertEqual(order.order_line.product_uom_qty, -2)
        self.assertEqual(self._sync(1, "items"), order)
        self.assertEqual(order.order_line.product_uom_qty, -1)
        order.action_confirm()
        self.assertEqual(sum(order.picking_ids.move_ids.mapped("product_uom_qty")), 1)

    def test_audit_malformed_initial_quantity_does_not_auto_confirm(self):
        """Invalid quantities leave a single review activity on the original order."""
        origin = self._prepare_origin()
        self.shopee_store.shopee_auto_confirm_returns = True
        before = origin.activity_ids
        for amount in (1.5, True, "invalid", None, 0, -1):
            with self.subTest(amount=amount):
                self.assertFalse(self._sync(amount))
                self.assertEqual(len(origin.activity_ids - before), 1)

    def _upgrade(self, order):
        """Run the quantity hold migration twice and reload the return."""
        migrate = runpy.run_path(file_path(
            "omni_shopee_return/migrations/20.0.1.0.4/post-quantity-hold.py"))["migrate"]
        self.env.flush_all()
        migrate(self.env.cr, "20.0.1.0.3")
        migrate(self.env.cr, "20.0.1.0.3")
        order.invalidate_recordset()

    def _schedule_quantity_alert(self, order):
        return order.activity_schedule(
            "mail.mail_activity_data_todo",
            omni_alert_key=f"shopee_return_quantity_mismatch:{order.omni_shopee_return_sn}",
        )

    def test_upgrade_holds_open_quantity_alerts(self):
        """Restore the review requirement when upgrading an existing unresolved return."""
        order = self._create_draft_return()
        self._schedule_quantity_alert(order)
        self._upgrade(order)
        self.assertTrue(order.omni_shopee_return_quantity_hold)
        self.assertFalse(order.omni_return_origin_id.omni_shopee_return_quantity_hold)

    def test_upgrade_holds_dismissed_quantity_alerts(self):
        """Dismissing the reminder did not reconcile the quantities."""
        order = self._create_draft_return()
        order.action_confirm()
        alert = self._schedule_quantity_alert(order)
        alert.action_feedback()
        self.assertFalse(alert.active)
        self._upgrade(order)
        self.assertTrue(order.omni_shopee_return_quantity_hold)

    def test_upgrade_skips_posted_credits_and_unalerted_returns(self):
        """Only a posted credit note settles a dismissed review; a draft one does not."""
        self.receive(2, 10)
        origin, _invoice = self.make_origin([(20, 2)])
        self._create_order_mapping(origin, "QTY-UPDATE-ORIGIN")
        self._create_product_mapping(self.product, "97-0")
        order = self._sync(1)
        order.action_confirm()
        self.validate_picking(order.picking_ids)
        self._upgrade(order)
        self.assertFalse(order.omni_shopee_return_quantity_hold)

        self._schedule_quantity_alert(order).action_feedback()
        refund = order._create_invoices(final=True)  # pylint: disable=protected-access
        refund.write({"journal_id": self.sale_journal.id, "invoice_date": fields.Date.today()})
        self.assertEqual((refund.move_type, refund.state), ("out_refund", "draft"))
        self._upgrade(order)
        self.assertTrue(order.omni_shopee_return_quantity_hold)

        order.sudo().omni_shopee_return_quantity_hold = False
        refund.action_post()
        self._upgrade(order)
        self.assertFalse(order.omni_shopee_return_quantity_hold)

    def _cancel_detail(self, items):
        return {
            "return_sn": "QTY-UPDATE-RETURN", "order_sn": "QTY-UPDATE-ORIGIN", "status": "CANCELLED",
            "return_solution": "RETURN_AND_REFUND", "item": items,
        }

    def test_cancelled_payload_with_empty_items_raises_no_quantity_hold(self):
        """A cancellation that carries no items is not a quantity change."""
        order = self._create_draft_return()
        order.action_confirm()
        self.shopee_store._shopee_process_return(  # pylint: disable=protected-access
            "QTY-UPDATE-RETURN", detail=self._cancel_detail([]))
        self.assertEqual(order.state, "cancel")
        self.assertFalse(order.omni_shopee_return_quantity_hold)
        self.assertFalse(order.with_context(active_test=False).activity_ids.filtered("omni_alert_key"))

    def test_cancellation_clears_an_existing_quantity_hold(self):
        """A return that is cancelled after a quantity mismatch leaves no open reminder."""
        order = self._create_draft_return()
        order.action_confirm()
        self._sync(2)
        self.assertTrue(order.omni_shopee_return_quantity_hold)
        self.assertEqual(len(order.activity_ids.filtered("omni_alert_key")), 1)
        self.shopee_store._shopee_process_return(  # pylint: disable=protected-access
            "QTY-UPDATE-RETURN", detail=self._cancel_detail([{"item_id": 97, "model_id": 0, "amount": 2}]))
        self.assertEqual(order.state, "cancel")
        self.assertFalse(order.omni_shopee_return_quantity_hold)
        self.assertFalse(order.activity_ids.filtered("omni_alert_key"))
