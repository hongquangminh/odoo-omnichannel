# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Canonicalize stored seller_vat values to digits-only after checking for collisions."""
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Ensure no two fee invoices collide once seller_vat formatting is stripped, then normalize."""
    if not version:
        return
    cr.execute("LOCK TABLE omni_shopee_fee_invoice IN SHARE ROW EXCLUSIVE MODE")
    cr.execute("""
        SELECT COUNT(*) FROM (
            SELECT 1 FROM omni_shopee_fee_invoice
            GROUP BY COALESCE(NULLIF(regexp_replace(seller_vat, '\\D', '', 'g'), ''), seller_vat),
                     form_code, series, number
            HAVING COUNT(*) > 1
        ) duplicates
    """)
    (collisions,) = cr.fetchone()
    if collisions:
        raise RuntimeError(
            f"Found {collisions} duplicate Shopee fee invoice key(s) after canonicalizing seller_vat; "
            "resolve them before upgrading."
        )
    cr.execute("""
        UPDATE omni_shopee_fee_invoice
           SET seller_vat = regexp_replace(seller_vat, '\\D', '', 'g')
         WHERE seller_vat ~ '\\D'
           AND regexp_replace(seller_vat, '\\D', '', 'g') <> ''
    """)
    if cr.rowcount:
        _logger.info("Canonicalized seller_vat on %s Shopee fee invoice(s).", cr.rowcount)
