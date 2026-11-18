# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Phantom BoM changes invalidate omnichannel kit inventory."""

from odoo import api, models


class MrpBom(models.Model):
    """Log kit products when phantom BoMs or their metadata change."""

    _inherit = "mrp.bom"

    def _omni_phantom_kit_variants(self):
        """Products represented by this BoM header."""
        self.ensure_one()
        if self.product_id:
            return self.product_id
        return self.product_tmpl_id.product_variant_ids

    @api.model
    def _omni_log_phantom_kits(self, kits):
        if kits:
            self.env["omni.inventory.change"]._omni_log(kits.ids, bom_changed=True)

    def _omni_phantom_kit_ids_from_boms(self, boms):
        kits = self.env["product.product"]
        for bom in boms.filtered(lambda record: record.type == "phantom"):
            kits |= bom._omni_phantom_kit_variants()
        return kits

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        kits = records._omni_phantom_kit_ids_from_boms(records)
        self._omni_log_phantom_kits(kits)
        return records

    def write(self, vals):
        kits_before = self._omni_phantom_kit_ids_from_boms(self)
        res = super().write(vals)
        kits_after = self._omni_phantom_kit_ids_from_boms(self)
        self._omni_log_phantom_kits(kits_before | kits_after)
        return res

    def unlink(self):
        kits = self._omni_phantom_kit_ids_from_boms(self)
        res = super().unlink()
        self._omni_log_phantom_kits(kits)
        return res
