# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access,no-member
"""Wallet sync cursor and opening balance of one store."""
import psycopg2

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import SQL

from ..const import ALERT_BREAK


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
    last_cron_at = fields.Datetime(string='Last Cron Run', readonly=True, copy=False)
    sync_resume_time = fields.Datetime(readonly=True, copy=False)
    sync_resume_date = fields.Datetime(readonly=True, copy=False)
    sync_pass_from = fields.Datetime(readonly=True, copy=False)
    sync_replaying = fields.Boolean(readonly=True, copy=False)
    sync_confirm_until = fields.Datetime(readonly=True, copy=False)
    sync_incomplete = fields.Boolean(readonly=True)
    opening_balance = fields.Float(string='Opening Wallet Balance', readonly=True)
    opening_set = fields.Boolean(string='Opening Balance Set', readonly=True)
    break_count = fields.Integer(string='Consecutive Chain Breaks', readonly=True)
    break_tx_ref = fields.Char(string='Transaction at the Break', readonly=True)
    break_info = fields.Text(string='Break Details', readonly=True)
    break_stored_mismatch = fields.Boolean(
        string='Stored Data Differs from Shopee', readonly=True,
        help='The break comes from a stored transaction that Shopee now returns with different values. Such a '
             'break cannot be accepted: the sync would stop at the same transaction again.')
    break_unclassified = fields.Boolean(
        string='Break Not Classified Yet', readonly=True,
        help='The break was recorded before the sync told apart a stored transaction that Shopee now returns '
             'differently from a plain balance gap (set when the module is upgraded). It cannot be accepted until '
             'the next synchronization classifies it.')
    break_snapshot = fields.Json(readonly=True)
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
                self.env.cr.execute(SQL(
                    'SELECT id FROM %s WHERE id = %s FOR UPDATE NOWAIT',
                    SQL.identifier(self._table),
                    self.id,
                ))
        except psycopg2.errors.LockNotAvailable:  # pylint: disable=no-member
            return False
        self.invalidate_recordset()
        return True

    def _check_manager(self):
        """Restrict break acceptance to accounting managers."""
        if not self.env.user.has_group('account.group_account_manager'):
            raise AccessError(self.env._('Only accounting managers may perform this action.'))

    def action_reset_opening(self):
        """Start the ledger again only before any matching, booking, or manual handling."""
        self.ensure_one()
        self._check_manager()
        self.check_access('read')
        if self.company_id not in self.env.companies:
            raise AccessError(self.env._('The wallet state does not belong to an allowed company.'))
        if not self._lock():
            raise UserError(self.env._('The wallet synchronization state is busy; try again later.'))
        # sudo: the check must see every transaction of the store whoever asks; the company check and the lock
        # are complete, and only a count is read.
        transactions = self.env['omni.shopee.wallet.transaction'].sudo()
        if transactions.search_count([
                ('store_id', '=', self.store_id.id),
                '|', '|', '|', ('state', 'in', ('matched', 'booked')), ('booking_ids', '!=', False),
                ('skip_reason', '=', 'manual'), ('manual_move_id', '!=', False)], limit=1):
            raise UserError(self.env._(
                'The opening balance cannot be reset because the wallet has matched or manually handled '
                'transactions or booking history.'))
        # sudo: the ledger and its checks are technical data users never delete by hand; the manager and company
        # checks, the row lock and the transaction check are complete. The booking foreign key
        # (``ondelete='restrict'``) and ``_unlink_except_booked`` stay as the last barrier.
        transactions.search([('store_id', '=', self.store_id.id)]).unlink()
        # sudo: balance checks are read-only for users; purge store rows during manager reset after lock.
        self.env['omni.shopee.wallet.balance.check'].sudo().search([('store_id', '=', self.store_id.id)]).unlink()
        # sudo: accepted gaps are read-only for users; purge store rows during manager reset after lock.
        self.env['omni.shopee.wallet.accepted.gap'].sudo().search([('store_id', '=', self.store_id.id)]).unlink()
        # sudo: sync state is read-only for users; technical write to reset opening fields after manager check.
        self.sudo().write({
            'opening_balance': 0.0, 'opening_set': False, 'last_create_time': False, 'sync_resume_time': False,
            'sync_resume_date': False, 'sync_pass_from': False, 'sync_replaying': False,
            'sync_confirm_until': False, 'sync_incomplete': False,
            'break_count': 0, 'break_tx_ref': False, 'break_info': False, 'break_stored_mismatch': False,
            'break_unclassified': False, 'break_snapshot': False, 'break_accepted_note': False})
        self.message_post(body=self.env._('Opening balance reset by %s.', self.env.user.name))
        return True

    def _check_break_acceptable(self):
        """Refuse a break that cannot be accepted yet or ever.

        A break recorded before the upgrade is not classified until the next sync reads it again. A break
        caused by stored data that Shopee now returns differently is never acceptable: accepting it would only
        anchor a gap check, while the stored-values check runs first and stops the sync at the same transaction.
        """
        if self.break_stored_mismatch:
            raise UserError(self.env._(
                'This chain break comes from a stored transaction that Shopee now returns with different values. '
                'It cannot be accepted: the synchronization would stop at the same transaction again.'))
        if self.break_unclassified or (self.break_tx_ref and not self.break_snapshot):
            raise UserError(self.env._(
                'This chain break was recorded before the upgrade and has not been classified yet. '
                'It can be accepted after the next wallet synchronization has checked it again.'))

    def action_open_accept_break(self):
        """Open the reason dialog for the current chain break."""
        self.ensure_one()
        self._check_manager()
        self.check_access('read')
        if self.company_id not in self.env.companies:
            raise AccessError(self.env._('The wallet state does not belong to an allowed company.'))
        self._check_break_acceptable()
        return {
            'type': 'ir.actions.act_window', 'res_model': 'omni.shopee.wallet.reason.wizard',
            'view_mode': 'form', 'target': 'new',
            'context': {'default_state_id': self.id, 'default_action': 'accept_break'},
        }

    def action_accept_break(self, reason):
        """Anchor the chain at its current point and close the keyed alert."""
        self.ensure_one()
        self._check_manager()
        self.check_access('read')
        if self.company_id not in self.env.companies:
            raise AccessError(self.env._('The wallet state does not belong to an allowed company.'))
        if not (reason or '').strip():
            raise UserError(self.env._('A reason is required.'))
        if not self.break_tx_ref:
            raise UserError(self.env._('There is no wallet chain break to accept.'))
        if not self._lock():
            raise UserError(self.env._('The wallet synchronization state is busy; try again later.'))
        if not self.break_tx_ref:
            raise UserError(self.env._('There is no wallet chain break to accept.'))
        self._check_break_acceptable()  # the sync may have recorded a mismatch while the lock was awaited
        # sudo: accounting users only read these models. The state lock serializes re-acceptance and reset.
        gaps = self.env['omni.shopee.wallet.accepted.gap'].sudo()
        key = {'store_id': self.store_id.id, 'transaction_id': self.break_tx_ref}
        accepted = gaps.search([(name, '=', value) for name, value in key.items()], limit=1)
        vals = dict(self.break_snapshot, sync_state_id=self.id, reason=reason.strip(),
                    accepted_uid=self.env.uid, accepted_date=fields.Datetime.now())
        if accepted:
            accepted.write(vals)
        else:
            gaps.create(key | vals)
        # sudo: sync state is read-only for users; technical write to record manager's accepted-break note.
        self.sudo().write({'break_accepted_note': reason.strip()})
        self.message_post(body=self.env._(
            'Wallet chain break accepted by %(user)s: %(reason)s',
            user=self.env.user.name, reason=reason))
        self.env['omni.shopee.wallet.alert']._resolve(self, ALERT_BREAK, feedback=reason)
        return True
