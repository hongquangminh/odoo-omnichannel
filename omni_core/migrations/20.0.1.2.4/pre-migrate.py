# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Check mapping integrity before relaxing the product indexes."""
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Leave the existing indexes in place if legacy mappings fail validation."""
    if not version:
        return
    cr.execute("LOCK TABLE omni_external_mapping IN SHARE ROW EXCLUSIVE MODE")
    cr.execute("""
        SELECT
            (SELECT COUNT(*) FROM omni_external_mapping),
            (SELECT COUNT(*) FROM (
                SELECT 1 FROM omni_external_mapping
                GROUP BY store_id, res_model, code HAVING COUNT(*) > 1
            ) duplicate_codes),
            (SELECT COUNT(*) FROM (
                SELECT 1 FROM omni_external_mapping
                WHERE res_model NOT IN ('product.product', 'product.template')
                GROUP BY store_id, res_model, res_id HAVING COUNT(*) > 1
            ) duplicate_resources),
            (SELECT COUNT(*) FROM (
                SELECT 1 FROM omni_external_mapping
                WHERE res_model = 'product.product' AND reference IS NOT NULL AND reference <> ''
                GROUP BY store_id, reference HAVING COUNT(DISTINCT res_id) > 1
            ) conflicting_references)
    """)
    rows, codes, resources, references = cr.fetchone()
    _logger.info(
        "Checked %s external mappings before upgrade: %s duplicate codes, %s duplicate non-product records, "
        "%s SKUs assigned to different products", rows, codes, resources, references,
    )
    if codes or resources or references:
        raise RuntimeError("Resolve external mapping conflicts before enabling multiple product listings.")
    cr.execute("DROP INDEX IF EXISTS omni_external_mapping_reference_uniq")
    cr.execute("DROP INDEX IF EXISTS omni_external_mapping_res_uniq")
