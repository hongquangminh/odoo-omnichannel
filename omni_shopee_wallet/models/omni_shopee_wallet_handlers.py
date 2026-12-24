# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
# pylint: disable=consider-merging-classes-inherited
"""What each wallet transaction type does. Every document is created, posted and reconciled with the rights of the
user who runs the job: only the booking record and the transaction itself (read-only for users) are written by the
wallet's own narrow ``sudo()``."""
from datetime import timedelta
import logging

from odoo import models
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command

from ..const import ALERT_COD_FAILED_DELIVERY, T_FSF, T_WD_CREATED, WALLET_PAYMENT_STATES
from ..wallet_normalizer import extract_order_sn


_logger = logging.getLogger(__name__)


class OmniShopeeWalletTransaction(models.Model):
    """Handlers of the transaction types."""

    _inherit = 'omni.shopee.wallet.transaction'

    # -- booking helpers ---------------------------------------------------------------------------------
    def _post_wallet_entry(self, lines, ref=None):
        """Posted ``entry`` on the wallet journal, dated on the transaction's shop day, created by the caller.

        ``lines``: counterpart ``(account, signed amount in wallet currency, label)``; the wallet line on the
        journal's default account balances them (its company-currency balance is the exact negative of the
        counterpart balances, so rounding never unbalances the entry).
        """
        self.ensure_one()
        settings = self.store_id._shopee_payment_settings()
        journal, partner = settings['wallet_journal'], settings['vendor_partner']
        company, currency = self.company_id, self.currency_id
        counterparts = [{
            'name': label, 'account_id': account.id, 'partner_id': partner.id, 'currency_id': currency.id,
            'amount_currency': amount,
            'balance': currency._convert(amount, company.currency_id, company, self.local_date),
        } for account, amount, label in lines]
        wallet_line = {
            'name': lines[0][2], 'account_id': journal.default_account_id.id, 'partner_id': partner.id,
            'currency_id': currency.id,
            'amount_currency': -sum(vals['amount_currency'] for vals in counterparts),
            'balance': -sum(vals['balance'] for vals in counterparts),
        }
        move = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': journal.id, 'date': self.local_date,
            'ref': ref or self.transaction_id,
            'line_ids': [Command.create(vals) for vals in [wallet_line] + counterparts],
        })
        move.action_post()
        return move

    def _book(self, kind, move=None, payment=None, partials=None, extra=None):
        """Record the booking and move the transaction to ``booked`` in one write."""
        self.ensure_one()
        partials = partials or self.env['account.partial.reconcile']
        # sudo: bookings are read-only for users; the caller checked the group and holds the transaction's lock.
        booking = self.env['omni.shopee.wallet.booking'].sudo().create({
            'wallet_tx_id': self.id, 'kind': kind, 'posted_by': self.env.uid,
            'move_id': move.id if move else False, 'payment_id': payment.id if payment else False,
            'partial_ids': [Command.set(partials.ids)],
            'partial_snapshot': self.env['omni.shopee.escrow']._partial_snapshot(partials),
        })
        self._wallet_write({'state': 'booked', 'booking_id': booking.id, 'review_kind': False,
                            'review_reason': False, **(extra or {})})
        return booking

    def _shopee_wait_for_cutover_order(self, order, cutoff):
        if cutoff and not order:
            self._wait_or_review('scope_unknown', self.env._(
                'The wallet transaction has no matching Shopee order in Odoo.'))
            return True
        return False

    # -- escrow transactions -----------------------------------------------------------------------------
    def _handle_escrow(self):
        """ESCROW_VERIFIED_ADD/MINUS: matched to the escrow payment; booked only to the suspense account."""
        escrow = self._find_escrow()
        lock = self._lock_chain(escrow)
        if self.state != 'new':
            return
        cutoff = self.store_id._shopee_wallet_settings()['order_cutoff']
        if cutoff and self._shopee_wait_for_cutover_order(self._rr_order(escrow), cutoff):
            return
        if not escrow:
            self._wait_or_review('no_escrow', self.env._('The escrow of order %s is not available yet.',
                                                         self.order_sn))
        elif escrow.state == 'posted':
            self._match_escrow(escrow)
        elif escrow.state == 'skipped' and (escrow.skip_reason == 'cancelled_empty' or (
                not cutoff and escrow.skip_reason == 'no_order' and self._wait_expired())):
            problem = self._wallet_config_problem()
            if problem:
                self._to_review('config', problem)
            else:
                self._book_suspense(lock, escrow)
        elif escrow.state == 'skipped' and escrow.skip_reason == 'no_order':
            if cutoff:
                self._wait_or_review('no_escrow', self.env._('The escrow of order %s is not available yet.',
                                                             self.order_sn))
            return  # reopened by the order-less escrow reopen cron stage
        elif escrow.state == 'skipped':
            self._to_review('escrow_review', self.env._(
                'The escrow was marked as handled manually: check whether accounting already booked this amount '
                'before booking it to the suspense account.'))
        elif escrow.state == 'to_review':
            self._to_review('escrow_review', self.env._('The escrow needs review: %s', escrow.review_reason or ''))
        else:
            self._wait_or_review('no_escrow', self.env._('The escrow of order %s is not reconciled yet.',
                                                         escrow.order_sn))

    def _match_escrow(self, escrow):
        """Match to the escrow payment. The only place that looks at the payment state."""
        payment = escrow.payment_id
        if not payment or payment.state not in WALLET_PAYMENT_STATES:
            self._to_review('amount_mismatch', self.env._(
                'The escrow has no usable payment (its amount is zero, or the payment was cancelled) while the '
                'wallet has money.'))
            return
        signed = payment.amount if payment.payment_type == 'inbound' else -payment.amount
        if payment.currency_id != self.currency_id or self.currency_id.compare_amounts(signed, self.amount):
            self._to_review('amount_mismatch', self.env._(
                'Wallet %(wallet)s %(wc)s, escrow payment %(pay)s %(pc)s.', wallet=self.amount,
                wc=self.currency_id.name, pay=signed, pc=payment.currency_id.name))
            return
        if self.search_count([
            ('state', '=', 'matched'), ('payment_id', '=', payment.id), ('id', '!=', self.id),
        ], limit=1):
            self._to_review('amount_mismatch', self.env._(
                'Payment %s is already matched to another wallet transaction.', payment.display_name))
            return
        # sudo: accountants may lack sale.order read ACL; copy only the linked order_id from escrow.
        self._wallet_write({'state': 'matched', 'escrow_id': escrow.id, 'payment_id': payment.id,
                            'order_id': escrow.sudo().order_id.id, 'review_kind': False, 'review_reason': False})

    # -- suspense ----------------------------------------------------------------------------------------
    def _book_suspense(self, lock, escrow):
        """The wallet money goes to the suspense account; the escrow payment is then blocked for the order.
        Callers hold the locks of ``_lock_chain`` and checked the configuration."""
        self.ensure_one()
        if escrow and escrow.payment_id and escrow.payment_id.state != 'canceled':
            raise UserError(self.env._('Escrow %s already has a payment: it cannot be booked to suspense.',
                                       escrow.order_sn))
        label = self.env._('%(sn)s: waiting for handling (%(type)s)', sn=self.order_sn or self.transaction_id,
                           type=self.transaction_type)
        move = self._post_wallet_entry([(self.store_id._shopee_wallet_settings()['suspense_account'],
                                         -self.amount, label)])
        self._book('suspense', move=move, extra={'suspense': True, 'escrow_id': escrow.id if escrow else False})
        if lock:
            # sudo: accountants have no access to the order lock; the pointer is written under the lock we hold.
            lock.sudo().write({'suspense_tx_id': self.id})

    # -- refunds after release ---------------------------------------------------------------------------
    def _rr_order(self, escrow):
        """The order of the transaction. The recordset is elevated on purpose: callers only read ids and invoice
        links from it, and bring the documents back to the caller's own env before using them."""
        # sudo: accountants may not read sale orders (the escrow's order link and the external mapping).
        order = escrow.sudo().order_id if escrow else self.env['sale.order']
        if order or not self.order_sn:
            return order
        # sudo: same reason, read-only lookup of the mapped order.
        return self.env['sale.order'].sudo()._omni_from_external(self.store_id, self.order_sn, raise_error=False)

    def _open_refunds(self, escrow, order=None):
        """Open posted credit notes of the order, including those of its return orders."""
        if order is None:
            order = self._rr_order(escrow)
        # Back to the caller's env before any read, post or reconcile: nothing downstream may run as superuser.
        moves = (order.invoice_ids | order.omni_return_order_ids.invoice_ids).with_env(self.env)
        refunds = moves.filtered(lambda move: move.move_type == 'out_refund' and move.state == 'posted')
        return refunds.filtered(lambda move: not move.currency_id.is_zero(move.amount_residual))

    def _handle_rr(self):
        """ADJUSTMENT_FOR_RR_AFTER_ESCROW_VERIFIED: pay the single open credit note when Shopee took exactly its
        residual (equal by currency rounding, no tolerance: a payment without write-off would leave any difference
        open). Everything else goes to review."""
        escrow = self._find_escrow()
        self._lock_chain(escrow)
        if self.state != 'new':
            return
        order = self._rr_order(escrow)
        if self._shopee_wait_for_cutover_order(order, self.store_id._shopee_wallet_settings()['order_cutoff']):
            return
        refunds = self._open_refunds(escrow, order=order)
        if not refunds:
            self._wait_or_review('credit_note', self.env._('Order %s has no open credit note yet.', self.order_sn))
            return
        if len(refunds) > 1:
            self._to_review('credit_note', self.env._(
                'The order has %(count)s open credit notes (%(names)s): handle them manually.',
                count=len(refunds), names=', '.join(refunds.mapped('name'))))
            return
        if self.amount > 0:
            self._to_review('credit_note',
                            self.env._('Shopee added money for a refund adjustment: handle it manually.'))
            return
        amount = abs(self.amount)
        if (refunds.currency_id != self.currency_id
                or self.currency_id.compare_amounts(refunds.amount_residual, amount)):
            self._to_review('credit_note', self.env._(
                'Credit note %(cn)s has %(res)s %(cc)s open, Shopee deducted %(amt)s %(wc)s: use "Close credit note '
                'with difference" if that is right.', cn=refunds.name, res=refunds.amount_residual,
                cc=refunds.currency_id.name, amt=amount, wc=self.currency_id.name))
            return
        problem = self._wallet_config_problem()
        if problem:
            self._to_review('config', problem)
        else:
            self._close_credit_note(refunds, escrow, 0.0, 'credit_note')

    def _close_credit_note(self, refund, escrow, write_off, kind):
        """Outbound payment of the wallet amount to the credit note's customer, reconciled with it; ``write_off``
        (wallet amount minus residual) goes to the Shopee adjustment account."""
        self.ensure_one()
        settings = self.store_id._shopee_payment_settings()
        journal = settings['wallet_journal']
        company, currency = self.company_id, self.currency_id
        write_offs = []
        if not currency.is_zero(write_off):
            write_offs.append({
                'name': self.env._('%s difference of a refund after reconciliation',
                                   self.order_sn or self.transaction_id),
                'account_id': settings['adjustment_account'].id,
                'partner_id': settings['vendor_partner'].id,
                'currency_id': currency.id,
                'amount_currency': write_off,
                'balance': currency._convert(write_off, company.currency_id, company, self.local_date),
            })
        payment = self.env['account.payment'].create({
            'payment_type': 'outbound',
            'partner_type': 'customer',
            'partner_id': refund.commercial_partner_id.id,
            'amount': abs(self.amount),
            'currency_id': currency.id,
            'journal_id': journal.id,
            'payment_method_line_id': journal.outbound_payment_method_line_ids[:1].id,
            'date': self.local_date,
            'memo': self.order_sn or self.transaction_id,
            'write_off_line_vals': write_offs,
        })
        payment.action_post()
        receivable = payment.move_id.line_ids.filtered(
            lambda line: line.account_id.account_type == 'asset_receivable')
        refund_lines = refund.line_ids.filtered(
            lambda line: line.account_id.account_type == 'asset_receivable' and not line.reconciled)
        lines = receivable | refund_lines
        created = self.env['omni.shopee.escrow']._reconcile_capturing(lines)
        lines.invalidate_recordset(['reconciled', 'amount_residual', 'amount_residual_currency'])
        if not created or lines.filtered(lambda line: not line.reconciled):
            raise UserError(self.env._('The credit note %s could not be closed completely.', refund.name))
        self._book(kind, payment=payment, partials=created, extra={
            'reconciled_move_ids': [Command.link(refund.id)], 'escrow_id': escrow.id if escrow else False,
            'order_id': self._rr_order(escrow).id or False})
        if escrow:
            escrow._check_post_release_return()  # closes the flag and its activity when nothing is open

    # -- wallet-level fees and credits -------------------------------------------------------------------
    def _entry_order_sn(self):
        return self.order_sn or extract_order_sn(self.reason, self.description)

    def _entry_order(self, ref_sn):
        order = self.env['sale.order']
        if not ref_sn:
            return order
        # sudo: accountants may not read sale orders; only the id of the mapped order is kept.
        return order.sudo()._omni_from_external(self.store_id, ref_sn, raise_error=False)

    def _handle_entry(self):
        """FSF, positive adjustment and return compensation: an entry on the type's account (clearing by default).
        When cutover applies, the order must be in this store's Odoo database. The code is resolved before the
        order lock is taken, so the lock is on the code the order lookup
        (and the order import, ``_omni_create_mapping``) uses, also when it comes from the free text only."""
        ref_sn = self._entry_order_sn()
        self._lock_chain(order_sn=ref_sn)
        if self.state != 'new':
            return
        order = self._entry_order(ref_sn)
        if self._shopee_wait_for_cutover_order(order, self.store_id._shopee_wallet_settings()['order_cutoff']):
            return
        problem = self._wallet_config_problem()
        if problem:
            self._to_review('config', problem)
            return
        label = ' - '.join(part for part in (ref_sn, self.description or self.reason or self.transaction_type)
                           if part)
        move = self._post_wallet_entry(
            [(self.store_id._shopee_wallet_type_account(self.transaction_type), -self.amount, label)])
        self._book('entry', move=move, extra={'ref_order_sn': ref_sn or False, 'order_id': order.id or False})
        if self.transaction_type == T_FSF and order:
            self._report_cod_failed_delivery(order, ref_sn)

    def _report_cod_failed_delivery(self, order, order_sn, sudo_alert=False):
        """A failed-delivery fee on a COD order: its COD is lost. The payment module owns the status (called
        into, never read back); the alert sits on this transaction, which accountants can read, so no store
        read is needed. ``sudo_alert``: the caller is the order sync, not an accountant: the transaction is
        judged by the alert's own recipient rules instead of the sync user's rights."""
        self.ensure_one()
        # sudo order: the payment module's public method writes only the status, whoever runs the job.
        cod_orders = order._omni_set_cod_status('failed_loss', reason=self.env._(
            'Failed delivery: Shopee deducted a failed-delivery shipping fee (wallet transaction %s). '
            'Check the returned goods and the cash on delivery that was not collected.', self.transaction_id))
        if not cod_orders:
            return
        alerts = self.env['omni.shopee.wallet.alert']
        tx = self
        if sudo_alert:
            # sudo: order sync user lacks wallet read ACL; recipients are validated by the alert helper.
            alerts = alerts.sudo()
            # sudo: order sync user lacks wallet read ACL; pass elevated tx only to validated alert helper.
            tx = self.sudo()
        try:
            alerts._notify(
                tx, ALERT_COD_FAILED_DELIVERY, self.env._('COD failed delivery: %s', order_sn or order.name),
                self.env._(
                    'Order %(order)s was a cash on delivery order and Shopee deducted a failed-delivery shipping '
                    'fee of %(amount)s %(currency)s. Check the returned goods and the uncollected COD.',
                    order=order_sn or order.name, amount=abs(self.amount), currency=self.currency_id.name))
        except AccessError:
            # The booking stands; an actor outside the company of the record cannot raise its alert.
            _logger.warning('COD failed-delivery alert not raised for wallet transaction %s: access refused',
                            self.id)

    # -- withdrawals -------------------------------------------------------------------------------------
    def _shopee_withdrawal_may_include_old_funds(self):
        """Keep the opening balance and any unclassified incoming amounts in scope for review."""
        opening = self.store_id._shopee_wallet_state().opening_balance
        if self.currency_id.compare_amounts(opening, 0.0) > 0:
            return True
        return bool(self.search_count([
            ('store_id', '=', self.store_id.id), ('pre_start', '=', False), ('amount', '>', 0),
            '|', ('create_time', '<', self.create_time),
            '&', ('create_time', '=', self.create_time), ('sequence_key', '<', self.sequence_key),
            '|', ('state', 'not in', ('booked', 'matched')), ('order_id', '=', False),
        ], limit=1))

    def _handle_withdrawal_created(self):
        """Dr Liquidity Transfer / Cr wallet for ``|amount|``; the bank side is reconciled by the accountant with
        Odoo's internal transfer reconciliation. An optional fee line only when enabled."""
        self._lock_tx()
        if self.state != 'new':
            return
        settings = self.store_id._shopee_wallet_settings()
        if settings['order_cutoff'] and self._shopee_withdrawal_may_include_old_funds():
            self._to_review('withdrawal_mixed', self.env._(
                'Review this withdrawal manually because it may include funds from before the order cutoff.'))
            return
        problem = self._wallet_config_problem()
        if problem:
            self._to_review('config', problem)
            return
        transfer = settings['transfer_account']
        ref = self.withdrawal_id or self.transaction_id
        label = self.env._('Shopee wallet withdrawal %s', ref)
        lines = [(transfer, -self.amount, label)]
        fee = self.transaction_fee
        if settings['withdrawal_fee_enabled'] and fee > 0:
            fee_label = self.env._('Withdrawal fee %s', ref)
            lines += [(settings['withdrawal_fee_account'], fee, fee_label), (transfer, -fee, fee_label)]
        move = self._post_wallet_entry(lines, ref=f'{self.transaction_id} / {ref}')
        self._book('withdrawal', move=move)

    def _handle_withdrawal_completed(self):
        """WITHDRAWAL_COMPLETED (amount 0): no entry; marks its WITHDRAWAL_CREATED as completed."""
        created = self.browse()
        if self.withdrawal_id:
            created = self.search([('store_id', '=', self.store_id.id), ('transaction_type', '=', T_WD_CREATED),
                                   ('withdrawal_id', '=', self.withdrawal_id)], limit=1)
        (self | created)._lock_tx()
        if self.state != 'new':
            return
        if not self.currency_id.is_zero(self.amount):
            self._to_review('amount_mismatch', self.env._('A completed withdrawal must have a zero amount.'))
            return
        if not created:
            cutoff = self.store_id._shopee_wallet_settings()['order_cutoff']
            if cutoff and self.withdrawal_id:
                cutoff_day = self.store_id._shopee_local_date(cutoff)
                if cutoff_day <= self.local_date < cutoff_day + timedelta(days=14):
                    self._wallet_write({'state': 'skipped', 'skip_reason': 'no_action'})
                    return
            self._to_review('other', self.env._('The transaction that created withdrawal %s was not found.',
                                                self.withdrawal_id or '-'))
            return
        created._wallet_write({'withdrawal_completed': True})
        self._wallet_write({'state': 'matched', 'related_tx_id': created.id})
