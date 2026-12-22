# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,abstract-method
"""Shopee channel extension on sale.order."""

import logging

from odoo import api, fields, models
from odoo.exceptions import AccessError
from odoo.fields import Command

_logger = logging.getLogger(__name__)

TAX_REVIEW_REASONS = [
    ('rounding', 'Rounding'),
    ('discount', 'Discount'),
    ('unknown', 'Unknown'),
]
TAX_REVIEW_FIELDS = frozenset({
    'omni_tax_review_needed', 'omni_tax_difference', 'omni_tax_review_reason',
    'omni_tax_review_user_id', 'omni_tax_review_date',
})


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

    omni_tax_review_needed = fields.Boolean(
        string='VAT Review Needed',
        copy=False,
        readonly=True,
        index='btree_not_null',
        help='The order total differed from the Shopee total by more than the store tolerance: check the VAT '
             'mapping before posting.',
    )
    omni_tax_difference = fields.Monetary(string='Shopee Total Difference', copy=False, readonly=True)
    omni_tax_review_reason = fields.Selection(
        TAX_REVIEW_REASONS, string='Price Difference Reason', copy=False, readonly=True)
    omni_tax_review_user_id = fields.Many2one('res.users', string='VAT Reviewer', copy=False, readonly=True)
    omni_tax_review_date = fields.Datetime(string='VAT Reviewed At', copy=False, readonly=True)
    omni_tax_date = fields.Date(
        string='VAT Date',
        copy=False,
        readonly=True,
        help='Date the VAT rates of the lines were last resolved for (import date, then invoice date).',
    )

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            self._shopee_check_tax_review_fields(
                field for field in TAX_REVIEW_FIELDS if f'default_{field}' in self.env.context
            )
            for vals in vals_list:
                self._shopee_check_tax_review_fields(vals)
        return super().create(vals_list)

    def write(self, vals):
        if not self.env.su:
            self._shopee_check_tax_review_fields(vals)
        return super().write(vals)

    def _shopee_check_tax_review_fields(self, vals):
        if TAX_REVIEW_FIELDS.intersection(vals):
            raise AccessError(self.env._('Use the VAT review action on the draft invoice to approve a difference.'))

    def _omni_step_validate_invoice(self, draft_invoices):
        self.ensure_one()
        allowed = draft_invoices.filtered(lambda move: not move._omni_orders_pending_tax_review())
        if not allowed:
            return None
        return super()._omni_step_validate_invoice(allowed)

    def _shopee_difference_tax(self):
        """Return the shared tax only if all nonzero-quantity lines have that one included rate."""
        self.ensure_one()
        lines = self.order_line.filtered(
            lambda line: not line.display_type and line.product_uom_qty
            and line.omni_tax_alloc_type != 'price_difference')
        tax = lines.tax_ids
        if len(tax) == 1 and tax.price_include and all(line.tax_ids == tax for line in lines):
            return tax
        return self.env['account.tax']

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
        """Override to apply the Shopee VAT to delivery lines.

        A store with a single default tax keeps it on the whole fee. A multi-rate store uses its fixed shipping
        tax when set, otherwise splits the fee across the tax groups of the goods.
        """
        res = super().set_delivery_line(carrier, amount)
        for order in self:
            store = order.omni_store_id
            if store.channel != 'shopee':
                continue
            if store.shopee_multi_tax:
                order._shopee_apply_delivery_taxes(store, amount)
            elif store.shopee_sale_tax_id:
                delivery_lines = order.order_line.filtered('is_delivery')
                if delivery_lines:
                    delivery_lines.tax_ids = [Command.set(store.shopee_sale_tax_id.ids)]
                    delivery_lines.price_unit = amount
        return res

    def _shopee_goods_tax_bases(self, net_of_vouchers=True):
        """Net goods value per tax group (after item discounts), the basis of the voucher and shipping splits.

        Seller vouchers are deducted for the shipping split; the voucher split itself needs the value before them.
        """
        self.ensure_one()
        skipped = ('price_difference',) if net_of_vouchers else ('price_difference', 'voucher')
        return self.omni_store_id._shopee_tax_group_bases(
            (ln.tax_ids.ids, ln.price_unit * ln.product_uom_qty * (1 - ln.discount / 100.0))
            for ln in self.order_line
            if not ln.display_type and not ln.is_delivery and ln.omni_tax_alloc_type not in skipped
        )

    def _shopee_drop_lines(self, lines, *, allow_retax_write=False):
        """Remove lines that are no longer needed; on a confirmed order they are zeroed, Odoo forbids deleting them."""
        confirmed = lines.filtered(lambda ln: ln.state == 'sale')
        if confirmed:
            # sudo: opt-in retax write elevation (allow_retax_write) after caller read check on confirmed order.
            writable = confirmed.sudo() if allow_retax_write else confirmed
            writable.write({'product_uom_qty': 0.0, 'price_unit': 0.0, 'tax_ids': [Command.clear()]})
        leftovers = lines - confirmed
        # Retax write elevation is opt-in via allow_retax_write after caller read check.
        (leftovers.sudo() if allow_retax_write else leftovers).unlink()

    def _shopee_reallocate(self, lines, parts, *, allow_retax_write=False):
        """Write ``parts`` (create-values) onto ``lines``: reuse them in order, create the extra ones, drop the rest."""
        self.ensure_one()
        lines = lines.sorted('id')
        for index, vals in enumerate(parts):
            if index < len(lines):
                line = lines[index]
                updates = {key: val for key, val in vals.items() if key not in ('order_id', 'product_id')}
                # Writing an unchanged quantity can run procurement on a confirmed order.
                if updates.get('product_uom_qty') == line.product_uom_qty:
                    updates.pop('product_uom_qty')
                # sudo: opt-in retax write elevation (allow_retax_write) after caller read check.
                writable = line.sudo() if allow_retax_write else line
                writable.write(updates)
            elif lines:
                # sudo: opt-in retax write elevation (allow_retax_write) to copy split line on confirmed order.
                template = lines[0].sudo() if allow_retax_write else lines[0]
                template.copy(dict(vals, order_id=self.id))
            else:
                line_model = self.env['sale.order.line']
                if allow_retax_write:
                    # Retax write elevation is opt-in via allow_retax_write after caller read check.
                    line_model = line_model.sudo()
                line_model.create(dict(vals, order_id=self.id))
        self._shopee_drop_lines(lines[len(parts):], allow_retax_write=allow_retax_write)

    def _shopee_apply_delivery_taxes(self, store, amount, *, allow_retax_write=False):
        """Tax the delivery lines of a multi-rate store: fixed shipping tax, else one line per goods tax group."""
        self.ensure_one()
        lines = self.order_line.filtered('is_delivery')
        if not lines:
            return
        first = lines.sorted('id')[0]
        name = first.omni_tax_alloc_ref if first.omni_tax_alloc_type == 'shipping' else first.name
        base = {'name': name, 'product_uom_qty': 1.0, 'omni_tax_alloc_ref': name}
        if store.shopee_shipping_tax_id:
            tax_ids = [Command.set(store.shopee_shipping_tax_id.ids)]
            parts = [dict(base, price_unit=amount, tax_ids=tax_ids, omni_tax_alloc_type='shipping')]
        else:
            bases = self._shopee_goods_tax_bases()
            if not bases:
                tax_ids = [Command.set(store.shopee_sale_tax_id.ids)] if store.shopee_sale_tax_id \
                    else [Command.clear()]
                parts = [dict(base, price_unit=amount, tax_ids=tax_ids)]
            else:
                shares = store._shopee_split_amount(self.currency_id, amount, bases, capped=False)
                shares = [(group, share) for group, share in sorted(shares.items()) if share] or [(min(bases), 0.0)]
                parts = []
                for group, share in shares:
                    parts.append(dict(
                        base,
                        name=f'{name} ({store._shopee_group_label(group)})' if len(bases) > 1 else name,
                        price_unit=share,
                        tax_ids=[Command.set(list(group))] if group else [Command.clear()],
                        omni_tax_alloc_type='shipping',
                        omni_tax_alloc_base=bases[group],
                    ))
        self._shopee_reallocate(lines, parts, allow_retax_write=allow_retax_write)

    def _shopee_retax(self, tax_date=None, *, allow_retax_write=False):
        """Re-resolve the date-dependent VAT of the lines for ``tax_date`` (invoice date) and redo the splits.

        Without ``tax_date``, each order takes the date its own invoice gets (``_omni_invoice_date``).

        Only lines whose tax came from the category map or the store default depend on the date; external and
        product taxes are kept. Orders that are locked, cancelled or already invoiced are left alone.
        """
        self.check_access('read')
        for order in self:
            # sudo: invoicing/sales users may lack omni.store read ACL; read only multi-tax config.
            store = order.sudo().omni_store_id
            if store.channel != 'shopee' or not store.shopee_multi_tax:
                continue
            if order.state == 'cancel' or order.locked or any(order.order_line.mapped('qty_invoiced')):
                _logger.info('Shopee order %s not re-taxed: locked, cancelled or already invoiced.', order.name)
                continue
            order._shopee_retax_one(
                store, tax_date or order._omni_invoice_date(), allow_retax_write=allow_retax_write,
            )
        return True

    def _shopee_retax_one(self, store, tax_date, *, allow_retax_write=False):
        self.ensure_one()
        lines = self.order_line
        changed = False
        for line in lines.filtered(lambda ln: ln.omni_tax_source in ('category', 'default')):
            taxes, source = store._shopee_resolve_line_tax(line.product_id, [], tax_date)
            if taxes == line.tax_ids:
                continue
            changed = True
            # sudo: opt-in retax write elevation (allow_retax_write) after caller read check.
            writable = line.sudo() if allow_retax_write else line
            writable.write({'tax_ids': [Command.set(taxes.ids)], 'omni_tax_source': source})
            if line.omni_external_id:
                discounts = lines.filtered(
                    lambda ln, ext=f'{line.omni_external_id}-discount': ln.omni_external_id == ext
                )
                # sudo: opt-in retax write elevation (allow_retax_write) to align discount line taxes.
                writable = discounts.sudo() if allow_retax_write else discounts
                writable.tax_ids = taxes
        # Retax write elevation is opt-in via allow_retax_write after caller read check.
        order = self.sudo() if allow_retax_write else self
        order.omni_tax_date = tax_date
        if not changed:
            return
        self._shopee_resplit_vouchers(store, allow_retax_write=allow_retax_write)
        shipping = lines.filtered(lambda ln: ln.is_delivery and ln.omni_tax_alloc_type == 'shipping')
        if shipping:
            self._shopee_apply_delivery_taxes(
                store, sum(shipping.mapped('price_unit')), allow_retax_write=allow_retax_write,
            )
        differences = lines.filtered(lambda ln: ln.omni_tax_alloc_type == 'price_difference')
        if differences:
            # sudo: opt-in retax write elevation (allow_retax_write) to update price-difference line tax.
            writable = differences.sudo() if allow_retax_write else differences
            writable.tax_ids = self._shopee_difference_tax()
        order.message_post(body=self.env._('VAT rates re-resolved for %(date)s.', date=tax_date))

    def _shopee_resplit_vouchers(self, store, *, allow_retax_write=False):
        """Rebuild the order-level voucher lines on the tax groups the goods have now."""
        self.ensure_one()
        # Only re-split vouchers created via tax-group allocation; external-tax and non-split vouchers carry no ref.
        vouchers = self.order_line.filtered(
            lambda ln: ln.omni_tax_alloc_type == 'voucher' and ln.omni_tax_alloc_ref
        )
        if not vouchers:
            return
        bases = self._shopee_goods_tax_bases(net_of_vouchers=False)
        for ref in dict.fromkeys(vouchers.mapped('omni_tax_alloc_ref')):
            same = vouchers.filtered(lambda ln, r=ref: ln.omni_tax_alloc_ref == r)
            template = {
                'order_id': self.id,
                'product_id': same[0].product_id.id,
                'name': ref,
                'product_uom_qty': 1.0,
                'price_unit': sum(same.mapped('price_unit')),
                'tax_ids': [Command.clear()],
            }
            parts = store._shopee_split_discount_vals(self, template, bases) if bases else [template]
            self._shopee_reallocate(same, parts, allow_retax_write=allow_retax_write)

    def _create_invoices(self, final=False, grouped=False):
        """Resolve the VAT rates of multi-rate stores for the invoice date before invoicing."""
        # Allow invoice creators to write only the order lines generated during re-taxing.
        self._shopee_retax(allow_retax_write=self.env['account.move'].has_access('create'))
        return super()._create_invoices(final=final, grouped=grouped)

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


class SaleOrderLine(models.Model):
    """Keep how the VAT of a Shopee line was resolved and how order-level amounts were split."""

    _inherit = 'sale.order.line'

    omni_tax_source = fields.Selection(
        string='VAT Source',
        selection=[
            ('external', 'Channel'),
            ('product', 'Product'),
            ('category', 'Category map'),
            ('default', 'Store default'),
        ],
        copy=False,
        readonly=True,
    )
    omni_tax_alloc_type = fields.Selection(
        string='VAT Allocation',
        selection=[
            ('voucher', 'Seller voucher share'),
            ('shipping', 'Shipping fee share'),
            ('price_difference', 'Price difference'),
        ],
        copy=False,
        readonly=True,
        index='btree_not_null',
    )
    omni_tax_alloc_base = fields.Monetary(
        string='VAT Allocation Base',
        currency_field='currency_id',
        copy=False,
        readonly=True,
        help='Tax-included value of the tax group this share was computed from (S_k).',
    )
    omni_tax_alloc_ref = fields.Char(
        string='VAT Allocation Reference',
        copy=False,
        readonly=True,
        help='Name of the voucher or fee this line is a share of.',
    )
