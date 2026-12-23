# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access
"""Tests for itemised billing and escrow reconciliation."""

from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import new_test_user

from .common import ShopeeInvoiceCase


class TestInvoiceExpected(ShopeeInvoiceCase):

    def _line(self, invoice, fee_type):
        return invoice.line_ids.filtered(lambda line: line.fee_type == fee_type)

    def _item(self, invoice, fee_line):
        return invoice.item_ids.filtered(
            lambda item: (item.order_sn, item.fee_type) == (fee_line.escrow_id.order_sn, fee_line.fee_type))

    def test_candidates_follow_the_list_not_the_period(self):
        listed_late = self.make_fee('commission', 1000000, release='2026-10-02 03:00:00')   # released in October
        not_listed = self.make_fee('commission', 80000)                                    # September, not listed
        listed = self.make_fee('commission', 80000)
        invoice = self.make_invoice(rows=self.rows_of(listed_late, listed))
        self.assertEqual(invoice._candidate_lines(), listed_late | listed)
        self.assertNotIn(not_listed, invoice._candidate_lines())

    def test_expected_per_type_item_status_and_v(self):
        match = self.make_fee('commission', 600000)
        mismatch = self.make_fee('commission', 300000)
        missing_sn = 'P9NOTONBOOKS'
        service = self.make_fee('service', 324000)
        refunded = self.make_fee('service', 50000)                    # its fee was on an earlier invoice
        rows = self.rows_of(match, service)
        rows += [(mismatch.escrow_id.order_sn, 'commission', 310000), (missing_sn, 'commission', 170000),
                 (refunded.escrow_id.order_sn, 'service', -50000, '28/09/2026')]
        invoice = self.make_invoice(rows=rows)        # commission 1,080,000 · service 274,000
        self.assertEqual(self._item(invoice, match).status, 'match')
        item = self._item(invoice, mismatch)
        self.assertEqual((item.status, item.odoo_amount, item.escrow_id),
                         ('amount_mismatch', 300000, mismatch.escrow_id))
        missing = invoice.item_ids.filtered(lambda i: i.order_sn == missing_sn)
        self.assertEqual((missing.status, missing.odoo_amount, missing.escrow_id.id), ('missing_in_odoo', 0, False))
        refund_only = self._item(invoice, refunded)
        self.assertEqual((refund_only.status, refund_only.odoo_amount), ('refund_only', 0))
        commission, service_line = self._line(invoice, 'commission'), self._line(invoice, 'service')
        self.assertEqual((commission.amount_total, commission.billed_amount, commission.expected_amount,
                          commission.variance), (1080000, 1080000, 900000, 180000))
        self.assertEqual((service_line.amount_total, service_line.billed_amount, service_line.refund_amount,
                          service_line.expected_amount, service_line.variance), (274000, 324000, 50000, 324000, 0))
        figures = invoice._settlement_figures()
        self.assertEqual((figures['G'], figures['R'], figures['D'], figures['V']), (1354000, 50000, 1224000, 180000))
        self.assertEqual(figures['V'], sum(figures['type_variances'].values()))          # V = G + R − D = Σ V_T
        self.assertEqual((invoice.expected_total, invoice.variance_total), (1224000, 180000))
        self.assertNotIn(refunded, figures['lines'])                                     # refunds never select

    def test_a_line_is_a_candidate_only_when_it_is_untouched_and_linked_and_on_the_clearing_account(self):
        good = self.make_fee('commission', 1000)
        others = [
            self.make_fee('commission', 1000, state='ready'),                         # escrow not posted
            self.make_fee('commission', 1000, link=False),                            # not linked to a journal item
            self.make_fee('commission', 1000, account=self.adjust),                   # booked on another account
            self.make_fee('commission', 1000, partner=self.env['res.partner'].create({'name': 'Other vendor'})),
            self.make_fee('commission', 1000, currency=self.env.ref('base.USD')),
            self.make_fee('commission', 1000, post=False),                            # draft entry
        ]
        half = self.make_fee('commission', 1000)
        self.reconcile_partly(half, 400)                                              # half-reconciled by hand
        done = self.make_fee('commission', 1000)
        self.reconcile_partly(done, 1000)                                             # fully reconciled by hand
        rows = self.rows_of(good, half, done, *others) + [('P9PAD', 'commission', 1080000 - 9000)]
        invoice = self.make_invoice(rows=rows)
        self.assertEqual(invoice._candidate_lines(), good)
        self.assertEqual(invoice.with_user(self.accountant)._candidate_lines().ids, good.ids)

    def test_another_fee_type_of_the_same_order_is_not_a_candidate(self):
        commission = self.make_fee('commission', 1080000, state='ready')           # one order, two fee types
        self.make_fee('ams', 5000, escrow=commission.escrow_id)                    # posts the escrow
        invoice = self.make_invoice(rows=self.rows_of(commission))
        self.assertEqual(invoice._candidate_lines(), commission)

    def test_lines_of_another_integration_are_not_candidates(self):
        other = self.env['omni.store'].create({'name': 'Other shop', 'channel': 'shopee'})
        line = self.make_fee('commission', 1080000)
        invoice = self.make_invoice(rows=self.rows_of(line))
        line.escrow_id._sudo_unfrozen().store_id = other
        self.assertFalse(invoice._candidate_lines())

    def test_digest_follows_identity_balance_and_the_list(self):
        first = self.make_fee('commission', 1000000)
        second = self.make_fee('commission', 80000)
        invoice = self.make_invoice(rows=self.rows_of(first, second))
        digest = invoice._lines_digest(first | second)
        self.assertEqual(digest, invoice._lines_digest(second | first))
        self.assertNotEqual(digest, invoice._lines_digest(first))
        replacement = self.make_fee('commission', 80000)                     # same total, another journal item
        self.assertNotEqual(digest, invoice._lines_digest(first | replacement))
        self.load_itemised(invoice, self.rows_of(first, second)[::-1])      # same pairs, same digest
        self.assertEqual(digest, invoice._lines_digest(first | second))

    def test_own_account_types_are_reported(self):
        invoice = self.make_invoice()
        self.assertEqual(invoice._own_account_types(), [])
        self.shopee_store.shopee_fee_account_commission_id = self.adjust
        self.assertEqual(invoice._own_account_types(), ['commission'])
        self.shopee_store.shopee_fee_account_commission_id = self.clearing   # same account: still on the clearing
        self.assertEqual(invoice._own_account_types(), [])

    def test_candidate_selection_does_not_grow_with_the_number_of_orders(self):
        def queries(count, number):
            fees = [self.make_fee('commission', 1000) for _index in range(count)]
            invoice = self.make_invoice(rows=self.rows_of(*fees), number=number)
            self.env.invalidate_all()
            before = self.env.cr.sql_log_count
            figures = invoice._settlement_figures()
            invoice._store_expected(figures)
            return self.env.cr.sql_log_count - before, figures['count']

        small, small_count = queries(4, '1000201')
        large, large_count = queries(60, '1000202')
        self.assertEqual((small_count, large_count), (4, 60))
        self.assertLessEqual(large - small, 4)

    def test_loading_the_list_computes_the_reconciliation(self):
        fee = self.make_fee('commission', 1080000)
        invoice_model = type(self.env['omni.shopee.fee.invoice'])
        with patch.object(invoice_model, '_candidate_lines', autospec=True,
                          side_effect=invoice_model._candidate_lines) as candidates:
            invoice = self.make_invoice(rows=self.rows_of(fee))
        candidates.assert_called_once()
        self.assertEqual(invoice.item_ids.status, 'match')
        self.assertEqual(invoice.expected_total, 1080000)
        self.assertEqual(invoice.diagnostics_data['balance_table']['candidates'], [1, 1080000])

    def test_diagnostics_explain_the_missing_items(self):
        self.shopee_store.shopee_escrow_start_date = '2026-09-10'
        ready = self.make_fee('commission', 1000, state='ready')
        review = self.make_fee('commission', 2000, state='to_review')
        review.escrow_id.write({'review_reason': 'Synthetic review reason'})
        unlinked = self.make_fee('commission', 3000, link=False)
        touched = self.make_fee('commission', 4000)
        self.reconcile_partly(touched, 4000)
        elsewhere = self.make_fee('commission', 5000, account=self.adjust)
        only_service = self.make_fee('service', 324000)                   # posted, but no commission line
        rows = self.rows_of(ready, review, unlinked, touched, elsewhere, only_service)
        rows += [(only_service.escrow_id.order_sn, 'commission', 6000),
                 ('P9BEFORE', 'commission', 7000, '05/09/2026'), ('P9NOESCROW', 'commission', 1052000)]
        invoice = self.make_invoice(rows=rows)                             # commission 1,080,000 · service 324,000
        diag = invoice._diagnostics()
        reasons = {key: count for key, (count, _amount) in diag['missing_reasons'].items()}
        self.assertEqual(reasons, {'escrow_ready': 1, 'escrow_to_review': 1, 'unlinked': 1, 'reconciled': 1,
                                   'other': 1, 'no_fee_line': 1, 'before_start': 1, 'no_escrow': 1})
        self.assertEqual(diag['to_review_reasons'], {'Synthetic review reason': 1})
        self.assertEqual(diag['status_table']['missing_in_odoo'][0], 8)
        self.assertEqual(diag['status_table']['match'][0], 1)
        self.assertIn('Synthetic review reason', invoice.diagnostics_html)

    def test_diagnostics_refunds_and_lines_outside_the_list(self):
        fee = self.make_fee('commission', 1080000)
        refunded_on_books = self.make_fee('service', 50000)
        outside = self.make_fee('commission', 7000)                        # September, on the books, not listed
        rows = self.rows_of(fee) + [(refunded_on_books.escrow_id.order_sn, 'service', -50000, '28/09/2026'),
                                    ('P9REFUNDNOFEE', 'service', -20000, '28/09/2026'),
                                    ('P9SERVICE', 'service', 394000)]
        invoice = self.make_invoice(rows=rows)                             # service 394,000 − 70,000 = 324,000
        diag = invoice._diagnostics()
        self.assertEqual(diag['refunds_by_type'], {'service': 70000})
        self.assertEqual((diag['refund_orders'], diag['refund_without_fee']), (2, 1))
        self.assertEqual(diag['not_in_list'], (1, 7000))
        table = diag['balance_table']
        self.assertEqual(table['candidates'], (1, 1080000))
        self.assertEqual(table['not_in_list'][0], 2)                       # `outside` and the refunded service fee
        self.assertNotIn(outside, invoice._candidate_lines())

    def test_clearing_balance_table_buckets(self):
        candidate = self.make_fee('commission', 1000)
        partial = self.make_fee('commission', 2000)
        self.reconcile_partly(partial, 500)                                # 1,500 left, partly reconciled
        unlinked = self._fee_test_move(3000, self.clearing, self.shopee_partner)
        not_listed = self.make_fee('commission', 4000)
        other = self.make_fee('transaction', 5000)                         # a fee type of no invoice line
        invoice = self.make_invoice(itemised=False)
        table = invoice._clearing_balance_table(self.clearing, self.shopee_partner.commercial_partner_id,
                                                ['commission'], candidate.move_line_id.ids)
        self.assertEqual(table, {
            'candidates': (1, 1000), 'partial': (1, 1500), 'unlinked_items': (1, unlinked.balance),
            'not_in_list': (1, not_listed.move_line_id.balance), 'other_fee': (1, other.move_line_id.balance),
        })

    def test_clearing_balance_table_query_count_does_not_grow(self):
        invoice = self.make_invoice(itemised=False)
        vendor = self.shopee_partner.commercial_partner_id

        def table():
            self.env.flush_all()
            before = self.env.cr.sql_log_count
            result = invoice._clearing_balance_table(self.clearing, vendor, ['commission'], [])
            return self.env.cr.sql_log_count - before, result

        self.make_fees_bulk('transaction', [1000, 1000])
        small_queries, small = table()
        self.make_fees_bulk('transaction', [1000] * 20)                    # twenty more unreconciled lines
        large_queries, large = table()
        self.assertEqual(small_queries, 1)
        self.assertEqual(small_queries, large_queries)
        self.assertEqual(large['other_fee'][0] - small['other_fee'][0], 20)
        self.assertAlmostEqual(large['other_fee'][1] - small['other_fee'][1], 20000)

    def test_recompute_rights_and_states(self):
        invoice = self.make_invoice()
        plain = new_test_user(self.env, login='sp_plain2', groups='base.group_user')
        with self.assertRaises(AccessError):
            invoice.with_user(plain).action_recompute()
        invoice._sudo_internal().write({'state': 'settled'})
        with self.assertRaises(UserError):
            invoice.with_user(self.accountant).action_recompute()

    def test_recompute_needs_the_list(self):
        invoice = self.make_invoice(itemised=False)
        with self.assertRaises(UserError):
            invoice.with_user(self.accountant).action_recompute()

    def test_end_to_end_with_the_real_phase_7_pipeline(self):
        sn = 'TEST-ESCROW-INVOICE-01'
        detail = {'order_sn': sn, 'order_income': {
            'original_cost_of_goods_sold': 100000, 'credit_card_transaction_fee': 2160,
            'seller_transaction_fee': 2160, 'commission_fee': 10800, 'service_fee': 5400,
            'escrow_amount': 81640, 'escrow_amount_after_adjustment': 81640,
        }}
        order = self.make_order(sn, 100000)
        self.invoice(order)
        escrow = self.sync(sn, detail=detail)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        wanted = escrow.line_ids.filtered(lambda line: line.fee_type in ('commission', 'service', 'transaction'))
        invoice = self.make_invoice(rows=self.rows_of(*wanted))
        self.assertEqual(invoice._candidate_lines(), wanted)
        self.assertEqual(set(invoice.item_ids.mapped('status')), {'match'})
        self.assertEqual(invoice._settlement_figures()['V'], 0)
