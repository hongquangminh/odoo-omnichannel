# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Confirm the settlement of a billed Shopee fee invoice."""

from odoo import fields, models

from ..const import RESOLUTIONS


class ShopeeFeeInvoiceConfirmWizard(models.TransientModel):
    """Show the figures and ask for the choices the settlement needs."""

    _name = 'omni.shopee.fee.invoice.confirm.wizard'
    _description = 'Confirm Shopee Fee Invoice Settlement'

    invoice_id = fields.Many2one('omni.shopee.fee.invoice', required=True, ondelete='cascade')
    currency_id = fields.Many2one(related='invoice_id.currency_id')
    invoice_total = fields.Monetary(string='Invoice Total (G)')
    refund_total = fields.Monetary(string='Fee Refunds (R)')
    candidates_total = fields.Monetary(string='Odoo Fee Lines (D)')
    variance = fields.Monetary(string='Variance (V = G + R − D)')
    candidate_count = fields.Integer(string='Fee Line Count')
    type_lines = fields.Text(string='By Fee Type')
    mode = fields.Selection([('auto', 'Automatic'), ('choose', 'Choose How to Handle')])
    resolution = fields.Selection(
        lambda self: [(key, self.env._(label)) for key, label in RESOLUTIONS], string='Variance Handling')
    needs_ack = fields.Boolean()
    ack = fields.Boolean(string='I reviewed the difference per fee type')
    reason = fields.Text(string='Reason (required to post to the adjustment account)')
    blockers = fields.Text(string='Cannot be confirmed because')
    diagnostics_html = fields.Html(related='invoice_id.diagnostics_html', readonly=True)

    def action_confirm(self):
        """Confirm as the user who opened the wizard; the job runs with this user's rights."""
        self.ensure_one()
        self.invoice_id.action_confirm_settle(
            resolution=self.resolution if self.mode == 'choose' else None, reason=self.reason, ack=self.ack)
        return self.invoice_id._action_open_form()
