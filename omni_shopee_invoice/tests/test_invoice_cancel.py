# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,too-many-public-methods
# pylint: disable=import-error,no-name-in-module,too-many-locals,too-many-statements,no-member
"""Settlement cancellation: unwind, blockers, escrow cancel interplay."""

from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.sql_db import db_connect

from odoo.addons.queue_job.exception import RetryableJobError

from ..const import ADVISORY_CLASS
from ..models.omni_shopee_invoice_locked import internal_granted
from .common import ShopeeInvoiceCase


class TestInvoiceCancel(ShopeeInvoiceCase):

    def _settled(self, **case):
        confirm = case.pop('confirm', {})
        invoice, fees = self.billed_case(**case)
        self.settle(invoice, **confirm)
        self.assertEqual(invoice.state, 'settled', invoice.settle_error)
        return invoice, fees

    def _cancel(self, invoice, reason='wrong figures', user=None):
        return invoice.with_user(user or self.manager).action_cancel_settlement(reason)

    def _hand_debit(self, amount):
        """A fresh posted entry on the clearing account, to reconcile something by hand."""
        move = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.misc_journal.id, 'date': '2026-10-06',
            'line_ids': [Command.create({'account_id': self.clearing.id, 'partner_id': self.shopee_partner.id,
                                         'balance': amount}),
                         Command.create({'account_id': self.counter.id, 'balance': -amount})]})
        move.action_post()
        return move.line_ids.filtered(lambda line: line.account_id == self.clearing)

    # -- the outcome ----------------------------------------------------------------------------------
    def test_cancel_returns_everything_to_the_state_before_the_settlement(self):
        invoice, fees = self._settled()
        bill = invoice.bill_id
        self._cancel(invoice)
        settlement = invoice.settlement_ids
        self.assertEqual((invoice.state, invoice.bill_id.id), ('draft', False))
        self.assertEqual(bill.state, 'cancel')
        self.assertEqual((settlement.cancelled_by, settlement.cancel_reason), (self.manager, 'wrong figures'))
        self.assertTrue(settlement.cancelled_at)
        self.assertEqual(len(settlement.move_line_ids), 4)                   # kept for history
        for fee in fees:
            self.assertFalse(fee.move_line_id.matched_debit_ids | fee.move_line_id.matched_credit_ids)
        self.assertEqual(len(invoice._candidate_lines()), 3)                 # the lines are candidates again

    def test_cancel_also_cancels_the_refund_and_the_variance_entries(self):
        invoice, _fees = self._settled(commission=1180000, listed=(1180000, 324000, 216000), refunds=((0, 100000),),
                                       transaction=216000 - 5)
        settlement = invoice.settlement_ids
        refund, writeoff = settlement.refund_move_id, settlement.writeoff_move_id
        self.assertEqual((refund.state, writeoff.state), ('posted', 'posted'))
        self._cancel(invoice)
        self.assertEqual((refund.state, writeoff.state), ('cancel', 'cancel'))
        for move in (refund, writeoff):
            self.assertFalse(move.line_ids.matched_debit_ids | move.line_ids.matched_credit_ids)

    def test_the_invoice_can_be_settled_again_and_the_old_settlement_is_kept(self):
        invoice, _fees = self._settled(commission=1180000, listed=(1180000, 324000, 216000), refunds=((0, 100000),))
        self._cancel(invoice)
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice)
        self.assertEqual(invoice.state, 'settled')
        in_force = invoice.settlement_ids.filtered(lambda item: not item.cancelled_at)
        self.assertEqual((len(invoice.settlement_ids), len(in_force)), (2, 1))
        own_refunds = [('journal_id', '=', self.misc_journal.id), ('ref', 'like', 'Shopee fee refund')]
        self.assertEqual(self.env['account.move'].search_count(own_refunds + [('state', '=', 'posted')]), 1)

    def test_cancel_a_carry_over_with_untouched_lines(self):
        fees = [self.make_fee('commission', 1000) for _index in range(3)]
        invoice = self.make_invoice(rows=[(fee.escrow_id.order_sn, 'commission', 360) for fee in fees])
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice, ack=True)
        self.assertTrue([fee for fee in fees if not (fee.move_line_id.matched_debit_ids
                                                     | fee.move_line_id.matched_credit_ids)])
        self._cancel(invoice)
        self.assertEqual(invoice.state, 'draft')
        self.assertEqual(len(invoice._candidate_lines()), 3)

    # -- who and when ----------------------------------------------------------------------------------
    def test_rights_reason_and_state(self):
        invoice, _fees = self._settled()
        with self.assertRaises(AccessError):
            self._cancel(invoice, user=self.accountant)
        with self.assertRaises(UserError):
            self._cancel(invoice, reason='  ')
        self.assertEqual(invoice.state, 'settled')
        self._cancel(invoice)
        with self.assertRaises(UserError):
            self._cancel(invoice)                                           # no longer settled
        settling = self.make_invoice(number='1000002')
        settling._sudo_internal().write({'state': 'settling'})
        with self.assertRaises(UserError):
            self._cancel(settling)

    # -- foreign partials on any line of any document that would be cancelled --------------------------
    def test_a_credit_left_open_and_reconciled_by_hand_blocks_the_cancel(self):
        fee = self.make_fee('commission', 1080000)
        invoice = self.make_invoice(rows=[(fee.escrow_id.order_sn, 'commission', 1180000),
                                          (fee.escrow_id.order_sn, 'commission', -100000)])
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice, ack=True)
        settlement = invoice.settlement_ids
        payable = invoice.bill_id.line_ids.filtered(lambda line: line.display_type == 'payment_term')
        refund_credit = settlement.refund_move_id.line_ids.filtered(lambda line: line.account_id == self.clearing)
        open_credit = (payable | refund_credit).filtered(lambda line: not line.reconciled)[:1]
        self.assertTrue(open_credit)
        hand = self._hand_debit(-open_credit.amount_residual)
        (open_credit | hand).reconcile()
        foreign = hand.matched_credit_ids
        self.assertTrue(foreign)
        with self.assertRaises(UserError) as ctx:
            self._cancel(invoice)
        self.assertIn('reconciled with another document', str(ctx.exception))
        self.assertTrue(foreign.exists())                                    # the hand reconciliation is untouched
        self.assertEqual(invoice.state, 'settled')

    def test_an_untouched_refund_credit_reconciled_by_hand_blocks_the_cancel(self):
        invoice, _fees = self._settled(commission=1180000, listed=(1180000, 324000, 216000), refunds=((0, 100000),))
        settlement = invoice.settlement_ids
        refund_credit = settlement.refund_move_id.line_ids.filtered(lambda line: line.account_id == self.clearing)
        own = settlement.partial_ids
        refund_partials = own.filtered(
            lambda partial: refund_credit in (partial.debit_move_id | partial.credit_move_id))
        invoice._internal(refund_partials).unlink()
        settlement._sudo_internal().write({
            'partial_ids': [Command.set(own.exists().ids)],
            'partial_snapshot': [{'id': partial.id} for partial in own.exists()],
            'move_line_ids': [Command.unlink(refund_credit.id)]})
        self.assertNotIn(refund_credit, settlement.move_line_ids)
        hand = self._hand_debit(100000)
        (refund_credit | hand).reconcile()                                   # ...and the accountant used it elsewhere
        with self.assertRaises(UserError):
            self._cancel(invoice)
        self.assertTrue(hand.matched_credit_ids.exists())

    def test_a_paid_bill_cannot_be_cancelled_away(self):
        invoice, _fees = self._settled(transaction=100000, confirm={'ack': True})
        payable = invoice.bill_id.line_ids.filtered(lambda line: line.display_type == 'payment_term')
        self.assertEqual(payable.amount_residual, -116000)
        (payable | self._hand_debit(116000)).reconcile()
        with self.assertRaises(UserError) as ctx:
            self._cancel(invoice)
        self.assertIn('reconciled', str(ctx.exception))
        self.assertEqual(invoice.state, 'settled')

    def test_a_leftover_fee_line_reconciled_by_hand_blocks_the_cancel(self):
        fees = [self.make_fee('commission', 1000) for _index in range(3)]
        invoice = self.make_invoice(rows=[(fee.escrow_id.order_sn, 'commission', 360) for fee in fees])
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice, ack=True)
        touched = [fee for fee in fees if fee.move_line_id in invoice.settlement_ids.move_line_ids
                   and not fee.move_line_id.reconciled]
        self.assertTrue(touched, 'the leftover of a touched line (carry_over) is expected')
        self.reconcile_partly(touched[0], 1)
        with self.assertRaises(UserError):
            self._cancel(invoice)

    def test_an_untouched_candidate_reconciled_elsewhere_does_not_block(self):
        fees = [self.make_fee('commission', 1000) for _index in range(3)]
        invoice = self.make_invoice(rows=[(fee.escrow_id.order_sn, 'commission', 360) for fee in fees])
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice, ack=True)
        untouched = [fee for fee in fees if fee.move_line_id not in invoice.settlement_ids.move_line_ids]
        self.assertTrue(untouched)
        self.reconcile_partly(untouched[0], 1000)                           # not owned by the settlement
        self._cancel(invoice)
        self.assertEqual(invoice.state, 'draft')

    def test_a_partial_removed_by_hand_blocks_the_cancel(self):
        invoice, _fees = self._settled()
        invoice._internal(invoice.settlement_ids.partial_ids[:1]).unlink()
        with self.assertRaises(UserError) as ctx:
            self._cancel(invoice)
        self.assertIn('removed by hand', str(ctx.exception))

    def test_a_partial_changed_behind_the_orm_blocks_the_cancel(self):
        invoice, _fees = self._settled()
        partial = invoice.settlement_ids.partial_ids[:1]
        self.env.cr.execute('UPDATE account_partial_reconcile SET amount = amount - 1 WHERE id = %s', [partial.id])
        partial.invalidate_recordset(['amount'])
        with self.assertRaises(UserError) as ctx:
            self._cancel(invoice)
        self.assertIn('was changed', str(ctx.exception))
        self.assertEqual(invoice.state, 'settled')

    # -- locks -----------------------------------------------------------------------------------------
    def test_busy_advisory_lock_is_transient(self):
        model = type(self.env['omni.shopee.fee.invoice'])
        with patch.object(model, '_shopee_invoice_advisory_lock', lambda self: None):
            invoice, _fees = self._settled()
        other = db_connect(self.env.cr.dbname).cursor()
        try:
            other.execute('SELECT pg_advisory_xact_lock(%s, %s)', [ADVISORY_CLASS, self.shopee_store.id])
            with self.assertRaises(RetryableJobError):
                self.perform_job(invoice.with_user(self.manager).action_cancel_settlement, 'x')
            with self.assertRaises(UserError):
                invoice.with_user(self.manager).action_cancel_settlement('x')
            self.assertEqual(invoice.state, 'settled')
        finally:
            other.rollback()
            other.close()

    def test_only_the_escrows_of_touched_fee_lines_are_locked(self):
        fees = [self.make_fee('commission', 1000) for _index in range(3)]
        invoice = self.make_invoice(rows=[(fee.escrow_id.order_sn, 'commission', 360) for fee in fees])
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice, ack=True)
        touched_fees = [fee for fee in fees if fee.move_line_id in invoice.settlement_ids.move_line_ids]
        locked = []
        model = type(invoice)
        real = model._lock_owned_escrows

        def spy(this):
            locked.append(real(this))
            return locked[-1]

        with patch.object(model, '_lock_owned_escrows', spy):
            self._cancel(invoice)
        self.assertEqual(locked, [sorted(fee.escrow_id.id for fee in touched_fees)])

    def test_cancel_takes_every_lock_before_it_reads_the_settlement(self):
        invoice, _fees = self._settled()
        statements = []
        real_execute = self.env.cr.execute

        def spy(query, params=None, *args, **kwargs):  # pylint: disable=keyword-arg-before-vararg
            text = ' '.join(str(query).split())
            for key, marker in (('advisory', 'pg_try_advisory_xact_lock'),
                                ('invoice', 'FROM omni_shopee_fee_invoice WHERE id'),
                                ('escrows', 'FOR UPDATE OF escrow NOWAIT'),
                                ('read', 'FROM "omni_shopee_fee_invoice_settlement"'),
                                ('read', 'FROM "account_partial_reconcile"')):
                if marker in text:
                    statements.append(key)
            return real_execute(query, params, *args, **kwargs)

        with patch.object(self.env.cr, 'execute', side_effect=spy):
            self._cancel(invoice)
        order = [key for index, key in enumerate(statements) if key not in statements[:index]]
        self.assertEqual(order, ['advisory', 'invoice', 'escrows', 'read'])

    def test_the_internal_grant_is_taken_only_after_every_check_passed(self):
        invoice, _fees = self._settled()
        seen = []
        model = type(invoice)
        real_blockers, real_lock = model._cancel_blockers, model._lock_owned_escrows

        def blockers(this, settlement):
            seen.append(('blockers', internal_granted(this.env)))
            return real_blockers(this, settlement)

        def lock(this):
            seen.append(('locks', internal_granted(this.env)))
            return real_lock(this)

        with patch.object(model, '_cancel_blockers', blockers), patch.object(model, '_lock_owned_escrows', lock):
            self._cancel(invoice)
        self.assertEqual(seen, [('locks', False), ('blockers', False)])

    # -- escrow cancel interplay -----------------------------------------------------------------------
    def test_escrow_cancel_follows_the_ownership_of_the_settlement(self):
        escrows = {}
        for sn in ('SYN-ORDER-11', 'SYN-ORDER-16'):
            order = self.make_order(sn, self.invoice_amount(sn))
            self.invoice(order)
            escrows[sn] = self.sync(sn)
            self.assertEqual(escrows[sn].state, 'posted', escrows[sn].review_reason)
            self.assertEqual(escrows[sn].settlement_id.settlement_type, 'payment')
            self.assertTrue(escrows[sn].line_ids.move_line_id)
        invoice = self.make_invoice(rows=[(sn, 'commission', 13416) for sn in escrows])
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice, ack=True)
        self.assertEqual(invoice.state, 'settled')
        owned = invoice.settlement_ids.move_line_ids
        blocked = [sn for sn, escrow in escrows.items() if escrow.line_ids.move_line_id & owned]
        free = [sn for sn in escrows if sn not in blocked]
        self.assertEqual((len(blocked), len(free)), (1, 1))
        with self.assertRaises(UserError):
            escrows[blocked[0]].with_user(self.manager).action_cancel_settlement('try')
        escrows[free[0]].with_user(self.manager).action_cancel_settlement('try')
        self.assertEqual(escrows[free[0]].state, 'to_review')
        self._cancel(invoice)                                                 # now the other one can go too
        escrows[blocked[0]].with_user(self.manager).action_cancel_settlement('try')
        self.assertEqual(escrows[blocked[0]].state, 'to_review')

    def test_escrow_cancel_does_not_break_settlement_partial_guard(self):
        escrows = {}
        for sn in ('SYN-ORDER-11', 'SYN-ORDER-16'):
            order = self.make_order(sn, self.invoice_amount(sn))
            self.invoice(order)
            escrows[sn] = self.sync(sn)
        invoice = self.make_invoice(rows=[(sn, 'commission', 13416) for sn in escrows])
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice, ack=True)
        settlement = invoice.settlement_ids
        partials = settlement.partial_ids
        owned = settlement.move_line_ids
        free = [sn for sn, escrow in escrows.items() if not escrow.line_ids.move_line_id & owned]
        self.assertEqual(len(free), 1)
        escrows[free[0]].with_user(self.manager).action_cancel_settlement('try')
        self.assertEqual(settlement.partial_ids, partials)                    # the settlement is untouched
        with self.assertRaises(UserError):
            partials[:1].with_user(self.manager).unlink()                    # the guard still holds

    def test_escrow_cancel_is_blocked_by_data_even_with_a_forged_unfreeze_context(self):
        escrows = {}
        for sn in ('SYN-ORDER-11', 'SYN-ORDER-16'):
            order = self.make_order(sn, self.invoice_amount(sn))
            self.invoice(order)
            escrows[sn] = self.sync(sn)
        invoice = self.make_invoice(rows=[(sn, 'commission', 13416) for sn in escrows])
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice, ack=True)
        owned = invoice.settlement_ids.move_line_ids
        blocked = [escrow for escrow in escrows.values() if escrow.line_ids.move_line_id & owned][0]
        partials = invoice.settlement_ids.partial_ids
        for forged in (blocked.with_user(self.manager), blocked.sudo()):
            with self.assertRaises(UserError):
                forged.with_context(shopee_invoice_unfreeze=True).action_cancel_settlement('try')
        self.assertEqual((blocked.state, invoice.state, invoice.settlement_ids.partial_ids),
                         ('posted', 'settled', partials))

    def test_reconcile_type_escrow_has_no_fee_link_so_is_never_owned(self):
        order = self.make_order('ZERO2', 100000)
        self.invoice(order)
        return_so = self.make_return(order, 'RZERO2')
        return_so._create_invoices(final=True).action_post()
        escrow = self.sync('ZERO2', detail={'order_sn': 'ZERO2', 'return_order_sn_list': ['RZERO2'],
                                            'order_income': {'original_cost_of_goods_sold': 100000,
                                                             'seller_return_refund': -100000,
                                                             'escrow_amount': 0,
                                                             'escrow_amount_after_adjustment': 0}})
        self.assertEqual(escrow.settlement_type, 'reconcile')
        self.assertFalse(escrow.line_ids.move_line_id)                        # no fee link, so never owned

    # -- M1 -------------------------------------------------------------------------------------------
    def test_multi_company_manager_cancels_in_the_invoices_company(self):
        invoice, _fees = self._settled()
        seen = []
        real = type(invoice)._cancel_settlement_atomic

        def spy(this, reason):
            seen.append((this.env.company.id, this.company_id in this.env.companies, 'company_id' in this.env.context))
            return real(this, reason)

        with patch.object(type(invoice), '_cancel_settlement_atomic', spy):
            invoice.with_user(self.manager_ab).with_context(
                allowed_company_ids=[self.company_b.id, self.company.id],
                company_id=self.company_b.id).action_cancel_settlement('wrong figures')
        # the invoice's company, and queue_job's company_id key is dropped (L3)
        self.assertEqual(seen, [(self.company.id, True, False)])
        invoice.invalidate_recordset()
        self.assertEqual(invoice.state, 'draft')
        self.assertEqual(invoice.settlement_ids.cancelled_by, self.manager_ab)
