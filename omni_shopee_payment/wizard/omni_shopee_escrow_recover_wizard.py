# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Wizard to recover a missing or pending Shopee escrow with its real release time."""
from odoo import fields, models


class ShopeeEscrowRecoverWizard(models.TransientModel):  # pylint: disable=abstract-method
    """Fetch a single order's release time from Shopee and enqueue its escrow sync."""

    _name = 'omni.shopee.escrow.recover.wizard'
    _description = 'Recover Shopee Escrow'

    _check_company_auto = True

    store_id = fields.Many2one(
        'omni.store', string='Shopee Store', required=True, check_company=True, ondelete='cascade',
        domain="[('channel', '=', 'shopee')]")
    company_id = fields.Many2one('res.company', default=lambda self: self.env.company, required=True, readonly=True)
    order_sn = fields.Char(string='Order SN', required=True)
    date_from = fields.Date(string='Release Date From', required=True, default=fields.Date.context_today)
    date_to = fields.Date(string='Release Date To', required=True, default=fields.Date.context_today)

    def action_recover(self):
        """Queue escrow sync for the requested order using Shopee's release timestamp."""
        self.ensure_one()
        self.check_access('read')
        result = self.store_id.action_shopee_recover_escrow(self.order_sn, self.date_from, self.date_to)
        status = result['status']
        order_sn = (self.order_sn or '').strip()
        if status == 'already_settled':
            message = self.env._('Escrow %(order_sn)s is already settled; no duplicate was created.',
                                 order_sn=order_sn)
            notif_type = 'info'
        elif status == 'manual':
            message = self.env._('Escrow %(order_sn)s is marked as handled manually; reopen it first if needed.',
                                 order_sn=order_sn)
            notif_type = 'warning'
        elif status == 'excluded':
            message = self.env._(
                'Escrow %(order_sn)s was not queued: the order was created before the order cut-off of this '
                'store, so it belongs to the legacy system. Settle its escrow in the legacy system.',
                order_sn=order_sn)
            notif_type = 'warning'
        elif status == 'unverified':
            message = self.env._(
                'Escrow %(order_sn)s was not queued: the creation date of the order could not be verified. '
                'Try again later; if this persists, check the order number in Seller Center and contact '
                'technical support.', order_sn=order_sn)
            notif_type = 'warning'
        else:
            message = self.env._('Queued escrow sync for %(order_sn)s.', order_sn=order_sn)
            notif_type = 'success'
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': self.env._('Recover Shopee Escrow'),
                'message': message,
                'type': notif_type,
                'sticky': status in ('excluded', 'unverified'),
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }
