# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee return queries."""

from odoo.exceptions import UserError
from odoo.tools import LazyTranslate

from .. import const

_lt = LazyTranslate(__name__, default_lang='en_US')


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
        return self._shopee_request('get_return_detail', method='GET', params={'return_sn': str(return_sn)})
