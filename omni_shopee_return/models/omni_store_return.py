# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=consider-merging-classes-inherited
# pylint: disable=abstract-method,no-member,protected-access,too-many-locals,too-many-branches,too-many-statements
# pylint: disable=too-many-return-statements
# pylint: disable=import-error,no-name-in-module
"""Shopee return processing ported from XEDAP R/models/sale_integration.py at 7c945c2."""
import logging
import time

from markupsafe import Markup
from psycopg2 import IntegrityError
import psycopg2.errors

from odoo import Command, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.float_utils import float_compare

from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.api.returns import validate_return_detail
from odoo.addons.omni_shopee.const import SHOPEE_RETURN_CREATABLE_STATUSES
from odoo.addons.omni_shopee.exceptions import ShopeeResponseFormatError, raise_transient_error
from odoo.addons.omni_shopee.product_code import build_product_code, pick_sku

_logger = logging.getLogger(__name__)
SHOPEE_RETURN_FINAL_STATUSES = ('REFUND_PAID', 'CLOSED')
SHOPEE_RETURN_ORIGIN_WAIT_SECONDS = 300
SHOPEE_RETURN_ORIGIN_MAX_WAITS = 12


class OmniStore(models.Model):
    """Process return requests against existing original orders."""

    _inherit = 'omni.store'

    shopee_webhook_return = fields.Boolean(string='Return Webhook', default=True)

    shopee_auto_confirm_returns = fields.Boolean(
        string='Auto-Confirm Returns', default=False,
        help='Automatically confirm return sale orders if valid.',
    )
    shopee_return_dest_location_id = fields.Many2one(
        'stock.location', string='Return Destination Location', check_company=True,
        domain=[('usage', '=', 'internal')],
        help='Where returned goods are received, for warehouses with one-step delivery (ship_only).',
    )

    def _shopee_get_return_reason(self, detail):
        """Map Shopee return reason to omni.return.reason dynamically."""
        self.ensure_one()
        reason = (detail or {}).get('reason')
        if not reason:
            return self.env['omni.return.reason']
        code = 'SHOPEE_' + str(reason).upper()
        # Shared reason lookup is allowed by spec 4.5; never elevate the store or job.
        reason_sudo = self.env['omni.return.reason'].sudo().with_context(active_test=False).search(
            [('code', '=', code)], limit=1
        )
        if not reason_sudo:
            try:
                with self.env.cr.savepoint():
                    # Only shared reason creation requires elevation, never the store or job.
                    reason_sudo = self.env['omni.return.reason'].sudo().create({
                        'name': str(reason),
                        'code': code,
                    })
            except psycopg2.errors.UniqueViolation:
                raise_transient_error(
                    self.env,
                    self.env._('Concurrent return reason creation; retry in 10 seconds.'),
                    seconds=10,
                )
        # Drop reason-only elevation before returning to the ordinary order/job flow.
        return reason_sudo.sudo(False)

    def _shopee_normalize_refund_amount(self, raw_amount):
        """Safely convert Shopee refund_amount to float or None."""
        if raw_amount is None:
            return None
        try:
            return float(raw_amount)
        except (ValueError, TypeError):
            return None

    def _shopee_normalize_return_solution(self, raw_solution):
        if str(raw_solution) in ('RETURN_AND_REFUND', '0'):
            return 'RETURN_AND_REFUND'
        return 'REFUND_ONLY'

    def _shopee_check_refund_amount_mismatch(self, return_so, refund_amount):
        if refund_amount is None:
            return
        currency = return_so.currency_id or return_so.company_id.currency_id
        so_total = abs(return_so.amount_total)

        if float_compare(so_total, refund_amount, precision_rounding=currency.rounding) != 0:
            refund_key = f'{currency.id}:{float(refund_amount)}'
            existing_msg = self.env['mail.message'].search([
                ('model', '=', return_so._name),
                ('res_id', '=', return_so.id),
                ('omni_shopee_refund_key', '=', refund_key),
            ], limit=1)

            if not existing_msg:
                body = Markup(self.env._(
                    "⚠️ <b>REFUND AMOUNT MISMATCH WARNING:</b> Shopee's refund (%(refund)s %(currency)s) differs "
                    'from the return order total (%(total)s %(currency)s). Please check the reconciliation!'
                )) % {'refund': refund_amount, 'currency': currency.name, 'total': so_total}
                return_so.message_post(
                    body=body,
                    message_type='notification',
                    subtype_xmlid='mail.mt_comment',
                    omni_shopee_refund_key=refund_key,
                )

    @staticmethod
    def _shopee_return_tracking_vals(detail):
        return {
            'omni_shopee_return_refund_type': (detail or {}).get('return_refund_type') or False,
            'omni_shopee_reverse_logistics_status': (detail or {}).get('reverse_logistics_status') or False,
        }

    def _shopee_return_net_unit_prices(self, origin):
        """Net unit price of each product line of ``origin``: what Shopee takes back for one returned unit.

        Shopee deducts a returned item at its price after the item's own seller discount, and re-allocates
        the shop voucher to the items that remain; so a returned unit gives back its item discount and its
        share of the voucher (Phase 9 acceptance, cases 4 and 5). The import writes each item discount
        immediately after its product line, with the same external ID plus the "-discount" suffix.
        Legacy item discounts identify that product by name or SKU. Order-level discounts are split
        proportionally over the positive values after item discounts, with the last paid line taking
        the rounding remainder."""
        self.ensure_one()
        discount_product = self.discount_product_id
        corrections = self.positive_price_difference_product_id | self.negative_price_difference_product_id
        currency = origin.currency_id
        products, values, order_discount, last = [], {}, 0.0, None
        for line in origin.order_line.filtered(lambda ol: not ol.display_type).sorted(lambda ol: (ol.sequence, ol.id)):
            if line.omni_tax_alloc_type == 'price_difference':
                continue
            if (line.omni_tax_alloc_type == 'voucher'
                    or (line.omni_external_id or '').endswith('-discount')
                    or (discount_product and line.product_id == discount_product)):
                amount = line.price_unit * line.product_uom_qty
                if last and line.omni_tax_alloc_type != 'voucher' and self._shopee_is_item_discount(line, last):
                    values[last] += amount
                else:
                    order_discount += amount
                continue
            if line.is_delivery or not line.product_uom_qty or (corrections and line.product_id in corrections):
                continue
            products.append(line)
            values[line] = line.price_unit * (1 - (line.discount or 0.0) / 100) * line.product_uom_qty
            last = line
        paid_lines = [line for line in products if values[line] > 0]
        base = sum(values[line] for line in paid_lines)
        remaining = order_discount
        for line in paid_lines:
            share = remaining if line == paid_lines[-1] else currency.round(order_discount * values[line] / base)
            values[line] += share
            remaining -= share
        return {line: values[line] / line.product_uom_qty for line in products}

    def _shopee_is_item_discount(self, discount, product_line):
        if discount.omni_external_id:
            expected = f'{product_line.omni_external_id}-discount' if product_line.omni_external_id else None
            return discount.omni_external_id in (expected, f'legacy-line-{product_line.id}-discount')
        return self._shopee_names_product(discount.name, product_line.product_id)

    @staticmethod
    def _shopee_names_product(name, product):
        name = name or ''
        return bool(product.display_name and product.display_name in name) or bool(
            product.default_code and f'[{product.default_code}]' in name)

    def _shopee_reprice_draft_return(self, return_so):
        """A return still in draft follows the net price rule (orders created before it, or repriced origins)."""
        if return_so.state not in ('draft', 'sent'):
            return
        prices = self._shopee_return_net_unit_prices(return_so.omni_return_origin_id)
        for line in return_so.order_line.filtered(lambda rl: rl.omni_origin_line_id in prices):
            price = prices[line.omni_origin_line_id]
            if line.currency_id.compare_amounts(line.price_unit, price) or line.discount:
                line.write({'price_unit': price, 'discount': 0.0})

    def _shopee_update_return_order(self, existing, detail, status, solution, refund_amount):
        """Update existing Return SO fields, status, and cancellation."""
        origin = existing.omni_return_origin_id
        if not origin or origin._omni_to_external(self) != detail['order_sn'].strip():
            raise ShopeeResponseFormatError('get_return_detail', 'order_sn')
        old_status = existing.omni_shopee_return_status
        was_refund_paid = existing.omni_shopee_refund_paid
        write_vals = {
            'omni_shopee_return_solution': solution,
            **self._shopee_return_tracking_vals(detail),
        }
        if refund_amount is not None:
            write_vals['omni_shopee_refund_amount'] = refund_amount
        existing.write(write_vals)
        existing._shopee_set_return_status(status)
        if isinstance(detail.get('item'), list):
            self._shopee_sync_return_quantities(existing, detail['item'])
        if status != 'CANCELLED':
            self._shopee_reprice_draft_return(existing)

        return_sn = existing.omni_shopee_return_sn
        if status == 'CANCELLED':
            self._shopee_safe_cancel(existing, str(return_sn))
            return existing

        if status == 'REFUND_PAID' and not was_refund_paid:
            disp_amount = refund_amount if refund_amount is not None else existing.omni_shopee_refund_amount
            existing.message_post(
                body=self.env._(
                    'Shopee confirmed the refund: %(amount)s %(currency)s',
                    amount=disp_amount, currency=existing.currency_id.name,
                ),
                message_type='notification',
                subtype_xmlid='mail.mt_comment',
            )
        elif status == 'CLOSED' and old_status != 'CLOSED' and not was_refund_paid:
            existing.message_post(
                body=self.env._('Shopee closed return request %s without reporting a refund.', return_sn),
                message_type='notification',
                subtype_xmlid='mail.mt_comment',
            )
        if status in SHOPEE_RETURN_FINAL_STATUSES:
            self._shopee_check_refund_amount_mismatch(existing, refund_amount)
        self._shopee_after_return_sync(existing)
        return existing

    def _shopee_match_return_item(self, lines, item):
        code = build_product_code(item.get('item_id'), item.get('model_id'))
        product = self.env['product.product']._omni_from_external(self, code, raise_error=False)
        matches = lines.filtered(lambda line: line.product_id == product) if product else lines.browse()
        if not matches:
            sku = pick_sku(item)
            if sku:
                matches = lines.filtered(lambda line: line.product_id.default_code == sku)
        return matches

    def _shopee_return_item_quantities(self, origin_lines, items):
        quantities = {}
        for item in items:
            if not isinstance(item, dict) or any(
                item.get(key) and not isinstance(item[key], str)
                for key in ('model_sku', 'variation_sku', 'item_sku')
            ):
                return None
            amount = item.get('amount')
            try:
                qty = int(amount)
                if qty != float(qty):
                    return None
            except (ValueError, TypeError, OverflowError):
                return None
            if qty <= 0 or isinstance(amount, bool) or (not isinstance(amount, str) and qty != amount):
                return None
            product = self._shopee_match_return_item(origin_lines, item).product_id
            if len(product) != 1:
                return None
            quantities[product] = quantities.get(product, 0) + qty
        return quantities

    def _shopee_sync_return_quantities(self, order, items):
        lines_by_product = order.order_line.filtered(lambda line: not line.display_type).grouped('product_id')
        origin = order.omni_return_origin_id
        origin_lines = origin.order_line.filtered(lambda line: not line.display_type)
        quantities = self._shopee_return_item_quantities(origin_lines, items)
        if any(len(lines.product_uom_id) != 1 for lines in lines_by_product.values()):
            quantities = None
        current = {product: -sum(lines.mapped('product_uom_qty')) for product, lines in lines_by_product.items()}
        if quantities == current:
            return

        if order.state == 'draft' and quantities is not None and quantities.keys() == current.keys():
            updates = self._shopee_draft_return_qty_commands(
                origin, origin_lines, lines_by_product, quantities, current,
            )
            if updates is not None:
                # As on creation, the draft records the request and confirmation enforces the returnable limit.
                order.write({'order_line': updates})
                return

        alert_key = f'shopee_return_quantity_mismatch:{order.omni_shopee_return_sn}'
        if not self.env['mail.activity'].with_context(active_test=False).search_count([
            ('res_model', '=', order._name), ('res_id', '=', order.id), ('omni_alert_key', '=', alert_key),
        ]):
            order.activity_schedule(
                'mail.mail_activity_data_todo',
                summary=self.env._('Review Shopee return quantities'),
                user_id=order.user_id.id or self.env.user.id,
                omni_alert_key=alert_key,
            )

    def _shopee_draft_return_qty_commands(self, origin, origin_lines, lines_by_product, quantities, current):
        updates = []
        net_prices = None
        for product, lines in lines_by_product.items():
            if quantities[product] == current[product]:
                continue
            by_origin = {}
            for line in lines:
                if not line.omni_origin_line_id or line.omni_origin_line_id in by_origin:
                    return None
                by_origin[line.omni_origin_line_id] = line
            origins = origin_lines.filtered(lambda line, prod=product: line.product_id == prod)
            if not origins or len(origins.product_uom_id) != 1:
                return None
            spread = self._shopee_spread_return_qty(origins, quantities[product])
            if sum(spread.values()) != quantities[product]:
                return None
            for origin_line, line in by_origin.items():
                target_qty = spread.get(origin_line, 0)
                if target_qty <= 0:
                    updates.append(Command.delete(line.id))
                elif line.product_uom_qty != -target_qty:
                    updates.append(Command.update(line.id, {'product_uom_qty': -target_qty}))
            for origin_line, target_qty in spread.items():
                if origin_line in by_origin:
                    continue
                if net_prices is None:
                    net_prices = self._shopee_return_net_unit_prices(origin)
                updates.append(Command.create({
                    'omni_origin_line_id': origin_line.id,
                    'product_id': origin_line.product_id.id,
                    'product_uom_id': origin_line.product_uom_id.id,
                    'product_uom_qty': -target_qty,
                    'price_unit': net_prices.get(origin_line, origin_line.price_unit),
                    'discount': 0.0 if origin_line in net_prices else origin_line.discount,
                    'tax_ids': [Command.set(origin_line.tax_ids.ids)],
                }))
        return updates

    def _shopee_after_return_sync(self, return_so):
        """Extension point after a Shopee return order was created or updated (no-op here)."""
        del return_so

    def _shopee_cancel_messages(self, order, reference):
        if order.omni_is_return:
            return {
                'blocked_body': Markup(self.env._(
                    '⚠️ <b>WARNING FROM SHOPEE:</b> Shopee cancelled the return request (Code: <code>%s</code>), '
                    'but the return receipt is already DONE. Urgently check and handle the package!'
                )) % reference,
                'blocked_note': self.env._(
                    'Shopee cancelled return request %s but the warehouse has already received the goods. Check '
                    'urgently!', reference,
                ),
                'blocked_summary': self.env._('Shopee Return Cancellation: %s', reference),
                'cancelled_body': Markup(self.env._(
                    "ℹ️ The return order and receipt have been automatically CANCELLED following Shopee's "
                    'cancellation notice (Code: <code>%s</code>).'
                )) % reference,
            }
        return super()._shopee_cancel_messages(order, reference)

    def _shopee_spread_return_qty(self, lines, quantity, taken=None):
        """Spread a returned product quantity over matching origin order lines."""
        if not lines or quantity <= 0:
            return {}
        taken = taken or {}
        sorted_lines = lines.sorted(key=lambda line: (line.sequence, line.id))
        result = {}
        remaining = quantity
        total_lines = len(sorted_lines)

        for i, line in enumerate(sorted_lines):
            if i == total_lines - 1:
                if remaining > 0:
                    result[line] = remaining
            else:
                used = taken.get(line, taken.get(line.id, 0))
                room = max(0, line.omni_qty_returnable - used)
                if isinstance(quantity, int):
                    room = int(room)
                qty_to_assign = min(remaining, room)
                if qty_to_assign > 0:
                    result[line] = qty_to_assign
                    remaining -= qty_to_assign
                    if remaining <= 0:
                        break
        return result

    def _shopee_process_return(self, return_sn=None, origin_wait=0, detail=None):
        """Process Shopee return event. ``detail``: get_return_detail answer already fetched by the caller (replay),
        so that processing and the caller's conclusion read the same data."""
        self.ensure_one()
        self.check_access('read')
        self = self.with_company(self.company_id)  # pylint: disable=self-cls-assignment
        if not return_sn:
            _logger.warning("Shopee: empty return_sn received")
            return None

        try:
            if detail is None:
                detail = self.adapter.get_return_detail(return_sn)
            else:
                validate_return_detail(detail, return_sn)

            ordersn = detail['order_sn'].strip()
            status = detail.get('status')
            raw_solution = detail.get('return_solution')
            solution = self._shopee_normalize_return_solution(raw_solution)
            refund_amount = self._shopee_normalize_refund_amount(detail.get('refund_amount'))

            existing = self.env['sale.order'].search([
                ('omni_shopee_return_sn', '=', str(return_sn)),
                ('company_id', '=', self.company_id.id),
            ], limit=1)
            if existing:
                return self._shopee_update_return_order(existing, detail, status, solution, refund_amount)

            if status == 'CANCELLED':
                _logger.info("Shopee return %s: status is CANCELLED but no return order exists, skipping", return_sn)
                return None

            if status not in SHOPEE_RETURN_CREATABLE_STATUSES:
                _logger.info("Shopee return %s: status %s is not creatable, skipping", return_sn, status)
                return None

            origin = self.env['sale.order']._omni_from_external(self, ordersn, raise_error=False)
            if not origin:
                if self._shopee_hold_return_for_skipped_origin(return_sn, ordersn):
                    return None
                order_data = self.adapter.get_order_detail(ordersn)
                outcome, _record, reason = self._omni_import_order_if_eligible(
                    ordersn, order_data.get('order_status'), order_detail=order_data)
                if reason in ('before_cutover', 'unknown_create_time'):
                    self._shopee_hold_return_for_skipped_origin(return_sn, ordersn)
                if outcome in ('existing', 'queued'):
                    self._shopee_wait_for_return_origin(return_sn, ordersn, origin_wait)
                else:
                    _logger.info("Shopee return origin import rejected: %s", reason)
                return None

            if origin.state == 'cancel':
                _logger.info(
                    "Shopee return %s: origin order %s is cancelled, skipping return creation", return_sn, origin.name
                )
                return None

            items = detail.get('item') or detail.get('items') or []
            matched_lines = {}
            unmatched = []
            origin_lines = origin.order_line.filtered(lambda line: not line.display_type)

            for item in items:
                matching_lines = self._shopee_match_return_item(origin_lines, item)
                quantity = int(item.get('amount') or 0)
                if matching_lines and quantity > 0:
                    # shortcut: allocate same-product units in line order; match item prices for finer refunds.
                    spread = self._shopee_spread_return_qty(matching_lines, quantity, matched_lines)
                    for line, qty in spread.items():
                        matched_lines[line] = matched_lines.get(line, 0) + qty
                else:
                    unmatched.append(item)

            if not matched_lines:
                summary = self.env._('Shopee Cancellation/Return Mismatch: %s', return_sn)
                alert_key = f'shopee_return_mismatch:{return_sn}'
                existing_activity = self.env['mail.activity'].with_context(active_test=False).search_count([
                    ('res_model', '=', origin._name),
                    ('res_id', '=', origin.id),
                    ('omni_alert_key', '=', alert_key),
                ])
                if not existing_activity:
                    origin.message_post(
                        body=Markup(self.env._(
                            '⚠️ <b>WARNING FROM SHOPEE:</b> Received a return request (Code: <code>%s</code>), '
                            'but none of its items match the order details.'
                        )) % return_sn,
                        message_type='notification',
                        subtype_xmlid='mail.mt_comment',
                    )
                    origin.activity_schedule(
                        'mail.mail_activity_data_todo',
                        summary=summary,
                        note=self.env._('Check Shopee return request with unmatched items: %s', return_sn),
                        user_id=origin.user_id.id or self.env.user.id,
                        omni_alert_key=alert_key,
                    )
                return None

            reason_sudo = self._shopee_get_return_reason(detail)
            net_prices = self._shopee_return_net_unit_prices(origin)
            vals = {
                'omni_is_return': True,
                'omni_return_origin_id': origin.id,
                'company_id': origin.company_id.id,
                'partner_id': origin.partner_id.id,
                'partner_shipping_id': origin.partner_shipping_id.id,
                'partner_invoice_id': origin.partner_invoice_id.id,
                'currency_id': origin.currency_id.id,
                'pricelist_id': origin.pricelist_id.id,
                'warehouse_id': origin.warehouse_id.id,
                'team_id': origin.team_id.id,
                'user_id': origin.user_id.id,
                'omni_return_reason_id': reason_sudo.id if reason_sudo else False,
                'omni_shopee_return_dest_location_id': self.shopee_return_dest_location_id.id or False,
                'omni_shopee_return_sn': str(return_sn),
                'omni_shopee_return_solution': solution,
                'omni_shopee_refund_amount': refund_amount if refund_amount is not None else 0.0,
                **self._shopee_return_tracking_vals(detail),
                'omni_store_id': False,
                'order_line': [
                    (0, 0, {
                        'omni_origin_line_id': line.id,
                        'product_id': line.product_id.id,
                        'product_uom_id': line.product_uom_id.id,
                        'product_uom_qty': -qty,
                        'price_unit': net_prices.get(line, line.price_unit),
                        'discount': 0.0 if line in net_prices else line.discount,
                        'tax_ids': [(6, 0, line.tax_ids.ids)],
                    })
                    for line, qty in matched_lines.items()
                ],
            }
            try:
                with self.env.cr.savepoint():
                    return_so = self.env['sale.order'].create(vals)
                    return_so._shopee_set_return_status(status)
            except (IntegrityError, ValidationError) as ex:
                existing = self.env['sale.order'].search([
                    ('omni_shopee_return_sn', '=', str(return_sn)),
                    ('company_id', '=', self.company_id.id),
                ], limit=1)
                if existing:
                    _logger.info("Shopee return %s: concurrent creation detected, recovered via savepoint", return_sn)
                    return self._shopee_update_return_order(existing, detail, status, solution, refund_amount)
                if isinstance(ex, IntegrityError):
                    raise_transient_error(
                        self.env,
                        self.env._(
                            'Shopee return request %s: concurrent order creation detected; will retry in a new '
                            'transaction.', return_sn,
                        ),
                        seconds=10,
                    )
                raise

            text_reason = detail.get('text_reason') or detail.get('reason') or ''
            tracking_number = (
                detail.get('tracking_number')
                or (detail.get('return_shipment') or {}).get('tracking_number')
                or ''
            )
            chatter_body = Markup(self.env._(
                'Return order created from Shopee (Request code: <code>%(sn)s</code>).<br/>• Reason: '
                '%(reason)s<br/>• Return tracking number: %(tracking)s<br/>• Expected refund: %(amount)s '
                '%(currency)s'
            )) % {
                'sn': return_sn,
                'reason': text_reason or self.env._('None'),
                'tracking': tracking_number or self.env._('None'),
                'amount': refund_amount if refund_amount is not None else 0.0,
                'currency': return_so.currency_id.name,
            }
            return_so.message_post(body=chatter_body)
            origin.message_post(
                body=Markup(self.env._(
                    'Created return order <a href=# data-oe-model=sale.order data-oe-id=%(id)d>%(name)s</a> for '
                    'the Shopee return request (Code: <code>%(sn)s</code>).'
                )) % {'id': return_so.id, 'name': return_so.name, 'sn': return_sn}
            )
            if status in SHOPEE_RETURN_FINAL_STATUSES:
                self._shopee_check_refund_amount_mismatch(return_so, refund_amount)

            auto_confirm = False
            skip_reason = ""

            if self.shopee_auto_confirm_returns:
                if solution != 'RETURN_AND_REFUND':
                    skip_reason = self.env._('The REFUND_ONLY solution does not create stock transfers and '
                                             'requires manual handling.')
                elif status in SHOPEE_RETURN_FINAL_STATUSES:
                    skip_reason = self.env._(
                        'Status %s is a terminal Shopee status; keeping the order in draft.', status,
                    )
                elif status not in ('ACCEPTED', 'PROCESSING'):
                    skip_reason = self.env._('Status %s is not eligible for automatic confirmation.', status)
                elif unmatched:
                    skip_reason = self.env._('Some return request items are unmatched.')
                else:
                    return_lines = return_so.order_line.filtered(
                        lambda line: not line.display_type and line.product_id.type != 'service'
                    )
                    try:
                        return_lines._omni_validate_return_quantity_limit()
                        auto_confirm = True
                    except ValidationError as e:
                        skip_reason = self.env._('Return quantity validation failed: %s', str(e))
            else:
                skip_reason = self.env._('Automatic return order confirmation is disabled in the integration '
                                         'settings.')

            if auto_confirm:
                try:
                    with self.env.cr.savepoint():
                        return_so.action_confirm()
                except Exception as ex:  # pylint: disable=broad-exception-caught
                    self._omni_reraise_if_transient(ex)
                    _logger.warning("Shopee return auto-confirm failed; kept in draft (%s).", type(ex).__name__)
                    error = str(ex) if isinstance(ex, UserError) else type(ex).__name__
                    return_so._omni_auto_confirm_failed_activity(return_sn, error)
            else:
                if unmatched:
                    note = self.env._('Draft return order needs review (some items are unmatched): %s', skip_reason)
                else:
                    note = self.env._('Draft return order needs manual handling: %s', skip_reason)

                return_so.activity_schedule(
                    'mail.mail_activity_data_todo',
                    summary=self.env._('Process Shopee Return: %s', return_sn),
                    note=note,
                    user_id=return_so.user_id.id or self.env.user.id
                )

            self._shopee_after_return_sync(return_so)
            return return_so

        except Exception as ex:  # pylint: disable=broad-exception-caught
            self._omni_reraise_if_transient(ex)
            raise

    def _shopee_webhook_handlers(self):
        handlers = super()._shopee_webhook_handlers()
        handlers[29] = ('return_updates', 'Return Updates', '_shopee_process_return')
        return handlers

    def _shopee_webhook_job_kwargs(self, code, payload):
        if code == 29:
            return {'return_sn': payload.get('return_sn')}
        return super()._shopee_webhook_job_kwargs(code, payload)

    def _shopee_return_cron_store(self):
        cron_ref = 'omni_shopee_return.ir_cron_shopee_sync_returns'
        cron = self.env.ref(cron_ref, raise_if_not_found=False)
        # The public webhook needs elevated access only to read the scheduled action's user.
        user = cron.sudo().user_id if cron else False
        if not user:
            _logger.error('Shopee return webhook deferred: assign a regular user_id to %s.', cron_ref)
            return self.browse()
        store = self.with_user(user)
        return store if store._omni_cron_user_is_safe(cron_ref) else self.browse()

    def _shopee_webhook_job_store(self, _code):
        if _code != 29:
            return super()._shopee_webhook_job_store(_code)
        return self._shopee_return_cron_store()

    def _shopee_webhook_topic_muted(self, code):
        self.ensure_one()
        return (code == 29 and not self.shopee_webhook_return) or super()._shopee_webhook_topic_muted(code)

    def _shopee_dispatch_webhook_event(self, code, payload_data):
        self.ensure_one()
        if super()._shopee_dispatch_webhook_event(code, payload_data) is False:
            # No status job was queued, so the reconcile job must wait for the same retry.
            return False
        if self.is_active and str(code) == '3' and isinstance(payload_data, dict) \
                and payload_data.get('status') == 'TO_RETURN':
            return_store = self._shopee_return_cron_store()
            if not return_store:
                return False
            identity_key = f'shopee_return_sync:{self.id}'
            if self.env.context.get('shopee_webhook_inbox'):
                identity_key = f"shopee_return_recon:{self.id}:{payload_data.get('ordersn') or ''}"
            return_store.with_company(self.company_id).with_delay(
                identity_key=identity_key,
                description=f'{self.name}: Shopee Return reconcile (TO_RETURN)',
                channel='root.shopee',
            )._shopee_sync_returns(hours_back=2)
        return True

    def _shopee_wait_for_return_origin(self, return_sn, ordersn, origin_wait):
        """Re-check the return later, in a new job, once the origin order import has run."""
        if origin_wait >= SHOPEE_RETURN_ORIGIN_MAX_WAITS or self.env['omni.shopee.order.skipped'].search_count([
            ('store_id', '=', self.id), ('order_sn', '=', ordersn), ('state', '=', 'import_requested')
        ]):
            # Remember only eligible requested origins or exhausted waits, on the accounting-only model.
            self.env['omni.shopee.order.skipped.return'].sudo()._shopee_remember(self, ordersn, return_sn)
        if origin_wait >= SHOPEE_RETURN_ORIGIN_MAX_WAITS:
            _logger.warning(
                "Shopee return %s: origin order %s still missing after %s checks, "
                "waiting for the next reconcile run",
                return_sn, ordersn, origin_wait,
            )
            return
        self.with_company(self.company_id).with_delay(
            eta=SHOPEE_RETURN_ORIGIN_WAIT_SECONDS,
            identity_key=f'shopee_return_wait:{self.id}:{return_sn}',
            description=f'{self.name}: Shopee Process Return {return_sn} (waiting for origin {ordersn})',
            channel='root.shopee',
        )._shopee_process_return(return_sn=return_sn, origin_wait=origin_wait + 1)

    def _shopee_hold_return_for_skipped_origin(self, return_sn, ordersn):
        """Spec 4c: the return of an order the ship cut-off skipped is remembered, and not chased while that
        order belongs to the legacy system or waits for accounting. Returns True when processing must stop."""
        # Read the skipped-origin decision without granting operational users accounting permissions.
        skipped = self.env['omni.shopee.order.skipped'].sudo().search([
            ('store_id', '=', self.id), ('order_sn', '=', ordersn)], limit=1)
        if not skipped or skipped.state == 'import_requested':
            return False
        # Persist the pending return without elevating the store or its jobs.
        self.env['omni.shopee.order.skipped.return'].sudo()._shopee_remember(self, ordersn, return_sn)
        _logger.info("Shopee return %s: origin order %s was skipped at go-live (%s), kept for the "
                     "pre-go-live return report", return_sn, ordersn, skipped.state)
        return True

    def _omni_post_create_order(self, order, data):
        result = super()._omni_post_create_order(order, data)
        if self.channel == 'shopee' and order:
            order_sn = data.get('id') or data.get('ref')
            if order_sn:
                # Pending-return lookup is elevated; the queued store retains the caller's permissions.
                self.env['omni.shopee.order.skipped.return'].sudo()._shopee_enqueue_replay(self, order_sn)
        return result

    def _shopee_replay_pending_return(self, pending_id):
        """Replay a remembered return once its origin exists and write the explicit outcome on the row.
        An empty answer from Shopee is transient: the job retries and, after the last try, ends failed in the job
        list while the row stays 'pending'."""
        self.ensure_one()
        self.check_access('read')
        self = self.with_company(self.company_id)  # pylint: disable=self-cls-assignment
        # Replay may read/write the accounting-only row, limited to this store.
        pending = self.env['omni.shopee.order.skipped.return'].sudo().browse(pending_id).exists()
        if not pending or pending.processed_at:
            return False
        if pending.store_id.id != self.id:
            raise AccessError(self.env._('The return request does not belong to this store.'))
        detail = self.adapter.get_return_detail(pending.return_sn)
        if not detail:
            raise_transient_error(self.env, self.env._(
                'Shopee has not returned details for return request %s; try again later.', pending.return_sn),
                seconds=600)
        if detail['order_sn'].strip() != pending.order_sn:
            raise ShopeeResponseFormatError('get_return_detail', 'order_sn')
        # one fetch: the processing and the outcome below read the same answer
        # A pending-return replay must not elevate the ordinary origin-import pipeline.
        if detail.get('status') == 'CANCELLED' or self.env['sale.order']._omni_from_external(
                self, pending.order_sn, raise_error=False):
            self._shopee_process_return(return_sn=pending.return_sn, detail=detail)
        result, reason, return_order = self._shopee_replay_outcome(pending, detail)
        pending.write({
            'replay_result': result,
            'replay_reason': reason,
            'return_order_id': return_order.id,
            'processed_at': fields.Datetime.now() if result in ('done', 'closed') else False,
        })
        return result

    def _shopee_replay_outcome(self, pending, detail):
        """(result, reason, return order) after a replay (spec rev.9.2, 4c). Only 'done' (confirmed return order)
        and 'closed' (request cancelled, nothing left in Odoo) end it; every other case stays 'pending'."""
        # sudo: outcome lookup of the pending return in this company; operational users lack ACL.
        return_order = self.env['sale.order'].sudo().search([
            ('omni_shopee_return_sn', '=', pending.return_sn), ('company_id', '=', self.company_id.id)], limit=1)
        status = detail.get('status')
        if status == 'CANCELLED':
            if not return_order:
                return 'closed', self.env._(
                    'Shopee cancelled the return request; no return order exists, so no action is '
                    'needed.'), return_order
            if return_order.state == 'cancel':
                return 'closed', self.env._(
                    'Shopee cancelled the return request; return order %s is cancelled.',
                    return_order.name), return_order
            return 'pending', self.env._(
                'Shopee cancelled the return request but return order %s could not be cancelled; see activities '
                'on the order.', return_order.name), return_order
        if status not in SHOPEE_RETURN_CREATABLE_STATUSES:
            return 'pending', self.env._(
                'Return request status "%s" is not supported yet; click "Reprocess" after Shopee updates it.',
                status or self.env._('empty')), return_order
        origin = self.env['sale.order']._omni_from_external(self, pending.order_sn, raise_error=False)
        if not origin:
            return 'pending', self.env._('Original order %s is not yet in Odoo.', pending.order_sn), return_order
        if origin.state == 'cancel':
            return 'pending', self.env._(
                'Original order %s is cancelled in Odoo; an accountant must review the return request.',
                origin.name), return_order
        if not return_order:
            return 'pending', self.env._(
                'Cannot create the return order: no request items match original order %s; see activities on the '
                'original order.', origin.name), return_order
        if return_order.state in ('sale', 'done'):
            return 'done', self.env._('Return order %s is confirmed.', return_order.name), return_order
        todo = ', '.join(return_order.activity_ids.mapped('summary')) or self.env._('confirm the return order')
        return 'pending', self.env._(
            'Return order %(order)s is still in draft; action needed: %(todo)s',
            order=return_order.name, todo=todo), return_order

    @api.model
    def _cron_shopee_sync_returns(self, hours_back=168):
        if not self._omni_cron_user_is_safe(
                'omni_shopee_return.ir_cron_shopee_sync_returns, '
                'omni_shopee_return.ir_cron_shopee_sync_returns_daily'):
            return False
        integrations = self.search([('channel', '=', 'shopee'), ('state', '=', 'active')])
        for integration in integrations:
            try:
                with self.env.cr.savepoint():
                    integration.with_company(integration.company_id)._shopee_sync_returns(hours_back=hours_back)
            except Exception as ex:  # pylint: disable=broad-exception-caught
                # The next cron retries this shop; preserve other shops' queued work.
                _logger.warning("Shopee return sync failed for store %s (%s).", integration.id, type(ex).__name__)
        return None

    def _shopee_sync_returns(self, hours_back=168, start_page=0, update_time_from=None, update_time_to=None):
        """Reconcile Shopee returns; past the page cap, a follow-up job continues over the same time window."""
        self.ensure_one()
        self.check_access('read')
        self = self.with_company(self.company_id)  # pylint: disable=self-cls-assignment
        update_time_to = int(time.time() if update_time_to is None else update_time_to)
        update_time_from = int(update_time_to - int(hours_back * 3600) if update_time_from is None
                               else update_time_from)
        page_no = max(int(start_page or 0), 0)
        more = True
        max_pages = const.RETURN_LIST_MAX_PAGES
        end_page = page_no + max_pages
        while more and page_no < end_page:
            returns_data, more = self.adapter.get_return_list(
                page_no=page_no,
                page_size=const.RETURN_LIST_PAGE_SIZE,
                update_time_from=update_time_from,
                update_time_to=update_time_to,
            )
            if more and not returns_data:
                _logger.warning("Shopee return sync for store %s: page %s is empty but more=True, stopping.",
                                self.id, page_no)
                return
            for item in returns_data:
                return_sn = item.get('return_sn')
                if not return_sn:
                    continue
                self.with_company(self.company_id).with_delay(
                    identity_key=f'shopee_return:{self.id}:{return_sn}',
                    description=f'{self.name}: Shopee Process Return {return_sn}',
                    channel='root.shopee',
                )._shopee_process_return(return_sn=return_sn)
            page_no += 1
        if more:
            self.sudo(False).with_company(self.company_id).with_delay(
                identity_key=f'shopee_return_sync:{self.id}:{update_time_from}:{update_time_to}:{page_no}',
                description=f'{self.name}: Shopee Return reconcile (from page {page_no})',
                channel='root.shopee',
            )._shopee_sync_returns(
                start_page=page_no, update_time_from=update_time_from, update_time_to=update_time_to)
