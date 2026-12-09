# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-function-docstring,protected-access,too-many-public-methods,c-extension-no-member,invalid-name
"""Wizards, computed helpers and views of the Shopee fee invoice."""

from datetime import timedelta
from unittest.mock import patch

from lxml import etree

from odoo.exceptions import AccessError, UserError
from odoo.tests import Form
from odoo.tools.safe_eval import safe_eval

from .common import ShopeeInvoiceCase


class TestInvoiceUi(ShopeeInvoiceCase):
    """Ported from XEDAP, adapted to the omni names and English messages."""

    def _wizard(self, invoice, user=None):
        action = invoice.with_user(user or self.manager).action_open_confirm_wizard()
        self.assertEqual(action['res_model'], 'omni.shopee.fee.invoice.confirm.wizard')
        return self.env['omni.shopee.fee.invoice.confirm.wizard'].with_user(user or self.manager).browse(
            action['res_id'])

    # -- confirmation wizard ---------------------------------------------------------------------------
    def test_wizard_shows_g_r_d_v_and_confirms_an_exact_settlement(self):
        invoice, _fees = self.billed_case(commission=1180000, listed=(1180000, 324000, 216000), refunds=((0, 100000),))
        wizard = self._wizard(invoice)
        self.assertEqual((wizard.invoice_total, wizard.refund_total, wizard.candidates_total, wizard.variance,
                          wizard.candidate_count), (1620000, 100000, 1720000, 0, 3))
        self.assertEqual((wizard.mode, wizard.needs_ack, wizard.blockers), ('auto', False, False))
        self.assertIn('commission', wizard.type_lines)
        money = invoice.company_id.currency_id.format                      # amounts come with the currency
        self.assertIn(f'invoice {money(1080000)}, itemised {money(1180000)}, refunds {money(100000)}',
                      wizard.type_lines)
        self.assertNotIn('1180000.0', wizard.type_lines)
        action = wizard.action_confirm()
        self.assertEqual(action['res_model'], 'omni.shopee.fee.invoice')
        self.assertEqual((invoice.state, invoice.confirmed_resolution), ('settling', 'none'))

    def test_wizard_asks_for_a_choice_and_an_acknowledgement_above_the_tolerance(self):
        invoice, _fees = self.billed_case(transaction=100000)              # V = +116,000
        wizard = self._wizard(invoice)
        self.assertEqual((wizard.mode, wizard.resolution, wizard.needs_ack), ('choose', 'carry_over', True))
        with self.assertRaises(UserError):
            wizard.action_confirm()                                         # not acknowledged
        wizard.write({'ack': True, 'resolution': 'write_off'})
        with self.assertRaises(UserError):
            wizard.action_confirm()                                         # reason missing
        wizard.write({'reason': 'Shopee calculated it differently'})
        wizard.action_confirm()
        self.assertEqual((invoice.state, invoice.confirmed_resolution, invoice.confirmed_reason),
                         ('settling', 'write_off', 'Shopee calculated it differently'))

    def test_wizard_shows_the_blockers(self):
        invoice = self.make_invoice()                                       # invented orders: nothing on the books
        invoice.with_user(self.accountant).action_create_bill()
        wizard = self._wizard(invoice)
        self.assertIn('No fee line of the itemised list is on the books', wizard.blockers)
        self.assertIn(f'total {invoice.company_id.currency_id.format(0)})', wizard.blockers)
        with self.assertRaises(UserError):
            wizard.action_confirm()
        self.assertEqual(invoice.state, 'billed')

    def test_only_a_manager_opens_the_wizard(self):
        invoice, _fees = self.billed_case()
        with self.assertRaises(AccessError):
            invoice.with_user(self.accountant).action_open_confirm_wizard()

    # -- reason wizard ---------------------------------------------------------------------------------
    def test_reason_wizard_cancels_the_settlement(self):
        invoice, _fees = self.billed_case()
        self.settle(invoice)
        action = invoice.with_user(self.manager).with_context(
            reason_action='cancel_settlement').action_open_reason_wizard()
        self.assertEqual(action['res_model'], 'omni.shopee.fee.invoice.reason.wizard')
        self.assertEqual(action['context']['default_invoice_id'], invoice.id)
        wizard = self.env['omni.shopee.fee.invoice.reason.wizard'].with_user(self.manager).create({
            'invoice_id': invoice.id, 'kind': 'cancel_settlement', 'reason': 'wrong figures'})
        wizard.action_confirm()
        self.assertEqual(invoice.state, 'draft')
        self.assertEqual(invoice.settlement_ids.cancel_reason, 'wrong figures')

    def test_reason_wizard_for_a_user_who_is_not_a_manager(self):
        invoice, _fees = self.billed_case()
        self.settle(invoice)
        wizard = self.env['omni.shopee.fee.invoice.reason.wizard'].with_user(self.accountant).create(
            {'invoice_id': invoice.id, 'kind': 'cancel_settlement', 'reason': 'x'})
        with self.assertRaises(AccessError):
            wizard.action_confirm()
        self.assertEqual(invoice.state, 'settled')

    def test_reason_wizard_needs_a_reason(self):
        invoice, _fees = self.billed_case()
        self.settle(invoice)
        wizard = self.env['omni.shopee.fee.invoice.reason.wizard'].with_user(self.manager).create(
            {'invoice_id': invoice.id, 'kind': 'cancel_settlement', 'reason': '  '})
        with self.assertRaises(UserError):
            wizard.action_confirm()
        self.assertEqual(invoice.state, 'settled')

    def test_reason_wizard_cancels_synchronously_and_enqueues_nothing(self):
        """Max: the wizard calls ``action_cancel_settlement`` itself, as XEDAP does; no job is queued."""
        invoice, _fees = self.billed_case()
        self.settle(invoice)
        jobs = self.env['queue.job'].sudo().search_count([])
        wizard = self.env['omni.shopee.fee.invoice.reason.wizard'].with_user(self.manager).create(
            {'invoice_id': invoice.id, 'kind': 'cancel_settlement', 'reason': 'wrong figures'})
        with patch.object(type(invoice), 'action_cancel_settlement', autospec=True,
                          side_effect=type(invoice).action_cancel_settlement) as cancel:
            wizard.action_confirm()
        self.assertEqual(cancel.call_count, 1)
        self.assertEqual(self.env['queue.job'].sudo().search_count([]), jobs)
        self.assertEqual(invoice.state, 'draft')

    def test_reason_wizard_cancels_in_the_invoice_company_with_a_forged_company_id(self):
        """A multi-company manager working in another company, with a forged ``company_id`` in the context, cancels
        through the wizard: the settlement is cancelled in the invoice's company."""
        invoice, _fees = self.billed_case()
        self.settle(invoice)
        bill = invoice.bill_id
        context = {'allowed_company_ids': [self.company_b.id, self.company.id], 'company_id': self.company_b.id}
        wizard = self.env['omni.shopee.fee.invoice.reason.wizard'].with_user(self.manager_ab).with_context(
            **context).create({'invoice_id': invoice.id, 'kind': 'cancel_settlement', 'reason': 'wrong figures'})
        seen = []
        real = type(invoice)._cancel_settlement_atomic

        def spy(this, reason):
            seen.append((this.env.company.id, 'company_id' in this.env.context))
            return real(this, reason)

        with patch.object(type(invoice), '_cancel_settlement_atomic', spy):
            action = wizard.action_confirm()
        self.assertEqual(seen, [(self.company.id, False)])
        self.assertEqual(action['res_id'], invoice.id)
        invoice.invalidate_recordset()
        self.assertEqual(invoice.state, 'draft')
        self.assertEqual(invoice.settlement_ids.cancelled_by, self.manager_ab)
        self.assertEqual((bill.company_id, bill.state), (self.company, 'cancel'))

    def _documents_of(self, invoice, user=None):
        wizard = self.env['omni.shopee.fee.invoice.reason.wizard'].with_user(user or self.manager).create(
            {'invoice_id': invoice.id, 'kind': 'cancel_settlement', 'reason': 'x'})
        return wizard, wizard.documents

    def test_reason_wizard_lists_the_documents_to_cancel_without_a_variance_entry(self):
        invoice, _fees = self.billed_case(commission=1180000, listed=(1180000, 324000, 216000), refunds=((0, 100000),))
        self.settle(invoice)
        settlement = invoice.settlement_ids
        self.assertTrue(settlement.refund_move_id)
        self.assertFalse(settlement.writeoff_move_id)
        _wizard, documents = self._documents_of(invoice)
        self.assertIn(invoice.bill_id.display_name, documents)
        self.assertIn(settlement.refund_move_id.display_name, documents)
        self.assertIn(f'{len(settlement.partial_ids)}', documents)
        self.assertNotIn('Variance entry', documents)

    def test_reason_wizard_lists_the_variance_entry_when_there_is_one(self):
        invoice, _fees = self.billed_case(transaction=100000)              # V = +116,000
        self.settle(invoice, resolution='write_off', reason='Shopee calculated it differently', ack=True)
        settlement = invoice.settlement_ids
        self.assertTrue(settlement.writeoff_move_id)
        _wizard, documents = self._documents_of(invoice)
        self.assertIn(invoice.bill_id.display_name, documents)
        self.assertIn(settlement.writeoff_move_id.display_name, documents)
        self.assertIn('Variance entry', documents)
        self.assertIn(f'{len(settlement.partial_ids)}', documents)

    def test_reason_wizard_lists_nothing_when_no_settlement_is_in_force(self):
        invoice, _fees = self.billed_case()
        _wizard, documents = self._documents_of(invoice)
        self.assertFalse(documents)

    # -- computed helpers ------------------------------------------------------------------------------
    def test_job_state_follows_the_queue_job(self):
        invoice, _fees = self.billed_case()
        self.assertFalse(invoice.job_state)
        invoice.with_user(self.manager).action_confirm_settle()
        self.assertEqual(invoice.job_state, 'pending')
        self.env.cr.execute("UPDATE queue_job SET state = 'failed' WHERE identity_key = %s",
                            [f'shopee_invoice_settle:{invoice.store_id.id}:{invoice.id}'])
        self.env['queue.job'].invalidate_model()
        invoice.invalidate_recordset(['job_state'])
        self.assertEqual(invoice.job_state, 'failed')

    def test_flags_name_what_is_missing(self):
        invoice = self.make_invoice(lines=(('commission', 1000000), ('Other fee 09/2026 demo', 300000)),
                                    itemised=False)
        self.assertIn('fee type', invoice.warnings_text)
        self.assertIn('itemised file', invoice.warnings_text)
        invoice.write({'period_from': False, 'period_to': False})
        invoice.invalidate_recordset(['warnings_text'])
        self.assertIn('fee period', invoice.warnings_text)
        fee = self.make_fee('commission', 1000000)
        listed = self.make_invoice(rows=self.rows_of(fee) + [('P9NOTHERE', 'commission', 80000)],
                                   number='1000002')                      # one item missing_in_odoo
        self.assertIn('missing in Odoo', listed.warnings_text)

    def test_form_read_runs_the_diagnostics_once(self):
        fee = self.make_fee('commission', 1000000)
        invoice = self.make_invoice(rows=self.rows_of(fee) + [('P9NOTHERE', 'commission', 80000)])
        Invoice = type(invoice)
        original, calls = Invoice._diagnostics, []

        def counting(record):
            calls.append(record.id)
            return original(record)

        invoice.invalidate_recordset(['warnings_text', 'diagnostics_html'])
        with patch.object(Invoice, '_diagnostics', counting):
            values = invoice.read(['warnings_text', 'diagnostics_html'])[0]
        self.assertIn('missing in Odoo', values['warnings_text'])
        self.assertIn('Missing fee details', values['diagnostics_html'])
        self.assertEqual(calls, [])

    def test_new_invoice_without_list_keeps_its_live_warnings(self):
        invoice = self.make_invoice(lines=(('commission', 1000000),), itemised=False)
        invoice.write({'period_from': False, 'period_to': False})
        invoice.invalidate_recordset(['warnings_text'])
        self.assertIn('fee period', invoice.warnings_text)
        self.assertIn('itemised file', invoice.warnings_text)
        self.assertFalse(invoice.diagnostics_data)
        self.assertFalse(invoice.diagnostics_key)
        self.assertFalse(invoice.diagnostics_html)

    def test_the_diagnostics_snapshot_cannot_be_written_directly(self):
        invoice = self.make_invoice()
        with self.assertRaisesRegex(UserError, 'Use invoice actions'):
            invoice.with_user(self.accountant).write({'diagnostics_data': {}})
        with self.assertRaisesRegex(UserError, 'Use invoice actions'):
            invoice.with_user(self.accountant).write({'diagnostics_key': 'x'})

    def test_changing_the_period_marks_the_diagnostics_out_of_date(self):
        stale = 'out of date'
        fee = self.make_fee('commission', 1000000)
        invoice = self.make_invoice(rows=self.rows_of(fee) + [('P9NOTHERE', 'commission', 80000)])
        self.assertIn('missing in Odoo', invoice.warnings_text)
        self.assertIn('Missing fee details', invoice.diagnostics_html)

        invoice.with_user(self.accountant).write({'period_to': invoice.period_to + timedelta(days=1)})
        invoice.invalidate_recordset(['warnings_text', 'diagnostics_html'])
        self.assertIn(stale, invoice.warnings_text)
        self.assertIn(stale, invoice.diagnostics_html)
        self.assertNotIn('missing in Odoo', invoice.warnings_text)
        self.assertNotIn('Missing fee details', invoice.diagnostics_html)

        invoice.with_user(self.accountant).action_recompute()
        invoice.invalidate_recordset(['warnings_text', 'diagnostics_html'])
        self.assertNotIn(stale, invoice.warnings_text)
        self.assertNotIn(stale, invoice.diagnostics_html)
        self.assertIn('missing in Odoo', invoice.warnings_text)
        self.assertIn('Missing fee details', invoice.diagnostics_html)

    def test_the_items_open_grouped_by_status(self):
        invoice = self.make_invoice()
        action = invoice.with_user(self.accountant).action_open_items()
        self.assertEqual(action['res_model'], 'omni.shopee.fee.invoice.item')
        self.assertEqual(action['domain'], [('invoice_id', '=', invoice.id)])
        self.assertEqual(action['context']['search_default_group_status'], 1)

    def test_the_itemised_wizard_opener(self):
        invoice = self.make_invoice(itemised=False)
        action = invoice.with_user(self.accountant).action_open_itemised_wizard()
        self.assertEqual((action['res_model'], action['context']['default_invoice_id']),
                         ('omni.shopee.fee.invoice.itemised.wizard', invoice.id))

    # -- views and menus -------------------------------------------------------------------------------
    def test_every_view_compiles_for_an_accountant(self):
        invoice, _fees = self.billed_case()
        for model in ('omni.shopee.fee.invoice', 'omni.shopee.fee.invoice.item'):
            for view_type in ('list', 'form', 'search'):
                with self.subTest(model=model, view_type=view_type):
                    self.assertTrue(self.env[model].with_user(self.accountant).get_view(view_type=view_type)['arch'])
        for wizard in ('omni.shopee.fee.invoice.import.wizard', 'omni.shopee.fee.invoice.itemised.wizard',
                       'omni.shopee.fee.invoice.confirm.wizard', 'omni.shopee.fee.invoice.reason.wizard',
                       'omni.shopee.fee.invoice.store.wizard'):
            with self.subTest(wizard=wizard):
                self.assertTrue(self.env[wizard].with_user(self.manager).get_view(view_type='form')['arch'])
        form = Form(invoice.with_user(self.accountant))
        self.assertEqual(form.state, 'billed')

    def test_import_hint_and_reload_confirmation(self):
        wizard = self.env['omni.shopee.fee.invoice.import.wizard'].with_user(self.accountant)
        hint = 'Invoice XML is required (max 5 MB). PDF and itemised Excel (.xlsx, max 20 MB) are optional.'
        self.assertIn(hint, wizard.get_view(view_type='form')['arch'])
        invoice = self.env['omni.shopee.fee.invoice'].with_user(self.accountant)
        arch = etree.fromstring(invoice.get_view(view_type='form')['arch'])
        buttons = arch.xpath('//button[@name="action_open_itemised_wizard"][@string="Reload Itemised File"]')
        self.assertEqual([button.get('confirm') for button in buttons],
                         ['Reloading replaces the current itemised file and its rows. Continue?'])

    def test_requeue_button_is_visible_when_the_settle_job_is_gone(self):
        arch = self.env['omni.shopee.fee.invoice'].with_user(self.manager).get_view(view_type='form')['arch']
        button = etree.fromstring(arch).xpath('//button[@name="action_requeue"]')[0]

        def is_hidden(state, job_state):
            return bool(safe_eval(button.get('invisible'), {'state': state, 'job_state': job_state}))

        self.assertFalse(is_hidden('settling', False))                          # job cleaned up
        self.assertFalse(is_hidden('settling', 'failed'))
        self.assertFalse(is_hidden('settling', 'cancelled'))
        self.assertTrue(is_hidden('settling', 'pending'))
        self.assertTrue(is_hidden('billed', False))

    def test_menu_and_actions_exist(self):
        for xmlid in ('menu_shopee_fee_invoice', 'action_shopee_fee_invoice',
                      'action_shopee_fee_invoice_import_wizard'):
            with self.subTest(xmlid=xmlid):
                self.assertTrue(self.env.ref(f'omni_shopee_invoice.{xmlid}'))
