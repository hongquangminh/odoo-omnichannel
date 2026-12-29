# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,abstract-method
"""Shopee channel extension on sale.order."""

from collections import Counter
import logging

from psycopg2 import IntegrityError

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command

from ..order_parser import ShopeeOrderParser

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


class _EscrowRepairRollback(Exception):
    """Return a per-order result after rolling back its savepoint."""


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

    @api.private
    def _shopee_repair_escrow(self, *, apply=False, limit=20):
        """Preview or repair a bounded list of explicitly selected order IDs from the Odoo shell."""
        if not self.env.su:
            self._shopee_check_tax_review_fields(TAX_REVIEW_FIELDS)
        if not isinstance(apply, bool) or not 1 <= len(self) <= limit <= 100:
            raise ValueError('Specify 1 to 100 order IDs within the batch limit and a boolean apply mode.')
        with self.env.cr.savepoint():
            return self._shopee_repair_escrow_batch(apply=apply)

    def _shopee_repair_escrow_batch(self, *, apply):
        inputs = self.env['omni.input.record'].search_fetch(
            [('order_id', 'in', self.ids)], ['order_id', 'store_id', 'name', 'raw_data'],
        )
        raw_by_order = {(rec.order_id.id, rec.store_id.id, rec.name): rec._to_dict() for rec in inputs}
        orders = []
        for order in self.with_context(tracking_disable=True, mail_notify_force_send=False):
            result = {'id': order.id}
            orders.append(result)
            try:
                with self.env.cr.savepoint():
                    if not order.try_lock_for_update():
                        raise _EscrowRepairRollback('busy_or_missing')
                    order.invalidate_recordset()
                    order = order.with_company(order.company_id)
                    lines = order.order_line
                    if lines.try_lock_for_update() != lines:
                        raise _EscrowRepairRollback('busy_lines')
                    lines.invalidate_recordset()
                    before = order._shopee_escrow_amounts()
                    result.update(before=before, after=before)
                    raw = raw_by_order.get((order.id, order.omni_store_id.id, order.omni_external_ref), {})
                    invoice = order._shopee_rebuild_escrow_lines(raw, result)
                    after = order._shopee_escrow_amounts()
                    if not invoice:
                        after['review'] = False
                    if not apply:
                        result['after'] = after
                        raise _EscrowRepairRollback('preview')
                    if not invoice:
                        order._shopee_clear_escrow_review()
                    order.message_post(body=order.env._(
                        'Shopee escrow repair. Before: %(before)s. After: %(after)s.', before=before, after=after,
                    ))
                result.update(reason='applied', after=after)
            except _EscrowRepairRollback as skip:
                result['reason'] = skip.args[0]
            except (UserError, ValueError, TypeError, OverflowError, IntegrityError) as error:
                result['reason'] = f'error:{type(error).__name__}'
                _logger.warning('Shopee escrow repair rolled back for sale order %s (%s)',
                                order.id, type(error).__name__)
        return {'orders': orders, 'counts': dict(Counter(row['reason'] for row in orders))}

    def _shopee_clear_escrow_review(self):
        self.write({
            'omni_tax_review_needed': False,
            'omni_tax_difference': 0,
            'omni_tax_review_reason': False,
            'omni_tax_review_user_id': self.env.uid,
            'omni_tax_review_date': fields.Datetime.now(),
        })
        self.activity_ids.filtered_domain([
            ('active', '=', True), '|', ('omni_alert_key', '=', 'shopee_tax_review'),
            ('omni_alert_key', '=like', r'shopee\_tax\_review:%'),
        ]).action_done()

    def _shopee_escrow_amounts(self):
        lines = self.order_line
        return {
            'voucher': -sum(lines.filtered_domain([('omni_tax_alloc_type', '=', 'voucher')]).mapped('price_total')),
            'shipping': sum(lines.filtered('is_delivery').mapped('price_total')),
            'total': self.amount_total,
            'review': self.omni_tax_review_needed,
        }

    def _shopee_check_escrow_repairable(self):
        """Return the reason to skip a repair, or None for an eligible order."""
        status_reason = {'CANCELLED': 'cancelled', 'IN_CANCEL': 'cancelled', 'TO_RETURN': 'returned'}
        if self.omni_status_code in status_reason:
            return status_reason[self.omni_status_code]
        if self.omni_store_id.channel != 'shopee' or self.state != 'sale' or self.locked:
            return 'cancelled' if self.state == 'cancel' else 'ineligible_order'
        invoices = self.invoice_ids
        if invoices.filtered_domain(['|', ('state', '=', 'posted'), ('posted_before', '=', True)]):
            return 'posted_invoice'
        if not self.omni_tax_review_needed or self.omni_tax_review_reason != 'unknown':
            return 'not_flagged'
        return None

    def _shopee_lock_escrow_invoice(self):
        invoice = self.invoice_ids
        if not invoice:
            return invoice
        if len(invoice) != 1:
            raise _EscrowRepairRollback('multiple_invoices')
        if not invoice.try_lock_for_update():
            raise _EscrowRepairRollback('busy_invoice')
        invoice.invalidate_recordset()
        lines = invoice.line_ids
        if lines.try_lock_for_update() != lines:
            raise _EscrowRepairRollback('busy_invoice_lines')
        lines.invalidate_recordset()
        reason = self._shopee_escrow_invoice_skip(invoice)
        if reason:
            raise _EscrowRepairRollback(reason)
        return invoice

    def _shopee_escrow_invoice_skip(self, invoice):
        reasons = (
            (invoice.posted_before or invoice.state == 'posted', 'posted_invoice'),
            (invoice.move_type != 'out_invoice', 'invoice_type'),
            (invoice.state != 'draft', 'invoice_state'),
            (invoice.name not in (False, '/'), 'invoice_numbered'),
            (invoice.auto_post != 'no', 'invoice_auto_post'),
            (invoice.payment_state != 'not_paid' or invoice.matched_payment_ids
             or invoice.line_ids.matched_debit_ids or invoice.line_ids.matched_credit_ids, 'invoice_payment'),
            (invoice.is_move_sent or invoice.sending_data, 'invoice_sent'),
            (invoice.omni_tax_review_resolution, 'invoice_resolution'),
            (invoice.invoice_line_ids.sale_line_ids.order_id - self, 'invoice_shared'),
            (not invoice.invoice_date or invoice.currency_id != self.currency_id
             or invoice.company_id != self.company_id or invoice.partner_id != self.partner_invoice_id
             or invoice.fiscal_position_id != self.fiscal_position_id, 'invoice_header'),
        )
        for blocked, reason in reasons:
            if blocked:
                return reason
        if self._shopee_escrow_invoice_has_documents(invoice):
            return 'invoice_documents'
        if not self._shopee_escrow_invoice_matches(invoice):
            return 'invoice_lines_changed'
        return None

    def _shopee_escrow_invoice_has_documents(self, invoice):
        return (('edi_document_ids' in invoice._fields and invoice.edi_document_ids)
                or invoice.invoice_pdf_report_id or invoice.message_ids.attachment_ids
                or self.env['ir.attachment'].search_count([
                    ('res_model', '=', 'account.move'), ('res_id', '=', invoice.id),
                ], limit=1))

    def _shopee_escrow_invoice_matches(self, invoice):
        lines = self.order_line.filtered(lambda line: line.display_type or line.product_uom_qty)
        billed = invoice.invoice_line_ids
        if (len(billed) != len(lines) or billed.sale_line_ids != lines
                or self.currency_id.compare_amounts(invoice.amount_total, self.amount_total)
                or self.currency_id.compare_amounts(invoice.amount_tax, self.amount_tax)):
            return False
        for line in billed:
            sale_line = line.sale_line_ids
            if len(sale_line) != 1 or sale_line.is_downpayment:
                return False
            pairs = (
                (line.display_type, sale_line.display_type or 'product'), (line.name, sale_line.name),
                (line.product_id, sale_line.product_id), (line.product_uom_id, sale_line.product_uom_id),
                (line.quantity, sale_line.product_uom_qty), (line.price_unit, sale_line.price_unit),
                (line.discount, sale_line.discount), (line.tax_ids, sale_line.tax_ids),
            )
            if (any(left != right for left, right in pairs)
                    or self.currency_id.compare_amounts(line.price_total, sale_line.price_total)):
                return False
        return True

    def _shopee_escrow_invoice_amounts(self, invoice):
        lines = invoice.invoice_line_ids
        return {
            'id': invoice.id, 'name': invoice.name, 'total': invoice.amount_total,
            'voucher': -sum(lines.filtered(
                lambda line: line.sale_line_ids.omni_tax_alloc_type == 'voucher',
            ).mapped('price_total')),
            'shipping': sum(lines.filtered(lambda line: line.sale_line_ids.is_delivery).mapped('price_total')),
        }

    def _shopee_rebuild_escrow_invoice(self, invoice):
        lines = self._get_invoiceable_lines()
        invoice.write({'invoice_line_ids': [
            Command.create(vals) for line in lines for vals in line._prepare_invoice_lines_vals_list()
        ]})
        if (invoice.state != 'draft' or not self._shopee_escrow_invoice_matches(invoice)
                or any(line.product_uom_qty != line.qty_invoiced for line in self.order_line)):
            raise _EscrowRepairRollback('invoice_amount_or_quantity_mismatch')
        amounts = self._shopee_escrow_invoice_amounts(invoice)
        expected = self._shopee_escrow_amounts()
        if any(self.currency_id.compare_amounts(amounts[key], expected[key])
               for key in ('total', 'voucher', 'shipping')):
            raise _EscrowRepairRollback('invoice_amount_or_quantity_mismatch')
        return amounts

    def _shopee_parse_repair_escrow(self, raw):
        """Return the parsed order with its shipping fee and seller voucher; stop on incomplete escrow data."""
        income = raw.get('order_income')
        payment = raw.get('buyer_payment_info')
        if raw and raw.get('order_sn') != self.omni_external_ref:
            raise _EscrowRepairRollback('input_reference_mismatch')
        if not isinstance(income, dict) or not income or not isinstance(payment, dict) or not payment:
            raise _EscrowRepairRollback('missing_escrow')
        try:
            data = ShopeeOrderParser(raw, settings={'currency': self.currency_id.name}, env=self.env).parse()
        except AttributeError as error:
            raise _EscrowRepairRollback('invalid_payload') from error
        if data['is_returned'] or data['is_cancelled']:
            raise _EscrowRepairRollback('returned' if data['is_returned'] else 'cancelled')
        if any(income.get(key) in (None, '') for key in ('buyer_paid_shipping_fee', 'voucher_from_seller')):
            raise _EscrowRepairRollback('missing_escrow')
        if raw.get('total_amount') in (None, '') or data['currency'] != self.currency_id.name:
            raise _EscrowRepairRollback('invalid_total')
        fee = data['delivery']['amount']
        voucher = sum(discount['amount'] for discount in data['discounts'])
        if fee < 0 or float(income['voucher_from_seller']) < 0 or data['amount_total'] < 0:
            raise _EscrowRepairRollback('invalid_amount')
        return data, fee, voucher

    def _shopee_rebuild_escrow_lines(self, raw, result):
        reason = self._shopee_check_escrow_repairable()
        if reason:
            raise _EscrowRepairRollback(reason)
        invoice = self._shopee_lock_escrow_invoice()
        if invoice:
            result["invoice_before"] = self._shopee_escrow_invoice_amounts(invoice)
            result["invoice_after"] = result["invoice_before"]
        currency = self.currency_id
        shipping = self.order_line.filtered('is_delivery')
        diff = self.order_line.filtered_domain([
            ('omni_tax_alloc_type', '=', 'price_difference'), ('product_uom_qty', '!=', 0),
        ])
        voucher_lines = self.order_line.filtered_domain([
            ('omni_tax_alloc_type', '=', 'voucher'), ('product_uom_qty', '!=', 0),
        ])
        unexpected = not diff or not shipping or not self.carrier_id or voucher_lines
        if unexpected and not invoice:
            raise _EscrowRepairRollback('unexpected_lines')
        data, fee, voucher = self._shopee_parse_repair_escrow(raw)
        if invoice and not diff and all(currency.is_zero(result['before'][key] - expected) for key, expected in (
            ('voucher', voucher), ('shipping', fee), ('total', data['amount_total']),
        )):
            raise _EscrowRepairRollback('already_correct')
        if unexpected:
            raise _EscrowRepairRollback('unexpected_lines')
        vouchers = self._shopee_prepare_escrow_vouchers(data, fee, voucher, shipping, diff)
        if invoice:
            invoice.write({'invoice_line_ids': [Command.delete(line.id) for line in invoice.invoice_line_ids]})
        # The automatic invoice step marks manual lines as delivered; dropped lines must not make the order "upselling".
        diff.filtered(lambda ln: ln.qty_delivered_method == 'manual' and ln.qty_delivered).qty_delivered = 0
        self._shopee_drop_lines(diff)
        self.write({'order_line': [Command.create(line) for line in vouchers]})
        self.set_delivery_line(self.carrier_id, fee)
        amounts = self._shopee_escrow_amounts()
        if not all(currency.is_zero(amounts[key] - expected) for key, expected in (
            ('voucher', voucher), ('shipping', fee), ('total', data['amount_total']),
        )):
            raise _EscrowRepairRollback('amount_mismatch')
        if invoice:
            result['invoice_after'] = self._shopee_rebuild_escrow_invoice(invoice)
        return invoice

    def _shopee_prepare_escrow_vouchers(self, data, fee, voucher, shipping, diff):
        currency = self.currency_id
        goods = (self.order_line - shipping).filtered(lambda ln: not ln.display_type and not ln.omni_tax_alloc_type)
        if not currency.is_zero(sum(goods.mapped('price_total')) + fee - voucher - data['amount_total']):
            raise _EscrowRepairRollback('goods_mismatch')

        goods_vals = [Command.create({
            'price_unit': ln.price_unit * (1 - ln.discount / 100),
            'product_uom_qty': ln.product_uom_qty,
            'tax_ids': [Command.set(ln.tax_ids.ids)],
        }) for ln in goods]
        store = self.omni_store_id.with_company(self.company_id)
        vouchers = store._omni_create_order_discount_line_vals(self, data, goods_vals)
        if not currency.is_zero(sum(vals['price_unit'] for vals in vouchers) + voucher):
            raise _EscrowRepairRollback('voucher_allocation')
        service_products = (shipping | diff).product_id | self.carrier_id.product_id
        service_products |= self.env['product.product'].browse([line['product_id'] for line in vouchers])
        if service_products.filtered_domain([('type', '!=', 'service')]):
            raise _EscrowRepairRollback('non_service_adjustment')
        return vouchers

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
            # Automatic invoicing marks manual lines as delivered; a dropped line must not stay delivered.
            writable.filtered(lambda ln: ln.qty_delivered_method == 'manual' and ln.qty_delivered).qty_delivered = 0.0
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

        Only lines whose tax came from the category map or the store default depend on the date; other taxes
        are kept. Orders that are locked, cancelled or already invoiced are left alone.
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
            taxes, source = store._shopee_resolve_line_tax(line.product_id, tax_date)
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
        # Only re-split vouchers created via tax-group allocation; non-split vouchers carry no ref.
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
