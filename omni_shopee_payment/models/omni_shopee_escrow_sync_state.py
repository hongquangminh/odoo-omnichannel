# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Discovery cursor stored separately from the store row."""
from odoo import fields, models


class ShopeeEscrowSyncState(models.Model):
    """Escrow discovery cursor of one store: its own row, so the hourly escrow sync never writes the
    ``omni.store`` row the order import writes on every page (a conflict there rolled back a whole
    discovery pass)."""
    _name = 'omni.shopee.escrow.sync.state'
    _description = 'Shopee Escrow Sync State'
    _rec_name = 'store_id'

    store_id = fields.Many2one('omni.store', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='store_id.company_id', store=True)
    last_release_time = fields.Datetime(string='Scanned Release Checkpoint', readonly=True)
    last_cron_at = fields.Datetime(string='Last Cron Run', readonly=True, copy=False)

    _integration_unique = models.Constraint('unique(store_id)', 'Each store can have only one escrow sync state.')
