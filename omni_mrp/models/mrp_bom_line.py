# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Phantom BoM line changes invalidate omnichannel kit inventory."""

from odoo import api, models


class MrpBomLine(models.Model):
    """Log parent kits when a phantom BoM line changes."""

    _inherit = "mrp.bom.line"

    def _omni_phantom_kit_products(self):
        kits = self.env["product.product"]
        for line in self:
            bom = line.bom_id
            if bom.type == "phantom":
                kits |= bom._omni_phantom_kit_variants()
        return kits

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        kits = records._omni_phantom_kit_products()
        self.env["mrp.bom"]._omni_log_phantom_kits(kits)
        return records

    def write(self, vals):
        kits_before = self._omni_phantom_kit_products()
        res = super().write(vals)
        kits_after = self._omni_phantom_kit_products()
        self.env["mrp.bom"]._omni_log_phantom_kits(kits_before | kits_after)
        return res

    def unlink(self):
        kits = self._omni_phantom_kit_products()
        res = super().unlink()
        self.env["mrp.bom"]._omni_log_phantom_kits(kits)
        return res
