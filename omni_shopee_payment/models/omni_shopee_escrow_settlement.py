# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Read-only settlement history for accounting users."""
from odoo import fields, models

from ..const import SETTLEMENT_TYPES


class ShopeeEscrowSettlement(models.Model):
    """Read-only settlement history for accounting users."""

    _name = 'omni.shopee.escrow.settlement'
    _description = 'Shopee Escrow Settlement History'
    _order = 'id desc'

    escrow_id = fields.Many2one('omni.shopee.escrow', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='escrow_id.company_id', store=True)
    settlement_type = fields.Selection(SETTLEMENT_TYPES, required=True)
    payment_id = fields.Many2one('account.payment', ondelete='restrict')
    line_ids = fields.Many2many('account.move.line', 'omni_shopee_escrow_settlement_aml_rel',
                                'settlement_id', 'line_id', string='Reconciled Lines')
    move_ids = fields.Many2many('account.move', 'omni_shopee_escrow_settlement_move_rel', 'settlement_id', 'move_id',
                                string='Covered Documents',
                                help='Posted invoices and credit notes of the order counted in the receivable check, '
                                     'including those already reconciled by hand.')
    partial_ids = fields.Many2many('account.partial.reconcile', 'omni_shopee_escrow_settlement_partial_rel',
                                   'settlement_id', 'partial_id', string='Created Partials')
    partial_snapshot = fields.Json(help='id, debit line, credit line, amount of every created partial.')
    posted_at = fields.Datetime(required=True, default=fields.Datetime.now)
    posted_by = fields.Many2one('res.users', required=True, default=lambda self: self.env.user)
    cancelled_at = fields.Datetime()
    cancelled_by = fields.Many2one('res.users')
    cancel_reason = fields.Text()
