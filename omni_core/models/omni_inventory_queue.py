# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Per-store queue of products whose stock level must be pushed to the channel."""
from odoo import fields, models


class OmniInventoryQueue(models.Model):
    """One pending inventory export per store and product, written only by the dispatcher."""

    _name = "omni.inventory.queue"
    _description = "Omnichannel Inventory Queue"
    _order = "priority, first_seen, id"

    store_id = fields.Many2one(
        "omni.store",
        required=True,
        ondelete="cascade",
        index=True,
    )
    product_id = fields.Many2one(
        "product.product",
        required=True,
        ondelete="cascade",
        index=True,
    )
    priority = fields.Selection(
        selection=[
            ("change", "Change"),
            ("full", "Full Sync"),
        ],
        required=True,
        default="change",
        index=True,
    )
    first_seen = fields.Datetime(
        required=True,
        index=True,
    )
    revision = fields.Integer(
        required=True,
        default=0,
    )
    pending_since = fields.Datetime(
        required=True,
    )
    next_attempt_at = fields.Datetime(
        index=True,
    )
    attempts = fields.Integer(
        default=0,
    )
    last_error = fields.Char()
    bom_changed = fields.Boolean()
    done_codes = fields.Json()

    _store_product_uniq = models.UniqueIndex(
        "(store_id, product_id)",
        "A product can only be queued once per store.",
    )


class OmniInventoryReleasedCode(models.Model):
    """One released external listing code per store, consumed when that code is mapped again."""

    _name = "omni.inventory.released.code"
    _description = "Omnichannel Released Inventory Listing"
    _log_access = False

    store_id = fields.Many2one(
        "omni.store",
        required=True,
        ondelete="cascade",
        index=True,
    )
    code = fields.Char(
        required=True,
        index=True,
    )

    _store_code_uniq = models.UniqueIndex(
        "(store_id, code)",
        "A released listing code can only be stored once per store.",
    )
