# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=no-member,protected-access,abstract-method
"""Minimum original-line linkage and returned quantity for the valuation gate."""
import logging

from odoo import api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class SaleOrderLine(models.Model):
    """Track confirmed return quantities against the original sale line."""

    _inherit = "sale.order.line"

    omni_origin_line_id = fields.Many2one(
        "sale.order.line", string="Original Order Line", check_company=True, index=True, copy=False,
    )
    omni_return_line_ids = fields.One2many("sale.order.line", "omni_origin_line_id", string="Return Lines")
    omni_qty_returned = fields.Float(string="Returned Quantity", compute="_compute_omni_qty_returned")
    omni_qty_returnable = fields.Float(string="Returnable Quantity", compute="_compute_omni_qty_returnable")

    @api.depends(
        "omni_return_line_ids.product_uom_qty", "omni_return_line_ids.state",
        "omni_return_line_ids.order_id.omni_is_return",
    )
    def _compute_omni_qty_returned(self):
        for line in self:
            line.omni_qty_returned = sum(
                abs(return_line.product_uom_qty)
                for return_line in line.omni_return_line_ids
                if return_line.state == "sale" and return_line.order_id.omni_is_return
            )

    @api.depends("qty_delivered", "omni_qty_returned")
    def _compute_omni_qty_returnable(self):
        for line in self:
            line.omni_qty_returnable = max(0, line.qty_delivered - line.omni_qty_returned)

    def _omni_skip_return_quantity_check(self):
        """Extension point for imported Shopee drafts; confirmation never skips validation."""
        self.ensure_one()
        return False

    @api.constrains("product_uom_qty", "product_id", "product_uom_id", "omni_origin_line_id", "order_id")
    def _check_omni_return_line(self):
        for line in self:
            if line.omni_origin_line_id and (
                line.product_id != line.omni_origin_line_id.product_id
                or line.product_uom_id != line.omni_origin_line_id.product_uom_id
            ):
                raise ValidationError(self.env._("The return product and unit must match the original line."))
            if line.order_id.omni_is_return and not line.display_type:
                if not line.omni_origin_line_id:
                    raise ValidationError(self.env._("Return product lines require an original order line."))
                if line.omni_origin_line_id.order_id != line.order_id.omni_return_origin_id:
                    raise ValidationError(self.env._("The original line must belong to the original order."))
                if line.product_uom_qty >= 0:
                    raise ValidationError(self.env._("Return lines require a negative quantity."))
                if not line._omni_skip_return_quantity_check():
                    line.order_id.order_line._omni_validate_return_quantity_limit()

    def _omni_validate_return_quantity_limit(self):
        """Aggregate selected lines and exclude their existing confirmed quantities."""
        lines = self.filtered(lambda line: line.order_id.omni_is_return and not line.display_type)
        for origin in lines.omni_origin_line_id:
            selected = lines.filtered(lambda line, origin=origin: line.omni_origin_line_id == origin)
            requested = sum(abs(line.product_uom_qty) for line in selected)
            returned = sum(
                abs(line.product_uom_qty) for line in origin.omni_return_line_ids - selected
                if line.state == "sale" and line.order_id.omni_is_return
            )
            available = max(0, origin.qty_delivered - returned)
            if origin.product_uom_id.compare(requested, available) > 0:
                raise ValidationError(self.env._(
                    "Delivered: %(delivered)s; already returned: %(returned)s; returnable: %(available)s.",
                    delivered=origin.qty_delivered, returned=returned, available=available,
                ))

    def _omni_origin_out_move_for_return(self, qty):
        """Choose the earliest delivered move with enough unreturned stock."""
        # shortcut: one return uses one delivery cost; split moves if mixed costs need exact allocation.
        self.ensure_one()
        candidates = self.omni_origin_line_id.move_ids.filtered(
            lambda move: move.state == "done" and move.is_out and move.location_dest_id.usage == "customer"
        ).sorted(lambda move: (move.date, move.id))
        remaining = []
        for move in candidates:
            returned = sum(
                returned_move.uom_id._compute_quantity(
                    returned_move.quantity if returned_move.state == "done" else returned_move.product_uom_qty,
                    self.product_uom_id,
                )
                for returned_move in move.returned_move_ids
                if returned_move.state != "cancel"
            )
            available = move.uom_id._compute_quantity(move.quantity, self.product_uom_id) - returned
            if self.product_uom_id.compare(available, qty) >= 0:
                return move
            if self.product_uom_id.compare(available, 0) > 0:
                remaining.append(move.id)
        return self.env["stock.move"].browse(remaining[:1])

    def _action_launch_stock_rule(self, *, previous_product_uom_qty=False):
        result = super()._action_launch_stock_rule(previous_product_uom_qty=previous_product_uom_qty)
        for line in self.filtered(lambda item: item.order_id.omni_is_return and item.omni_origin_line_id):
            moves = line.move_ids.filtered(
                lambda move: move.state not in ("done", "cancel") and not move.origin_returned_move_id
                and move.location_id.usage == "customer"
            )
            for move in moves.sorted("id"):
                qty = move.uom_id._compute_quantity(move.product_uom_qty, line.product_uom_id)
                origin = line._omni_origin_out_move_for_return(qty)
                if origin:
                    # The return belongs to its own sale line, which needs a negative delivered quantity.
                    move.write({"origin_returned_move_id": origin.id, "to_refund": True})
                else:
                    _logger.warning("Return stock move has no available delivered origin; using current cost.")
        return result
