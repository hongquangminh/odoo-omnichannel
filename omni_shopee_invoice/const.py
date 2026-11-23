# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shared keys and labels for Shopee fee invoices."""

from odoo.tools.translate import LazyTranslate

_lt = LazyTranslate(__name__)

INVOICE_FEE_TYPES = [
    ('commission', _lt('Fixed Commission Fee')),
    ('service', _lt('Service Fee')),
    ('transaction', _lt('Transaction Fee')),
    ('ams', _lt('Affiliate Marketing Fee (AMS)')),
]
FEE_TYPE_KEYS = tuple(key for key, _label in INVOICE_FEE_TYPES)

INVOICE_STATES = [
    ('draft', _lt('Draft')),
    ('billed', _lt('Billed')),
    ('settling', _lt('Settling')),
    ('settled', _lt('Settled')),
]
RESOLUTIONS = [
    ('none', _lt('No Difference')),
    ('rounding', _lt('Rounding')),
    ('carry_over', _lt('Leave Open on the Provisional Payable Account')),
    ('write_off', _lt('Post to the Adjustment Account')),
]
ITEM_STATUSES = [
    ('match', _lt('Matched')),
    ('amount_mismatch', _lt('Amount Mismatch')),
    ('missing_in_odoo', _lt('Missing in Odoo')),
    ('refund_only', _lt('Refund Only')),
]

CONFIRMED_PBAN = ('2.1.0',)
SHOPEE_INVOICE_KEY = 'shopee_invoice_unfreeze'
# The grant is a server-side sentinel, never a literal like ``True``: a client can forge any JSON value into the
# RPC context, but it cannot reproduce this ``object()``. Every site that sets or checks the key must use this
# exact object (``is _INVOICE_GRANT``), so nothing serializes it.
_INVOICE_GRANT = object()

# First argument to pg_try_advisory_xact_lock(class, store_id).
ADVISORY_CLASS = 90417

MAX_ITEMISED_BYTES = 20 * 1024 * 1024

PROTECTED_FIELDS = frozenset({
    'state', 'bill_id', 'form_code', 'series', 'number', 'invoice_date', 'seller_vat', 'seller_name',
    'buyer_vat', 'buyer_name', 'shop_username', 'amount_untaxed', 'amount_tax', 'amount_total', 'pbn',
    'expected_total', 'variance_total', 'settle_job_uuid', 'settle_error', 'xml_attachment_id',
    'pdf_attachment_id', 'signing_time', 'signer_subject', 'confirmed_resolution', 'confirmed_variance',
    'confirmed_lines_digest', 'confirmed_type_variances', 'confirmed_reason', 'confirmed_ack', 'bill_problems',
    'itemised_attachment_id', 'itemised_sha256', 'items_digest', 'item_ids', 'refund_total',
    'diagnostics_data', 'diagnostics_key',
})
DRAFT_ONLY_FIELDS = frozenset({'period_from', 'period_to', 'store_id'})
