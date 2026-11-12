# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Shared return reason reference data."""
from odoo import fields, models


class OmniReturnReason(models.Model):
    """Return reasons shared across companies, without company-specific data."""

    _name = "omni.return.reason"
    _description = "Omnichannel Return Reason"

    name = fields.Char(required=True)
    code = fields.Char(required=True, index=True)
    active = fields.Boolean(default=True)

    _code_unique = models.Constraint("UNIQUE(code)", "Return reason codes must be unique.")
