# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-function-docstring
# pylint: disable=consider-merging-classes-inherited
"""Overview kanban counter: fee invoices still in draft."""
from odoo import fields, models

DOMAIN = [('state', '=', 'draft')]


class OmniStore(models.Model):
    """Display only: a computed counter on the store card, counted with the caller's own access rights."""

    _inherit = 'omni.store'

    draft_fee_invoice_count = fields.Integer(
        string='Draft Fee Invoices', compute='_compute_draft_fee_invoice_count',
        groups='account.group_account_user,account.group_account_manager')

    def _compute_draft_fee_invoice_count(self):
        counts = self._omni_count_by_store('omni.shopee.fee.invoice', DOMAIN)
        for store in self:
            store.draft_fee_invoice_count = counts.get(store.id, 0)

    def action_omni_open_draft_fee_invoices(self):
        return self._omni_open_counter(
            'omni_shopee_invoice.action_shopee_fee_invoice', DOMAIN)
