# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Wallet sync cursor and opening balance of one store."""
import psycopg2

from odoo import api, fields, models


class OmniShopeeWalletSyncState(models.Model):
    """Sync state of one store, in its own row so the hourly wallet sync never writes the ``omni.store`` row."""

    _name = 'omni.shopee.wallet.sync.state'
    _description = 'Shopee Wallet Sync State'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _mail_post_access = 'read'
    _rec_name = 'store_id'

    store_id = fields.Many2one('omni.store', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='store_id.company_id', store=True)
    # Stored so accountants, who cannot read stores, still see and search the label; the id tells twins apart.
    store_name = fields.Char(compute='_compute_store_name', store=True, compute_sudo=True)
    last_create_time = fields.Datetime(string='Synchronized Up To', readonly=True)
    opening_balance = fields.Float(string='Opening Wallet Balance', readonly=True)
    opening_set = fields.Boolean(string='Opening Balance Set', readonly=True)
    break_count = fields.Integer(string='Consecutive Chain Breaks', readonly=True)
    break_tx_ref = fields.Char(string='Transaction at the Break', readonly=True)
    break_info = fields.Text(string='Break Details', readonly=True)
    break_accepted_note = fields.Text(string='Reason for Accepting the Break', readonly=True)

    _store_unique = models.Constraint('unique(store_id)', 'Each store can have only one wallet sync state.')

    @api.depends('store_id.name')
    def _compute_store_name(self):
        for state in self:
            state.store_name = f'{state.store_id.name} (#{state.store_id.id})'

    def _lock(self):
        """Row lock for one sync run; ``False`` when another run holds it."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(
                    f'SELECT id FROM {self._table} WHERE id = %s FOR UPDATE NOWAIT', [self.id])  # noqa: S608
        except psycopg2.errors.LockNotAvailable:  # pylint: disable=no-member
            return False
        self.invalidate_recordset()
        return True
