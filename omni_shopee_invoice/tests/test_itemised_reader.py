# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-function-docstring
"""Tests for the Shopee itemised billing reader."""

from datetime import date

from odoo.tests.common import TransactionCase

from ..itemised_reader import ItemisedError, check_itemised_total, parse_amount, read_itemised_billing
from .itemised_fixtures import build_itemised_xlsx

ROWS = [('P9A0001', 'commission', 383144, '01/09/2026'), ('P9A0001', 'service', 42870, '01/09/2026'),
        ('P9A0002', 'transaction', 10714), ('P9A0001', 'commission', -94178, '28/09/2026')]


class TestItemisedReader(TransactionCase):
    """Exercise the source reader contract using synthetic spreadsheets."""

    def _read_rows(self, rows=None, **kwargs):
        return read_itemised_billing(build_itemised_xlsx(ROWS if rows is None else rows, **kwargs))

    def _assert_refused(self, content, fragment):
        with self.assertRaises(ItemisedError) as ctx:
            read_itemised_billing(content)
        self.assertIn(fragment, self.env._(ctx.exception.args[0]))

    def test_real_layout_text_amounts_commas_and_negatives(self):
        data = self._read_rows()
        self.assertEqual((data['customer_name'], data['series'], data['number']), ('demo.shop', 'K26TAC', '1000001'))
        self.assertEqual(data['period_end'], date(2026, 9, 30))
        self.assertEqual([(row['order_sn'], row['fee_type'], row['amount']) for row in data['rows']], [
            ('P9A0001', 'commission', 383144), ('P9A0001', 'service', 42870), ('P9A0002', 'transaction', 10714),
            ('P9A0001', 'commission', -94178)])
        self.assertEqual(data['rows'][0]['date'], date(2026, 9, 1))
        self.assertEqual(data['rows'][0]['row'], 9)                       # sheet row number, for messages
        self.assertEqual(data['total'], 383144 + 42870 + 10714 - 94178)

    def test_real_layout_with_none_blanks_and_numbers(self):
        data = self._read_rows(blank=None, as_text=False)
        self.assertEqual(len(data['rows']), 4)
        self.assertEqual(data['total'], 342550)

    def test_columns_are_found_by_title(self):
        data = self._read_rows(lead=3)
        self.assertEqual(len(data['rows']), 4)

    def test_ams_description(self):
        data = self._read_rows(rows=[('P9AMS1', 'ams', 11571, '01/08/2026')], period_end='31/08/2026')
        self.assertEqual(data['rows'][0]['fee_type'], 'ams')

    def test_unknown_or_out_of_scope_description_names_the_row(self):
        for fee in ('Phí quảng cáo (Ads)', 'withdrawal', 'svs'):
            with self.subTest(fee=fee):
                self._assert_refused(build_itemised_xlsx([('P9A0003', fee, 1000)]), 'Row 9')

    def test_bad_amount_text(self):
        for text, value in (('10,714', 10714), ('-94,178', -94178), ('0', 0), ('1234', 1234),
                            (1134261255, 1134261255), (12.0, 12), (' 2,000 ', 2000)):
            with self.subTest(text=text):
                self.assertEqual(parse_amount(text, 'x'), value)
        for text in ('1.234', '12,34', '1,2345', 'abc', '', None, 12.5, '--1'):
            with self.subTest(text=text), self.assertRaises(ItemisedError):
                parse_amount(text, 'x')

    def test_bad_date_names_the_row(self):
        self._assert_refused(build_itemised_xlsx([('P9A0005', 'commission', 1000, '2026-09-01')]), 'Row 9')

    def test_missing_total_row(self):
        self._assert_refused(build_itemised_xlsx(ROWS, total_row=False), 'Total row')

    def test_missing_header(self):
        header = ['Số (No.)', 'Mã (Code)', 'Mô tả dịch vụ (Description)', 'Ngày (Date)', 'Thuế', 'a', 'b', 'c']
        self._assert_refused(build_itemised_xlsx(ROWS, header=header), 'header row')

    def test_not_an_xlsx_and_too_large(self):
        self._assert_refused(b'not a workbook', 'xlsx')
        self._assert_refused(b'x' * (20 * 1024 * 1024 + 1), '20 MB')

    def test_a_long_list_is_read_whole(self):
        rows = [(f'P9L{index:05d}', 'commission', 1000 + index) for index in range(3000)]
        data = self._read_rows(rows=rows)
        self.assertEqual(len(data['rows']), 3000)
        self.assertEqual(data['total'], sum(1000 + index for index in range(3000)))

    def test_standalone_total_check(self):
        content_bad = build_itemised_xlsx(ROWS, total=999999)
        with self.assertRaises(ItemisedError) as ctx:
            read_itemised_billing(content_bad, check_total=True)
        self.assertIn('does not match the Total row', self.env._(ctx.exception.args[0]))
        data_bad = read_itemised_billing(content_bad, check_total=False)
        with self.assertRaises(ItemisedError):
            check_itemised_total(data_bad)
        data_good = self._read_rows()
        check_itemised_total(data_good)  # does not raise
