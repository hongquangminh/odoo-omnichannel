# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member
"""Create return sequences through Odoo's existing company initialization hook."""
from odoo import api, models


class ResCompany(models.Model):
    """Give existing and newly created companies separate return counters."""

    _inherit = "res.company"

    @api.model
    def _omni_ensure_return_sequences(self):
        sequences = self.env["ir.sequence"]
        # Installation initializes every existing company; normal company creation passes only its new records.
        companies = self or self.search([])  # pylint: disable=no-search-all
        existing_company_ids = set(sequences.search([
            ("code", "=", "omni.sale.return"), ("company_id", "in", companies.ids),
        ]).mapped("company_id").ids)
        for company in companies:
            if company.id not in existing_company_ids:
                sequences.create({
                    "name": "Return Orders", "code": "omni.sale.return", "prefix": "RT/%(year)s/",
                    "padding": 5, "company_id": company.id,
                })

    def _create_per_company_sequences(self):
        result = super()._create_per_company_sequences()
        self._omni_ensure_return_sequences()
        return result
