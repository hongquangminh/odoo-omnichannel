# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Replace the generic auto-confirm error activity with a keyed kit hold activity."""
from odoo import models


class SaleOrder(models.Model):
    """Surface a kit hold as one keyed activity instead of the generic confirmation error."""

    _inherit = "sale.order"

    def _omni_auto_confirm_failed_activity(self, return_sn, error):
        self.ensure_one()
        reason = False
        for line in self.order_line:
            reason = line._omni_kit_return_hold_reason()
            if reason:
                break
        key = f"omni_kit_hold:{self.id}"
        activity = self.activity_ids.filtered(lambda act: act.omni_alert_key == key)[:1]
        if not reason:
            return super()._omni_auto_confirm_failed_activity(return_sn, error)
        if activity:
            activity.note = reason
        else:
            self.activity_schedule(
                'mail.mail_activity_data_todo',
                summary=self.env._('Shopee Return Kit Hold: %s', return_sn),
                note=reason,
                user_id=self.user_id.id or self.env.user.id,
                omni_alert_key=key,
            )
        return None

    def _omni_kit_missing(self):
        """(return line, component, missing quantity in the stored component UoM) of every kit line still short."""
        self.ensure_one()
        if not self._shopee_goods_expected():
            return []
        missing = []
        for line in self.order_line.filtered(
            lambda item: not item.display_type and item.omni_origin_line_id.omni_kit_recipe,
        ):
            components = line.omni_origin_line_id.omni_kit_recipe["components"]
            received = line._omni_kit_received()
            for product_id, required in line._omni_kit_required().items():
                short = required - received.get(product_id, 0.0)
                component_uom = self.env["uom.uom"].browse(components[str(product_id)]["uom_id"])
                if component_uom.compare(short, 0.0) > 0:
                    missing.append((line, self.env["product.product"].browse(product_id), short))
        return missing

    def _omni_kit_missing_text(self, missing):
        return ", ".join(f"{product.display_name}: {quantity:g}" for _line, product, quantity in missing)

    def _shopee_credit_note_blocker(self, manual=False):
        blocker = super()._shopee_credit_note_blocker(manual)
        missing = False if blocker else self._omni_kit_missing()
        if missing:
            return self.env._("Kit components not received yet: %s", self._omni_kit_missing_text(missing))
        return blocker

    def _omni_kit_missing_activity(self):
        """Keep one open activity naming the kit components still missing; complete it when all are back."""
        self.ensure_one()
        missing = self._omni_kit_missing()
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
        user = store.alert_user_ids[:1] or origin.user_id or store.user_id or self.env.user
        order.activity_schedule(
            'mail.mail_activity_data_todo',
            summary=self.env._('Shopee Return Missing Kit Components: %s', self.omni_shopee_return_sn),
            note=note,
            user_id=user.id,
            omni_alert_key=key,
        )

    def _shopee_credit_note_safely(self):
        for order in self:
            order._omni_kit_missing_activity()
        return super()._shopee_credit_note_safely()
