# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,unused-argument
# pylint: disable=too-many-locals,too-many-return-statements,too-many-statements
# pylint: disable=broad-exception-raised,too-many-branches
"""Shopee OAuth callback controller."""

from datetime import timedelta
import hashlib
import hmac
import logging
import time

import psycopg2.errors
import requests
from werkzeug.exceptions import BadRequest

from odoo import fields
from odoo.exceptions import UserError
from odoo.http import Controller, request, route
from .. import const
from ..exceptions import ShopeeAPIError

_logger = logging.getLogger(__name__)

STATE_MAX_AGE = timedelta(minutes=10)


class ShopeeOAuth(Controller):
    """Handles OAuth 2.0 redirect callbacks from Shopee Open Platform."""

    @route(
        ['/omni/shopee/oauth/callback'],
        type='http',
        auth='user',
    )
    def shopee_oauth_callback(
        self,
        code: str = None,
        shop_id: str = None,
        state: str = None,
        **kw
    ):
        """Handle incoming OAuth callback from Shopee."""
        wizard = request.env['omni.shopee.auth.wizard'].search([('oauth_state', '=', state)], limit=1)
        store_id = wizard.store_id.id if wizard else None
        result = self._process_callback(request.env, store_id, code, shop_id, state)
        if isinstance(result, BadRequest):
            return result
        return self._redirect_to_wizard(result)

    def _process_callback(self, env, store_id: int, code: str = None, shop_id: str = None, state: str = None):
        if not state:
            _logger.warning("Shopee OAuth callback missing state parameter for store %s", store_id)
            return BadRequest('Missing state')

        if not store_id:
            _logger.warning("Shopee OAuth store %s not found or is not Shopee", store_id)
            return BadRequest('Store not found')

        store = env['omni.store'].browse(store_id).exists().filtered(
            lambda x: x.channel == 'shopee'
        )
        if not store:
            _logger.warning("Shopee OAuth store %s not found or is not Shopee", store_id)
            return BadRequest('Store not found')

        wizard = env['omni.shopee.auth.wizard'].search([
            ('store_id', '=', store_id),
            ('oauth_state', '=', state),
        ], limit=1)
        if not wizard:
            _logger.warning("Shopee OAuth state is invalid for store %s", store_id)
            return BadRequest('Invalid or expired state')

        if not wizard.oauth_state_created_at or (fields.Datetime.now() - wizard.oauth_state_created_at > STATE_MAX_AGE):
            _logger.warning("Shopee OAuth state has expired for store %s", store_id)
            wizard.write({'oauth_state': False, 'oauth_state_created_at': False})
            return BadRequest('Invalid or expired state')

        # Atomically claim the state before calling external endpoints
        claimed = False
        try:
            with env.cr.savepoint():
                env.cr.execute(
                    """
                    SELECT id FROM omni_shopee_auth_wizard
                    WHERE id = %s AND oauth_state = %s
                    FOR UPDATE NOWAIT
                    """,
                    (wizard.id, state),
                )
                if env.cr.fetchone():
                    env.cr.execute(
                        """
                        UPDATE omni_shopee_auth_wizard
                        SET oauth_state = NULL, oauth_state_created_at = NULL
                        WHERE id = %s
                        """,
                        (wizard.id,),
                    )
                    claimed = True
        except (psycopg2.errors.LockNotAvailable, psycopg2.OperationalError):
            claimed = False

        if not claimed:
            _logger.warning("Shopee OAuth state is invalid for store %s", store_id)
            return BadRequest('Invalid or expired state')

        wizard.invalidate_recordset(['oauth_state', 'oauth_state_created_at'])

        if not code:
            wizard.write({
                'access_granted': False,
                'error_message': 'Shopee did not return an authorization code.',
                'error_traceback': False,
            })
            return wizard

        try:
            partner_key = wizard.partner_key or store._omni_adapter_settings().get('partner_key')
            if not partner_key:
                raise UserError(env._('Partner Key is missing'))

            endpoint_key = wizard.api_endpoint or 'production_singapore'
            base_api = const.API_PATHS.get(endpoint_key, const.API_PATHS['production_singapore'])
            path = const.API_OPERATIONS_MAPPING['get_token']['url_path']
            timestamp = int(time.time())

            base_string = f'{wizard.partner_id}{path}{timestamp}'
            sign = hmac.new(
                partner_key.encode('utf-8'),
                base_string.encode('utf-8'),
                hashlib.sha256,
            ).hexdigest()

            token_url = f'{base_api}{path}'
            params = {
                'partner_id': int(wizard.partner_id),
                'timestamp': timestamp,
                'sign': sign,
            }
            body = {
                'code': code,
                'partner_id': int(wizard.partner_id),
            }
            if shop_id:
                body['shop_id'] = int(shop_id)

            resp = requests.post(token_url, params=params, json=body, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            if data.get('error'):
                error_code = data.get('error')
                request_id = data.get('request_id')
                raise ShopeeAPIError('get_token', error_code, '', request_id=request_id)

            res_data = data.get('response') or data
            access_token = res_data['access_token']
            refresh_token = res_data.get('refresh_token')
            expire_in = res_data.get('expire_in', 14400)

            wizard.key = access_token
            wizard.refresh_token = refresh_token
            if shop_id:
                wizard.shop_id = str(shop_id)
                existing_store = env['omni.store'].sudo().search([
                    ('id', '!=', store_id),
                    ('shopee_shop_id', '=', str(shop_id)),
                ], limit=1)
                if existing_store:
                    raise UserError(env._(
                        'Shop ID %(shop_id)s is already connected to store %(store)s.',
                        shop_id=shop_id,
                        store=existing_store.name,
                    ))

            # Smoke test shop info
            wizard._build_and_test_client_from_wizard()

            # Record expiration
            exp_date_str = fields.Datetime.to_string(fields.Datetime.now() + timedelta(seconds=expire_in))
            wizard._store_tokens({
                'key': access_token,
                'refresh_token': refresh_token,
                'access_token_expiration_date': exp_date_str,
            })
            wizard.write({
                'key': False,
                'refresh_token': False,
            })

        except Exception as ex:  # pylint: disable=broad-exception-caught
            if isinstance(ex, ShopeeAPIError):
                err_msg = str(ex)
            elif isinstance(ex, requests.exceptions.RequestException):
                err_msg = type(ex).__name__
            elif isinstance(ex, UserError):
                err_msg = str(ex)
            else:
                err_msg = type(ex).__name__

            _logger.error("Shopee OAuth token exchange failed for store %s: %s", store_id, err_msg)
            safe_trace = f"{type(ex).__name__}: {err_msg}"
            wizard.write({
                'access_granted': False,
                'error_message': err_msg,
                'error_traceback': safe_trace,
            })
            return wizard

        wizard.write({
            'access_granted': True,
            'error_message': False,
            'error_traceback': False,
        })
        wizard.save_credentials()
        _logger.info(
            "Shopee OAuth token exchange successful for store %s, shop %s",
            store_id,
            wizard.shop_name,
        )
        return wizard

    def _redirect_to_wizard(self, wizard):
        return request.redirect(
            f'/odoo/action-omni_shopee.action_omni_shopee_auth_wizard/{wizard.id}'
        )
