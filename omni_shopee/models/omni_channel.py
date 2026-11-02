import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from odoo import fields, models
from odoo.exceptions import UserError

from ..lib.shopee_client import ShopeeClient

_logger = logging.getLogger(__name__)

# Shopee statuses meaning the buyer paid and the order must be fulfilled.
SHOPEE_OPEN_STATUSES = {'READY_TO_SHIP', 'PROCESSED', 'RETRY_SHIP', 'SHIPPED', 'TO_CONFIRM_RECEIVE', 'COMPLETED'}
SHOPEE_CANCEL_STATUSES = {'CANCELLED', 'IN_CANCEL'}
MAX_WINDOW = timedelta(days=15)


def _to_ts(dt):
    # Odoo datetimes are naive UTC
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def _from_ts(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)


class OmniChannel(models.Model):
    _inherit = 'omni.channel'

    channel_type = fields.Selection(selection_add=[('shopee', 'Shopee')], ondelete={'shopee': 'cascade'})
    shopee_env = fields.Selection([('live', 'Live'), ('test', 'Sandbox')], default='live', string='Shopee Environment')
    shopee_partner_id = fields.Char('Partner ID', groups='base.group_system')
    shopee_partner_key = fields.Char('Partner Key', groups='base.group_system')
    shopee_shop_id = fields.Char('Shop ID', readonly=True, copy=False)
    shopee_access_token = fields.Char(readonly=True, copy=False, groups='base.group_system')
    shopee_refresh_token = fields.Char(readonly=True, copy=False, groups='base.group_system')
    shopee_token_expiry = fields.Datetime('Token Expiry', readonly=True, copy=False)

    # ---- Auth ----

    def _shopee_client(self, with_token=True):
        self.ensure_one()
        channel = self.sudo()
        if not (channel.shopee_partner_id and channel.shopee_partner_key):
            raise UserError(self.env._('Set the Shopee Partner ID and Partner Key first.'))
        if with_token:
            if not channel.shopee_refresh_token:
                raise UserError(self.env._('Channel %s is not authorized on Shopee yet.', self.name))
            if not channel.shopee_token_expiry or channel.shopee_token_expiry < fields.Datetime.now() + timedelta(minutes=5):
                channel._shopee_refresh_token()
        return ShopeeClient(channel.shopee_partner_id, channel.shopee_partner_key, env=channel.shopee_env,
                            shop_id=channel.shopee_shop_id, access_token=channel.shopee_access_token)

    def _shopee_save_token(self, res, shop_id=None):
        vals = {
            'shopee_access_token': res['access_token'],
            'shopee_refresh_token': res['refresh_token'],
            'shopee_token_expiry': fields.Datetime.now() + timedelta(seconds=res.get('expire_in', 14400)),
        }
        if shop_id:
            vals['shopee_shop_id'] = str(shop_id)
        self.sudo().write(vals)

    def _shopee_refresh_token(self):
        res = self._shopee_client(with_token=False).refresh_token(self.sudo().shopee_refresh_token, self.shopee_shop_id)
        self._shopee_save_token(res)

    def action_shopee_authorize(self):
        self.ensure_one()
        base_url = self.get_base_url()
        url = self._shopee_client(with_token=False).auth_url(f'{base_url}/omni_shopee/auth/{self.id}')
        return {'type': 'ir.actions.act_url', 'url': url, 'target': 'self'}

    # ---- Products ----

    def _shopee_sync_products(self):
        client = self._shopee_client()
        Binding = self.env['omni.product.binding']
        Product = self.env['product.product']
        existing = {(b.external_item_id, b.external_variant_id): b for b in self.binding_ids}
        for item in client.get_items(list(client.iter_item_ids())):
            entries = [(m['model_id'], m.get('model_sku'), m.get('model_name'))
                       for m in client.get_models(item['item_id'])] if item.get('has_model') else [(0, item.get('item_sku'), '')]
            for model_id, sku, model_name in entries:
                key = (str(item['item_id']), str(model_id) if model_id else '')
                name = ' - '.join(filter(None, [item.get('item_name'), model_name]))
                binding = existing.get(key)
                if binding:
                    binding.write({'external_sku': sku, 'external_name': name})
                    if not binding.product_id and sku:
                        binding.product_id = Product.search([('default_code', '=', sku)], limit=1)
                    continue
                Binding.create({
                    'channel_id': self.id,
                    'external_item_id': key[0],
                    'external_variant_id': key[1],
                    'external_sku': sku,
                    'external_name': name,
                    'product_id': sku and Product.search([('default_code', '=', sku)], limit=1).id,
                })

    # ---- Orders ----

    def _shopee_import_orders(self):
        client = self._shopee_client()
        now = fields.Datetime.now()
        # 1h overlap absorbs clock skew; imports are idempotent on order_sn.
        start = max((self.last_order_sync or now - MAX_WINDOW) - timedelta(hours=1), now - MAX_WINDOW)
        sns = list(dict.fromkeys(client.iter_order_sns(_to_ts(start), _to_ts(now))))
        failed = []
        for order in client.get_order_details(sns):
            try:
                with self.env.cr.savepoint():
                    self._shopee_process_order(order)
            except Exception:
                _logger.exception('Shopee order %s on channel %s failed', order.get('order_sn'), self.name)
                failed.append(order.get('order_sn'))
        # shortcut: failed orders are retried by not moving the window; after 15 days they fall out
        # and only show in the log. Add a failed-order queue model if this happens in practice.
        if not failed:
            self.last_order_sync = now
        return failed

    def _shopee_process_order(self, order):
        status = order.get('order_status')
        sn = order['order_sn']
        if status in SHOPEE_CANCEL_STATUSES:
            return self._cancel_order(sn)
        if status not in SHOPEE_OPEN_STATUSES:
            return False  # UNPAID: wait until paid
        lines = [{
            'external_item_id': item['item_id'],
            'external_variant_id': item.get('model_id') or '',
            'sku': item.get('model_sku') or item.get('item_sku'),
            'qty': item['model_quantity_purchased'],
            'price_unit': item['model_discounted_price'],
        } for item in order.get('item_list', [])]
        note = order.get('buyer_username') and f"Shopee buyer: {order['buyer_username']}"
        return self._create_order(sn, lines, date_order=_from_ts(order['create_time']), note=note)

    # ---- Stock ----

    def _shopee_push_stock(self):
        to_push = self._stock_to_push()
        if not to_push:
            return
        client = self._shopee_client()
        by_item = defaultdict(list)
        for binding, qty in to_push:
            by_item[binding.external_item_id].append((binding, qty))
        for item_id, rows in by_item.items():
            client.update_stock(item_id, {int(b.external_variant_id or 0): qty for b, qty in rows})
            for binding, qty in rows:
                binding.last_pushed_qty = qty
