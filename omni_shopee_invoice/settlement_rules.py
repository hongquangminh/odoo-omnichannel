# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Choose the resolution for a Shopee fee invoice variance."""


def decide_resolution(variance, type_variances, tolerance, currency):
    """The single decision table of spec §5.4 (D8). Pure: amounts are signed company-currency numbers
    (``variance = V = G + R − D``, ``type_variances`` = per fee type ``V_T = B_T − D_T``).

    ``mode == 'auto'``: ``resolution`` is fixed (``none`` / ``rounding``). ``mode == 'choose'``: the
    manager picks one of ``choices`` (``carry_over`` is the default; ``write_off`` needs a reason).
    ``needs_ack``: some fee type is off by more than the tolerance, so the manager must tick "đã xem
    chênh lệch theo từng loại phí" — also when the total looks small (cross-type offsets).
    """
    def within(value):
        return currency.compare_amounts(abs(value), tolerance) <= 0

    needs_ack = not all(within(value) for value in type_variances.values())
    exact = currency.is_zero(variance) and all(currency.is_zero(value) for value in type_variances.values())
    if exact:
        return {'mode': 'auto', 'resolution': 'none', 'choices': ['none'], 'needs_ack': False}
    if within(variance):
        resolution = 'none' if currency.is_zero(variance) else 'rounding'
        return {'mode': 'auto', 'resolution': resolution, 'choices': [resolution], 'needs_ack': needs_ack}
    return {'mode': 'choose', 'resolution': 'carry_over', 'choices': ['carry_over', 'write_off'],
            'needs_ack': needs_ack}
