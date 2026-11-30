# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Protect itemised files that belong to a Shopee fee invoice."""

from odoo import models
from odoo.exceptions import UserError

from .omni_shopee_invoice_locked import internal_granted


class IrAttachment(models.Model):
    """Require the invoice import flow to replace an itemised attachment."""

    _inherit = 'ir.attachment'

    def _shopee_refuse_itemised(self):
        ids = [attachment_id for attachment_id in self.ids if isinstance(attachment_id, int)]
        # A user editing an attachment may lack invoice access. Check ownership by attachment ID only.
        if ids and self.env['omni.shopee.fee.invoice'].sudo().search_count(
                [('itemised_attachment_id', 'in', ids)], limit=1):
            raise UserError(self.env._('Use the fee invoice import action to replace an itemised file.'))

    def write(self, vals):
        if vals and not internal_granted(self.env):
            self._shopee_refuse_itemised()
        return super().write(vals)

    def unlink(self):
        if not internal_granted(self.env):
            self._shopee_refuse_itemised()
        return super().unlink()
