# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Escrow fee types, states and freeze fields from XEDAP P/ at 7c945c2."""
# Fee types of shopee.escrow.line (spec §4.2)
FEE_TYPES = [
    ('commission', 'Fixed Fee / Commission'),
    ('service', 'Service Fee'),
    ('transaction', 'Transaction Fee'),
    ('ams', 'Affiliate Marketing Fee (AMS)'),
    ('shipping', 'Seller Shipping Fee'),
    ('return_shipping', 'Return Shipping Fee'),
    ('other', 'Other Fees'),
    ('adjustment', 'Shopee Adjustment'),
]
SIMPLE_FEE_FIELDS = (
    ('commission', 'commission_fee'),
    ('service', 'service_fee'),
    ('transaction', 'seller_transaction_fee'),
    ('ams', 'order_ams_commission_fee'),
)
RETURN_SHIPPING_FIELDS = ('reverse_shipping_fee', 'final_return_to_seller_shipping_fee', 'return_handling_fee')
ESCROW_OTHER_FEE_FIELDS = (
    'campaign_fee', 'seller_order_processing_fee', 'ads_escrow_top_up_fee_or_technical_support_fee',
    'fbs_fee', 'withholding_tax', 'withholding_vat_tax', 'withholding_pit_tax', 'withholding_cit_tax',
)
AMOUNT_FIELDS = (
    'escrow_amount', 'escrow_amount_after_adjustment', 'cost_of_goods_sold', 'original_cost_of_goods_sold',
    'voucher_from_seller', 'voucher_from_shopee', 'coins', 'buyer_paid_shipping_fee', 'seller_return_refund',
)

# COD collection tracking on sale.order (COD-01). Event-driven: see SaleOrder._omni_refresh_cod_status.
COD_STATUSES = [
    ('waiting_release', 'Waiting for Release'),
    ('released', 'Released to Wallet'),
    ('failed_loss', 'Failed Delivery / Loss'),
    ('cancelled', 'Cancelled'),
]

# Server-side guard of omni_cod_status: only the internal paths write it. The grant is this exact object in the
# context (``is _COD_STATUS_GRANT``) of a superuser environment: an RPC context is JSON, which cannot carry it.
COD_STATUS_KEY = 'omni_cod_status_write'
_COD_STATUS_GRANT = object()
COD_DERIVED_FIELDS = ('omni_cod_status', 'omni_payment_type')

ESCROW_STATES = [
    ('pending', 'Not Released'),
    ('ready', 'Ready'),
    ('posted', 'Settled'),
    ('to_review', 'Needs Review'),
    ('skipped', 'Skipped'),
]
SKIP_REASONS = [
    ('no_order', 'Order Not in Odoo'),
    ('cancelled_empty', 'Cancelled Order, Zero Escrow'),
    ('manual', 'Handled Manually'),
]
SETTLEMENT_TYPES = [('payment', 'Payment'), ('reconcile', 'Reconciliation Only')]

# Freeze (spec §4.1)
UNFREEZE_KEY = 'shopee_escrow_unfreeze'
# The grant is a server-side sentinel, never a literal like ``True``: a client can forge any JSON value into the
# RPC context, but it cannot reproduce this ``object()``. Every site that sets or checks the key must use this
# exact object (``is _UNFREEZE_GRANT``), so nothing serializes it.
_UNFREEZE_GRANT = object()
# Same rule for the refund evidence the Shopee sync refreshes on a posted escrow (``_refresh_refund_evidence``).
REFUND_EVIDENCE_KEY = 'shopee_refund_evidence_update'
_REFUND_EVIDENCE_GRANT = object()
FROZEN_FIELDS = frozenset(
    {'state', 'raw_data', 'release_time', 'line_ids', 'difference', 'receivable_at_check', 'settlement_type',
     'settlement_id', 'payment_id', 'reconciled_line_ids', 'currency_id', 'order_id', 'order_sn',
     'store_id', 'return_order_sn_list', 'post_release_adjustment'} | set(AMOUNT_FIELDS)
)

# Data only the sync, the settlement and the action buttons write, before the freeze too. ``review_reason`` and
# ``post_release_return`` stay editable: they decide no amount. The COD fields and ``refund_evidence`` have their own
# guards. Not a superuser grant: these flows keep the rights and record rules of the user who runs them.
ESCROW_DATA_FIELDS = FROZEN_FIELDS | {
    'skip_reason', 'ready_since', 'no_order_checked_at', 'last_escrow_sync_at', 'fee_total', 'company_id'}
ESCROW_DATA_KEY = 'shopee_escrow_data_write'
_ESCROW_DATA_GRANT = object()

# Discovery (spec §4.4)
ESCROW_RECOVERY_MAX_DAYS = 31
DISCOVERY_OVERLAP_SECONDS = 24 * 3600
DISCOVERY_MIN_SLICE_SECONDS = 3600  # below this a slice that still hits the page limit fails discovery
# Discovery re-queues an unposted escrow only once its last sync write (write_date) is older than this (#229)
ESCROW_RESYNC_COOLDOWN_HOURS = 6
RETURN_CREDIT_NOTE_BACKLOG_DAYS = 90
RRAOC_ESCROW_WAIT_ALERT_KEY = 'shopee_rraoc_escrow_wait_timeout'
RRAOC_ESCROW_WAIT_ALERT_BATCH = 50  # new to-dos per shop and run; the next run takes the rest
# Return shipping that brings no goods back (get_return_detail.reverse_logistics_status): the credit note is
# a price allowance ("giảm giá hàng bán, khách giữ hàng"), not a sales return (chief accountant, 2026-10-09)
SHOPEE_NO_GOODS_LOGISTICS = ('LOGISTICS_REQUEST_CANCELED', 'LOGISTICS_NOT_STARTED')
