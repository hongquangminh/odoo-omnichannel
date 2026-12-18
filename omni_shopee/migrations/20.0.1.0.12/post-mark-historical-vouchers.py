# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Backfill omni_tax_alloc_type='voucher' on historical Shopee order voucher lines."""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)
_BATCH_SIZE = 500


def _is_legacy_item_discount(line, product_line):
    """Return True when a legacy discount line names the preceding product line."""
    name = line.name or ''
    if not name:
        return False
    product = product_line.product_id
    return bool(
        (product.display_name and product.display_name in name)
        or (product.default_code and f'[{product.default_code}]' in name)
        or (product_line.name and product_line.name in name)
    )


def _is_candidate_voucher_line(line, discount_product, excluded_products):
    """Return True when ``line`` matches the unsplit historical voucher criteria."""
    return bool(
        not line.omni_tax_alloc_type
        and not line.omni_external_id
        and not line.is_delivery
        and line.product_uom_qty > 0
        and line.price_unit < 0
        and discount_product
        and line.product_id == discount_product
        and line.product_id not in excluded_products
    )


def _collect_order_voucher_ids(order):
    """Walk ``order`` lines in display order and return IDs of order-level voucher lines."""
    store = order.omni_store_id
    discount_product = store.discount_product_id
    corrections = store.positive_price_difference_product_id | store.negative_price_difference_product_id
    excluded_products = corrections | store.fallback_product_id
    last = None
    voucher_ids = []
    for line in order.order_line.filtered(lambda ol: not ol.display_type).sorted(lambda ol: (ol.sequence, ol.id)):
        if line.omni_tax_alloc_type == 'price_difference':
            continue
        is_discount = (
            line.omni_tax_alloc_type == 'voucher'
            or (line.omni_external_id or '').endswith('-discount')
            or (discount_product and line.product_id == discount_product)
        )
        if is_discount:
            if (
                _is_candidate_voucher_line(line, discount_product, excluded_products)
                and not (last and _is_legacy_item_discount(line, last))
            ):
                voucher_ids.append(line.id)
            continue
        if line.is_delivery or not line.product_uom_qty or (corrections and line.product_id in corrections):
            continue
        last = line
    return voucher_ids


def migrate(cr, version):
    """Mark historical Shopee order-level voucher lines that carry clear evidence.

    Prefilters candidate orders in SQL, then walks each order's lines in display order to exclude
    legacy item-level discounts (identified by the preceding product's name or SKU) before
    backfilling ``omni_tax_alloc_type = 'voucher'`` in batches.
    """
    if not version:
        return
    cr.execute("""
        SELECT DISTINCT sol.order_id
          FROM sale_order_line AS sol
          JOIN sale_order AS so ON so.id = sol.order_id
          JOIN omni_store AS st ON st.id = so.omni_store_id
         WHERE st.channel = 'shopee'
           AND st.discount_product_id IS NOT NULL
           AND sol.product_id = st.discount_product_id
           AND sol.omni_tax_alloc_type IS NULL
           AND sol.omni_external_id IS NULL
           AND sol.display_type IS NULL
           AND NOT COALESCE(sol.is_delivery, FALSE)
           AND sol.product_uom_qty > 0
           AND sol.price_unit < 0
           AND sol.product_id IS DISTINCT FROM st.positive_price_difference_product_id
           AND sol.product_id IS DISTINCT FROM st.negative_price_difference_product_id
           AND sol.product_id IS DISTINCT FROM st.fallback_product_id
    """)
    order_ids = [row[0] for row in cr.fetchall()]
    if not order_ids:
        _logger.info('Shopee historical voucher migration: marked=0')
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    marked = 0
    for start in range(0, len(order_ids), _BATCH_SIZE):
        to_mark = []
        for order in env['sale.order'].browse(order_ids[start:start + _BATCH_SIZE]):
            to_mark.extend(_collect_order_voucher_ids(order))
        if to_mark:
            cr.execute(
                "UPDATE sale_order_line SET omni_tax_alloc_type = 'voucher' WHERE id = ANY(%s)",
                (to_mark,),
            )
            marked += cr.rowcount
    _logger.info('Shopee historical voucher migration: marked=%s', marked)
