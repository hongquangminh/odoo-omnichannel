# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Hold customer invoices for accountant review of Shopee order differences."""

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from .sale_order import TAX_REVIEW_REASONS


class AccountMove(models.Model):
    """Expose the accountant's approval on the draft and enforce the hold at posting."""

    _inherit = 'account.move'

    omni_tax_review_needed = fields.Boolean(compute='_compute_omni_tax_review_needed', string='VAT Review Needed')
    omni_tax_review_resolution = fields.Selection(TAX_REVIEW_REASONS, string='Price Difference Reason', copy=False)

    def _omni_orders_pending_tax_review(self):
        invoices = self.filtered(lambda move: move.move_type == 'out_invoice')
        # sudo: accountants may lack sale.order read ACL; inspect only linked tax-review flags.
        return invoices.sudo().invoice_line_ids.sale_line_ids.order_id.filtered('omni_tax_review_needed')

    @api.depends('move_type', 'invoice_line_ids.sale_line_ids.order_id.omni_tax_review_needed')
    def _compute_omni_tax_review_needed(self):
        for move in self:
            move.omni_tax_review_needed = bool(move._omni_orders_pending_tax_review())

    def _post(self, soft=True):
        if self._omni_orders_pending_tax_review():
            raise UserError(self.env._('An accountant must review the Shopee price difference before posting.'))
        return super()._post(soft=soft)

    def action_omni_approve_tax_and_post(self):
        """Clear the hold and post in one transaction with the accountant's identity."""
        self.ensure_one()
        if not self.env.user.has_group('account.group_account_user'):
            raise AccessError(self.env._('Only accountants can approve a Shopee price difference.'))
        self.check_access('write')
        orders = self._omni_orders_pending_tax_review().filtered(lambda order: order.company_id == self.company_id)
        if self.state != 'draft' or not orders:
            raise UserError(self.env._('Select a draft invoice that is waiting for VAT review.'))
        reason = self.omni_tax_review_resolution
        if not reason:
            raise UserError(self.env._('Select a reason for the Shopee price difference before approving.'))
        untaxed = self.invoice_line_ids.filtered(lambda line: not line.tax_ids)
        # sudo: accountants may lack sale.order.line read ACL; inspect only tax allocation type.
        if any(line.omni_tax_alloc_type == 'price_difference' for line in untaxed.sudo().sale_line_ids):
            raise UserError(self.env._('Set the applicable tax on each price adjustment line before approving.'))

        with self.env.cr.savepoint():
            orders.write({
                'omni_tax_review_needed': False,
                'omni_tax_review_reason': reason,
                'omni_tax_review_user_id': self.env.uid,
                'omni_tax_review_date': fields.Datetime.now(),
            })
            result = self.action_post()
            if self.state != 'posted':
                raise UserError(self.env._('The invoice must be posted to complete the VAT review.'))
            # The accountant may lack permission to complete activities assigned to other users.
            self.env['mail.activity'].sudo().search([
                ('res_model', '=', 'sale.order'),
                ('res_id', 'in', orders.ids),
                ('active', '=', True),
                '|',
                ('omni_alert_key', '=', 'shopee_tax_review'),
                ('omni_alert_key', '=like', r'shopee\_tax\_review:%'),
            ]).action_done()
        return result
