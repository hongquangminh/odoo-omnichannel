# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-module-docstring,missing-class-docstring
# pylint: disable=missing-function-docstring
# pylint: disable=consider-merging-classes-inherited
from odoo import api, fields, models


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    omni_shopee_return_sn = fields.Char(
        string='Shopee Return SN',
        index=True,
        copy=False,
        help='Shopee Return Serial Number',
    )
    omni_shopee_return_solution = fields.Selection(
        [
            ('RETURN_AND_REFUND', 'Return & Refund'),
            ('REFUND_ONLY', 'Refund Only'),
        ],
        string='Shopee Return Solution',
        copy=False,
    )
    omni_shopee_return_status = fields.Char(
        string='Shopee Return Status',
        copy=False,
    )
    omni_shopee_refund_paid = fields.Boolean(
        string='Shopee Refund Reported',
        readonly=True,
        copy=False,
        help='Set once Shopee has reported REFUND_PAID for this return; never cleared, so a later CLOSED keeps it.',
    )
    omni_shopee_return_refund_type = fields.Char(
        string='Shopee Refund Type',
        copy=False,
        help='RRBOC: refunded before the order completed (deducted from the escrow); '
             'RRAOC: refunded after it (taken back from the wallet).',
    )
    omni_shopee_reverse_logistics_status = fields.Char(
        string='Shopee Return Shipping Status',
        copy=False,
        help='Whether the goods really come back (LOGISTICS_DELIVERY_DONE) or not (LOGISTICS_REQUEST_CANCELED).',
    )
    omni_shopee_refund_amount = fields.Monetary(
        string='Shopee Refund Amount',
        copy=False,
        currency_field='currency_id',
    )
    omni_shopee_return_dest_location_id = fields.Many2one(
        'stock.location',
        check_company=True,
        string='Shopee Return Destination Location',
        copy=False,
        domain=[('usage', '=', 'internal')],
        help='Destination location for returned goods from Shopee',
    )

    def _get_message_create_valid_field_names(self):
        """Allow the refund warning marker in the standard message creation API."""
        return super()._get_message_create_valid_field_names() | {'omni_shopee_refund_key'}

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('omni_shopee_return_status') == 'REFUND_PAID':
                vals['omni_shopee_refund_paid'] = True
        return super().create(vals_list)

    def write(self, vals):
        if vals.get('omni_shopee_return_status') == 'REFUND_PAID':
            vals = {**vals, 'omni_shopee_refund_paid': True}
        return super().write(vals)

    _shopee_return_sn_unique = models.Constraint(
        'unique(omni_shopee_return_sn, company_id)',
        'Shopee Return SN must be unique per company!',
    )
