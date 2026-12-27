# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee escrow and wallet queries."""

from .. import const
from ..exceptions import ShopeeAPIError, ShopeeHTTPError, ShopeeResponseFormatError, reraise_if_transient
from . import _logger


ESCROW_NOT_READY_CODES = frozenset({'error_not_found'})


class FinanceMixin:
    """Shopee escrow and wallet queries."""

    def _fetch_order_escrow(self, order_sn):
        try:
            return self.get_escrow_detail_full(order_sn)
        except (ShopeeAPIError, ShopeeResponseFormatError, ShopeeHTTPError) as ex:
            reraise_if_transient(self._bound_env(), ex)
            code = getattr(ex, 'base_code', None) or getattr(ex, 'code', None)
            if code in ESCROW_NOT_READY_CODES:
                _logger.info('Shopee escrow for order %s not available: %s', order_sn, ex)
                return {}
            _logger.warning('Shopee escrow for order %s failed (%s): %s', order_sn, code, ex)
            store = getattr(self, 'store', None)
            if store and hasattr(store, '_omni_alert'):
                store._omni_alert(  # pylint: disable=protected-access
                    summary=f'Shopee escrow fetch failed: {store.name}',
                    note=f'get_escrow_detail failed for order {order_sn} ({code or type(ex).__name__}): {ex}',
                    key=f'shopee-escrow-error-{store.id}',
                )
            raise

    def _attach_order_escrow(self, detail, order_sn):
        escrow = self._fetch_order_escrow(order_sn)
        detail['order_income'] = escrow.get('order_income') or {}
        detail['buyer_payment_info'] = escrow.get('buyer_payment_info') or {}

    def get_escrow_list(self, release_time_from, release_time_to, page_no=1, page_size=const.ESCROW_LIST_PAGE_SIZE):
        """Fetch a page of released escrow entries."""
        operation = 'get_escrow_list'
        res = self._shopee_request(operation, method='GET', params={
            'release_time_from': int(release_time_from),
            'release_time_to': int(release_time_to),
            'page_no': page_no,
            'page_size': page_size,
        }, strict_envelope=True)
        if not isinstance(res, dict):
            raise ShopeeResponseFormatError(operation, 'response')
        if not isinstance(res.get('more'), bool):
            raise ShopeeResponseFormatError(operation, 'more')
        escrow_list = res.get('escrow_list')
        if not isinstance(escrow_list, list) or any(not isinstance(item, dict) for item in escrow_list):
            raise ShopeeResponseFormatError(operation, 'escrow_list')
        if any(not isinstance(item.get('order_sn'), str) or not item['order_sn'].strip() for item in escrow_list):
            raise ShopeeResponseFormatError(operation, 'order_sn')
        return escrow_list, res['more']

    def get_escrow_detail_full(self, order_sn):
        """Fetch the full escrow detail for a Shopee order."""
        operation = 'get_escrow_detail'
        detail = self._shopee_request(operation, method='GET', params={'order_sn': str(order_sn)}, strict_envelope=True)
        if not isinstance(detail, dict) or detail.get('order_sn') != str(order_sn):
            raise ShopeeResponseFormatError(operation, 'order_sn')
        return detail

    def get_wallet_transaction_list(
        self, create_time_from, create_time_to, page_no=1, page_size=const.WALLET_LIST_PAGE_SIZE
    ):
        # Empty page: no official Shopee documentation. Confirm the strict
        # default with a staging call before enabling the production cron.
        """Fetch a page of wallet transactions in the given time range."""
        res = self._shopee_request('get_wallet_transaction_list', method='GET', params={
            'create_time_from': int(create_time_from),
            'create_time_to': int(create_time_to),
            'page_no': page_no,
            'page_size': page_size,
        }, strict_envelope=True)
        if not isinstance(res, dict):
            raise ShopeeResponseFormatError('get_wallet_transaction_list', 'response')
        if not isinstance(res.get('more'), bool):
            raise ShopeeResponseFormatError('get_wallet_transaction_list', 'more')
        transaction_list = res.get('transaction_list')
        # Only a final page may be empty. Otherwise a later page could hide a gap.
        if not isinstance(transaction_list, list) or (not transaction_list and res['more']):
            raise ShopeeResponseFormatError('get_wallet_transaction_list', 'transaction_list')
        if any(not isinstance(item, dict) for item in transaction_list):
            raise ShopeeResponseFormatError('get_wallet_transaction_list', 'transaction_list')
        return [dict(item) for item in transaction_list], res['more']
