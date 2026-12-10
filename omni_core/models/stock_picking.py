# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Omnichannel order references on stock transfers."""
from odoo import fields, models


class StockPicking(models.Model):  # pylint: disable=abstract-method
    """Expose the external reference of the transfer's sale order."""

    _inherit = "stock.picking"

    omni_external_ref = fields.Char(
        related="sale_id.omni_external_ref",
        string="External Order Ref",
        readonly=True,
    )
