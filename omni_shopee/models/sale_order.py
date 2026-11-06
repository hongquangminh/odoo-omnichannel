# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,abstract-method
"""Shopee channel extension on sale.order."""

from odoo import fields, models


class SaleOrder(models.Model):
    """Extend sale.order with Shopee fulfillment type, tracking ref, and status handling."""

    _inherit = 'sale.order'

    omni_shopee_fulfillment_type = fields.Selection(
        string='Shopee Fulfillment Type',
        selection=[
            ('fbm', 'Fulfillment by Merchant'),
            ('fbs', 'Fulfillment by Shopee'),
            ('hybrid', 'Fulfillment by Cross Border Seller'),
        ],
        default='fbm',
        readonly=True,
        copy=False,
        help='Determined by Shopee fulfillment_flag on order import.',
    )
    omni_shopee_tracking_ref = fields.Char(
        string='Shopee Tracking Reference',
        readonly=True,
        copy=False,
        help='Carrier tracking code retrieved from Shopee for FBS or pre-shipped orders.',
    )

    @property
    def shopee_fulfillment_type(self):
        """Compatibility property for Shopee fulfillment type."""
        return self.omni_shopee_fulfillment_type

    @shopee_fulfillment_type.setter
    def shopee_fulfillment_type(self, value):
        self.omni_shopee_fulfillment_type = value

    @property
    def shopee_tracking_ref(self):
        """Compatibility property for Shopee tracking ref."""
        return self.omni_shopee_tracking_ref

    @shopee_tracking_ref.setter
    def shopee_tracking_ref(self, value):
        self.omni_shopee_tracking_ref = value

    def _omni_handle_channel_status(self, code: str) -> bool | None:
        """Handle Shopee-specific order statuses (IN_CANCEL, CANCELLED)."""
        self.ensure_one()
        if self.omni_store_id.channel != 'shopee':
            return super()._omni_handle_channel_status(code)

        ordersn = (
            self.env.context.get('omni_external_ref')
            or self.omni_external_ref
            or self.client_order_ref
            or self.name
        )
        if code == 'IN_CANCEL':
            # Buyer cancellation request: seller can accept/reject, order stays open.
            summary = self.env._("Shopee Yêu Cầu Hủy: %(ordersn)s", ordersn=ordersn)
            already_notified = self.env['mail.activity'].search_count([
                ('res_model', '=', self._name),
                ('res_id', '=', self.id),
                ('summary', '=', summary),
            ])
            if not already_notified:
                self.env['mail.activity'].create({
                    'activity_type_id': self.env.ref('mail.mail_activity_data_todo').id,
                    'note': self.env._(
                        "Người mua yêu cầu hủy đơn %(ordersn)s trên Shopee. Vui lòng chấp nhận hoặc từ chối "
                        "trên Shopee Seller Center; đơn trong Odoo chỉ bị hủy khi Shopee xác nhận CANCELLED.",
                        ordersn=ordersn,
                    ),
                    'res_id': self.id,
                    'res_model_id': self.env['ir.model']._get_id(self._name),
                    'user_id': self.user_id.id or self.env.uid,
                    'summary': summary,
                })
            return True

        if code == 'CANCELLED':
            self.omni_store_id._shopee_safe_cancel(self, ordersn)
            return True

        return super()._omni_handle_channel_status(code)

    def _apply_values_from_external(self, external_data: dict):
        """Update order fields from external data dictionary."""
        self.ensure_one()
        vals = {}
        if 'shopee_fulfillment_type' in external_data:
            vals['omni_shopee_fulfillment_type'] = external_data['shopee_fulfillment_type']
        if 'shopee_tracking_ref' in external_data:
            vals['omni_shopee_tracking_ref'] = external_data['shopee_tracking_ref']
        if vals:
            self.write(vals)
        return self
