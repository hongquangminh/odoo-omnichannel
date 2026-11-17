# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,abstract-method
"""Shopee channel extension on sale.order."""

import logging

from odoo import fields, models
from odoo.fields import Command

_logger = logging.getLogger(__name__)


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
            summary = self.env._('Shopee Cancellation Request: %(ordersn)s', ordersn=ordersn)
            already_notified = self.env['mail.activity'].search_count([
                ('res_model', '=', self._name),
                ('res_id', '=', self.id),
                ('omni_alert_key', '=', 'shopee_cancellation_request'),
            ])
            if not already_notified:
                self.env['mail.activity'].create({
                    'activity_type_id': self.env.ref('mail.mail_activity_data_todo').id,
                    'note': self.env._(
                        'The buyer requested cancellation of order %(ordersn)s on Shopee. Accept or reject it in '
                        'Shopee Seller Center; the Odoo order is cancelled only when Shopee confirms CANCELLED.',
                        ordersn=ordersn,
                    ),
                    'res_id': self.id,
                    'res_model_id': self.env['ir.model']._get_id(self._name),
                    'user_id': self.user_id.id or self.env.uid,
                    'summary': summary,
                    'omni_alert_key': 'shopee_cancellation_request',
                })
            return True

        if code == 'CANCELLED':
            self.omni_store_id._shopee_safe_cancel(self, ordersn)
            return True

        return super()._omni_handle_channel_status(code)

    def _shopee_sync_fbs_tracking(self):
        """Fetch tracking number from Shopee for FBS order and apply to order and pickings."""
        self.ensure_one()
        store = self.omni_store_id
        if not store or store.channel != 'shopee':
            return False
        if self.omni_shopee_tracking_ref:
            store._shopee_apply_tracking(self, self.omni_shopee_tracking_ref, include_done=True)
            return self.omni_shopee_tracking_ref

        order_sn = self._omni_to_external(store) or self.omni_external_ref or self.client_order_ref
        if not order_sn:
            return False

        adapter = store._omni_get_adapter()
        track_res = adapter.get_tracking_number(order_sn)
        tracking_number = track_res.get('tracking_number') if isinstance(track_res, dict) else False
        if not tracking_number:
            _logger.info('Shopee FBS order %s has no tracking number yet; waiting for push code 4.', self.name)
            return False

        store._shopee_apply_tracking(self, tracking_number, include_done=True)
        return tracking_number

    def _omni_after_status_applied(self, code: str) -> None:
        """Sync FBS tracking when order reaches SHIPPED or COMPLETED status."""
        super()._omni_after_status_applied(code)
        if self.omni_store_id.channel != 'shopee':
            return
        if self.omni_shopee_fulfillment_type == 'fbs' and code in ('SHIPPED', 'COMPLETED'):
            self._shopee_sync_fbs_tracking()

    def set_delivery_line(self, carrier, amount):
        """Override to apply store shopee_sale_tax_id to delivery lines."""
        res = super().set_delivery_line(carrier, amount)
        for order in self:
            if order.omni_store_id.channel == 'shopee' and order.omni_store_id.shopee_sale_tax_id:
                delivery_lines = order.order_line.filtered('is_delivery')
                if delivery_lines:
                    delivery_lines.tax_ids = [Command.set(order.omni_store_id.shopee_sale_tax_id.ids)]
                    delivery_lines.price_unit = amount
        return res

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

        states = external_data.get('order_workflow_states') or []
        status = external_data.get('order_status') or (states[0] if states else False)
        if self.omni_shopee_fulfillment_type == 'fbs' and status in ('SHIPPED', 'COMPLETED'):
            self._shopee_sync_fbs_tracking()
        return self
