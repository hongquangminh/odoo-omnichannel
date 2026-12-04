# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,import-error,no-name-in-module,protected-access
"""Undiscounted sales subtotal for the Shopee P&L SQL view."""
from odoo import api, fields, models


class SaleOrderLine(models.Model):
    """Keep the untaxed list subtotal available to the report."""

    _inherit = 'sale.order.line'

    omni_pnl_list_subtotal = fields.Monetary(compute='_compute_omni_pnl_list_subtotal', store=True)

    @api.depends('price_subtotal', 'discount', 'price_unit', 'product_uom_qty', 'tax_ids',
                 'order_id.document_tax_mode', 'currency_id', 'company_id')
    def _compute_omni_pnl_list_subtotal(self):
        taxes = self.env['account.tax']
        for line in self:
            if not line.discount:
                line.omni_pnl_list_subtotal = line.price_subtotal
                continue
            company = line.company_id or self.env.company
            base_line = line._prepare_base_line_for_taxes_computation(discount=0.0)
            taxes._add_tax_details_in_base_line(base_line, company)
            taxes._round_base_lines_tax_details([base_line], company)
            line.omni_pnl_list_subtotal = base_line['tax_details']['total_excluded_currency']
