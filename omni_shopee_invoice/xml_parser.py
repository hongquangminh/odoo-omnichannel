# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Parse Shopee fee invoice XML without database access."""

import math
import re
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from lxml import etree

from odoo.tools.translate import LazyTranslate

from .const import CONFIRMED_PBAN

_lt = LazyTranslate(__name__)

MAX_BYTES = 5 * 1024 * 1024
TAX_TAG = 'Tiền thuế'
_PARSER_OPTIONS = {'resolve_entities': False, 'no_network': True, 'load_dtd': False, 'dtd_validation': False,
                   'huge_tree': False}
_VIETNAM_TZ = ZoneInfo('Asia/Ho_Chi_Minh')


class InvoiceXmlError(Exception):
    """A lazy-translated reason why the invoice cannot be imported."""


def _norm(text):
    return ' '.join(unicodedata.normalize('NFC', text or '').casefold().split())


# Withdrawal fees, SVS display services and off-platform ads are outside invoice settlement.
_OUT_OF_SCOPE = tuple(_norm(marker) for marker in (
    'withdrawal fee', 'phí rút tiền', 'svs', 'off-platform ads', 'seller value-added services'))
_VI_AMS = _norm('tiếp thị liên kết')
_VI_COMMISSION = _norm('hoa hồng cố định')
_VI_TRANSACTION = _norm('xử lý giao dịch')
_VI_SERVICE = _norm('dịch vụ')


def is_out_of_scope(name: str) -> bool:
    """Check whether the description names an unsupported service."""
    text = _norm(name)
    return any(marker in text for marker in _OUT_OF_SCOPE)


def classify_fee_line(name: str) -> str | bool:
    """Fee type of an XML line name or an itemised description (§5.1a step 6, P15): the English phrase in
    brackets first (``AMS PPS Commission Fee`` before ``Commission Fee``), then the Vietnamese one
    ("tiếp thị liên kết" before "dịch vụ"). Out-of-scope services are never a fee type."""
    if is_out_of_scope(name):
        return False
    text = _norm(name)
    for chunk in re.findall(r'\(([^)]*)\)', text):
        if 'ams' in chunk.split() and 'commission fee' in chunk:
            return 'ams'
        for marker, fee_type in (
            ('commission fee', 'commission'),
            ('service fee', 'service'),
            ('transaction fee', 'transaction'),
        ):
            if marker in chunk:
                return fee_type
    for marker, fee_type in (
        (_VI_AMS, 'ams'),
        (_VI_COMMISSION, 'commission'),
        (_VI_TRANSACTION, 'transaction'),
        (_VI_SERVICE, 'service'),
    ):
        if marker in text:
            return fee_type
    return False


def _text(node, path, *, required=True, line=None):
    text = (node.findtext(path) or '').strip()
    if required and not text:
        if line is not None:
            raise InvoiceXmlError(_lt('Invoice line %(line)s is missing the %(tag)s tag.', line=line, tag=path))
        raise InvoiceXmlError(_lt('The invoice is missing the %(tag)s tag.', tag=path))
    return text


def _decimal(text, tag, *, line=None):
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        value = None
    if value is not None and value.is_finite() and math.isfinite(float(value)):
        return value
    if line is not None:
        raise InvoiceXmlError(_lt('Invalid amount in %(tag)s on invoice line %(line)s.', tag=tag, line=line))
    raise InvoiceXmlError(_lt('Invalid amount in %(tag)s.', tag=tag))


def _date(text):
    try:
        return datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        raise InvoiceXmlError(_lt('Invalid invoice date in NLap.')) from None


def _parse_lines(root):
    lines = []
    for index, item in enumerate(root.findall('DLHDon/NDHDon/DSHHDVu/HHDVu'), start=1):
        name = _text(item, 'THHDVu', line=index)
        if is_out_of_scope(name):
            raise InvoiceXmlError(_lt(
                'Invoice line %(line)s is for an unsupported service. Enter it as a regular vendor bill.',
                line=index,
            ))
        tax_text = None
        for info in item.findall('TTKhac/TTin'):
            if _norm(info.findtext('TTruong')) == _norm(TAX_TAG):
                tax_text = info.findtext('DLieu')
        if tax_text is None:
            raise InvoiceXmlError(_lt(
                'Invoice line %(line)s is missing %(tag)s (TTKhac).', line=index, tag=TAX_TAG,
            ))
        rate_text = _text(item, 'TSuat', line=index)
        match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*%', rate_text)
        if not match:
            raise InvoiceXmlError(_lt(
                'Unsupported tax rate %(rate)s on invoice line %(line)s. Use a percentage such as 8%%.',
                rate=rate_text, line=index,
            ))
        lines.append({
            'sequence': index,
            'name': name,
            'fee_type': classify_fee_line(name),
            'amount_untaxed': _decimal(_text(item, 'ThTien', line=index), 'ThTien', line=index),
            'tax_rate': _decimal(match.group(1), 'TSuat', line=index),
            'amount_tax': _decimal(tax_text, TAX_TAG, line=index),
        })
    if not lines:
        raise InvoiceXmlError(_lt('The invoice has no product or service lines.'))
    types = [line['fee_type'] for line in lines if line['fee_type']]
    if len(types) != len(set(types)):
        raise InvoiceXmlError(_lt('The invoice has multiple lines of the same fee type. Enter it manually.'))
    return lines


def _check_totals(root, lines):
    net = _decimal(_text(root, 'DLHDon/NDHDon/TToan/TgTCThue'), 'TgTCThue')
    tax = _decimal(_text(root, 'DLHDon/NDHDon/TToan/TgTThue'), 'TgTThue')
    total = _decimal(_text(root, 'DLHDon/NDHDon/TToan/TgTTTBSo'), 'TgTTTBSo')
    if sum(line['amount_untaxed'] for line in lines) != net:
        raise InvoiceXmlError(_lt('The sum of line amounts (ThTien) does not match TgTCThue.'))
    if sum(line['amount_tax'] for line in lines) != tax:
        raise InvoiceXmlError(_lt('The sum of line taxes does not match TgTThue.'))
    if net + tax != total:
        raise InvoiceXmlError(_lt('TgTCThue plus TgTThue does not match TgTTTBSo.'))
    return net, tax, total


def _infer_period(lines):
    months = set()
    for line in lines:
        found = re.findall(r'(?<!\d)(\d{2})/(\d{4})(?!\d)', line['name'])
        if not found:
            return None
        months.update((int(year), int(month)) for month, year in found)
    if len(months) == 1:
        year, month = months.pop()
        if year and 1 <= month <= 12:
            return year, month
    return None


def _signing_time(root):
    signing = root.find('.//{*}SigningTime')
    signing_time = None
    if signing is not None and signing.text:
        try:
            dt = datetime.fromisoformat(signing.text.strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_VIETNAM_TZ)
            signing_time = dt.astimezone(timezone.utc).replace(tzinfo=None)
        except ValueError:
            signing_time = None
    return signing_time


def parse_fee_invoice_xml(content: bytes) -> dict:
    """Read a Shopee fee invoice and validate it before any import can write to the database."""
    if len(content) > MAX_BYTES:
        raise InvoiceXmlError(_lt('The XML file is too large (maximum 5 MB).'))
    if re.search(rb'<!DOCTYPE', content, re.IGNORECASE):
        raise InvoiceXmlError(_lt('DOCTYPE declarations are not allowed in invoice XML.'))
    # pylint: disable=c-extension-no-member
    try:
        root = etree.fromstring(content, etree.XMLParser(**_PARSER_OPTIONS))
    except etree.XMLSyntaxError:
        raise InvoiceXmlError(_lt('The file is not valid XML.')) from None
    # A byte search does not see declarations in encodings such as UTF-16.
    if root.getroottree().docinfo.doctype:
        raise InvoiceXmlError(_lt('DOCTYPE declarations are not allowed in invoice XML.'))
    if root.tag != 'HDon':
        raise InvoiceXmlError(_lt('The invoice XML root tag must be HDon.'))

    pbn = _text(root, 'DLHDon/TTChung/PBan', required=False)
    if not pbn:
        raise InvoiceXmlError(_lt('The invoice version (PBan) is missing. Enter the invoice manually.'))
    if pbn not in CONFIRMED_PBAN:
        raise InvoiceXmlError(_lt(
            'Unsupported invoice version (PBan): %(version)s. Enter the invoice manually.', version=pbn,
        ))

    adjust = _text(root, 'DLHDon/TTChung/HDCTTChinh', required=False)
    related = root.findall('DLHDon/TTChung/TTHDLQuan')
    if adjust not in ('', '0') or any(
        block.find('TCHDon') is not None or any(value.strip() for value in block.xpath('./*//text()'))
        for block in related
    ):
        raise InvoiceXmlError(_lt('Enter replacement or adjustment invoices manually.'))

    currency = _text(root, 'DLHDon/TTChung/DVTTe')
    if currency != 'VND':
        raise InvoiceXmlError(_lt('Only VND invoices are supported.'))

    lines = _parse_lines(root)
    net, tax, total = _check_totals(root, lines)
    subject = root.find('.//{*}X509SubjectName')
    shop_id = root.find('DLHDon/TTKhac/TTin[TTruong="TTMR"]/DLieu/SWIFT_CODE')
    return {
        'form_code': _text(root, 'DLHDon/TTChung/KHMSHDon'),
        'series': _text(root, 'DLHDon/TTChung/KHHDon'),
        'number': _text(root, 'DLHDon/TTChung/SHDon'),
        'invoice_date': _date(_text(root, 'DLHDon/TTChung/NLap')),
        'currency': currency,
        'adjust_flag': adjust or '0',
        'pbn': pbn,
        'seller_vat': _text(root, 'DLHDon/NDHDon/NBan/MST'),
        'seller_name': _text(root, 'DLHDon/NDHDon/NBan/Ten', required=False),
        'buyer_vat': _text(root, 'DLHDon/NDHDon/NMua/MST'),
        'buyer_name': _text(root, 'DLHDon/NDHDon/NMua/Ten', required=False),
        'shop_username': _text(root, 'DLHDon/NDHDon/NMua/HVTNMHang', required=False),
        'shop_id': ((shop_id.text or '').strip() or None) if shop_id is not None else None,
        'amount_untaxed': float(net),
        'amount_tax': float(tax),
        'amount_total': float(total),
        'lines': [dict(line, amount_untaxed=float(line['amount_untaxed']), tax_rate=float(line['tax_rate']),
                       amount_tax=float(line['amount_tax'])) for line in lines],
        'period': _infer_period(lines),
        'signing_time': _signing_time(root),
        'signer_subject': (subject.text or '').strip() if subject is not None else '',
    }
