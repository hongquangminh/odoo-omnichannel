# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Stable identity for refund warnings whose wording can change independently."""
from odoo import fields, models


class MailMessage(models.Model):
    """Retain each warned currency/amount without depending on the message body."""

    _inherit = 'mail.message'

    omni_shopee_refund_key = fields.Char(string='Shopee Refund Warning Key', index=True, copy=False)
