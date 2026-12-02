# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Collect a reason for manual wallet actions."""

from odoo import api, fields, models


class OmniShopeeWalletReasonWizard(models.TransientModel):
    """Route a validated reason to the selected wallet action."""
    _name = 'omni.shopee.wallet.reason.wizard'
    _description = 'Shopee Wallet Action Reason'

    wallet_tx_id = fields.Many2one('omni.shopee.wallet.transaction')
    state_id = fields.Many2one('omni.shopee.wallet.sync.state')
    action = fields.Selection([
        ('manual', 'Mark as Handled Manually'),
        ('cancel_booking', 'Cancel Booking'),
        ('accept_break', 'Accept Chain Break'),
    ], required=True)
    reason = fields.Text(required=True)
    manual_move_id = fields.Many2one('account.move', string='Posted Manual Entry')
    wallet_journal_id = fields.Many2one(
        'account.journal', compute='_compute_wallet_journal_id',
        help='Wallet journal of the transaction store: the only journal a manual entry may be posted in.')

    @api.depends('wallet_tx_id.store_id')
    def _compute_wallet_journal_id(self):
        for wizard in self:
            store = wizard.wallet_tx_id.store_id
            wizard.wallet_journal_id = store._shopee_payment_settings()['wallet_journal'] if store else False

    def action_confirm(self):
        """Execute the selected action and close the dialog."""
        self.ensure_one()
        if self.action == 'manual':
            self.wallet_tx_id.action_mark_manual(self.reason, self.manual_move_id)
        elif self.action == 'cancel_booking':
            self.wallet_tx_id.action_cancel_booking(self.reason)
        else:
            self.state_id.action_accept_break(self.reason)
        return {'type': 'ir.actions.act_window_close'}
