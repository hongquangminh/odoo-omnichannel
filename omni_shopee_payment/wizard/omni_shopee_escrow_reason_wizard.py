# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Reason wizard ported from XEDAP P/ at 7c945c2."""
from odoo import fields, models


class ShopeeEscrowReasonWizard(models.TransientModel):
    """Require an auditable reason and delegate to the permission-checked action."""
    _name = 'omni.shopee.escrow.reason.wizard'
    _description = 'Shopee Escrow Reason'

    escrow_id = fields.Many2one('omni.shopee.escrow', required=True)
    action = fields.Selection([('cancel', 'Cancel Settlement'), ('manual', 'Mark as Handled Manually')], required=True)
    reason = fields.Text(required=True)

    def action_confirm(self):
        """Apply the requested action using the wizard owner permissions."""
        self.ensure_one()
        if self.action == 'cancel':
            self.escrow_id.action_cancel_settlement(self.reason)
        else:
            self.escrow_id.action_mark_manual(self.reason)
        return {'type': 'ir.actions.act_window_close'}
