# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Fee lines protected by the parent escrow freeze."""
from odoo import api, fields, models
from odoo.exceptions import UserError

from ..const import FEE_TYPES


class ShopeeEscrowLine(models.Model):
    """Fee lines protected by the parent escrow freeze."""

    _name = 'omni.shopee.escrow.line'
    _description = 'Shopee Escrow Fee Line'
    _order = 'escrow_id, id'

    escrow_id = fields.Many2one('omni.shopee.escrow', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='escrow_id.company_id', store=True)
    fee_type = fields.Selection(FEE_TYPES, required=True)
    label = fields.Char(required=True)
    amount = fields.Monetary(currency_field='currency_id', help='Positive = cost to the seller.')
    currency_id = fields.Many2one(related='escrow_id.currency_id')
    account_id = fields.Many2one('account.account')
    move_line_id = fields.Many2one(
        'account.move.line', string='Journal Item', index=True, copy=False, ondelete='set null',
        help='Journal item of the escrow payment that booked this fee (written at posting, cleared when the '
             'settlement is cancelled). Phase 9 settles the fee invoice against these items.')

    _move_line_unique = models.Constraint(
        'unique(move_line_id)', 'A journal item can be linked to only one escrow fee line.')

    def _check_parent_not_frozen(self, escrows):
        frozen = escrows.filtered(lambda escrow: escrow._is_frozen())
        if frozen and not escrows._unfreeze_allowed():
            raise UserError(self.env._('Escrow %s is settled: cannot edit fee lines.',
                                       ', '.join(frozen.mapped('order_sn'))))

    @api.model_create_multi
    def create(self, vals_list):
        escrow_ids = {vals.get('escrow_id') for vals in vals_list if vals.get('escrow_id')}
        self._check_parent_not_frozen(self.env['omni.shopee.escrow'].browse(escrow_ids))
        return super().create(vals_list)

    def write(self, vals):
        targets = self.escrow_id
        if vals.get('escrow_id'):
            targets |= self.env['omni.shopee.escrow'].browse(vals['escrow_id'])
        self._check_parent_not_frozen(targets)
        return super().write(vals)

    def unlink(self):
        self._check_parent_not_frozen(self.escrow_id)
        return super().unlink()
