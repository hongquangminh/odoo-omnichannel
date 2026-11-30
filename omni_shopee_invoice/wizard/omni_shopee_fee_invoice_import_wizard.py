# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Upload XML and optional PDF for a Shopee fee invoice."""

from odoo import fields, models
from odoo.exceptions import UserError


class ShopeeFeeInvoiceImportWizard(models.TransientModel):
    """Upload a fee invoice and choose a store when needed."""

    _name = 'omni.shopee.fee.invoice.import.wizard'
    _description = 'Import Shopee Fee Invoice'

    xml_file = fields.Binary(string='Invoice XML', required=True, attachment=False)
    xml_filename = fields.Char()
    pdf_file = fields.Binary(string='Invoice PDF', attachment=False)
    pdf_filename = fields.Char()
    itemised_file = fields.Binary(attachment=False)
    itemised_filename = fields.Char()
    store_key = fields.Selection(
        selection='_store_choices', string='Shopee Store', help='Choose a store if the XML does not identify it.')

    def _store_choices(self):
        return self.env['omni.shopee.fee.invoice']._shopee_invoice_store_choices()

    def action_import(self):
        """Validate the upload and open the new invoice."""
        self.ensure_one()
        self.check_access('read')
        xml_file = self.xml_file
        pdf_file = self.pdf_file
        if not xml_file:
            raise UserError(self.env._('Choose an invoice XML file.'))
        with self.env.cr.savepoint():
            invoice = self.env['omni.shopee.fee.invoice']._import_xml(
                xml_file.content, self.xml_filename or xml_file.filename,
                pdf_file.content if pdf_file else None, self.pdf_filename or pdf_file.filename,
                store_key=self.store_key)
            if self.itemised_file:
                upload = self.itemised_file
                invoice._import_itemised(upload.content, self.itemised_filename or upload.filename)
        return invoice._action_open_form()
