# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Upload an itemised file to an existing Shopee fee invoice."""

from odoo import fields, models
from odoo.exceptions import UserError


class ShopeeFeeInvoiceItemisedWizard(models.TransientModel):
    """Import the spreadsheet selected for one invoice."""

    _name = 'omni.shopee.fee.invoice.itemised.wizard'
    _description = 'Import Shopee Itemised Fees'

    invoice_id = fields.Many2one('omni.shopee.fee.invoice', required=True, ondelete='cascade')
    itemised_file = fields.Binary(required=True, attachment=False)
    itemised_filename = fields.Char()

    def action_import(self):
        """Validate the upload and reopen its invoice."""
        self.ensure_one()
        self.check_access('read')
        upload = self.itemised_file
        if not upload:
            raise UserError(self.env._('Choose an itemised file.'))
        invoice = self.invoice_id
        invoice._import_itemised(upload.content, self.itemised_filename or upload.filename)
        return invoice._action_open_form()
