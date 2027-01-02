# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,too-many-public-methods
"""Test Shopee fee invoice store settings and preflight."""

from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Command

from ..const import CONFIRMED_PBAN
from .common import BUYER_VAT, ShopeeInvoiceCase, unlink_stores_with_actions

ALL = ('commission', 'service', 'transaction', 'ams')


class TestInvoiceConfig(ShopeeInvoiceCase):

    def test_complete_configuration_is_valid(self):
        self.assertEqual(self.shopee_store._shopee_invoice_config_missing(ALL), [])
        self.assertEqual(self.shopee_store._shopee_invoice_preflight_problems(ALL), [])
        self.assertEqual(CONFIRMED_PBAN, ('2.1.0',))
        self.assertEqual(self.shopee_store._shopee_invoice_settings()['tolerance'], 10.0)
        for fee_type in ALL:
            self.assertEqual(self.shopee_store._shopee_invoice_account(fee_type), self.exp_accounts[fee_type])
        self.assertTrue(self.env.ref('omni_shopee_invoice.view_omni_store_form_shopee_invoice').active)

    def test_invoice_tolerance_rejects_out_of_range_and_accepts_boundaries(self):
        for value in (-1, 1001):
            with self.subTest(value=value), self.assertRaisesRegex(
                    ValidationError, 'Invoice rounding tolerance must be between 0 and 1,000 VND'), \
                    self.env.cr.savepoint():
                self.shopee_store.write({'shopee_invoice_tolerance': value})
        for value in (0, 1000):
            with self.subTest(value=value):
                self.shopee_store.write({'shopee_invoice_tolerance': value})
                self.assertEqual(self.shopee_store.shopee_invoice_tolerance, value)

    def test_missing_fields_are_named(self):
        self.shopee_store.write({'shopee_invoice_tax_ids': [Command.clear()], 'shopee_invoice_journal_id': False})
        missing = self.shopee_store._shopee_invoice_config_missing(('commission',))
        self.assertEqual(len(missing), 2)
        self.assertTrue(self.shopee_store._shopee_invoice_preflight_problems(('commission',)))

    def test_only_the_accounts_of_the_invoice_fee_types_are_required(self):
        self.shopee_store.shopee_invoice_account_ams_id = False
        self.assertEqual(self.shopee_store._shopee_invoice_config_missing(('commission', 'service', 'transaction')), [])
        self.assertEqual(len(self.shopee_store._shopee_invoice_config_missing(('ams',))), 1)

    def test_refund_account_defaults_to_the_adjustment_account(self):
        self.assertEqual(self.shopee_store._shopee_invoice_refund_account(), self.adjust)
        self.shopee_store.shopee_invoice_refund_account_id = self.refund_account
        self.assertEqual(self.shopee_store._shopee_invoice_refund_account(), self.refund_account)

    def test_expense_or_income_accounts_only(self):
        for field in ('shopee_invoice_account_commission_id', 'shopee_invoice_refund_account_id',
                      'shopee_adjustment_account_id'):
            with self.subTest(field=field), self.assertRaisesRegex(ValidationError, 'must be an expense or income'):
                self.shopee_store.write({field: self.counter.id})                 # asset_current: refused
        self.shopee_store.write({'shopee_invoice_refund_account_id': self.refund_account.id})   # income: allowed
        foreign_account = self.env['account.account'].with_company(self.company_b).create({
            'name': 'Foreign fee expense', 'code': 'FX001', 'account_type': 'expense',
            'company_ids': [Command.set(self.company_b.ids)],
        })
        with self.assertRaisesRegex(ValidationError, 'does not belong to company'):
            self.shopee_store.shopee_invoice_account_commission_id = foreign_account

    def test_clearing_and_wallet_accounts_are_refused(self):
        wallet_account = self.wallet.default_account_id
        self.clearing.account_type = 'expense'
        for field in ('shopee_invoice_account_service_id', 'shopee_invoice_refund_account_id'):
            for account in (self.clearing, wallet_account, self.outstanding):
                with self.subTest(field=field, account=account.code), self.assertRaises(ValidationError):
                    self.shopee_store.write({field: account.id})

    def test_tax_must_be_purchase_percent_excluded(self):
        taxes = self.env['account.tax'].with_context(default_tax_group_id=self.tax_group.id)
        sale_tax = taxes.create({'name': 'sale 8', 'amount': 8, 'type_tax_use': 'sale'})
        fixed_tax = taxes.create({
            'name': 'fixed', 'amount': 5, 'amount_type': 'fixed', 'type_tax_use': 'purchase',
        })
        included = taxes.create({
            'name': 'incl', 'amount': 8, 'type_tax_use': 'purchase', 'price_include_override': 'tax_included',
        })
        for tax in (sale_tax, fixed_tax, included):
            with self.subTest(tax=tax.name), self.assertRaises(ValidationError):
                self.shopee_store.write({'shopee_invoice_tax_ids': [Command.set(tax.ids)]})

    def test_journal_types(self):
        with self.assertRaises(ValidationError):
            self.shopee_store.write({'shopee_invoice_journal_id': self.misc_journal.id})
        with self.assertRaises(ValidationError):
            self.shopee_store.write({'shopee_invoice_misc_journal_id': self.bill_journal.id})
        for field, journal_type in (('shopee_invoice_journal_id', 'purchase'),
                                    ('shopee_invoice_misc_journal_id', 'general')):
            foreign = self.env['account.journal'].with_company(self.company_b).create({
                'name': f'Foreign {journal_type} journal', 'type': journal_type, 'company_id': self.company_b.id,
            })
            with self.subTest(journal_type=journal_type), self.assertRaises(ValidationError):
                self.shopee_store.write({field: foreign.id})

    def test_preflight_company_currency(self):
        with patch.object(type(self.shopee_store), '_shopee_invoice_currency_name', return_value='USD'):
            problems = self.shopee_store._shopee_invoice_preflight_problems(ALL)
        self.assertTrue(any('VND' in problem for problem in problems))

    def test_preflight_round_globally_is_refused_without_shortcut(self):
        self.env.company.tax_calculation_rounding_method = 'round_globally'
        problems = self.shopee_store._shopee_invoice_preflight_problems(ALL)
        self.assertTrue(any('round_per_line' in problem for problem in problems))

    def test_preflight_clearing_account(self):
        self.env.cr.execute('UPDATE account_account SET reconcile = false WHERE id = %s', [self.clearing.id])
        self.clearing.invalidate_recordset(['reconcile'])
        with self.subTest(problem='reconcile'):
            self.assertTrue(any('reconcile' in p for p in self.shopee_store._shopee_invoice_preflight_problems(ALL)))
        self.env.cr.execute('UPDATE account_account SET reconcile = true WHERE id = %s', [self.clearing.id])
        self.clearing.invalidate_recordset(['reconcile'])
        self.clearing.active = False
        with self.subTest(problem='active'):
            problems = self.shopee_store._shopee_invoice_preflight_problems(ALL)
            self.assertTrue(any('no longer active' in p for p in problems))
        self.clearing.active = True
        self.clearing.account_type = 'asset_current'
        problems = self.shopee_store._shopee_invoice_preflight_problems(ALL)
        with self.subTest(problem='type'):
            self.assertTrue(any('liability_payable' in p for p in problems))
        self.clearing.company_ids = [Command.set(self.company_b.ids)]
        problems = self.shopee_store._shopee_invoice_preflight_problems(ALL)
        with self.subTest(problem='company'):
            self.assertTrue(any('does not belong to company' in p for p in problems))

    def test_preflight_vendor_needs_vat(self):
        self.shopee_partner.vat = False
        problems = self.shopee_store._shopee_invoice_preflight_problems(ALL)
        self.assertTrue(any('tax ID' in problem for problem in problems))

    def test_isolated_accounts_cover_every_wallet_account(self):
        isolated = self.shopee_store._shopee_invoice_isolated_accounts()
        self.assertIn(self.wallet.default_account_id, isolated)
        self.assertIn(self.outstanding, isolated)
        self.assertNotIn(self.clearing, isolated)

    def test_fixture_company_is_vnd_round_per_line(self):
        self.assertEqual(self.company.currency_id.name, 'VND')
        self.assertEqual(self.company.tax_calculation_rounding_method, 'round_per_line')
        self.assertEqual(self.company.partner_id.vat, BUYER_VAT)
        order_sn = 'TEST-VND-INVOICE-01'
        order = self.make_order(order_sn, 100000)
        invoice = self.invoice(order)
        escrow = self.sync(order_sn, detail={
            'order_sn': order_sn, 'return_order_sn_list': [],
            'order_income': {
                'original_cost_of_goods_sold': 100000, 'escrow_amount': 100000,
                'escrow_amount_after_adjustment': 100000,
            },
        })
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(invoice.currency_id, self.company.currency_id)
        self.assertEqual(escrow.payment_id.journal_id, self.wallet)
        self.assertEqual(escrow.payment_id.partner_id, self.partner)
        self.assertTrue(invoice.currency_id.is_zero(invoice.amount_residual))

    def test_vnd_company_rounds_to_one_dong(self):
        self.assertEqual(self.company.currency_id.rounding, 1.0)

    def test_tax_must_be_purchase_percent_excluded_same_company(self):
        foreign_group = self.env['account.tax.group'].create({
            'name': 'Foreign VAT', 'company_id': self.company_b.id, 'country_id': self.env.ref('base.vn').id,
        })
        foreign_tax = self.env['account.tax'].with_company(self.company_b).create({
            'name': 'Foreign purchase VAT', 'type_tax_use': 'purchase', 'amount': 8, 'tax_group_id': foreign_group.id,
            'price_include_override': 'tax_excluded', 'country_id': foreign_group.country_id.id,
        })
        with self.assertRaises(ValidationError):
            self.shopee_store.write({'shopee_invoice_tax_ids': [Command.set(foreign_tax.ids)]})

    def test_two_taxes_with_same_rate_are_refused(self):
        duplicate = self.vat_tax.copy({'name': 'Second 8% VAT'})
        with self.assertRaises(ValidationError):
            self.shopee_store.write({'shopee_invoice_tax_ids': [Command.link(duplicate.id)]})

    def test_config_missing_names_empty_tax_list(self):
        self.shopee_store.shopee_invoice_tax_ids = [Command.clear()]
        self.assertIn('Input VAT taxes', self.shopee_store._shopee_invoice_config_missing())

    def test_tax_for_rate(self):
        self.assertEqual(self.shopee_store._shopee_invoice_tax_for(8.0), self.vat_tax)
        self.assertEqual(self.shopee_store._shopee_invoice_tax_for(8.00001), self.vat_tax)
        self.shopee_store.shopee_invoice_tax_ids = [Command.link(self.vat_tax_10.id)]
        self.assertEqual(self.shopee_store._shopee_invoice_tax_for(10.0), self.vat_tax_10)
        self.assertFalse(self.shopee_store._shopee_invoice_tax_for(5.0))
        self.assertFalse(self.shopee_store._shopee_invoice_tax_for(8.5))

    def test_settings_work_for_accountant_without_omnichannel(self):
        store = self.shopee_store.with_user(self.accountant)
        settings = store._shopee_invoice_settings()
        self.assertEqual(settings['journal'], self.bill_journal)
        self.assertEqual(settings['taxes'], self.vat_tax)
        self.assertEqual(settings['company'], self.company)
        for records in (settings['journal'], settings['taxes'], settings['company'],
                        settings['misc_journal'], settings['refund_account'], *settings['accounts'].values()):
            self.assertIs(records.env, store.env)
        self.assertRaises(AccessError, getattr, store, 'name')

    def test_settings_refuse_store_of_other_company(self):
        foreign_store = self.foreign_store.with_user(self.accountant)
        with patch.object(type(foreign_store), '_shopee_payment_settings',
                          side_effect=AssertionError('Payment settings read before company check')) as payment:
            self.assertRaises(AccessError, foreign_store._shopee_invoice_settings)
        payment.assert_not_called()

    def test_preflight_flags_a_tax_edited_after_configuration(self):
        self.vat_tax.type_tax_use = 'sale'
        problems = self.shopee_store._shopee_invoice_preflight_problems()
        self.assertTrue(any(self.vat_tax.display_name in problem for problem in problems), problems)

    def test_removing_a_test_store_leaves_no_cron_server_action(self):
        store = self.env['omni.store'].create({'name': 'T12 cleanup store', 'channel': 'shopee',
                                               'company_id': self.company.id})
        actions = self.env['ir.actions.server'].search([('name', 'like', 'Omnichannel Store T12 cleanup store:%')])
        self.assertEqual(len(actions), 2)                                    # the import and the export cron
        unlink_stores_with_actions(store)
        self.assertFalse(actions.exists())
        self.assertFalse(self.env['ir.actions.server'].search_count(
            [('name', 'like', 'Omnichannel Store T12 cleanup store:%')]))
