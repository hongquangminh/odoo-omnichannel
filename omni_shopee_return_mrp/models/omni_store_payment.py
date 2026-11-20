# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Refresh a keyed kit hold on Shopee return replay."""
from odoo import models


class OmniStore(models.Model):
    """Keep the reason on an existing hold current when Shopee replays it."""

    _inherit = "omni.store"

    def _shopee_after_return_sync(self, return_so):
        if return_so.state in ("draft", "sent") and return_so._omni_kit_hold_activity():
            return_so._omni_auto_confirm_failed_activity(return_so.omni_shopee_return_sn, "")
        return super()._shopee_after_return_sync(return_so)
