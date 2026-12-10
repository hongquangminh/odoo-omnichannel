# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Ship cut-off at go-live: which orders not yet in Odoo belong to the legacy system.

Pure functions: nothing here reads or writes the database.
"""
from collections import namedtuple

from . import const

Decision = namedtuple('Decision', 'keep reason state')
KEEP = Decision(True, False, False)

_KNOWN_PACKAGE_STATUSES = frozenset(
    const.PACKAGE_NOT_PICKED_STATUSES + const.PACKAGE_CANCELLED_STATUSES + const.PACKAGE_PICKED_STATUSES
)
_NOT_SHIPPED_PACKAGE_STATUSES = frozenset(const.PACKAGE_NOT_PICKED_STATUSES + const.PACKAGE_CANCELLED_STATUSES)


def as_epoch(value):
    """Epoch seconds from a Shopee timestamp; anything that is not a positive number counts as 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value) if value > 0 else 0


def creation_epoch(detail):
    """Shopee sends whole epoch seconds, with a date representable by Odoo."""
    value = detail.get('create_time')
    # Upper bound is 9999-12-31 23:59:59 UTC, the last second Python can represent.
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= 253402300799:
        return value
    return 0


def decide_creation(detail, cutoff_ts):
    """Classify creation time, independently of order updates and release dates."""
    created = creation_epoch(detail)
    if not created:
        return Decision(False, 'unknown_create_time', 'pending_review')
    if created < cutoff_ts:
        return Decision(False, 'before_cutover', 'cutover_legacy')
    return KEEP


def decide(detail, cutoff_ts):
    """Keep or skip an order that is not in Odoo and has no row locked by accounting.

    detail is a get_order_detail entry, cutoff_ts the cut-off in epoch seconds (UTC).
    """
    create_ts = as_epoch(detail.get('create_time'))
    if create_ts and create_ts >= cutoff_ts:
        return KEEP  # rule 1b: created after cut-off, cannot have shipped before it
    packages = detail.get('package_list') or []
    if len(packages) > 1:
        if all(p.get('logistics_status') in _NOT_SHIPPED_PACKAGE_STATUSES for p in packages):
            return KEEP
        return Decision(False, 'multi_package', 'pending_review')
    pickup_ts = as_epoch(detail.get('pickup_done_time'))
    if pickup_ts and pickup_ts < cutoff_ts:
        return Decision(False, 'shipped_before_cutoff', 'auto_legacy')  # rule 2
    if not pickup_ts and detail.get('order_status') in const.SHIPPED_ORDER_STATUSES:
        return Decision(False, 'unknown_ship_time', 'pending_review')  # rule 3
    return KEEP  # rule 4


def unknown_logistics_statuses(detail):
    """Package logistics statuses never observed so far (reported by the dry run)."""
    return {p.get('logistics_status') for p in detail.get('package_list') or []} - _KNOWN_PACKAGE_STATUSES
