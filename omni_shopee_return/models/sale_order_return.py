# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Minimum return order identity for the Odoo valuation gate."""
from odoo import api, fields, models
from odoo.exceptions import ValidationError
from odoo.fields import Command


class SaleOrder(models.Model):
    """Link a negative order to the original sale."""

    _inherit = "sale.order"

    omni_is_return = fields.Boolean(string="Return Order", default=False, copy=False)
    omni_return_origin_id = fields.Many2one(
        "sale.order", string="Original Order", check_company=True, index=True, copy=False,
    )
    omni_return_order_ids = fields.One2many("sale.order", "omni_return_origin_id", string="Return Orders")
    omni_return_order_count = fields.Integer(compute="_compute_omni_return_order_count")
    omni_return_reason_id = fields.Many2one("omni.return.reason", string="Return Reason")

    @api.depends("omni_return_order_ids")
    def _compute_omni_return_order_count(self):
        for order in self:
            order.omni_return_order_count = len(order.omni_return_order_ids)

    @api.model_create_multi
    def create(self, vals_list):
        prepared = []
        for values in vals_list:
            values = dict(values)
            if values.get("omni_is_return"):
                origin = self.browse(values.get("omni_return_origin_id"))
                if not origin:
                    raise ValidationError(self.env._("A return order requires an original order."))
                for name in ("partner_id", "company_id", "currency_id", "pricelist_id", "team_id"):
                    values.setdefault(name, origin[name].id)
                company = self.env["res.company"].browse(values["company_id"])
                values["name"] = self.env["ir.sequence"].with_company(company).next_by_code("omni.sale.return")
                if not values["name"]:
                    raise ValidationError(self.env._("Configure the return order sequence for this company."))
            prepared.append(values)
        return super().create(prepared)

    def write(self, vals):
        if "omni_is_return" in vals and any(
            order.state == "sale" and order.omni_is_return != vals["omni_is_return"] for order in self
        ):
            raise ValidationError(self.env._("The type of a confirmed order cannot be changed."))
        return super().write(vals)

    @api.constrains("omni_is_return", "omni_return_origin_id", "order_line")
    def _check_omni_return_order(self):
        for order in self:
            if order.omni_is_return and not order.omni_return_origin_id:
                raise ValidationError(self.env._("A return order requires an original order."))
            seen = {order.id}
            origin = order.omni_return_origin_id
            while origin:
                if origin.id in seen:
                    raise ValidationError(self.env._("Original orders cannot form a cycle."))
                seen.add(origin.id)
                origin = origin.omni_return_origin_id
            order.order_line._check_omni_return_line()

    def action_confirm(self):
        """Check all return lines together before confirming any order."""
        self.order_line._check_omni_return_line()
        self.order_line._omni_validate_return_quantity_limit()
        return super().action_confirm()

    def _omni_auto_confirm_failed_activity(self, return_sn, error):
        """Schedule the generic confirmation-error activity after an auto-confirm failure."""
        self.ensure_one()
        self.activity_schedule(
            'mail.mail_activity_data_todo',
            summary=self.env._('Shopee Return Confirmation Error: %s', return_sn),
            note=self.env._(
                'Automatic confirmation failed: %s. Please check and confirm manually.', error,
            ),
            user_id=self.user_id.id or self.env.user.id
        )

    def _omni_return_origin_invoice(self):
        """Select the source set first, then rank posted invoices within that set."""
        self.ensure_one()
        source = self.order_line.omni_origin_line_id.invoice_lines.move_id.filtered(
            lambda move: move.move_type == "out_invoice" and move.state != "cancel"
            and move.company_id == self.company_id
        )
        if not source:
            source = self.omni_return_origin_id.invoice_ids.filtered(
                lambda move: move.move_type == "out_invoice" and move.state != "cancel"
                and move.company_id == self.company_id
            )
        return source.filtered(lambda move: move.state == "posted")[:1] or source[:1]

    def _create_invoices(self, final=False, grouped=False):
        if len(self) > 1 and any(self.mapped("omni_is_return")):
            # Each return must retain its own original invoice, even when the user invoices a batch.
            invoices = self.env["account.move"]
            for order in self:
                invoices |= order._create_invoices(final=final, grouped=grouped)
            return invoices
        invoices = super()._create_invoices(final=final, grouped=grouped)
        for invoice in invoices.filtered(lambda move: move.move_type == "out_refund"):
            orders = invoice.invoice_line_ids.sale_line_ids.order_id.filtered("omni_is_return")
            origins = orders.mapped(lambda order: order._omni_return_origin_invoice())
            if len(origins) == 1:
                invoice.omni_return_origin_invoice_id = origins
                if origins.state == "posted":
                    orders._omni_return_copy_origin_taxes(invoice, origins)
        return invoices

    def _omni_return_copy_origin_taxes(self, refund, source):
        """Use the posted invoice's taxes even if the return's date or taxes have changed."""
        source_lines = source.invoice_line_ids.filtered(lambda line: line.display_type == "product")
        for line in refund.invoice_line_ids.filtered(lambda line: line.display_type == "product"):
            sale_lines = line.sale_line_ids.omni_origin_line_id
            if sale_lines:
                matching = source_lines.filtered(lambda item, target=sale_lines: item.sale_line_ids & target)[:1]
                if matching and line.tax_ids != matching.tax_ids:
                    line.tax_ids = [Command.set(matching.tax_ids.ids)]

    def action_view_omni_return_orders(self):
        """Open the return orders linked to this sale."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window", "name": self.env._("Return Orders"), "res_model": "sale.order",
            "view_mode": "list,form", "domain": [("id", "in", self.omni_return_order_ids.ids)],
        }

    def action_view_omni_return_origin(self):
        """Open the original sale order."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window", "name": self.env._("Original Order"), "res_model": "sale.order",
            "view_mode": "form", "res_id": self.omni_return_origin_id.id,
        }
