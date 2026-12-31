# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=consider-merging-classes-inherited
# pylint: disable=abstract-method,no-member,protected-access,too-many-locals,too-many-branches
# pylint: disable=too-many-return-statements
# pylint: disable=import-error,no-name-in-module
"""Shopee return refund-amount, net pricing, and quantity-allocation helpers."""
import math

from markupsafe import Markup

from odoo import Command, models
from odoo.tools.float_utils import float_compare

from odoo.addons.omni_shopee.product_code import build_product_code, pick_sku


class OmniStore(models.Model):
    """Shopee return pricing, item matching, and quantity allocation on omni.store."""

    _inherit = 'omni.store'

    def _shopee_normalize_refund_amount(self, raw_amount):
        """Safely convert Shopee refund_amount to float or None."""
        if raw_amount is None or isinstance(raw_amount, bool):
            return None
        try:
            amount = float(raw_amount)
        except (ValueError, TypeError, OverflowError):
            return None
        return amount if math.isfinite(amount) else None

    def _shopee_normalize_return_solution(self, raw_solution):
        if str(raw_solution) in ('RETURN_AND_REFUND', '0'):
            return 'RETURN_AND_REFUND'
        if str(raw_solution) in ('REFUND_ONLY', '1'):
            return 'REFUND_ONLY'
        return None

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

    def _shopee_return_net_unit_prices(self, origin):
        """Net unit price of each product line of ``origin``: what Shopee takes back for one returned unit.

        Shopee deducts a returned item at its price after the item's own seller discount, and re-allocates
        the shop voucher to the items that remain; so a returned unit gives back its item discount and its
        share of the voucher. The import writes each item discount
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

    def _shopee_match_return_item(self, lines, item):
        code = build_product_code(item.get('item_id'), item.get('model_id'))
        product = self.env['product.product']._omni_from_external(self, code, raise_error=False)
        matches = lines.filtered(lambda line: line.product_id == product) if product else lines.browse()
        if not matches:
            sku = pick_sku(item)
            if sku:
                matches = lines.filtered(lambda line: line.product_id.default_code == sku)
        return matches

    @staticmethod
    def _shopee_return_item_quantity(item):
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
        return qty

    def _shopee_return_item_quantities(self, origin_lines, items):
        quantities = {}
        for item in items:
            qty = self._shopee_return_item_quantity(item)
            if qty is None:
                return None
            product = self._shopee_match_return_item(origin_lines, item).product_id
            if len(product) != 1:
                return None
            quantities[product] = quantities.get(product, 0) + qty
        return quantities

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
