# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Accounting manager approvals of wallet balance gaps."""

from odoo import fields, models


class OmniShopeeWalletAcceptedGap(models.Model):
    """An accepted balance gap, keyed by store and Shopee transaction ID."""

    _name = 'omni.shopee.wallet.accepted.gap'
    _description = 'Shopee Wallet Accepted Gap'
    _rec_name = 'transaction_id'

    store_id = fields.Many2one('omni.store', required=True, ondelete='cascade', index=True)
    transaction_id = fields.Char(required=True, index=True)
    sync_state_id = fields.Many2one('omni.shopee.wallet.sync.state', string='Wallet Sync State')
    reason = fields.Text(required=True)
    accepted_uid = fields.Many2one('res.users', string='Accepted By')
    accepted_date = fields.Datetime(string='Accepted On')
    company_id = fields.Many2one(related='store_id.company_id', store=True)
    break_type = fields.Selection([('balance_gap', 'Balance Gap')], required=True, default='balance_gap')
    amount = fields.Float()
    current_balance = fields.Float()
    prev_balance = fields.Float(string='Previous Balance')
    gap = fields.Float(string='Balance Difference')

    _store_transaction_unique = models.Constraint(
        'unique(store_id, transaction_id)', 'A wallet transaction can have only one accepted gap per store.')
    _reason_not_blank = models.Constraint("check(reason ~ '[^[:space:]]')", 'A reason is required.')
