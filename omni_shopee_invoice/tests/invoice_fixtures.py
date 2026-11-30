# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=too-many-arguments,too-many-locals
"""Synthetic Shopee fee invoice XML."""

from decimal import ROUND_HALF_UP, Decimal

FEE_NAMES = {
    'commission': ('Phí hoa hồng cố định', 'Commission Fee'),
    'service': ('Phí dịch vụ', 'Service Fee'),
    'transaction': ('Phí xử lý giao dịch', 'Transaction Fee'),
    'ams': ('Phí dịch vụ tiếp thị liên kết PPS', 'AMS PPS Commission Fee'),
    'withdrawal': ('Phí rút tiền', 'Withdrawal Fee'),
    'svs': ('Phí dịch vụ hiển thị tháng', 'SVS - Display service'),
}
DEFAULT_LINES = (('commission', 660000), ('service', 190000), ('transaction', 200000))  # invented amounts


def vat(net, rate=8):
    """Tax of one invoice line, rounded half up like the e-invoice system (and Odoo ``round_per_line``)."""
    return int((Decimal(net) * rate / 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def build_invoice_xml(*, number='1000001', series='K26TAC', form='1', issued='2026-10-04', currency='VND',
                      adjust=None,
                      seller_vat='0100000001', buyer_vat='0300000002', shop_id='99000001', username='demo.shop',
                      lines=DEFAULT_LINES, month='09/2026', totals=None, doctype='', bom=False, stylesheet=True,
                      crlf=False, drop_tax_tag=False, signing='2026-10-04T05:36:20', rate='8%', root='HDon',
                      pbn='2.1.0', tchdon=None, hdcttchinh=None, related=None):
    """An invoice shaped like the real TT78 file (spec §2.2) with invented parties and amounts.

    Lines contain a fee key or name, net amount, optional tax amount and optional tax rate.
    Totals can override the computed net, tax and gross amounts.
    """
    items, sum_net, sum_tax = [], 0, 0
    for index, line in enumerate(lines, start=1):
        key, net = line[0], line[1]
        line_rate = line[3] if len(line) > 3 else rate
        if not isinstance(line_rate, str):
            line_rate = f'{line_rate}%'
        tax = line[2] if len(line) > 2 else vat(net)
        if key in FEE_NAMES:
            vi, en = FEE_NAMES[key]
            name = f'{vi} {month} {username} ({en} {month} {username})'
        else:
            name = key
        tax_xml = '' if drop_tax_tag else (
            f'<TTKhac><TTin><TTruong>Tiền thuế</TTruong><KDLieu>numeric</KDLieu><DLieu>{tax}</DLieu></TTin></TTKhac>')
        items.append(f'<HHDVu><TChat>1</TChat><STT>{index}</STT><THHDVu>{name}</THHDVu><SLuong>1</SLuong>'
                     f'<DGia>{net}</DGia><ThTien>{net}</ThTien><TSuat>{line_rate}</TSuat>{tax_xml}</HHDVu>')
        sum_net += net
        sum_tax += tax
    net_total, tax_total, grand = totals or (sum_net, sum_tax, sum_net + sum_tax)
    signature = (
        '<DSCKS><NBan><Signature Id="NBan-data123" xmlns="http://www.w3.org/2000/09/xmldsig#"><SignedInfo/>'
        '<SignatureValue>AAAA</SignatureValue><KeyInfo><X509Data><X509SubjectName>CN=DEMO SELLER, O=DEMO'
        '</X509SubjectName></X509Data></KeyInfo><Object Id="Object-NBan-data123"><SignatureProperties xmlns="">'
        f'<SignatureProperty Id="p1" Target="#NBan-data123"><SigningTime>{signing}</SigningTime>'
        '</SignatureProperty></SignatureProperties></Object></Signature></NBan></DSCKS>') if signing else ''
    swift = (f'<TTin><TTruong>TTMR</TTruong><KDLieu>string</KDLieu><DLieu><SWIFT_CODE>{shop_id}</SWIFT_CODE></DLieu>'
             '</TTin>') if shop_id else ''
    version = '' if pbn is None else f'<PBan>{pbn}</PBan>'
    lease_value = adjust if hdcttchinh is None else hdcttchinh
    lease = '' if lease_value is None else f'<HDCTTChinh>{lease_value}</HDCTTChinh>'
    if tchdon is not None:
        related = {**(related or {}), 'TCHDon': tchdon}
    related_xml = ''
    if related is not None:
        children = ''.join(f'<{tag}>{value}</{tag}>' for tag, value in related.items())
        related_xml = f'<TTHDLQuan>{children}</TTHDLQuan>'
    body = (
        f'<{root}><DLHDon Id="data123"><TTChung>{version}<THDon>Hóa đơn giá trị gia tăng</THDon>'
        f'<KHMSHDon>{form}</KHMSHDon><KHHDon>{series}</KHHDon><SHDon>{number}</SHDon><NLap>{issued}</NLap>'
        f'{lease}<DVTTe>{currency}</DVTTe><TGia>1</TGia>{related_xml}</TTChung>'
        f'<NDHDon><NBan><Ten>CÔNG TY DEMO SELLER</Ten><MST>{seller_vat}</MST></NBan>'
        f'<NMua><Ten>CÔNG TY DEMO BUYER</Ten><MST>{buyer_vat}</MST><HVTNMHang>{username}</HVTNMHang></NMua>'
        f'<DSHHDVu>{"".join(items)}</DSHHDVu>'
        f'<TToan><TgTCThue>{net_total}</TgTCThue><TgTThue>{tax_total}</TgTThue><TgTTTBSo>{grand}</TgTTTBSo></TToan>'
        f'</NDHDon><TTKhac><TTin><TTruong>Loại hiển thị</TTruong><KDLieu>string</KDLieu><DLieu>HD</DLieu></TTin>'
        f'{swift}</TTKhac></DLHDon>{signature}</{root}>')
    head = '<?xml version="1.0" encoding="UTF-8" standalone="no"?>'
    if stylesheet:
        head += "<?xml-stylesheet type='text/xsl' href='demo.xslt' ?>"
    text = head + doctype + body
    if crlf:
        text = text.replace('><', '>\r\n<')
    return (('\ufeff' if bom else '') + text).encode('utf-8')
