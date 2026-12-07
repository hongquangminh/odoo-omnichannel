# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,abstract-method,redefined-outer-name
"""Authorize Shopee stores using a Channel Account."""

import secrets
import time
from urllib.parse import urlencode

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from .. import const
from ..shopee_api import ShopeeAPIClient


class OmniShopeeAuthWizard(models.TransientModel):
    """Select the credentials used for a new connection or a renewal."""

    _name = 'omni.shopee.auth.wizard'
    _description = 'Shopee Authentication Wizard'
    _check_company_auto = True
    _transient_max_hours = 1

    company_id = fields.Many2one('res.company', default=lambda self: self.env.company,
                                 required=True, readonly=True)
    channel = fields.Selection([('shopee', 'Shopee')], default='shopee', required=True, readonly=True)
    store_id = fields.Many2one('omni.store', ondelete='cascade', check_company=True, readonly=True)
    channel_account_id = fields.Many2one(
        'omni.channel.account', check_company=True,
        domain="[('channel', '=', channel), ('company_id', '=', company_id), ('active', '=', True)]",
    )
    access_granted = fields.Boolean(default=False, readonly=True)
    oauth_state = fields.Char(string='OAuth State', copy=False, readonly=True, index=True)
    oauth_state_created_at = fields.Datetime(string='OAuth State Issued At', copy=False, readonly=True)
    error_message = fields.Text(readonly=True)
    redirect_uri = fields.Char(compute='_compute_redirect_uri')

    @api.model
    def default_get(self, fields):
        defaults = super().default_get(fields)
        if 'channel_account_id' in fields and not defaults.get('channel_account_id'):
            defaults['channel_account_id'] = self.env['omni.channel.account'].search([
                ('channel', '=', 'shopee'), ('company_id', '=', self.env.company.id),
                ('active', '=', True),
            ], order='id', limit=1).id
        return defaults

    @api.constrains('store_id', 'channel_account_id', 'company_id')
    def _check_shopee_selection(self):
        for wizard in self:
            if wizard.company_id != self.env.company or any(
                record and (record.channel != 'shopee' or record.company_id != wizard.company_id)
                for record in (wizard.store_id, wizard.channel_account_id)
            ):
                raise ValidationError(self.env._('Select a Shopee store and account from the current company.'))

    def write(self, vals):
        if vals.keys() & {'channel_account_id', 'company_id', 'store_id'}:
            vals = dict(vals, oauth_state=False, oauth_state_created_at=False)
        return super().write(vals)

    def _compute_redirect_uri(self):
        base_url = self.env['ir.config_parameter'].sudo().get_str('web.base.url') or ''
        self.redirect_uri = f"{base_url.rstrip('/')}/omni/shopee/oauth/callback"

    def _oauth_client(self):
        self.ensure_one()
        self._check_shopee_selection()
        account = self.channel_account_id
        key = account._get_partner_key() if account else ''
        if (
            not account or not key or not (account.partner_id or '').isascii() or not account.partner_id.isdecimal()
            or account.api_endpoint not in account._valid_api_endpoints()
        ):
            raise UserError(self.env._(
                'Select an active Channel Account with valid Partner ID, Partner Key, and API Endpoint '
                'before starting authorization.'
            ))
        return ShopeeAPIClient({
            'api_endpoint': account.api_endpoint, 'partner_id': account.partner_id, 'partner_key': key,
        })

    def start_oauth(self):
        """Sign the Shopee authorization URL and bind a fresh state to this wizard."""
        self.ensure_one()
        self.check_access('write')
        client = self._oauth_client()
        now = fields.Datetime.now()
        state = secrets.token_urlsafe(32)
        self.write({
            'oauth_state': state, 'oauth_state_created_at': now, 'access_granted': False, 'error_message': False,
        })
        path = const.API_OPERATIONS_MAPPING['auth_partner']['url_path']
        timestamp = int(time.time())
        params = {
            'partner_id': client.get_settings_value('partner_id'),
            'timestamp': timestamp,
            'sign': client._generate_sign(path, timestamp),
            'redirect': f'{self.redirect_uri}?state={state}',
        }
        return {'type': 'ir.actions.act_url', 'url': f'{client._get_base_url()}{path}?{urlencode(params)}',
                'target': 'self'}

    def action_new_account(self):
        """Open the quick-create form in the current authorization flow."""
        self.ensure_one()
        self.check_access('write')
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._('New Account'),
            'res_model': 'omni.channel.account',
            'views': [(self.env.ref('omni_shopee.view_channel_account_quick_create').id, 'form')],
            'target': 'new',
            'context': {'default_channel': self.channel, 'default_company_id': self.company_id.id,
                        'default_api_endpoint': 'production_singapore', 'shopee_auth_wizard_id': self.id},
        }

    def _reopen(self):
        action = self.env['ir.actions.actions']._for_xml_id('omni_shopee.action_omni_shopee_auth_wizard')
        return dict(action, res_id=self.id)

    def close_form(self):
        """Return to the Store, or close a wizard started without one."""
        self.ensure_one()
        self.check_access('read')
        if not self.store_id:
            return {'type': 'ir.actions.act_window_close'}
        return {
            'type': 'ir.actions.act_window', 'res_model': 'omni.store', 'res_id': self.store_id.id,
            'views': [(False, 'form')], 'target': 'current',
        }

    def reset_credentials(self):
        """Disconnect the Store and clear its token without editing Account credentials."""
        self.ensure_one()
        self.check_access('write')
        store = self.store_id
        self._check_shopee_selection()
        store.check_access('write')
        store._shopee_clear_oauth()
        self.write({
            'access_granted': False, 'error_message': False, 'oauth_state': False, 'oauth_state_created_at': False,
        })
        return self._reopen()
