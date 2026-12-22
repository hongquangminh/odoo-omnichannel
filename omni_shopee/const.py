# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee API and synchronization constants."""

from odoo.tools import LazyTranslate

_lt = LazyTranslate(__name__)

# Shopee API Base URLs per region
API_PATHS = {
    'production_singapore': 'https://partner.shopeemobile.com',
    'production_china': 'https://openplatform.shopee.cn',
    'production_brazil': 'https://openplatform.shopee.com.br',
    'test': 'https://openplatform.sandbox.test-stable.shopee.sg',
    'test_china': 'https://openplatform.sandbox.test-stable.shopee.cn',
}

# Seller Portal URLs per market
SELLER_PORTAL_URLS = {
    'VN': 'https://banhang.shopee.vn',
    'SG': 'https://seller.shopee.sg',
    'MY': 'https://seller.shopee.com.my',
    'TH': 'https://seller.shopee.co.th',
    'PH': 'https://seller.shopee.ph',
    'ID': 'https://seller.shopee.co.id',
    'TW': 'https://seller.shopee.tw',
    'BR': 'https://seller.shopee.com.br',
    'CN': 'https://seller.shopee.cn',
}

# Mapping of Shopee API operations
API_OPERATIONS_MAPPING = {
    'auth_partner': {'url_path': '/api/v2/shop/auth_partner', 'api_type': 'public'},
    'refresh_token': {'url_path': '/api/v2/auth/access_token/get', 'api_type': 'public'},
    'get_token': {'url_path': '/api/v2/auth/token/get', 'api_type': 'public'},
    'get_shop_info': {'url_path': '/api/v2/shop/get_shop_info', 'api_type': 'shop'},
    'get_order_list': {'url_path': '/api/v2/order/get_order_list', 'api_type': 'order'},
    'get_order_detail': {'url_path': '/api/v2/order/get_order_detail', 'api_type': 'order'},
    'get_escrow_detail': {'url_path': '/api/v2/payment/get_escrow_detail', 'api_type': 'order'},
    'get_escrow_list': {'url_path': '/api/v2/payment/get_escrow_list', 'api_type': 'order'},
    'get_wallet_transaction_list': {
        'url_path': '/api/v2/payment/get_wallet_transaction_list',
        'api_type': 'order',
    },
    'get_shipping_parameter': {
        'url_path': '/api/v2/logistics/get_shipping_parameter',
        'api_type': 'logistics',
    },
    'ship_order': {'url_path': '/api/v2/logistics/ship_order', 'api_type': 'logistics'},
    'get_tracking_number': {
        'url_path': '/api/v2/logistics/get_tracking_number',
        'api_type': 'logistics',
    },
    'create_shipping_document': {
        'url_path': '/api/v2/logistics/create_shipping_document',
        'api_type': 'logistics',
    },
    'get_shipping_document_result': {
        'url_path': '/api/v2/logistics/get_shipping_document_result',
        'api_type': 'logistics',
    },
    'download_shipping_document': {
        'url_path': '/api/v2/logistics/download_shipping_document',
        'api_type': 'logistics',
    },
    'get_warehouse_detail': {
        'url_path': '/api/v2/shop/get_warehouse_detail',
        'api_type': 'shop',
    },
    'update_stock': {'url_path': '/api/v2/product/update_stock', 'api_type': 'product'},
    'get_category': {
        'url_path': '/api/v2/product/get_category',
        'api_type': 'product',
    },
    'get_item_list': {
        'url_path': '/api/v2/product/get_item_list',
        'api_type': 'product',
    },
    'get_item_base_info': {
        'url_path': '/api/v2/product/get_item_base_info',
        'api_type': 'product',
    },
    'get_model_list': {
        'url_path': '/api/v2/product/get_model_list',
        'api_type': 'product',
    },
    'get_return_list': {'url_path': '/api/v2/returns/get_return_list', 'api_type': 'shop'},
    'get_return_detail': {'url_path': '/api/v2/returns/get_return_detail', 'api_type': 'shop'},
}

DEFAULT_EXPIRATION_THRESHOLD_MINUTES = 5

TOKEN_LOCK_NAMESPACE = 7461          # pg_advisory_xact_lock(namespace, store_id)
PRODUCT_CREATE_LOCK_NAMESPACE = 7462  # pg_try_advisory_xact_lock(namespace, hashtext('store_id:item_id'))
TRACKING_LOCK_NAMESPACE = 7463
PRODUCT_CREATE_RETRY_SECONDS = 15     # an order job retries this soon when another job is creating its item
TOKEN_SETTING_KEYS = ('key', 'refresh_token', 'access_token_expiration_date')
AUTH_ERROR_CODES = frozenset({
    'error_auth',
    'invalid_access_token',
    'invalid_acceess_token',  # Shopee's own misspelling, returned on HTTP 403
    'error_invalid_access_token',
})

# Shopee business error codes that mean "try again later"
TRANSIENT_ERROR_CODES = frozenset({
    'error_server',
    'error_rate_limit',
    'error_network',
    'error_busi_system_busy',
    'error_busy',
})

# Product synchronization constants
ITEM_CHUNK_SIZE = 50
ITEM_LIST_PAGE_SIZE = 100

# Inventory synchronization constants
DEFAULT_LOCATION_ID = 'default'
STOCK_CHUNK_SIZE = 50

# Order synchronization constants
ORDER_LIST_PAGE_SIZE = 100
ORDER_DETAIL_BATCH_SIZE = 50
ORDER_LIST_MAX_DAYS_RANGE = 15
ORDER_LIST_RUN_END_MARGIN = 300

ORDER_OPTIONAL_FIELDS = (
    'buyer_user_id,buyer_username,estimated_shipping_fee,'
    'actual_shipping_fee,actual_shipping_fee_confirmed,'
    'fulfillment_flag,recipient_address,item_list,package_list,'
    'shipping_carrier,total_amount,pay_time,dropshipper,dropshipper_phone,'
    'payment_method,pickup_done_time'
)

ORDER_STATUSES_TO_SYNC = [
    'READY_TO_SHIP',
    'PROCESSED',
    'SHIPPED',
    'TO_CONFIRM_RECEIVE',
    'COMPLETED',
    'TO_RETURN',
    'IN_CANCEL',
    'CANCELLED',
]

ORDER_LIST_FILTER_STATUSES = [
    'READY_TO_SHIP',
    'PROCESSED',
    'SHIPPED',
    'COMPLETED',
    'IN_CANCEL',
    'CANCELLED',
]

# Ship cut-off at go-live
SHIPPED_ORDER_STATUSES = ('SHIPPED', 'TO_CONFIRM_RECEIVE', 'COMPLETED', 'TO_RETURN')
PACKAGE_NOT_PICKED_STATUSES = ('LOGISTICS_NOT_START', 'LOGISTICS_READY', 'LOGISTICS_REQUEST_CREATED')
PACKAGE_CANCELLED_STATUSES = ('LOGISTICS_INVALID', 'LOGISTICS_REQUEST_CANCELED')
PACKAGE_PICKED_STATUSES = ('LOGISTICS_PICKUP_DONE', 'LOGISTICS_DELIVERY_DONE', 'LOGISTICS_DELIVERY_FAILED')

SHOPEE_ORDER_STATUSES = [
    {'id': 'READY_TO_SHIP', 'name': 'Ready to Ship', 'external_reference': False},
    {'id': 'PROCESSED', 'name': 'Processed', 'external_reference': False},
    {'id': 'SHIPPED', 'name': 'Shipped', 'external_reference': False},
    {'id': 'TO_CONFIRM_RECEIVE', 'name': 'To Confirm Receive', 'external_reference': False},
    {'id': 'COMPLETED', 'name': 'Completed', 'external_reference': False},
    {'id': 'TO_RETURN', 'name': 'To Return', 'external_reference': False},
    {'id': 'IN_CANCEL', 'name': 'In Cancel', 'external_reference': False},
    {'id': 'CANCELLED', 'name': 'Cancelled', 'external_reference': False},
    {'id': 'UNPAID', 'name': 'Unpaid', 'external_reference': False},
]

FULFILLMENT_TYPE_MAPPING = {
    'fulfilled_by_local_seller': 'fbm',
    'fulfilled_by_shopee': 'fbs',
    'fulfilled_by_cb_seller': 'hybrid',
}

# Return synchronization constants
RETURN_LIST_PAGE_SIZE = 100
RETURN_LIST_MAX_PAGES = 50

# Escrow synchronization constants
ESCROW_LIST_PAGE_SIZE = 100
ESCROW_LIST_MAX_WINDOW_DAYS = 14
ESCROW_LIST_MAX_PAGES = 100

# Reserved for Slice 3 wallet reconciliation; keep the complete WALLET_* group.
WALLET_LIST_PAGE_SIZE = 100
WALLET_LIST_MAX_WINDOW_DAYS = 14
WALLET_LIST_MAX_PAGES = 100
WALLET_LIST_MIN_SLICE_SECONDS = 3600
WALLET_SYNC_STALLED_SUMMARY = _lt('Shopee wallet sync stopped')

SHOPEE_RETURN_CREATABLE_STATUSES = {'ACCEPTED', 'PROCESSING', 'REFUND_PAID', 'CLOSED'}

# Import reliability
HOLD_ACTIVITY_TYPE = 'omni_shopee.activity_type_import_held'
HOLD_TECH_ACTIVITY_TYPE = 'omni_shopee.activity_type_import_technical'
HOLD_ACTIVITY_SUMMARY = _lt('Shopee: order import checkpoint held (dense window)')
HOLD_TECH_ACTIVITY_SUMMARY = _lt('Shopee: dense window needs technical attention')
SHOP_AUTH_WARN_DAYS = 30
SHOP_AUTH_ACTIVITY_SUMMARY = _lt('Shopee: shop authorization expiring')

# Recovery of a dense window
RECOVERY_LIST_CALLS_PER_JOB = 20
RECOVERY_HISTORY_LIST_CALLS_PER_JOB = 4
RECOVERY_DETAILS_PER_JOB = 40
RECOVERY_IMPORTS_PER_JOB = 40
RECOVERY_CURSOR_MAX_PAGES = 50
RECOVERY_API_CALLS_PER_JOB = 60
RECOVERY_JOB_PAUSE_SECONDS = 10
