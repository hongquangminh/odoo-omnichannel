# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method
"""Protect source files that belong to a Shopee fee invoice."""

from odoo import models
from odoo.exceptions import UserError
from odoo.fields import Domain

from .omni_shopee_invoice_locked import internal_granted


class IrAttachment(models.Model):
    """Require the invoice import flow to change source attachments."""

    _inherit = 'ir.attachment'

    def _shopee_refuse_source_file_change(self):
        ids = [attachment_id for attachment_id in self.ids if isinstance(attachment_id, int)]
        if not ids:
            return
        # A user editing an attachment may lack invoice access. Check ownership by attachment ID only.
        invoices = self.env['omni.shopee.fee.invoice'].sudo()
        domain = Domain.OR(Domain(field, 'in', ids) for field in (
            'itemised_attachment_id', 'xml_attachment_id', 'pdf_attachment_id'))
        invoice = invoices.search_fetch(domain, ['itemised_attachment_id'], limit=1, order='id')
        if invoice.itemised_attachment_id.id in ids:
            raise UserError(self.env._('Use the fee invoice import action to replace an itemised file.'))
        if invoice:
            raise UserError(self.env._('Use Shopee fee invoice actions to change this data.'))

    def write(self, vals):
        """Reject direct edits to imported invoice files."""
        if vals and not internal_granted(self.env):
            self._shopee_refuse_source_file_change()
        return super().write(vals)

    def unlink(self):
        """Reject direct deletion of imported invoice files."""
        if not internal_granted(self.env):
            self._shopee_refuse_source_file_change()
        return super().unlink()
