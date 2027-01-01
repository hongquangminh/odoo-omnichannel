# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=import-error,no-name-in-module,protected-access,abstract-method,no-member
"""Wallet transaction ledger: one row per Shopee wallet movement, frozen once matched or booked."""
import logging
from contextlib import contextmanager
from datetime import timedelta

import psycopg2.errors

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import SQL

from odoo.addons.omni_shopee.exceptions import raise_transient_error

from ..const import (
    DIRTY_TRIGGER_FIELDS,
    ENTRY_TYPES,
    ESCROW_TYPES,
    FROZEN_FIELDS,
    GRANTS_KEY,
    REVIEW_KINDS,
    SKIP_REASONS,
    T_RR,
    T_WD_COMPLETED,
    T_WD_CREATED,
    WALLET_STATES,
)

_logger = logging.getLogger(__name__)
BUSINESS_ERRORS = (UserError, ValidationError, AccessError)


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
    current_balance = fields.Monetary(string='Wallet Balance After', groups='account.group_account_readonly')
    order_sn = fields.Char(string='Order SN', index=True)
    ref_order_sn = fields.Char(string='Reference Order SN')
    withdrawal_id = fields.Char(index=True)
    reason = fields.Char()
    description = fields.Char()
    transaction_fee = fields.Monetary()
    raw_data = fields.Json(groups='account.group_account_readonly')
    pre_start = fields.Boolean(string='Before Opening Date', index=True)
    chain_ok = fields.Boolean(string='Balance Chain Checked')
    chain_break_note = fields.Text(string='Accepted Break', groups='account.group_account_readonly')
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

    @api.model_create_multi
    def create(self, vals_list):
        transactions = super().create(vals_list)
        escrow_lines = transactions.filtered(lambda tx: tx.transaction_type in ESCROW_TYPES and tx.order_sn)
        if escrow_lines:
            self.env['omni.shopee.wallet.balance.check']._mark_pre_start_payments(escrow_lines)
        return transactions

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
        pre_start_open = (
            {tx.id: tx.state in ('new', 'to_review', 'matched')
             for tx in self if tx.transaction_type in ESCROW_TYPES and tx.order_sn and not tx.pre_start}
            if 'state' in vals or 'payment_id' in vals else {}
        )
        res = super().write(vals)
        if dirty:
            for tx in self:
                tx._mark_dirty(*before.get(tx.id, ()), tx.payment_id.date, tx.manual_move_id.date)
        if pre_start_open:
            changed = self.filtered(
                lambda tx: tx.id in pre_start_open and (
                    'payment_id' in vals or (tx.state in ('new', 'to_review', 'matched')) != pre_start_open[tx.id]))
            if changed:
                self.env['omni.shopee.wallet.balance.check']._mark_pre_start_payments(changed)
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

    def _lock_chain(self, escrow=None, order_sn=None):
        """Locks in the fixed order escrow, order lock, transaction; all NOWAIT. Returns the order lock (empty
        when there is no order SN). ``order_sn``: the code the caller resolved (the transaction's own, or the one
        read from Shopee's free text); it must be resolved before the lock so that the lock is on the code the
        order lookup uses. Defaults to the transaction's order SN."""
        self.ensure_one()
        if escrow:
            escrow._lock_row()
        lock = self.env['omni.shopee.wallet.order.lock']
        order_sn = order_sn or self.order_sn
        if order_sn:
            lock = lock._acquire(self.store_id, order_sn)
        self._lock_tx()
        return lock

    # -- the job shell -----------------------------------------------------------------------------------
    @api.model
    def _job_prepare_context_before_enqueue_keys(self):
        # Without company_id the stored job reads env.company when it loads, which fails for a revoked company
        # before the job can run; with it the job loads and _check_job_actor refuses it.
        return tuple(super()._job_prepare_context_before_enqueue_keys()) + ('company_id',)

    def _job_scoped(self):
        """Run in the transaction's company whatever the caller's current one is. ``company_id`` is queue_job's own
        key (it fills ``queue.job.company_id``), so it is dropped from the context: core and OCA code read it as a
        default and must not see it."""
        self.ensure_one()
        context = {key: value for key, value in self.env.context.items() if key != 'company_id'}
        # pylint: disable-next=context-overridden
        return self.with_context(context).with_company(self.company_id)  # replaces the context: a key must go

    def _check_job_actor(self):
        """The user who runs a wallet job must still hold the accounting group and the transactions' companies.
        A refusal is an ``AccessError`` raised outside any ``try``: the job fails and nothing is booked."""
        if not self.env.user.has_group('account.group_account_user'):
            raise AccessError(self.env._('Only accounting users may process Shopee wallet transactions.'))
        for tx in self:
            # sudo: only the company is read; a user who lost the company cannot read the transaction itself.
            if tx.sudo().company_id not in self.env.companies:
                raise AccessError(self.env._('The wallet transaction does not belong to an allowed company.'))
        self.check_access('read')

    def _shopee_wallet_process(self):
        """Job: run the handler of each transaction as the user who queued the job. A busy lock raises
        ``RetryableJobError`` inside a job, which is not a business error: it propagates and the queue retries."""
        self._check_job_actor()
        for tx in self:
            tx._job_scoped()._process_one()

    def _process_one(self):
        self.ensure_one()
        if self.pre_start or self.state != 'new':
            return
        if not self.store_id._shopee_wallet_state().opening_set:
            _logger.info('Shopee wallet %s: opening balance not set yet, transaction kept new', self.transaction_id)
            return
        try:
            with self.env.cr.savepoint():
                self._dispatch()
        except BUSINESS_ERRORS as ex:
            self.env['omni.store']._omni_reraise_if_transient(ex)  # empty recordset: no store read
            self._lock_tx()
            if self.state == 'new':
                self._to_review('other', self.env._('Could not be processed: %s', ex.args[0] if ex.args else ex))

    def _shopee_wallet_rematch(self):
        """Job: match an escrow transaction left under review ``no_escrow`` to the escrow posted since. Matching
        only: whatever the escrow looks like now, this path never books suspense (a user decision)."""
        self._check_job_actor()
        for tx in self:
            tx._job_scoped()._rematch_one()

    def _rematch_candidate(self):
        """Depends on the transaction only: the payment state is judged by ``_match_escrow``, so a cancelled
        payment ends in ``amount_mismatch`` instead of waiting under ``no_escrow`` forever."""
        return bool(not self.pre_start and self.state == 'to_review' and self.review_kind == 'no_escrow'
                    and self.transaction_type in ESCROW_TYPES)

    def _rematch_one(self):
        self.ensure_one()
        if not self._rematch_candidate() or not self.store_id._shopee_wallet_state().opening_set:
            return
        escrow = self._find_escrow()
        if not escrow or escrow.state != 'posted' or not escrow.payment_id:
            return
        self._lock_chain(escrow)  # same frame as the handler: escrow, order lock, transaction
        if not self._rematch_candidate() or escrow.state != 'posted' or not escrow.payment_id:
            return  # changed while we waited for the locks
        self._match_escrow(escrow)  # matched, or to_review amount_mismatch

    def _wallet_config_problem(self):
        missing = self.store_id._shopee_wallet_config_missing()
        return self.env._('Missing configuration: %s', '; '.join(missing)) if missing else False

    def _wallet_handler(self):
        """Handler of the transaction's type; None: unknown type."""
        ttype = self.transaction_type
        if ttype in ESCROW_TYPES:
            return self._handle_escrow
        if ttype == T_RR:
            return self._handle_rr
        if ttype in ENTRY_TYPES:
            return self._handle_entry
        if ttype == T_WD_CREATED:
            return self._handle_withdrawal_created
        if ttype == T_WD_COMPLETED:
            return self._handle_withdrawal_completed
        return None

    def _dispatch(self):
        if self.transaction_type != T_WD_COMPLETED and self.currency_id.is_zero(self.amount):
            self._lock_tx()
            if self.state == 'new':
                self._wallet_write({'state': 'skipped', 'skip_reason': 'no_action'})
            return
        handler = self._wallet_handler()
        if handler:
            handler()
            return
        self._lock_tx()
        if self.state == 'new':
            self._to_review('unknown_type', self.env._('Unsupported transaction type: %s', self.transaction_type))
