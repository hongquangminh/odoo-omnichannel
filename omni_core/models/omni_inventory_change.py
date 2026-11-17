# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,duplicate-code
"""Append-only stock change log feeding the omnichannel inventory dispatcher."""
import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


class OmniInventoryChange(models.Model):
    """Append-only stock change log written with direct SQL from stock transactions."""

    _name = "omni.inventory.change"
    _description = "Omnichannel Inventory Change"
    _log_access = False

    product_id = fields.Many2one(
        "product.product",
        required=True,
        ondelete="cascade",
        index=True,
    )
    bom_changed = fields.Boolean()
    logged_at = fields.Datetime(
        required=True,
        index=True,
    )

    @api.model
    @api.private
    def _omni_log(self, product_ids, bom_changed=False):
        """Append one change row per product id without ever breaking the caller's transaction."""
        ids = sorted({int(product_id) for product_id in product_ids})
        if not ids:
            return
        try:
            # Plain savepoint: flushing the whole ORM cache on every quant write would slow down
            # picking validation, and the insert only needs the product rows to exist already.
            # A quant cannot exist without its product row, so the foreign key is always satisfied.
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(
                    """
                    INSERT INTO omni_inventory_change (product_id, bom_changed, logged_at)
                    SELECT unnest(%s::int[]), %s, now() AT TIME ZONE 'UTC'
                    """,
                    (ids, bool(bom_changed)),
                )
        except Exception as ex:  # pylint: disable=broad-exception-caught
            # Any failure here must leave the stock transaction intact; the hourly full sync is
            # the documented safety net for a lost row (spec 4.2), so only the class is logged.
            _logger.warning(
                "Omnichannel inventory change log insert failed (%s); the hourly sync will catch up.",
                type(ex).__name__,
            )
