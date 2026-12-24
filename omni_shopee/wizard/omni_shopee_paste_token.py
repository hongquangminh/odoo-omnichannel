# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Import a test token from a Store in debug mode."""

from datetime import timedelta

import requests

from odoo import fields, models
from odoo.exceptions import UserError

from ..exceptions import ShopeeAPIError


class OmniShopeePasteToken(models.TransientModel):
    """Replace a Shopee Store token after optional API verification."""

    _name = 'omni.shopee.paste.token'
    _description = 'Paste Shopee Access Token'
    _check_company_auto = True

    store_id = fields.Many2one('omni.store', required=True, readonly=True, check_company=True, ondelete='cascade')
    company_id = fields.Many2one(related='store_id.company_id', compute_sudo=False)
    store_shop_id = fields.Char(related='store_id.shopee_shop_id', compute_sudo=False)
    shopee_shop_id = fields.Char(string='Shopee Shop ID', required=True)
    access_token = fields.Char(required=True)
    refresh_token = fields.Char()
    expires_in_hours = fields.Integer(default=4, required=True)
    verify_with_shopee = fields.Boolean(string='Verify with Shopee API', default=True)

    def action_save(self):
        """Validate the token before writing Shop details or credentials."""
        self.ensure_one()
        self.check_access('write')
        store = self.store_id
        store._check_shopee_uat_access()
        if self.env.context.get('shopee_data_agreed') is not True:
            raise UserError(self.env._('Review and agree to data sharing before connecting to Shopee.'))
        client = store.channel_account_id._shopee_authorization_client()
        access_token = (self.access_token or '').strip()
        if not access_token:
            raise UserError(self.env._('Enter a Shopee access token.'))
        shop_id = (self.shopee_shop_id or '').lstrip('0')
        if not shop_id.isascii() or not shop_id.isdecimal():
            raise UserError(self.env._('Enter a valid Shopee Shop ID.'))
        if store.shopee_shop_id and shop_id != store.shopee_shop_id:
            raise UserError(self.env._('Enter the Shopee Shop ID already linked to this store.'))
        if store._shopee_shop_id_taken(shop_id):
            raise UserError(self.env._('This Shopee shop is already connected to another store.'))
        if self.expires_in_hours <= 0:
            raise UserError(self.env._('Enter a positive access token lifetime in hours.'))
        try:
            expiry = fields.Datetime.now() + timedelta(hours=self.expires_in_hours)
        except OverflowError:
            raise UserError(self.env._('The access token lifetime is too long.')) from None

        store._shopee_lock_oauth_tokens()
        info = {}
        if self.verify_with_shopee:
            client._load_tokens({'key': access_token, 'shop_id': shop_id})
            try:
                info = client._shopee_request_once('get_shop_info')
                if not isinstance(info, dict) or not isinstance(info.get('shop_name'), str) or not info['shop_name']:
                    raise ValueError()
                if info.get('expire_time'):
                    store._shopee_record_shop_auth(info['expire_time'])
            except (ShopeeAPIError, UserError, requests.exceptions.RequestException,
                    AttributeError, TypeError, ValueError, OverflowError, OSError):
                raise UserError(self.env._('Shopee could not verify this access token and shop.')) from None

        shop_name = info.get('shop_name') or store.shopee_shop_name or self.env._(
            'Shopee Shop #%(shop_id)s', shop_id=shop_id,
        )
        store.write({'shopee_shop_id': shop_id, 'shopee_shop_name': shop_name})
        token_vals = {'key': access_token, 'token_expire_datetime': expiry}
        refresh_token = (self.refresh_token or '').strip()
        if refresh_token:
            token_vals['refresh_token'] = refresh_token
        store._shopee_store_tokens(token_vals)
        self.unlink()
        return {'type': 'ir.actions.act_window_close'}
