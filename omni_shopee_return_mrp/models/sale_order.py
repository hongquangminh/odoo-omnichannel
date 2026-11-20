# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Replace the generic auto-confirm error activity with a keyed kit hold activity."""
import logging

from odoo import models

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    """Surface a kit hold as one keyed activity instead of the generic confirmation error."""

    _inherit = "sale.order"

    def _omni_kit_hold_activity(self):
        self.ensure_one()
        key = f"omni_kit_hold:{self.id}"
        return self.activity_ids.filtered(lambda act: act.omni_alert_key == key)[:1]

    def _omni_auto_confirm_failed_activity(self, return_sn, error):
        self.ensure_one()
        activity = self._omni_kit_hold_activity()
        reason = False
        if self._shopee_goods_expected():
            for line in self.order_line:
                reason = line._omni_kit_return_hold_reason()
                if reason:
                    break
        if activity and reason:
            activity.note = reason
            return None
        if activity:
            activity.action_feedback()
        if not reason:
            return super()._omni_auto_confirm_failed_activity(return_sn, error)
        self.activity_schedule(
            "mail.mail_activity_data_todo",
            summary=self.env._("Shopee Return Kit Hold: %s", return_sn),
            note=reason,
            user_id=self.user_id.id or self.env.user.id,
            omni_alert_key=f"omni_kit_hold:{self.id}",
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

    def _shopee_credit_note_blocker(self, manual=False):
        blocker = super()._shopee_credit_note_blocker(manual)
        if blocker or not self._shopee_goods_expected():
            return blocker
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
            activity.action_feedback()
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
