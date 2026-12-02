# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Bookings of wallet transactions, kept after cancellation as history."""
from odoo import fields, models
from odoo.exceptions import UserError

from ..const import BOOKING_KINDS


class OmniShopeeWalletBooking(models.Model):
    """One booking of a wallet transaction, kept after cancellation as history."""

    _name = 'omni.shopee.wallet.booking'
    _description = 'Shopee Wallet Booking'
    _order = 'id desc'

    wallet_tx_id = fields.Many2one('omni.shopee.wallet.transaction', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='wallet_tx_id.company_id', store=True)
    kind = fields.Selection(BOOKING_KINDS, required=True)
    payment_id = fields.Many2one('account.payment', ondelete='restrict', index='btree_not_null')
    # set null: cancelling a payment deletes its draft move
    move_id = fields.Many2one('account.move', ondelete='set null', index='btree_not_null')
    partial_ids = fields.Many2many(
        'account.partial.reconcile', 'omni_shopee_wallet_booking_partial_rel', 'booking_id', 'partial_id',
        string='Created Partials')
    partial_snapshot = fields.Json(help='Partials this booking created: id, debit line, credit line, amount.')
    posted_at = fields.Datetime(required=True, default=fields.Datetime.now)
    posted_by = fields.Many2one('res.users', string='Booked By', required=True, default=lambda self: self.env.user)
    cancelled_at = fields.Datetime()
    cancelled_by = fields.Many2one('res.users')
    cancel_reason = fields.Text()

    def _document_move(self):
        self.ensure_one()
        return self.payment_id.move_id or self.move_id

    def _check_cancellable(self):
        """Mirror of the escrow settlement cancel checks, for payments and entries alike: the booking's own
        partials are all still there, and no reconcilable line of its document is matched with anything else
        (suspense cleared against a receivable, Liquidity Transfer matched with the bank statement, ...)."""
        self.ensure_one()
        own = self.partial_ids.exists()
        if len(own) != len(self.partial_snapshot or []):
            raise UserError(self.env._(
                'A partial reconciliation of the booking was removed by hand: manual handling is required.'))
        move = self._document_move()
        lines = move.line_ids.filtered(lambda line: line.account_id.reconcile)
        foreign = (lines.matched_debit_ids | lines.matched_credit_ids) - own
        if foreign:
            others = (foreign.debit_move_id | foreign.credit_move_id).move_id - move
            raise UserError(self.env._(
                '%(move)s is reconciled with %(others)s: remove that reconciliation first, then cancel the booking.',
                move=move.display_name, others=', '.join(others.mapped('name')) or '-'))
