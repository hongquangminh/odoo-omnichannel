import hashlib
import hmac
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import BaseCase, TransactionCase, tagged
from odoo.tools import mute_logger

from ..lib.shopee_client import ShopeeClient

CLIENT = 'odoo.addons.omni_shopee.lib.shopee_client.ShopeeClient'


@tagged('post_install', '-at_install')
class TestShopeeClient(BaseCase):

    def test_sign_shop_call(self):
        client = ShopeeClient(1001, 'key', shop_id=42, access_token='tok')
        params = client._common_params('/api/v2/order/get_order_list', timestamp=1700000000)
        expected = hmac.new(b'key', b'1001/api/v2/order/get_order_list1700000000tok42', hashlib.sha256).hexdigest()
        self.assertEqual(params['sign'], expected)
        self.assertEqual((params['shop_id'], params['access_token']), (42, 'tok'))

    def test_sign_public_call(self):
        client = ShopeeClient(1001, 'key')
        params = client._common_params('/api/v2/auth/token/get', shop=False, timestamp=1700000000)
        expected = hmac.new(b'key', b'1001/api/v2/auth/token/get1700000000', hashlib.sha256).hexdigest()
        self.assertEqual(params['sign'], expected)
        self.assertNotIn('access_token', params)


@tagged('post_install', '-at_install')
class TestShopeeChannel(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.env.company.id)], limit=1)
        cls.product = cls.env['product.product'].create({
            'name': 'Áo thun', 'default_code': 'AT-01', 'is_storable': True, 'list_price': 999,
        })
        cls.channel = cls.env['omni.channel'].create({
            'name': 'Shopee Test',
            'channel_type': 'shopee',
            'warehouse_id': cls.warehouse.id,
            'partner_id': cls.env['res.partner'].create({'name': 'Shopee Customer'}).id,
            'shopee_partner_id': '1001',
            'shopee_partner_key': 'key',
            'shopee_shop_id': '42',
            'shopee_access_token': 'tok',
            'shopee_refresh_token': 'refresh',
            'shopee_token_expiry': fields.Datetime.now() + timedelta(hours=4),
        })

    def _order(self, sn='SN1', status='READY_TO_SHIP', sku='AT-01'):
        return {
            'order_sn': sn, 'order_status': status, 'create_time': 1700000000, 'buyer_username': 'buyer1',
            'item_list': [{'item_id': 11, 'model_id': 0, 'item_sku': sku, 'model_sku': '',
                           'model_quantity_purchased': 2, 'model_discounted_price': 150000}],
        }

    def test_import_order_by_sku_is_idempotent(self):
        order = self.channel._shopee_process_order(self._order())
        self.assertEqual(order.state, 'sale')
        self.assertEqual(order.order_line.product_id, self.product)
        self.assertEqual(order.order_line.product_uom_qty, 2)
        self.assertEqual(order.order_line.price_unit, 150000, 'channel price must win over pricelist')
        self.assertEqual(order.warehouse_id, self.warehouse)
        self.assertEqual(self.channel._shopee_process_order(self._order()), order)

    def test_unpaid_order_skipped(self):
        self.assertFalse(self.channel._shopee_process_order(self._order(status='UNPAID')))

    def test_cancel(self):
        order = self.channel._shopee_process_order(self._order())
        self.channel._shopee_process_order(self._order(status='CANCELLED'))
        self.assertEqual(order.state, 'cancel')

    @mute_logger('odoo.addons.omni_shopee.models.omni_channel')
    def test_bad_order_keeps_window(self):
        orders = [self._order('SN1'), self._order('SN2', sku='UNKNOWN')]
        with patch(f'{CLIENT}.iter_order_sns', return_value=iter(['SN1', 'SN2'])), \
                patch(f'{CLIENT}.get_order_details', return_value=orders):
            failed = self.channel._shopee_import_orders()
        self.assertEqual(failed, ['SN2'])
        self.assertFalse(self.channel.last_order_sync, 'window must not move past a failed order')
        self.assertTrue(self.env['sale.order'].search([('omni_external_ref', '=', 'SN1')]))

    def test_push_stock_only_changes(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.warehouse.lot_stock_id, 7)
        binding = self.env['omni.product.binding'].create({
            'channel_id': self.channel.id, 'external_item_id': '11', 'product_id': self.product.id})
        with patch(f'{CLIENT}.update_stock') as update:
            self.channel._shopee_push_stock()
            update.assert_called_once_with('11', {0: 7})
            self.assertEqual(binding.last_pushed_qty, 7)
            update.reset_mock()
            self.channel._shopee_push_stock()
            update.assert_not_called()

    def test_sync_products_maps_by_sku(self):
        with patch(f'{CLIENT}.iter_item_ids', return_value=iter([11, 12])), \
                patch(f'{CLIENT}.get_items', return_value=[
                    {'item_id': 11, 'item_sku': 'AT-01', 'item_name': 'Áo', 'has_model': False},
                    {'item_id': 12, 'item_name': 'Quần', 'has_model': True}]), \
                patch(f'{CLIENT}.get_models', return_value=[{'model_id': 5, 'model_sku': 'NOPE', 'model_name': 'L'}]):
            self.channel._shopee_sync_products()
        bindings = self.channel.binding_ids.sorted('external_item_id')
        self.assertEqual(bindings.mapped('external_variant_id'), ['', '5'])
        self.assertEqual(bindings[0].product_id, self.product)
        self.assertFalse(bindings[1].product_id)
