# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-locals,too-many-return-statements,abstract-method
"""Shopee picking fulfillment, tracking export, and AWB document generation."""
import time

from odoo import api, fields, models
from odoo.exceptions import UserError


class StockPicking(models.Model):
    """Extend stock.picking with Shopee shipment actions and AWB document management."""

    _inherit = 'stock.picking'

    omni_shopee_is_picking = fields.Boolean(
        compute='_compute_omni_shopee_is_picking',
        store=False,
        string='Is Shopee Picking',
    )
    omni_shopee_label_status = fields.Selection(
        string='Shopee Label Status',
        selection=[
            ('not available', 'Not Available'),
            ('processing', 'Processing'),
            ('ready', 'Ready'),
            ('stored', 'Stored'),
            ('failed', 'Failed'),
        ],
        default='not available',
        readonly=True,
        copy=False,
    )
    omni_shopee_awb_attachment_id = fields.Many2one(
        'ir.attachment',
        string='Shopee AWB PDF',
        check_company=True,
        readonly=True,
        copy=False,
    )
    omni_shopee_fulfillment_type = fields.Selection(
        related='sale_id.omni_shopee_fulfillment_type',
        readonly=True,
    )

    @property
    def is_shopee_picking(self):
        """Compatibility property for Shopee picking check."""
        return self.omni_shopee_is_picking

    @property
    def shopee_label_status(self):
        """Compatibility property for Shopee label status."""
        return self.omni_shopee_label_status

    @shopee_label_status.setter
    def shopee_label_status(self, value):
        self.omni_shopee_label_status = value

    @property
    def shopee_awb_attachment_id(self):
        """Compatibility property for Shopee AWB attachment."""
        return self.omni_shopee_awb_attachment_id

    @shopee_awb_attachment_id.setter
    def shopee_awb_attachment_id(self, value):
        self.omni_shopee_awb_attachment_id = value

    @property
    def shopee_fulfillment_type(self):
        """Compatibility property for Shopee fulfillment type."""
        return self.omni_shopee_fulfillment_type

    @api.depends('sale_id.omni_store_id')
    def _compute_omni_shopee_is_picking(self):
        for picking in self:
            store = picking.sale_id.omni_store_id
            picking.omni_shopee_is_picking = bool(store and store.channel == 'shopee')

    @api.model_create_multi
    def create(self, vals_list):
        pickings = super().create(vals_list)
        for picking in pickings:
            # a return receipt brings goods back: the delivery's tracking number is not its reference
            if (
                picking.omni_shopee_is_picking
                and picking.picking_type_code != 'incoming'
                and picking.sale_id.omni_shopee_tracking_ref
                and not picking.carrier_tracking_ref
            ):
                picking.carrier_tracking_ref = picking.sale_id.omni_shopee_tracking_ref
        return pickings

    def action_shopee_ship_order(self):
        """Arrange shipment for this picking via Shopee export tracking."""
        self.ensure_one()
        if not self.omni_shopee_is_picking:
            raise UserError(self.env._('This action is only available for Shopee orders.'))
        if self.picking_type_code == 'incoming':
            raise UserError(self.env._('Cannot arrange shipment for return receipts.'))
        if self.state not in ('assigned', 'done'):
            raise UserError(self.env._('Shipment can only be arranged when picking is Ready or Done.'))
        if self.carrier_tracking_ref:
            raise UserError(self.env._('Shipment has already been arranged for this picking.'))
        if self.sale_id.omni_shopee_fulfillment_type == 'fbs':
            raise UserError(self.env._('FBS orders are fulfilled by Shopee SBS and cannot be arranged manually.'))

        store = self.sale_id.omni_store_id
        store._shopee_export_tracking(self)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': self.env._('Shopee Shipment Arranged'),
                'message': self.env._(
                    'Tracking number %(tracking)s has been assigned.',
                    tracking=self.carrier_tracking_ref or '',
                ),
                'type': 'success',
                'sticky': False,
            },
        }

    def action_shopee_print_awb(self):
        """Generate or retrieve Shopee Airway Bill (AWB) document for this picking."""
        self.ensure_one()
        if not self.omni_shopee_is_picking:
            raise UserError(self.env._('This action is only available for Shopee orders.'))
        if not self.carrier_tracking_ref:
            raise UserError(self.env._('Please arrange shipment first before printing AWB.'))

        # Fast path: cached attachment
        if self.omni_shopee_label_status == 'stored' and self.omni_shopee_awb_attachment_id:
            return {
                'type': 'ir.actions.act_url',
                'url': f'/web/content/{self.omni_shopee_awb_attachment_id.id}?download=true',
                'target': 'new',
            }

        store = self.sale_id.omni_store_id
        adapter = store._omni_get_adapter()
        order_sn = (
            self.sale_id._omni_to_external(store)
            or self.sale_id.omni_external_ref
            or self.sale_id.client_order_ref
        )

        # Step 1: Create document if not in processing or ready
        if self.omni_shopee_label_status not in ('processing', 'ready'):
            res = adapter.create_shipping_document(order_sn, self.carrier_tracking_ref)
            result_list = (res.get('result_list') or [{}]) if isinstance(res, dict) else [{}]
            first_res = result_list[0]
            if first_res.get('fail_error'):
                self.omni_shopee_label_status = 'failed'
                return {
                    'type': 'ir.actions.client',
                    'tag': 'display_notification',
                    'params': {
                        'title': self.env._('Shopee AWB Creation Failed'),
                        'message': self.env._(
                            'Failed to generate AWB for order %(order)s: %(message)s',
                            order=order_sn,
                            message=first_res.get('fail_message') or '',
                        ),
                        'type': 'danger',
                        'sticky': True,
                    },
                }
            self.omni_shopee_label_status = 'processing'

        # Step 2: Poll document result if processing
        if self.omni_shopee_label_status == 'processing':
            is_ready = False
            for _attempt in range(5):
                poll_res = adapter.get_shipping_document_result(order_sn)
                poll_list = (poll_res.get('result_list') or [{}]) if isinstance(poll_res, dict) else [{}]
                doc_status = poll_list[0].get('status')
                if doc_status == 'READY':
                    is_ready = True
                    self.omni_shopee_label_status = 'ready'
                    break
                if doc_status == 'FAILED':
                    self.omni_shopee_label_status = 'failed'
                    return {
                        'type': 'ir.actions.client',
                        'tag': 'display_notification',
                        'params': {
                            'title': self.env._('Shopee AWB Processing Failed'),
                            'message': self.env._(
                                'Shopee document generation failed for order %(order)s.',
                                order=order_sn,
                            ),
                            'type': 'danger',
                            'sticky': True,
                        },
                    }
                time.sleep(1)

            if not is_ready:
                self.omni_shopee_label_status = 'processing'
                return {
                    'type': 'ir.actions.client',
                    'tag': 'display_notification',
                    'params': {
                        'title': self.env._('AWB Document Processing'),
                        'message': self.env._(
                            'Shopee is still processing the Airway Bill for %(order)s. '
                            'Please click "Print Shopee AWB" again in a few moments.',
                            order=order_sn,
                        ),
                        'type': 'warning',
                        'sticky': False,
                    },
                }

        # Step 3: Download document when ready
        pdf_bytes = adapter.download_shipping_document(order_sn)
        attachment_name = f"Shopee_AWB_{order_sn}.pdf"
        attachment = self.env['ir.attachment'].create({
            'name': attachment_name,
            'raw': pdf_bytes,
            'res_model': 'stock.picking',
            'res_id': self.id,
            'mimetype': 'application/pdf',
            'company_id': self.company_id.id,
        })
        self.omni_shopee_awb_attachment_id = attachment.id
        self.omni_shopee_label_status = 'stored'
        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'new',
        }

    def action_shopee_regenerate_awb(self):
        """Delete cached AWB document and trigger fresh generation."""
        self.ensure_one()
        if self.omni_shopee_awb_attachment_id:
            self.omni_shopee_awb_attachment_id.unlink()
        self.omni_shopee_awb_attachment_id = False
        self.omni_shopee_label_status = 'not available'
        return self.action_shopee_print_awb()
