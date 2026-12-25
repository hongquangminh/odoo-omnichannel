# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee access token refresh and shop authorization."""

from datetime import timedelta
import time

import requests

from odoo import fields
from odoo.exceptions import UserError
from odoo.tools import LazyTranslate

from .. import const
from ..exceptions import ShopeeAPIError, ShopeeAuthError, is_expired_timestamp, raise_transient_error
from .transport import shopee_error_envelope_on_4xx

_lt = LazyTranslate(__name__, default_lang='en_US')


class AuthMixin:
    """Shopee access token refresh and shop authorization."""

    def _token_is_fresh(self, exp_str):
        exp_date = fields.Datetime.from_string(exp_str) if exp_str else None
        threshold = fields.Datetime.now() + timedelta(minutes=const.DEFAULT_EXPIRATION_THRESHOLD_MINUTES)
        return bool(exp_date) and exp_date > threshold

    # pylint: disable-next=too-many-locals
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
            data = shopee_error_envelope_on_4xx(resp)
            if data is None:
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
        except (ValueError, requests.exceptions.RequestException) as ex:
            raise UserError(self._translate(_lt(
                'Shopee token refresh error: %(ex)s',
                ex=type(ex).__name__,
            ))) from None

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
        """Refresh the access token when required."""
        if not force and self._token_is_fresh(self.get_settings_value('access_token_expiration_date')):
            return False
        partner_id = self.get_settings_value('partner_id')
        refresh_token = self.get_settings_value('refresh_token')
        if not partner_id or not refresh_token:
            return False

        store = self.store
        if not store:
            return False

        # pylint: disable-next=protected-access
        with store._shopee_token_session(nowait=nowait) as token_rec:
            stored_refresh = token_rec.refresh_token or ''
            stored_key = token_rec.access_token or ''
            stored_exp_dt = token_rec.token_expire_datetime
            stored_exp = fields.Datetime.to_string(stored_exp_dt) if stored_exp_dt else ''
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
            elif not stored_refresh and token_rec.store_id.channel_account_id:
                # A refresh token cached before an account change must not restore the cleared authorization.
                self._load_tokens({
                    'key': stored_key,
                    'refresh_token': '',
                    'access_token_expiration_date': stored_exp,
                })
                return False
            else:
                values = self._request_token_refresh(stored_refresh or self.get_settings_value('refresh_token'))
                if not values:
                    return False
                # pylint: disable-next=protected-access
                token_rec._write_tokens(values)
        self._load_tokens(values)
        return True

    def get_shop_auth_expiry(self):
        """Epoch seconds when shop authorization ends (get_shop_info.expire_time), or None."""
        res = self._shopee_request('get_shop_info', method='GET')
        value = res.get('expire_time')
        return int(value) if value else None
