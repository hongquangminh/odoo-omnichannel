# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Omnichannel extensions for sale.order and sale.order.line."""
from odoo import fields, models
from odoo.exceptions import UserError

OMNI_PAYMENT_TYPES = [
    ("cod", "COD"),
    ("online", "Online / Prepaid"),
    ("unknown", "Unknown"),
]


class SaleOrder(models.Model):
    """Extend sale.order with omnichannel store, external ref, and error tracking."""

    _inherit = "sale.order"

    omni_store_id = fields.Many2one(
        "omni.store",
        string="Omnichannel Store",
        index=True,
        ondelete="set null",
        check_company=True,
        copy=False,
    )
    omni_external_ref = fields.Char(
        string="External Order Ref",
        index=True,
        copy=False,
    )
    omni_payment_method = fields.Char(
        string="Channel Payment Method",
        copy=False,
    )
    # No default on purpose: False is "not classified" (non-omnichannel order, or not parsed/backfilled yet),
    # while "unknown" is a classification a channel parser assigns explicitly.
    omni_payment_type = fields.Selection(
        OMNI_PAYMENT_TYPES,
        string="Payment Type",
        index=True,
        copy=False,
    )
    omni_state_error = fields.Text(
        string="Channel State Error",
        copy=False,
    )

    def action_omni_view_input_record(self):
        """Open the imported channel data visible to the caller for this order."""
        self.ensure_one()
        record = self.env["omni.input.record"].search([("order_id", "=", self.id)], limit=1)
        if not record:
            raise UserError(self.env._("No imported channel data is linked to this order."))
        # pylint: disable-next=protected-access
        action = self.env["ir.actions.act_window"]._for_xml_id("omni_core.action_omni_input_record")
        action.update(res_id=record.id, view_mode="form", views=[(False, "form")], context={})
        return action


class SaleOrderLine(models.Model):
    """Extend sale.order.line with external line identifier."""

    _inherit = "sale.order.line"

    omni_external_id = fields.Char(
        string="External Line ID",
        index=True,
        copy=False,
    )
