# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Account used for each Shopee wallet transaction type."""
from odoo import api, fields, models
from odoo.exceptions import ValidationError

from ..const import ENTRY_TYPE_SELECTION


class OmniShopeeWalletAccountMap(models.Model):
    """One counterpart account per wallet transaction type and store."""

    _name = 'omni.shopee.wallet.account.map'
    _description = 'Shopee Wallet Account per Transaction Type'

    store_id = fields.Many2one('omni.store', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='store_id.company_id', store=True)
    transaction_type = fields.Selection(ENTRY_TYPE_SELECTION, required=True)
    account_id = fields.Many2one('account.account', required=True)

    _store_type_unique = models.Constraint(
        'unique(store_id, transaction_type)', 'Each transaction type can have only one account.')

    @api.constrains('account_id', 'store_id')
    def _check_account_company(self):
        for line in self:
            if line.company_id and line.company_id not in line.account_id.company_ids:
                raise ValidationError(self.env._(
                    'Account %s does not belong to the store company.', line.account_id.display_name))
