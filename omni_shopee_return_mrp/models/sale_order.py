# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Replace the generic auto-confirm error activity with a keyed kit hold activity."""
import logging

from markupsafe import escape

from odoo import models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    """Surface a kit hold as one keyed activity instead of the generic confirmation error."""

    _inherit = "sale.order"

    def _action_cancel(self):
        """Close keyed activities on both manual and Shopee cancellation."""
        result = super()._action_cancel()
        for order in self.filtered(lambda item: item.state == "cancel"):
            feedback = order.env._("Automatically closed because the order was cancelled.")
            # sudo: cancelling user may not own the kit-hold mail.activity; close it automatically.
            order.sudo()._omni_kit_draft_activities().action_feedback(feedback=feedback)
            order._omni_kit_missing_activity()
        return result

    def _action_confirm(self):
        """Restore a previously closed receipt warning after reconfirmation."""
        result = super()._action_confirm()
        returns = self.filtered(lambda item: item.state == "sale" and item._shopee_is_return())
        if returns:
            # sudo: confirming user may lack read access to archived mail.activity rows assigned to others.
            closed_missing = self.env["mail.activity"].sudo().with_context(active_test=False).search([
                ("res_model", "=", self._name),
                ("res_id", "in", returns.ids),
                ("omni_alert_key", "in", [f"omni_kit_missing:{order.id}" for order in returns]),
                ("active", "=", False),
            ])
            for order in returns:
                # sudo: confirming user may not own the kit-hold mail.activity; close it on confirmation.
                order.sudo()._omni_kit_draft_activities().action_feedback()
            for order in returns.browse(set(closed_missing.mapped("res_id"))):
                order._omni_kit_missing_activity()
        return result

    def _omni_kit_draft_activities(self):
        self.ensure_one()
        keys = (f"omni_kit_hold:{self.id}", f"omni_kit_confirm:{self.id}")
        return self.activity_ids.filtered(lambda act: act.active and act.omni_alert_key in keys)

    def _omni_auto_confirm_failed_activity(self, return_sn, error):
        self.ensure_one()
        activities = self._omni_kit_draft_activities()
        reason = False
        goods_expected = self._shopee_goods_expected()
        if goods_expected:
            for line in self.order_line:
                reason = line._omni_kit_return_hold_reason()
                if reason:
                    break
        if reason:
            key = f"omni_kit_hold:{self.id}"
            summary = self.env._("Shopee Return Kit Hold: %s", return_sn)
        elif activities and not error and goods_expected and self.state in ("draft", "sent"):
            key = f"omni_kit_confirm:{self.id}"
            summary = self.env._("Kit recipe matches again; please confirm the return")
        else:
            activities.action_feedback()
            if error:
                return super()._omni_auto_confirm_failed_activity(return_sn, error)
            return None

        current = activities.filtered(lambda act: act.omni_alert_key == key)[:1]
        (activities - current).action_feedback()
        if current:
            if reason:
                current.note = reason
            return None
        self.activity_schedule(
            "mail.mail_activity_data_todo",
            summary=summary,
            note=reason or escape(return_sn),
            user_id=self.user_id.id or self.env.user.id,
            omni_alert_key=key,
        )
        return None

    def _omni_kit_missing(self):
        """List short components in the original snapshot units, per return line."""
        self.ensure_one()
        if not self._shopee_goods_expected():
            return []
        products = self.env["product.product"]
        missing = []
        for line in self.order_line.filtered(
            lambda item: not item.display_type
            and (item.omni_origin_line_id.omni_kit_recipe or {}).get("components")
            and not item.omni_origin_line_id.omni_kit_recipe_mixed,
        ):
            missing.extend(
                (line, products.browse(product_id), short)
                for product_id, short in line._omni_kit_shortages().items()
            )
        return missing

    def _omni_kit_missing_text(self, missing):
        return ", ".join(f"{product.display_name}: {quantity:g}" for _line, product, quantity in missing)

    def _omni_refresh_kit_delivery(self):
        """A restored BoM can clear shortages without invalidating stored delivery quantities."""
        if self.state != "sale" or not self._shopee_is_return() or not self._shopee_goods_expected():
            return
        stale = self.order_line.filtered(
            lambda line: line.qty_delivered_method == "stock_move"
            and (line.omni_origin_line_id.omni_kit_recipe or {}).get("components")
            and not line.omni_origin_line_id.omni_kit_recipe_mixed
            and line.qty_delivered != line.product_uom_qty
            and not line._omni_kit_shortages()
        )
        if stale:
            # Queue delivery and its dependents so Sales deducts earlier credits from qty_to_invoice.
            self.env.add_to_compute(stale._fields["qty_delivered"], stale)
            stale.modified(["qty_delivered"])

    def _shopee_credit_note_wait_blocker(self, manual=False):
        self._omni_refresh_kit_delivery()
        return super()._shopee_credit_note_wait_blocker(manual)

    def _create_invoices(self, final=False, grouped=False):
        # The base return module dispatches batches containing returns to this method one order at a time.
        if len(self) == 1 and self._shopee_is_return():
            blocker = self._omni_kit_credit_note_blocker()
            if blocker:
                raise UserError(blocker)
            self._omni_refresh_kit_delivery()
        return super()._create_invoices(final=final, grouped=grouped)

    def _shopee_credit_note_blocker(self, manual=False):
        return super()._shopee_credit_note_blocker(manual) or self._omni_kit_credit_note_blocker()

    def _omni_kit_credit_note_blocker(self):
        if not self._shopee_goods_expected():
            return False
        for line in self.order_line.filtered(lambda item: not item.display_type):
            reason = line._omni_kit_recipe_hold_reason()
            if reason:
                return reason
        missing = self._omni_kit_missing()
        if missing:
            return self.env._("Kit components not received yet: %s", self._omni_kit_missing_text(missing))
        return False

    def _omni_kit_missing_activity(self):
        """Keep one open activity naming the kit components still missing; complete it when all are back."""
        self.ensure_one()
        missing = self._omni_kit_missing() if self.state == "sale" else []
        # sudo: the confirming user may only be a warehouse user, who cannot read the store; the same
        # record writes the keyed activity and nothing else.
        order = self.sudo()
        key = f"omni_kit_missing:{self.id}"
        activity = order.activity_ids.filtered(lambda act: act.omni_alert_key == key)[:1]
        if not missing:
            feedback = (
                self.env._("Automatically closed because the order was cancelled.")
                if self.state == "cancel" else False
            )
            activity.action_feedback(feedback=feedback)
            activity.flush_recordset(["active"])
            return
        note = self.env._("Kit components not received yet: %s", self._omni_kit_missing_text(missing))
        if activity:
            activity.note = note
            return
        origin = order.omni_return_origin_id
        store = origin.omni_store_id
        # Chain: alert user, origin salesperson, store user, the confirming user; archived users never.
        user = (
            store.alert_user_ids.filtered("active")[:1]
            or origin.user_id.filtered("active")
            or store._omni_alert_user(key)
        )
        order.activity_schedule(
            'mail.mail_activity_data_todo',
            summary=self.env._('Shopee Return Missing Kit Components: %s', self.omni_shopee_return_sn),
            note=note,
            user_id=user.id,
            omni_alert_key=key,
        )

    def _shopee_credit_note_safely(self):
        for order in self:
            try:
                with order.env.cr.savepoint():
                    order._omni_kit_missing_activity()
            except Exception as ex:  # pylint: disable=broad-exception-caught
                order.env["omni.store"]._omni_reraise_if_transient(ex)
                _logger.warning("Shopee return %s: kit missing activity skipped [%s]", order.id, type(ex).__name__)
        return super()._shopee_credit_note_safely()
