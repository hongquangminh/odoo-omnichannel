# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Shopee fee invoice itemised rows."""

from odoo import fields, models

from ..const import INVOICE_FEE_TYPES, ITEM_STATUSES


class ShopeeFeeInvoiceItem(models.Model):
    """One ``(order_sn, fee_type)`` of the itemised list (spec §4.5): source fields come from the list, result
    fields from the reconciliation (§5.2). Read-only to every user; only the internal path writes."""
    _name = 'omni.shopee.fee.invoice.item'
    _description = 'Shopee Fee Invoice Itemised Item'
    _inherit = ['omni.shopee.invoice.locked']
    _order = 'invoice_id, order_sn, fee_type'
    _rec_name = 'order_sn'

    invoice_id = fields.Many2one('omni.shopee.fee.invoice', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='invoice_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='invoice_id.company_id.currency_id')
    order_sn = fields.Char(string='Order Number', required=True, index=True)
    fee_type = fields.Selection(
        lambda self: [(key, self.env._(label)) for key, label in INVOICE_FEE_TYPES], required=True)
    billed_amount = fields.Monetary(string='Itemised Fees', help='Sum of positive rows, including VAT.')
    refund_amount = fields.Monetary(string='Fee Refunds', help='Sum of absolute negative amounts, including VAT.')
    line_count = fields.Integer()
    date_first = fields.Date(string='First Completion Date')
    date_last = fields.Date(string='Last Completion Date')
    escrow_id = fields.Many2one('omni.shopee.escrow', ondelete='set null')
    odoo_amount = fields.Monetary()
    status = fields.Selection(
        lambda self: [(key, self.env._(label)) for key, label in ITEM_STATUSES],
        string='Reconciliation Status', index=True)

    _pair_unique = models.Constraint(
        'unique(invoice_id, order_sn, fee_type)', 'Each order and fee type can appear only once per invoice.')
