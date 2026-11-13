# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Original invoice reference without Odoo's automatic reversal behavior."""
from odoo import fields, models


class AccountMove(models.Model):
    """Keep the original invoice reference on return credit notes."""

    _inherit = "account.move"

    omni_return_origin_invoice_id = fields.Many2one(
        "account.move", string="Original Return Invoice", readonly=True, copy=False, check_company=True,
    )
