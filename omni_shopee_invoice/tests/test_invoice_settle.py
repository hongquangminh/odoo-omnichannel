# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,too-many-public-methods
# pylint: disable=import-error,no-name-in-module,too-many-locals,too-many-statements,no-member
"""Atomic settlement: refund and variance entries, Checks A and B, two jobs at once."""

from contextlib import closing, contextmanager
from unittest.mock import patch

from odoo import SUPERUSER_ID, api
from odoo.exceptions import UserError
from odoo.fields import Command
from odoo.sql_db import db_connect
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import html2plaintext, mute_logger

from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job

from odoo.addons.omni_core.tests.common import create_store_without_default_products

from ..const import ADVISORY_CLASS
from .common import BUYER_VAT, SELLER_VAT, ShopeeInvoiceCase, mark_fixture_escrows_posted, unlink_stores_with_actions
from .invoice_fixtures import build_invoice_xml
from .itemised_fixtures import build_itemised_xlsx


class TestInvoiceSettle(ShopeeInvoiceCase):

    def _payable(self, bill):
        return bill.line_ids.filtered(lambda line: line.display_type == 'payment_term')

    def _writeoff_lines(self, settlement):
        return {line.account_id: (line.debit, line.credit) for line in settlement.writeoff_move_id.line_ids}

    def _participating(self, invoice):
        settlement = invoice.settlement_ids.filtered(lambda item: not item.cancelled_at)
        refund_credits = settlement.refund_move_id.line_ids.filtered(lambda line: line.account_id == self.clearing)
        return settlement, refund_credits

    def _entries(self):
        return self.env['account.move'].search_count([])

    # -- the outcomes of the decision table ------------------------------------------------------------
    def test_exact_settlement_reconciles_everything(self):
        invoice, fees = self.billed_case()
        self.settle(invoice)
        bill = invoice.bill_id
        settlement = invoice.settlement_ids
        self.assertEqual(invoice.state, 'settled')
        self.assertEqual((bill.state, bill.amount_residual), ('posted', 0))
        self.assertTrue(all(fee.move_line_id.reconciled for fee in fees))
        self.assertEqual((len(settlement), settlement.resolution, settlement.residual_amount), (1, 'none', 0))
        self.assertEqual(settlement.move_line_ids, self.env['account.move.line'].browse(
            [fee.move_line_id.id for fee in fees]) | self._payable(bill))
        self.assertEqual(len(settlement.partial_ids), len(settlement.partial_snapshot))
        self.assertFalse(settlement.writeoff_move_id | settlement.refund_move_id)    # R = 0: no refund entry
        self.assertEqual(settlement.posted_by, self.manager)
        self.assertEqual(settlement.candidate_digest, invoice.confirmed_lines_digest)
        with self.assertRaises(UserError):
            bill.button_draft()                                              # the guards now hold the bill

    def test_september_shaped_invoice_books_the_refunds_and_settles_with_v_zero(self):
        # Review focus 2: an order with a fee and its refund in the same list, an order on two fee types, and a
        # refund-only order whose fee is not on the books (released before the escrow start, spec §5.2)
        fee_a = self.make_fee('commission', 1000000)
        fee_b = self.make_fee('commission', 180000, state='ready')
        service_b = self.make_fee('service', 324000, escrow=fee_b.escrow_id)
        rows = self.rows_of(fee_a, fee_b, service_b)
        rows.append((fee_a.escrow_id.order_sn, 'commission', -100000, '28/09/2026'))
        rows.append(('P9OLDORDER', 'service', -50000, '20/09/2026'))
        invoice = self.make_invoice(rows=rows)              # commission 1,080,000 · service 274,000
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice)
        settlement, refund_credits = self._participating(invoice)
        self.assertEqual((invoice.state, settlement.resolution, settlement.variance_total, settlement.refund_total),
                         ('settled', 'none', 0, 150000))
        refund = settlement.refund_move_id
        self.assertEqual((refund.state, refund.journal_id, refund.date),
                         ('posted', self.misc_journal, invoice.accounting_date))
        self.assertEqual(sorted(refund_credits.mapped('name')), sorted([
            f'{fee_a.escrow_id.order_sn} refund of Fixed Commission Fee', 'P9OLDORDER refund of Service Fee']))
        self.assertEqual(sorted(refund_credits.mapped('credit')), [50000, 100000])
        self.assertEqual(set(refund_credits.partner_id.ids), {self.shopee_partner.id})
        debit = refund.line_ids - refund_credits
        self.assertEqual((debit.account_id, debit.debit), (self.adjust, 150000))  # default: the adjustment account
        self.assertTrue(all(line.reconciled for line in refund_credits | self._payable(invoice.bill_id)))
        self.assertTrue(all(fee.move_line_id.reconciled for fee in (fee_a, fee_b, service_b)))

    def test_the_configured_refund_account_takes_the_debit(self):
        self.shopee_store.shopee_invoice_refund_account_id = self.refund_account
        invoice, _fees = self.billed_case(commission=1180000, listed=(1180000, 324000, 216000), refunds=((0, 100000),))
        self.settle(invoice)
        refund = invoice.settlement_ids.refund_move_id
        self.assertEqual(refund.line_ids.filtered(lambda line: line.debit).account_id, self.refund_account)

    def test_a_refund_only_order_whose_fee_was_settled_on_an_earlier_invoice(self):
        first, fees = self.billed_case()
        self.settle(first)
        later = self.make_fee('commission', 1180000)
        rows = [(later.escrow_id.order_sn, 'commission', 1180000),
                (fees[0].escrow_id.order_sn, 'commission', -100000, '05/10/2026')]
        second = self.make_invoice(rows=rows, number='1000002', month='10/2026')
        second.with_user(self.accountant).action_create_bill()
        refund_only = second.item_ids.filtered(lambda item: item.order_sn == fees[0].escrow_id.order_sn)
        self.assertEqual(refund_only.status, 'refund_only')
        self.settle(second)
        settlement, refund_credits = self._participating(second)
        self.assertEqual((second.state, settlement.resolution, settlement.variance_total), ('settled', 'none', 0))
        self.assertEqual(len(refund_credits), 1)
        self.assertNotIn(fees[0].move_line_id, settlement.move_line_ids)    # the old fee line belongs to `first`

    def test_carry_over_when_the_invoice_is_larger_leaves_a_credit_on_the_bill_or_the_refund_entry(self):
        # M1 shape: D = 1,080,000, B = 1,180,000, R = 100,000, G = 1,080,000 => V = +100,000
        fee = self.make_fee('commission', 1080000)
        rows = [(fee.escrow_id.order_sn, 'commission', 1180000), (fee.escrow_id.order_sn, 'commission', -100000)]
        invoice = self.make_invoice(rows=rows)
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice, ack=True)                                        # carry_over is the default
        settlement, refund_credits = self._participating(invoice)
        payable = self._payable(invoice.bill_id)
        credit_lines = payable | refund_credits
        self.assertEqual((invoice.state, settlement.resolution, settlement.residual_amount),
                         ('settled', 'carry_over', -100000))
        self.assertEqual(sum(credit_lines.mapped('amount_residual')), -100000)  # Check A: −V, on the credit side
        self.assertTrue(all(line.amount_residual <= 0 for line in credit_lines))
        self.assertTrue(fee.move_line_id.reconciled)
        self.assertFalse(settlement.writeoff_move_id)                        # nothing booked: the balance stays put

    def test_carry_over_when_the_invoice_is_smaller_leaves_untouched_lines_that_stay_candidates(self):
        fees = [self.make_fee('commission', 1000) for _index in range(3)]  # D = 3,000; listed 360 each: G = 1,080
        rows = [(fee.escrow_id.order_sn, 'commission', 360) for fee in fees]
        invoice = self.make_invoice(rows=rows)
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice, ack=True)
        settlement = invoice.settlement_ids
        items = [fee.move_line_id for fee in fees]
        self.assertEqual((invoice.state, settlement.resolution, settlement.residual_amount),
                         ('settled', 'carry_over', 1920))
        self.assertEqual(sum(item.amount_residual for item in items), 1920)   # Check A: the sum is −V...
        self.assertTrue(all(item.amount_residual >= 0 for item in items))     # ...and every residual has its sign
        untouched = [item for item in items if not (item.matched_debit_ids or item.matched_credit_ids)]
        self.assertTrue(untouched)
        for item in untouched:
            self.assertNotIn(item, settlement.move_line_ids)                 # not owned by this settlement
        other = self.make_invoice(rows=rows, number='1000002')               # same orders listed again
        self.assertEqual(other._candidate_lines().move_line_id, self.env['account.move.line'].browse(
            [item.id for item in untouched]))

    def test_two_invoices_never_share_a_touched_line(self):
        fees = [self.make_fee('commission', 1000) for _index in range(3)]
        rows = [(fee.escrow_id.order_sn, 'commission', 360) for fee in fees]
        first = self.make_invoice(rows=rows)
        first.with_user(self.accountant).action_create_bill()
        self.settle(first, ack=True)
        untouched = [fee for fee in fees if not (fee.move_line_id.matched_debit_ids
                                                 | fee.move_line_id.matched_credit_ids)]
        second = self.make_invoice(rows=self.rows_of(*untouched), number='1000002')
        second.with_user(self.accountant).action_create_bill()
        self.settle(second)
        self.assertEqual((second.state, second.settlement_ids.resolution), ('settled', 'none'))
        first_fees = first.settlement_ids.move_line_ids.filtered(lambda line: line.balance > 0)
        second_fees = second.settlement_ids.move_line_ids.filtered(lambda line: line.balance > 0)
        self.assertTrue(second_fees)
        self.assertFalse(first_fees & second_fees)

    def test_rounding_when_the_invoice_is_larger_by_a_little(self):
        invoice, _fees = self.billed_case(transaction=216000 - 5)            # V = +5: Shopee billed 5 more
        self.settle(invoice, ack=True)
        settlement = invoice.settlement_ids
        self.assertEqual((invoice.state, settlement.resolution, settlement.variance_total), ('settled', 'rounding', 5))
        self.assertEqual(self._writeoff_lines(settlement), {self.clearing: (5, 0), self.adjust: (0, 5)})
        self.assertTrue(all(line.reconciled for line in settlement.move_line_ids))
        self.assertEqual((settlement.writeoff_move_id.journal_id, settlement.writeoff_move_id.state),
                         (self.misc_journal, 'posted'))

    def test_rounding_when_the_invoice_is_smaller_by_a_little(self):
        invoice, _fees = self.billed_case(transaction=216000 + 5)            # V = −5
        self.settle(invoice, ack=True)
        settlement = invoice.settlement_ids
        self.assertEqual((settlement.resolution, settlement.variance_total), ('rounding', -5))
        self.assertEqual(self._writeoff_lines(settlement), {self.clearing: (0, 5), self.adjust: (5, 0)})
        self.assertTrue(all(line.reconciled for line in settlement.move_line_ids))

    def test_write_off_in_both_directions_keeps_the_reason(self):
        for transaction, variance, _lines in ((100000, 116000, None), (316000, -100000, None)):
            with self.subTest(variance=variance):
                invoice, _fees = self.billed_case(transaction=transaction, number=f'10{abs(variance)}')
                self.settle(invoice, resolution='write_off', reason='Shopee charged differently', ack=True)
                settlement = invoice.settlement_ids
                self.assertEqual((invoice.state, settlement.resolution, settlement.reason, settlement.variance_total),
                                 ('settled', 'write_off', 'Shopee charged differently', variance))
                expected = ({self.clearing: (variance, 0), self.adjust: (0, variance)} if variance > 0
                            else {self.clearing: (0, -variance), self.adjust: (-variance, 0)})
                self.assertEqual(self._writeoff_lines(settlement), expected)
                self.assertTrue(all(line.reconciled for line in settlement.move_line_ids))

    def test_the_chatter_reports_what_stays_open(self):
        """``residual_amount`` is −V by definition (spec §4); the message tells what is left open on the clearing
        account: nothing once the variance is booked, −V when it is carried over."""
        for resolution, number, left in (('write_off', '10901', '0'), ('carry_over', '10902', '-116000')):
            with self.subTest(resolution=resolution):
                invoice, _fees = self.billed_case(transaction=100000, number=number)        # V = +116,000
                self.settle(invoice, resolution=resolution, reason='Shopee charged differently', ack=True)
                done = invoice.message_ids.filtered(lambda message: 'open balance' in (message.body or ''))
                self.assertEqual(len(done), 1)
                money = invoice.company_id.currency_id.format
                text = html2plaintext(done.body)
                self.assertIn(f'open balance {money(int(left))}', text)
                self.assertNotIn(f'open balance {money(-116000 if left == "0" else 0)}', text)
                self.assertIn(f'fees refunded {money(0)}', text)

    def test_refund_lines_inside_the_escrow_reconcile_with_fees_in_one_pass(self):
        first = self.make_fee('commission', 600, state='ready')
        second = self.make_fee('commission', 600, state='ready', escrow=first.escrow_id)
        third = self.make_fee('commission', -120, escrow=first.escrow_id)    # a fee refund inside the escrow (credit)
        invoice = self.make_invoice(rows=[(first.escrow_id.order_sn, 'commission', 1080)])
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice)
        self.assertEqual(invoice.state, 'settled')
        self.assertTrue(all(fee.move_line_id.reconciled for fee in (first, second, third)))

    # -- atomicity -------------------------------------------------------------------------------------
    def test_a_failure_in_the_variance_step_rolls_back_post_refund_entry_and_partials(self):
        invoice, fees = self.billed_case(transaction=216000 - 5, commission=1180000,
                                         listed=(1180000, 324000, 216000), refunds=((0, 100000),))
        invoice.with_user(self.manager).action_confirm_settle(ack=True)
        with patch.object(type(invoice), '_create_writeoff_move', side_effect=UserError('boom')):
            self.run_job(invoice)
        self.assertEqual(invoice.state, 'billed')
        self.assertIn('boom', invoice.settle_error)
        self.assertEqual(invoice.bill_id.state, 'draft')                     # the post was rolled back with the rest
        self.assertFalse(invoice.settlement_ids)
        for fee in fees:
            self.assertFalse(fee.move_line_id.matched_debit_ids | fee.move_line_id.matched_credit_ids)
        own_moves = [('journal_id', '=', self.misc_journal.id)]                # not the database's real ones
        self.assertFalse(self.env['account.move'].search_count(own_moves + [('ref', 'like', 'Shopee fee refund')]))
        self.assertFalse(self.env['account.move'].search_count(own_moves + [('ref', 'ilike', 'variance')]))

    def test_a_refund_entry_on_a_wallet_account_is_refused(self):
        invoice, _fees = self.billed_case(commission=1180000, listed=(1180000, 324000, 216000), refunds=((0, 100000),))
        invoice.with_user(self.manager).action_confirm_settle()
        with patch.object(type(self.shopee_store), '_shopee_invoice_refund_account', return_value=self.outstanding):
            self.run_job(invoice)
        self.assertEqual(invoice.state, 'billed')
        self.assertIn('wallet accounts', invoice.settle_error)
        self.assertEqual(invoice.bill_id.state, 'draft')

    def test_the_second_bill_check_runs_after_posting_and_rolls_the_post_back(self):
        invoice, _fees = self.billed_case()
        invoice.with_user(self.manager).action_confirm_settle()
        original = type(invoice)._shopee_invoice_assert_bill
        calls = []

        def second_call_fails(record, bill):
            calls.append(bill)
            if len(calls) == 2:
                raise UserError(record.env._('payable line changed after posting'))
            return original(record, bill)

        with patch.object(type(invoice), '_shopee_invoice_assert_bill', autospec=True, side_effect=second_call_fails):
            self.run_job(invoice)
        self.assertEqual(len(calls), 2)
        self.assertEqual((invoice.state, invoice.bill_id.state), ('billed', 'draft'))
        self.assertIn('after posting', invoice.settle_error)

    def test_a_bill_posted_outside_the_flow_that_still_matches_continues(self):
        invoice, _fees = self.billed_case()
        invoice._internal(invoice.bill_id)._post(soft=False)
        self.settle(invoice)
        self.assertEqual(invoice.state, 'settled')
        self.assertTrue(any('outside the flow' in (message.body or '') for message in invoice.message_ids))

    def test_a_second_run_of_the_job_changes_nothing(self):
        invoice, _fees = self.billed_case(commission=1180000, listed=(1180000, 324000, 216000), refunds=((0, 100000),))
        self.settle(invoice)
        partials = invoice.settlement_ids.partial_ids
        self.run_job(invoice)                                                 # the same job, delivered again
        self.assertEqual((invoice.state, len(invoice.settlement_ids), invoice.settlement_ids.partial_ids),
                         ('settled', 1, partials))
        own_refunds = [('journal_id', '=', self.misc_journal.id), ('ref', 'like', 'Shopee fee refund')]
        self.assertEqual(self.env['account.move'].search_count(own_refunds), 1)

    # -- Check A / Check B -----------------------------------------------------------------------------
    def test_check_a_wants_the_sum_to_be_minus_v_and_every_residual_to_share_its_sign(self):
        invoice = self.make_invoice()
        debit = self.make_fee('commission', 1000).move_line_id
        self.assertIsNone(invoice._assert_check_a(debit, -1000))             # residual +1,000 = −V
        with self.assertRaises(UserError):
            invoice._assert_check_a(debit, -900)
        refund = self.make_fee('commission', -1000).move_line_id
        with self.assertRaises(UserError):                                   # +1,000 and −1,000 sum to 0 = −V, mixed
            invoice._assert_check_a(debit | refund, 0)

    def test_check_b_wants_everything_reconciled_unless_the_variance_is_carried(self):
        invoice = self.make_invoice()
        debit = self.make_fee('commission', 1000).move_line_id
        for resolution in ('none', 'rounding', 'write_off'):
            with self.subTest(resolution=resolution), self.assertRaises(UserError):
                invoice._assert_check_b(debit, -1000, resolution)
        self.assertIsNone(invoice._assert_check_b(debit, -1000, 'carry_over'))

    # -- through the real Phase 7 pipeline -------------------------------------------------------------
    def test_end_to_end_with_phase_7_escrows(self):
        sn = 'SYN-ORDER-16'
        order = self.make_order(sn, self.invoice_amount(sn))
        self.invoice(order)
        escrow = self.sync(sn)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        fee_items = escrow.line_ids.filtered(lambda line: line.fee_type in ('commission', 'service', 'transaction'))
        invoice = self.make_invoice(rows=self.rows_of(*fee_items))
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice)
        self.assertEqual((invoice.state, invoice.settlement_ids.resolution), ('settled', 'none'))
        self.assertTrue(all(line.move_line_id.reconciled for line in fee_items))
        with self.assertRaises(UserError):                                   # Phase 7 refuses: a foreign partial
            escrow.with_user(self.manager).action_cancel_settlement('try')

    def test_forged_rpc_context_cannot_cancel_a_settled_escrow(self):
        # H1: a client can forge `shopee_invoice_unfreeze=True` in the RPC context; the manager's
        # action_cancel_settlement reaches sudo() while keeping that context, so the partial guard must not open.
        sn = 'SYN-ORDER-16'
        order = self.make_order(sn, self.invoice_amount(sn))
        self.invoice(order)
        escrow = self.sync(sn)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        fee_items = escrow.line_ids.filtered(lambda line: line.fee_type in ('commission', 'service', 'transaction'))
        invoice = self.make_invoice(rows=self.rows_of(*fee_items))
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice)
        self.assertEqual(invoice.state, 'settled')
        settlement = invoice.settlement_ids
        partials = settlement.partial_ids
        self.assertTrue(partials)
        with self.assertRaises(UserError):
            escrow.with_user(self.manager).with_context(shopee_invoice_unfreeze=True).action_cancel_settlement('try')
        self.assertEqual(invoice.state, 'settled')                            # nothing was undone
        self.assertEqual(settlement.partial_ids, partials)
        self.assertFalse(settlement.cancelled_at)
        self.assertEqual(escrow.state, 'posted')

    # -- scale -----------------------------------------------------------------------------------------
    def test_six_hundred_orders_and_thirty_refunds_settle_in_one_job(self):
        amounts = [1000 + index for index in range(600)]
        lines = self.make_fees_bulk('commission', amounts)
        rows = self.rows_of(*lines)
        refunds = [500 + index for index in range(30)]
        while self.split_total(sum(amounts) - sum(refunds)) is None:
            refunds[0] += 1
        rows += [(line.escrow_id.order_sn, 'commission', -amount, '28/09/2026') for line, amount in zip(lines, refunds)]
        invoice = self.make_invoice(rows=rows)
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice)
        settlement, refund_credits = self._participating(invoice)
        self.assertEqual((invoice.state, settlement.resolution, len(refund_credits)), ('settled', 'none', 30))
        self.assertTrue(all(line.move_line_id.reconciled for line in lines))

    # -- AMS (V8 closed on the real XML 7471077, 2026-10-09) -------------------------------------------
    def test_an_ams_invoice_settles_the_ams_lines_and_the_fee_invoice_the_others(self):
        # The month's fee invoice and the later AMS invoice share orders but never a fee line
        commission = self.make_fee('commission', 1080000, state='ready')
        ams_a = self.make_fee('ams', 11571, escrow=commission.escrow_id)
        ams_b = self.make_fee('ams', 30000)
        fee_invoice = self.make_invoice(rows=self.rows_of(commission), number='1000001')
        fee_invoice.with_user(self.accountant).action_create_bill()
        self.settle(fee_invoice)
        ams_invoice = self.make_invoice(rows=self.rows_of(ams_a, ams_b), number='7000001', month='08/2026')
        self.assertEqual(ams_invoice.line_ids.mapped('fee_type'), ['ams'])
        ams_invoice.with_user(self.accountant).action_create_bill()
        self.assertEqual(ams_invoice.bill_id.invoice_line_ids.account_id, self.exp_accounts['ams'])
        self.settle(ams_invoice)
        settlement = ams_invoice.settlement_ids
        self.assertEqual((ams_invoice.state, settlement.resolution, settlement.variance_total), ('settled', 'none', 0))
        self.assertTrue(all(fee.move_line_id.reconciled for fee in (commission, ams_a, ams_b)))
        self.assertFalse(settlement.move_line_ids & fee_invoice.settlement_ids.move_line_ids)
        self.assertNotIn(commission.move_line_id, settlement.move_line_ids)

    # -- new in this task ------------------------------------------------------------------------------
    def test_manager_without_store_read_confirms_to_settled(self):
        invoice, fees = self.billed_case()
        invoice.with_user(self.manager).action_confirm_settle()
        job = Job.load(self.env, invoice.settle_job_uuid)
        self.assertEqual(job.env.uid, self.manager.id)                      # the confirming user, no elevation
        self.assertFalse(job.env.su)
        self.assertEqual(job.company_id, self.company.id)
        job.perform()
        invoice.invalidate_recordset()
        bill = invoice.bill_id
        self.assertEqual(invoice.state, 'settled')
        self.assertFalse(invoice.settle_error)
        self.assertEqual((bill.state, bill.amount_residual), ('posted', 0))
        self.assertTrue(all(fee.move_line_id.reconciled for fee in fees))

    def test_multi_company_manager_settles_in_the_invoices_company(self):
        # M1: the manager's current company is company_b; the job must run in the invoice's company.
        invoice, fees = self.billed_case()
        invoice.with_user(self.manager_ab).with_context(
            allowed_company_ids=[self.company_b.id, self.company.id]).action_confirm_settle()
        job = Job.load(self.env, invoice.settle_job_uuid)
        self.assertEqual(job.env.uid, self.manager_ab.id)
        self.assertEqual(job.company_id, self.company.id)
        seen = []
        real = type(invoice)._settle_atomic

        def spy(this):
            seen.append((this.env.company.id, this.company_id in this.env.companies, 'company_id' in this.env.context))
            return real(this)

        with patch.object(type(invoice), '_settle_atomic', spy):
            job.perform()
        # the invoice's company, and queue_job's company_id key is dropped (L3)
        self.assertEqual(seen, [(self.company.id, True, False)])
        invoice.invalidate_recordset()
        bill = invoice.bill_id
        self.assertEqual(invoice.state, 'settled')
        self.assertFalse(invoice.settle_error)
        self.assertEqual((bill.state, bill.amount_residual), ('posted', 0))
        self.assertTrue(all(fee.move_line_id.reconciled for fee in fees))

    def test_settlement_documents_keep_their_real_authors_and_company(self):
        invoice, _fees = self.billed_case(transaction=216000 - 5, commission=1180000,
                                          listed=(1180000, 324000, 216000), refunds=((0, 100000),))
        self.settle(invoice, ack=True)                                       # refund entry and a rounding entry
        settlement = invoice.settlement_ids
        bill = invoice.bill_id
        self.assertEqual(settlement.resolution, 'rounding')
        self.assertTrue(settlement.refund_move_id and settlement.writeoff_move_id)
        self.assertEqual(bill.create_uid, self.accountant)                   # made in action_create_bill
        self.assertEqual(settlement.posted_by, self.manager)
        self.assertEqual(settlement.create_uid, self.manager)
        self.assertEqual(settlement.refund_move_id.create_uid, self.manager)  # made inside the job, as the manager
        self.assertEqual(settlement.writeoff_move_id.create_uid, self.manager)
        for document in (bill, settlement.refund_move_id, settlement.writeoff_move_id, settlement):
            self.assertEqual(document.company_id, invoice.company_id)

    def test_a_programming_error_escapes_the_job_and_leaves_the_invoice_settling(self):
        """QA-M6 (Task 8): only business errors send the invoice back to ``billed``; a ``RuntimeError`` or a
        ``KeyError`` is a bug, so the job fails, the invoice stays ``settling`` and nothing is written."""
        invoice, _fees = self.billed_case(commission=1180000, listed=(1180000, 324000, 216000), refunds=((0, 100000),))
        invoice.with_user(self.manager).action_confirm_settle()
        entries = self._entries()
        escrow = type(self.env['omni.shopee.escrow'])
        for model, target, error in ((type(invoice), '_settle_atomic', RuntimeError('bug')),
                                     (escrow, '_reconcile_capturing', KeyError('bug'))):
            with self.subTest(target=target):
                with patch.object(type(invoice), '_settle_failed', autospec=True) as failed, \
                        patch.object(model, target, side_effect=error), \
                        self.assertRaises(type(error)):
                    self.run_job(invoice)
                failed.assert_not_called()
                invoice.invalidate_recordset()
                self.assertEqual(invoice.state, 'settling')
                self.assertFalse(invoice.settle_error)
                self.assertFalse(invoice.settlement_ids)
                self.assertEqual(invoice.bill_id.state, 'draft')              # post and refund entry rolled back
                self.assertEqual(self._entries(), entries)


@tagged('post_install', '-at_install')
class TestInvoiceSettleConcurrency(TransactionCase):
    """Two real transactions settle two invoices that share fee lines; one wins, the other goes back to billed.

    The test class holds no uncommitted write, so the independent cursors never wait on its rows. The data they
    need is committed in a company of its own (a raw insert, as ``res.company.create`` would link the superuser
    to it) and every committed row is removed in ``finally``, the settlement before the invoice."""

    SHOP_ID = '99000071'
    USERNAME = 'concurrent.shop'

    @contextmanager
    def _cursor_env(self, company_id=None):
        context = {'allowed_company_ids': [company_id]} if company_id else {}
        with closing(db_connect(self.env.cr.dbname).cursor()) as cr:         # close() rolls back what is uncommitted
            yield api.Environment(cr, SUPERUSER_ID, context)

    def _purge_leftovers(self):
        """A killed run leaves committed rows keyed on the fixed shop id, journal codes and logins; discover and
        hand them to ``_remove`` so the next ``_build`` does not collide on ``omni_store_shopee_shop_id_uniq``,
        ``account_journal_code_company_uniq`` or ``res_users_login_key`` (QA Task 11, Low)."""
        with self._cursor_env() as env:
            company = env['res.company'].sudo().search([('name', '=', 'Task 9 concurrency company')], limit=1)
            if not company:
                return
            store = env['omni.store'].sudo().search([('shopee_shop_id', '=', self.SHOP_ID)], limit=1)
            invoices = (env['omni.shopee.fee.invoice'].sudo().search([('store_id', '=', store.id)])
                        if store else env['omni.shopee.fee.invoice'].sudo().browse())
            journals = env['account.journal'].sudo().search(
                [('company_id', '=', company.id), ('code', 'in', ('T9CW', 'T9CB', 'T9CM'))])
            # Odoo 20: ``company_ids``, and ``code`` is read per company, so the search runs in the company
            accounts = env['account.account'].sudo().with_company(company).search(
                [('company_ids', 'in', company.ids), ('code', 'like', 'T9C%')])
            accounts |= journals.default_account_id                           # the wallet's own, not coded T9C
            ids = {
                'company': company.id,
                'company_partner': company.partner_id.id,
                'store': store.id if store else False,
                'vendor': env['res.partner'].sudo().search([('name', '=', 'Task 9 concurrency Shopee')], limit=1).id,
                'tax': env['account.tax'].sudo().search(
                    [('name', '=', 'Task 9 input VAT 8%'), ('company_id', '=', company.id)], limit=1).id,
                'tax_group': env['account.tax.group'].sudo().search(
                    [('name', '=', 'Task 9 VAT'), ('company_id', '=', company.id)], limit=1).id,
                'wallet': journals.filtered(lambda journal: journal.code == 'T9CW').id,
                'journals': journals.ids,
                'accounts': accounts.ids,
                'clearing': accounts.filtered(lambda account: account.code == 'T9CCLR').id,
                'accountant': env['res.users'].sudo().search([('login', '=', 't9c_accountant')], limit=1).id,
                'manager': env['res.users'].sudo().search([('login', '=', 't9c_manager')], limit=1).id,
                'invoices': invoices.ids,
                'uuids': [uuid for uuid in invoices.mapped('settle_job_uuid') if uuid],
                'fee_move': env['account.move'].sudo().search(
                    [('company_id', '=', company.id), ('line_ids.name', 'like', 'T9C-%')], limit=1).id,
            }
        self._remove(ids)

    @mute_logger('odoo.sql_db')
    def test_a_killed_run_leaves_rows_that_the_next_build_removes(self):
        """QA Task 12: ``_purge_leftovers`` searched ``account.account`` by ``company_id`` (Odoo 20 has
        ``company_ids``), so with real leftovers it raised and ``_build`` then collided on the company name. Build,
        skip the removal as a killed run would, then build again: the second build must purge the first."""
        first, second = {}, {}
        try:
            self._build(first)                                              # the "killed" run: nothing removed
            self._build(second)                                             # purges ``first`` before it builds
            with self._cursor_env() as env:
                self.assertFalse(env['res.company'].sudo().browse(first['company']).exists())
                self.assertFalse(env['account.account'].sudo().browse(first['accounts']).exists())
                self.assertFalse(env['account.journal'].sudo().browse(first['journals']).exists())
                self.assertFalse(env['omni.shopee.fee.invoice'].sudo().browse(first['invoices']).exists())
                self.assertEqual(env['omni.store'].sudo().search_count([('shopee_shop_id', '=', self.SHOP_ID)]), 1)
        finally:
            self._purge_leftovers()                                         # takes out whatever is committed

    @mute_logger('odoo.sql_db')
    def test_a_leftover_with_company_and_account_but_no_user_is_removed(self):
        """QA Task 12, Low: a run killed after the company and an account but before the users must still purge."""
        try:
            with self._cursor_env() as env:
                vnd = env.ref('base.VND')
                partner = env['res.partner'].create({'name': 'Task 9 concurrency company', 'vat': BUYER_VAT})
                env.cr.execute(
                    "INSERT INTO res_company (active, sequence, name, partner_id, currency_id, fiscalyear_last_day, "
                    "fiscalyear_last_month, account_price_include, inventory_period, horizon_days, picking_policy, "
                    "sale_invoice_policy, security_lead, tax_calculation_rounding_method) VALUES (true, 10, %s, %s, "
                    "%s, 31, '12', 'tax_included', 'manual', 365, 'direct', 'order', 0, 'round_per_line') "
                    "RETURNING id", ['Task 9 concurrency company', partner.id, vnd.id])
                company_id = env.cr.fetchone()[0]
                env.cr.execute('UPDATE res_company SET parent_path = %s WHERE id = %s',
                               [f'{company_id}/', company_id])
                env.cr.commit()
            with self._cursor_env(company_id) as env:
                env['account.account'].create({
                    'name': 'Task 9 concurrency CLR', 'code': 'T9CCLR', 'account_type': 'liability_payable',
                    'reconcile': True, 'company_ids': [Command.set([company_id])]})
                env.cr.commit()
            self._purge_leftovers()
            with self._cursor_env() as env:
                self.assertFalse(env['res.company'].sudo().search([('name', '=', 'Task 9 concurrency company')]))
                self.assertFalse(env['account.account'].sudo().with_context(active_test=False).search(
                    [('code', '=', 'T9CCLR')]))
        finally:
            self._purge_leftovers()

    def _build(self, ids):                                                  # pylint: disable=too-many-statements
        self._purge_leftovers()                                             # a previous killed run must not collide
        with self._cursor_env() as env:
            vnd = env.ref('base.VND')
            ids['vnd_was_active'] = vnd.active
            vnd.active = True
            partner = env['res.partner'].create({'name': 'Task 9 concurrency company', 'vat': BUYER_VAT})
            env.cr.execute(
                "INSERT INTO res_company (active, sequence, name, partner_id, currency_id, fiscalyear_last_day, "
                "fiscalyear_last_month, account_price_include, inventory_period, horizon_days, picking_policy, "
                "sale_invoice_policy, security_lead, tax_calculation_rounding_method) VALUES (true, 10, %s, %s, %s, "
                "31, '12', 'tax_included', 'manual', 365, 'direct', 'order', 0, 'round_per_line') RETURNING id",
                ['Task 9 concurrency company', partner.id, vnd.id])
            company_id = env.cr.fetchone()[0]
            env.cr.execute('UPDATE res_company SET parent_path = %s WHERE id = %s', [f'{company_id}/', company_id])
            ids.update(company=company_id, company_partner=partner.id)
            env.cr.commit()
        with self._cursor_env(ids['company']) as env:
            company = env['res.company'].browse(ids['company'])
            vietnam = env.ref('base.vn')
            company.account_fiscal_country_id = vietnam

            def account(code, kind, reconcile=False):
                return env['account.account'].create({
                    'name': f'Task 9 concurrency {code}', 'code': f'T9C{code}', 'account_type': kind,
                    'reconcile': reconcile, 'company_ids': [Command.set(company.ids)]})

            clearing = account('CLR', 'liability_payable', True)
            adjust = account('ADJ', 'expense')
            outstanding = account('OUT', 'asset_current', True)
            counter = account('CTR', 'asset_current', True)
            receivable = account('REC', 'asset_receivable', True)
            commission = account('EXP', 'expense')
            journals = env['account.journal']
            wallet = journals.create({'name': 'Task 9 wallet', 'code': 'T9CW', 'type': 'bank',
                                      'company_id': company.id})
            (wallet.inbound_payment_method_line_ids | wallet.outbound_payment_method_line_ids).write({
                'payment_account_id': outstanding.id})
            bill_journal = journals.create({'name': 'Task 9 bills', 'code': 'T9CB', 'type': 'purchase',
                                            'company_id': company.id})
            misc_journal = journals.create({'name': 'Task 9 misc', 'code': 'T9CM', 'type': 'general',
                                            'company_id': company.id})
            vendor = env['res.partner'].with_company(company).create({
                'name': 'Task 9 concurrency Shopee', 'vat': SELLER_VAT, 'is_company': True,
                'property_account_payable_id': clearing.id, 'property_account_receivable_id': receivable.id})
            tax_group = env['account.tax.group'].create({
                'name': 'Task 9 VAT', 'company_id': company.id, 'country_id': vietnam.id})
            tax = env['account.tax'].with_context(default_tax_group_id=tax_group.id).create({
                'name': 'Task 9 input VAT 8%', 'amount': 8, 'amount_type': 'percent', 'type_tax_use': 'purchase',
                'price_include_override': 'tax_excluded', 'company_id': company.id})
            store = create_store_without_default_products(env, {
                'name': 'Task 9 concurrency store', 'channel': 'shopee', 'company_id': company.id,
                'shopee_shop_id': self.SHOP_ID, 'shopee_escrow_start_date': '2026-09-01',
                'shopee_wallet_journal_id': wallet.id, 'shopee_vendor_partner_id': vendor.id,
                'shopee_fee_clearing_account_id': clearing.id, 'shopee_adjustment_account_id': adjust.id,
                'shopee_invoice_journal_id': bill_journal.id, 'shopee_invoice_misc_journal_id': misc_journal.id,
                'shopee_invoice_account_commission_id': commission.id,
                'shopee_invoice_tax_ids': [Command.set(tax.ids)]})
            groups = {'accountant': 'account.group_account_user', 'manager': 'account.group_account_manager'}
            users = {name: new_test_user(env, login=f't9c_{name}', groups=group, company_id=company.id,
                                         company_ids=[Command.set(company.ids)]) for name, group in groups.items()}
            ids.update(
                store=store.id, vendor=vendor.id, tax=tax.id, tax_group=tax_group.id, wallet=wallet.id,
                journals=(wallet | bill_journal | misc_journal).ids,
                accounts=(clearing | adjust | outstanding | counter | receivable | commission
                          | wallet.default_account_id).ids,
                clearing=clearing.id, accountant=users['accountant'].id, manager=users['manager'].id)
            # two fee lines on the books, listed on both invoices
            fee_move = env['account.move'].create({
                'journal_id': misc_journal.id, 'date': '2026-09-15', 'company_id': company.id,
                'line_ids': [Command.create({'account_id': clearing.id, 'partner_id': vendor.id,
                                             'name': f'T9C-{index}', 'debit': 540000}) for index in (1, 2)] + [
                    Command.create({'account_id': counter.id, 'name': 'Synthetic counterpart', 'credit': 1080000})]})
            fee_move.action_post()
            ids['fee_move'] = fee_move.id
            ids['order_sns'] = ids_orders = []
            for index in (1, 2):
                escrow = env['omni.shopee.escrow'].create({
                    'store_id': store.id, 'order_sn': f'T9C-ORDER-{index}', 'release_time': '2026-09-15 00:00:00',
                    'currency_id': company.currency_id.id, 'state': 'ready'})
                item = fee_move.line_ids.filtered(lambda line, idx=index: line.name == f'T9C-{idx}')
                env['omni.shopee.escrow.line'].create({
                    'escrow_id': escrow.id, 'fee_type': 'commission', 'label': 'commission', 'amount': 540000,
                    'account_id': clearing.id, 'move_line_id': item.id})
                mark_fixture_escrows_posted(escrow)
                ids_orders.append(escrow.order_sn)
            rows = [(sn, 'commission', 540000) for sn in ids_orders]
            ids['invoices'], ids['uuids'] = [], []
            for number in ('2000001', '2000002'):
                invoice = env['omni.shopee.fee.invoice'].with_user(users['accountant'])._import_xml(build_invoice_xml(
                    number=number, lines=(('commission', 1000000, 80000),), seller_vat=SELLER_VAT,
                    buyer_vat=BUYER_VAT, shop_id=self.SHOP_ID, username=self.USERNAME), 'invoice.xml')
                invoice._import_itemised(build_itemised_xlsx(
                    rows, number=invoice.number, series=invoice.series, username=invoice.shop_username),
                    'bang_ke.xlsx')
                invoice.action_create_bill()
                ids['invoices'].append(invoice.id)
                invoice.with_user(users['manager']).action_confirm_settle()
                ids['uuids'].append(invoice.settle_job_uuid)
            env.cr.commit()

    def _remove(self, ids):
        """Take every committed row of the test out, the settlement before the invoice (foreign keys)."""
        company_id = ids.get('company')
        if not company_id:
            return
        with self._cursor_env(company_id) as env:
            invoices = env['omni.shopee.fee.invoice'].browse(ids.get('invoices', [])).exists()
            env['queue.job'].sudo().search([('uuid', 'in', ids.get('uuids', []))]).unlink()
            bills = invoices.bill_id
            settlements = invoices.settlement_ids
            moves = settlements.refund_move_id | settlements.writeoff_move_id
            invoices._internal(settlements.partial_ids.exists()).unlink()    # the partial guard wants the grant
            settlements._sudo_internal().unlink()
            attachments = env['ir.attachment'].search([
                ('res_model', '=', 'omni.shopee.fee.invoice'), ('res_id', 'in', invoices.ids)])
            invoices._sudo_internal().write({'bill_id': False, 'state': 'draft', 'itemised_attachment_id': False})
            invoices._internal(attachments).unlink()                         # the attachment guard wants the grant
            invoices._sudo_internal().unlink()
            escrows = env['omni.shopee.escrow'].search([('store_id', '=', ids.get('store'))])
            escrows._sudo_unfrozen().line_ids.write({'move_line_id': False})
            escrows._sudo_unfrozen().write({'state': 'ready'})               # a posted escrow is frozen
            escrows._sudo_unfrozen().with_context(module_uninstall=True).unlink()  # deleting is blocked otherwise
            cancel_bill = env['account.move'].browse(ids.get('cancel_bill') or [])
            for move in (bills | moves | cancel_bill | env['account.move'].browse(ids.get('fee_move', []))).exists():
                move.line_ids.remove_move_reconcile()
                if move.state == 'posted':
                    move.button_draft()
                move.unlink()
            unlink_stores_with_actions(env['omni.store'].browse(ids.get('store', [])))
            env['account.journal'].browse(ids.get('journals', [])).unlink()
            env['account.tax'].browse(ids.get('tax', [])).unlink()
            env['account.tax.group'].browse(ids.get('tax_group', [])).unlink()
            env['res.partner'].browse(ids.get('vendor', [])).unlink()
            env['account.account'].browse(ids.get('accounts', [])).unlink()
            env['res.users'].browse([uid for uid in (ids.get('accountant'), ids.get('manager')) if uid]).unlink()
            env.cr.commit()
        with self._cursor_env() as env:
            env.cr.execute('DELETE FROM res_company WHERE id = %s', [company_id])
            env['res.partner'].browse(ids['company_partner']).unlink()
            if not ids.get('vnd_was_active', True):
                env.ref('base.VND').active = False
            env.cr.commit()

    @mute_logger('odoo.sql_db', 'odoo.addons.queue_job.job')
    def test_two_real_cursors_one_settlement_wins(self):
        ids = {}
        try:
            self._build(ids)
            first_uuid, second_uuid = ids['uuids']
            with self._cursor_env() as env_x, self._cursor_env() as env_b:    # the store lock alone, nothing else held
                env_x.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', [ADVISORY_CLASS, ids['store']])
                with self.assertRaises(RetryableJobError) as busy:
                    Job.load(env_b, second_uuid).perform()
                self.assertIn('Another invoice of this store', str(busy.exception))
                env_b.cr.rollback()
            with self._cursor_env() as env_a, self._cursor_env() as env_b:
                Job.load(env_a, first_uuid).perform()                        # A holds the store lock, uncommitted
                with self.assertRaises(RetryableJobError):                   # B finds the store busy: retry, no wait
                    Job.load(env_b, second_uuid).perform()
                env_b.cr.rollback()
                env_a.cr.commit()
            with self._cursor_env() as env_b:                                # B again, in a new transaction
                Job.load(env_b, second_uuid).perform()
                env_b.cr.commit()
            with self._cursor_env() as env:                                  # a third cursor looks at the result
                first, second = env['omni.shopee.fee.invoice'].browse(ids['invoices'])
                self.assertEqual((first.state, second.state), ('settled', 'billed'))
                self.assertIn('confirm again', second.settle_error)
                settlements = env['omni.shopee.fee.invoice.settlement'].search([
                    ('invoice_id', 'in', ids['invoices']), ('cancelled_at', '=', False)])
                self.assertEqual(settlements.invoice_id, first)
                fees = env['account.move'].browse(ids['fee_move']).line_ids.filtered(
                    lambda line: line.account_id.id == ids['clearing'])
                self.assertEqual(len(fees), 2)
                self.assertEqual(settlements.move_line_ids & fees, fees)     # the winner owns both shared lines
                partials = fees.matched_debit_ids | fees.matched_credit_ids
                self.assertEqual(partials, settlements.partial_ids)          # nothing of the loser's
                self.assertTrue(all(env['account.partial.reconcile'].browse(partials.ids).mapped('amount')))
                self.assertEqual(sum(fees.mapped('amount_residual')), 0)
                self.assertEqual(second.bill_id.state, 'draft')              # the loser's post rolled back
                self.assertEqual(second.settlement_ids.ids, [])
        finally:
            self._remove(ids)

    @mute_logger('odoo.sql_db', 'odoo.addons.queue_job.job')
    def test_stale_snapshot_is_a_transient_serialization_failure(self):
        """M2: B's REPEATABLE READ snapshot is taken before A commits, so B's job after A's commit reads stale
        figures and fails with a serialization failure (transient); on rerun B sees A's settlement and writes
        nothing new."""
        ids = {}
        try:
            self._build(ids)
            first_uuid, second_uuid = ids['uuids']
            with self._cursor_env() as env_a, self._cursor_env() as env_b:
                Job.load(env_a, first_uuid).perform()        # A holds the store lock, uncommitted
                env_b.cr.execute('SELECT 1')                 # B's snapshot is now, before A commits
                env_a.cr.commit()                            # A commits and releases the lock
                with self.assertRaises(RetryableJobError):
                    Job.load(env_b, second_uuid).perform()   # stale snapshot → serialization failure
                env_b.cr.rollback()
            with self._cursor_env() as env_b:
                Job.load(env_b, second_uuid).perform()       # fresh snapshot: sees A's settlement
                env_b.cr.commit()
            with self._cursor_env() as env:
                first, second = env['omni.shopee.fee.invoice'].browse(ids['invoices'])
                self.assertEqual((first.state, second.state), ('settled', 'billed'))
                self.assertIn('confirm again', second.settle_error)
                settlements = env['omni.shopee.fee.invoice.settlement'].search([
                    ('invoice_id', 'in', ids['invoices']), ('cancelled_at', '=', False)])
                self.assertEqual(settlements.invoice_id, first)
                fees = env['account.move'].browse(ids['fee_move']).line_ids.filtered(
                    lambda line: line.account_id.id == ids['clearing'])
                self.assertEqual(settlements.move_line_ids & fees, fees)
        finally:
            self._remove(ids)

    @mute_logger('odoo.sql_db', 'odoo.addons.queue_job.job')
    def test_cancel_racing_a_settle_on_the_same_store(self):
        """Cancelling a settled invoice finds the store lock busy while another settlement of the store is in
        progress: transient, then it succeeds once the lock is free."""
        ids = {}
        try:
            self._build(ids)
            first_uuid = ids['uuids'][0]
            with self._cursor_env() as env_a:                 # settle the first invoice, commit it
                Job.load(env_a, first_uuid).perform()
                env_a.cr.commit()
            with self._cursor_env() as env:                   # remember its bill for the cleanup
                first = env['omni.shopee.fee.invoice'].browse(ids['invoices'][0])
                ids['cancel_bill'] = first.bill_id.id
            with self._cursor_env() as env_a, self._cursor_env() as env_b:
                # A is a settlement of this store in progress: it holds the store lock. (A real second job would
                # fail on "confirm again" inside its savepoint, which releases the lock, so the lock is taken as
                # the job does, with the same key.)
                env_a.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', [ADVISORY_CLASS, ids['store']])
                invoice_b = env_b['omni.shopee.fee.invoice'].browse(
                    ids['invoices'][0]).with_user(ids['manager'])
                cancel = Job(invoice_b.action_cancel_settlement, args=('wrong figures',), channel='root.shopee')
                cancel.store()
                with self.assertRaises(RetryableJobError):
                    cancel.perform()                          # the cancel finds the store lock busy
                env_b.cr.rollback()
                env_a.cr.commit()
            with self._cursor_env() as env_b:                 # the cancel succeeds once the lock is free
                env_b['omni.shopee.fee.invoice'].browse(ids['invoices'][0]).with_user(
                    ids['manager']).action_cancel_settlement('wrong figures')
                env_b.cr.commit()
            with self._cursor_env() as env:
                first = env['omni.shopee.fee.invoice'].browse(ids['invoices'][0])
                self.assertEqual(first.state, 'draft')
                self.assertTrue(first.settlement_ids.cancelled_at)
        finally:
            self._remove(ids)
