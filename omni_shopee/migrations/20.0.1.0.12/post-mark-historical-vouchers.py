# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Backfill omni_tax_alloc_type='voucher' on historical Shopee order voucher lines."""
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Mark historical Shopee order-level voucher lines that carry clear evidence.

    Only updates lines on Shopee orders matching the store's discount product with no external
    item ID (excluding item-level '-discount' lines), positive quantity, negative unit price
    (excluding returns and positive lines), no display/delivery flag, no existing classification,
    and no collision with price-difference or fallback products.
    """
    if not version:
        return
    cr.execute("""
        UPDATE sale_order_line AS sol
           SET omni_tax_alloc_type = 'voucher'
          FROM sale_order AS so
          JOIN omni_store AS st ON st.id = so.omni_store_id
         WHERE sol.order_id = so.id
           AND st.channel = 'shopee'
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
    _logger.info('Shopee historical voucher migration: marked=%s', cr.rowcount)
