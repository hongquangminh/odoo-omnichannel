# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Shopee channel account configuration."""

from odoo import fields, models
from odoo.exceptions import UserError


from ..shopee_api import ShopeeAPIClient
from .omni_store import SHOPEE_ENDPOINT_SELECTION


class OmniChannelAccount(models.Model):
    """Add Shopee and its API endpoints to the core channel account."""

    _inherit = 'omni.channel.account'

    channel = fields.Selection(
        selection_add=[('shopee', 'Shopee')],
        ondelete={'shopee': 'set default'},
    )
    api_endpoint = fields.Selection(
        selection_add=SHOPEE_ENDPOINT_SELECTION,
        ondelete=dict.fromkeys(dict(SHOPEE_ENDPOINT_SELECTION), 'set null'),
    )

    def _valid_api_endpoints(self):
        if self.channel == 'shopee':
            return dict(SHOPEE_ENDPOINT_SELECTION)
        return super()._valid_api_endpoints()

    def _shopee_authorization_client(self):
        key = self._get_partner_key() if self else ''
        if (
            not key or self.channel != 'shopee'
            or not (self.partner_id or '').isascii() or not self.partner_id.isdecimal()
            or self.api_endpoint not in self._valid_api_endpoints()
        ):
            raise UserError(self.env._(
                'Select an active Channel Account with valid Partner ID, Partner Key, and API Endpoint '
                'before starting authorization.'
            ))
        return ShopeeAPIClient({
            'api_endpoint': self.api_endpoint, 'partner_id': self.partner_id, 'partner_key': key,
        })

    def action_shopee_authorize_new_store(self):
        """Start a new Store authorization with this Account selected."""
        self.ensure_one()
        self.check_access('read')
        if self.channel != 'shopee' or self.company_id != self.env.company:
            raise UserError(self.env._('Select a Shopee account from the current company.'))
        action = self.env['ir.actions.actions']._for_xml_id('omni_shopee.action_omni_shopee_auth_wizard')
        return dict(action, context={'default_channel_account_id': self.id})

    def action_shopee_save_account(self):
        """Select the new Account and return to the wizard that launched quick creation."""
        self.ensure_one()
        self.check_access('read')
        wizard = self.env['omni.shopee.auth.wizard'].browse(self.env.context.get('shopee_auth_wizard_id')).exists()
        if not wizard:
            raise UserError(self.env._('Restart the Shopee authorization wizard.'))
        wizard.channel_account_id = self
        return wizard._reopen()

    def action_shopee_save_and_authorize(self):
        """Select the new Account and proceed to Shopee."""
        action = self.action_shopee_save_account()
        return self.env['omni.shopee.auth.wizard'].browse(action['res_id']).start_oauth()
