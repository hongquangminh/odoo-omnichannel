# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee escrow and wallet queries."""

import psycopg2

from odoo.exceptions import UserError, ValidationError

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
            self._alert_escrow_failure(order_sn, code, ex)
            raise

    def _alert_escrow_failure(self, order_sn, code, ex):
        """Alert on a permanent escrow failure so a caller rollback cannot lose it.

        The alert is committed on an independent cursor before the original error is re-raised: the
        import job, and the hold-recovery savepoint, roll their own transaction back. When the store
        row is not visible there (uncommitted records, e.g. TransactionCase fixtures), fall back to
        the caller's cursor. If the independent cursor block fails, log and return without retrying
        on the caller's cursor: the caller transaction is about to roll back anyway, and the caller
        cursor has no lock_timeout. A failing alert never masks the original error.
        """
        store = getattr(self, 'store', None)
        if not (store and hasattr(store, '_omni_alert')):
            return
        summary = f'Shopee escrow fetch failed: {store.name}'
        note = f'get_escrow_detail failed for order {order_sn} ({code or type(ex).__name__}): {ex}'
        key = f'shopee-escrow-error-{store.id}'

        def _write_alert(target):
            target._omni_alert(summary=summary, note=note, key=key)  # pylint: disable=protected-access

        env = self._bound_env() or getattr(store, 'env', None)
        if env is not None and isinstance(store.id, int):
            try:
                with env.registry.cursor() as alert_cr:
                    # Never wait on a row lock the failing transaction itself may hold.
                    alert_cr.execute("SET LOCAL lock_timeout = '2s'")
                    alert_store = env(cr=alert_cr)['omni.store'].browse(store.id).exists()
                    if alert_store:
                        _write_alert(alert_store)
                        alert_cr.commit()
                        return
            except (psycopg2.Error, UserError, ValidationError) as alert_ex:
                _logger.warning(
                    'Shopee escrow alert for order %s could not be committed on an independent cursor (%s)',
                    order_sn, type(alert_ex).__name__)
                return
        try:
            _write_alert(store)
        except (psycopg2.Error, UserError, ValidationError) as alert_ex:
            _logger.warning(
                'Shopee escrow alert for order %s could not be written (%s)', order_sn, type(alert_ex).__name__)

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
