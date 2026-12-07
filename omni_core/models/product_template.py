# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Uniqueness for active, company-specific default product templates."""
from odoo import models


class ProductTemplate(models.Model):
    """Reserve each Omnichannel default product code once per company."""

    _inherit = "product.template"

    _omni_default_product_code_uniq = models.UniqueIndex(
        "(company_id, default_code) WHERE active IS TRUE AND default_code IN "
        "('OMNI_FALLBACK','OMNI_DISCOUNT','OMNI_SHIPPING')"
    )
