# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access,no-member,missing-function-docstring
"""User-facing accounting actions for Shopee wallet transactions."""

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from ..const import CREDIT_NOTE_KINDS, ENTRY_TYPES, MAX_BULK_RETRY, SUSPENSE_REVIEW_KINDS, T_FSF, T_RR
from .omni_shopee_wallet_transaction import BUSINESS_ERRORS


class OmniShopeeWalletActions(models.Model):
    """Accounting actions that preserve the caller's user and company."""
    _inherit = 'omni.shopee.wallet.transaction'

    manual_move_warning = fields.Boolean(
        string='Manual Entry Is No Longer Posted', compute='_compute_manual_move_warning')

    def _check_accountant(self):
        if not (self.env.user.has_group('account.group_account_user')
                or self.env.user.has_group('account.group_account_manager')):
            raise AccessError(self.env._('Only accounting users may perform this action.'))

    def _check_manager(self):
        if not self.env.user.has_group('account.group_account_manager'):
            raise AccessError(self.env._('Only accounting managers may perform this action.'))

    def _wallet_action_scope(self):
        """Return each transaction in its own company, without changing the caller or privileges."""
        self.check_access('read')
        for tx in self:
            if tx.company_id not in self.env.companies:
                raise AccessError(self.env._('The wallet transaction does not belong to an allowed company.'))
        return [tx.with_company(tx.company_id) for tx in self]

    def action_book_suspense(self):
        self._check_accountant()
        for tx in self._wallet_action_scope():
            escrow = tx._find_escrow()
            lock = tx._lock_chain(escrow)
            if tx.state != 'to_review' or tx.review_kind not in SUSPENSE_REVIEW_KINDS:
                raise UserError(self.env._(
                    'Transaction %s cannot currently be booked to suspense.', tx.transaction_id))
            problem = tx._wallet_config_problem()
            if problem:
                raise UserError(problem)
            tx._book_suspense(lock, escrow)
            tx.message_post(body=self.env._('Booked to suspense by %s.', self.env.user.name))
        return True

    def action_retry(self):
        self._check_accountant()
        bulk = self.env.context.get('shopee_wallet_bulk_retry')
        if bulk and len(self) > MAX_BULK_RETRY:
            raise UserError(self.env._(
                'At most %(limit)s transactions can be retried at once; %(count)s are selected.',
                limit=MAX_BULK_RETRY, count=len(self)))
        done, skipped, failed = 0, 0, []
        for tx in self._wallet_action_scope():
            if not bulk:
                tx._retry_one()
                continue
            try:
                with self.env.cr.savepoint():
                    processed = tx._retry_one(skip=True)
            except BUSINESS_ERRORS as ex:
                failed.append(f'{tx.transaction_id}: {ex.args[0] if ex.args else ex}')
                continue
            done += bool(processed)
            skipped += not processed
        if not bulk:
            return True
        message = self.env._(
            '%(done)s transaction(s) retried; %(skipped)s transaction(s) skipped.',
            done=done, skipped=skipped)
        if failed:
            message += '\n' + self.env._(
                'Errors (%(count)s): %(errors)s', count=len(failed), errors='; '.join(failed))
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {
            'title': self.env._('Retry Shopee wallet transactions'), 'message': message,
            'sticky': bool(failed), 'type': 'warning' if failed else 'success',
            'next': {'type': 'ir.actions.act_window_close'},
        }}

    def _retry_one(self, skip=False):
        self.ensure_one()
        if not self.store_id._shopee_wallet_state().opening_set:
            raise UserError(self.env._('The wallet opening balance has not been initialized.'))
        self._lock_chain(self._find_escrow())  # the handler's order: escrow, order lock, transaction
        if self.state != 'to_review':
            if skip:
                return False
            raise UserError(self.env._(
                'Transaction %s is not awaiting review.', self.transaction_id))
        self._wallet_write({'state': 'new', 'review_kind': False, 'review_reason': False})
        self._dispatch()
        return True

    def action_close_credit_note_with_difference(self):
        self.ensure_one()
        self._check_manager()
        tx = self._wallet_action_scope()[0]
        escrow = tx._find_escrow()
        tx._lock_chain(escrow)
        if tx.state != 'to_review' or tx.transaction_type != T_RR:
            raise UserError(self.env._('Only a refund adjustment awaiting review can use this action.'))
        if tx.amount > 0:
            raise UserError(self.env._('A wallet credit cannot close a credit note; handle it manually.'))
        refunds = tx._open_refunds(escrow)
        if len(refunds) != 1:
            raise UserError(self.env._(
                'Exactly one open credit note is required (found %s); handle it manually.', len(refunds)))
        if refunds.currency_id != tx.currency_id:
            raise UserError(self.env._('Credit note %s uses a different currency.', refunds.name))
        problem = tx._wallet_config_problem()
        if problem:
            raise UserError(problem)
        difference = abs(tx.amount) - refunds.amount_residual
        with self.env.cr.savepoint():
            tx._close_credit_note(refunds, escrow, difference, 'credit_note_diff')
        settings = tx.store_id._shopee_payment_settings()
        tx.message_post(body=self.env._(
            'Closed credit note %(credit_note)s; difference %(difference)s was booked to %(account)s by %(user)s.',
            credit_note=refunds.name, difference=difference,
            account=settings['adjustment_account'].display_name, user=self.env.user.name))
        return True

    def action_cancel_booking(self, reason):
        self.ensure_one()
        self._check_manager()
        if not (reason or '').strip():
            raise UserError(self.env._('A cancellation reason is required.'))
        tx = self._wallet_action_scope()[0]
        escrow = tx.escrow_id or tx._find_escrow()
        lock = tx._lock_chain(escrow)
        booking = tx.booking_id
        if tx.state != 'booked' or not booking or booking.cancelled_at:
            raise UserError(self.env._('Transaction %s has no active booking.', tx.transaction_id))
        booking._check_cancellable()
        payment = booking.payment_id
        move = booking.move_id
        document_move = booking._document_move()
        grant_records = (tx, move, payment, payment.move_id, document_move)
        with tx._wallet_grant(*grant_records):
            booking.partial_ids.exists().unlink()
            if payment:
                payment.action_draft()
                payment.action_cancel()
            elif move:
                move.button_draft()
                move.button_cancel()
            # sudo: booking history is technical wallet data; the manager has deliberately read-only ACLs.
            booking.sudo().write({
                'cancelled_at': fields.Datetime.now(), 'cancelled_by': self.env.user.id,
                'cancel_reason': reason,
            })
            message = self.env._(
                'Booking cancelled by %(user)s: %(reason)s', user=self.env.user.name, reason=reason)
            tx._wallet_write({
                'state': 'to_review', 'review_kind': 'other', 'review_reason': message,
                'booking_id': False, 'suspense': False, 'reconciled_move_ids': [fields.Command.clear()],
            })
        if booking.kind == 'suspense' and lock and lock.suspense_tx_id == tx:
            active = lock._active_suspense_txs(tx.store_id.id, tx.order_sn)
            # sudo: accountants cannot write the technical order-lock pointer.
            lock.sudo().write({'suspense_tx_id': active[:1].id or False})
        if escrow and booking.kind in CREDIT_NOTE_KINDS:
            escrow._check_post_release_return()
        tx.message_post(body=message)
        return True

    @api.depends('manual_move_id.state')
    def _compute_manual_move_warning(self):
        for tx in self:
            tx.manual_move_warning = bool(tx.manual_move_id and tx.manual_move_id.state != 'posted')

    def action_mark_manual(self, reason, manual_move=None):
        self._check_accountant()
        if not (reason or '').strip():
            raise UserError(self.env._('A reason is required.'))
        for tx in self._wallet_action_scope():
            ref_sn = tx._entry_order_sn() if tx.transaction_type in ENTRY_TYPES else False
            if ref_sn:
                tx._lock_chain(order_sn=ref_sn)
            else:
                tx._lock_tx()
            if tx.state != 'to_review':
                raise UserError(self.env._('Transaction %s is not awaiting review.', tx.transaction_id))
            move = tx.env['account.move'].browse(manual_move.id) if manual_move else tx.env['account.move']
            journal = tx.store_id._shopee_payment_settings()['wallet_journal']
            if move and (move.state != 'posted' or move.journal_id != journal):
                raise UserError(self.env._('The linked entry must be posted in the Shopee wallet journal.'))
            vals = {
                'state': 'skipped', 'skip_reason': 'manual', 'review_reason': reason,
                'manual_move_id': move.id or False,
            }
            if ref_sn and not tx.order_id:
                vals.update(ref_order_sn=ref_sn, order_id=tx._entry_order(ref_sn).id or False)
            tx._wallet_write(vals)
            if tx.transaction_type == T_FSF and tx.amount < 0 and tx.order_id:
                tx._report_cod_failed_delivery(tx.order_id, ref_sn)
            tx.message_post(body=self.env._(
                'Marked as handled manually by %(user)s: %(reason)s',
                user=self.env.user.name, reason=reason))
        return True

    def action_reopen(self):
        self._check_manager()
        for tx in self._wallet_action_scope():
            tx._lock_tx()
            if tx.state != 'skipped' or tx.skip_reason != 'manual':
                raise UserError(self.env._('Only a transaction handled manually can be reopened.'))
            tx._wallet_write({
                'state': 'new', 'skip_reason': False, 'manual_move_id': False,
                'review_kind': False, 'review_reason': False,
            })
            tx.message_post(body=self.env._('Reopened by %s.', self.env.user.name))
        return True

    def action_open_reason_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'res_model': 'omni.shopee.wallet.reason.wizard',
            'view_mode': 'form', 'target': 'new',
            'context': {
                'default_wallet_tx_id': self.id,
                'default_action': self.env.context.get('reason_action'),
            },
        }
