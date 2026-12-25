# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-function-docstring,too-many-locals
"""Shopee order parser converting raw channel payload to omnichannel contract."""

from datetime import datetime, timezone
import logging
import math
import unicodedata

from odoo.exceptions import ValidationError
from odoo.tools import LazyTranslate

from . import const
from .product_code import build_product_code, pick_sku

_logger = logging.getLogger(__name__)
_lt = LazyTranslate(__name__, default_lang='en_US')


def _unmask(value):
    """Treat masked strings (e.g. '****') as missing."""
    if isinstance(value, str) and value.strip() and not value.strip().strip('*'):
        return ''
    return value


_COD_LABELS = frozenset({'cash on delivery', 'cod', 'thanh toán khi nhận hàng'})
_PREPAID_LABELS = frozenset({
    'apple pay', 'atm / internet banking', 'bank app', 'bank transfer', 'credit / debit card',
    'domestic napas card', 'payment waived', 'pay via qr', 'shopeepay', 'shopeepay linked bank account',
    'spaylater', 'thanh toán được miễn',
})
# Label the parser itself stores when Shopee returned no payment_method: nothing is known about the payment.
_FALLBACK_LABEL = 'Shopee'


def payment_type_of(payment_method):
    """Classify a Shopee payment label as ``cod``, ``online`` or ``unknown``.

    Case-insensitive, trimmed, Unicode-normalised. Empty labels and the parser's own fallback label are
    ``unknown``, as is any label not in the known COD or prepaid sets. Also used to backfill orders imported
    before the classification existed, so it reads the stored label only (never calls the Shopee API).
    """
    label = ' '.join(unicodedata.normalize('NFC', str(payment_method or '')).split()).casefold()
    if not label or label == _FALLBACK_LABEL.casefold():
        return 'unknown'
    if label in _COD_LABELS:
        return 'cod'
    if label in _PREPAID_LABELS:
        return 'online'
    return 'unknown'


def _number(value, key):
    """Reject invalid channel values without echoing raw input in errors."""
    error = f'Invalid Shopee number: {key}'
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(error) from None
    if isinstance(value, bool) or not math.isfinite(number):
        raise ValueError(error)
    return number


def _amount(data, key):
    value = (data or {}).get(key)
    return 0.0 if value is None or value == '' else _number(value, key)


def is_returned(order_income, buyer_payment_info):
    """Return True if the order has been returned/refunded."""
    return bool(buyer_payment_info) and bool(_amount(order_income, 'seller_return_refund'))


def order_total_adjustments(order_income, buyer_payment_info):
    """Calculate (shopee, third_party, charges) adjustments for total_amount."""
    if is_returned(order_income, buyer_payment_info):
        shopee = (
            -_amount(buyer_payment_info, 'shopee_voucher')
            - _amount(buyer_payment_info, 'shopee_coins_redeemed')
            - _amount(buyer_payment_info, 'ads_voucher_discount')
        )
        third_party = -_amount(buyer_payment_info, 'credit_card_promotion')
    else:
        shopee = _amount(order_income, 'voucher_from_shopee') + _amount(order_income, 'coins')
        promotion = max(_amount(order_income, 'payment_promotion'), _amount(order_income, 'credit_card_promotion'))
        third_party = promotion + _amount(order_income, 'voucher_from_external_party')
    charges = _amount(buyer_payment_info, 'shopeevip_subtotal') + _amount(buyer_payment_info, 'insurance_premium')
    return shopee, third_party, charges


def get_streets_from_full_address(address_dict):
    """Split full_address into street and street2 while removing city, state, region, zipcode components."""
    if not address_dict:
        return '', False
    if not address_dict.get('full_address'):
        return address_dict.get('street', ''), address_dict.get('street2', False)

    full_addr = address_dict['full_address']
    blocks = [b.strip() for b in full_addr.split(',') if b.strip()]
    for key in ['city', 'state', 'region', 'zipcode']:
        val = str(address_dict.get(key) or '').strip()
        if val and val in blocks:
            blocks.remove(val)

    if not blocks:
        return full_addr, False

    middle_index = math.ceil(len(blocks) / 2)
    street = ', '.join(blocks[:middle_index])
    street2 = ', '.join(blocks[middle_index:]) if middle_index < len(blocks) else False
    return street, street2


class ShopeeOrderParser:
    """Parser for Shopee raw order payloads conforming to Task 5 Order Contract."""

    def __init__(self, raw_data, settings=None, env=None):
        self._env = env
        self.raw_data = raw_data or {}
        self.settings = settings or {}

    def parse(self) -> dict:
        order_sn = str(self.raw_data.get('order_sn') or '')
        package_list = self.raw_data.get('package_list') or []
        if len(package_list) > 1:
            _logger.warning(
                "Order %s has %s packages. Phase 3 only supports single-package fulfillment.",
                order_sn, len(package_list),
            )
            term = _lt(
                'Order %(order)s has multiple packages (%(count)s). '
                'Split-package fulfillment is not supported in Phase 3.',
                order=order_sn, count=len(package_list),
            )
            raise ValidationError(self._env._(term) if self._env is not None else str(term))

        fulfillment_flag = self.raw_data.get('fulfillment_flag') or 'fulfilled_by_local_seller'
        shopee_fulfillment_type = const.FULFILLMENT_TYPE_MAPPING.get(fulfillment_flag, 'fbm')

        order_status = self.raw_data.get('order_status') or ''
        create_time = self.raw_data.get('create_time')
        if create_time:
            dt = datetime.fromtimestamp(create_time, tz=timezone.utc)
            date_order = dt.strftime('%Y-%m-%d %H:%M:%S')
        else:
            date_order = datetime.now(tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

        update_time = self.raw_data.get('update_time')
        if update_time:
            dt_update = datetime.fromtimestamp(update_time, tz=timezone.utc)
            status_time = dt_update.strftime('%Y-%m-%d %H:%M:%S')
        else:
            status_time = None

        currency = (
            self.raw_data.get('currency')
            or self.settings.get('currency')
            or 'VND'
        )
        payment_method = self.raw_data.get('payment_method')
        if not payment_method:
            _logger.warning('Shopee order %s has no payment_method; using "Shopee".', order_sn)
            payment_method = _FALLBACK_LABEL
        elif payment_method.strip().casefold() != _FALLBACK_LABEL.casefold() and payment_type_of(
            payment_method
        ) == 'unknown':
            _logger.warning(
                'Shopee order %s has unrecognised payment_method %r; classified as unknown.',
                order_sn, payment_method,
            )

        shopee, third_party, charges = order_total_adjustments(
            self.raw_data.get('order_income'), self.raw_data.get('buyer_payment_info')
        )
        total_amount = _amount(self.raw_data, 'total_amount') + shopee + third_party - charges
        is_cancelled = order_status == 'CANCELLED'

        customer_data, billing_data, shipping_data = self._parse_contacts()
        lines, discounts = self._parse_lines(order_sn)
        delivery_dict, delivery_data = self._parse_delivery_data()

        return {
            'id': order_sn,
            'ref': order_sn,
            'date_order': date_order,
            'amount_total': total_amount,
            'currency': currency,
            'payment_method': payment_method,
            'payment_type': payment_type_of(payment_method),
            'payment_methods': [payment_method],
            'status': order_status,
            'status_time': status_time,
            'current_order_state': order_status,
            'order_workflow_states': [order_status] if order_status else [],
            'is_cancelled': is_cancelled,
            'is_returned': bool(_amount(self.raw_data.get('order_income'), 'seller_return_refund')),
            'customer': customer_data,
            'billing': billing_data,
            'shipping': shipping_data,
            'lines': lines,
            'discounts': discounts,
            'delivery': delivery_dict,
            'delivery_data': delivery_data,
            'channel_data': {
                'order_sn': order_sn,
                'shopee_fulfillment_type': shopee_fulfillment_type,
            },
            'shopee_fulfillment_type': shopee_fulfillment_type,
            'gift_data': {},
            'discount_data': {},
        }

    def _parse_contacts(self):
        recipient = {k: _unmask(v) for k, v in (self.raw_data.get('recipient_address') or {}).items()}
        buyer_username = self.raw_data.get('buyer_username') or ''
        buyer_user_id = str(self.raw_data.get('buyer_user_id') or '')

        street, street2 = get_streets_from_full_address(recipient)
        shipping_data = {
            'id': buyer_user_id,
            'name': recipient.get('name') or buyer_username,
            'person_name': recipient.get('name') or buyer_username,
            'phone': recipient.get('phone') or '',
            'street': street,
            'street2': street2 or '',
            'city': recipient.get('city') or '',
            'state': recipient.get('state') or '',
            'zip': recipient.get('zipcode') or '',
            'country_code': recipient.get('region') or 'VN',
        }

        customer_data = {
            **shipping_data,
            'id': buyer_user_id,
            'name': buyer_username or shipping_data['name'],
            'person_name': buyer_username or shipping_data['name'],
        }
        billing_data = dict(shipping_data)
        return customer_data, billing_data, shipping_data

    def _escrow_bundle_items(self):
        items = {}
        for escrow_item in (self.raw_data.get('order_income') or {}).get('items') or []:
            if escrow_item.get('activity_id'):
                key = (escrow_item.get('item_id'), escrow_item.get('model_id') or 0, escrow_item['activity_id'])
                items.setdefault(key, []).append(escrow_item)
        return items

    def _parse_lines(self, order_sn):
        del order_sn
        lines = []
        bundle_items = self._escrow_bundle_items()
        item_list = self.raw_data.get('item_list') or []
        for item in item_list:
            item_id = item.get('item_id')
            model_id = item.get('model_id') or 0
            item_name = (item.get('item_name') or '').strip()
            line_id = build_product_code(item_id, model_id)
            sku = pick_sku(item) if model_id else (item.get('item_sku') or '').strip()
            model_name = (item.get('model_name') or '').strip() if model_id else ''
            name = f'{item_name} - {model_name}' if model_name else item_name

            raw_qty = item.get('model_quantity_purchased')
            try:
                qty = _number(raw_qty, 'model_quantity_purchased') if raw_qty is not None else 1.0
            except ValueError:
                qty = 0.0
            if qty <= 0:
                term = _lt('Order line quantity must be greater than zero.')
                raise ValidationError(self._env._(term) if self._env is not None else str(term))
            orig_price = _amount(item, 'model_original_price')
            disc_raw = item.get('model_discounted_price')
            disc_price = _number(disc_raw, 'model_discounted_price') if disc_raw is not None else orig_price
            discount_total = (orig_price - disc_price) * qty
            if item.get('promotion_type') == 'bundle_deal' and not disc_price:
                escrow_items = bundle_items.get((item_id, model_id, item.get('promotion_id')))
                discount_total = 0.0
                if escrow_items:
                    discount_total = orig_price * qty - _amount(escrow_items.pop(0), 'discounted_price')
            elif disc_raw == 0 and orig_price > 0:
                discount_total = orig_price * qty

            if discount_total > 0 and orig_price > 0:
                pct = round(discount_total / (orig_price * qty) * 100.0, 2)
                discount_dict = {
                    'discount_percent': pct,
                    'discount_amount': round(discount_total, 2),
                    'discount_amount_tax_incl': round(discount_total, 2),
                    'discount_allocations': [],
                }
            else:
                pct = 0.0
                discount_dict = {}

            lines.append({
                'id': line_id,
                'product_code': line_id,
                'product_id': line_id,
                'sku': sku,
                'reference': sku,
                'name': name,
                'qty': qty,
                'product_uom_qty': qty,
                'price_unit': orig_price or disc_price,
                'price_unit_tax_incl': orig_price or disc_price,
                'discount_amount': round(discount_total, 2),
                'discount': discount_dict,
                'taxes': [],
            })

        discounts = []
        income = self.raw_data.get('order_income') or {}
        payment = self.raw_data.get('buyer_payment_info') or {}
        if is_returned(income, payment):
            seller_voucher = -_amount(payment, 'seller_voucher')
        else:
            seller_voucher = _amount(income, 'voucher_from_seller')

        if seller_voucher > 0:
            discounts.append({
                'name': (self._env._(_lt('Shopee Seller Voucher')) if self._env is not None
                         else str(_lt('Shopee Seller Voucher'))),
                'amount': seller_voucher,
            })

        return lines, discounts

    def _parse_delivery_data(self):
        carrier_name = self.raw_data.get('shipping_carrier') or 'Shopee Shipping'
        income = self.raw_data.get('order_income') or {}
        payment = self.raw_data.get('buyer_payment_info') or {}

        if is_returned(income, payment):
            shipping_cost = _amount(payment, 'shipping_fee')
        elif income.get('buyer_paid_shipping_fee') is not None:
            shipping_cost = _amount(income, 'buyer_paid_shipping_fee')
        elif self.raw_data.get('actual_shipping_fee_confirmed'):
            shipping_cost = _amount(self.raw_data, 'actual_shipping_fee')
        else:
            shipping_cost = _amount(self.raw_data, 'estimated_shipping_fee')

        delivery_dict = {
            'carrier': carrier_name,
            'amount': shipping_cost,
        }
        delivery_data = {
            'carrier': {'id': carrier_name, 'name': carrier_name},
            'shipping_cost': shipping_cost,
            'taxes': [],
            'delivery_notes': '',
            'discount': {},
        }
        return delivery_dict, delivery_data
