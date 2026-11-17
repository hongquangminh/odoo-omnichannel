# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Stock quant hook feeding the omnichannel inventory change log."""
from odoo import api, models


class StockQuant(models.Model):
    """Log every quantity or reservation change so the dispatcher can push it within minutes."""

    _inherit = "stock.quant"

    @api.model_create_multi
    def create(self, vals_list):
        quants = super().create(vals_list)
        self.env["omni.inventory.change"]._omni_log(quants.product_id.ids)
        return quants

    def write(self, vals):
        res = super().write(vals)
        if "quantity" in vals or "reserved_quantity" in vals:
            self.env["omni.inventory.change"]._omni_log(self.product_id.ids)
        return res
