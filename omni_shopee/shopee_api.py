# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring,too-many-locals,too-many-branches,too-many-statements
# pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-public-methods,too-many-lines
# pylint: disable=import-error,no-name-in-module,duplicate-code,translation-required,unused-argument
# pylint: disable=broad-exception-caught,too-many-nested-blocks,inconsistent-return-statements
"""Shopee API client adapter for Odoo Omnichannel."""

import base64
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import logging
import time
import requests

from odoo import fields
from odoo.exceptions import UserError
from odoo.tools import LazyTranslate
from odoo.addons.omni_core.adapter import OmniAdapter

from . import const
from . import order_sweep
from .exceptions import (
    DenseWindowError, ShopeeAPIError, ShopeeAuthError, is_expired_timestamp, is_transient_error,
    raise_transient_error, reraise_if_transient,
)
from .order_parser import ShopeeOrderParser
from .product_code import build_attribute_value_code, build_product_code, normalize_tiers, split_product_code

_logger = logging.getLogger(__name__)
_lt = LazyTranslate(__name__, default_lang='en_US')

_INVENTORY_OUTCOME_RANK = {'delivered': 0, 'refused': 1, 'failed': 2}
_PROMOTION_MARKERS = ('reserved', 'promotion')


def _is_promotion_rejection(text):
    """Shopee refuses a stock update while stock is reserved for a running promotion."""
    lowered = (text or '').lower()
    return any(marker in lowered for marker in _PROMOTION_MARKERS)


class ProductType:
    """Product type constants for external images."""
    PRODUCT_TEMPLATE = 'template'
    PRODUCT_PRODUCT = 'product'


class ExternalImage:
    """Representation of an external product image."""

    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


class ShopeeAPIClient(OmniAdapter):
    """API Client adapter for Shopee marketplace."""

    def __init__(self, store_or_settings):
        if isinstance(store_or_settings, dict):
            self.store = None
            self._settings = store_or_settings
            self._store_name = self.get_settings_value('shop_name') or 'Unbound store'
        else:
            super().__init__(store_or_settings)
            self._settings = self.store._omni_adapter_settings()
            self._store_name = self.store.name

        self._run_end = None
        self._run_held = False

    @property
    def lang(self):
        return 'en_US'

    def get_settings_value(self, key):
        """Retrieve configuration setting value from flat or nested settings dict."""
        if self._settings is None:
            return None
        if isinstance(self._settings, dict):
            if 'fields' in self._settings and isinstance(self._settings['fields'], dict):
                f_val = self._settings['fields'].get(key)
                if isinstance(f_val, dict):
                    return f_val.get('value')
                return f_val
            return self._settings.get(key)
        return None

    def _load_tokens(self, values):
        if isinstance(self._settings, dict):
            if 'fields' in self._settings and isinstance(self._settings['fields'], dict):
                for k, v in values.items():
                    self._settings['fields'].setdefault(k, {})['value'] = v
            else:
                self._settings.update(values)

    def _bound_env(self):
        if hasattr(self, 'env') and self.env is not None:
            return self.env
        return None

    def _translate(self, term):
        """Resolve a module-owned term for bound UI calls or settings-only clients."""
        env = self._bound_env()
        return env._(term) if env is not None else str(term)

    def _get_base_url(self):
        endpoint = self.get_settings_value('api_endpoint') or 'production_singapore'
        return const.API_PATHS.get(endpoint, const.API_PATHS['production_singapore'])

    def _generate_sign(self, path, timestamp, access_token=None, shop_id=None):
        partner_id = str(self.get_settings_value('partner_id') or '')
        partner_key = str(self.get_settings_value('partner_key') or '')
        if access_token and shop_id:
            base_string = f'{partner_id}{path}{timestamp}{access_token}{shop_id}'
        else:
            base_string = f'{partner_id}{path}{timestamp}'
        return hmac.new(
            partner_key.encode('utf-8'),
            base_string.encode('utf-8'),
            hashlib.sha256,
        ).hexdigest()

    def _token_is_fresh(self, exp_str):
        exp_date = fields.Datetime.from_string(exp_str) if exp_str else None
        threshold = fields.Datetime.now() + timedelta(minutes=const.DEFAULT_EXPIRATION_THRESHOLD_MINUTES)
        return bool(exp_date) and exp_date > threshold

    def _request_token_refresh(self, refresh_token):
        partner_id = self.get_settings_value('partner_id')
        shop_id = self.get_settings_value('shop_id')
        if not partner_id or not refresh_token:
            return None

        path = const.API_OPERATIONS_MAPPING['refresh_token']['url_path']
        timestamp = int(time.time())
        sign = self._generate_sign(path, timestamp)

        url = f'{self._get_base_url()}{path}'
        params = {
            'partner_id': int(partner_id),
            'timestamp': timestamp,
            'sign': sign,
        }
        body = {
            'refresh_token': refresh_token,
            'partner_id': int(partner_id),
        }
        if shop_id:
            try:
                body['shop_id'] = int(shop_id)
            except (ValueError, TypeError):
                body['shop_id'] = shop_id

        try:
            resp = requests.post(url, params=params, json=body, timeout=15)
            resp.raise_for_status()
            data = resp.json()
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as ex:
            raise_transient_error(
                self._bound_env(),
                self._translate(_lt(
                    'Shopee token refresh connection error: %(__name__)s',
                    __name__=type(ex).__name__,
                )),
            )
        except requests.exceptions.HTTPError as ex:
            response = getattr(ex, 'response', None)
            if response is not None and response.status_code in (429, 500, 502, 503, 504):
                raise_transient_error(
                    self._bound_env(),
                    self._translate(_lt(
                        'Shopee token refresh server error %(status_code)s. Retrying...',
                        status_code=response.status_code,
                    )),
                    seconds=120,
                )
            raise UserError(self._translate(_lt(
                'Shopee token refresh error: HTTP %(value)s',
                value=getattr(response, 'status_code', 0),
            ))) from None
        except ValueError as ex:
            raise UserError(self._translate(_lt(
                'Shopee token refresh error: %(ex)s',
                ex=ex,
            ))) from ex

        res_data = data.get('response') or data
        if not res_data.get('access_token'):
            error_code = str(data.get('error') or '').rpartition('.')[2]
            error_msg = data.get('message') or data.get('error') or 'Unknown error'
            if error_code in const.AUTH_ERROR_CODES:
                raise ShopeeAuthError(error_code, error_msg, env=self._bound_env())
            if is_expired_timestamp(ShopeeAPIError('refresh_token', data.get('error'), error_msg)):
                raise_transient_error(
                    self._bound_env(),
                    self._translate(_lt(
                        'Failed to refresh Shopee access token: %(error_code)s: Timestamp is expired.',
                        error_code=error_code,
                    )),
                    seconds=60,
                )
            raise UserError(self._translate(_lt(
                'Failed to refresh Shopee access token: %(error_code)s',
                error_code=error_code,
            )))

        expire_in = res_data.get('expire_in', 14400)
        return {
            'key': res_data['access_token'],
            'refresh_token': res_data.get('refresh_token') or refresh_token,
            'access_token_expiration_date': fields.Datetime.to_string(
                fields.Datetime.now() + timedelta(seconds=expire_in)
            ),
        }

    def check_and_refresh_token(self, force=False, nowait=False):
        if not force and self._token_is_fresh(self.get_settings_value('access_token_expiration_date')):
            return False
        partner_id = self.get_settings_value('partner_id')
        refresh_token = self.get_settings_value('refresh_token')
        if not partner_id or not refresh_token:
            return False

        store = self.store
        if not store:
            return False

        with store._shopee_token_session(nowait=nowait) as token_rec:
            stored_refresh = getattr(token_rec, 'refresh_token', None) or ''
            stored_key = getattr(token_rec, 'access_token', None) or ''
            stored_exp_dt = getattr(token_rec, 'token_expire_datetime', None)
            stored_exp = fields.Datetime.to_string(stored_exp_dt) if stored_exp_dt else ''
            if not stored_refresh and hasattr(token_rec, '_get_token_setting'):
                stored_refresh = token_rec._get_token_setting('refresh_token')
                stored_key = token_rec._get_token_setting('key')
                stored_exp = token_rec._get_token_setting('access_token_expiration_date')
            if (
                stored_key
                and stored_key != self.get_settings_value('key')
                and self._token_is_fresh(stored_exp)
            ):
                values = {
                    'key': stored_key,
                    'refresh_token': stored_refresh,
                    'access_token_expiration_date': stored_exp,
                }
            else:
                values = self._request_token_refresh(stored_refresh or self.get_settings_value('refresh_token'))
                if not values:
                    return False
                if hasattr(token_rec, '_write_tokens'):
                    token_rec._write_tokens(values)
                elif hasattr(token_rec, 'write'):
                    vals = {
                        'access_token': values.get('key') or False,
                        'refresh_token': values.get('refresh_token') or False,
                    }
                    if values.get('access_token_expiration_date'):
                        vals['token_expire_datetime'] = fields.Datetime.from_string(
                            values['access_token_expiration_date']
                        )
                    token_rec.write(vals)
        self._load_tokens(values)
        return True

    def get_api_resources(self):
        return None

    def get_shop_auth_expiry(self):
        """Epoch seconds when shop authorization ends (get_shop_info.expire_time), or None."""
        res = self._shopee_request('get_shop_info', method='GET')
        value = res.get('expire_time')
        return int(value) if value else None

    def get_order_url(self, external_order_id):
        portal = const.SELLER_PORTAL_URLS.get('VN', 'https://banhang.shopee.vn')
        return f'{portal}/portal/sale/order/{external_order_id}'

    def get_product_url(self, external_product_code):
        portal = const.SELLER_PORTAL_URLS.get('VN', 'https://banhang.shopee.vn')
        return f'{portal}/portal/product/{external_product_code}'

    def _shopee_request_once(self, operation, method='GET', params=None, body=None, is_file=False,
                             token_nowait=False):
        self.check_and_refresh_token(nowait=token_nowait)
        base_url = self._get_base_url()
        path = const.API_OPERATIONS_MAPPING[operation]['url_path']
        url = f'{base_url}{path}'
        timestamp = int(time.time())
        partner_id = str(self.get_settings_value('partner_id') or '')
        access_token = self.get_settings_value('key')
        shop_id = str(self.get_settings_value('shop_id') or '')

        sign = self._generate_sign(path, timestamp, access_token=access_token, shop_id=shop_id)
        query_params = {
            'partner_id': partner_id,
            'timestamp': timestamp,
            'access_token': access_token,
            'shop_id': shop_id,
            'sign': sign,
        }
        if params:
            query_params.update(params)

        try:
            if method.upper() == 'GET':
                resp = requests.get(url, params=query_params, timeout=20)
            else:
                resp = requests.post(url, params=query_params, json=body or {}, timeout=20)
            resp.raise_for_status()
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as ex:
            raise_transient_error(
                self._bound_env(),
                self._translate(_lt(
                    'Shopee API connection error (%(operation)s): %(__name__)s',
                    operation=operation,
                    __name__=type(ex).__name__,
                )),
                seconds=60,
            )
        except requests.exceptions.HTTPError as ex:
            response = getattr(ex, 'response', None)
            status_code = response.status_code if response is not None else 0
            if status_code in (429, 500, 502, 503, 504):
                raise_transient_error(
                    self._bound_env(),
                    self._translate(_lt(
                        'Shopee API server error %(status_code)s (%(operation)s). Retrying...',
                        status_code=status_code,
                        operation=operation,
                    )),
                    seconds=120,
                )
            raise UserError(self._translate(_lt(
                'Shopee API HTTP %(status_code)s (%(operation)s)',
                status_code=status_code,
                operation=operation,
            ))) from None

        headers = getattr(resp, 'headers', None)
        content_type = ''
        if headers is not None and hasattr(headers, 'get'):
            ct_val = headers.get('Content-Type')
            if isinstance(ct_val, str):
                content_type = ct_val

        if 'application/json' in content_type or (not is_file and 'application/pdf' not in content_type):
            data = resp.json()
            if data.get('error'):
                error = ShopeeAPIError(
                    operation=operation,
                    error_code=data.get('error'),
                    message=data.get('message', ''),
                    request_id=data.get('request_id'),
                    response=data,
                )
                if is_transient_error(error):
                    raise_transient_error(self._bound_env(), str(error), seconds=60)
                raise error
            return data.get('response', data)
        return resp.content

    def _shopee_request(self, operation, method='GET', params=None, body=None, is_file=False,
                        replay_on_auth=True, token_nowait=False):
        try:
            return self._shopee_request_once(
                operation, method, params, body, is_file, token_nowait=token_nowait,
            )
        except ShopeeAPIError as ex:
            if ex.base_code not in const.AUTH_ERROR_CODES:
                raise
            if not replay_on_auth:
                _logger.warning(
                    'Shopee "%s": %s rejected the access token, refreshing outside the request.',
                    self._store_name, operation
                )
                self.check_and_refresh_token(force=True, nowait=True)
                raise
            _logger.warning(
                'Shopee "%s": %s rejected the access token, refreshing once.',
                self._store_name, operation
            )
            self.check_and_refresh_token(force=True, nowait=token_nowait)
            return self._shopee_request_once(
                operation, method, params, body, is_file, token_nowait=token_nowait,
            )

    def _fetch_order_list(
        self, time_from, time_to, cursor='', page_size=const.ORDER_LIST_PAGE_SIZE,
        time_range_field='update_time', order_status=None
    ):
        params = {
            'time_range_field': time_range_field,
            'time_from': int(time_from),
            'time_to': int(time_to),
            'page_size': page_size,
            'cursor': cursor or '',
        }
        if order_status:
            params['order_status'] = order_status
        res = self._shopee_request('get_order_list', method='GET', params=params)
        order_list = res.get('order_list') or []
        order_sn_list = [x['order_sn'] for x in order_list if 'order_sn' in x]
        next_cursor = res.get('next_cursor') or ''
        more = bool(res.get('more'))
        return order_sn_list, next_cursor, more

    def sweep_order_sns_step(self, state, time_range_field='update_time', order_status=None):
        lo, hi = order_sweep.window(state)
        sns, more = self._fetch_whole_window(lo, hi, time_range_field=time_range_field, order_status=order_status)
        if more:
            narrowed = order_sweep.after_overflow(state, lo)
            if narrowed is None:
                raise DenseWindowError(lo, hi, order_status, env=self._bound_env())
            return None, narrowed
        return sns, order_sweep.after_complete(state, lo, len(sns))

    def list_order_sns(self, time_from, time_to, time_range_field='update_time', order_status=None):
        found, calls = {}, 0
        if int(time_from) > int(time_to):
            return [], 0
        state = order_sweep.first_state('', time_from, time_to)
        while state is not None:
            sns, state = self.sweep_order_sns_step(state, time_range_field, order_status)
            calls += 1
            if sns:
                found.update(dict.fromkeys(sns))
        return list(found), calls

    def _fetch_order_details(self, order_sn_list):
        if not order_sn_list:
            return []
        batch_size = const.ORDER_DETAIL_BATCH_SIZE
        batches = [order_sn_list[i:i + batch_size] for i in range(0, len(order_sn_list), batch_size)]
        details = []
        for batch in batches:
            params = {
                'order_sn_list': ','.join(batch),
                'response_optional_fields': const.ORDER_OPTIONAL_FIELDS,
            }
            res = self._shopee_request('get_order_detail', method='GET', params=params)
            details.extend(res.get('order_list') or [])
        return details

    def _fetch_order_escrow(self, order_sn):
        try:
            return self._shopee_request('get_escrow_detail', method='GET', params={'order_sn': order_sn})
        except ShopeeAPIError as ex:
            reraise_if_transient(self._bound_env(), ex)
            _logger.info('Shopee escrow for order %s not available: %s', order_sn, ex)
            return {}

    def _attach_order_escrow(self, detail, order_sn):
        escrow = self._fetch_order_escrow(order_sn)
        detail['order_income'] = escrow.get('order_income') or {}
        detail['buyer_payment_info'] = escrow.get('buyer_payment_info') or {}

    def get_escrow_list(self, release_time_from, release_time_to, page_no=1, page_size=const.ESCROW_LIST_PAGE_SIZE):
        res = self._shopee_request('get_escrow_list', method='GET', params={
            'release_time_from': int(release_time_from),
            'release_time_to': int(release_time_to),
            'page_no': page_no,
            'page_size': page_size,
        })
        return res.get('escrow_list') or [], bool(res.get('more'))

    def get_escrow_detail_full(self, order_sn):
        return self._shopee_request('get_escrow_detail', method='GET', params={'order_sn': str(order_sn)})

    def get_wallet_transaction_list(
        self, create_time_from, create_time_to, page_no=1, page_size=const.WALLET_LIST_PAGE_SIZE
    ):
        res = self._shopee_request('get_wallet_transaction_list', method='GET', params={
            'create_time_from': int(create_time_from),
            'create_time_to': int(create_time_to),
            'page_no': page_no,
            'page_size': page_size,
        })
        items = []
        for item in res.get('transaction_list') or []:
            item = dict(item)
            for key in ('transaction_id', 'withdrawal_id', 'root_withdrawal_id'):
                if item.get(key) is not None:
                    item[key] = str(item[key])
            items.append(item)
        return items, bool(res.get('more'))

    def get_sale_order_statuses(self):
        return list(const.SHOPEE_ORDER_STATUSES)

    def run_end_datetime(self):
        if self._run_end is None:
            return None
        return datetime.fromtimestamp(
            self._run_end - const.ORDER_LIST_RUN_END_MARGIN,
            tz=timezone.utc
        ).replace(tzinfo=None)

    def order_data_from_detail(self, detail, t0):
        sn = detail.get('order_sn')
        self._attach_order_escrow(detail, sn)
        update_ts = detail.get('update_time') or t0 or int(time.time())
        create_ts = detail.get('create_time') or update_ts
        return {
            'id': sn,
            'data': detail,
            'updated_at': datetime.fromtimestamp(update_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
            'created_at': datetime.fromtimestamp(create_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
        }

    def _fetch_whole_window(self, lo, hi, time_range_field='update_time', order_status=None):
        sns, _cursor, more = self._fetch_order_list(
            lo, hi, cursor='', time_range_field=time_range_field, order_status=order_status
        )
        return list(dict.fromkeys(sns)), more

    def _split_by_status(self, lo, hi):
        sns, dense = {}, []
        for status in const.ORDER_LIST_FILTER_STATUSES:
            found, more = self._fetch_whole_window(lo, hi, order_status=status)
            if more:
                dense.append(status)
            else:
                sns.update(dict.fromkeys(found))
        return list(sns), dense

    def _details_or_retry(self, sns):
        by_sn = {d['order_sn']: d for d in self._fetch_order_details(sns) if d.get('order_sn')}
        missing = [sn for sn in sns if sn not in by_sn]
        if missing:
            by_sn.update({d['order_sn']: d for d in self._fetch_order_details(missing) if d.get('order_sn')})
            missing = [sn for sn in sns if sn not in by_sn]
        if missing:
            sample_str = ', '.join(missing[:5])
            raise_transient_error(
                self._bound_env(),
                self._translate(_lt(
                    'Shopee did not return the detail of %(value)s orders (%(sample_str)s); the import run '
                    'stops and keeps its resume date.',
                    value=len(missing),
                    sample_str=sample_str,
                )),
                seconds=300,
            )
        return by_sn

    def _orders_data_for(self, sns, t0):
        by_sn = self._details_or_retry(sns) if sns else {}
        orders_data = []
        for sn in sns:
            detail = by_sn[sn]
            if int(detail.get('update_time') or 0) > t0:
                continue
            if detail.get('order_status') not in const.ORDER_STATUSES_TO_SYNC:
                continue
            orders_data.append(self.order_data_from_detail(detail, t0))
        return orders_data

    def run_is_held(self):
        return self._run_held

    def receive_orders(self, page_token=None):
        self._run_end = None
        self._run_held = False
        store = self.store
        if not store or not hasattr(store, '_shopee_import_claim_page'):
            return [], None

        state = store._shopee_import_claim_page(page_token)
        if state.seq == 1 and state.t0 - state.time_from > const.ORDER_LIST_MAX_DAYS_RANGE * 86400:
            if hasattr(store, '_shopee_import_log'):
                store._shopee_import_log(
                    'run.backlog',
                    f'resume date is {(state.t0 - state.time_from) // 86400} days old; sweeping '
                    f'[{state.time_from}, {state.t0}] in windows of at most {const.ORDER_LIST_MAX_DAYS_RANGE} days',
                    level='warning',
                )
        if state.is_terminal:
            env = self._bound_env()
            if not env or 'omni.shopee.import.hold' not in env:
                raise UserError(
                    self._translate(_lt(
                        'Import state is terminal with holds, but omni.shopee.import.hold model is not '
                        'available.'
                    ))
                )
            hold = env['omni.shopee.import.hold']._shopee_for_run(store, state)
            hold._shopee_mark_held()
            store._shopee_import_finish_page(None)
            self._run_held = True
            return [], page_token
        if state.time_from > state.t0:
            store._shopee_import_finish_page(None)
            self._run_end = state.t0
            return [], None
        lo, hi = order_sweep.window(state)
        sns, more = self._fetch_whole_window(lo, hi)
        if more:
            narrowed = order_sweep.after_overflow(state, lo)
            if narrowed is not None:
                store._shopee_import_finish_page(narrowed)
                return [], order_sweep.encode(narrowed)
            sns, dense = self._split_by_status(lo, hi)
            if dense:
                env = self._bound_env()
                if not env or 'omni.shopee.import.hold' not in env:
                    raise UserError(
                        self._translate(_lt(
                            'Dense window [%(lo)s, %(hi)s] has overflowing statuses %(dense)s, but '
                            'omni.shopee.import.hold model is not available.',
                            lo=lo,
                            hi=hi,
                            dense=dense,
                        ))
                    )
                hold = env['omni.shopee.import.hold']._shopee_for_run(store, state)
                for status in dense:
                    hold._shopee_add_line(lo, hi, status)
        orders_data = self._orders_data_for(sns, state.t0)
        nxt = order_sweep.after_complete(state, lo, len(sns))
        if nxt is None:
            env = self._bound_env()
            if (
                env
                and 'omni.shopee.import.hold' in env
                and env['omni.shopee.import.hold'].sudo().search_count([
                    ('store_id', '=', store.id), ('run_id', '=', state.run_id)
                ])
            ):
                nxt = order_sweep.terminal(state)
        store._shopee_import_finish_page(nxt)
        if nxt is None:
            self._run_end = state.t0
        return orders_data, (order_sweep.encode(nxt) if nxt else None)

    def receive_order(self, order_id):
        details = self._fetch_order_details([str(order_id)])
        if not details:
            return {}
        detail = details[0]
        self._attach_order_escrow(detail, str(order_id))
        update_ts = detail.get('update_time') or int(time.time())
        create_ts = detail.get('create_time') or update_ts
        updated_at_str = datetime.fromtimestamp(update_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        created_at_str = datetime.fromtimestamp(create_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        return {
            'id': str(order_id),
            'data': detail,
            'updated_at': updated_at_str,
            'created_at': created_at_str,
        }

    def parse_order(self, raw: dict) -> dict:
        data = raw
        if hasattr(raw, 'raw_data'):
            data = raw.raw_data
        elif isinstance(raw, dict) and 'data' in raw and isinstance(raw['data'], dict):
            data = raw['data']
        parser = ShopeeOrderParser(data, settings=self._settings, env=self._bound_env())
        return parser.parse()

    def get_order_detail(self, order_sn):
        details = self._fetch_order_details([str(order_sn)])
        return details[0] if details else {}

    def get_shipping_parameter(self, order_sn):
        return self._shopee_request('get_shipping_parameter', method='GET', params={'order_sn': str(order_sn)})

    def ship_order(self, order_sn, dropoff=None, pickup=None, non_integrated=None):
        body = {'order_sn': str(order_sn)}
        if dropoff is not None:
            body['dropoff'] = dropoff
        if pickup is not None:
            body['pickup'] = pickup
        if non_integrated is not None:
            body['non_integrated'] = non_integrated
        return self._shopee_request('ship_order', method='POST', body=body)

    def get_tracking_number(self, order_sn):
        return self._shopee_request('get_tracking_number', method='GET', params={'order_sn': str(order_sn)})

    def create_shipping_document(self, order_sn, tracking_number):
        body = {
            'order_list': [{'order_sn': str(order_sn), 'tracking_number': str(tracking_number)}],
        }
        return self._shopee_request('create_shipping_document', method='POST', body=body)

    def get_shipping_document_result(self, order_sn):
        body = {'order_list': [{'order_sn': str(order_sn)}]}
        return self._shopee_request('get_shipping_document_result', method='POST', body=body)

    def download_shipping_document(self, order_sn):
        body = {'order_list': [{'order_sn': str(order_sn)}]}
        return self._shopee_request('download_shipping_document', method='POST', body=body, is_file=True)

    def get_warehouse_detail(self):
        return self._shopee_request('get_warehouse_detail', method='GET')

    def update_stock(self, item_id, stock_list, *, replay_on_auth=True, token_nowait=False):
        body = {
            'item_id': int(item_id),
            'stock_list': stock_list,
        }
        return self._shopee_request(
            'update_stock', method='POST', body=body,
            replay_on_auth=replay_on_auth, token_nowait=token_nowait,
        )

    def get_category(self):
        return self._shopee_request('get_category', method='GET')

    def get_item_list(self, offset=0, page_size=const.ITEM_LIST_PAGE_SIZE, item_status_list=None):
        params = {
            'offset': int(offset),
            'page_size': int(page_size),
        }
        if item_status_list:
            if isinstance(item_status_list, (list, tuple)):
                params['item_status'] = [str(s) for s in item_status_list]
            else:
                params['item_status'] = [str(item_status_list)]
        return self._shopee_request('get_item_list', method='GET', params=params)

    def get_item_base_info(self, item_id_list):
        if isinstance(item_id_list, (list, tuple)):
            id_str = ','.join(str(x) for x in item_id_list)
        else:
            id_str = str(item_id_list)
        params = {'item_id_list': id_str}
        return self._shopee_request('get_item_base_info', method='GET', params=params)

    def get_model_list(self, item_id):
        params = {'item_id': int(item_id)}
        return self._shopee_request('get_model_list', method='GET', params=params)

    def get_categories(self):
        _logger.info('Shopee "%s": get_categories()', self._store_name)
        try:
            res = self.get_category()
            cat_list = res.get('category_list') or []
            results = []
            for cat in cat_list:
                cat_id = str(cat.get('category_id'))
                name = cat.get('display_category_name') or cat.get('original_category_name') or cat_id
                parent_id = cat.get('parent_category_id')
                parent_id_str = str(parent_id) if parent_id and parent_id != 0 else False

                results.append({
                    'id': cat_id,
                    'name': name,
                    'id_parent': parent_id_str,
                    'parent_id': parent_id_str,
                })
            return results
        except Exception as ex:
            reraise_if_transient(self._bound_env(), ex)
            _logger.warning('Shopee "%s": failed to fetch categories: %s', self._store_name, ex)
            return []

    def get_product_template_ids(self):
        _logger.info('Shopee "%s": get_product_template_ids()', self._store_name)
        item_ids = []
        offset = 0
        has_next = True

        while has_next:
            res = self.get_item_list(
                offset=offset,
                page_size=const.ITEM_LIST_PAGE_SIZE,
                item_status_list=['NORMAL', 'UNLIST'],
            )
            items = res.get('item') or []
            for itm in items:
                item_id = itm.get('item_id')
                if item_id:
                    item_ids.append(str(item_id))

            has_next = bool(res.get('has_next_page'))
            next_offset = res.get('next_offset')
            if next_offset is not None and next_offset != offset:
                offset = next_offset
            else:
                break

        return item_ids

    def _shopee_build_item(self, item, model_res=None, complex_variant_ids=True):
        item_id = str(item.get('item_id'))
        item_name = item.get('item_name') or item_id
        item_sku = (item.get('item_sku') or '').strip()
        item_price = float(((item.get('price_info') or [{}])[0]).get('original_price') or 0.0)
        weight = float(item.get('weight') or 0.0)
        image_urls = list((item.get('image') or {}).get('image_url_list') or [])

        tiers = normalize_tiers((model_res or {}).get('tier_variation'))
        models = (model_res or {}).get('model') or []
        model_prices = [
            float(((m.get('price_info') or [{}])[0]).get('original_price') or item_price) for m in models
        ]
        base_price = min(model_prices) if model_prices else item_price

        variants = []
        for model, model_price in zip(models, model_prices, strict=True):
            model_id = str(model.get('model_id'))
            value_codes, option_names, image_url = [], [], ''
            for t_idx, o_idx in enumerate(model.get('tier_index') or []):
                if t_idx >= len(tiers) or o_idx >= len(tiers[t_idx]['options']):
                    continue
                tier = tiers[t_idx]
                option_names.append(tier['options'][o_idx])
                value_codes.append(build_attribute_value_code(tier['name'], tier['options'][o_idx]))
                if t_idx == 0:
                    image_url = tier['option_images'][o_idx]
            sku = (model.get('model_sku') or '').strip()
            variants.append({
                'id': build_product_code(item_id, model_id) if complex_variant_ids else model_id,
                'name': f"{item_name} ({', '.join(option_names)})" if option_names else f'{item_name} ({model_id})',
                'external_reference': sku,
                'sku': sku,
                'barcode': '',
                'ext_product_template_id': item_id,
                'price': model_price,
                'price_extra': model_price - base_price,
                'weight': weight,
                'is_storable': True,
                'attribute_value_ids': value_codes,
                '_attribute_value_ids': value_codes,
                '_shopee_image_url': image_url,
            })

        return {
            'id': item_id,
            'name': item_name,
            'external_reference': item_sku,
            'sku': item_sku,
            'barcode': '',
            'description': item.get('description') or '',
            'category_id': str(item['category_id']) if item.get('category_id') else False,
            'images': [{'url': url} for url in image_urls],
            'weight': weight,
            'dimension': item.get('dimension') or {},
            'price': base_price,
            'is_storable': True,
            'variants': variants,
            '_attributes': [
                build_attribute_value_code(tier['name'], option)
                for tier in tiers for option in tier['options']
            ],
            '_variants_count': len(variants),
            '_shopee_tier_variations': tiers,
            '_shopee_image_urls': image_urls,
        }

    def get_product_templates(self, template_ids, **kw):
        del kw
        _logger.info('Shopee "%s": get_product_templates for %d templates', self._store_name, len(template_ids))
        ext_templates_data = {}
        failed_external_template_ids = []
        errors = []

        if not template_ids:
            return ext_templates_data, failed_external_template_ids, errors

        template_ids = [str(x) for x in template_ids]

        for i in range(0, len(template_ids), const.ITEM_CHUNK_SIZE):
            chunk = template_ids[i:i + const.ITEM_CHUNK_SIZE]
            try:
                res = self.get_item_base_info(chunk)
            except Exception as ex:
                reraise_if_transient(self._bound_env(), ex)
                failed_external_template_ids.extend(chunk)
                errors.append(str(ex))
                continue

            for fail_entry in (res.get('failure_list') or []):
                f_id = str(fail_entry.get('item_id'))
                f_reason = fail_entry.get('failed_reason') or 'Unknown Shopee failure'
                failed_external_template_ids.append(f_id)
                errors.append(f'Shopee item {f_id}: {f_reason}')

            for item in (res.get('item_list') or []):
                item_id = str(item.get('item_id'))
                model_res = None
                if item.get('has_model'):
                    try:
                        model_res = self.get_model_list(item_id)
                    except Exception as model_ex:
                        reraise_if_transient(self._bound_env(), model_ex)
                        _logger.warning(
                            'Shopee "%s": failed to fetch model list for item %s: %s',
                            self._store_name, item_id, model_ex,
                        )
                        failed_external_template_ids.append(item_id)
                        errors.append(f'Shopee item {item_id}: {model_ex}')
                        continue
                ext_templates_data[item_id] = self._shopee_build_item(item, model_res)

        return ext_templates_data, list(set(failed_external_template_ids)), errors

    def get_locations(self):
        _logger.info('Shopee "%s": get_locations()', self._store_name)
        try:
            res = self.get_warehouse_detail()
            wh_list = res.get('warehouse_list') or []
            if wh_list:
                return [
                    {
                        'id': str(w.get('location_id') or w.get('warehouse_id')),
                        'name': w.get('warehouse_name') or 'Warehouse',
                    }
                    for w in wh_list
                ]
        except Exception as ex:
            reraise_if_transient(self._bound_env(), ex)
            _logger.warning(
                'Shopee "%s": get_locations failed (%s), falling back to default warehouse.',
                self._store_name, ex,
            )

        return [{
            'id': const.DEFAULT_LOCATION_ID,
            'name': 'Shopee Default Warehouse',
        }]

    def export_inventory(self, inventory):
        _logger.info('Shopee "%s": export_inventory() for %d items', self._store_name, len(inventory))
        results = []
        if not inventory:
            return results

        reported_codes = set()
        items_data = defaultdict(list)
        items_code_map = defaultdict(dict)

        for external_code, data_list in inventory.items():
            try:
                item_id, model_id = split_product_code(external_code)
            except (ValueError, TypeError) as ex:
                _logger.error(
                    'Shopee "%s": invalid external_code "%s": %s',
                    self._store_name, external_code, ex,
                )
                results.append((external_code, False, f'Invalid external_code format: {ex}'))
                reported_codes.add(external_code)
                continue

            if model_id not in items_code_map[item_id]:
                items_code_map[item_id][model_id] = []
            if external_code not in items_code_map[item_id][model_id]:
                items_code_map[item_id][model_id].append(external_code)

            for item_data in data_list:
                raw_qty = item_data.get('qty', 0.0) or 0.0
                normal_stock = max(0, int(raw_qty))
                ext_loc_id = item_data.get('external_location_id')

                stock_entry = {
                    'model_id': model_id,
                    'normal_stock': normal_stock,
                }
                if ext_loc_id and str(ext_loc_id) != const.DEFAULT_LOCATION_ID:
                    stock_entry['location_id'] = str(ext_loc_id)

                items_data[item_id].append(stock_entry)

        for item_id, stock_list in items_data.items():
            for i in range(0, len(stock_list), const.STOCK_CHUNK_SIZE):
                chunk = stock_list[i:i + const.STOCK_CHUNK_SIZE]
                chunk_model_ids = {entry['model_id'] for entry in chunk}
                try:
                    response = self.update_stock(item_id, chunk)
                    success_data = response.get('success_stock') or response

                    failed_models = {}
                    for fail_entry in (response.get('failure_stock') or []):
                        f_mid = fail_entry.get('model_id')
                        f_reason = (
                            fail_entry.get('failed_reason')
                            or fail_entry.get('failure_reason')
                            or 'Stock update failed'
                        )
                        if f_mid is not None:
                            failed_models[f_mid] = f_reason

                    for m_id in chunk_model_ids:
                        for code in items_code_map[item_id].get(m_id, []):
                            if code in reported_codes:
                                continue
                            if m_id in failed_models:
                                results.append((code, False, failed_models[m_id]))
                            else:
                                results.append((code, success_data, ''))
                            reported_codes.add(code)
                except ShopeeAPIError as ex:
                    err_text = (ex.error_message or '').lower()
                    if 'reserved' in err_text or 'promotion' in err_text:
                        req_info = f' (request_id: {ex.request_id})' if ex.request_id else ''
                        _logger.warning(
                            'Shopee "%s": item %s stock update restricted by active promotion (%s%s). Skipping.',
                            self._store_name, item_id, ex.error_code, req_info,
                        )
                        for m_id in chunk_model_ids:
                            for code in items_code_map[item_id].get(m_id, []):
                                if code not in reported_codes:
                                    results.append(
                                        (code, {'skipped': True, 'reason': 'promotion_reserved_stock'}, '')
                                    )
                                    reported_codes.add(code)
                    else:
                        reraise_if_transient(self._bound_env(), ex)
                        _logger.error(
                            'Shopee "%s": failed to update stock for item %s: %s',
                            self._store_name, item_id, ex,
                        )
                        for m_id in chunk_model_ids:
                            for code in items_code_map[item_id].get(m_id, []):
                                if code not in reported_codes:
                                    results.append((code, False, str(ex)))
                                    reported_codes.add(code)
                except Exception as ex:
                    reraise_if_transient(self._bound_env(), ex)
                    error_msg = str(ex)
                    _logger.error(
                        'Shopee "%s": unexpected error updating stock for item %s: %s',
                        self._store_name, item_id, error_msg,
                    )
                    for m_id in chunk_model_ids:
                        for code in items_code_map[item_id].get(m_id, []):
                            if code not in reported_codes:
                                results.append((code, False, error_msg))
                                reported_codes.add(code)

        for code in inventory:
            if code not in reported_codes:
                results.append((code, False, 'No stock data provided'))
                reported_codes.add(code)

        return results

    def iter_export_inventory(self, inventory: dict) -> Iterator[list[tuple[str, str, str]]]:
        """Push stock one request at a time and yield the final outcome of finished codes.

        Every step sends at most one update_stock request and then yields the codes whose
        every part is answered. Locally refused codes are yielded first without a request.
        A transient error fails the codes still pending and ends the generator, never raising.
        """
        _logger.info('Shopee "%s": iter_export_inventory() for %d items', self._store_name, len(inventory))
        if not inventory:
            return

        items_data = defaultdict(list)
        ordered_codes = []
        local_results = []
        code_parts = {}

        for external_code, data_list in inventory.items():
            try:
                item_id, model_id = split_product_code(external_code)
            except (ValueError, TypeError) as ex:
                _logger.error(
                    'Shopee "%s": invalid external_code "%s": %s',
                    self._store_name, external_code, ex,
                )
                local_results.append((external_code, 'refused', 'invalid_external_code'))
                continue

            stock_list = []
            for item_data in data_list:
                raw_qty = item_data.get('qty', 0.0) or 0.0
                stock_entry = {
                    'model_id': model_id,
                    'normal_stock': max(0, int(raw_qty)),
                }
                ext_loc_id = item_data.get('external_location_id')
                if ext_loc_id and str(ext_loc_id) != const.DEFAULT_LOCATION_ID:
                    stock_entry['location_id'] = str(ext_loc_id)
                stock_list.append(stock_entry)

            if not stock_list:
                local_results.append((external_code, 'failed', 'no_stock_data'))
                continue
            ordered_codes.append(external_code)
            code_parts[external_code] = len(stock_list)
            items_data[item_id].extend((entry, external_code) for entry in stock_list)

        if local_results:
            yield local_results
        if not ordered_codes:
            return

        outcomes = {}
        remaining = dict(code_parts)
        reported = set()

        def resolve(codes, part_counts, status, reason):
            for code in codes:
                current = outcomes.get(code)
                if current is None or _INVENTORY_OUTCOME_RANK[status] > _INVENTORY_OUTCOME_RANK[current[0]]:
                    outcomes[code] = (status, reason)
                remaining[code] -= part_counts[code]

        def drain():
            batch = []
            for code in ordered_codes:
                if code in reported or remaining[code] > 0:
                    continue
                status, reason = outcomes.get(code, ('failed', 'no_stock_data'))
                batch.append((code, status, reason))
                reported.add(code)
            return batch

        def fail_pending(reason):
            for code in ordered_codes:
                if code in reported:
                    continue
                outcomes[code] = ('failed', reason)
                remaining[code] = 0
            return drain()

        for item_id, stock_data in items_data.items():
            for start in range(0, len(stock_data), const.STOCK_CHUNK_SIZE):
                chunk = stock_data[start:start + const.STOCK_CHUNK_SIZE]
                part_counts = Counter(code for _, code in chunk)
                model_codes = defaultdict(set)
                for entry, code in chunk:
                    model_codes[entry['model_id']].add(code)
                try:
                    response = self.update_stock(
                        item_id,
                        [entry for entry, _ in chunk],
                        replay_on_auth=False,
                        token_nowait=True,
                    )
                except ShopeeAPIError as ex:
                    if _is_promotion_rejection(ex.error_message):
                        req_info = f' (request_id: {ex.request_id})' if ex.request_id else ''
                        _logger.warning(
                            'Shopee "%s": item %s stock update restricted by active promotion (%s%s). Skipping.',
                            self._store_name, item_id, ex.error_code, req_info,
                        )
                        for codes in model_codes.values():
                            resolve(codes, part_counts, 'refused', 'promotion_reserved_stock')
                    elif is_transient_error(ex):
                        _logger.warning(
                            'Shopee "%s": inventory export stopped on item %s: %s',
                            self._store_name, item_id, type(ex).__name__,
                        )
                        yield fail_pending(type(ex).__name__)
                        return
                    else:
                        reason = str(ex)
                        _logger.error(
                            'Shopee "%s": failed to update stock for item %s: %s',
                            self._store_name, item_id, reason,
                        )
                        for codes in model_codes.values():
                            resolve(codes, part_counts, 'failed', reason)
                except Exception as ex:  # pylint: disable=broad-except
                    _logger.warning(
                        'Shopee "%s": inventory export stopped on item %s: %s',
                        self._store_name, item_id, type(ex).__name__,
                    )
                    yield fail_pending(type(ex).__name__)
                    return
                else:
                    failed_models = {}
                    for fail_entry in (response.get('failure_stock') or []):
                        f_mid = fail_entry.get('model_id')
                        f_reason = (
                            fail_entry.get('failed_reason')
                            or fail_entry.get('failure_reason')
                            or 'Stock update failed'
                        )
                        if f_mid is not None:
                            failed_models[f_mid] = f_reason
                    for m_id, codes in model_codes.items():
                        reason = failed_models.get(m_id)
                        if reason is None:
                            resolve(codes, part_counts, 'delivered', '')
                        elif _is_promotion_rejection(reason):
                            resolve(codes, part_counts, 'refused', 'promotion_reserved_stock')
                        else:
                            resolve(codes, part_counts, 'failed', reason)
                yield drain()

    def get_return_list(
        self, page_no=0, page_size=const.RETURN_LIST_PAGE_SIZE,
        update_time_from=None, update_time_to=None, status=None
    ):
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
        if not return_sn:
            raise UserError(self._translate(_lt(
                'Shopee return_sn is required.'
            )))
        return self._shopee_request('get_return_detail', method='GET', params={'return_sn': str(return_sn)})

    def export_tracking(self, sale_order_id, tracking_data_list, **kw):
        order_sn = str(sale_order_id)
        carrier_name = ''
        if tracking_data_list and isinstance(tracking_data_list, list):
            first_data = tracking_data_list[0]
            carrier_name = first_data.get('carrier') or first_data.get('carrier_code') or ''
        if not carrier_name:
            carrier_name = 'Shopee Supported Logistics'

        track_res = self.get_tracking_number(order_sn)
        tracking_number = track_res.get('tracking_number') if isinstance(track_res, dict) else False
        if tracking_number:
            return [{'tracking': tracking_number, 'carrier': carrier_name}]

        fulfillment_type = kw.get('shopee_fulfillment_type') or 'fbm'
        if fulfillment_type != 'fbs':
            params = self.get_shipping_parameter(order_sn) or {}
            info_needed = params.get('info_needed') or []
            mode = kw.get('shopee_handover_mode') or 'auto'

            dropoff_payload = None
            pickup_payload = None

            if mode == 'dropoff':
                if 'dropoff' not in info_needed:
                    raise UserError(self._translate(_lt(
                        'Shopee: Carrier does not support Dropoff for order %(order_sn)s.',
                        order_sn=order_sn,
                    )))
                dropoff_payload = {}
            elif mode == 'pickup':
                if 'pickup' not in info_needed:
                    raise UserError(self._translate(_lt(
                        'Shopee: Carrier does not support Pickup for order %(order_sn)s.',
                        order_sn=order_sn,
                    )))
                pickup_payload = self._build_pickup_payload(order_sn, params.get('pickup') or {})
            else:
                if 'dropoff' in info_needed:
                    dropoff_payload = {}
                elif 'pickup' in info_needed:
                    pickup_payload = self._build_pickup_payload(order_sn, params.get('pickup') or {})
                else:
                    raise UserError(self._translate(_lt(
                        'Shopee: Carrier supports neither dropoff nor pickup for order %(order_sn)s.',
                        order_sn=order_sn,
                    )))

            try:
                self.ship_order(order_sn, dropoff=dropoff_payload, pickup=pickup_payload)
            except ShopeeAPIError as ex:
                if ex.error_code == 'error_ship_order_already_shipped':
                    pass
                elif ex.error_code == 'error_logistics_order_status_invalid':
                    track_check = self.get_tracking_number(order_sn)
                    recovered_trk = track_check.get('tracking_number') if isinstance(track_check, dict) else False
                    if recovered_trk:
                        return [{'tracking': recovered_trk, 'carrier': carrier_name}]
                    order_detail = self.get_order_detail(order_sn)
                    shopee_status = order_detail.get('order_status', 'UNKNOWN')
                    if shopee_status == 'PROCESSED':
                        raise_transient_error(
                            self._bound_env(),
                            self._translate(_lt(
                                'Order %(order_sn)s is PROCESSED on Shopee but tracking number is not available'
                                ' yet. Retrying...',
                                order_sn=order_sn,
                            )),
                            seconds=60,
                        )
                    req_info = f' (request_id: {ex.request_id})' if ex.request_id else ''
                    raise UserError(
                        self._translate(_lt(
                            'Cannot arrange shipment for Shopee order %(order_sn)s. Current Shopee status is '
                            '"%(shopee_status)s" (%(error_code)s)%(req_info)s',
                            order_sn=order_sn,
                            shopee_status=shopee_status,
                            error_code=ex.error_code,
                            req_info=req_info,
                        ))
                    ) from ex
                else:
                    req_info = f' (request_id: {ex.request_id})' if ex.request_id else ''
                    raise UserError(self._translate(_lt(
                        'Shopee ship_order failed (%(error_code)s)%(req_info)s',
                        error_code=ex.error_code,
                        req_info=req_info,
                    ))) from ex

        for _attempt in range(3):
            track_res = self.get_tracking_number(order_sn)
            tracking_number = track_res.get('tracking_number') if isinstance(track_res, dict) else False
            if tracking_number:
                return [{'tracking': tracking_number, 'carrier': carrier_name}]
            time.sleep(1)

        raise_transient_error(
            self._bound_env(),
            self._translate(_lt(
                'Tracking number for order %(order_sn)s has not yet been allocated by carrier. Retrying...',
                order_sn=order_sn,
            )),
            seconds=60,
        )

    def _build_pickup_payload(self, order_sn, pickup_data):
        address_list = pickup_data.get('address_list') or []
        if not address_list:
            raise UserError(self._translate(_lt(
                'Shopee: No pickup address configured for order %(order_sn)s.',
                order_sn=order_sn,
            )))
        selected_addr = address_list[0]
        for addr in address_list:
            if 'default_address' in (addr.get('address_flag') or []):
                selected_addr = addr
                break
        payload = {'address_id': selected_addr['address_id']}
        slots = selected_addr.get('time_slot_list') or []
        if slots:
            payload['pickup_time_id'] = slots[0]['pickup_time_id']
        return payload

    def get_product_for_import(self, external_template_id, *args, **kw):
        del args, kw
        item_id = str(external_template_id)
        try:
            res = self.get_item_base_info([item_id])
            item = next((x for x in (res.get('item_list') or []) if str(x.get('item_id')) == item_id), None)
            if not item:
                raise UserError(self._translate(_lt(
                    'Shopee item %(item_id)s cannot be imported',
                    item_id=item_id,
                )))
            model_res = self.get_model_list(item_id) if item.get('has_model') else None
        except UserError:
            raise
        except Exception as ex:
            reraise_if_transient(self._bound_env(), ex)
            raise
        template = self._shopee_build_item(item, model_res, complex_variant_ids=False)
        variants = template.pop('variants')
        return template, variants, [], self._shopee_external_images(template, variants)

    def _shopee_external_images(self, template, variants):
        item_id = template['id']
        images = [
            ExternalImage(
                store_id=self.store.id if self.store else False, code=url, name=url.rsplit('/', 1)[-1], src=url,
                is_cover=(idx == 0), template_code=item_id, ttype=ProductType.PRODUCT_TEMPLATE,
            )
            for idx, url in enumerate(template.get('_shopee_image_urls') or [])
        ]
        for variant in (variants or []):
            url = variant.get('_shopee_image_url')
            if url:
                images.append(ExternalImage(
                    store_id=self.store.id if self.store else False, code=f"{variant['id']}:{url}",
                    name=url.rsplit('/', 1)[-1], src=url, is_cover=True, template_code=item_id,
                    variant_code=variant['id'], ttype=ProductType.PRODUCT_PRODUCT,
                ))
        return images

    def get_image_data(self, src):
        try:
            resp = requests.get(src, timeout=20)
            resp.raise_for_status()
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as ex:
            _logger.info(
                'Shopee "%s": image download transient network error: [%s]',
                self._store_name,
                ex.__class__.__name__,
            )
            raise_transient_error(
                self._bound_env(),
                self._translate(_lt(
                    'Shopee image download transient network error: [%(__name__)s]',
                    __name__=ex.__class__.__name__,
                )),
            )
        except requests.exceptions.HTTPError as ex:
            status = getattr(ex.response, 'status_code', 'HTTP error')
            _logger.warning('Shopee "%s": image not downloadable (status %s)', self._store_name, status)
            return False
        return base64.b64encode(resp.content)
