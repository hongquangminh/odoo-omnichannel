# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,duplicate-code
"""Shopee fee invoice settlement history."""

from odoo import fields, models

from ..const import RESOLUTIONS


class ShopeeFeeInvoiceSettlement(models.Model):
    """Accounting history of one invoice settlement."""

    _name = 'omni.shopee.fee.invoice.settlement'
    _description = 'Shopee Fee Invoice Settlement History'
    _inherit = ['omni.shopee.invoice.locked']
    _order = 'id desc'

    invoice_id = fields.Many2one('omni.shopee.fee.invoice', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='invoice_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='invoice_id.company_id.currency_id')
    bill_id = fields.Many2one('account.move', ondelete='restrict', index=True)
    partial_ids = fields.Many2many('account.partial.reconcile', 'shopee_fee_inv_settle_partial_rel',
                                   'settlement_id', 'partial_id', string='Created Partial Reconciliations')
    partial_snapshot = fields.Json(help='id, debit line, credit line, amount of every created partial.')
    move_line_ids = fields.Many2many('account.move.line', 'shopee_fee_inv_settle_aml_rel', 'settlement_id',
                                     'line_id', string='Affected Journal Items',
                                     help='Every journal item a partial of this settlement touches: the ownership of '
                                          'the settlement (spec §4.4).')
    candidate_digest = fields.Char()
    resolution = fields.Selection(
        lambda self: [(key, self.env._(label)) for key, label in RESOLUTIONS], required=True)
    variance_total = fields.Monetary()
    refund_total = fields.Monetary()
    type_variances = fields.Json()
    residual_amount = fields.Monetary(help='Signed, equals -V at settlement time; informational.')
    refund_move_id = fields.Many2one('account.move', string='Shopee Fee Refund Entry', ondelete='set null',
                                     index=True)
    writeoff_move_id = fields.Many2one('account.move', string='Variance Entry', ondelete='set null', index=True)
    reason = fields.Text()
    posted_at = fields.Datetime(required=True, default=fields.Datetime.now)
    posted_by = fields.Many2one('res.users', required=True, default=lambda self: self.env.user)
    cancelled_at = fields.Datetime()
    cancelled_by = fields.Many2one('res.users')
    cancel_reason = fields.Text()
