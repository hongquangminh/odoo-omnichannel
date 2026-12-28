# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access
"""Tests for itemised billing and escrow reconciliation."""

from odoo.exceptions import AccessError, UserError
from odoo.service.model import call_kw
from odoo.tests.common import new_test_user
from odoo.tools.binary import BinaryBytes

from .common import BUYER_VAT, SELLER_VAT, SHOP_ID, ShopeeInvoiceCase
from .invoice_fixtures import build_invoice_xml
from .itemised_fixtures import build_itemised_xlsx

# September-shaped (spec §2.8): one order with a fee and its refund, one order on two fee types, a refund-only order
ROWS = [
    ('P9I0001', 'commission', 1000000, '02/09/2026'),
    ('P9I0001', 'commission', -100000, '28/09/2026'),
    ('P9I0002', 'commission', 180000),
    ('P9I0002', 'service', 324000),
    ('P9I0003', 'transaction', 216000),
    ('P9I0004', 'service', -50000, '20/09/2026'),
]   # commission 1,080,000 · service 274,000 · transaction 216,000


class TestInvoiceItemised(ShopeeInvoiceCase):

    def _invoice(self, rows=None, **kwargs):
        return self.make_invoice(rows=ROWS if rows is None else rows, **kwargs)

    def _item(self, invoice, order_sn, fee_type):
        return invoice.item_ids.filtered(lambda item: (item.order_sn, item.fee_type) == (order_sn, fee_type))

    def test_load_aggregates_per_order_and_fee_type(self):
        invoice = self.make_invoice(rows=ROWS, itemised=False)
        actor = invoice.with_user(self.manager_ab).with_context(
            allowed_company_ids=[self.company_b.id, self.company.id])
        actor._import_itemised(build_itemised_xlsx(ROWS))
        self.assertEqual(invoice.itemised_attachment_id.company_id, self.company)
        self.assertEqual(invoice.item_count, 5)
        fee = self._item(invoice, 'P9I0001', 'commission')
        self.assertEqual((fee.billed_amount, fee.refund_amount, fee.line_count), (1000000, 100000, 2))
        self.assertEqual((str(fee.date_first), str(fee.date_last)), ('2026-09-02', '2026-09-28'))
        refund_only = self._item(invoice, 'P9I0004', 'service')
        self.assertEqual((refund_only.billed_amount, refund_only.refund_amount), (0, 50000))
        lines = {line.fee_type: line for line in invoice.line_ids}
        self.assertEqual((lines['commission'].billed_amount, lines['commission'].refund_amount), (1180000, 100000))
        self.assertEqual((lines['service'].billed_amount, lines['service'].refund_amount), (324000, 50000))
        self.assertEqual(invoice.refund_total, 150000)
        self.assertTrue(invoice.itemised_sha256 and invoice.items_digest)
        self.assertEqual(invoice.itemised_attachment_id.res_model, 'omni.shopee.fee.invoice')
        self.assertFalse(invoice.itemised_attachment_id.public)
        self.assertEqual(invoice._itemised_problems(), [])

    def test_the_list_must_belong_to_the_invoice(self):
        invoice = self.make_invoice(rows=ROWS, itemised=False)
        for kwargs, fragment in (({'number': '9999999'}, 'invoice number'), ({'series': 'K26XXX'}, 'series'),
                                 ({'username': 'other.shop'}, 'shop username'), ({'username': ''}, 'shop username')):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(UserError) as ctx:
                    self.load_itemised(invoice, ROWS, **kwargs)
                self.assertIn('does not belong to the invoice', str(ctx.exception))
                self.assertIn(fragment, str(ctx.exception))
        self.assertFalse(invoice.item_ids)

    def test_a_list_is_accepted_when_the_xml_omits_the_shop_username(self):
        invoice = self.make_invoice(rows=ROWS, itemised=False, username='')   # no HVTNMHang value (#360)
        self.assertFalse(invoice.shop_username)
        self.load_itemised(invoice, ROWS, username='demo.shop')               # populated list username is ignored
        self.assertEqual(invoice.item_count, 5)
        self.assertEqual(invoice._itemised_problems(), [])

    def test_a_row_of_a_fee_type_not_on_the_invoice_is_refused(self):
        invoice = self.make_invoice(rows=[('P9I0010', 'commission', 1080000)], itemised=False)
        with self.assertRaises(UserError) as ctx:
            self.load_itemised(invoice, [('P9I0010', 'commission', 1080000), ('P9I0011', 'transaction', 0)])
        self.assertIn('row 10', str(ctx.exception))
        with self.assertRaises(UserError) as ams:   # an AMS row on a fee invoice: a fee type the invoice lacks
            self.load_itemised(invoice, [('P9I0010', 'commission', 1080000), ('P9I0012', 'ams', 1000)])
        self.assertIn('AMS', str(ams.exception))

    def test_sums_must_equal_the_xml_to_the_dong(self):
        invoice = self.make_invoice(rows=ROWS, itemised=False)
        off = list(ROWS)
        off[4] = ('P9I0003', 'transaction', 216001)
        with self.assertRaises(UserError) as ctx:
            self.load_itemised(invoice, off)
        self.assertIn('Transaction Fee', str(ctx.exception))
        money = invoice.currency_id.format                         # amounts read like the rest of the UI
        self.assertIn(f'itemised {money(216001)} minus {money(0)} equals {money(216001)}, invoice', str(ctx.exception))
        self.assertFalse(invoice.item_ids)

    def test_the_total_row_must_equal_the_invoice(self):
        invoice = self.make_invoice(rows=ROWS, itemised=False)
        with self.assertRaises(UserError) as ctx:
            self.load_itemised(invoice, ROWS, total=1)
        self.assertIn('Total row', str(ctx.exception))
        with self.assertRaises(UserError):
            self.load_itemised(invoice, ROWS, total_row=False)

    def test_excl_and_vat_columns_are_never_compared(self):
        # each row's excl/VAT split differs from the XML lines by rounding (Shopee computes VAT on the total)
        invoice = self._invoice()
        self.assertEqual(invoice._itemised_problems(), [])

    def test_every_line_needs_a_fee_type_first(self):
        lines = (('commission', 1000000), ('Phí khác 09/2026 demo', 500))
        invoice = self.make_invoice(lines=lines, itemised=False)
        with self.assertRaises(UserError) as ctx:
            self.load_itemised(invoice, [('P9I0020', 'commission', 1080000)])
        self.assertIn('Choose a fee type', str(ctx.exception))

    def test_reload_replaces_items_and_attachment(self):
        invoice = self._invoice()
        old_attachment, old_sha = invoice.itemised_attachment_id, invoice.itemised_sha256
        other = [('P9I0101', 'commission', 1080000), ('P9I0102', 'service', 274000),
                 ('P9I0103', 'transaction', 216000)]
        self.load_itemised(invoice, other)
        self.assertEqual(sorted(invoice.item_ids.mapped('order_sn')), ['P9I0101', 'P9I0102', 'P9I0103'])
        self.assertFalse(old_attachment.exists())
        self.assertNotEqual(invoice.itemised_sha256, old_sha)
        self.assertEqual(invoice.refund_total, 0)
        self.assertEqual(invoice._itemised_problems(), [])

    def test_reload_only_in_draft_or_billed(self):
        invoice = self._invoice()
        for state in ('settling', 'settled'):
            invoice._sudo_internal().write({'state': state})
            with self.subTest(state=state), self.assertRaises(UserError):
                self.load_itemised(invoice, ROWS)

    def test_only_an_accountant_loads(self):
        invoice = self.make_invoice(rows=ROWS, itemised=False)
        plain = new_test_user(self.env, login='sp_plain_items', groups='base.group_user')
        with self.assertRaises(AccessError):
            invoice.with_user(plain)._import_itemised(build_itemised_xlsx(ROWS))

    def test_the_preflight_wants_the_list(self):
        invoice = self.make_invoice(rows=ROWS, itemised=False)
        self.assertTrue(any('Upload the itemised file' in problem for problem in invoice._invoice_preflight_problems()))
        self.load_itemised(invoice, ROWS)
        self.assertEqual(invoice._invoice_preflight_problems(), [])

    def test_items_are_read_only_for_everyone(self):
        invoice = self._invoice()
        item = invoice.item_ids[0]
        item_model = self.env['omni.shopee.fee.invoice.item']
        for user in (self.accountant, self.manager):
            for label, attempt in (
                    ('write order', lambda u: item.with_user(u).write({'order_sn': 'X'})),
                    ('write amount', lambda u: item.with_user(u).write({'billed_amount': 1})),
                    ('write type', lambda u: item.with_user(u).write({'fee_type': 'service'})),
                    ('unlink', lambda u: item.with_user(u).unlink()),
                    ('create', lambda u: item_model.with_user(u).create({
                        'invoice_id': invoice.id, 'order_sn': 'X', 'fee_type': 'commission'})),
                    ('rpc write', lambda u: call_kw(
                        item_model.with_user(u), 'write', [item.ids, {'billed_amount': 1}], {})),
                    ('rpc unlink', lambda u: call_kw(item_model.with_user(u), 'unlink', [item.ids], {})),
                    ('via invoice', lambda u: invoice.with_user(u).write({'item_ids': [(2, item.id)]})),
                    ('file field', lambda u: invoice.with_user(u).write({'itemised_attachment_id': False}))):
                with self.subTest(user=user.login, attempt=label), self.assertRaises((UserError, AccessError)):
                    attempt(user)
        for label, attempt in (('sudo write', lambda: item.sudo().write({'billed_amount': 1})),
                               ('sudo unlink', lambda: item.sudo().unlink()),
                               ('forged context', lambda: item.with_user(self.manager).with_context(
                                   shopee_invoice_unfreeze=True).write({'billed_amount': 1}))):
            with self.subTest(attempt=label), self.assertRaises((UserError, AccessError)):
                attempt()
        self.assertEqual(invoice._itemised_problems(), [])

    def test_items_changed_behind_the_orm_are_detected(self):
        invoice = self._invoice()
        item = invoice.item_ids[0]
        self.env.cr.execute('UPDATE omni_shopee_fee_invoice_item SET line_count = line_count + 1 WHERE id = %s',
                            [item.id])
        self.env.invalidate_all()
        problems = '\n'.join(invoice._itemised_problems())
        self.assertIn('changed outside the import flow', problems)
        with self.assertRaises(UserError):
            invoice._check_itemised()
        self.load_itemised(invoice, ROWS)                                   # re-loading repairs it
        self.assertEqual(invoice._itemised_problems(), [])
        self.env.cr.execute('DELETE FROM omni_shopee_fee_invoice_item WHERE id = %s', [invoice.item_ids[0].id])
        self.env.invalidate_all()
        self.assertIn('changed outside the import flow', '\n'.join(invoice._itemised_problems()))

    def test_the_file_cannot_be_deleted_or_rewritten(self):
        invoice = self._invoice()
        attachment = invoice.itemised_attachment_id
        for user in (self.accountant, self.manager):
            with self.subTest(user=user.login, action='unlink'), self.assertRaises(UserError):
                attachment.with_user(user).unlink()
            with self.subTest(user=user.login, action='write'), self.assertRaises(UserError):
                attachment.with_user(user).write({'raw': b'other'})
        with self.assertRaises(UserError):
            attachment.sudo().write({'raw': b'other'})
        self.assertTrue(attachment.exists())
        invoice._internal(attachment).write({'raw': build_itemised_xlsx(ROWS[:-1])})   # what a bypass would do
        self.assertIn('The itemised file has changed', '\n'.join(invoice._itemised_problems()))

    def test_a_fee_type_changed_after_loading_is_detected(self):
        lines = (('commission', 1000000), ('Phí khác 09/2026 demo', 300000))
        invoice = self.make_invoice(lines=lines, itemised=False)
        unknown = invoice.line_ids.filtered(lambda line: not line.fee_type)
        unknown.with_user(self.accountant).write({'fee_type': 'service'})
        self.load_itemised(invoice, [('P9I0030', 'commission', 1080000), ('P9I0031', 'service', 324000)])
        self.assertEqual(invoice._itemised_problems(), [])
        unknown.with_user(self.accountant).write({'fee_type': 'transaction'})       # allowed in draft (P16)...
        problems = '\n'.join(invoice._itemised_problems())
        self.assertIn('reload the itemised file', problems)                                  # ...but the check names it

    def test_import_wizard_loads_the_xml_and_the_list_together(self):
        lines = self.lines_for(ROWS)
        content = build_invoice_xml(lines=lines, seller_vat=SELLER_VAT, buyer_vat=BUYER_VAT, shop_id=SHOP_ID)
        wizard = self.env['omni.shopee.fee.invoice.import.wizard'].with_user(self.accountant).create({
            'xml_file': BinaryBytes(content),
            'xml_filename': 'a.xml',
            'itemised_file': BinaryBytes(build_itemised_xlsx(ROWS)), 'itemised_filename': 'b.xlsx'})
        invoice = self.env['omni.shopee.fee.invoice'].browse(wizard.action_import()['res_id'])
        self.assertEqual(invoice.item_count, 5)

    def test_itemised_wizard_loads_later(self):
        invoice = self.make_invoice(rows=ROWS, itemised=False)
        wizard = self.env['omni.shopee.fee.invoice.itemised.wizard'].with_user(self.accountant).create({
            'invoice_id': invoice.id, 'itemised_file': BinaryBytes(build_itemised_xlsx(ROWS)),
            'itemised_filename': 'b.xlsx'})
        wizard.action_import()
        self.assertEqual(invoice.item_count, 5)

    def test_loading_does_not_grow_queries_with_the_rows(self):
        def load(count, number):
            rows = [(f'P9Q{number}{index:05d}', 'commission', 1000) for index in range(count)]
            invoice = self.make_invoice(rows=rows, itemised=False, number=number)
            self.env.invalidate_all()
            before = self.env.cr.sql_log_count
            self.load_itemised(invoice, rows)
            return self.env.cr.sql_log_count - before

        small = load(100, '1000101')
        large = load(3000, '1000102')
        self.assertLessEqual(large - small, 40)       # batch INSERT pages, never one query per item
