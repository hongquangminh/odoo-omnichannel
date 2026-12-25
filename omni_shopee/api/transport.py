# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee API request signing, transport, and retries."""

import hashlib
import hmac
import time

import requests

from odoo.tools import LazyTranslate

from .. import const
from ..exceptions import (
    ShopeeAPIError, ShopeeHTTPError, ShopeeResponseFormatError, is_transient_error, raise_transient_error,
)
from . import _logger

_lt = LazyTranslate(__name__, default_lang='en_US')


def shopee_error_envelope_on_4xx(resp):
    """Return the Shopee JSON error body of a 4xx (not 429) response, or None.

    Shopee answers some business errors (e.g. an invalid access token) with HTTP 403 and a JSON envelope.
    Such a body must take the same path as an HTTP 200 business error, not a generic HTTP error.
    """
    status_code = getattr(resp, 'status_code', None)
    if not (isinstance(status_code, int) and 400 <= status_code < 500 and status_code != 429):
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if isinstance(data, dict) and data.get('error'):
        return data
    return None


class TransportMixin:
    """Shopee API request signing, transport, and retries."""

    def get_settings_value(self, key):
        """Retrieve an adapter setting."""
        return self._settings.get(key)

    def _load_tokens(self, values):
        self._settings.update(values)

    def _bound_env(self):
        if hasattr(self, 'env') and self.env is not None:
            return self.env
        return None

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

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments,too-many-locals,too-many-branches
    def _shopee_request_once(  # pylint: disable=too-many-statements
        self, operation, method='GET', params=None, body=None, is_file=False,
        token_nowait=False, strict_envelope=False, timeout=20,
    ):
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

        envelope = None
        try:
            if method.upper() == 'GET':
                resp = requests.get(url, params=query_params, timeout=timeout)
            else:
                resp = requests.post(url, params=query_params, json=body or {}, timeout=timeout)
            envelope = shopee_error_envelope_on_4xx(resp)
            if envelope is None:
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
            if status_code in (429, 500, 502, 503, 504) or (
                operation == 'get_order_detail' and 500 <= status_code < 600
            ):
                raise_transient_error(
                    self._bound_env(),
                    self._translate(_lt(
                        'Shopee API server error %(status_code)s (%(operation)s). Retrying...',
                        status_code=status_code,
                        operation=operation,
                    )),
                    seconds=120,
                )
            raise ShopeeHTTPError(self._translate(_lt(
                'Shopee API HTTP %(status_code)s (%(operation)s)',
                status_code=status_code,
                operation=operation,
            ))) from None
        except requests.exceptions.RequestException as ex:
            # requests may include the full signed URL even for local request errors.
            raise ShopeeHTTPError(self._translate(_lt(
                'Shopee API connection error (%(operation)s): %(__name__)s',
                operation=operation,
                __name__=type(ex).__name__,
            ))) from None

        headers = getattr(resp, 'headers', None)
        content_type = ''
        if headers is not None and hasattr(headers, 'get'):
            ct_val = headers.get('Content-Type')
            if isinstance(ct_val, str):
                content_type = ct_val

        if envelope is not None or 'application/json' in content_type or (
            not is_file and 'application/pdf' not in content_type
        ):
            try:
                data = envelope if envelope is not None else resp.json()
            except ValueError:
                if strict_envelope:
                    raise ShopeeResponseFormatError(operation, 'envelope') from None
                raise
            if strict_envelope and not isinstance(data, dict):
                raise ShopeeResponseFormatError(operation, 'envelope')
            if data.get('error'):
                if strict_envelope and (
                    isinstance(data['error'], bool)
                    or not isinstance(data['error'], (str, int))
                    or data.get('message') is not None
                    and not isinstance(data.get('message'), str)
                ):
                    raise ShopeeResponseFormatError(operation, 'envelope')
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
            if strict_envelope:
                response = data.get('response')
                if not isinstance(response, dict):
                    raise ShopeeResponseFormatError(operation, 'response')
                return response
            return data.get('response', data)
        return resp.content

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _shopee_request(self, operation, method='GET', params=None, body=None, is_file=False,
                        replay_on_auth=True, token_nowait=False, strict_envelope=False, timeout=20):
        request_kwargs = {'token_nowait': token_nowait}
        if strict_envelope:
            request_kwargs['strict_envelope'] = True
        if timeout != 20:
            request_kwargs['timeout'] = timeout
        try:
            return self._shopee_request_once(
                operation, method, params, body, is_file, **request_kwargs,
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
                operation, method, params, body, is_file, **request_kwargs,
            )
