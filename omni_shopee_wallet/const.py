# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shared keys and labels for Shopee wallet reconciliation."""

import re

WALLET_STATES = [
    ('new', 'New'),
    ('matched', 'Matched'),
    ('booked', 'Booked'),
    ('to_review', 'To Review'),
    ('skipped', 'Skipped'),
]
SKIP_REASONS = [
    ('manual', 'Handled Manually'),
    ('no_action', 'No Accounting Action'),
    ('pre_start', 'Before Opening Date'),
]
REVIEW_KINDS = [
    ('no_escrow', 'Escrow Not Available'),
    ('escrow_review', 'Escrow Requires Review'),
    ('amount_mismatch', 'Amount Mismatch'),
    ('credit_note', 'Credit Note'),
    ('config', 'Missing Configuration'),
    ('unknown_type', 'Unsupported Transaction Type'),
    ('scope_unknown', 'Order Not Available for Wallet Cutoff'),
    ('withdrawal_mixed', 'Withdrawal May Include Pre-Cutoff Funds'),
    ('other', 'Other'),
]
SUSPENSE_REVIEW_KINDS = ('no_escrow', 'escrow_review', 'unknown_type')
BOOKING_KINDS = [
    ('credit_note', 'Close Credit Note'),
    ('credit_note_diff', 'Close Credit Note with Difference'),
    ('entry', 'Wallet Entry'),
    ('withdrawal', 'Withdrawal'),
    ('suspense', 'Suspense Account'),
]
CREDIT_NOTE_KINDS = ('credit_note', 'credit_note_diff')
BALANCE_STATUSES = [
    ('ok', 'Matched'),
    ('pending', 'Pending'),
    ('mismatch', 'Mismatch'),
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
    (T_FSF, 'Failed Delivery Shipping Fee (FSF)'),
    (T_ADJ_CENTER, 'Shopee Positive Adjustment'),
    (T_RETURN_COMP, 'Return Compensation'),
]
WALLET_PAYMENT_STATES = ('paid', 'reconciled')
WALLET_MOVE_IDENTITY_FIELDS = ('partner_id', 'company_id', 'currency_id', 'move_type', 'journal_id')
GRANTS_KEY = 'omni_shopee_wallet_grants'

FROZEN_FIELDS = frozenset({
    'store_id', 'transaction_id', 'sequence_key', 'create_time', 'local_date', 'transaction_type', 'status',
    'currency_id', 'amount', 'current_balance', 'order_sn', 'withdrawal_id', 'reason', 'description',
    'transaction_fee', 'raw_data', 'pre_start', 'chain_ok', 'chain_break_note', 'state', 'skip_reason',
    'escrow_id', 'payment_id', 'booking_id', 'suspense', 'reconciled_move_ids', 'ref_order_sn', 'order_id',
    'related_tx_id',
})
DIRTY_TRIGGER_FIELDS = frozenset({'state', 'payment_id', 'booking_id', 'manual_move_id', 'escrow_id'})

MAX_BULK_RETRY = 100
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
ALERT_COD_FAILED_DELIVERY = 'cod_fsf_failed_delivery'
