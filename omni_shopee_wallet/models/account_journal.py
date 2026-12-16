# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Validate the wallet liquidity account when its journal changes."""
from odoo import api, models


class AccountJournal(models.Model):  # pylint: disable=abstract-method
    """Keep wallet liquidity accounts dedicated to one synced store per company."""

    _inherit = 'account.journal'

    @api.constrains('default_account_id')
    def _check_shopee_wallet_liquidity_account(self):
        # sudo: journal editors may lack store access. Only validate stores using these journals.
        stores = self.env['omni.store'].sudo().with_context(active_test=False).search([
            ('shopee_wallet_journal_id', 'in', self.ids), ('shopee_wallet_sync_enabled', '=', True),
        ])
        stores._check_shopee_wallet_liquidity_account()  # pylint: disable=protected-access
