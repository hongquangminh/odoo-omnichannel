# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Shopee fee invoice lines."""

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..const import INVOICE_FEE_TYPES
from .omni_shopee_invoice_locked import internal_granted


class ShopeeFeeInvoiceLine(models.Model):
    """One line from a Shopee fee invoice."""

    _name = 'omni.shopee.fee.invoice.line'
    _description = 'Shopee Fee Invoice Line'
    _inherit = ['omni.shopee.invoice.locked']
    _order = 'invoice_id, sequence, id'

    invoice_id = fields.Many2one('omni.shopee.fee.invoice', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='invoice_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='invoice_id.company_id.currency_id')
    sequence = fields.Integer()
    name = fields.Char(string='Invoice Line Description', required=True)
    fee_type = fields.Selection(
        lambda self: [(key, self.env._(label)) for key, label in INVOICE_FEE_TYPES])
    amount_untaxed = fields.Monetary(string='Untaxed Amount')
    tax_rate = fields.Float(string='Tax Rate (%)')
    amount_tax = fields.Monetary()
    amount_total = fields.Monetary(string='Invoice Amount (G)', compute='_compute_amount_total', store=True)
    billed_amount = fields.Monetary(
        string='Itemised Fees (B)', help='Sum of positive itemised lines for this fee type.')
    refund_amount = fields.Monetary(
        string='Fee Refunds (R)', help='Sum of absolute negative itemised amounts for this fee type.')
    expected_amount = fields.Monetary(string='Odoo Amount (D)')
    variance = fields.Monetary(string='Variance (B − D)')

    _fee_type_unique = models.Constraint(
        'unique(invoice_id, fee_type)', 'Each fee type can appear only once on an invoice.')

    @api.depends('amount_untaxed', 'amount_tax')
    def _compute_amount_total(self):
        for line in self:
            line.amount_total = line.amount_untaxed + line.amount_tax

    def _locked_write_fields(self, vals):
        return set(vals) - {'fee_type'}

    def write(self, vals):
        if 'fee_type' in vals and not internal_granted(self.env):
            self.check_access('write')
            if any(line.invoice_id.state != 'draft' for line in self):
                raise UserError(self.env._('The fee type can only be changed on a draft invoice.'))
        return super().write(vals)
