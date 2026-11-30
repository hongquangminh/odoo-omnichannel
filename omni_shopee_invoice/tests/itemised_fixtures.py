# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=too-many-arguments,too-many-locals
"""Synthetic Shopee itemised billing spreadsheets."""

import io

import openpyxl

DESCRIPTIONS = {
    'commission': 'Phí hoa hồng cố định (Commission Fee)',
    'service': 'Phí dịch vụ (Service Fee)',
    'transaction': 'Phí xử lý giao dịch (Transaction Fee)',
    'ams': 'Phí dịch vụ tiếp thị liên kết PPS (AMS PPS Commission Fee)',
    'withdrawal': 'Withdrawal Fee (Withdrawal Fee)',
    'svs': 'Phí dịch vụ hiển thị tháng (SVS - Display service)',
}
HEADER = ['Số (No.)', 'Mã đơn (Order No.)', 'Mô tả dịch vụ (Description)',
          'Ngày hoàn thành (Transaction Completion Date)', 'Thuế suất (Tax Rate) ',
          'Số tiền trước thuế (Amount excl. VAT)', 'Tiền thuế (VAT Amount)', 'Số tiền sau thuế (Amount incl. VAT)']


def build_itemised_xlsx(rows, *, series='K26TAC', number='1000001', username='demo.shop', period_end='30/09/2026',
                        total=None, total_row=True, as_text=True, blank='', lead=1, header=None):
    """An itemised list shaped like the real ``Shopee Invoice - <end> - <no>.xlsx`` (spec §2.8, Review focus 1):
    sheet ``Itemised Billing``, labels on rows 4-6 (``Số  (No)`` with two spaces), header on row 8, data rows with
    an empty first cell and amounts as text with thousands commas, the ``Tổng cộng`` row with integers and its
    label in the tax-rate column, blank rows and a trailing backtick cell. ``rows``: ``(order_sn, fee_key |
    literal description, amount_incl[, 'DD/MM/YYYY'])``. ``blank`` controls how blank cells are written.
    ``lead``: empty columns before the table (columns are found by title, not by index)."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = 'Itemised Billing'
    pad = [blank] * lead

    def put(cells):
        sheet.append(pad + list(cells))

    put([blank] * 8)
    put([blank] * 8)
    put(['Bảng kê chi tiết (Itemised Billing)'] + [blank] * 7)
    put(['Nhà bán hàng (Customer Name)', blank, username, blank, blank, 'Ký hiệu (Serial)', blank, series])
    put(['Tên đơn vị (Company Name)', blank, 'CÔNG TY DEMO BUYER', blank, blank, 'Số  (No)', blank, number])
    put([blank] * 5 + ['Kỳ hóa đơn (Invoice End Period)', blank, period_end])
    put([blank] * 8)
    put(header or HEADER)
    sums = [0, 0, 0]
    for index, row in enumerate(rows, start=1):
        order_sn, fee, incl = row[:3]
        day = row[3] if len(row) > 3 else '15/09/2026'
        excl = int(round(incl / 1.08))
        tax = incl - excl
        amounts = [f'{excl:,}', f'{tax:,}', f'{incl:,}'] if as_text else [excl, tax, incl]
        sheet.append([None] * lead + [str(index), order_sn, DESCRIPTIONS.get(fee, fee), day,
                                      'Thuế GTGT 8% (VAT 8%)'] + amounts)
        sums = [sums[0] + excl, sums[1] + tax, sums[2] + incl]
    if total_row:
        put([blank] * 4 + ['Tổng cộng (Total) (VND)', sums[0], sums[1], sums[2] if total is None else total])
    for _index in range(3):
        put([blank] * 8)
    put([blank] * 5 + ['`', blank, blank])
    stream = io.BytesIO()
    workbook.save(stream)
    return stream.getvalue()
