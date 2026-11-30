# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,too-many-public-methods
"""State guards: the bill, the settlement entries and the partials belong to the fee invoice flow."""

from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.service.model import call_kw
from odoo.tests.common import new_test_user

from ..const import SHOPEE_INVOICE_KEY, _INVOICE_GRANT
from ..models.omni_shopee_invoice_locked import internal_granted
from .common import ShopeeInvoiceCase


class TestInvoiceGuards(ShopeeInvoiceCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.billing = new_test_user(
            cls.env, login='si_billing', groups='account.group_account_invoice',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])

    def internal(self, records):
        """``records`` under the internal grant: what the invoice actions do to the accounting documents."""
        return self.env['omni.shopee.fee.invoice']._internal(records)

    def _billed(self, number='1000001'):
        invoice = self.make_invoice(number=number)
        invoice.with_user(self.accountant).action_create_bill()
        return invoice

    def _frozen(self, state='settling', number='1000001'):
        invoice = self._billed(number)
        self.internal(invoice.bill_id)._post(soft=False)
        invoice._sudo_internal().write({'state': state})
        return invoice, invoice.bill_id

    def _product_line(self, bill):
        return bill.invoice_line_ids.filtered(lambda item: item.display_type == 'product')[0]

    def _entry(self, amount=5, other=None):
        """A posted two-line entry on the clearing account (stands for the refund or the variance entry)."""
        entry = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.misc_journal.id, 'date': '2026-10-04',
            'line_ids': [Command.create({'account_id': self.clearing.id, 'partner_id': self.shopee_partner.id,
                                         'credit': amount}),
                         Command.create({'account_id': (other or self.adjust).id, 'debit': amount})]})
        entry.action_post()
        return entry

    def _settlement_with_partial(self, invoice, writeoff=None, refund=None):
        """A settlement in force that owns one real partial (made by hand on two clearing items)."""
        fee = self.make_fee('commission', 1000)
        self.reconcile_partly(fee, 400)
        partial = fee.move_line_id.matched_credit_ids
        self.assertEqual(len(partial), 1)
        settlement = self.env['omni.shopee.fee.invoice.settlement']._sudo_internal().create({
            'invoice_id': invoice.id, 'bill_id': invoice.bill_id.id, 'resolution': 'carry_over',
            'partial_ids': [Command.set(partial.ids)], 'partial_snapshot': [{'id': partial.id}],
            'writeoff_move_id': writeoff.id if writeoff else False,
            'refund_move_id': refund.id if refund else False})
        return settlement, partial, fee

    # -- billed ----------------------------------------------------------------------------------------
    def test_a_billed_bill_cannot_be_posted_cancelled_or_deleted_outside_the_flow(self):
        invoice = self._billed()
        bill = invoice.bill_id
        for user in (self.accountant, self.manager):
            for label, action in (('post', lambda b: b.action_post()), ('post private', lambda b: b._post(soft=False)),
                                  ('cancel', lambda b: b.button_cancel()), ('unlink', lambda b: b.unlink())):
                with self.subTest(user=user.login, action=label), self.assertRaises(UserError):
                    action(bill.with_user(user))
        with self.assertRaises(UserError):
            bill.sudo().action_post()                       # superuser alone is not the grant
        self.assertEqual(bill.state, 'draft')

    def test_state_cannot_be_written_directly_even_over_rpc(self):
        # core does not stop write({'state': 'posted'}) on a draft bill; the guard must
        invoice = self._billed()
        bill = invoice.bill_id
        for value in ('posted', 'cancel'):
            for user in (self.accountant, self.manager):
                with self.subTest(value=value, user=user.login):
                    with self.assertRaises(UserError):
                        bill.with_user(user).write({'state': value})
                    with self.assertRaises(UserError):
                        call_kw(self.env['account.move'].with_user(user), 'write', [[bill.id], {'state': value}], {})
            with self.subTest(value=value, user='sudo'), self.assertRaises(UserError):
                bill.sudo().write({'state': value})
        self.assertEqual(bill.state, 'draft')
        self.assertFalse(bill.name and bill.name != '/')    # no document number was given out
        bill.with_user(self.accountant).write({'state': 'draft'})   # the same value is not a change

    def test_identity_fields_are_fixed_but_the_lines_stay_editable(self):
        invoice = self._billed()
        bill = invoice.bill_id
        other = self.env['res.partner'].create({'name': 'Other vendor'})
        for vals in ({'partner_id': other.id}, {'journal_id': self.misc_journal.id}, {'move_type': 'in_refund'},
                     {'currency_id': self.env.ref('base.USD').id}):
            with self.subTest(vals=vals), self.assertRaises(UserError):
                bill.with_user(self.accountant).write(vals)
        bill.with_user(self.accountant).write({'partner_id': self.shopee_partner.id})   # unchanged: allowed
        line = self._product_line(bill)
        line.with_user(self.accountant).write({'account_id': self.exp_accounts['service'].id})  # allowed at billed

    def test_billed_bill_keeps_date_invoice_date_ref_and_lines_editable(self):
        # N5, adapted to D1: the guard leaves these fields to the accountant; "Kiểm bill" reports every deviation,
        # and a changed accounting date is reported both before and after posting.
        invoice = self._billed()
        bill = invoice.bill_id.with_user(self.accountant)
        line = self._product_line(bill)
        bill.write({'date': '2026-10-20', 'invoice_date': '2026-10-21', 'ref': 'changed'})
        line.write({'price_unit': line.price_unit + 1000})
        self.assertEqual((bill.date.isoformat(), bill.invoice_date.isoformat(), bill.ref),
                         ('2026-10-20', '2026-10-21', 'changed'))
        invoice.with_user(self.accountant).action_check_bill()
        for fragment in ('invoice date', 'reference', 'accounting date', 'untaxed', 'does not match the bill'):
            self.assertIn(fragment, invoice.bill_problems.lower(), fragment)
        self.assertTrue(any('accounting date' in problem.lower() for problem in invoice._bill_problems(bill)))
        bill.write({'date': False})                                               # a blank date is reported too
        self.assertTrue(any('accounting date' in problem.lower() for problem in invoice._bill_problems(bill)))
        bill.write({'date': invoice.accounting_date, 'invoice_date': invoice.invoice_date, 'ref': invoice._bill_ref(),
                    'invoice_line_ids': [Command.update(line.id, {'price_unit': line.price_unit - 1000})]})
        self.assertEqual(invoice._bill_problems(bill), [])
        self.internal(bill)._post(soft=False)
        self.assertEqual(invoice._bill_problems(bill, posted=True), [])
        self.internal(bill).button_draft()                                        # core locks the date of a posted bill
        bill.write({'date': '2026-10-20'})                                        # still billed: still editable
        self.assertTrue(any('accounting date' in problem.lower()
                            for problem in invoice._bill_problems(bill, posted=True)))

    def test_guard_applies_to_user_without_invoice_rights(self):
        invoice = self._billed()
        bill = invoice.bill_id
        other = self.env['res.partner'].create({'name': 'Other vendor'})
        for label, attempt in (('post', lambda b: b.action_post()), ('cancel', lambda b: b.button_cancel()),
                               ('unlink', lambda b: b.unlink()),
                               ('partner', lambda b: b.write({'partner_id': other.id}))):
            with self.subTest(attempt=label), self.assertRaises(UserError) as caught:
                attempt(bill.with_user(self.billing))
            self.assertIsNot(type(caught.exception), AccessError)
        self.assertEqual((bill.state, bill.partner_id), ('draft', self.shopee_partner))

    def test_a_billing_only_user_has_no_door_into_the_settlement_flow(self):
        invoice = self._billed()
        bill = invoice.bill_id
        for label, attempt in (('read invoice', lambda: invoice.with_user(self.billing).read(['name'])),
                               ('read items', lambda: invoice.item_ids.with_user(self.billing).read(['order_sn'])),
                               ('post the bill', lambda: bill.with_user(self.billing).action_post()),
                               ('cancel the bill', lambda: bill.with_user(self.billing).button_cancel()),
                               ('write the state', lambda: bill.with_user(self.billing).write({'state': 'posted'}))):
            with self.subTest(attempt=label), self.assertRaises((AccessError, UserError)):
                attempt()
        self.assertEqual(bill.state, 'draft')

    def test_forged_context_without_su_does_not_open_the_guard(self):
        invoice = self._billed()
        bill = invoice.bill_id.with_user(self.accountant).with_context(shopee_invoice_unfreeze=True)
        with self.assertRaises(UserError):
            bill.action_post()
        with self.assertRaises(UserError):
            bill.write({'state': 'posted'})

    def test_forged_context_with_sudo_does_not_open_the_guard(self):
        # H1: `env.su and context[shopee_invoice_unfreeze]` is forgeable over RPC when a path runs sudo() and
        # keeps the caller context. The grant must be a server-side sentinel the client cannot reproduce.
        invoice, _bill = self._frozen('settled')
        _settlement, partial, _fee = self._settlement_with_partial(invoice)
        with self.assertRaises(UserError):
            invoice.sudo().with_context(shopee_invoice_unfreeze=True).write({'state': 'draft'})
        with self.assertRaises(UserError):
            partial.sudo().with_context(shopee_invoice_unfreeze=True).unlink()
        self.assertEqual(invoice.state, 'settled')
        self.assertTrue(partial.exists())
        invoice._sudo_internal().write({'state': 'draft'})      # the internal grant still opens the door
        self.internal(partial).unlink()
        self.assertFalse(partial.exists())

    def test_internal_grant_needs_the_sentinel_and_su(self):
        # H1, direct: only the module sentinel plus server-side elevation is a grant; any forgeable JSON value is not.
        model = self.env['omni.shopee.fee.invoice']
        self.assertFalse(internal_granted(model.sudo().with_context(**{SHOPEE_INVOICE_KEY: True}).env))
        self.assertFalse(internal_granted(model.sudo().with_context(**{SHOPEE_INVOICE_KEY: '1'}).env))
        self.assertTrue(internal_granted(model.sudo().with_context(**{SHOPEE_INVOICE_KEY: _INVOICE_GRANT}).env))
        # the sentinel alone, without server-side elevation, is not a grant either
        self.assertFalse(internal_granted(
            model.with_user(self.manager).with_context(**{SHOPEE_INVOICE_KEY: _INVOICE_GRANT}).env))

    def test_the_internal_grant_opens_every_door(self):
        invoice = self._billed()
        bill = invoice.bill_id
        self.internal(bill)._post(soft=False)
        self.assertEqual(bill.state, 'posted')
        self.internal(bill).button_draft()
        self.internal(bill).button_cancel()
        self.assertEqual(bill.state, 'cancel')

    def test_ordinary_documents_are_untouched(self):
        bill = self.env['account.move'].create({
            'move_type': 'in_invoice', 'partner_id': self.shopee_partner.id, 'invoice_date': '2026-10-01',
            'invoice_line_ids': [Command.create({'name': 'x', 'account_id': self.exp_accounts['service'].id,
                                                 'quantity': 1, 'price_unit': 100})]})
        bill.action_post()
        bill.button_draft()
        bill.button_cancel()
        bill.button_draft()
        self.assertEqual(bill.state, 'draft')
        spare = bill.copy()
        spare.unlink()                                       # a document never posted can still be deleted
        self.assertFalse(spare.exists())

    def test_unrelated_writes_do_not_query_the_ownership(self):
        move = self.env['account.move'].create({'move_type': 'entry', 'journal_id': self.misc_journal.id})
        with patch.object(type(self.env['omni.shopee.fee.invoice']), '_shopee_invoice_guard_scope',
                          side_effect=AssertionError('ownership queried for an unrelated write')):
            move.write({'narration': 'x'})

    # -- settling / settled ----------------------------------------------------------------------------
    def _assert_bill_is_frozen(self, state):
        _invoice, bill = self._frozen(state)
        line = self._product_line(bill)
        payable = bill.line_ids.filtered(lambda item: item.display_type == 'payment_term')
        attempts = {
            'button_draft': bill.button_draft,
            'button_cancel': bill.button_cancel,
            'reverse': bill._reverse_moves,
            'unlink': bill.unlink,
            'state': lambda: bill.write({'state': 'draft'}),
            'date': lambda: bill.write({'date': '2026-10-30'}),
            'ref': lambda: bill.write({'ref': 'changed'}),
            'line price': lambda: line.write({'price_unit': 1}),
            'line account': lambda: line.write({'account_id': self.exp_accounts['service'].id}),
            'payable account': lambda: payable.write({'account_id': self.adjust.id}),
            'line delete': line.unlink,
            'line add': lambda: self.env['account.move.line'].create({
                'move_id': bill.id, 'name': 'extra', 'account_id': self.exp_accounts['service'].id,
                'quantity': 1, 'price_unit': 1}),
            'line commands': lambda: bill.write({'invoice_line_ids': [Command.delete(line.id)]}),
        }
        for label, attempt in attempts.items():
            with self.subTest(state=state, attempt=label), self.assertRaises(UserError):
                attempt()
        bill.message_post(body='notes stay possible')

    def _assert_lines_cannot_cross_a_frozen_bill(self, state, number):
        invoice, bill = self._frozen(state, number)
        stray = self.env['account.move'].create({
            'move_type': 'in_invoice', 'partner_id': self.shopee_partner.id, 'invoice_date': '2026-10-01',
            'invoice_line_ids': [Command.create({'name': 'x', 'account_id': self.exp_accounts['service'].id,
                                                 'quantity': 1, 'price_unit': 100})]})
        stray_line = self._product_line(stray)
        inside = self._product_line(bill)
        for user in (self.accountant, self.manager):
            with self.subTest(user=user.login, way='in'), self.assertRaises(UserError) as moved_in:
                stray_line.with_user(user).write({'move_id': bill.id})
            self.assertIn(invoice.name, str(moved_in.exception))        # refused by the guard, not by core
            with self.subTest(user=user.login, way='out'), self.assertRaises(UserError):
                inside.with_user(user).write({'move_id': stray.id})
        self.assertEqual((stray_line.move_id, inside.move_id), (stray, bill))

    def test_a_line_cannot_be_moved_into_or_out_of_a_frozen_bill(self):
        self._assert_lines_cannot_cross_a_frozen_bill('settling', '1000001')
        self._assert_lines_cannot_cross_a_frozen_bill('settled', '1000002')      # two invoices: two numbers

    def test_a_line_cannot_be_added_to_a_frozen_draft_entry_that_core_still_accepts(self):
        # core refuses new lines on a posted move and re-syncs the lines of a bill (which hits the write and unlink
        # guards); a note on a draft entry has no amount and no sync, so only the create guard can stop it
        invoice = self._billed()
        entry = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.misc_journal.id, 'date': '2026-10-04',
            'line_ids': [Command.create({'account_id': self.clearing.id, 'partner_id': self.shopee_partner.id,
                                         'credit': 5}),
                         Command.create({'account_id': self.adjust.id, 'debit': 5})]})
        self.assertEqual(entry.state, 'draft')
        self._settlement_with_partial(invoice, writeoff=entry)
        for user in (self.accountant, self.manager):
            with self.subTest(user=user.login), self.assertRaises(UserError) as refused:
                self.env['account.move.line'].with_user(user).create({
                    'move_id': entry.id, 'name': 'extra', 'display_type': 'line_note'})
            self.assertIn(invoice.name, str(refused.exception))
        self.assertFalse(entry.line_ids.filtered(lambda line: line.display_type == 'line_note'))

    def test_a_settling_bill_is_frozen(self):
        self._assert_bill_is_frozen('settling')

    def test_a_settled_bill_is_frozen(self):
        self._assert_bill_is_frozen('settled')

    def test_a_partial_of_a_settlement_in_force_cannot_be_removed(self):
        invoice, _bill = self._frozen('settled')
        _settlement, partial, fee = self._settlement_with_partial(invoice)
        with self.assertRaises(UserError):
            partial.unlink()
        with self.assertRaises(UserError):
            fee.move_line_id.remove_move_reconcile()
        self.assertTrue(partial.exists())
        self.internal(partial).unlink()                       # the cancel-settlement path
        self.assertFalse(partial.exists())

    def test_a_partial_of_a_settlement_in_force_cannot_be_rewritten(self):
        invoice, _bill = self._frozen('settled')
        settlement, partial, _fee = self._settlement_with_partial(invoice)
        other = self.make_fee('commission', 50).move_line_id
        names = ['amount', 'debit_amount_currency', 'credit_amount_currency', 'debit_move_id', 'credit_move_id']
        before = partial.read(names)
        for user in (self.accountant, self.manager):
            for label, vals in (('amount', {'amount': 100}), ('debit amount', {'debit_amount_currency': 100}),
                                ('credit amount', {'credit_amount_currency': 100}),
                                ('debit line', {'debit_move_id': other.id}),
                                ('credit line', {'credit_move_id': other.id})):
                with self.subTest(user=user.login, field=label), self.assertRaises(UserError):
                    call_kw(self.env['account.partial.reconcile'].with_user(user), 'write', [partial.ids, vals], {})
        self.assertEqual(partial.read(names), before)
        partial.write({'amount': partial.amount})             # the same value is not a change
        settlement._sudo_internal().write({'cancelled_at': '2026-10-05 00:00:00'})
        partial.write({'amount': 300})                        # free again once the settlement is cancelled

    def _assert_entry_frozen_while_in_force(self, kind):
        invoice, _bill = self._frozen('settled')
        entry = self._entry()
        settlement, partial, _fee = self._settlement_with_partial(invoice, **{kind: entry})
        line = entry.line_ids[0]
        for label, attempt in (('button_draft', entry.button_draft), ('button_cancel', entry.button_cancel),
                               ('unlink', entry.unlink), ('state', lambda: entry.write({'state': 'draft'})),
                               ('reverse', entry._reverse_moves),
                               ('line amount', lambda: line.write({'credit': 6})),
                               ('rpc state', lambda: call_kw(self.env['account.move'].with_user(self.manager),
                                                             'write', [entry.ids, {'state': 'draft'}], {}))):
            with self.subTest(kind=kind, attempt=label), self.assertRaises(UserError):
                attempt()
        settlement._sudo_internal().write({'cancelled_at': '2026-10-05 00:00:00'})
        entry.button_draft()                                  # free again once the settlement is cancelled
        partial.unlink()

    def test_the_refund_entry_of_a_settlement_in_force_is_frozen(self):
        self._assert_entry_frozen_while_in_force('refund')

    def test_the_variance_entry_of_a_settlement_in_force_is_frozen(self):
        self._assert_entry_frozen_while_in_force('writeoff')

    def test_after_detach_the_bill_belongs_to_nobody(self):
        invoice = self._billed()
        bill = invoice.bill_id
        self.internal(bill)._post(soft=False)
        invoice.with_user(self.manager).action_detach_bill()
        bill.with_user(self.accountant).button_draft()        # an ordinary document again
        self.assertEqual(bill.state, 'draft')
