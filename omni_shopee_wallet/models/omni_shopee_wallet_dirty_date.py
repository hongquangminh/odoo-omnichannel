# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Days whose wallet balance check must be recomputed."""
from odoo import fields, models


class OmniShopeeWalletDirtyDate(models.Model):
    """A day whose balance check must be recomputed; insert-only, consumed by the balance cron."""

    _name = 'omni.shopee.wallet.dirty.date'
    _description = 'Shopee Wallet Dirty Day'
    _log_access = False

    store_id = fields.Many2one('omni.store', required=True, ondelete='cascade', index=True)
    date = fields.Date(required=True)
