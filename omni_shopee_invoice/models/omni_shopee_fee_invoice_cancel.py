# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-function-docstring
"""Cancel a settlement: unwind its partials, entries and bill back to draft."""

import psycopg2.errors

from odoo import fields, models
from odoo.exceptions import UserError

# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.omni_shopee.exceptions import raise_transient_error

from .omni_shopee_fee_invoice_settle import BUSINESS_ERRORS


class ShopeeFeeInvoiceCancel(models.Model):
    """The settlement cancellation and its checks."""

    _inherit = 'omni.shopee.fee.invoice'  # pylint: disable=consider-merging-classes-inherited

    def _cancel_blockers(self, settlement):
        """Conditions checked after the locks (M1 of the cancellation): every line of every document the cancel
        will cancel is checked (``button_cancel`` drops every reconciliation of its lines), plus the touched fee
        lines. Ownership is read from ``partial_snapshot``, not from the M2M (L4)."""
        self.ensure_one()
        # sudo: read-only. An accounting manager can already read the settlement (ir.access.csv: r) and the cancel
        # tests pass without it; it is kept so the blockers see the real partials and lines whatever the actor's
        # rules on them. Nothing is written through this record.
        settlement = settlement.sudo()
        own = settlement.partial_ids.exists()
        if len(own) != len(settlement.partial_snapshot or []):
            return [self.env._('Part of the settlement reconciliation was removed by hand: manual handling is '
                               'required.')]
        current = {partial.id: {'debit_move_id': partial.debit_move_id.id, 'credit_move_id': partial.credit_move_id.id,
                                'amount': partial.amount} for partial in own}
        if any(snap.get(key) is not None and snap[key] != current.get(snap['id'], {}).get(key)
               for snap in settlement.partial_snapshot for key in ('debit_move_id', 'credit_move_id', 'amount')):
            return [self.env._('Part of the settlement reconciliation was changed since the settlement: manual '
                               'handling is required.')]
        documents = (settlement.bill_id | settlement.refund_move_id | settlement.writeoff_move_id).exists()
        checked = documents.line_ids | settlement.move_line_ids
        foreign = (checked.matched_debit_ids | checked.matched_credit_ids) - own
        if foreign:
            lines = (foreign.debit_move_id | foreign.credit_move_id) & checked
            return [self.env._('The bill, the refund entry, the variance entry or a settlement line was reconciled '
                               'with another document (%(lines)s): handle it manually before cancelling the '
                               'settlement.', lines=', '.join(lines.mapped('display_name')))]
        return []

    def _lock_owned_escrows(self):
        """Lock the escrows whose fee lines the settlement in force owns: one statement, ascending ``id``,
        ``NOWAIT``. The statement finds them itself, so no ORM read of the settlement happens before the locks.
        Returns the locked ids."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(
                    'SELECT escrow.id FROM omni_shopee_escrow escrow WHERE escrow.id IN ('
                    ' SELECT line.escrow_id FROM omni_shopee_escrow_line line'
                    ' JOIN shopee_fee_inv_settle_aml_rel own ON own.line_id = line.move_line_id'
                    ' JOIN omni_shopee_fee_invoice_settlement settlement ON settlement.id = own.settlement_id'
                    ' WHERE settlement.invoice_id = %s AND settlement.cancelled_at IS NULL)'
                    ' ORDER BY escrow.id FOR UPDATE OF escrow NOWAIT', [self.id])
                locked = [row[0] for row in self.env.cr.fetchall()]
        except psycopg2.errors.LockNotAvailable:
            self._raise_escrow_busy()
        self.env['omni.shopee.escrow'].invalidate_model()
        return locked

    def action_cancel_settlement(self, reason):
        """Cancel the settlement in force, in one transaction. Called by hand (a busy lock is a ``UserError``) or
        as a queue job (a busy lock or a serialization failure is a ``RetryableJobError``)."""
        self.ensure_one()
        self._check_job_actor()                      # first, outside the try: a lost right never cancels
        scoped = self._job_scoped()                  # M1 + L3
        try:
            with scoped.env.cr.savepoint():
                scoped._cancel_settlement_atomic(reason)
        except (psycopg2.errors.SerializationFailure, psycopg2.errors.DeadlockDetected) as ex:
            raise_transient_error(scoped.env, scoped.env._(
                'Data conflict while cancelling (%(error)s). Retrying.', error=type(ex).__name__), seconds=30)
        except BUSINESS_ERRORS as ex:
            scoped.env['omni.store']._omni_reraise_if_transient(ex)
            raise
        return True

    def _cancel_settlement_atomic(self, reason):
        """Locks, then reads, then unwinds (SA prep 2): advisory lock, invoice row, escrows by id, and only then
        the settlement, partials and lines. Everything runs in the caller's savepoint."""
        self.ensure_one()
        if not (reason or '').strip():
            raise UserError(self.env._('Enter a cancellation reason.'))
        self._shopee_invoice_advisory_lock()
        self._lock_invoice_row()
        if self.state != 'settled':
            raise UserError(self.env._('Invoice %(name)s is not settled.', name=self.name))
        self._lock_owned_escrows()
        self.env.invalidate_all()                    # lock first, read after: nothing read above is trusted
        settlement = self.settlement_ids.filtered(lambda item: not item.cancelled_at)
        if len(settlement) != 1:
            raise UserError(self.env._('Invoice %(name)s has %(count)s settlement(s) in force; exactly one is '
                                       'required.', name=self.name, count=len(settlement)))
        blockers = self._cancel_blockers(settlement)
        if blockers:
            raise UserError('\n'.join(blockers))
        # Unwind order (SA prep 4). The internal grant is taken only after every check above passed.
        inv = self._sudo_internal()  # the only grant, taken after the locks and every check
        settlement = inv.settlement_ids.filtered(lambda item: not item.cancelled_at)
        settlement.partial_ids.exists().unlink()
        for move in (settlement.writeoff_move_id, settlement.refund_move_id):
            if move:
                move.button_draft()
                move.button_cancel()
        bill = settlement.bill_id
        bill.button_draft()
        bill.button_cancel()
        inv._shopee_invoice_detach_bill()
        settlement.write({'cancelled_at': fields.Datetime.now(), 'cancelled_by': self.env.user.id,
                          'cancel_reason': reason})
        self.message_post(body=self.env._('Settlement cancelled by %(user)s: %(reason)s',
                                          user=self.env.user.name, reason=reason))
