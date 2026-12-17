# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee return queries."""

from odoo.exceptions import UserError
from odoo.tools import LazyTranslate

from .. import const
from ..exceptions import ShopeeResponseFormatError

_lt = LazyTranslate(__name__, default_lang='en_US')


def validate_return_detail(detail, return_sn):
    """Check that a return detail identifies the requested return and its origin."""
    if not isinstance(detail, dict):
        raise ShopeeResponseFormatError('get_return_detail', 'response')
    if not str(return_sn).strip() or detail.get('return_sn') != str(return_sn):
        raise ShopeeResponseFormatError('get_return_detail', 'return_sn')
    order_sn = detail.get('order_sn')
    if not isinstance(order_sn, str) or not order_sn.strip():
        raise ShopeeResponseFormatError('get_return_detail', 'order_sn')


class ReturnsMixin:
    """Shopee return queries."""

    def get_return_list(
        self, page_no=0, page_size=const.RETURN_LIST_PAGE_SIZE,
        update_time_from=None, update_time_to=None, status=None
    ):
        """Fetch a page of returns using the requested filters."""
        params = {'page_no': page_no, 'page_size': page_size}
        if update_time_from is not None:
            params['update_time_from'] = update_time_from
        if update_time_to is not None:
            params['update_time_to'] = update_time_to
        if status is not None:
            params['status'] = status
        res = self._shopee_request('get_return_list', method='GET', params=params)
        return res.get('return') or [], bool(res.get('more'))

    def get_return_detail(self, return_sn):
        """Fetch a return by its Shopee return identifier."""
        if not return_sn:
            raise UserError(self._translate(_lt(
                'Shopee return_sn is required.'
            )))
        detail = self._shopee_request('get_return_detail', method='GET', params={'return_sn': str(return_sn)})
        validate_return_detail(detail, return_sn)
        return detail
