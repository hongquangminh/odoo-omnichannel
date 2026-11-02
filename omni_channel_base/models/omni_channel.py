import logging

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class OmniChannel(models.Model):
    """One record per connected shop. Adapter modules add a `channel_type`
    and implement `_<type>_import_orders`, `_<type>_push_stock`, `_<type>_sync_products`."""
    _name = 'omni.channel'
    _description = 'Sales Channel'

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    channel_type = fields.Selection([], string='Type', required=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company)
    warehouse_id = fields.Many2one(
        'stock.warehouse', required=True, check_company=True,
        help='Orders ship from this warehouse; its free quantity is pushed to the channel.')
    team_id = fields.Many2one('crm.team', string='Sales Team', check_company=True,
                              help='Used to report revenue per channel.')
    partner_id = fields.Many2one(
        'res.partner', string='Default Customer', required=True,
        help='Customer set on imported orders. The marketplace handles buyer delivery.')
    auto_confirm = fields.Boolean(default=True, help='Confirm imported orders so stock is reserved.')
    last_order_sync = fields.Datetime(readonly=True, copy=False)
    binding_ids = fields.One2many('omni.product.binding', 'channel_id', string='Products')
    binding_count = fields.Integer(compute='_compute_binding_count')

    @api.depends('binding_ids')
    def _compute_binding_count(self):
        counts = dict(self.env['omni.product.binding']._read_group(
            [('channel_id', 'in', self.ids)], ['channel_id'], ['__count']))
        for channel in self:
            channel.binding_count = counts.get(channel, 0)

    def _dispatch(self, action):
        for channel in self:
            method = getattr(channel, f'_{channel.channel_type}_{action}', None)
            if not method:
                raise UserError(self.env._('%(type)s does not support %(action)s.',
                                           type=channel.channel_type, action=action))
            method()

    def action_import_orders(self):
        self._dispatch('import_orders')

    def action_push_stock(self):
        self._dispatch('push_stock')

    def action_sync_products(self):
        self._dispatch('sync_products')

    def action_view_bindings(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._('Products'),
            'res_model': 'omni.product.binding',
            'view_mode': 'list',
            'domain': [('channel_id', '=', self.id)],
            'context': {'default_channel_id': self.id},
        }

    @api.model
    def _cron_sync(self):
        # One failing shop must not block the others.
        for channel in self.search([]):
            for action in ('import_orders', 'push_stock'):
                try:
                    with self.env.cr.savepoint():
                        channel._dispatch(action)
                except Exception:
                    _logger.exception('Omnichannel %s failed for channel %s', action, channel.display_name)

    # ---- Helpers shared by adapters ----

    def _create_order(self, external_ref, lines, date_order=None, note=None):
        """Create (and optionally confirm) a sale order from channel data.

        :param lines: list of dicts {external_item_id, external_variant_id, sku, qty, price_unit}
        :return: the existing order if already imported, else the new order
        """
        self.ensure_one()
        SaleOrder = self.env['sale.order']
        existing = SaleOrder.search([('omni_channel_id', '=', self.id), ('omni_external_ref', '=', external_ref)], limit=1)
        if existing:
            return existing
        order_lines = []
        for line in lines:
            product = self._find_product(line)
            if not product:
                raise UserError(self.env._('Order %(ref)s: no product mapped for SKU %(sku)s (item %(item)s/%(variant)s).',
                                           ref=external_ref, sku=line.get('sku'),
                                           item=line.get('external_item_id'), variant=line.get('external_variant_id')))
            order_lines.append(fields.Command.create({
                'product_id': product.id,
                'product_uom_qty': line['qty'],
                'price_unit': line['price_unit'],
            }))
        order = SaleOrder.with_company(self.company_id).create({
            'partner_id': self.partner_id.id,
            'company_id': self.company_id.id,
            'warehouse_id': self.warehouse_id.id,
            'team_id': self.team_id.id,
            'omni_channel_id': self.id,
            'omni_external_ref': external_ref,
            'client_order_ref': external_ref,
            'date_order': date_order or fields.Datetime.now(),
            'note': note,
            'order_line': order_lines,
        })
        if self.auto_confirm:
            order.action_confirm()
        return order

    def _find_product(self, line):
        binding = self.env['omni.product.binding'].search([
            ('channel_id', '=', self.id),
            ('external_item_id', '=', str(line.get('external_item_id') or '')),
            ('external_variant_id', '=', str(line.get('external_variant_id') or '')),
        ], limit=1)
        if binding:
            return binding.product_id
        sku = line.get('sku')
        if sku:
            return self.env['product.product'].search([('default_code', '=', sku)], limit=1)
        return self.env['product.product']

    def _cancel_order(self, external_ref):
        self.ensure_one()
        order = self.env['sale.order'].search(
            [('omni_channel_id', '=', self.id), ('omni_external_ref', '=', external_ref), ('state', '!=', 'cancel')], limit=1)
        if order:
            order._action_cancel()
        return order

    def _stock_to_push(self):
        """Bindings whose free quantity changed since last push, with the new quantity."""
        self.ensure_one()
        bindings = self.binding_ids.filtered('product_id')
        products = bindings.product_id.with_context(warehouse_id=self.warehouse_id.id)
        qty_by_product = {p.id: max(int(p.free_qty), 0) for p in products}
        return [(b, qty_by_product[b.product_id.id]) for b in bindings
                if qty_by_product[b.product_id.id] != b.last_pushed_qty]
