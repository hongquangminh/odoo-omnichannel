# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-function-docstring
# pylint: disable=consider-merging-classes-inherited
"""Overview kanban counter: escrows that need a person to review them."""
from odoo import fields, models

DOMAIN = [('state', '=', 'to_review')]


class OmniStore(models.Model):
    """Display only: a computed counter on the store card, counted with the caller's own access rights."""

    _inherit = 'omni.store'

    escrow_review_count = fields.Integer(
        string='Escrow to Review', compute='_compute_escrow_review_count',
        groups='account.group_account_user,account.group_account_manager')

    def _compute_escrow_review_count(self):
        counts = self._omni_count_by_store('omni.shopee.escrow', DOMAIN)
        for store in self:
            store.escrow_review_count = counts.get(store.id, 0)

    def action_omni_open_escrow_review(self):
        return self._omni_open_counter(
            'omni_shopee_payment.action_shopee_escrow', DOMAIN)
