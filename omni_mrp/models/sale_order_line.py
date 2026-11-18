# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member
"""Company-scoped procurement for nested phantom kits."""

from odoo import models


class SaleOrderLine(models.Model):
    """Group stock rules by line company so nested kits explode under the right BoM."""

    _inherit = "sale.order.line"

    def _action_launch_stock_rule(self, *, previous_product_uom_qty=False):
        if len(self.company_id) <= 1:
            company = self.company_id or self.env.company
            lines = self.with_company(company).with_context(
                allowed_company_ids=[company.id],
                company_id=company.id,
            )
            return super(SaleOrderLine, lines)._action_launch_stock_rule(
                previous_product_uom_qty=previous_product_uom_qty,
            )
        result = False
        for company in self.company_id:
            company_id = company.id
            lines = self.filtered(
                lambda line, cid=company_id: line.company_id.id == cid,
            ).with_company(company)
            lines = lines.with_context(
                allowed_company_ids=[company.id],
                company_id=company.id,
            )
            part = super(SaleOrderLine, lines)._action_launch_stock_rule(
                previous_product_uom_qty=previous_product_uom_qty,
            )
            result = part or result
        return result
