# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=import-error,no-name-in-module,protected-access,abstract-method
"""Wallet transaction ledger: one row per Shopee wallet movement, frozen once matched or booked."""
from contextlib import contextmanager
from datetime import timedelta

import psycopg2.errors

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL

from odoo.addons.omni_shopee.exceptions import raise_transient_error

from ..const import (
    DIRTY_TRIGGER_FIELDS,
    FROZEN_FIELDS,
    GRANTS_KEY,
    REVIEW_KINDS,
    SKIP_REASONS,
    WALLET_STATES,
)


class OmniShopeeWalletTransaction(models.Model):
    """A wallet movement. Users only read it; every write goes through the wallet's own, locked actions."""

    _name = 'omni.shopee.wallet.transaction'
    _description = 'Shopee Wallet Transaction'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _mail_post_access = 'read'
    _order = 'create_time desc, sequence_key desc'
    _rec_name = 'transaction_id'

    store_id = fields.Many2one('omni.store', required=True, index=True, ondelete='restrict')
    # The label is stored so accountants, who cannot read stores, still see and search it.
    store_name = fields.Char(compute='_compute_store_name', store=True, compute_sudo=True)
    company_id = fields.Many2one(related='store_id.company_id', store=True)
    transaction_id = fields.Char(required=True, index=True)
    sequence_key = fields.Char(required=True, index=True)
    create_time = fields.Datetime(string='Time', required=True, index=True)
    local_date = fields.Date(string='Date', required=True, index=True)
    transaction_type = fields.Char(string='Type', required=True, index=True)
    status = fields.Char()
    currency_id = fields.Many2one('res.currency', required=True)
    amount = fields.Monetary()
    current_balance = fields.Monetary(string='Wallet Balance After')
    order_sn = fields.Char(string='Order SN', index=True)
    ref_order_sn = fields.Char(string='Reference Order SN')
    withdrawal_id = fields.Char(index=True)
    reason = fields.Char()
    description = fields.Char()
    transaction_fee = fields.Monetary()
    raw_data = fields.Json()
    pre_start = fields.Boolean(string='Before Opening Date', index=True)
    chain_ok = fields.Boolean(string='Balance Chain Checked')
    chain_break_note = fields.Text(string='Accepted Break')
    state = fields.Selection(WALLET_STATES, required=True, default='new', index=True, tracking=True)
    review_kind = fields.Selection(REVIEW_KINDS)
    review_reason = fields.Text()
    skip_reason = fields.Selection(SKIP_REASONS)
    escrow_id = fields.Many2one('omni.shopee.escrow', index=True, ondelete='restrict')
    order_id = fields.Many2one('sale.order', ondelete='set null')
    payment_id = fields.Many2one(
        'account.payment', string='Escrow Payment', ondelete='restrict', index='btree_not_null',
        help='Escrow payment this transaction is matched to (state Matched).')
    booking_id = fields.Many2one('omni.shopee.wallet.booking', string='Current Booking', ondelete='restrict')
    booking_ids = fields.One2many('omni.shopee.wallet.booking', 'wallet_tx_id', string='Booking History')
    move_id = fields.Many2one('account.move', string='Document', compute='_compute_move_id', compute_sudo=True)
    reconciled_move_ids = fields.Many2many(
        'account.move', 'omni_shopee_wallet_tx_refund_rel', 'tx_id', 'move_id', string='Closed Credit Notes')
    manual_move_id = fields.Many2one('account.move', string='Manual Entry', ondelete='restrict',
                                     index='btree_not_null')
    suspense = fields.Boolean(string='Booked to Suspense')
    withdrawal_completed = fields.Boolean()
    related_tx_id = fields.Many2one('omni.shopee.wallet.transaction', string='Related Transaction')
    timing_warning = fields.Boolean(
        string='Dates More Than 1 Day Apart', compute='_compute_timing_warning', compute_sudo=True)

    _store_transaction_unique = models.Constraint(
        'unique(store_id, transaction_id)', 'Each wallet transaction can have only one record.')

    @api.depends('store_id.name')
    def _compute_store_name(self):
        for tx in self:
            tx.store_name = f'{tx.store_id.name} (#{tx.store_id.id})'

    @api.depends('booking_id.payment_id', 'booking_id.move_id', 'payment_id.move_id')
    def _compute_move_id(self):
        for tx in self:
            tx.move_id = (tx.booking_id._document_move() if tx.booking_id else tx.payment_id.move_id) or False

    @api.depends('state', 'payment_id.date', 'local_date', 'store_id.shopee_wallet_start_date')
    def _compute_timing_warning(self):
        """A matched pair that does not straddle the start date and stays more than one day apart."""
        for tx in self:
            start = tx.store_id.shopee_wallet_start_date
            payment_day = tx.payment_id.date
            tx.timing_warning = bool(tx.state == 'matched' and payment_day and start and payment_day >= start
                                     and abs((payment_day - tx.local_date).days) > 1)

    # -- grant: the only way to change a frozen record or a wallet document -------------------------
    @api.model
    @contextmanager
    def _wallet_grant(self, *records):
        """Allow the current actor to change exactly ``records`` (transactions, moves, payments) in this block.

        The grant is a frame on a stack kept on the cursor: it is neither ``env.su`` nor a context key, so a
        client cannot send it, a sudo() cannot open it, and it vanishes at the block's end whatever happens.
        Only the top frame counts, and only for the user who opened it.
        """
        frame = (self.env.uid, frozenset((record._name, record_id) for record in records
                                         for record_id in record.ids))
        stack = self.env.cr.cache.setdefault(GRANTS_KEY, [])
        stack.append(frame)
        try:
            yield
        finally:
            for index in reversed(range(len(stack))):
                if stack[index] is frame:
                    del stack[index]
                    break

    @api.model
    def _wallet_unfreeze_allowed(self, *records):
        """True when every record is covered by the top grant frame and the actor is the one who opened it."""
        stack = self.env.cr.cache.get(GRANTS_KEY)
        if not stack or not any(records):
            return False
        uid, allowed = stack[-1]
        return uid == self.env.uid and all(
            (record._name, record_id) in allowed for record in records for record_id in record.ids)

    @api.model
    def _shopee_wallet_documents_guard(self, moves=None, payments=None):
        """Refuse a change of documents carrying wallet money unless the wallet granted it.

        Wallet documents are the move or payment of any booking (cancelled ones too: reposting them would
        bring back money the wallet gave up) and the payment of a ``matched`` transaction.
        """
        moves = moves if moves is not None else self.env['account.move']
        payments = payments if payments is not None else self.env['account.payment']
        if not (moves or payments):
            return
        move_ids = set(moves.ids) | set(payments.move_id.ids)
        payment_ids = set(payments.ids) | set(moves.origin_payment_id.ids)
        # sudo: Billing users cannot read bookings or transactions but must still be refused (lookup only).
        bookings = self.env['omni.shopee.wallet.booking'].sudo().search(
            ['|', ('move_id', 'in', list(move_ids)), ('payment_id', 'in', list(payment_ids))])
        # sudo: same lookup of the matched transactions, read-only.
        matched = self.sudo().search([('state', '=', 'matched'), ('payment_id', 'in', list(payment_ids))])
        txs = bookings.wallet_tx_id | matched
        if not txs:
            return
        wallet_move_ids = (bookings.move_id | bookings.payment_id.move_id | matched.payment_id.move_id).ids
        wallet_payment_ids = (bookings.payment_id | matched.payment_id).ids
        guarded_moves = moves.filtered(lambda move: move.id in wallet_move_ids)
        guarded_payments = payments.filtered(lambda payment: payment.id in wallet_payment_ids)
        if not (guarded_moves or guarded_payments) or self._wallet_unfreeze_allowed(guarded_moves, guarded_payments):
            return
        raise UserError(self.env._(
            'This document belongs to Shopee wallet transaction %s: change it only through "Cancel booking" on '
            'the wallet transaction (or "Cancel reconciliation" of the escrow).',
            ', '.join(txs.mapped('transaction_id'))))

    def write(self, vals):
        touched = FROZEN_FIELDS.intersection(vals)
        if touched:
            frozen = self.filtered(lambda tx: tx.state in ('matched', 'booked'))
            if frozen and not self._wallet_unfreeze_allowed(frozen):
                raise UserError(self.env._(
                    'Wallet transaction %(txs)s is matched or booked: %(fields)s cannot be changed.',
                    txs=', '.join(frozen.mapped('transaction_id')), fields=', '.join(sorted(touched))))
        dirty = DIRTY_TRIGGER_FIELDS.intersection(vals)
        before = {tx.id: (tx.payment_id.date, tx.manual_move_id.date) for tx in self} if dirty else {}
        res = super().write(vals)
        if dirty:
            for tx in self:
                tx._mark_dirty(*before.get(tx.id, ()), tx.payment_id.date, tx.manual_move_id.date)
        return res

    @api.ondelete(at_uninstall=False)
    def _unlink_except_booked(self):
        if self.filtered(lambda tx: tx.state in ('matched', 'booked')):
            raise UserError(self.env._('A matched or booked wallet transaction cannot be deleted.'))

    # -- helpers --------------------------------------------------------------------------------
    def _wallet_write(self, vals):
        """The wallet's own write, used after the caller checked the user's group and locked the records."""
        # sudo: users only read this model; their ACL is deliberately not enough to write it.
        return self.sudo().write(vals)

    def _lock_tx(self):
        """Row locks on the transactions themselves; busy means transient."""
        if not self:
            return
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(SQL(
                    'SELECT id FROM %s WHERE id IN %s FOR UPDATE NOWAIT',
                    SQL.identifier(self._table), tuple(self.ids)))
        except psycopg2.errors.LockNotAvailable:  # pylint: disable=no-member
            raise_transient_error(
                self.env, self.env._('Wallet transaction %s is being processed; try again later.',
                                     ', '.join(self.mapped('transaction_id'))), seconds=30)
        self.invalidate_recordset()

    def _to_review(self, kind, reason):
        self._wallet_write({'state': 'to_review', 'review_kind': kind, 'review_reason': reason})

    def _wait_expired(self):
        self.ensure_one()
        days = self.store_id._shopee_wallet_settings()['wait_days']
        return self.create_time + timedelta(days=days) <= fields.Datetime.now()

    def _wait_or_review(self, kind, reason):
        """Stay ``new`` inside the wait window (the cron retries), then ``to_review``."""
        if self._wait_expired():
            self._to_review(kind, reason)

    def _mark_dirty(self, *dates):
        """Days whose balance check must be recomputed: the transaction's day and the dates of the documents it
        was or is linked to."""
        vals = [{'store_id': tx.store_id.id, 'date': day}
                for tx in self for day in {tx.local_date, *(day for day in dates if day)}]
        if vals:
            # sudo: insert-only worklist nobody writes by hand; the caller may be any user who changed a document.
            self.env['omni.shopee.wallet.dirty.date'].sudo().create(vals)

    def _find_escrow(self):
        self.ensure_one()
        if not self.order_sn:
            return self.env['omni.shopee.escrow']
        return self.env['omni.shopee.escrow'].search(
            [('store_id', '=', self.store_id.id), ('order_sn', '=', self.order_sn)], limit=1)

    def _lock_chain(self, escrow=None):
        """Locks in the fixed order escrow, order lock, transaction; all NOWAIT. Returns the order lock (empty
        when the transaction has no order SN)."""
        self.ensure_one()
        if escrow:
            escrow._lock_row()
        lock = self.env['omni.shopee.wallet.order.lock']
        if self.order_sn:
            lock = lock._acquire(self.store_id, self.order_sn)
        self._lock_tx()
        return lock
