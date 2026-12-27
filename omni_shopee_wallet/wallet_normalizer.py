# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Pure helpers for strict Shopee wallet transaction normalization."""

from datetime import datetime, timezone
import math
import re

from .const import CHAIN_EPSILON, ORDER_SN_RE, T_WD_CREATED

_MISSING = object()
_ID_PATTERN = re.compile(r'[1-9][0-9]{0,19}', re.ASCII)


class WalletFormatError(ValueError):
    """A malformed wallet field, without retaining its untrusted value."""

    def __init__(self, field, kind):
        self.field = field
        self.kind = kind
        super().__init__(f'Invalid wallet field {field}: {kind}')


def _number(raw, field, default=_MISSING):
    value = raw.get(field, _MISSING)
    if value is _MISSING:
        if default is not _MISSING:
            return default
        raise WalletFormatError(field, 'missing')
    if default is not _MISSING and value in (None, ''):
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WalletFormatError(field, 'not_number')
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError) as error:
        raise WalletFormatError(field, 'not_number') from error
    if not math.isfinite(number):
        raise WalletFormatError(field, 'not_number')
    return number


def _id(value, field, optional=False):
    if optional:
        if value is _MISSING or value is None or value == '':
            return ''
        if not isinstance(value, bool) and isinstance(value, int) and value == 0:
            return ''
        if isinstance(value, str) and value == '0':
            return ''
    if isinstance(value, bool):
        raise WalletFormatError(field, 'not_id')
    if isinstance(value, int):
        if 1 <= value < 10**20:
            return str(value)
        raise WalletFormatError(field, 'not_id')
    if isinstance(value, str) and _ID_PATTERN.fullmatch(value):
        return str(int(value))
    raise WalletFormatError(field, 'not_id')


def _create_time(raw):
    value = raw.get('create_time', _MISSING)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise WalletFormatError('create_time', 'not_time')
    try:
        datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError) as error:
        raise WalletFormatError('create_time', 'not_time') from error
    return value


def _text(raw, field):
    return str(raw.get(field) or '').strip()


def normalize_wallet_tx(raw):
    """Validate one untrusted wallet row and return canonical ledger values."""
    if not isinstance(raw, dict):
        raise WalletFormatError('raw', 'missing')
    transaction_id = _id(raw.get('transaction_id', _MISSING), 'transaction_id')
    withdrawal_id = _id(raw.get('withdrawal_id', _MISSING), 'withdrawal_id', optional=True)
    _id(raw.get('root_withdrawal_id', _MISSING), 'root_withdrawal_id', optional=True)
    return {
        'transaction_id': transaction_id,
        'create_time': _create_time(raw),
        'transaction_type': _text(raw, 'transaction_type'),
        'status': _text(raw, 'status'),
        'amount': _number(raw, 'amount'),
        'current_balance': _number(raw, 'current_balance'),
        'order_sn': _text(raw, 'order_sn'),
        'withdrawal_id': withdrawal_id,
        'reason': _text(raw, 'reason'),
        'description': _text(raw, 'description'),
        'transaction_fee': _number(raw, 'transaction_fee', default=0.0),
        'raw_data': {key: value for key, value in raw.items() if key != 'buyer_name'},
    }


def sequence_key(transaction_id):
    """Return the sortable form of a canonical numeric transaction ID."""
    return str(transaction_id).zfill(20)


def sort_key(item):
    """Return wallet chronological order, including same-second ID order."""
    return item['create_time'], sequence_key(item['transaction_id'])


def dedupe_sorted(items):
    """Return one row per ID, rejecting conflicting ledger values before storing the slice."""
    by_id = {}
    for item in items:
        tx_id = item['transaction_id']
        previous = by_id.get(tx_id)
        if previous is not None:
            for field in ('amount', 'current_balance', 'transaction_fee', 'transaction_type',
                          'order_sn', 'create_time', 'status', 'withdrawal_id'):
                if previous[field] != item[field]:
                    raise WalletFormatError(field, 'duplicate_conflict')
            if not item['order_sn']:
                previous_order_sn = extract_order_sn(previous['reason'], previous['description'])
                if previous_order_sn != extract_order_sn(item['reason'], item['description']):
                    raise WalletFormatError('order_sn', 'duplicate_conflict')
        by_id[tx_id] = item
    return sorted(by_id.values(), key=sort_key)


def stored_mismatch_fields(saved, item, *, exact_money=False):
    """Name the changed monetary and identity fields present in the stored snapshot."""
    epsilon = 0 if exact_money else CHAIN_EPSILON
    changed = [
        field for field in ('amount', 'current_balance', 'transaction_fee')
        if field in saved and abs(saved[field] - item[field]) > epsilon
    ]
    changed.extend(
        field for field in ('transaction_type', 'order_sn', 'create_time', 'status', 'withdrawal_id')
        if field in saved and saved[field] != item[field]
    )
    if 'extracted_order_sn' in saved and not item['order_sn']:
        if saved['extracted_order_sn'] != extract_order_sn(item.get('reason'), item.get('description')):
            changed.append('extracted_order_sn')
    return changed


def stored_mismatch(saved, item):
    """Gap approvals only snapshot amount and balance."""
    return bool(stored_mismatch_fields(saved, item))


def is_withdrawal_completion(saved, item):
    """Allow exactly one Shopee status transition on an otherwise identical withdrawal."""
    return (
        saved['transaction_type'] == item['transaction_type'] == T_WD_CREATED
        and saved['status'] == 'PENDING' and item['status'] == 'COMPLETED'
        and stored_mismatch_fields(saved, item, exact_money=True) == ['status']
    )


def walk_chain(previous_balance, items, accepted_refs=None, stored=None):
    """Split sorted items at the first unaccepted balance break or stored-value mismatch.

    ``stored`` maps a transaction id to its stored amount, balance and fee. A stored transaction whose
    re-read values changed (``stored_mismatch``) breaks the chain before any gap check: the immutable ledger is
    never silently extended past data Shopee has changed. An approval is consulted only where the chain is still
    broken: once the balances add up again the approval is not needed. Approvals are keyed by transaction id and
    carry a snapshot (``amount``, ``current_balance``, ``gap``) of what was approved; an approval without one
    (``gap`` is None: it predates the snapshot) holds for any remaining gap at that transaction, since the stored
    check above already covers a transaction that was stored.
    """
    good, accepted = [], {}
    previous = previous_balance
    stored = stored or {}
    accepted_refs = accepted_refs or {}
    for item in items:
        tx_ref = item['transaction_id']
        saved = stored.get(tx_ref)
        if saved is not None and stored_mismatch(saved, item):
            return good, item, accepted
        gap = item['current_balance'] - previous - item['amount'] if previous is not None else 0.0
        if abs(gap) > CHAIN_EPSILON:
            approval = accepted_refs.get(tx_ref)
            if approval is None or (approval['gap'] is not None and (
                    stored_mismatch(approval, item) or abs(approval['gap'] - gap) > CHAIN_EPSILON)):
                return good, item, accepted
            accepted[tx_ref] = round(gap, 2)
        good.append(item)
        previous = item['current_balance']
    return good, None, accepted


def extract_order_sn(*texts):
    """Return the only distinct order SN found in free text, if any."""
    found = set()
    for text in texts:
        found.update(ORDER_SN_RE.findall(text or ''))
    return found.pop() if len(found) == 1 else ''
