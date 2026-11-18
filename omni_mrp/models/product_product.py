# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Kit products in omnichannel inventory export."""

from odoo import models


class ProductProduct(models.Model):
    """Extend inventory tracking and parent-kit expansion for phantom BoMs."""

    _inherit = "product.product"

    def _omni_is_inventory_tracked(self) -> bool:
        self.ensure_one()
        return super()._omni_is_inventory_tracked() or self.is_kits

    def _omni_inventory_affected_products(self):
        products = super()._omni_inventory_affected_products()
        if not self:
            return products
        company = self.env.company
        bom_line = self.env["mrp.bom.line"]
        found = set(products.ids)
        frontier = set(self.ids)
        visited = set()
        company_clause = [
            "|",
            ("bom_id.company_id", "=", False),
            ("bom_id.company_id", "=", company.id),
        ]
        while frontier:
            component_id = frontier.pop()
            if component_id in visited:
                continue
            visited.add(component_id)
            lines = bom_line.search([
                ("product_id", "=", component_id),
                ("bom_id.active", "=", True),
                ("bom_id.type", "=", "phantom"),
                *company_clause,
            ])
            for line in lines:
                for kit in line.bom_id._omni_phantom_kit_variants():
                    if kit.id not in found:
                        found.add(kit.id)
                        frontier.add(kit.id)
        return self.browse(found)
