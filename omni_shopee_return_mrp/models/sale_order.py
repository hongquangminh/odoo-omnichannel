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
