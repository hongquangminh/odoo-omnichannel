# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,too-many-public-methods
"""Per-rate tax bill creation and per-line "Kiểm bill" check."""

from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command

from .common import ShopeeInvoiceCase


class TestInvoiceBill(ShopeeInvoiceCase):

    def _billed(self, **kwargs):
        invoice = self.make_invoice(**kwargs)
        invoice.with_user(self.accountant).action_create_bill()
        return invoice

    def _product_lines(self, bill):
        return bill.invoice_line_ids.filtered(lambda line: line.display_type == 'product')

    def _payable(self, bill):
        return bill.line_ids.filtered(lambda line: line.display_type == 'payment_term')

    def _post(self, invoice):
        return invoice._internal(invoice.bill_id)._post(soft=False)

    def _add_10_percent_tax(self):
        self.shopee_store.shopee_invoice_tax_ids = [Command.set((self.vat_tax | self.vat_tax_10).ids)]

    def test_bill_equals_the_xml_and_is_never_posted(self):
        invoice = self._billed()
        bill = invoice.bill_id
        self.assertEqual(invoice.state, 'billed')
        self.assertEqual((bill.move_type, bill.state), ('in_invoice', 'draft'))
        self.assertEqual(bill.partner_id, self.shopee_partner)
        self.assertEqual(bill.journal_id, self.bill_journal)
        self.assertEqual(bill.ref, '1K26TAC-1000001')
        self.assertEqual((bill.invoice_date, bill.date), (invoice.invoice_date, invoice.accounting_date))
        self.assertEqual((bill.amount_untaxed, bill.amount_tax, bill.amount_total), (1500000, 120000, 1620000))
        lines = self._product_lines(bill)
        self.assertEqual(sorted(lines.mapped('account_id.id')),
                         sorted(self.exp_accounts[key].id for key in ('commission', 'service', 'transaction')))
        self.assertEqual(lines.tax_ids, self.vat_tax)
        payable = self._payable(bill)
        self.assertEqual((len(payable), payable.account_id, payable.balance), (1, self.clearing, -1620000))
        self.assertFalse(invoice.bill_problems)
        self.assertEqual(self.env['ir.attachment'].search_count(
            [('res_model', '=', 'account.move'), ('res_id', '=', bill.id)]), 1)

    def test_the_sample_invoice_matches_odoo_to_the_dong(self):
        lines = (('commission', 660735358, 52858829), ('service', 188950819, 15116066),
                 ('transaction', 200555725, 16044458))
        invoice = self._billed(lines=lines)
        bill = invoice.bill_id
        self.assertEqual((bill.amount_tax, bill.amount_total), (84019353, 1134261255))
        self.assertEqual(self._payable(bill).balance, -1134261255)

    def test_an_ams_invoice_bills_on_the_ams_account(self):
        invoice = self._billed(lines=(('ams', 52325554, 4186044),), month='08/2026', number='7000001')
        self.assertEqual(self._product_lines(invoice.bill_id).account_id, self.exp_accounts['ams'])
        self.assertEqual(invoice.bill_id.amount_total, 56511598)

    def test_only_a_draft_invoice_gets_a_bill_and_only_one(self):
        invoice = self._billed()
        with self.assertRaises(UserError):
            invoice.with_user(self.accountant).action_create_bill()

    def _assert_bill_blocked(self, break_it, fragment=None, **kwargs):
        invoice = self.make_invoice(**kwargs)
        break_it(invoice)
        with self.assertRaises(UserError) as ctx:
            invoice.with_user(self.accountant).action_create_bill()
        if fragment:
            self.assertIn(fragment, str(ctx.exception))
        self.assertEqual((invoice.state, invoice.bill_id.id), ('draft', False))

    def test_blocked_without_the_itemised_list(self):
        self._assert_bill_blocked(lambda inv: None, 'Upload the itemised file', itemised=False)

    def test_blocked_when_an_item_was_changed_behind_the_orm(self):
        def tamper(invoice):
            self.env.cr.execute('UPDATE omni_shopee_fee_invoice_item SET refund_amount = 1 WHERE id = %s',
                                [invoice.item_ids[0].id])
            self.env.invalidate_all()
        self._assert_bill_blocked(tamper, 'changed outside the import flow')

    def test_blocked_when_the_vendor_mst_no_longer_matches_the_invoice(self):
        self._assert_bill_blocked(lambda inv: self.shopee_partner.write({'vat': '0999999999'}), 'Seller tax ID')

    def test_blocked_when_the_company_mst_no_longer_matches_the_invoice(self):
        self._assert_bill_blocked(lambda inv: self.env.company.partner_id.write({'vat': '0300000077'}),
                                  'Buyer tax ID')

    def test_blocked_by_a_line_without_a_fee_type(self):
        self._assert_bill_blocked(lambda inv: inv.line_ids[0]._sudo_internal().write({'fee_type': False}))

    def test_blocked_without_a_period(self):
        self._assert_bill_blocked(lambda inv: inv.write({'period_from': False, 'period_to': False}))

    def test_blocked_by_a_tax_rate_that_differs_from_the_configured_tax(self):
        # 5% is never configured; 10% is a valid rate once vat_tax_10 is configured.
        self._assert_bill_blocked(lambda inv: inv.line_ids[0]._sudo_internal().write({'tax_rate': 5.0}),
                                  'No configured tax')

    def test_blocked_by_a_fee_type_booked_on_its_own_account(self):
        self._assert_bill_blocked(
            lambda inv: self.shopee_store.write({'shopee_fee_account_service_id': self.adjust.id}))

    def test_blocked_by_round_globally(self):
        self._assert_bill_blocked(
            lambda inv: self.env.company.write({'tax_calculation_rounding_method': 'round_globally'}))

    def test_the_bill_check_names_every_deviation(self):
        invoice = self._billed()
        bill = invoice.bill_id
        self.assertEqual(invoice._bill_problems(bill), [])

        def problems():
            return '\n'.join(invoice._bill_problems(bill))

        line = self._product_lines(bill)[0]
        old_price = line.price_unit
        line.price_unit = old_price + 1000                                    # changed price
        self.assertIn('untaxed', problems())
        line.price_unit = old_price
        self.assertEqual(invoice._bill_problems(bill), [])
        other_payable = self.env['account.account'].create({
            'name': 'Other payable', 'code': 'SPPAY2', 'account_type': 'liability_payable', 'reconcile': True})
        self._payable(bill).account_id = other_payable                        # payable moved off the clearing account
        self.assertIn('provisional payable', problems())
        self._payable(bill).account_id = self.clearing
        line.account_id = self.outstanding                                    # expense line moved to a wallet account
        self.assertIn('wallet', problems())
        line.account_id = self.exp_accounts['commission']
        line.tax_ids = [Command.set([])]                                      # tax removed
        self.assertIn('tax', problems())
        line.tax_ids = [Command.set(self.vat_tax.ids)]
        self.assertEqual(invoice._bill_problems(bill), [])
        extra_account = self.env['account.account'].create({
            'name': 'Extra expense', 'code': 'SPEXA', 'account_type': 'expense'})
        bill.write({'invoice_line_ids': [
            (0, 0, {'name': 'Extra commission', 'account_id': extra_account.id, 'quantity': 1,
                    'price_unit': 1000, 'tax_ids': [(6, 0, self.vat_tax.ids)]}),
            (0, 0, {'name': 'Extra zero', 'account_id': extra_account.id, 'quantity': 1,
                    'price_unit': 0, 'tax_ids': [(6, 0, self.vat_tax.ids)]}),
        ]})
        self.assertIn('extra line', problems())                                # extra lines are named
        self.assertIn('Extra commission', problems())
        self.assertIn('Extra zero', problems())
        self._product_lines(bill).filtered(lambda line: line.name in ('Extra commission', 'Extra zero')).unlink()
        self.assertEqual(invoice._bill_problems(bill), [])
        line.unlink()                                                         # a line deleted: missing line
        self.assertIn('no matching line', problems())

    def test_changing_an_expense_account_is_caught(self):
        invoice = self._billed()
        extra = self.env['account.account'].create({'name': 'Other expense', 'code': 'SPEX9',
                                                    'account_type': 'expense'})
        self._product_lines(invoice.bill_id)[0].account_id = extra
        self.assertTrue(invoice._bill_problems(invoice.bill_id))

    def test_action_check_bill_stores_the_problems(self):
        invoice = self._billed()
        self._product_lines(invoice.bill_id)[0].price_unit += 5
        invoice.with_user(self.accountant).action_check_bill()
        self.assertIn('untaxed', invoice.bill_problems)
        self._product_lines(invoice.bill_id)[0].price_unit -= 5
        invoice.with_user(self.accountant).action_check_bill()
        self.assertFalse(invoice.bill_problems)

    def test_bill_dates_are_checked_before_and_after_post(self):
        invoice = self._billed()
        bill = invoice.bill_id
        self.assertEqual(invoice._bill_problems(bill), [])
        bill.date = '2026-10-20'                                              # D1: reported before posting
        self.assertTrue(any('accounting date' in problem.lower() for problem in invoice._bill_problems(bill)))
        bill.date = False                                                     # a blank date is reported too
        self.assertTrue(any('accounting date' in problem.lower() for problem in invoice._bill_problems(bill)))
        bill.date = invoice.accounting_date
        self._post(invoice)
        self.assertEqual(invoice._bill_problems(bill), [])
        invoice._internal(bill).button_draft()
        bill.date = '2026-10-20'
        self.assertTrue(any('accounting date' in problem.lower()
                            for problem in invoice._bill_problems(bill)))

    def test_accounting_date_follows_a_draft_bill_and_is_frozen_after_posting(self):
        invoice = self._billed()
        invoice.with_user(self.accountant).write({'accounting_date': '2026-09-30'})
        self.assertEqual(invoice.bill_id.date, fields.Date.to_date('2026-09-30'))
        self._post(invoice)
        with self.assertRaises(UserError):
            invoice.with_user(self.accountant).write({'accounting_date': '2026-10-01'})

    def test_cancel_bill_deletes_a_draft_bill(self):
        invoice = self._billed()
        bill = invoice.bill_id
        with self.assertRaises(AccessError):
            invoice.with_user(self.accountant).action_cancel_bill()
        invoice.with_user(self.manager).action_cancel_bill()
        self.assertEqual((invoice.state, invoice.bill_id.id), ('draft', False))
        self.assertFalse(bill.exists())
        invoice.with_user(self.accountant).action_create_bill()
        self.assertEqual(invoice.state, 'billed')

    def test_cancel_bill_refuses_a_posted_bill(self):
        invoice = self._billed()
        self._post(invoice)
        with self.assertRaises(UserError):
            invoice.with_user(self.manager).action_cancel_bill()

    def test_detach_is_for_a_bill_posted_outside_the_flow(self):
        invoice = self._billed()
        with self.assertRaises(UserError):
            invoice.with_user(self.manager).action_detach_bill()              # still a draft: use cancel
        bill = invoice.bill_id
        self._post(invoice)
        with self.assertRaises(AccessError):
            invoice.with_user(self.accountant).action_detach_bill()
        invoice.with_user(self.manager).action_detach_bill()
        self.assertEqual((invoice.state, invoice.bill_id.id), ('draft', False))
        self.assertEqual(bill.state, 'posted')
        self.assertTrue(any(bill.name in (message.body or '') for message in invoice.message_ids))

    def test_invoice_with_10_percent_tax(self):
        self._add_10_percent_tax()
        invoice = self._billed(lines=(('commission', 1000000, 100000, 10),))
        self.assertEqual(self._product_lines(invoice.bill_id).tax_ids, self.vat_tax_10)
        self.assertEqual(invoice._bill_problems(invoice.bill_id), [])

    def test_two_fee_types_with_8_and_10_percent(self):
        self._add_10_percent_tax()
        invoice = self._billed(lines=(('commission', 1000000, 80000, 8), ('service', 500000, 50000, 10)))
        lines = self._product_lines(invoice.bill_id)
        self.assertEqual(lines.filtered(lambda line: line.account_id == self.exp_accounts['commission']).tax_ids,
                         self.vat_tax)
        self.assertEqual(lines.filtered(lambda line: line.account_id == self.exp_accounts['service']).tax_ids,
                         self.vat_tax_10)
        self.assertEqual(invoice._bill_problems(invoice.bill_id), [])

    def test_unconfigured_rate_refused_at_bill_creation(self):
        invoice = self.make_invoice(lines=(('commission', 1000000, 50000, 5),))
        with self.assertRaises(UserError) as ctx:
            invoice.with_user(self.accountant).action_create_bill()
        self.assertIn('5', str(ctx.exception))
        self.assertIn('Commission Fee', str(ctx.exception))
        self.assertEqual((invoice.state, invoice.bill_id.id), ('draft', False))

    def test_swapped_taxes_between_equal_untaxed_lines_are_caught(self):
        self._add_10_percent_tax()
        invoice = self._billed(lines=(('commission', 1000000, 80000, 8), ('service', 1000000, 100000, 10)))
        bill = invoice.bill_id
        lines = self._product_lines(bill)
        commission = lines.filtered(lambda line: line.account_id == self.exp_accounts['commission'])
        service = lines.filtered(lambda line: line.account_id == self.exp_accounts['service'])
        commission.tax_ids = [Command.set(self.vat_tax_10.ids)]               # the total stays equal
        service.tax_ids = [Command.set(self.vat_tax.ids)]
        invoice.with_user(self.accountant).action_check_bill()
        self.assertIn('Commission Fee', invoice.bill_problems)
        self.assertIn('Service Fee', invoice.bill_problems)

    def test_bill_actions_lock_invoice_rows_in_id_order(self):
        invoice_model = self.env['omni.shopee.fee.invoice']
        locked = []
        real = type(invoice_model)._lock_invoice_row

        def spy(record):
            locked.append(record.id)
            return real(record)

        first = self.make_invoice(number='1000101')
        second = self.make_invoice(number='1000102', month='10/2026')
        with patch.object(type(invoice_model), '_lock_invoice_row', spy):
            (second | first).with_user(self.accountant).action_create_bill()
        self.assertEqual(locked, [first.id, second.id])
        locked.clear()
        with patch.object(type(invoice_model), '_lock_invoice_row', spy):
            (second | first).with_user(self.manager).action_cancel_bill()
        self.assertEqual(locked, [first.id, second.id])
        (second | first).with_user(self.accountant).action_create_bill()
        self._post(first)
        self._post(second)
        locked.clear()
        with patch.object(type(invoice_model), '_lock_invoice_row', spy):
            (second | first).with_user(self.manager).action_detach_bill()
        self.assertEqual(locked, [first.id, second.id])

    def test_offsetting_per_line_tax_deviations_are_caught(self):
        self._add_10_percent_tax()
        invoice = self._billed(lines=(('commission', 100006, 8001, 8), ('service', 100000, 9999, 10)))
        problems = '\n'.join(invoice._bill_problems(invoice.bill_id))
        self.assertIn('Commission Fee', problems)
        self.assertIn('Service Fee', problems)

    def test_valid_rounding_cases_pass(self):
        invoice = self._billed(lines=(('commission', 100006, 8000, 8), ('service', 100007, 8001, 8)))
        self.assertEqual(invoice._bill_problems(invoice.bill_id), [])

    def test_swapped_taxes_with_shared_account_and_equal_amount_change_nothing(self):
        # Both fee types on one expense account with the same untaxed amount: swapping the taxes leaves the
        # multiset of (untaxed, tax, tax amount, total) identical, so the check reports nothing.
        self._add_10_percent_tax()
        shared = self.exp_accounts['commission']
        self.shopee_store.shopee_invoice_account_service_id = shared
        invoice = self._billed(lines=(('commission', 1000000, 80000, 8), ('service', 1000000, 100000, 10)))
        lines = self._product_lines(invoice.bill_id)
        commission = lines.filtered(lambda line: line.tax_ids == self.vat_tax)
        service = lines.filtered(lambda line: line.tax_ids == self.vat_tax_10)
        commission.tax_ids = [Command.set(self.vat_tax_10.ids)]
        service.tax_ids = [Command.set(self.vat_tax.ids)]
        self.assertEqual(invoice._bill_problems(invoice.bill_id), [])

    def test_swapped_taxes_in_a_shared_account_group_with_different_amounts_are_caught(self):
        self._add_10_percent_tax()
        shared = self.exp_accounts['commission']
        self.shopee_store.shopee_invoice_account_service_id = shared
        invoice = self._billed(lines=(('commission', 1000000, 80000, 8), ('service', 500000, 50000, 10)))
        lines = self._product_lines(invoice.bill_id)
        commission = lines.filtered(lambda line: line.tax_ids == self.vat_tax)
        service = lines.filtered(lambda line: line.tax_ids == self.vat_tax_10)
        commission.tax_ids = [Command.set(self.vat_tax_10.ids)]
        service.tax_ids = [Command.set(self.vat_tax.ids)]
        self.assertTrue(invoice._bill_problems(invoice.bill_id))

    def test_bill_line_order_does_not_matter(self):
        self._add_10_percent_tax()
        invoice = self._billed(lines=(('commission', 1000000, 80000, 8), ('service', 1000000, 100000, 10)))
        bill = invoice.bill_id
        lines = self._product_lines(bill)
        lines[0].sequence = 20
        lines[1].sequence = 10
        self.assertEqual(invoice._bill_problems(bill), [])
        commission = lines.filtered(lambda line: line.account_id == self.exp_accounts['commission'])
        service = lines.filtered(lambda line: line.account_id == self.exp_accounts['service'])
        commission.tax_ids = [Command.set(self.vat_tax_10.ids)]
        service.tax_ids = [Command.set(self.vat_tax.ids)]
        self.assertTrue(invoice._bill_problems(bill))                         # before confirmation
        self._post(invoice)
        self.assertTrue(invoice._bill_problems(bill))                         # and after posting
