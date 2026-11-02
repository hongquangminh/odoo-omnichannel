from odoo import fields, models


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    omni_channel_id = fields.Many2one('omni.channel', string='Channel', readonly=True, index='btree_not_null', copy=False)
    omni_external_ref = fields.Char(string='Channel Order Ref', readonly=True, copy=False)

    _omni_external_ref_uniq = models.Constraint(
        'UNIQUE(omni_channel_id, omni_external_ref)',
        'This channel order was already imported.',
    )
