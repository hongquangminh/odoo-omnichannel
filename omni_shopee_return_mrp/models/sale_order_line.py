# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Kit return guard: hold a kit return before procurement when its recipe cannot be honoured."""
from odoo import models
from odoo.exceptions import UserError


class SaleOrderLine(models.Model):
    """Hold a kit return line before procurement when its stored recipe cannot be honoured."""

    _inherit = "sale.order.line"

    def _omni_is_kit_return_line(self):
        """True when the return line's origin is a kit by history, even after its BoM is gone."""
        self.ensure_one()
        origin = self.omni_origin_line_id
        if not origin:
            return False
        if origin.omni_kit_recipe or origin.omni_kit_recipe_mixed:
            return True
        if origin.move_ids.filtered(lambda move: move.bom_line_id):
            return True
        company = origin.company_id or self.order_id.company_id
        bom = self.env["mrp.bom"].with_company(company)._bom_find(
            origin.product_id, company_id=company.id, bom_type="phantom",
        )[origin.product_id]
        return bool(bom)

    def _omni_returnable_basis(self):
        """Cap a kit return on the floored historical delivered count, in the current line UoM."""
        self.ensure_one()
        if not self.omni_kit_recipe:
            return super()._omni_returnable_basis()
        kit_uom = self.env["uom.uom"].browse(self.omni_kit_recipe["kit_uom_id"])
        delivered = self._omni_kit_delivered_count()
        return kit_uom._compute_quantity(delivered, self.product_uom_id, round=False)

    def _omni_kit_required(self):
        """Components this return line needs back: the stored recipe, never the current BoM."""
        self.ensure_one()
        recipe = self.omni_origin_line_id.omni_kit_recipe
        kit_uom = self.env["uom.uom"].browse(recipe["kit_uom_id"])
        kit_qty = self.product_uom_id._compute_quantity(abs(self.product_uom_qty), kit_uom, round=False)
        return {int(pid): data["qty"] * kit_qty for pid, data in recipe["components"].items()}

    def _omni_kit_received(self):
        """Components this return line alone has received from the customer, in the stored component UoM."""
        self.ensure_one()
        components = self.omni_origin_line_id.omni_kit_recipe["components"]
        received = {}
        for move in self.move_ids.filtered(lambda item: item.state == "done" and item.location_id.usage == "customer"):
            stored = components.get(str(move.product_id.id))
            if stored:
                component_uom = self.env["uom.uom"].browse(stored["uom_id"])
                quantity = move.uom_id._compute_quantity(move.quantity, component_uom, round=False)
                received[move.product_id.id] = received.get(move.product_id.id, 0.0) + quantity
        return received

    def _omni_kit_return_hold_reason(self):
        """Reason to hold this kit return before procurement, or False when it can proceed."""
        self.ensure_one()
        if not self._omni_is_kit_return_line():
            return False
        origin = self.omni_origin_line_id
        if not origin.omni_kit_recipe:
            return self.env._("The returned kit has no recorded kit recipe; reconcile the return manually.")
        if origin.omni_kit_recipe_mixed:
            return self.env._("The returned kit was mixed over several deliveries; reconcile the return manually.")
        kit_uom = self.env["uom.uom"].browse(origin.omni_kit_recipe["kit_uom_id"])
        kit_qty = self.product_uom_id._compute_quantity(abs(self.product_uom_qty), kit_uom, round=False)
        if not origin._omni_kit_recipe_matches(origin._omni_kit_current_recipe(kit_qty=kit_qty)):
            return self.env._("The current kit recipe differs from the recorded recipe; reconcile the return manually.")
        if origin.move_ids.filtered(
            lambda move: move.state == "done"
            and move.location_id.usage == "customer"
            and move.sale_line_id == origin
        ):
            return self.env._(
                "A return receipt was already created outside Omnichannel; "
                "reconcile the Shopee return manually."
            )
        return False

    def _action_launch_stock_rule(self, *, previous_product_uom_qty=False):
        for line in self:
            if not line.order_id.omni_is_return or not line.order_id._shopee_goods_expected():
                continue
            reason = line._omni_kit_return_hold_reason()
            if reason:
                raise UserError(reason)
        return super()._action_launch_stock_rule(previous_product_uom_qty=previous_product_uom_qty)
