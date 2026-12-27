# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Pure conversion of a Shopee escrow detail into amounts and fee lines (no ORM)."""

from math import isfinite

from odoo.addons.omni_shopee.exceptions import (  # pylint: disable=import-error,no-name-in-module
    ShopeeResponseFormatError,
)

from .const import AMOUNT_FIELDS, ESCROW_OTHER_FEE_FIELDS, RETURN_SHIPPING_FIELDS, SIMPLE_FEE_FIELDS


_OPERATION = 'get_escrow_detail'
# Broad sanity ceiling in major currency units, including whole-unit currencies such as VND.
_MAX_AMOUNT = 10**12
_NONNEGATIVE_FIELDS = {'cost_of_goods_sold', 'original_cost_of_goods_sold', 'buyer_paid_shipping_fee'}


def _num(income, field):
    value = income.get(field)
    if value is None:
        return 0.0
    if isinstance(value, bool):
        raise ShopeeResponseFormatError(_OPERATION, field)
    try:
        amount = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ShopeeResponseFormatError(_OPERATION, field) from None
    if not isfinite(amount) or abs(amount) > _MAX_AMOUNT or (field in _NONNEGATIVE_FIELDS and amount < 0):
        raise ShopeeResponseFormatError(_OPERATION, field)
    return amount


def adjustment_gap(income, change, *, currency, has_returns):
    """Compare the signed escrow change with each supplied total, including late wallet movements."""
    totals = []
    if income.get('total_adjustment_amount') is not None:
        totals.append(_num(income, 'total_adjustment_amount'))
    entries = income.get('order_adjustment')
    if has_returns and change < 0 and not entries:
        # A total alone cannot distinguish a fee from a later wallet recovery.
        raise ShopeeResponseFormatError(_OPERATION, 'order_adjustment.date')
    if entries is not None:
        item_total = 0.0
        for entry in entries:
            if entry.get('amount') is None:
                raise ShopeeResponseFormatError(_OPERATION, 'order_adjustment.amount')
            amount = _num(entry, 'amount')
            if entry.get('currency') != currency:
                raise ShopeeResponseFormatError(_OPERATION, 'order_adjustment.currency')
            reason = str(entry.get('adjustment_reason')).strip().casefold()
            if amount < 0 and not has_returns and reason in {'refund', 'trả hàng/ hoàn tiền'}:
                raise ShopeeResponseFormatError(_OPERATION, 'return_order_sn_list')
            if has_returns and amount < 0:
                date = str(entry.get('date'))
                if not date.isdecimal() or int(date) <= 0:
                    raise ShopeeResponseFormatError(_OPERATION, 'order_adjustment.date')
            item_total += amount
        totals.append(item_total)
    if not totals:
        return abs(change)
    return max(change, *totals) - min(change, *totals)


def post_release_adjustment(income, returns, release_ts):
    """Sum of the negative adjustments Shopee made after the release of an order with returns.

    A refund after the order completed (``return_refund_type`` RRAOC) is not in ``seller_return_refund``:
    Shopee pays the escrow, then takes the money back with a negative ``order_adjustment`` dated later.
    Positive adjustments, such as refunded reverse shipping, do not count as claw-backs."""
    entries = income.get('order_adjustment', [])
    if entries is None:
        return 0.0
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise ShopeeResponseFormatError(_OPERATION, 'order_adjustment')
    total = 0.0
    for entry in entries:
        amount = _num(entry, 'amount')
        if release_ts and returns and amount < 0:
            try:
                date = int(entry.get('date') or 0)
            except (ValueError, TypeError, OverflowError):
                raise ShopeeResponseFormatError(_OPERATION, 'order_adjustment.date') from None
            if date > release_ts:
                total += amount
    if abs(total) > _MAX_AMOUNT:
        raise ShopeeResponseFormatError(_OPERATION, 'order_adjustment.amount')
    return total


def normalize_escrow(detail, release_ts=None, *, allow_empty=False):
    """Return ``(amounts, fee_lines)`` for a ``get_escrow_detail`` response.

    ``fee_lines`` is a list of ``{'fee_type', 'label', 'amount'}``; a positive amount is a
    cost to the seller. ``voucher_from_seller`` and ``seller_return_refund`` are not fee
    lines: the first is a discount line on the invoice, the second is matched by credit notes.
    ``release_ts`` (escrow release, epoch seconds): the return claw-backs after it
    (``amounts['post_release_adjustment']``) belong to a later wallet movement, not to this
    payment, and stay out of the adjustment line. A cancelled order may have an explicit empty income dict.
    """
    income = detail.get('order_income')
    if not isinstance(income, dict):
        raise ShopeeResponseFormatError(_OPERATION, 'order_income')
    if any(income.get(field) is not None for field in AMOUNT_FIELDS) \
            and income.get('escrow_amount_after_adjustment') is None:
        # Missing is not zero: a default 0 would book the whole escrow as a fabricated adjustment.
        raise ShopeeResponseFormatError(_OPERATION, 'escrow_amount_after_adjustment')
    amounts = {field: _num(income, field) for field in AMOUNT_FIELDS}
    returns = detail.get('return_order_sn_list')
    if returns is None:
        returns = []
    if not isinstance(returns, list) or any(not isinstance(sn, str) or ',' in sn for sn in returns):
        raise ShopeeResponseFormatError(_OPERATION, 'return_order_sn_list')
    returns = [sn for sn in returns if sn]
    amounts['return_order_sn_list'] = ','.join(returns)
    amounts['post_release_adjustment'] = post_release_adjustment(income, returns, release_ts)

    lines = []

    def add(fee_type, field, amount):
        if amount:
            lines.append({'fee_type': fee_type, 'label': f'{fee_type}: {field}', 'amount': amount})

    for fee_type, field in SIMPLE_FEE_FIELDS:
        add(fee_type, field, _num(income, field))
    shipping = (
        _num(income, 'actual_shipping_fee')
        - _num(income, 'shopee_shipping_rebate')
        - _num(income, 'shipping_fee_discount_from_3pl')
    )
    add('shipping', 'actual_shipping_fee', shipping)
    for field in RETURN_SHIPPING_FIELDS:
        add('return_shipping', field, _num(income, field))
    for field in ESCROW_OTHER_FEE_FIELDS:
        add('other', field, _num(income, field))
    add('adjustment', 'escrow_amount_after_adjustment',
        amounts['escrow_amount'] - amounts['escrow_amount_after_adjustment'] + amounts['post_release_adjustment'])
    has_amount = any(income.get(field) is not None for field in AMOUNT_FIELDS)
    if not (has_amount or lines or income.get('order_adjustment') or (allow_empty and not income)):
        raise ShopeeResponseFormatError(_OPERATION, 'order_income')
    return amounts, lines


def return_adjustments_match(income, currency):
    """Require independent support for the change, not the balancing fee derived from it."""
    if income.get('escrow_amount') is None or income.get('escrow_amount_after_adjustment') is None:
        return False
    entries = income.get('order_adjustment') or []
    try:
        change = _num(income, 'escrow_amount_after_adjustment') - _num(income, 'escrow_amount')
        if any(entry.get('amount') is None or not str(entry.get('date')).isdecimal() or _num(entry, 'date') <= 0
               or entry.get('currency') != currency.name for entry in entries):
            return False
        totals = [change, sum(_num(entry, 'amount') for entry in entries)]
        if income.get('total_adjustment_amount') is not None:
            totals.append(_num(income, 'total_adjustment_amount'))
    except ShopeeResponseFormatError:
        return False
    return not currency.compare_amounts(max(totals), min(totals))
