# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,abstract-method,redefined-outer-name,too-many-locals
"""Shopee OAuth authentication wizard."""

import hashlib
import hmac
import secrets
import time
from urllib.parse import urlencode

import requests
from odoo import api, fields, models
from odoo.exceptions import UserError
from .. import const


class OmniShopeeAuthWizard(models.TransientModel):
    """Wizard to guide users through OAuth authorization for a Shopee store."""

    _name = 'omni.shopee.auth.wizard'
    _description = 'Shopee Store Authorization Wizard'
    _check_company_auto = True

    store_id = fields.Many2one(
        'omni.store',
        required=True,
        check_company=True,
        ondelete='cascade',
    )
    company_id = fields.Many2one(
        'res.company',
        related='store_id.company_id',
        store=True,
        readonly=True,
    )
    partner_id = fields.Char(string='Partner ID', groups='omni_core.group_omni_manager')
    partner_key = fields.Char(groups='omni_core.group_omni_manager')
    api_endpoint = fields.Selection(
        selection=[
            ('production_singapore', 'Shopee Production (Vietnam / Global)'),
            ('production_china', 'Shopee Production (China)'),
            ('production_brazil', 'Shopee Production (Brazil)'),
            ('test', 'Shopee Sandbox / Testing'),
            ('test_china', 'Shopee Sandbox (China)'),
        ],
        string='API Endpoint',
        default='production_singapore',
        required=True,
    )
    shop_id = fields.Char(string='Shopee Shop ID', groups='omni_core.group_omni_manager')
    shop_name = fields.Char(string='Shopee Shop Name', groups='omni_core.group_omni_manager')
    key = fields.Char(string='Access Token', groups='omni_core.group_omni_manager')
    refresh_token = fields.Char(groups='omni_core.group_omni_manager')
    access_granted = fields.Boolean(default=False)
    oauth_state = fields.Char(string='OAuth State', copy=False)
    oauth_state_created_at = fields.Datetime(string='OAuth State Issued At', copy=False)
    error_message = fields.Text(readonly=True)
    error_traceback = fields.Text(readonly=True)
    redirect_uri = fields.Char(compute='_compute_oauth_fields')
    authorize_url = fields.Char(compute='_compute_oauth_fields')

    @api.model
    def default_get(self, fields):
        res = super().default_get(fields)
        store_id = res.get('store_id') or self.env.context.get('default_store_id')
        if store_id:
            store = self.env['omni.store'].browse(store_id).exists()
            if store:
                res['store_id'] = store.id
                if store.shopee_partner_id:
                    res['partner_id'] = store.shopee_partner_id
                    if store.shopee_endpoint:
                        res['api_endpoint'] = store.shopee_endpoint
                else:
                    # Auto-suggest partner_id and endpoint from another store in same company
                    other = self.env['omni.store'].search([
                        ('channel', '=', 'shopee'),
                        ('company_id', '=', store.company_id.id),
                        ('id', '!=', store.id),
                        ('shopee_partner_id', '!=', False),
                    ], limit=1)
                    if other:
                        res['partner_id'] = other.shopee_partner_id
                        res['api_endpoint'] = other.shopee_endpoint or 'production_singapore'
                    elif store.shopee_endpoint:
                        res['api_endpoint'] = store.shopee_endpoint
                if store.shopee_shop_id:
                    res['shop_id'] = store.shopee_shop_id
                if store.shopee_shop_name:
                    res['shop_name'] = store.shopee_shop_name

        # Partner key is NEVER populated in defaults
        res.pop('partner_key', None)
        return res

    @api.depends('partner_id', 'partner_key', 'api_endpoint', 'oauth_state', 'store_id')
    def _compute_oauth_fields(self):
        base_url = (self.env['ir.config_parameter'].sudo().get_str('web.base.url') or '').rstrip('/')
        for rec in self:
            rec.redirect_uri = f'{base_url}/omni/shopee/oauth/callback'
            partner_key = rec.partner_key
            if not partner_key and rec.store_id:
                partner_key = rec.store_id._omni_adapter_settings().get('partner_key')

            if not rec.partner_id or not partner_key or not rec.oauth_state:
                rec.authorize_url = False
                continue

            endpoint_key = rec.api_endpoint or 'production_singapore'
            base_api = const.API_PATHS.get(endpoint_key, const.API_PATHS['production_singapore'])
            path = const.API_OPERATIONS_MAPPING['auth_partner']['url_path']
            timestamp = int(time.time())

            base_string = f'{rec.partner_id}{path}{timestamp}'
            sign = hmac.new(
                partner_key.encode('utf-8'),
                base_string.encode('utf-8'),
                hashlib.sha256,
            ).hexdigest()

            redirect_with_state = f'{rec.redirect_uri}?state={rec.oauth_state}'
            params = {
                'partner_id': rec.partner_id,
                'timestamp': timestamp,
                'sign': sign,
                'redirect': redirect_with_state,
            }
            rec.authorize_url = f'{base_api}{path}?{urlencode(params)}'

    def start_oauth(self):
        """Generate state and return act_url to redirect user to Shopee OAuth."""
        self.ensure_one()
        partner_key = self.partner_key or (self.store_id and self.store_id._omni_adapter_settings().get('partner_key'))
        if not self.partner_id or not partner_key:
            raise UserError(self.env._('Enter a Partner ID and Partner Key before starting authentication.'))

        self.oauth_state = secrets.token_urlsafe(32)
        self.oauth_state_created_at = fields.Datetime.now()
        return {
            'type': 'ir.actions.act_url',
            'url': self.authorize_url,
            'target': 'self',
        }

    def _build_and_test_client_from_wizard(self):
        self.ensure_one()
        if not self.key:
            raise UserError(self.env._('Access token is missing. Please connect to Shopee first.'))
        if not self.shop_id:
            raise UserError(self.env._('Shopee Shop ID is missing. Please connect to Shopee first.'))

        partner_key = self.partner_key or (self.store_id and self.store_id._omni_adapter_settings().get('partner_key'))
        if not partner_key:
            raise UserError(self.env._('Partner Key is missing.'))

        endpoint_key = self.api_endpoint or 'production_singapore'
        base_api = const.API_PATHS.get(endpoint_key, const.API_PATHS['production_singapore'])
        path = const.API_OPERATIONS_MAPPING['get_shop_info']['url_path']
        timestamp = int(time.time())

        base_string = f'{self.partner_id}{path}{timestamp}{self.key}{self.shop_id or ""}'
        sign = hmac.new(
            partner_key.encode('utf-8'),
            base_string.encode('utf-8'),
            hashlib.sha256,
        ).hexdigest()

        url = f'{base_api}{path}'
        params = {
            'partner_id': int(self.partner_id),
            'timestamp': timestamp,
            'access_token': self.key,
            'shop_id': int(self.shop_id) if self.shop_id else False,
            'sign': sign,
        }

        try:
            response = requests.get(url, params=params, timeout=15)
            response.raise_for_status()
        except requests.exceptions.RequestException as ex:
            raise UserError(self.env._('Shopee API connection error: %s', type(ex).__name__)) from None

        data = response.json()
        if data.get('error'):
            error_code = data.get('error')
            request_id = data.get('request_id')
            req_part = f' (request_id={request_id})' if request_id else ''
            raise UserError(self.env._('Shopee returned error: %s', f'{error_code}{req_part}'))

        shop_info = data.get('response') or data
        if not shop_info.get('shop_name'):
            raise UserError(self.env._('Shopee did not return shop information for this connection.'))

        self.shop_name = shop_info.get('shop_name')
        if self.store_id:
            self.store_id._shopee_record_shop_auth(shop_info.get('expire_time'), user=self.create_uid)
        return True

    def save_credentials(self):
        """Save credentials and tokens from wizard to the store record."""
        self.ensure_one()
        store = self.store_id
        vals = {}
        if self.partner_id:
            vals['shopee_partner_id'] = self.partner_id
        if self.partner_key:
            vals['shopee_partner_key'] = self.partner_key
        if self.api_endpoint:
            vals['shopee_endpoint'] = self.api_endpoint
        if self.shop_id:
            vals['shopee_shop_id'] = self.shop_id
        if self.shop_name:
            vals['shopee_shop_name'] = self.shop_name

        if vals:
            store.write(vals)

        return self.close_form()

    def _store_tokens(self, values):
        with self.store_id._shopee_token_session() as token_rec:
            token_rec._write_tokens(values)

    def close_form(self):
        """Return an action to navigate back to the store form."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'omni.store',
            'res_id': self.store_id.id,
            'views': [(False, 'form')],
            'view_mode': 'form',
            'target': 'current',
        }

    def reset_credentials(self):
        """Clear wizard fields and reset store credentials and tokens."""
        self.ensure_one()
        self.write({
            'partner_key': False,
            'key': False,
            'refresh_token': False,
            'shop_id': False,
            'shop_name': False,
            'access_granted': False,
            'error_message': False,
            'error_traceback': False,
        })
        self._store_tokens(dict.fromkeys(const.TOKEN_SETTING_KEYS, False))
        self.store_id.write({
            'shopee_partner_key': False,
            'shopee_shop_id': False,
            'shopee_shop_name': False,
        })
        return self.store_id.action_shopee_authorize()
