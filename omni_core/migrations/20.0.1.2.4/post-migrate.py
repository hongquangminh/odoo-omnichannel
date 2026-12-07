# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Verify the mapping indexes installed by the Odoo ORM."""
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Fail the upgrade if the expected unique indexes are missing or invalid."""
    if not version:
        return
    cr.execute("""
        SELECT indexrelid::regclass::text, pg_get_expr(indpred, indrelid)
        FROM pg_index
        WHERE indrelid = 'omni_external_mapping'::regclass AND indisunique AND indisvalid
    """)
    indexes = dict(cr.fetchall())
    code_index = "omni_external_mapping_code_uniq"
    has_code_index = code_index in indexes and indexes[code_index] is None
    res_predicate = indexes.get("omni_external_mapping_res_uniq")
    if (
        not has_code_index
        or not res_predicate or "'product.product'" not in res_predicate or "'product.template'" not in res_predicate
        or "omni_external_mapping_reference_uniq" in indexes
    ):
        raise RuntimeError("External mapping indexes did not upgrade to the expected configuration.")
    cr.execute("SELECT COUNT(*) FROM omni_external_mapping")
    _logger.info("Verified external mapping indexes after upgrade (%s mapping rows)", cr.fetchone()[0])
