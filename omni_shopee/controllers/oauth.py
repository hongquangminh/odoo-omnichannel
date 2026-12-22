# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-locals
"""Authorize one or more Shopee Stores from an authenticated callback."""

from datetime import timedelta
import logging
import time

import psycopg2.errors
import requests
from werkzeug.exceptions import BadRequest, Forbidden

from odoo import fields
from odoo.exceptions import UserError
from odoo.http import Controller, request, route

from .. import const

_logger = logging.getLogger(__name__)

STATE_MAX_AGE = timedelta(minutes=10)


class ShopeeOAuth(Controller):
    """Claim the wizard once, then exchange the code and link its authorized shops."""

    @route('/omni/shopee/oauth/callback', type='http', auth='user', methods=['GET'])
    def shopee_oauth_callback(self, code=None, shop_id=None, state=None, main_account_id=None, **_kw):
        """Restore the web client's selected company before handling the OAuth return."""
        env = request.env
        cids = request.httprequest.cookies.get('cids', '').split('-')
        if all(cid.isascii() and cid.isdecimal() for cid in cids):
            selected = [int(cid) for cid in cids]
            if set(selected) <= set(env.user.company_ids.ids):
                env = env(context=dict(env.context, allowed_company_ids=selected))
        result = self._process_callback(env, code=code, shop_id=shop_id, state=state, main_account_id=main_account_id)
        if isinstance(result, (BadRequest, Forbidden)):
            return result
        return request.redirect(result)

    def _process_callback(self, env, *, code=None, shop_id=None, state=None, main_account_id=None):
        if not env.user.has_group('omni_core.group_omni_manager'):
            return Forbidden(env._('Only Omnichannel Administrators can authorize stores.'))

        wizard = self._claim_wizard(env, state) if state else False
        if not wizard:
            return BadRequest(env._('Invalid or expired authorization state. Please restart the connection from Odoo.'))
        wizard_url = f'/odoo/action-omni_shopee.action_omni_shopee_auth_wizard/{wizard.id}'
        if not code:
            error = env._('Shopee did not return an authorization code. Authorization was cancelled or denied.')
        else:
            try:
                with env.cr.savepoint():
                    stores = self._authorize_shops(wizard, code, shop_id, main_account_id)
                    wizard.write({'access_granted': True, 'error_message': False})
                    if len(stores) == 1:
                        wizard.store_id = stores
                        return wizard_url
                    return f'/odoo/{wizard.channel_account_id.id}/action-omni_shopee.action_channel_account_stores'
            except UserError as exc:
                error = str(exc)
            except (requests.exceptions.RequestException, KeyError, ValueError, TypeError,
                    OverflowError, OSError, psycopg2.errors.UniqueViolation,
                    psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable) as exc:
                error = env._('Shopee authorization failed: %(error_detail)s', error_detail=type(exc).__name__)

        wizard.write({'error_message': error, 'access_granted': False})
        return wizard_url

    @staticmethod
    def _claim_wizard(env, state):
        wizards = env['omni.shopee.auth.wizard']
        company_id = env.company.id
        cutoff = fields.Datetime.now() - STATE_MAX_AGE
        wizard = wizards.search([
            ('oauth_state', '=', state), ('create_uid', '=', env.uid), ('company_id', '=', company_id),
            ('oauth_state_created_at', '>=', cutoff),
        ], limit=1)
        if wizard:
            try:
                with env.cr.savepoint():
                    env.cr.execute(
                        'SELECT id FROM omni_shopee_auth_wizard '
                        'WHERE id = %s AND oauth_state = %s AND create_uid = %s AND company_id = %s '
                        'AND oauth_state_created_at >= %s FOR UPDATE NOWAIT',
                        (wizard.id, state, env.uid, company_id, cutoff),
                    )
                    if env.cr.fetchone():
                        wizard.write({'oauth_state': False, 'oauth_state_created_at': False})
                        return wizard
            except (psycopg2.errors.LockNotAvailable, psycopg2.errors.SerializationFailure):
                return wizards.browse()
        return wizards.browse()

    def _authorize_shops(self, wizard, code, shop_id, main_account_id):
        env = wizard.env
        store = wizard.store_id
        account = wizard.channel_account_id
        client = wizard._oauth_client()
        env.cr.execute('SELECT id FROM omni_channel_account WHERE id = %s FOR SHARE NOWAIT', (account.id,))

        if main_account_id:
            main_account_id = self._shop_id(
                env, main_account_id, env._('Shopee did not return a valid main account identifier.'),
            )
        else:
            shop_id = self._shop_id(env, shop_id)
        body = {'code': code, 'partner_id': int(client.get_settings_value('partner_id'))}
        if main_account_id:
            body['main_account_id'] = int(main_account_id)
        else:
            body['shop_id'] = int(shop_id)
        token = self._request(env, client, 'get_token', body=body)
        if not isinstance(token.get('access_token'), str) or not token['access_token']:
            raise UserError(env._('Shopee did not return an access token.'))
        token_values = {
            'access_token': token['access_token'],
            'refresh_token': token.get('refresh_token'),
            'token_expire_datetime': fields.Datetime.now() + timedelta(seconds=int(token.get('expire_in', 14400))),
        }

        if main_account_id:
            shop_ids = token.get('shop_id_list')
            if not isinstance(shop_ids, list) or not shop_ids:
                raise UserError(env._('Shopee did not return any authorized shops.'))
            shop_ids = list(dict.fromkeys(self._shop_id(env, item) for item in shop_ids))
            if store:
                target_id = store.shopee_shop_id or (shop_ids[0] if len(shop_ids) == 1 else False)
                if target_id not in shop_ids:
                    raise UserError(env._('Shopee did not authorize the shop linked to this Store.'))
                shop_ids = [target_id]
        else:
            shop_ids = [shop_id]

        destinations = self._find_destinations(wizard, shop_ids)
        existing = env['omni.store'].union(destinations.values())
        existing._shopee_lock_oauth_tokens()
        stores = env['omni.store']
        for identifier in shop_ids:
            info = self._request(env, client, 'get_shop_info', shop=(identifier, token['access_token']))
            stores |= self._link_shop(wizard, destinations[identifier], identifier, info, token_values)
        return stores

    @staticmethod
    def _find_destinations(wizard, shop_ids):
        env = wizard.env
        stores = env['omni.store']
        # sudo: check cross-company/archived stores by shop_id to prevent duplicate OAuth bindings.
        existing = stores.sudo().with_context(active_test=False).search([('shopee_shop_id', 'in', shop_ids)])
        by_shop = {record.shopee_shop_id: record for record in existing}
        destinations = {}
        for identifier in shop_ids:
            record = by_shop.get(identifier, stores.browse())
            if record and record.company_id != wizard.company_id:
                _logger.warning('Shopee OAuth rejected a cross-company shop link (user=%s, company=%s, wizard=%s)',
                                env.uid, wizard.company_id.id, wizard.id)
                raise UserError(env._('This Shopee shop is already connected to another store (in another company).'))
            record = stores.browse(record.ids)
            if record and (record.channel != 'shopee' or (wizard.store_id and wizard.store_id != record)):
                raise UserError(env._(
                    'This Shopee shop (ID: %(shop_id)s) is already connected to another store: %(store_name)s.',
                    shop_id=identifier, store_name=record.name,
                ))
            if wizard.store_id.shopee_shop_id not in (False, identifier):
                raise UserError(env._('Shopee did not authorize the shop linked to this Store.'))
            destinations[identifier] = wizard.store_id or record
        return destinations

    @staticmethod
    def _link_shop(wizard, store, shop_id, info, tokens):
        env = wizard.env
        account = wizard.channel_account_id
        name = info.get('shop_name') or env._('Shopee Shop #%(shop_id)s', shop_id=shop_id)
        values = {'channel_account_id': account.id, 'shopee_shop_id': shop_id, 'shopee_shop_name': name}
        if store:
            old_account = store.channel_account_id
            store.write(values)
            if not wizard.store_id:
                store.message_post(body=env._(
                    'Shopee authorization linked by %(user)s at %(when)s UTC. Channel Account: %(old)s → %(new)s.',
                    user=env.user.name, when=fields.Datetime.now(),
                    old=old_account.display_name or env._('None'), new=account.display_name,
                ))
        else:
            store = env['omni.store'].create(dict(
                values, name=name, channel='shopee', company_id=wizard.company_id.id, state='draft',
            ))
        expire_time = info.get('expire_time')
        if not expire_time and store.shopee_auth_expire_datetime:
            store.shopee_auth_expire_datetime = False
        store._shopee_record_shop_auth(expire_time, user=env.user)
        store._shopee_store_tokens(tokens)
        return store

    @staticmethod
    def _shop_id(env, value, error=None):
        identifier = str(value or '')
        if not identifier.isascii() or not identifier.isdecimal() or not int(identifier):
            raise UserError(error or env._('Shopee did not return a valid shop identifier.'))
        return identifier

    @staticmethod
    def _request(env, client, operation, *, body=None, shop=None):
        shop_id, access_token = shop or (None, None)
        path = const.API_OPERATIONS_MAPPING[operation]['url_path']
        timestamp = int(time.time())
        params = {
            'partner_id': int(client.get_settings_value('partner_id')),
            'timestamp': timestamp,
            'sign': client._generate_sign(path, timestamp, access_token=access_token, shop_id=shop_id),
        }
        url = client._get_base_url() + path
        if body is None:
            params.update(shop_id=int(shop_id), access_token=access_token)
            response = requests.get(url, params=params, timeout=15)
        else:
            response = requests.post(url, params=params, json=body, timeout=15)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get('error'):
            raise UserError(env._('Shopee rejected the authorization request. Please restart the connection.'))
        result = payload.get('response') or payload
        if not isinstance(result, dict):
            raise UserError(env._('Shopee returned an invalid authorization response.'))
        return result
