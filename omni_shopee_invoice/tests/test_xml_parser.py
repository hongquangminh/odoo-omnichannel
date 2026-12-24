# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-function-docstring,too-many-public-methods
"""Tests for the Shopee fee invoice parser."""

from datetime import date, datetime
from unittest import TestCase
from unittest.mock import patch

from odoo.tests.common import BaseCase, TransactionCase
from odoo.tools.translate import LazyGettext

from ..xml_parser import InvoiceXmlError, classify_fee_line, parse_fee_invoice_xml
from .invoice_fixtures import build_invoice_xml


class TestXmlParser(TransactionCase):
    """Check the refusal through Odoo's environment translation."""

    def test_adjustment_or_replacement_invoice_is_refused(self):
        with self.assertRaises(InvoiceXmlError) as ctx:
            parse_fee_invoice_xml(build_invoice_xml(adjust='1'))
        self.assertIn('replacement or adjustment', self.env._(ctx.exception.args[0]))


class TestXmlParserPure(BaseCase):
    """Decode and validate synthetic invoices without a database."""

    def parse(self, **kwargs):
        return parse_fee_invoice_xml(build_invoice_xml(**kwargs))

    def _assert_refused(self, content, fragment):
        with self.assertRaises(InvoiceXmlError) as ctx:
            parse_fee_invoice_xml(content)
        self.assertIn(fragment, ctx.exception.args[0]._translate('en_US'))  # pylint: disable=protected-access

    def test_valid_invoice(self):
        data = self.parse()
        self.assertEqual((data['form_code'], data['series'], data['number']), ('1', 'K26TAC', '1000001'))
        self.assertEqual(data['invoice_date'], date(2026, 10, 4))
        self.assertEqual(data['pbn'], '2.1.0')
        self.assertEqual((data['seller_vat'], data['buyer_vat']), ('0100000001', '0300000002'))
        self.assertEqual((data['shop_id'], data['shop_username']), ('99000001', 'demo.shop'))
        self.assertEqual((data['amount_untaxed'], data['amount_tax'], data['amount_total']),
                         (1050000, 84000, 1134000))
        self.assertEqual([line['fee_type'] for line in data['lines']], ['commission', 'service', 'transaction'])
        self.assertEqual([line['tax_rate'] for line in data['lines']], [8.0, 8.0, 8.0])
        self.assertEqual([line['amount_tax'] for line in data['lines']], [52800, 15200, 16000])
        self.assertEqual(data['period'], (2026, 9))
        self.assertEqual(data['signing_time'], datetime(2026, 10, 3, 22, 36, 20))
        self.assertIn('DEMO SELLER', data['signer_subject'])

    def test_an_ams_invoice_is_one_ams_line(self):
        data = self.parse(lines=(('ams', 52325554, 4186044),), month='08/2026')
        self.assertEqual([line['fee_type'] for line in data['lines']], ['ams'])
        self.assertEqual((data['amount_total'], data['period']), (56511598, (2026, 8)))

    def test_real_file_shape_bom_crlf_stylesheet_standalone(self):
        clean = self.parse()
        shaped = parse_fee_invoice_xml(build_invoice_xml(bom=True, crlf=True, stylesheet=True))
        self.assertEqual(shaped['lines'], clean['lines'])
        self.assertEqual(shaped['amount_total'], clean['amount_total'])

    def test_withdrawal_and_svs_invoices_are_out_of_scope(self):
        for key in ('withdrawal', 'svs'):
            with self.subTest(key=key):
                self._assert_refused(build_invoice_xml(lines=((key, 10000),)), 'regular vendor bill')
        self._assert_refused(
            build_invoice_xml(lines=(('Phí dịch vụ thương mại điện tử tháng 09/2026 (Seller '
                                      'Value-Added Services - Off-platform Ads)', 20000000),)),
            'regular vendor bill',
        )

    def test_missing_tag_is_named(self):
        xml = build_invoice_xml().replace(b'<NLap>2026-10-04</NLap>', b'')
        self._assert_refused(xml, 'NLap')

    def test_totals_must_match_the_lines(self):
        self._assert_refused(build_invoice_xml(totals=(1050000, 84000, 1134001)), 'TgTTTBSo')
        self._assert_refused(build_invoice_xml(totals=(1050001, 84000, 1134001)), 'TgTCThue')
        self._assert_refused(build_invoice_xml(totals=(1050000, 84001, 1134001)), 'TgTThue')

    def test_only_vnd(self):
        self._assert_refused(build_invoice_xml(currency='USD'), 'VND')

    def test_doctype_is_refused_before_any_entity_is_resolved(self):
        content = build_invoice_xml(doctype='<!DOCTYPE HDon>')
        for xml in (content, content.decode().replace('UTF-8', 'UTF-16').encode('utf-16')):
            with self.subTest(encoding=xml[:3]):
                self._assert_refused(xml, 'DOCTYPE')

    def test_oversized_file(self):
        self._assert_refused(b'<HDon>' + b'x' * (5 * 1024 * 1024 + 1), 'too large')

    def test_not_xml_and_wrong_root(self):
        self._assert_refused(b'not xml at all', 'XML')
        self._assert_refused(build_invoice_xml(root='Other'), 'HDon')

    def test_no_lines(self):
        self._assert_refused(build_invoice_xml(lines=()), 'no product or service lines')

    def test_missing_tax_amount_tag(self):
        self._assert_refused(build_invoice_xml(drop_tax_tag=True), 'Tiền thuế')

    def test_unsupported_tax_rate(self):
        self._assert_refused(build_invoice_xml(rate='KCT'), 'KCT')

    def test_two_lines_of_one_fee_type_are_refused(self):
        lines = (('service', 1000), ('service', 2000))
        self._assert_refused(build_invoice_xml(lines=lines), 'same fee type')

    def test_fee_line_classification(self):
        cases = {
            'Phí hoa hồng cố định 09/2026 x (Commission Fee 09/2026 x)': 'commission',
            'Phí dịch vụ 09/2026 x (Service Fee 09/2026 x)': 'service',
            'Phí xử lý giao dịch 09/2026 x (Transaction Fee 09/2026 x)': 'transaction',
            'Phí dịch vụ tiếp thị liên kết PPS 08/2026 x (AMS PPS Commission Fee 08/2026 x)': 'ams',
            'Phí dịch vụ tiếp thị liên kết PPS 08/2026': 'ams',        # Vietnamese only: before "dịch vụ"
            'Phí hoa hồng cố định 09/2026': 'commission',
            'PHÍ DỊCH VỤ 09/2026': 'service',
            'Phí xử lý giao dịch 09/2026': 'transaction',
            'Phí hoa hồng cố định (Commission Fee)': 'commission',     # itemised descriptions use the same rule
            'Phí dịch vụ tiếp thị liên kết PPS (AMS PPS Commission Fee)': 'ams',
            'Phí dịch vụ hiển thị tháng (SVS - Display service)': False,   # out of scope, not "service"
            'Withdrawal Fee (Withdrawal Fee)': False,
            'Phí quảng cáo 09/2026': False,
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(classify_fee_line(name), expected)

    def test_unknown_line_keeps_an_empty_fee_type(self):
        data = self.parse(lines=(('commission', 1000), ('Phí quảng cáo 09/2026 demo', 500)))
        self.assertEqual([line['fee_type'] for line in data['lines']], ['commission', False])

    def test_ambiguous_or_invalid_period_is_not_prefilled(self):
        for month in ('08/2026 - 09/2026', '109/2026', '09/20260', '09/0000'):
            with self.subTest(month=month):
                self.assertIsNone(self.parse(month=month)['period'])

    def test_values_must_remain_finite_after_conversion_to_float(self):
        xml = build_invoice_xml(lines=(('service', 1000, 0),))
        self._assert_refused(xml.replace(b'>1000<', b'>1E400<'), 'Invalid amount')
        self._assert_refused(build_invoice_xml(rate='9' * 400 + '%'), 'Invalid amount')

    def test_period_hint_needs_one_month_on_every_line(self):
        mixed = (('Phí dịch vụ 08/2026 a (Service Fee 08/2026 a)', 1000),
                 ('Phí hoa hồng cố định 09/2026 a (Commission Fee 09/2026 a)', 1000))
        self.assertIsNone(self.parse(lines=mixed)['period'])
        self.assertIsNone(self.parse(lines=(('Phí dịch vụ không có tháng', 1000),))['period'])

    def test_no_swift_code_leaves_the_shop_unknown(self):
        self.assertIsNone(self.parse(shop_id='')['shop_id'])

    def test_no_signature_block(self):
        data = self.parse(signing='')
        self.assertEqual((data['signing_time'], data['signer_subject']), (None, ''))

    def test_signing_time_is_converted_to_naive_utc(self):
        expected = datetime(2026, 10, 5, 3, 23, 11)
        for signing in ('2026-10-05T10:23:11', '2026-10-05T10:23:11+07:00', '2026-10-05T03:23:11Z'):
            with self.subTest(signing=signing):
                self.assertEqual(self.parse(signing=signing)['signing_time'], expected)

    def test_replacement_invoice_is_refused_even_without_hdcttchinh(self):
        for tchdon, hdcttchinh in (('1', '0'), ('2', None), ('', '0'), ('0', None)):
            with self.subTest(tchdon=tchdon, hdcttchinh=hdcttchinh):
                self._assert_refused(build_invoice_xml(tchdon=tchdon, hdcttchinh=hdcttchinh), 'manual')

    def test_related_invoice_block_without_tchdon_is_refused(self):
        for tag in ('LHDCLQuan', 'SHDCLQuan', 'Other'):
            with self.subTest(tag=tag):
                self._assert_refused(build_invoice_xml(related={tag: '1'}), 'manual')

    def test_empty_related_invoice_block_is_accepted(self):
        for related in ({}, {'LHDCLQuan': ' ', 'SHDCLQuan': ''}):
            with self.subTest(related=related):
                self.assertEqual(self.parse(related=related), self.parse())

    def test_hdcttchinh_nonzero_still_refused(self):
        self._assert_refused(build_invoice_xml(hdcttchinh='2'), 'manual')

    def test_pban_missing_is_refused(self):
        self._assert_refused(build_invoice_xml(pbn=None), '(PBan) is missing')

    def test_pban_unknown_is_refused_and_names_version(self):
        self._assert_refused(build_invoice_xml(pbn='9.9.9', currency='USD'), '9.9.9')

    def test_pban_211_refused_until_confirmed(self):
        self._assert_refused(build_invoice_xml(pbn='2.1.1'), '2.1.1')

    def test_tax_rate_per_line_kept(self):
        data = self.parse(lines=(('service', 1000, 80, 8), ('commission', 1000, 100, 10)))
        self.assertEqual([line['tax_rate'] for line in data['lines']], [8.0, 10.0])

    def test_tax_rate_not_percent_refused(self):
        self._assert_refused(build_invoice_xml(rate='KCT'), 'KCT')

    def test_no_record_created_on_refusal(self):
        xml = build_invoice_xml(tchdon='1')
        with patch('odoo.sql_db.Cursor.execute', side_effect=AssertionError('Parser must not use SQL')):
            with TestCase.assertRaises(self, InvoiceXmlError) as ctx:
                parse_fee_invoice_xml(xml)
        self.assertIsInstance(ctx.exception.args[0], LazyGettext)
