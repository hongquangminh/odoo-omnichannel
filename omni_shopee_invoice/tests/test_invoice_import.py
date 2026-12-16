# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-function-docstring,protected-access,too-many-public-methods
"""Import tests for the Shopee fee invoice."""

from datetime import date

from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger
from odoo.tools.binary import BinaryBytes

from .common import BUYER_VAT, SELLER_VAT, SHOP_ID, ShopeeInvoiceCase
from .invoice_fixtures import build_invoice_xml

AMS = (('ams', 52325554, 4186044),)


class TestInvoiceImport(ShopeeInvoiceCase):
    """Verify the invoice import contract using synthetic fixtures."""

    def _accountant_b(self):
        return new_test_user(
            self.env, login='si_invoice_accountant_b', groups='account.group_account_user',
            company_id=self.company_b.id, company_ids=[Command.set(self.company_b.ids)])

    def _store(self, shop_id, vendor=None):
        return self.env['omni.store'].create({
            'name': 'Synthetic shop', 'channel': 'shopee', 'company_id': self.company.id,
            'shopee_shop_id': shop_id, 'shopee_vendor_partner_id': (vendor or self.shopee_partner).id,
        })

    def _xml(self, **kwargs):
        kwargs.setdefault('seller_vat', SELLER_VAT)
        kwargs.setdefault('buyer_vat', BUYER_VAT)
        kwargs.setdefault('shop_id', SHOP_ID)
        return build_invoice_xml(**kwargs)

    def _import(self, user=None, store_key=None, pdf=None, **kwargs):
        model = self.env['omni.shopee.fee.invoice'].with_user(user or self.accountant)
        return model._import_xml(self._xml(**kwargs), 'invoice.xml', pdf, 'invoice.pdf' if pdf else None,
                                 store_key=store_key)

    def test_import_creates_a_draft_invoice(self):
        model = self.env['omni.shopee.fee.invoice'].with_user(self.manager_ab).with_context(
            allowed_company_ids=[self.company_b.id, self.company.id])
        invoice = model._import_xml(self._xml(), 'invoice.xml', b'%PDF-1.4 demo', 'invoice.pdf')
        self.assertEqual(invoice.state, 'draft')
        self.assertEqual(invoice.store_id, self.shopee_store)
        self.assertEqual(invoice.name, '1K26TAC-1000001')
        self.assertEqual((invoice.amount_untaxed, invoice.amount_tax, invoice.amount_total),
                         (1050000, 84000, 1134000))
        self.assertEqual(invoice.invoice_date, date(2026, 10, 4))
        self.assertEqual(invoice.accounting_date, date(2026, 10, 4))      # D9: the invoice date
        self.assertEqual((invoice.period_from, invoice.period_to), (date(2026, 9, 1), date(2026, 9, 30)))
        self.assertEqual(invoice.line_ids.mapped('fee_type'), ['commission', 'service', 'transaction'])
        self.assertEqual(invoice.line_ids.mapped('amount_total'), [712800, 205200, 216000])
        self.assertEqual(invoice._fee_types(), ['commission', 'service', 'transaction'])
        self.assertEqual(invoice.xml_attachment_id.res_model, 'omni.shopee.fee.invoice')
        self.assertFalse(invoice.xml_attachment_id.public)
        self.assertEqual(invoice.store_name, f'{self.shopee_store.name} (#{self.shopee_store.id})')
        self.assertEqual(invoice.xml_attachment_id.company_id, self.company)
        self.assertEqual(invoice.pdf_attachment_id.company_id, self.company)
        self.assertEqual(invoice.pdf_attachment_id.name, 'invoice.pdf')
        self.assertIn('DEMO SELLER', invoice.signer_subject)
        self.assertTrue(invoice.signing_time)

    def test_settled_invoice_source_files_are_private_and_immutable(self):
        model = self.env['omni.shopee.fee.invoice'].with_user(self.accountant).with_context(
            default_public=True, default_access_token='synthetic')
        invoice = model._import_xml(self._xml(), 'invoice.xml', b'%PDF-1.4 demo', 'invoice.pdf')
        invoice._sudo_internal().write({'state': 'settled'})
        outsider = self._accountant_b()
        for attachment in invoice.xml_attachment_id | invoice.pdf_attachment_id:
            with self.subTest(file=attachment.name):
                self.assertFalse(attachment.public)
                self.assertFalse(attachment.sudo().access_token)
                self.assertTrue(attachment.with_user(self.accountant).read(['raw'])[0]['raw'])
                foreign = attachment.with_user(outsider).with_context(allowed_company_ids=outsider.company_ids.ids)
                with self.assertRaises(AccessError):
                    foreign.read(['raw'])
                with self.assertRaises(UserError):
                    attachment.with_user(self.manager).write({'raw': b'changed'})
                with self.assertRaises(UserError):
                    attachment.sudo().unlink()
                self.assertTrue(attachment.exists())

    def test_shop_not_found_needs_a_manual_choice(self):
        with self.assertRaises(UserError):
            self._import(shop_id='12345')
        invoice = self._import(shop_id='12345', store_key=str(self.shopee_store.id))
        self.assertEqual(invoice.store_id, self.shopee_store)
        self.assertTrue(any('selected manually' in (message.body or '') for message in invoice.message_ids))

    def test_missing_swift_code_needs_a_manual_choice(self):
        with self.assertRaises(UserError):
            self._import(shop_id='')
        self.assertTrue(self._import(shop_id='', store_key=str(self.shopee_store.id)))

    def test_seller_and_buyer_vat_must_match(self):
        with self.assertRaises(UserError) as seller:
            self._import(seller_vat='0999999999')
        self.assertIn('Seller tax ID', str(seller.exception))
        with self.assertRaises(UserError):
            self._import(buyer_vat='0999999998')

    def test_vendor_without_vat_is_told_what_to_fill(self):
        self.shopee_partner.vat = False
        with self.assertRaises(UserError) as ctx:
            self._import()
        self.assertIn(SELLER_VAT, str(ctx.exception))
        self.assertIn('Shopee partner', str(ctx.exception))

    def test_vat_comparison_ignores_formatting(self):
        self.shopee_partner.vat = '0100-000 001'
        self.assertTrue(self._import())

    def test_changing_the_store_of_a_draft_rechecks_the_tax_codes(self):
        invoice = self._import()
        other_vendor = self.env['res.partner'].create({'name': 'Other seller', 'vat': '0999999999'})
        other_store = self._store('other-seller', vendor=other_vendor)
        with self.assertRaises(UserError) as seller:
            invoice.with_user(self.accountant).write({'store_id': other_store.id})
        self.assertIn('Seller tax ID', str(seller.exception))
        self.assertEqual(invoice.store_id, self.shopee_store)

    def test_a_draft_cannot_be_moved_to_the_store_of_another_company(self):
        invoice = self._import()
        self.company_b.partner_id.vat = '0300000099'
        self.foreign_store.shopee_vendor_partner_id = self.shopee_partner
        other_store = self.foreign_store
        both = self.manager_ab
        with self.assertRaises(UserError) as buyer:
            invoice.with_user(both).with_context(allowed_company_ids=(self.company | self.company_b).ids).write(
                {'store_id': other_store.id})
        self.assertIn('Buyer tax ID', str(buyer.exception))
        self.assertEqual(invoice.store_id, self.shopee_store)
        with self.assertRaises(AccessError):
            invoice.with_user(self.accountant).write({'store_id': other_store.id})   # no right on company B

    def test_the_store_is_fixed_once_billed(self):
        invoice = self._import()
        invoice._sudo_internal().write({'state': 'billed'})
        with self.assertRaises(UserError):
            invoice.with_user(self.accountant).write({'store_id': self.shopee_store.id})

    def test_the_mst_check_runs_again_on_the_stored_invoice(self):
        invoice = self._import()
        invoice._check_parties()                                            # still matching: no error
        self.env.company.partner_id.vat = '0300000077'
        with self.assertRaises(UserError) as buyer:
            invoice._check_parties()
        self.assertIn('Buyer tax ID', str(buyer.exception))
        self.assertTrue(any('Buyer tax ID' in problem for problem in invoice._invoice_preflight_problems()))
        self.env.company.partner_id.vat = BUYER_VAT
        self.shopee_partner.vat = '0999999999'
        with self.assertRaises(UserError) as seller:
            invoice._check_parties()
        self.assertIn('Seller tax ID', str(seller.exception))
        self.assertTrue(any('Seller tax ID' in problem for problem in invoice._invoice_preflight_problems()))

    def test_ams_invoice_imports_with_the_gate_open(self):
        invoice = self._import(lines=AMS, month='08/2026', number='7000001')
        self.assertEqual(invoice.line_ids.fee_type, 'ams')

    def test_duplicate_including_the_converted_copy_is_refused(self):
        self._import()
        with self.assertRaises(UserError) as ctx:
            self._import()
        self.assertIn('1K26TAC-1000001', str(ctx.exception))
        converted = self._xml().replace(b'</TTChung>', b'<HinhThucCD>1</HinhThucCD></TTChung>')
        with self.assertRaises(UserError):
            self.env['omni.shopee.fee.invoice'].with_user(self.accountant)._import_xml(converted, 'x_hdcd.xml')

    def test_duplicate_with_formatted_seller_vat_is_refused(self):
        self.shopee_partner.vat = '0100000001-001'
        invoice = self._import(seller_vat='0100000001-001', number='1000099')
        self.assertEqual(invoice.seller_vat, '0100000001001')
        with self.assertRaises(UserError) as ctx:
            self._import(seller_vat='0100000001001', number='1000099')
        self.assertIn('1K26TAC-1000099', str(ctx.exception))
        self.assertEqual(self.env['omni.shopee.fee.invoice'].search_count([('number', '=', '1000099')]), 1)

    def test_database_unique_key(self):
        invoice = self._import()
        model = self.env['omni.shopee.fee.invoice']._sudo_internal()
        vals = {'store_id': self.shopee_store.id, 'form_code': invoice.form_code, 'series': invoice.series,
                'number': invoice.number, 'seller_vat': invoice.seller_vat, 'invoice_date': invoice.invoice_date}
        with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            model.create(vals)
        formatted_vals = dict(vals, seller_vat=f'{invoice.seller_vat[:4]}-{invoice.seller_vat[4:]}')
        with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            model.create(formatted_vals)

    def test_wizard_imports_and_opens_the_form(self):
        wizard = self.env['omni.shopee.fee.invoice.import.wizard'].with_user(self.accountant).create({
            'xml_file': BinaryBytes(self._xml()), 'xml_filename': 'a.xml',
            'pdf_file': BinaryBytes(b'%PDF-1.4'), 'pdf_filename': 'a.pdf'})
        action = wizard.action_import()
        self.assertEqual(action['res_model'], 'omni.shopee.fee.invoice')
        self.assertEqual(self.env['omni.shopee.fee.invoice'].browse(action['res_id']).state, 'draft')

    def test_user_without_accounting_rights_cannot_import(self):
        plain = new_test_user(self.env, login='sp_plain', groups='base.group_user')
        with self.assertRaises(AccessError):
            wizard = self.env['omni.shopee.fee.invoice.import.wizard'].with_user(plain)
            wizard.create({'xml_file': BinaryBytes(b'x')})
        with self.assertRaises(AccessError):
            self.env['omni.shopee.fee.invoice'].with_user(plain)._import_xml(self._xml())

    def test_import_for_a_company_the_user_cannot_use_is_refused(self):
        outsider = self._accountant_b()
        with self.assertRaises(UserError) as refusal:
            self._import(user=outsider)
        self.assertIn('choose a store', str(refusal.exception))
        with self.assertRaises(AccessError):
            self._import(user=outsider, store_key=str(self.shopee_store.id))

    def test_money_and_state_are_not_editable_by_users(self):
        invoice = self._import()
        for user in (self.accountant, self.manager):
            for vals in ({'amount_total': 1}, {'state': 'settled'}, {'bill_id': 1}, {'number': '9'},
                         {'confirmed_resolution': 'write_off'}, {'expected_total': 5}, {'refund_total': 7},
                         {'items_digest': 'x'}):
                with self.subTest(user=user.login, vals=vals), self.assertRaises(UserError):
                    invoice.with_user(user).write(vals)
        with self.assertRaises(UserError):
            invoice.line_ids[0].with_user(self.manager).write({'amount_untaxed': 1})
        with self.assertRaises(UserError):
            invoice.line_ids[0].with_user(self.manager).write({'billed_amount': 1})

    def test_invoices_cannot_be_created_by_hand(self):
        with self.assertRaises(UserError):
            self.env['omni.shopee.fee.invoice'].with_user(self.manager).create({
                'store_id': self.shopee_store.id, 'form_code': '1', 'series': 'X', 'number': '1',
                'seller_vat': SELLER_VAT, 'invoice_date': '2026-10-04'})

    def test_period_and_accounting_date_are_editable_in_draft(self):
        invoice = self._import()
        invoice.with_user(self.accountant).write({'period_from': '2026-09-02', 'accounting_date': '2026-09-30'})
        self.assertEqual(invoice.period_from, date(2026, 9, 2))

    def test_unknown_line_gets_its_fee_type_by_hand_in_draft_only(self):
        invoice = self._import(lines=(('commission', 1000), ('Phí khác 09/2026 demo', 500)))
        unknown = invoice.line_ids.filtered(lambda line: not line.fee_type)
        self.assertEqual(len(unknown), 1)
        unknown.with_user(self.accountant).write({'fee_type': 'service'})
        self.assertEqual(unknown.fee_type, 'service')
        invoice._sudo_internal().write({'state': 'billed'})
        with self.assertRaises(UserError):
            unknown.with_user(self.accountant).write({'fee_type': 'transaction'})

    def test_two_lines_cannot_share_a_fee_type(self):
        invoice = self._import()
        with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            invoice.line_ids[1]._sudo_internal().write({'fee_type': 'commission'})

    def test_only_a_manager_deletes_and_only_a_clean_draft(self):
        invoice = self._import()
        with self.assertRaises(AccessError):
            invoice.with_user(self.accountant).unlink()
        invoice._sudo_internal().write({'state': 'billed'})
        with self.assertRaises(UserError):
            invoice.with_user(self.manager).unlink()
        invoice._sudo_internal().write({'state': 'draft'})
        invoice.with_user(self.manager).unlink()
        self.assertFalse(invoice.exists())

    def test_shop_id_is_unique_per_store_so_resolution_is_unambiguous(self):
        with mute_logger('odoo.sql_db'), self.assertRaises((IntegrityError, ValidationError)):
            self._store(SHOP_ID)
        self.assertEqual(self._import().store_id, self.shopee_store)

    def test_import_finds_store_for_accountant_without_omnichannel(self):
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.accountant).read(['name'])
        model = self.env['omni.shopee.fee.invoice'].with_user(self.accountant)
        expected = [(str(self.shopee_store.id), f'{self.shopee_store.name} (#{self.shopee_store.id})')]
        self.assertEqual(model._shopee_invoice_store_choices(), expected)
        self.assertEqual(model._shopee_invoice_store_by_shop_id(SHOP_ID), [self.shopee_store.id])
        self.assertFalse(model._shopee_invoice_store_check(str(self.shopee_store.id)).env.su)
        self.assertEqual(self._import().store_id, self.shopee_store)

    def test_import_with_chosen_store_for_accountant_without_omnichannel(self):
        with self.assertRaises(AccessError):
            self._import(shop_id='', store_key=str(self.foreign_store.id))
        invoice = self._import(shop_id='', store_key=str(self.shopee_store.id))
        self.assertEqual(invoice.store_id, self.shopee_store)

    def test_change_store_only_through_action_and_checks_parties(self):
        invoice = self._import().with_user(self.accountant)
        other_vendor = self.env['res.partner'].create({'name': 'Other seller', 'vat': '0999999999'})
        with self.assertRaises(AccessError):
            invoice.write({'store_id': self.foreign_store.id})
        with self.assertRaises(UserError) as refusal:
            invoice.action_change_store(str(self._store('wrong-vat', vendor=other_vendor).id))
        self.assertIn('Seller tax ID', str(refusal.exception))
        store = self._store('matching-vat')
        invoice.action_change_store(str(store.id))
        self.assertEqual(invoice.store_id, store)
        invoice._sudo_internal().write({'state': 'billed'})
        with self.assertRaises(UserError):
            invoice.action_change_store(str(self.shopee_store.id))

    def test_accountant_cannot_run_lat1_store_operations(self):
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.accountant).action_omni_export_inventory()

    def _assert_import_refused(self, fragment, **kwargs):
        models = [self.env[name] for name in ('omni.shopee.fee.invoice', 'omni.shopee.fee.invoice.line')]
        counts = [model.search_count([]) for model in models]
        attachments = self.env['ir.attachment'].search_count([('res_model', '=', 'omni.shopee.fee.invoice')])
        with self.assertRaises(UserError) as refusal:
            self._import(**kwargs)
        self.assertIn(fragment, str(refusal.exception))
        self.assertEqual([model.search_count([]) for model in models], counts)
        self.assertEqual(
            self.env['ir.attachment'].search_count([('res_model', '=', 'omni.shopee.fee.invoice')]), attachments)

    def test_replacement_xml_creates_nothing(self):
        self._assert_import_refused('manually', tchdon='1')

    def test_unknown_pban_creates_nothing(self):
        self._assert_import_refused('9.9.9', pbn='9.9.9')
        self._assert_import_refused('PBan', pbn=None)

    def test_pban_211_creates_nothing_until_confirmed(self):
        self._assert_import_refused('2.1.1', pbn='2.1.1')

    def test_company_isolation(self):
        invoice = self._import()
        accountant_b = self._accountant_b()
        item = self.env['omni.shopee.fee.invoice.item']._sudo_internal().create({
            'invoice_id': invoice.id, 'order_sn': 'TEST-ORDER-001', 'fee_type': 'commission'})
        settlement = self.env['omni.shopee.fee.invoice.settlement']._sudo_internal().create({
            'invoice_id': invoice.id, 'resolution': 'none'})
        for record in (invoice, invoice.line_ids[0], item, settlement):
            with self.subTest(model=record._name):
                self.assertTrue(record.with_user(self.accountant).read())
                self.assert_company_isolated(record, user=accountant_b)

    def test_import_without_shop_id_never_autopicks_the_only_store(self):
        model = self.env['omni.shopee.fee.invoice'].with_user(self.accountant)
        self.assertEqual(len(model._shopee_invoice_store_choices()), 1)
        with self.assertRaises(UserError) as refusal:
            self._import(shop_id='')
        self.assertIn('choose a store', str(refusal.exception))

    def test_manual_store_choice_mismatching_xml_shop_id_is_noted_in_chatter(self):
        store = self._store('other-shop')
        invoice = self._import(store_key=str(store.id))
        self.assertTrue(any('selected manually' in (message.body or '') for message in invoice.message_ids))

    def test_unknown_shop_id_and_hidden_company_shop_id_give_the_same_message(self):
        errors = []
        for shop_id in ('missing-shop', self.foreign_store.shopee_shop_id):
            with self.assertRaises(UserError) as refusal:
                self._import(shop_id=shop_id)
            errors.append(str(refusal.exception))
        self.assertEqual(errors[0], errors[1])
        self.assertIn('choose a store', errors[0])
