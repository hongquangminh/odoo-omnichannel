# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Backfill omni_tax_alloc_type='voucher' on historical Shopee order voucher lines."""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)
_BATCH_SIZE = 500


def _is_legacy_item_discount(line, product_line):
    """Match the item reference in the old importer description, even after a product header."""
    description = (line.name or '').strip().rsplit('\n', 1)[-1]
    product = product_line.product_id
    if product.default_code and f'[{product.default_code}]' in description:
        return True
    # The legacy importer used "Discount for %s". The newer, localized format uses a colon.
    # A bare substring such as "Voucher" inside "Shopee Seller Voucher" proves nothing.
    if description.startswith('Discount for '):
        item = description.removeprefix('Discount for ')
    else:
        item = description.partition(': ')[2]
    return bool(item and item in (product.display_name, product_line.name))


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


def _classify_order_discounts(order):
    """Walk ``order`` lines in display order and classify unmarked historical discount lines.

    Returns ``(voucher_ids, item_discounts)`` where ``voucher_ids`` are order-level voucher line
    IDs and ``item_discounts`` are ``(line_id, external_id)`` pairs for legacy item-level
    discounts (using ``<origin_ext>-discount`` when available, else ``legacy-line-<id>-discount``).
    """
    store = order.omni_store_id
    discount_product = store.discount_product_id
    corrections = store.positive_price_difference_product_id | store.negative_price_difference_product_id
    excluded_products = corrections | store.fallback_product_id
    last = None
    voucher_ids = []
    item_discounts = []
    for line in order.order_line.filtered(lambda ol: not ol.display_type).sorted(lambda ol: (ol.sequence, ol.id)):
        if line.omni_tax_alloc_type == 'price_difference':
            continue
        is_discount = (
            line.omni_tax_alloc_type == 'voucher'
            or (line.omni_external_id or '').endswith('-discount')
            or (discount_product and line.product_id == discount_product)
        )
        if is_discount:
            if _is_candidate_voucher_line(line, discount_product, excluded_products):
                if last and _is_legacy_item_discount(line, last):
                    ext_id = (
                        f'{last.omni_external_id}-discount'
                        if last.omni_external_id
                        else f'legacy-line-{last.id}-discount'
                    )
                    item_discounts.append((line.id, ext_id))
                else:
                    voucher_ids.append(line.id)
            continue
        if line.is_delivery or not line.product_uom_qty or (corrections and line.product_id in corrections):
            continue
        last = line
    return voucher_ids, item_discounts


def migrate(cr, version):
    """Persist durable markers on historical Shopee voucher and legacy item-discount lines.

    Prefilters candidate orders in SQL, then walks each order's lines in display order:
    - Order-level vouchers receive ``omni_tax_alloc_type = 'voucher'``.
    - Legacy item-level discounts (identified by the preceding product's name or SKU) receive
      a durable ``-discount`` external ID so return pricing and P&L survive later changes to
      ``discount_product_id``.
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
        _logger.info('Shopee historical voucher migration: vouchers=0, item_discounts=0')
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    marked_vouchers = 0
    marked_items = 0
    for start in range(0, len(order_ids), _BATCH_SIZE):
        to_mark_vouchers = []
        to_mark_items = []
        for order in env['sale.order'].browse(order_ids[start:start + _BATCH_SIZE]):
            vouchers, items = _classify_order_discounts(order)
            to_mark_vouchers.extend(vouchers)
            to_mark_items.extend(items)
        if to_mark_vouchers:
            cr.execute(
                "UPDATE sale_order_line SET omni_tax_alloc_type = 'voucher' WHERE id = ANY(%s)",
                (to_mark_vouchers,),
            )
            marked_vouchers += cr.rowcount
        if to_mark_items:
            line_ids = [item_id for item_id, _ext in to_mark_items]
            ext_ids = [ext_id for _item_id, ext_id in to_mark_items]
            cr.execute(
                """
                UPDATE sale_order_line AS sol
                   SET omni_external_id = v.ext_id
                  FROM UNNEST(%s::int[], %s::text[]) AS v(id, ext_id)
                 WHERE sol.id = v.id
                   AND sol.omni_external_id IS NULL
                """,
                (line_ids, ext_ids),
            )
            marked_items += cr.rowcount
    _logger.info(
        'Shopee historical voucher migration: vouchers=%s, item_discounts=%s',
        marked_vouchers,
        marked_items,
    )
