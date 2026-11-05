# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,duplicate-code
"""Shopee OAuth token storage model."""

from odoo import fields, models


class OmniShopeeToken(models.Model):
    """Stores OAuth access and refresh tokens for a Shopee store."""

    _name = 'omni.shopee.token'
    _description = 'Shopee Store OAuth Tokens'
    _check_company_auto = True

    store_id = fields.Many2one(
        'omni.store',
        required=True,
        ondelete='cascade',
        index=True,
        check_company=True,
    )
    company_id = fields.Many2one(
        'res.company',
        related='store_id.company_id',
        store=True,
        readonly=True,
    )
    access_token = fields.Char()
    refresh_token = fields.Char()
    token_expire_datetime = fields.Datetime()

    _store_id_uniq = models.Constraint(
        'UNIQUE (store_id)',
        'Store token must be unique.',
    )

    def get_settings_value(self, key: str):
        """Retrieve token setting by legacy framework key name."""
        self.ensure_one()
        if key == 'key':
            return self.access_token or ''
        if key == 'refresh_token':
            return self.refresh_token or ''
        if key == 'access_token_expiration_date':
            return fields.Datetime.to_string(self.token_expire_datetime) if self.token_expire_datetime else ''
        return False

    def set_settings_value(self, key: str, value):
        """Update token setting by legacy framework key name."""
        self.ensure_one()
        if key == 'key':
            self.write({'access_token': value or False})
        elif key == 'refresh_token':
            self.write({'refresh_token': value or False})
        elif key == 'access_token_expiration_date':
            dt = fields.Datetime.from_string(value) if value else False
            self.write({'token_expire_datetime': dt})
