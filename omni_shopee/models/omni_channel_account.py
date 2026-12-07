# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member
"""Shopee channel account configuration."""

from odoo import fields, models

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
