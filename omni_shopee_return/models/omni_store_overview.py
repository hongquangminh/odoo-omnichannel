# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-function-docstring
# pylint: disable=consider-merging-classes-inherited
"""Overview kanban counter: returns still waiting for their origin order."""
from odoo import fields, models

DOMAIN = [('processed_at', '=', False)]


class OmniStore(models.Model):
    """Display only: a computed counter on the store card, counted with the caller's own access rights."""

    _inherit = 'omni.store'

    return_awaiting_count = fields.Integer(
        string='Returns Awaiting', compute='_compute_return_awaiting_count',
        groups='account.group_account_user,omni_core.group_omni_manager')

    def _compute_return_awaiting_count(self):
        counts = self._omni_count_by_store('omni.shopee.order.skipped.return', DOMAIN)
        for store in self:
            store.return_awaiting_count = counts.get(store.id, 0)

    def action_omni_open_returns_awaiting(self):
        return self._omni_open_counter(
            'omni_shopee_return.action_shopee_order_skipped_return', DOMAIN)
