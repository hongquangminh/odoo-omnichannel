# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shared keys and labels for Shopee wallet reconciliation."""

import re

from odoo.tools.translate import LazyTranslate

_lt = LazyTranslate(__name__)

WALLET_STATES = [
    ('new', _lt('New')),
    ('matched', _lt('Matched')),
    ('booked', _lt('Booked')),
    ('to_review', _lt('To Review')),
    ('skipped', _lt('Skipped')),
]
SKIP_REASONS = [
    ('manual', _lt('Handled Manually')),
    ('no_action', _lt('No Accounting Action')),
    ('pre_start', _lt('Before Opening Date')),
]
REVIEW_KINDS = [
    ('no_escrow', _lt('Escrow Not Available')),
    ('escrow_review', _lt('Escrow Requires Review')),
    ('amount_mismatch', _lt('Amount Mismatch')),
    ('credit_note', _lt('Credit Note')),
    ('config', _lt('Missing Configuration')),
    ('unknown_type', _lt('Unsupported Transaction Type')),
    ('other', _lt('Other')),
]
SUSPENSE_REVIEW_KINDS = ('no_escrow', 'escrow_review', 'unknown_type')
BOOKING_KINDS = [
    ('credit_note', _lt('Close Credit Note')),
    ('credit_note_diff', _lt('Close Credit Note with Difference')),
    ('entry', _lt('Wallet Entry')),
    ('withdrawal', _lt('Withdrawal')),
    ('suspense', _lt('Suspense Account')),
]
CREDIT_NOTE_KINDS = ('credit_note', 'credit_note_diff')
BALANCE_STATUSES = [
    ('ok', _lt('Matched')),
    ('pending', _lt('Pending')),
    ('mismatch', _lt('Mismatch')),
]

T_ESCROW_ADD = 'ESCROW_VERIFIED_ADD'
T_ESCROW_MINUS = 'ESCROW_VERIFIED_MINUS'
T_RR = 'ADJUSTMENT_FOR_RR_AFTER_ESCROW_VERIFIED'
T_FSF = 'FSF_COST_PASSING_DEDUCT'
T_ADJ_CENTER = 'ADJUSTMENT_CENTER_ADD'
T_RETURN_COMP = 'RETURN_COMPENSATION_SERVICE_ADD'
T_WD_CREATED = 'WITHDRAWAL_CREATED'
T_WD_COMPLETED = 'WITHDRAWAL_COMPLETED'
ESCROW_TYPES = (T_ESCROW_ADD, T_ESCROW_MINUS)
ENTRY_TYPES = (T_FSF, T_ADJ_CENTER, T_RETURN_COMP)
ENTRY_TYPE_SELECTION = [
    (T_FSF, _lt('Failed Delivery Shipping Fee (FSF)')),
    (T_ADJ_CENTER, _lt('Shopee Positive Adjustment')),
    (T_RETURN_COMP, _lt('Return Compensation')),
]
WALLET_PAYMENT_STATES = ('paid', 'reconciled')

FROZEN_FIELDS = frozenset({
    'store_id', 'transaction_id', 'sequence_key', 'create_time', 'local_date', 'transaction_type', 'status',
    'currency_id', 'amount', 'current_balance', 'order_sn', 'withdrawal_id', 'reason', 'description',
    'transaction_fee', 'raw_data', 'pre_start', 'chain_ok', 'chain_break_note', 'state', 'skip_reason',
    'escrow_id', 'payment_id', 'booking_id', 'suspense', 'reconciled_move_ids', 'ref_order_sn', 'order_id',
    'related_tx_id',
})
DIRTY_TRIGGER_FIELDS = frozenset({'state', 'payment_id', 'booking_id', 'manual_move_id', 'escrow_id'})

OVERLAP_SECONDS = 24 * 3600
PRE_START_SECONDS = 3 * 24 * 3600
BREAK_ALERT_COUNT = 3
CHAIN_EPSILON = 0.005
ORDER_SN_RE = re.compile(r'\b\d{6}[0-9A-Z]{8}\b')
WALLET_CURRENCY = 'base.VND'

ALERT_BREAK = 'shopee_wallet_break'
ALERT_STALLED = 'shopee_wallet_stalled'
ALERT_FORMAT = 'shopee_wallet_format'
ALERT_WITHDRAWAL_LATE = 'shopee_wallet_withdrawal_late'
