# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Phantom BoM changes invalidate omnichannel kit inventory."""

from odoo import api, models


class MrpBom(models.Model):
    """Log kit products when phantom BoMs or their metadata change."""

    _inherit = "mrp.bom"

    def _omni_phantom_kit_variants(self):
        """Products of every phantom BoM here: the header variant, else all template variants."""
        kits = self.env["product.product"]
        for bom in self.filtered(lambda record: record.type == "phantom"):
            kits |= bom.product_id or bom.product_tmpl_id.product_variant_ids
        return kits

    @api.model
    def _omni_log_phantom_kits(self, kits):
        if kits:
            self.env["omni.inventory.change"]._omni_log(kits.ids, bom_changed=True)

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        kits = records._omni_phantom_kit_variants()
        self._omni_log_phantom_kits(kits)
        return records

    def write(self, vals):
        kits_before = self._omni_phantom_kit_variants()
        res = super().write(vals)
        kits_after = self._omni_phantom_kit_variants()
        self._omni_log_phantom_kits(kits_before | kits_after)
        return res

    def unlink(self):
        kits = self._omni_phantom_kit_variants()
        res = super().unlink()
        self._omni_log_phantom_kits(kits)
        return res
