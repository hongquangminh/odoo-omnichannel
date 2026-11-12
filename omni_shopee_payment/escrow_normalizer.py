# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Pure conversion of a Shopee escrow detail into amounts and fee lines (no ORM)."""

from .const import AMOUNT_FIELDS, ESCROW_OTHER_FEE_FIELDS, RETURN_SHIPPING_FIELDS, SIMPLE_FEE_FIELDS


def _num(income, field):
    return float(income.get(field) or 0.0)


def post_release_adjustment(income, returns, release_ts):
    """Sum of the negative adjustments Shopee made after the release of an order with returns.

    A refund after the order completed (``return_refund_type`` RRAOC) is not in ``seller_return_refund``:
    Shopee pays the escrow, then takes the money back with a negative ``order_adjustment`` dated later
    (260830N51BUE7W: +199,423 on 09/09, -199,423 on 18/09). Positive adjustments, such as the reverse
    shipping fee Shopee gives back on a return, are not a claw-back."""
    if not (release_ts and returns):
        return 0.0
    return sum(float(adjustment.get('amount') or 0.0) for adjustment in income.get('order_adjustment') or []
               if float(adjustment.get('amount') or 0.0) < 0 and int(adjustment.get('date') or 0) > release_ts)


def normalize_escrow(detail, release_ts=None):
    """Return ``(amounts, fee_lines)`` for a ``get_escrow_detail`` response.

    ``fee_lines`` is a list of ``{'fee_type', 'label', 'amount'}``; a positive amount is a
    cost to the seller. ``voucher_from_seller`` and ``seller_return_refund`` are not fee
    lines: the first is a discount line on the invoice, the second is matched by credit notes.
    ``release_ts`` (escrow release, epoch seconds): the return claw-backs after it
    (``amounts['post_release_adjustment']``) belong to a later wallet movement, not to this
    payment, and stay out of the adjustment line.
    """
    income = detail.get('order_income') or {}
    amounts = {field: _num(income, field) for field in AMOUNT_FIELDS}
    returns = [str(sn) for sn in (detail.get('return_order_sn_list') or []) if sn]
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
    return amounts, lines
