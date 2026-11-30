# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Change the store of a draft Shopee fee invoice."""

from odoo import fields, models


class ShopeeFeeInvoiceStoreWizard(models.TransientModel):
    """Pick the store among the stores of the allowed companies."""

    _name = 'omni.shopee.fee.invoice.store.wizard'
    _description = 'Change Shopee Fee Invoice Store'

    invoice_id = fields.Many2one('omni.shopee.fee.invoice', required=True, ondelete='cascade')
    store_key = fields.Selection(selection='_store_choices', string='Shopee Store', required=True)

    def _store_choices(self):
        return self.env['omni.shopee.fee.invoice']._shopee_invoice_store_choices()

    def action_confirm(self):
        """Validate the choice again (companies may have changed) and reopen the invoice."""
        self.ensure_one()
        self.invoice_id.action_change_store(self.store_key)
        return self.invoice_id._action_open_form()
