from odoo import fields, models


class OmniProductBinding(models.Model):
    _name = 'omni.product.binding'
    _description = 'Channel Product Mapping'
    _rec_name = 'external_sku'

    channel_id = fields.Many2one('omni.channel', required=True, ondelete='cascade', index=True)
    product_id = fields.Many2one('product.product', ondelete='restrict', index=True,
                                 help='Empty when the channel SKU matches no Odoo product: map it by hand.')
    external_item_id = fields.Char(required=True)
    external_variant_id = fields.Char(default='', help='Model/variant id on the channel, empty for items without variants.')
    external_sku = fields.Char()
    external_name = fields.Char()
    last_pushed_qty = fields.Integer(default=-1, copy=False)

    _channel_item_uniq = models.Constraint(
        'UNIQUE(channel_id, external_item_id, external_variant_id)',
        'This channel item is already mapped.',
    )
