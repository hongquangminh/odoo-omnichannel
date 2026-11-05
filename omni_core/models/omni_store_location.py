# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,duplicate-code
"""Omnichannel store location mapping model."""
from odoo import fields, models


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
