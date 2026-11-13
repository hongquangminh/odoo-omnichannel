# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Create return sequences through Odoo's existing company initialization hook."""
from odoo import api, models


class ResCompany(models.Model):
    """Give existing and newly created companies separate return counters."""

    _inherit = "res.company"

    @api.model
    def _omni_ensure_return_sequences(self):
        sequences = self.env["ir.sequence"]
        # Installation initializes every existing company; normal company creation passes only its new records.
        for company in self or self.search([]):  # pylint: disable=no-search-all
            if not sequences.search_count([
                ("code", "=", "omni.sale.return"), ("company_id", "=", company.id),
            ]):
                sequences.create({
                    "name": "Return Orders", "code": "omni.sale.return", "prefix": "RT/%(year)s/",
                    "padding": 5, "company_id": company.id,
                })

    def _create_per_company_sequences(self):
        result = super()._create_per_company_sequences()
        self._omni_ensure_return_sequences()
        return result
