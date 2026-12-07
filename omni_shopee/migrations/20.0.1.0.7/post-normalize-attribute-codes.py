# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Normalize Shopee attribute mapping codes without choosing a winner on collisions."""

from collections import defaultdict
import logging

from odoo.addons.omni_shopee.product_code import normalize_attribute_code_part

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Keep every row in an overlapping group, including existing canonical codes."""
    if not version:
        return
    cr.execute("""
        SELECT mapping.id, mapping.store_id, mapping.res_model, mapping.res_id, mapping.code, mapping.name
          FROM omni_external_mapping AS mapping
          JOIN omni_store AS store ON store.id = mapping.store_id
         WHERE store.channel = 'shopee'
           AND mapping.res_model IN ('product.attribute', 'product.attribute.value')
         ORDER BY mapping.id
    """)
    by_code = defaultdict(list)
    for mapping_id, store_id, res_model, res_id, old_code, name in cr.fetchall():
        new_code = normalize_attribute_code_part(old_code)
        by_code[store_id, res_model, new_code].append((mapping_id, res_id, old_code, name))

    changes = {}
    collision_groups = 0
    for (store_id, res_model, new_code), rows in by_code.items():
        if len(rows) > 1:
            collision_groups += 1
            _logger.warning(
                'Shopee attribute mapping collision: store_id=%s res_model=%s code=%r; '
                'preserved records (mapping_id, res_id, name)=%r',
                store_id, res_model, new_code, [(mapping_id, res_id, name) for mapping_id, res_id, _, name in rows],
            )
            continue

        mapping_id, _, old_code, _ = rows[0]
        if old_code != new_code:
            changes[mapping_id] = new_code

    if changes:
        cr.execute("""
            UPDATE omni_external_mapping AS mapping
               SET code = normalized.code
              FROM unnest(%s::integer[], %s::varchar[]) AS normalized(id, code)
             WHERE mapping.id = normalized.id
        """, (list(changes), list(changes.values())))
    _logger.info('Shopee attribute mapping migration: updated=%s collision_groups=%s', len(changes), collision_groups)
