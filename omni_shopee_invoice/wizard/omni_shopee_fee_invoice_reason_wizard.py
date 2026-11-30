# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Ask for the reason before a settlement is cancelled."""

from odoo import api, fields, models


class ShopeeFeeInvoiceReasonWizard(models.TransientModel):
    """Require an auditable reason and show what the cancellation will undo."""

    _name = 'omni.shopee.fee.invoice.reason.wizard'
    _description = 'Cancel Shopee Fee Invoice Settlement'

    invoice_id = fields.Many2one('omni.shopee.fee.invoice', required=True, ondelete='cascade')
    kind = fields.Selection([('cancel_settlement', 'Cancel Settlement')], required=True, default='cancel_settlement')
    reason = fields.Text(required=True)
    documents = fields.Text(compute='_compute_documents', string='Documents to Cancel')

    @api.depends('invoice_id.settlement_ids.cancelled_at')
    def _compute_documents(self):
        """List what ``action_cancel_settlement`` cancels: read only, taken from the settlement in force."""
        for wizard in self:
            settlement = wizard.invoice_id.settlement_ids.filtered(lambda item: not item.cancelled_at)
            lines = []
            if len(settlement) == 1:
                lines.append(self.env._('Bill: %s', settlement.bill_id.display_name))
                if settlement.refund_move_id:
                    lines.append(self.env._('Fee refund entry: %s', settlement.refund_move_id.display_name))
                if settlement.writeoff_move_id:
                    lines.append(self.env._('Variance entry: %s', settlement.writeoff_move_id.display_name))
                lines.append(self.env._('Settlement reconciliations to unwind: %s', len(settlement.partial_ids)))
            wizard.documents = '\n'.join(lines) or False

    def action_confirm(self):
        """Cancel in the same transaction, as the user who opened the wizard (a manager, checked by the action)."""
        self.ensure_one()
        if self.kind == 'cancel_settlement':
            self.invoice_id.action_cancel_settlement(self.reason)
        return self.invoice_id._action_open_form()
