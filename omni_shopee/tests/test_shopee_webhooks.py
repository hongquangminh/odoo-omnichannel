# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=missing-class-docstring,missing-function-docstring,no-name-in-module
# pylint: disable=too-many-locals,broad-exception-caught,import-outside-toplevel
"""Tests for Shopee Webhook processing, controller, dispatch, and security boundaries."""

from contextlib import contextmanager
from datetime import datetime
import hashlib
import hmac
import json
from unittest.mock import Mock, patch

from werkzeug.datastructures import EnvironHeaders
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from odoo.exceptions import AccessError
from odoo.tests.common import HttpCase, TransactionCase

from ..shopee_api import ShopeeAPIClient


class TestShopeeWebhooks(TransactionCase):

    def setUp(self):
        super().setUp()
        self.enterContext(patch('odoo.addons.omni_shopee.controllers.webhook._APP_RATE_WINDOWS', {}))
        self.dbname = self.env.cr.dbname
        self.integration = self.env['omni.store'].create({
            'name': 'Test Shopee Store Webhook',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'shopee_partner_id': '2000001',
            'shopee_partner_key': 'test_primary_partner_key',
        })

    @contextmanager
    def _mock_request(self, fake_request=None):
        mock_req = Mock(
            httprequest=fake_request or Mock(headers={}),
            env=self.env,
            db=self.dbname,
        )
        with patch('odoo.addons.omni_shopee.controllers.webhook.request', mock_req), \
                patch('odoo.addons.omni_core.controllers.webhook_base.request', mock_req):
            yield mock_req

    def _generate_shopee_signature(self, url, body_str, secret):
        base_string = f"{url}|{body_str}"
        return hmac.new(
            secret.encode('utf-8'),
            base_string.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()

    def test_03_push_partner_key_fallback(self):
        """Verify _shopee_push_secret falls back to partner_key when push key is unset."""
        self.assertEqual(self.integration._shopee_push_secret(), 'test_primary_partner_key')
        self.integration.shopee_push_partner_key = 'custom_push_secret'
        self.assertEqual(self.integration._shopee_push_secret(), 'custom_push_secret')

    def test_04_topic_mapping_codes(self):
        """The registry used by the real controller maps push codes to topics."""
        handlers = self.integration._shopee_webhook_handlers()
        self.assertEqual(handlers[3][0], 'order_status_update')
        self.assertEqual(handlers[4][0], 'order_tracking_no')
        self.assertNotIn(99, handlers)

    def test_05_authorization_header_required(self):
        """Both routes read Authorization once, stripping whitespace and rejecting invalid headers."""
        payload = '{"code":0,"data":{"verify_info":"Verification message"}}'
        for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.integration.id}']:
            signature = self._generate_shopee_signature(
                f'https://odoo.example.com{path}', payload, self.integration.shopee_partner_key)
            for supplied, status in [(None, 401), ('', 401), (' ', 401), ('é', 401), (f' {signature} ', 200)]:
                with self.subTest(path=path, status=status), patch.object(EnvironHeaders, 'get', autospec=True,
                                                                          side_effect=EnvironHeaders.get) as get_header:
                    self.assertEqual(self._call_webhook(path, payload, supplied).status_code, status)
                    self.assertEqual(sum(call.args[1:2] in (('Authorization',), ('authorization',))
                                         for call in get_header.call_args_list), 1)

    def test_06_signature_verification_valid(self):
        """Verify HMAC-SHA256 digital signature passes when correctly calculated."""
        from ..controllers.webhook import ShopeeWebhook
        controller = ShopeeWebhook()

        url = f'https://odoo.example.com/omni/shopee/webhook/{self.integration.id}'
        payload = json.dumps({'code': 3, 'shop_id': 123456, 'data': {'ordersn': 'SN123'}})
        secret = 'test_primary_partner_key'
        signature = self._generate_shopee_signature(url, payload, secret)

        builder = EnvironBuilder(
            path=f'/omni/shopee/webhook/{self.integration.id}',
            base_url='https://odoo.example.com',
            method='POST',
            data=payload,
            headers={'Authorization': signature, 'Content-Type': 'application/json'},
        )
        fake_request = Request(builder.get_environ())

        with self._mock_request(fake_request), \
                patch.object(type(self.integration), 'get_base_url_config', return_value='https://odoo.example.com'):
            is_valid = controller._omni_check_signature(self.integration, signature)
            self.assertTrue(is_valid)

    def test_07_signature_verification_invalid(self):
        """Verify signature verification fails on tampered payload or wrong key."""
        from ..controllers.webhook import ShopeeWebhook
        controller = ShopeeWebhook()

        url = f'https://odoo.example.com/omni/shopee/webhook/{self.integration.id}'
        payload = json.dumps({'code': 3, 'shop_id': 123456, 'data': {'ordersn': 'SN123'}})
        signature = self._generate_shopee_signature(url, payload, 'wrong_secret_key')

        builder = EnvironBuilder(
            path=f'/omni/shopee/webhook/{self.integration.id}',
            base_url='https://odoo.example.com',
            method='POST',
            data=payload,
            headers={'Authorization': signature, 'Content-Type': 'application/json'},
        )
        fake_request = Request(builder.get_environ())

        with self._mock_request(fake_request), \
                patch.object(type(self.integration), 'get_base_url_config', return_value='https://odoo.example.com'):
            is_valid = controller._omni_check_signature(self.integration, signature)
            self.assertFalse(is_valid)

    def test_08_dispatch_webhook_event_enqueues_handler(self):
        """Verify _shopee_dispatch_webhook_event routes Code 3 and Code 4 to handlers via with_delay."""
        with patch.object(type(self.integration), 'with_delay', return_value=self.integration):
            with patch.object(type(self.integration), '_shopee_process_order_status_webhook') as mock_status:
                self.integration._shopee_dispatch_webhook_event(3, {'ordersn': 'SN123', 'status': 'READY_TO_SHIP'})
                mock_status.assert_called_once_with(ordersn='SN123', status='READY_TO_SHIP', update_time=None)

            with patch.object(type(self.integration), '_shopee_process_tracking_webhook') as mock_tracking:
                self.integration._shopee_dispatch_webhook_event(4, {'ordersn': 'SN123', 'tracking_no': 'SPX999'})
                mock_tracking.assert_called_once_with(ordersn='SN123', tracking_no='SPX999', package_number=None)

    def test_08b_dispatch_webhook_event_inactive_ignored(self):
        """Verify _shopee_dispatch_webhook_event does not enqueue anything if integration is inactive."""
        self.integration.state = 'draft'
        with patch.object(type(self.integration), 'with_delay') as mock_delay:
            self.integration._shopee_dispatch_webhook_event(3, {'ordersn': 'SN123', 'status': 'READY_TO_SHIP'})
            mock_delay.assert_not_called()

    def test_08c_dispatch_non_dict_payload_does_not_log_secret(self):
        """Important N1: Dispatcher rejects non-dict payload without leaking payload content/secret in logs."""
        fake_secret = 'SUPER_SECRET_TOKEN_DO_NOT_LOG_XYZ123'
        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store', level='INFO') as cm:
            self.integration._shopee_dispatch_webhook_event(3, f"invalid_payload_{fake_secret}")
        output = ' '.join(cm.output)
        self.assertIn('non-dict payload type str', output)
        self.assertNotIn(fake_secret, output)

    def test_09_store_route_dispatches_successfully(self):
        """Verify store-specific endpoint verifies webhook and dispatches event."""
        from ..controllers.webhook import ShopeeWebhook
        controller = ShopeeWebhook()

        payload = json.dumps({'code': 3, 'shop_id': 123456, 'data': {'ordersn': 'SN123', 'status': 'READY_TO_SHIP'}})
        url = f'https://odoo.example.com/omni/shopee/webhook/{self.integration.id}'
        signature = self._generate_shopee_signature(url, payload, 'test_primary_partner_key')

        builder = EnvironBuilder(
            path=f'/omni/shopee/webhook/{self.integration.id}',
            base_url='https://odoo.example.com',
            method='POST',
            data=payload,
            headers={'Authorization': signature, 'Content-Type': 'application/json'},
        )
        fake_request = Request(builder.get_environ())

        with self._mock_request(fake_request), \
                patch.object(type(self.integration), '_shopee_dispatch_webhook_event') as mock_dispatch, \
                patch.object(type(self.integration), 'get_base_url_config', return_value='https://odoo.example.com'):
            resp = controller.receive_store_webhook(
                store_id=self.integration.id,
            )
            self.assertEqual(resp.status_code, 200)
            mock_dispatch.assert_called_once_with(3, {'ordersn': 'SN123', 'status': 'READY_TO_SHIP'})
            resp_data = json.loads(resp.get_data(as_text=True))
            self.assertEqual(resp_data, {'code': 0, 'message': 'Success'})

    def test_10_app_route_dispatches_successfully(self):
        """Verify multi-shop App endpoint resolves integration by shop_id and delegates to store handler."""
        from ..controllers.webhook import ShopeeWebhook
        controller = ShopeeWebhook()

        payload = json.dumps({'code': 4, 'shop_id': 123456, 'data': {'ordersn': 'SN456', 'tracking_no': 'TRK999'}})
        url = 'https://odoo.example.com/omni/shopee/webhook'
        signature = self._generate_shopee_signature(url, payload, 'test_primary_partner_key')

        builder = EnvironBuilder(
            path='/omni/shopee/webhook',
            base_url='https://odoo.example.com',
            method='POST',
            data=payload,
            headers={'Authorization': signature, 'Content-Type': 'application/json'},
        )
        fake_request = Request(builder.get_environ())

        with self._mock_request(fake_request), \
                patch.object(type(self.integration), '_shopee_dispatch_webhook_event') as mock_dispatch, \
                patch.object(type(self.integration), 'get_base_url_config', return_value='https://odoo.example.com'):
            resp = controller.receive_app_webhook()
            self.assertEqual(resp.status_code, 200)
            mock_dispatch.assert_called_once_with(4, {'ordersn': 'SN456', 'tracking_no': 'TRK999'})
            resp_data = json.loads(resp.get_data(as_text=True))
            self.assertEqual(resp_data, {'code': 0, 'message': 'Success'})

    def test_11_app_route_missing_or_unknown_shop_id(self):
        """Issue #13: Missing/unknown shop must not disclose identity through 400/404."""
        from ..controllers.webhook import ShopeeWebhook
        controller = ShopeeWebhook()

        # Unsigned request -> 401 before any shop_id validation or lookup
        payload_no_auth = json.dumps({'code': 3, 'data': {'ordersn': 'SN123'}})
        builder = EnvironBuilder(
            path='/omni/shopee/webhook',
            base_url='https://odoo.example.com',
            method='POST',
            data=payload_no_auth,
            headers={'Content-Type': 'application/json'},
        )
        fake_request = Request(builder.get_environ())
        with self._mock_request(fake_request):
            resp = controller.receive_app_webhook()
            self.assertEqual(resp.status_code, 401)

        # A present header is not authentication; missing shop_id must return 401.
        builder_no_shop = EnvironBuilder(
            path='/omni/shopee/webhook',
            base_url='https://odoo.example.com',
            method='POST',
            data=payload_no_auth,
            headers={'Authorization': 'any_valid_auth_header', 'Content-Type': 'application/json'},
        )
        fake_request_no_shop = Request(builder_no_shop.get_environ())
        with self._mock_request(fake_request_no_shop):
            resp = controller.receive_app_webhook()
            self.assertEqual(resp.status_code, 401)

        # Customer-approved #13 contract replaces the old unknown-shop 404 with 401.
        payload_unknown_shop = json.dumps({'code': 3, 'shop_id': 999999, 'data': {'ordersn': 'SN123'}})
        builder_unknown = EnvironBuilder(
            path='/omni/shopee/webhook',
            base_url='https://odoo.example.com',
            method='POST',
            data=payload_unknown_shop,
            headers={'Authorization': 'any_valid_auth_header', 'Content-Type': 'application/json'},
        )
        fake_request_unknown = Request(builder_unknown.get_environ())
        with self._mock_request(fake_request_unknown):
            resp = controller.receive_app_webhook()
            self.assertEqual(resp.status_code, 401)
            resp_data = json.loads(resp.get_data(as_text=True))
            self.assertNotIn('999999', str(resp_data))

    def test_12_proxy_url_normalization_signature(self):
        """Verify signature verification succeeds when behind reverse proxy with mismatched scheme/host."""
        from ..controllers.webhook import ShopeeWebhook
        controller = ShopeeWebhook()

        public_base_url = 'https://odoo.example.com'
        payload = json.dumps({'code': 3, 'shop_id': 123456, 'data': {'ordersn': 'SN123'}})
        public_url = f'{public_base_url}/omni/shopee/webhook/{self.integration.id}'
        signature = self._generate_shopee_signature(public_url, payload, 'test_primary_partner_key')

        builder = EnvironBuilder(
            path=f'/omni/shopee/webhook/{self.integration.id}',
            base_url='http://127.0.0.1:8069',
            method='POST',
            data=payload,
            headers={'Authorization': signature, 'Content-Type': 'application/json'},
        )
        fake_request = Request(builder.get_environ())

        with self._mock_request(fake_request), \
                patch.object(type(self.integration), 'get_base_url_config', return_value=public_base_url):
            is_valid = controller._omni_check_signature(self.integration, signature)
            self.assertTrue(is_valid)

    def test_10_code3_new_order_enqueues_import(self):
        """Verify new unimported order in READY_TO_SHIP triggers import via with_delay."""
        self.integration.orders_cut_off_datetime = False
        self.integration.import_enabled = True
        with patch.object(type(self.integration), '_omni_import_order_if_eligible',
                          return_value=('queued', self.env['omni.input.record'], '')) as mock_import:
            self.assertFalse(
                self.integration._shopee_process_order_status_webhook('NEW_ORDER_SN_1', 'READY_TO_SHIP')
            )
            mock_import.assert_called_once_with('NEW_ORDER_SN_1', 'READY_TO_SHIP', None)

        with patch.object(type(self.integration), '_omni_import_order_if_eligible',
                          return_value=('queued', self.env['omni.input.record'], '')) as mock_import:
            self.assertFalse(
                self.integration._shopee_process_order_status_webhook('NEW_ORDER_SN_2', 'PROCESSED')
            )
            mock_import.assert_called_once_with('NEW_ORDER_SN_2', 'PROCESSED', None)

        with patch.object(type(self.integration), '_omni_import_order_if_eligible',
                          return_value=('queued', self.env['omni.input.record'], '')) as mock_import:
            self.integration._shopee_process_order_status_webhook('NEW_ORDER_SN_3', 'UNPAID')
            self.integration._shopee_process_order_status_webhook('', 'READY_TO_SHIP')
            self.integration._shopee_process_order_status_webhook(None, 'READY_TO_SHIP')
            self.integration._shopee_process_order_status_webhook('NEW_ORDER_SN_3', '')
            mock_import.assert_not_called()

    def test_11_code3_cancel_order_with_open_picking(self):
        """Verify cancellation cancels open picking and sale order when picking is not done."""
        partner = self.env['res.partner'].create({'name': 'Buyer Test'})
        product = self.env['product.product'].create({'name': 'Test Prod', 'is_storable': True})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'company_id': self.integration.company_id.id,
            'order_line': [(0, 0, {
                'product_id': product.id,
                'product_uom_qty': 1,
                'price_unit': 100,
            })],
        })
        order.action_confirm()
        order._omni_create_mapping(self.integration, 'CANCEL_SN_OPEN')

        self.integration._shopee_process_order_status_webhook('CANCEL_SN_OPEN', 'CANCELLED')
        self.assertEqual(order.state, 'cancel')
        for picking in order.picking_ids:
            self.assertEqual(picking.state, 'cancel')

        order2 = self.env['sale.order'].create({
            'partner_id': partner.id,
            'company_id': self.integration.company_id.id,
            'order_line': [(0, 0, {
                'product_id': product.id,
                'product_uom_qty': 1,
                'price_unit': 100,
            })],
        })
        order2.action_confirm()
        order2._omni_create_mapping(self.integration, 'CANCEL_SN_IN_CANCEL')
        self.integration._shopee_process_order_status_webhook('CANCEL_SN_IN_CANCEL', 'IN_CANCEL')
        self.assertEqual(order2.state, 'sale')
        for picking in order2.picking_ids:
            self.assertNotEqual(picking.state, 'cancel')
        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', order2.id),
        ])
        self.assertTrue(activities)

    def test_12_code3_cancel_order_with_done_picking_safety_guard(self):
        """Verify cancellation halts and alerts via chatter/activity if picking is done."""
        partner = self.env['res.partner'].create({'name': 'Buyer Test 2'})
        product = self.env['product.product'].create({'name': 'Test Prod 2', 'is_storable': True})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'company_id': self.integration.company_id.id,
            'order_line': [(0, 0, {
                'product_id': product.id,
                'product_uom_qty': 1,
                'price_unit': 100,
            })],
        })
        order.action_confirm()

        picking = order.picking_ids[:1]
        for move in picking.move_ids:
            move.quantity = 1
        picking.button_validate()
        self.assertEqual(picking.state, 'done')

        order._omni_create_mapping(self.integration, 'CANCEL_SN_DONE')

        previous = datetime(2000, 1, 1)
        current = datetime(2000, 1, 2)
        order.write({'omni_status_code': 'COMPLETED', 'omni_status_time': previous})
        with patch.object(ShopeeAPIClient, 'get_order_detail', return_value={
            'order_status': 'CANCELLED', 'update_time': current,
        }) as detail:
            self.assertTrue(self.integration._shopee_process_order_status_webhook('CANCEL_SN_DONE', 'CANCELLED'))
            detail.assert_called_once_with('CANCEL_SN_DONE')
        self.assertEqual(order.omni_status_code, 'CANCELLED')
        self.assertEqual(order.omni_status_time, current)
        self.assertEqual(order.state, 'sale')
        self.assertEqual(picking.state, 'done')

        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', order.id),
            ('omni_alert_key', '=', 'shopee_order_cancellation'),
        ])
        self.assertEqual(len(activities), 1)

    def test_13_code4_tracking_sync_updates_picking_and_order(self):
        """Verify Code 4 tracking push updates carrier_tracking_ref and omni_shopee_tracking_ref."""
        partner = self.env['res.partner'].create({'name': 'Buyer Test 3'})
        product = self.env['product.product'].create({'name': 'Test Prod 3', 'is_storable': True})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'company_id': self.integration.company_id.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        order.action_confirm()
        order._omni_create_mapping(self.integration, 'TRACKING_SN_1')

        self.integration._shopee_process_tracking_webhook('TRACKING_SN_1', 'VN_SPX_00998877')
        self.assertEqual(order.omni_shopee_tracking_ref, 'VN_SPX_00998877')
        for picking in order.picking_ids:
            self.assertEqual(picking.carrier_tracking_ref, 'VN_SPX_00998877')

    def test_14_code4_tracking_idempotent(self):
        """Verify repeated tracking updates do not produce errors or duplicate work."""
        partner = self.env['res.partner'].create({'name': 'Buyer Test 4'})
        product = self.env['product.product'].create({'name': 'Test Prod 4', 'is_storable': True})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'company_id': self.integration.company_id.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        order.action_confirm()
        order._omni_create_mapping(self.integration, 'TRACKING_SN_2')

        self.integration._shopee_process_tracking_webhook('TRACKING_SN_2', 'VN_SPX_112233')
        self.assertEqual(order.omni_shopee_tracking_ref, 'VN_SPX_112233')
        picking = order.picking_ids[0]
        self.assertEqual(picking.carrier_tracking_ref, 'VN_SPX_112233')
        msg_count = len(picking.message_ids)

        self.integration._shopee_process_tracking_webhook('TRACKING_SN_2', 'VN_SPX_112233')
        self.assertEqual(order.omni_shopee_tracking_ref, 'VN_SPX_112233')
        self.assertEqual(picking.carrier_tracking_ref, 'VN_SPX_112233')
        self.assertEqual(len(picking.message_ids), msg_count)

    def test_15_code3_cancel_idempotent_no_duplicate_chatter(self):
        """Verify repeated CANCELLED status on an already cancelled order returns early without duplicate chatter."""
        partner = self.env['res.partner'].create({'name': 'Buyer Test 5'})
        product = self.env['product.product'].create({'name': 'Test Prod 5', 'is_storable': True})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'company_id': self.integration.company_id.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        order.action_confirm()
        order._omni_create_mapping(self.integration, 'CANCEL_SN_REPEAT')

        self.integration._shopee_process_order_status_webhook('CANCEL_SN_REPEAT', 'CANCELLED')
        self.assertEqual(order.state, 'cancel')
        msg_count = len(order.message_ids)

        self.integration._shopee_process_order_status_webhook('CANCEL_SN_REPEAT', 'CANCELLED')
        self.assertEqual(order.state, 'cancel')
        self.assertEqual(len(order.message_ids), msg_count)

    def test_chatter_html_is_not_escaped(self):
        """F9: message bodies built with <b>/<code> must render, not show escaped tags."""
        partner = self.env['res.partner'].create({'name': 'C'})
        product = self.env['product.product'].create({'name': 'P', 'is_storable': True})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'company_id': self.integration.company_id.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 1})],
        })
        order.action_confirm()
        order._omni_create_mapping(self.integration, 'SN<HTML>')
        self.integration._shopee_process_order_status_webhook('SN<HTML>', 'CANCELLED')
        msg = order.message_ids.filtered(lambda m: 'Shopee' in (m.body or ''))[:1]
        body = msg.body
        self.assertIn('<code>', body)
        self.assertNotIn('&lt;code&gt;', body)
        self.assertIn('SN&lt;HTML&gt;', body)

    def _call_webhook(self, path, payload, signature=None):
        from ..controllers.webhook import ShopeeWebhook
        headers = {'Content-Type': 'application/json'}
        if signature is not None:
            headers['Authorization'] = signature
        fake_request = Request(EnvironBuilder(
            path=path, base_url='https://odoo.example.com', method='POST', data=payload, headers=headers,
        ).get_environ())
        with self._mock_request(fake_request):
            controller = ShopeeWebhook()
            if path == '/omni/shopee/webhook':
                return controller.receive_app_webhook()
            return controller.receive_store_webhook(store_id=int(path.rsplit('/', 1)[1]))

    def test_signed_verify_acknowledged_without_dispatch(self):
        payload = json.dumps({'code': 0, 'data': {'verify_info': 'Verification message'}})
        for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.integration.id}']:
            signature = self._generate_shopee_signature(
                f'https://odoo.example.com{path}', payload, self.integration.shopee_partner_key,
            )
            with self.subTest(path=path), patch.object(
                type(self.integration), '_shopee_dispatch_webhook_event',
            ) as dispatch:
                response = self._call_webhook(path, payload, signature)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(json.loads(response.get_data()), {'code': 0, 'message': 'Success'})
                dispatch.assert_not_called()

    def test_verify_requires_valid_authorization(self):
        payload = json.dumps({'code': 0, 'data': {'verify_info': 'Verification message'}})
        for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.integration.id}']:
            for signature in [None, '0' * 64]:
                with self.subTest(path=path, signature=signature):
                    response = self._call_webhook(path, payload, signature)
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(json.loads(response.get_data()), {'error': 'Unauthorized'})

    def test_signed_push_without_shop_id_rejected(self):
        path = '/omni/shopee/webhook'
        payload = json.dumps({'code': 3, 'data': {'ordersn': 'TEST-ORDER'}})
        signature = self._generate_shopee_signature(
            f'https://odoo.example.com{path}', payload, self.integration.shopee_partner_key,
        )
        response = self._call_webhook(path, payload, signature)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(json.loads(response.get_data()), {'error': 'Unauthorized'})

    def test_uniform_authentication_failure_response(self):
        """All identity/header/HMAC failures have identical status, body and complete controller headers."""
        unknown_id = self.env['omni.store'].search([], order='id desc', limit=1).id + 1000
        non_shopee = self.env['omni.store'].create({'name': 'Other channel', 'channel': 'none'})
        paths = ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.integration.id}',
                 f'/omni/shopee/webhook/{unknown_id}', f'/omni/shopee/webhook/{non_shopee.id}']
        baseline = None
        with patch.object(type(self.integration), '_shopee_dispatch_webhook_event') as dispatch:
            for path in paths:
                for shop in [123456, 'UNKNOWN_SECRET_MARKER', None, '', ['invalid'], {'invalid': 'shop'}]:
                    payload = json.dumps({'shop_id': shop, 'code': 3, 'data': {}})
                    for signature in [None, '', ' ', 'invalid_sig_é', 'wrong', '0' * 64]:
                        with self.subTest(path=path, shop=shop, signature=signature):
                            response = self._call_webhook(path, payload, signature)
                            self.assertEqual(response.status_code, 401)
                            actual = (response.status_code, response.get_data(), response.headers.to_wsgi_list())
                            if baseline is None:
                                baseline = actual
                            self.assertEqual(actual, baseline)
            dispatch.assert_not_called()

    def test_unauthenticated_body_is_never_parsed(self):
        """Even a plausible ASCII header cannot reach JSON parsing or dispatch before HMAC succeeds."""
        from ..controllers.webhook import ShopeeWebhook
        with patch.object(ShopeeWebhook, '_parse_post_json',
                          side_effect=AssertionError('JSON parsed before HMAC authentication')) as parse, \
                patch.object(type(self.integration), '_shopee_dispatch_webhook_event') as dispatch:
            for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.integration.id}']:
                for body in ['{bad json', '[1]', b'\xffSECRET_MARKER', '{}']:
                    for signature in [None, 'wrong', '0' * 64]:
                        with self.subTest(path=path, body=body, signature=signature):
                            self.assertEqual(self._call_webhook(path, body, signature).status_code, 401)
            parse.assert_not_called()
            dispatch.assert_not_called()

    def test_authenticated_malformed_json_still_returns_400(self):
        """Only correctly signed bodies may receive the existing malformed-JSON 400 response."""
        for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.integration.id}']:
            for body in ['{bad json', '[1]']:
                signature = self._generate_shopee_signature(
                    f'https://odoo.example.com{path}', body, 'test_primary_partner_key',
                )
                with self.subTest(path=path, body=body):
                    self.assertEqual(self._call_webhook(path, body, signature).status_code, 400)

    def test_unknown_store_and_missing_key_perform_dummy_hmac(self):
        """Unknown/non-Shopee/unconfigured/empty-app cases compare HMAC but never accept a dummy signature."""
        unknown_id = self.env['omni.store'].search([], order='id desc', limit=1).id + 1000
        non_shopee = self.env['omni.store'].create({'name': 'Other channel', 'channel': 'none'})
        self.integration.write({'shopee_partner_key': False, 'shopee_push_partner_key': False})
        payload = json.dumps({'shop_id': 123456, 'code': 3, 'data': {}})
        for path in [f'/omni/shopee/webhook/{unknown_id}', f'/omni/shopee/webhook/{non_shopee.id}',
                     f'/omni/shopee/webhook/{self.integration.id}', '/omni/shopee/webhook']:
            with self.subTest(path=path), patch('hmac.compare_digest', return_value=True) as compare:
                self.assertEqual(self._call_webhook(path, payload, '0' * 64).status_code, 401)
                compare.assert_called()
        self.integration.channel = 'none'
        with patch('hmac.compare_digest', return_value=True) as compare:
            self.assertEqual(self._call_webhook('/omni/shopee/webhook', payload, '0' * 64).status_code, 401)
            compare.assert_called()

    def test_app_hmac_must_belong_to_payload_shop(self):
        """A signature for store A cannot authorize shop B, while a shared key still binds the right shop."""
        other = self.env['omni.store'].create({
            'name': 'Other Shopee Store', 'channel': 'shopee', 'state': 'active',
            'shopee_shop_id': '654321', 'shopee_partner_key': 'different_secret',
        })
        path = '/omni/shopee/webhook'
        for shop in [other.shopee_shop_id, 'UNKNOWN_SECRET_MARKER', None, ['123456'], {'id': 123456}]:
            payload = json.dumps({'shop_id': shop, 'code': 3, 'data': {}})
            signature = self._generate_shopee_signature(
                f'https://odoo.example.com{path}', payload, 'test_primary_partner_key',
            )
            with self.subTest(shop=shop), \
                    patch.object(type(self.integration), '_shopee_dispatch_webhook_event') as dispatch:
                self.assertEqual(self._call_webhook(path, payload, signature).status_code, 401)
                dispatch.assert_not_called()
        other.shopee_partner_key = 'test_primary_partner_key'
        payload = json.dumps({'shop_id': other.shopee_shop_id, 'code': 3, 'data': {}})
        signature = self._generate_shopee_signature(
            f'https://odoo.example.com{path}', payload, 'test_primary_partner_key',
        )
        with patch.object(type(self.integration), '_shopee_dispatch_webhook_event', autospec=True) as dispatch:
            self.assertEqual(self._call_webhook(path, payload, signature).status_code, 200)
            dispatch.assert_called_once_with(other, 3, {})

    def test_shop_binding_rejection_does_not_log_payload(self):
        """Attacker-controlled shop IDs and secrets never appear in controller logs or responses."""
        marker = 'DO_NOT_LOG_SECRET_MARKER'
        path = f'/omni/shopee/webhook/{self.integration.id}'
        payload = json.dumps({'shop_id': marker, 'code': 3, 'data': {}})
        signature = self._generate_shopee_signature(
            f'https://odoo.example.com{path}', payload, 'test_primary_partner_key',
        )
        with patch('logging.Logger._log') as log:
            response = self._call_webhook(path, payload, signature)
            self.assertEqual(response.status_code, 401)
            self.assertNotIn(marker, response.get_data(as_text=True))
            self.assertNotIn(marker, str(log.call_args_list))
            self.assertNotIn(signature, str(log.call_args_list))
            self.assertNotIn('test_primary_partner_key', str(log.call_args_list))


class TestShopeeWebhookSecurity(HttpCase):

    def setUp(self):
        super().setUp()
        self.store = self.env['omni.store'].create({
            'name': 'Webhook Security Store',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '990011',
            'shopee_partner_id': '3000001',
            'shopee_partner_key': 'KEY_SECURITY_TEST_123',
            'shopee_push_partner_key': 'PUSH_KEY_SECURITY_TEST_456',
        })

    def _sign(self, url, body_str, secret):
        base_string = f"{url}|{body_str}"
        return hmac.new(
            secret.encode('utf-8'),
            base_string.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()

    def test_anonymous_valid_signature_200_enqueues_job(self):
        """Spec 4.2.2: Anonymous request with valid HMAC returns 200 and enqueues a queue.job."""
        jobs_before = self.env['queue.job'].search_count([])
        payload = json.dumps({
            'code': 3, 'shop_id': '990011',
            'data': {'ordersn': 'SN_ANON_1', 'status': 'READY_TO_SHIP'},
        })
        url = f"{self.base_url()}/omni/shopee/webhook/{self.store.id}"
        sign = self._sign(url, payload, 'PUSH_KEY_SECURITY_TEST_456')

        res = self.url_open(
            f"/omni/shopee/webhook/{self.store.id}",
            data=payload,
            headers={'Authorization': sign, 'Content-Type': 'application/json'},
        )
        self.assertEqual(res.status_code, 200)
        jobs_after = self.env['queue.job'].search_count([])
        self.assertEqual(jobs_after, jobs_before + 1)

    def test_archived_account_returns_uniform_401(self):
        """AC-25: archived account fails closed even when the store is still active."""
        account = self.env['omni.channel.account'].create({
            'channel': 'shopee', 'partner_id': 'app-webhook', 'partner_key': 'account-webhook-key',
            'api_endpoint': 'test',
        })
        self.store.channel_account_id = account
        account.flush_recordset(['active'])
        self.env.cr.execute('UPDATE omni_channel_account SET active = false WHERE id = %s', [account.id])
        account.invalidate_recordset(['active'])
        self.assertEqual(self.store._shopee_push_secret(), '')
        payload = json.dumps({'shop_id': self.store.shopee_shop_id, 'code': 3, 'data': {}})
        for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.store.id}']:
            responses = []
            for key in ['account-webhook-key', 'PUSH_KEY_SECURITY_TEST_456', 'invalid-key']:
                sign = self._sign(f'{self.base_url()}{path}', payload, key)
                response = self.url_open(path, data=payload, headers={
                    'Authorization': sign, 'Content-Type': 'application/json',
                })
                self.assertEqual(response.status_code, 401)
                responses.append(response.content)
            self.assertEqual(len(set(responses)), 1)

    def test_invalid_signature_401_no_job(self):
        """Spec 4.2.2: Bad HMAC signature returns 401 with no further work and no queue.job."""
        jobs_before = self.env['queue.job'].search_count([])
        payload = json.dumps({
            'code': 3, 'shop_id': '990011',
            'data': {'ordersn': 'SN_ANON_2', 'status': 'READY_TO_SHIP'},
        })

        res = self.url_open(
            f"/omni/shopee/webhook/{self.store.id}",
            data=payload,
            headers={'Authorization': 'invalid_bad_sig_value', 'Content-Type': 'application/json'},
        )
        self.assertEqual(res.status_code, 401)
        jobs_after = self.env['queue.job'].search_count([])
        self.assertEqual(jobs_after, jobs_before)

    def test_http_uniform_401_body_and_headers(self):
        """Real anonymous HTTP requests cannot distinguish store/shop/header/HMAC failures."""
        jobs_before = self.env['queue.job'].search_count([])
        unknown_id = self.env['omni.store'].search([], order='id desc', limit=1).id + 1000
        baseline = None
        for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.store.id}',
                     f'/omni/shopee/webhook/{unknown_id}']:
            for shop in ['990011', 'UNKNOWN_99999', None]:
                payload = json.dumps({'shop_id': shop, 'code': 3, 'data': {}})
                signed = self._sign(f'{self.base_url()}{path}', payload, 'PUSH_KEY_SECURITY_TEST_456')
                signatures = [None, '', 'invalid_sig_é', 'wrong', '0' * 64]
                if shop != '990011' or path.endswith(str(unknown_id)):
                    signatures.append(signed)
                for signature in signatures:
                    with self.subTest(path=path, shop=shop, signature=signature):
                        headers = {'Content-Type': 'application/json'}
                        if signature is not None:
                            headers['Authorization'] = signature
                        response = self.url_open(path, data=payload, headers=headers)
                        self.assertEqual(response.status_code, 401)
                        # Date and a new anonymous session cookie vary independently of auth results.
                        stable_headers = {k.lower(): v for k, v in response.headers.items()
                                          if k.lower() not in ('date', 'set-cookie')}
                        actual = (response.content, stable_headers)
                        if baseline is None:
                            baseline = actual
                        self.assertEqual(actual, baseline)
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)

    def test_missing_authorization_header_401(self):
        """Spec 4.2.2: Missing Authorization header returns 401."""
        payload = json.dumps({
            'code': 3, 'shop_id': '990011',
            'data': {'ordersn': 'SN_ANON_3', 'status': 'READY_TO_SHIP'},
        })
        res = self.url_open(
            f"/omni/shopee/webhook/{self.store.id}",
            data=payload,
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(res.status_code, 401)

    def test_anonymous_app_route_missing_authorization_header_401(self):
        """Item 1: Anonymous app-route request with no Authorization returns 401, no job and no write."""
        jobs_before = self.env['queue.job'].search_count([])
        payload = json.dumps({
            'code': 3, 'shop_id': '990011',
            'data': {'ordersn': 'SN_ANON_APP', 'status': 'READY_TO_SHIP'},
        })
        res = self.url_open(
            "/omni/shopee/webhook",
            data=payload,
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(res.status_code, 401)
        jobs_after = self.env['queue.job'].search_count([])
        self.assertEqual(jobs_after, jobs_before)

    def test_unknown_shop_id_returns_401(self):
        """Issue #13: Customer-approved uniform 401 replaces the old unknown-shop 404 contract."""
        payload = json.dumps({
            'code': 3, 'shop_id': 'UNKNOWN_99999',
            'data': {'ordersn': 'SN_4', 'status': 'READY_TO_SHIP'},
        })
        url = f"{self.base_url()}/omni/shopee/webhook"
        sign = self._sign(url, payload, 'PUSH_KEY_SECURITY_TEST_456')

        res = self.url_open(
            "/omni/shopee/webhook",
            data=payload,
            headers={'Authorization': sign, 'Content-Type': 'application/json'},
        )
        self.assertEqual(res.status_code, 401)
        self.assertNotIn('UNKNOWN_99999', res.text)

    def test_store_route_missing_or_empty_shop_id_401_no_job(self):
        """Item 2: Store route requires payload shop_id matching configured store; missing/empty returns 401."""
        jobs_before = self.env['queue.job'].search_count([])
        # Signed correctly with store's push key, but payload has NO shop_id
        payload_no_shop = json.dumps({
            'code': 3,
            'data': {'ordersn': 'SN_NO_SHOP', 'status': 'READY_TO_SHIP'},
        })
        url = f"{self.base_url()}/omni/shopee/webhook/{self.store.id}"
        sign = self._sign(url, payload_no_shop, 'PUSH_KEY_SECURITY_TEST_456')

        res = self.url_open(
            f"/omni/shopee/webhook/{self.store.id}",
            data=payload_no_shop,
            headers={'Authorization': sign, 'Content-Type': 'application/json'},
        )
        self.assertEqual(res.status_code, 401)
        jobs_after = self.env['queue.job'].search_count([])
        self.assertEqual(jobs_after, jobs_before)

        # Signed correctly with store's push key, but payload is empty dict {} (Finding 2)
        payload_empty = json.dumps({})
        sign_empty = self._sign(url, payload_empty, 'PUSH_KEY_SECURITY_TEST_456')
        res_empty = self.url_open(
            f"/omni/shopee/webhook/{self.store.id}",
            data=payload_empty,
            headers={'Authorization': sign_empty, 'Content-Type': 'application/json'},
        )
        self.assertEqual(res_empty.status_code, 401)
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)

        # Also store with no shopee_shop_id configured returns 401
        self.store.shopee_shop_id = False
        payload_with_shop = json.dumps({
            'code': 3, 'shop_id': '990011',
            'data': {'ordersn': 'SN_SHOP_UNSET', 'status': 'READY_TO_SHIP'},
        })
        sign2 = self._sign(url, payload_with_shop, 'PUSH_KEY_SECURITY_TEST_456')
        res2 = self.url_open(
            f"/omni/shopee/webhook/{self.store.id}",
            data=payload_with_shop,
            headers={'Authorization': sign2, 'Content-Type': 'application/json'},
        )
        self.assertEqual(res2.status_code, 401)
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)

    def test_malformed_input_json_array_4xx_no_job(self):
        """Item 3: Non-dict JSON array body produces controlled 4xx and never 500, no job, no write."""
        jobs_before = self.env['queue.job'].search_count([])
        payload_array = json.dumps([{'code': 3, 'shop_id': '990011'}])
        url = f"{self.base_url()}/omni/shopee/webhook/{self.store.id}"
        sign = self._sign(url, payload_array, 'PUSH_KEY_SECURITY_TEST_456')

        # With Authorization -> 400
        res = self.url_open(
            f"/omni/shopee/webhook/{self.store.id}",
            data=payload_array,
            headers={'Authorization': sign, 'Content-Type': 'application/json'},
        )
        self.assertIn(res.status_code, (400, 401))
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)

        # Without Authorization -> 401 precedence preserved
        res_no_auth = self.url_open(
            f"/omni/shopee/webhook/{self.store.id}",
            data=payload_array,
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(res_no_auth.status_code, 401)
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)

    def test_malformed_input_non_ascii_authorization_401_no_job(self):
        """Item 3: Non-ASCII Authorization header produces 401 (not 500), no job, no write."""
        jobs_before = self.env['queue.job'].search_count([])
        payload = json.dumps({
            'code': 3, 'shop_id': '990011',
            'data': {'ordersn': 'SN_NON_ASCII', 'status': 'READY_TO_SHIP'},
        })
        res = self.url_open(
            f"/omni/shopee/webhook/{self.store.id}",
            data=payload,
            headers={'Authorization': 'invalid_sig_é', 'Content-Type': 'application/json'},
        )
        self.assertEqual(res.status_code, 401)
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)

    def test_malformed_input_non_dict_event_data_400_no_job(self):
        """Item 3: Non-dict event data produces controlled 400 Bad Request, no job, no write."""
        jobs_before = self.env['queue.job'].search_count([])
        payload = json.dumps({
            'code': 3, 'shop_id': '990011',
            'data': 'invalid_string_not_dict',
        })
        url = f"{self.base_url()}/omni/shopee/webhook/{self.store.id}"
        sign = self._sign(url, payload, 'PUSH_KEY_SECURITY_TEST_456')

        res = self.url_open(
            f"/omni/shopee/webhook/{self.store.id}",
            data=payload,
            headers={'Authorization': sign, 'Content-Type': 'application/json'},
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)

    def test_channel_signature_hook_rejection_no_dispatch(self):
        """Item 4: Rejecting channel signature hook prevents dispatch and returns 401."""
        from ..controllers.webhook import ShopeeWebhook
        with patch.object(ShopeeWebhook, '_verify_channel_signature', return_value=False):
            jobs_before = self.env['queue.job'].search_count([])
            payload = json.dumps({
                'code': 3, 'shop_id': '990011',
                'data': {'ordersn': 'SN_HOOK_REJECT', 'status': 'READY_TO_SHIP'},
            })
            res = self.url_open(
                f"/omni/shopee/webhook/{self.store.id}",
                data=payload,
                headers={'Authorization': 'mock_sign', 'Content-Type': 'application/json'},
            )
            self.assertEqual(res.status_code, 401)
            self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)

    def test_shared_app_key_wrong_store_route_401_no_job(self):
        """Spec 4.2.2: Two stores share app key; push for shop A to store route B is rejected with 401."""
        store_b = self.env['omni.store'].create({
            'name': 'Store B',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '990022',
            'shopee_partner_key': 'KEY_SECURITY_TEST_123',
            'shopee_push_partner_key': 'PUSH_KEY_SECURITY_TEST_456',
        })
        jobs_before = self.env['queue.job'].search_count([])
        # Push body is for Store A ('990011'), but posted to Store B's endpoint
        payload = json.dumps({
            'code': 3, 'shop_id': '990011',
            'data': {'ordersn': 'SN_MISMATCH', 'status': 'READY_TO_SHIP'},
        })
        url_b = f"{self.base_url()}/omni/shopee/webhook/{store_b.id}"
        sign_b = self._sign(url_b, payload, 'PUSH_KEY_SECURITY_TEST_456')

        res = self.url_open(
            f"/omni/shopee/webhook/{store_b.id}",
            data=payload,
            headers={'Authorization': sign_b, 'Content-Type': 'application/json'},
        )
        self.assertEqual(res.status_code, 401)
        jobs_after = self.env['queue.job'].search_count([])
        self.assertEqual(jobs_after, jobs_before)

    def test_multi_company_webhook_job_company_id(self):
        """Spec 4.2.2: Store in non-default company creates queue.job with correct company_id."""
        company_2 = self.env['res.company'].create({'name': 'Branch Company 2'})
        store_c2 = self.env['omni.store'].create({
            'name': 'Store Company 2',
            'channel': 'shopee',
            'company_id': company_2.id,
            'state': 'active',
            'shopee_shop_id': '990033',
            'shopee_partner_key': 'KEY_C2',
            'shopee_push_partner_key': 'PUSH_C2',
        })
        payload = json.dumps({
            'code': 3, 'shop_id': '990033',
            'data': {'ordersn': 'SN_C2_1', 'status': 'READY_TO_SHIP'},
        })
        url = f"{self.base_url()}/omni/shopee/webhook/{store_c2.id}"
        sign = self._sign(url, payload, 'PUSH_C2')

        res = self.url_open(
            f"/omni/shopee/webhook/{store_c2.id}",
            data=payload,
            headers={'Authorization': sign, 'Content-Type': 'application/json'},
        )
        self.assertEqual(res.status_code, 200)

        job = self.env['queue.job'].search([('identity_key', 'like', f'shopee:{store_c2.id}:3:%')], limit=1)
        self.assertTrue(job)
        self.assertEqual(job.company_id, company_2)

    def test_public_user_has_no_acl_on_store(self):
        """Spec 4.2.2: Public user has zero ACL permissions on omni.store."""
        public_user = self.env.ref('base.public_user')
        with self.assertRaises(AccessError):
            self.store.with_user(public_user).read(['name'])
        with self.assertRaises(AccessError):
            self.store.with_user(public_user).write({'name': 'Tampered Name'})
        with self.assertRaises(AccessError):
            self.env['omni.store'].with_user(public_user).create({'name': 'Public Store', 'channel': 'shopee'})
        with self.assertRaises(AccessError):
            self.store.with_user(public_user).unlink()

    def test_inactive_store_valid_signature_200_no_job(self):
        """Spec 4.2.2: Inactive store acknowledges valid signature with 200 but creates no job."""
        self.store.state = 'draft'
        jobs_before = self.env['queue.job'].search_count([])
        payload = json.dumps({
            'code': 3, 'shop_id': '990011',
            'data': {'ordersn': 'SN_INACTIVE', 'status': 'READY_TO_SHIP'},
        })
        url = f"{self.base_url()}/omni/shopee/webhook/{self.store.id}"
        sign = self._sign(url, payload, 'PUSH_KEY_SECURITY_TEST_456')

        res = self.url_open(
            f"/omni/shopee/webhook/{self.store.id}",
            data=payload,
            headers={'Authorization': sign, 'Content-Type': 'application/json'},
        )
        self.assertEqual(res.status_code, 200)
        jobs_after = self.env['queue.job'].search_count([])
        self.assertEqual(jobs_after, jobs_before)

    def test_new_order_before_cutoff_no_import_job(self):
        """Spec 4.2.2: New order webhook created before orders_cut_off_datetime enqueues no import job."""
        self.store.orders_cut_off_datetime = datetime(2026, 10, 1, 0, 0, 0)
        self.store.import_enabled = True
        with patch.object(type(self.store.adapter), 'get_order_detail', return_value={'create_time': 1600000000}):
            jobs_before = self.env['queue.job'].search_count([])
            self.store._shopee_process_order_status_webhook('OLD_ORDER_SN_1', 'READY_TO_SHIP')
            jobs_after = self.env['queue.job'].search_count([])
            self.assertEqual(jobs_after, jobs_before)

    def test_deferred_dispatch_with_inbox_off_returns_503(self):
        """When webhook inbox is disabled and dispatch defers (returns False), respond 503 so Shopee retries."""
        payload = json.dumps({
            'code': 3, 'shop_id': '990011',
            'data': {'ordersn': 'SN_DEFERRED_503', 'status': 'TO_RETURN'},
        })
        url = f"{self.base_url()}/omni/shopee/webhook/{self.store.id}"
        sign = self._sign(url, payload, 'PUSH_KEY_SECURITY_TEST_456')

        with patch.object(type(self.env['omni.shopee.webhook.inbox']), '_enabled', return_value=False), \
                patch.object(type(self.store), '_shopee_dispatch_webhook_event', return_value=False):
            res = self.url_open(
                f"/omni/shopee/webhook/{self.store.id}",
                data=payload,
                headers={'Authorization': sign, 'Content-Type': 'application/json'},
            )
        self.assertEqual(res.status_code, 503)
