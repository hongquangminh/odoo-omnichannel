# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-function-docstring
# pylint: disable=consider-merging-classes-inherited
"""Overview kanban counter: imports held at a dense window."""
from odoo import fields, models

DOMAIN = [('state', '=', 'held')]


class OmniStore(models.Model):
    """Display only: a computed counter on the store card, counted with the caller's own access rights."""

    _inherit = 'omni.store'

    shopee_held_count = fields.Integer(
        string='Held Imports', compute='_compute_shopee_held_count',
        groups='omni_core.group_omni_manager')

    def _compute_shopee_held_count(self):
        counts = self._omni_count_by_store('omni.shopee.import.hold', DOMAIN)
        for store in self:
            store.shopee_held_count = counts.get(store.id, 0)

    def action_omni_open_held_imports(self):
        return self._omni_open_counter(
            'omni_shopee.action_omni_shopee_order_import_hold', DOMAIN)
