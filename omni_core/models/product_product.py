# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Product variant extensions for omnichannel pricing."""

from odoo import api, fields, models


class ProductProduct(models.Model):
    """Extend product.product with channel variant extra price computation."""

    _inherit = "product.product"

    omni_variant_extra_price = fields.Float(
        digits="Product Price",
        default=0.0,
        help="Extra price applied to this variant from e-commerce channel listings.",
    )

    @api.depends("omni_variant_extra_price")
    def _compute_product_price_extra(self):
        res = super()._compute_product_price_extra()
        for product in self:
            product.price_extra += product.omni_variant_extra_price
        return res
