# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,duplicate-code
"""Omnichannel store location mapping model."""
from odoo import api, fields, models
from odoo.exceptions import ValidationError


class OmniStoreLocation(models.Model):
    """External store location mapping to Odoo internal stock locations."""

    _name = "omni.store.location"
    _description = "Omnichannel Store Location"
    _order = "name, id"
    _check_company_auto = True

    store_id = fields.Many2one(
        "omni.store",
        required=True,
        ondelete="cascade",
        check_company=True,
        index=True,
    )
    company_id = fields.Many2one(
        "res.company",
        related="store_id.company_id",
        store=True,
        readonly=True,
        index=True,
    )
    external_location_id = fields.Char(
        string="External Location ID",
        required=True,
        index=True,
    )
    name = fields.Char(
        string="Location Name",
        required=True,
    )
    location_ids = fields.Many2many(
        "stock.location",
        "omni_store_location_stock_location_rel",
        "store_location_id",
        "location_id",
        string="Stock Locations",
        check_company=True,
    )

    _store_ext_loc_uniq = models.UniqueIndex(
        "(store_id, external_location_id)",
        "External location ID must be unique per store.",
    )

    @api.constrains("store_id", "location_ids")
    def _check_location_overlap(self):
        """Validate all mappings of each store affected by the change."""
        # sudo: check overlap across all warehouse mappings of the store regardless of caller location rules.
        for store in self.sudo().store_id:
            store.location_ids.validate_disjoint_locations()

    @api.private
    def validate_disjoint_locations(self):
        """Require the stock subtrees mapped by one store to be disjoint across warehouses."""
        paths = sorted(
            (location.parent_path, mapping.id)
            for mapping in self.with_context(active_test=False)
            for location in mapping.location_ids
        )
        root_path = root_mapping_id = None
        for path, mapping_id in paths:
            # A slash-terminated parent_path sorts before all paths in its subtree.
            if root_path is None or not path.startswith(root_path):
                root_path, root_mapping_id = path, mapping_id
            elif mapping_id != root_mapping_id:
                raise ValidationError(self.env._(
                    "Stock locations must not overlap between external warehouses in the same store."
                ))
