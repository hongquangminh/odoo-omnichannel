# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Read Shopee itemised billing spreadsheets."""

import io
import re
import unicodedata
import zipfile
from datetime import date, datetime

import openpyxl
from openpyxl.utils.exceptions import InvalidFileException

from odoo.tools.translate import LazyTranslate

from .const import MAX_ITEMISED_BYTES
from .xml_parser import classify_fee_line

_lt = LazyTranslate(__name__)

MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_ROWS = 500_000
_AMOUNT = re.compile(r'-?\d{1,3}(?:,\d{3})+|-?\d+')
_META = {'customer name': 'customer_name', 'serial': 'series', 'no': 'number', 'invoice end period': 'period_end'}
_COLUMNS = {'no.': 'seq', 'order no.': 'order_sn', 'description': 'description',
            'transaction completion date': 'date', 'amount incl. vat': 'amount'}


class ItemisedError(Exception):
    """A lazy-translated reason why the itemised billing file cannot be read."""


def _norm(value):
    if value is None:
        return ''
    return ' '.join(unicodedata.normalize('NFC', str(value)).casefold().split())


def _key(value):
    """The English label in the LAST brackets: 'Số  (No)' -> 'no', 'Mã đơn (Order No.)' -> 'order no.'."""
    found = re.findall(r'\(([^)]*)\)', _norm(value))
    return found[-1].strip() if found else ''


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def parse_amount(value, where):
    """An amount of the list: an int, an integral float, or text like '10,714' / '-94,178' (spec §2.8)."""
    if isinstance(value, bool):
        raise ItemisedError(_lt('%(where)s: invalid amount.', where=where))
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise ItemisedError(_lt('%(where)s: the amount must be a whole number of dong.', where=where))
    text = (value or '').strip().replace('\u00a0', '') if isinstance(value, str) else ''
    if not _AMOUNT.fullmatch(text):
        raise ItemisedError(_lt('%(where)s: invalid amount.', where=where))
    return int(text.replace(',', ''))


def _parse_date(value, where):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value or '').strip(), '%d/%m/%Y').date()
    except ValueError:
        raise ItemisedError(_lt('%(where)s: invalid date. Use DD/MM/YYYY.', where=where)) from None


def _read_data_row(cells, columns, number):
    where = _lt('Row %(row)s', row=number)
    seq = cells[columns['seq']]
    order_sn = str(cells[columns['order_sn']] or '').strip()
    if not re.fullmatch(r'\d+', str(seq if seq is not None else '').strip()):
        if not order_sn:
            return None  # Trailing decoration and notes have no sequence or order number.
        raise ItemisedError(_lt('%(where)s: missing the item sequence number.', where=where))
    if not order_sn:
        raise ItemisedError(_lt('%(where)s: missing the order number.', where=where))
    fee_type = classify_fee_line(str(cells[columns['description']] or ''))
    if not fee_type:
        raise ItemisedError(_lt(
            '%(where)s: the description must identify a fixed commission, service, transaction or AMS fee.',
            where=where,
        ))
    return {'row': number, 'order_sn': order_sn, 'fee_type': fee_type,
            'date': _parse_date(cells[columns['date']], where),
            'amount': parse_amount(cells[columns['amount']], where)}


def _read_sheet(sheet):
    sheet.reset_dimensions()
    meta, columns, rows, total, width = {}, None, [], None, 0
    for number, cells in enumerate(sheet.iter_rows(values_only=True), start=1):
        if number > MAX_ROWS:
            raise ItemisedError(_lt('The itemised billing file exceeds the maximum allowed row count.'))
        if columns is None:
            keys = [_key(cell) for cell in cells]
            if 'order no.' in keys and 'amount incl. vat' in keys:
                columns = {_COLUMNS[key]: index for index, key in enumerate(keys) if key in _COLUMNS}
                missing = set(_COLUMNS.values()) - set(columns)
                if missing:
                    raise ItemisedError(_lt('The header row is missing columns: %(columns)s.',
                                            columns=', '.join(sorted(missing))))
                width = max(columns.values()) + 1
                continue
            for index, cell in enumerate(cells):
                name = _META.get(_key(cell)) if isinstance(cell, str) and '(' in cell else None
                if name and name not in meta:
                    meta[name] = next((value for value in cells[index + 1:] if not _blank(value)), None)
            continue
        cells += (None,) * (width - len(cells))  # Read-only rows may be shorter than the header.
        if all(_blank(cell) for cell in cells):
            continue
        # A numbered fee line can mention (Total) in its description.
        if not _norm(cells[columns['seq']]).isdecimal() and any(
            'tổng cộng' in _norm(cell) or '(total)' in _norm(cell) for cell in cells
        ):
            total = parse_amount(cells[columns['amount']], _lt('Row %(row)s (Total)', row=number))
            break
        row = _read_data_row(cells, columns, number)
        if row is not None:
            rows.append(row)
    if columns is None:
        raise ItemisedError(_lt(
            'The itemised billing header row was not found. It must include Order No. and Amount incl. VAT.',
        ))
    if total is None:
        raise ItemisedError(_lt('The itemised billing file is missing the Total row.'))
    return meta, rows, total


def read_itemised_billing(content: bytes) -> dict:
    """Read the first sheet by column title up to the required Total row.

    Reset the worksheet dimensions because exported dimensions can undercount the actual rows.
    """
    if len(content) > MAX_ITEMISED_BYTES:
        raise ItemisedError(_lt('The itemised billing file is too large (maximum 20 MB).'))
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            uncompressed = sum(info.file_size for info in archive.infolist())
    except (zipfile.BadZipFile, OSError):
        raise ItemisedError(_lt('The itemised billing file is not a valid Excel .xlsx file.')) from None
    if uncompressed > MAX_UNCOMPRESSED_BYTES:
        raise ItemisedError(_lt('The itemised billing file is too large when uncompressed (maximum 200 MB).'))
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except (zipfile.BadZipFile, InvalidFileException, KeyError, OSError):
        raise ItemisedError(_lt('The itemised billing file is not a valid Excel .xlsx file.')) from None
    try:
        meta, rows, total = _read_sheet(workbook.worksheets[0])
    finally:
        workbook.close()
    period_end = meta.get('period_end')
    return {
        'customer_name': str(meta.get('customer_name') or '').strip(),
        'series': str(meta.get('series') or '').strip(),
        'number': str(meta.get('number') or '').strip(),
        'period_end': _parse_date(period_end, _lt('Invoice end period')) if period_end else None,
        'rows': rows,
        'total': total,
    }
