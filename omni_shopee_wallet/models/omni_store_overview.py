# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-function-docstring
# pylint: disable=consider-merging-classes-inherited
"""Overview kanban counter: wallet transactions that need review."""
from odoo import fields, models

DOMAIN = [('state', '=', 'to_review')]


class OmniStore(models.Model):
    """Display only: a computed counter on the store card, counted with the caller's own access rights."""

    _inherit = 'omni.store'

    wallet_review_count = fields.Integer(
        string='Wallet to Review', compute='_compute_wallet_review_count',
        groups='account.group_account_user,account.group_account_manager')

    def _compute_wallet_review_count(self):
        counts = self._omni_count_by_store('omni.shopee.wallet.transaction', DOMAIN)
        for store in self:
            store.wallet_review_count = counts.get(store.id, 0)

    def action_omni_open_wallet_review(self):
        return self._omni_open_counter(
            'omni_shopee_wallet.action_omni_shopee_wallet_transaction', DOMAIN)
