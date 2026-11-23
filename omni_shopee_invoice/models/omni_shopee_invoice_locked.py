# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Internal write grant for records managed by fee invoice actions."""

from odoo import api, models
from odoo.exceptions import UserError

from ..const import SHOPEE_INVOICE_KEY


def internal_granted(env):
    """Require both server-side elevation and the invoice action context key."""
    return bool(env.su and env.context.get(SHOPEE_INVOICE_KEY))


class ShopeeInvoiceLocked(models.AbstractModel):
    """Prevent direct writes to data owned by invoice actions."""

    _name = 'omni.shopee.invoice.locked'
    _description = 'Shopee Invoice Record Managed by Invoice Actions'

    def _sudo_internal(self):
        # Accounting actions call this after checking the user and invoice before changing protected rows.
        return self.sudo().with_context(**{SHOPEE_INVOICE_KEY: True})

    def _locked_write_fields(self, vals):
        return set(vals)

    def _refuse_direct_change(self):
        raise UserError(self.env._('Use Shopee fee invoice actions to change this data.'))

    @api.model_create_multi
    def create(self, vals_list):
        if not internal_granted(self.env):
            self._refuse_direct_change()
        return super().create(vals_list)

    def write(self, vals):
        if self._locked_write_fields(vals) and not internal_granted(self.env):
            self._refuse_direct_change()
        return super().write(vals)

    def unlink(self):
        if not internal_granted(self.env):
            self._refuse_direct_change()
        return super().unlink()
