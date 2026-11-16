# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,missing-class-docstring,missing-function-docstring
# pylint: disable=no-name-in-module,import-outside-toplevel
"""Webhook resource limits, per-request HMAC reuse and URL replay boundaries."""

import hashlib
import hmac
import json
from unittest.mock import patch
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from odoo.tests.common import HttpCase, TransactionCase
from . import test_shopee_webhooks


class TestWebhookSignatureWork(TransactionCase):

    _mock_request = test_shopee_webhooks.TestShopeeWebhooks._mock_request
    _generate_shopee_signature = test_shopee_webhooks.TestShopeeWebhooks._generate_shopee_signature
    _call_webhook = test_shopee_webhooks.TestShopeeWebhooks._call_webhook

    def setUp(self):
        super().setUp()
        self.dbname = self.env.cr.dbname
        self.integration = self.env['omni.store'].create({
            'name': 'Webhook resource test', 'channel': 'shopee', 'state': 'active',
            'shopee_shop_id': '123456', 'shopee_partner_key': 'test_primary_partner_key',
        })

    def test_actual_oversized_body_hits_route_limit_before_hmac(self):
        """Exercise Werkzeug's body reader with real oversized bytes and each route's declared limit."""
        from ..controllers.webhook import ShopeeWebhook
        controller = ShopeeWebhook()
        with patch.object(ShopeeWebhook, '_verify_channel_signature', return_value=False) as verify, \
                patch.object(ShopeeWebhook, '_parse_post_json') as parse, \
                patch.object(type(self.integration), '_shopee_dispatch_webhook_event') as dispatch:
            for path, endpoint, kwargs in [
                ('/omni/shopee/webhook', controller.receive_app_webhook, {}),
                (f'/omni/shopee/webhook/{self.integration.id}', controller.receive_store_webhook,
                 {'store_id': self.integration.id}),
            ]:
                fake = Request(EnvironBuilder(path=path, method='POST', data=b'x' * (1024 * 1024 + 1),
                                              headers={'Authorization': '0' * 64}).get_environ())
                fake.max_content_length = endpoint.original_routing.get('max_content_length', 128 * 1024 * 1024)
                with self.subTest(path=path), self._mock_request(fake):
                    with self.assertRaises(RequestEntityTooLarge) as raised:
                        endpoint(**kwargs)
                    self.assertEqual(raised.exception.code, 413)
            verify.assert_not_called()
            parse.assert_not_called()
            dispatch.assert_not_called()

    def test_app_hmac_deduplicates_keys_and_encoded_urls(self):
        """Shared keys hash each URL once; all distinct keys/URLs are checked even after a match."""
        self.env['omni.store'].create([
            {'name': f'Shared key {index}', 'channel': 'shopee', 'shopee_shop_id': f'80000{index}',
             'shopee_partner_key': 'test_primary_partner_key'} for index in range(3)
        ] + [
            {'name': 'Distinct key', 'channel': 'shopee', 'shopee_shop_id': '800010',
             'shopee_partner_key': 'other_test_key'},
            {'name': 'Missing key', 'channel': 'shopee', 'shopee_shop_id': '800011'},
        ])
        path = '/omni/shopee/webhook'
        payload = json.dumps({'shop_id': 123456, 'code': 99, 'data': {}})
        signature = self._generate_shopee_signature(
            f'https://odoo.example.com{path}', payload, 'test_primary_partner_key',
        )
        for supplied, status in [(signature, 200), ('0' * 64, 401), (signature, 200)]:
            with self.subTest(status=status), \
                    patch.object(type(self.integration), 'get_base_url_config',
                                 return_value='https://public.example.com'), \
                    patch('hmac.new', wraps=hmac.new) as digest, \
                    patch('hmac.compare_digest', wraps=hmac.compare_digest) as compare:
                self.assertEqual(self._call_webhook(path, payload, supplied).status_code, status)
                self.assertEqual(digest.call_count, 6)  # 2 real keys + dummy, 2 URLs
                self.assertEqual(compare.call_count, 6)
                messages = [call.args[1] for call in digest.call_args_list]
                self.assertEqual(len(set(messages)), 2)
                self.assertEqual(len({id(message) for message in messages}), 2)

    def test_app_signature_cache_does_not_cross_requests(self):
        """A prior valid signature cannot authenticate a changed body in the next request."""
        path = '/omni/shopee/webhook'
        payload = json.dumps({'shop_id': 123456, 'code': 99, 'data': {}})
        signature = self._generate_shopee_signature(
            f'https://odoo.example.com{path}', payload, 'test_primary_partner_key',
        )
        self.assertEqual(self._call_webhook(path, payload, signature).status_code, 200)
        changed = json.dumps({'shop_id': 123456, 'code': 3, 'data': {'ordersn': 'CHANGED'}})
        with patch.object(type(self.integration), '_shopee_dispatch_webhook_event') as dispatch:
            self.assertEqual(self._call_webhook(path, changed, signature).status_code, 401)
            dispatch.assert_not_called()


class TestWebhookBodyLimits(HttpCase):

    def setUp(self):
        super().setUp()
        self.store = self.env['omni.store'].create({
            'name': 'Webhook limit store', 'channel': 'shopee', 'state': 'active',
            'shopee_shop_id': '990011', 'shopee_push_partner_key': 'PUSH_KEY_SECURITY_TEST_456',
        })

    def _sign(self, url, body_str, secret):
        return hmac.new(secret.encode('utf-8'), f"{url}|{body_str}".encode('utf-8'), hashlib.sha256).hexdigest()

    def test_body_at_one_mib_limit_is_accepted_with_valid_hmac(self):
        """The declared 1 MiB limit is inclusive, measured in bytes on both endpoints."""
        jobs_before = self.env['queue.job'].search_count([])
        body = json.dumps({'shop_id': '990011', 'code': 99, 'data': {}, 'padding': ''})
        body = body[:-2] + 'x' * (1024 * 1024 - len(body.encode('utf-8'))) + body[-2:]
        self.assertEqual(len(body.encode('utf-8')), 1024 * 1024)
        for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.store.id}']:
            with self.subTest(path=path):
                signature = self._sign(f'{self.base_url()}{path}', body, 'PUSH_KEY_SECURITY_TEST_456')
                response = self.url_open(path, data=body, headers={
                    'Authorization': signature, 'Content-Type': 'application/json',
                })
                self.assertEqual(response.status_code, 200)
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)

    def test_oversized_body_413_before_hmac_uniform_for_all_routes(self):
        """A body above 1 MiB is rejected before HMAC/JSON/dispatch, independent of store existence."""
        from ..controllers.webhook import ShopeeWebhook
        unknown_id = self.env['omni.store'].search([], order='id desc', limit=1).id + 1000
        jobs_before = self.env['queue.job'].search_count([])
        baseline = None
        with patch.object(ShopeeWebhook, '_omni_check_signature', return_value=False) as check, \
                patch.object(ShopeeWebhook, '_parse_post_json') as parse, \
                patch.object(type(self.store), '_shopee_dispatch_webhook_event') as dispatch:
            for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.store.id}',
                         f'/omni/shopee/webhook/{unknown_id}']:
                for auth in [None, '0' * 64]:
                    with self.subTest(path=path, auth=auth):
                        # The server rejects Content-Length before reading: do not keep sending
                        # an unread body after rejection (which can legitimately reset TCP).
                        # Real oversized bytes are covered by the body-reader test above.
                        headers = {'Content-Type': 'application/json', 'Content-Length': str(1024 * 1024 + 1)}
                        if auth is not None:
                            headers['Authorization'] = auth
                        response = self.url_open(path, method='POST', headers=headers)
                        self.assertEqual(response.status_code, 413)
                        stable_headers = {k.lower(): v for k, v in response.headers.items()
                                          if k.lower() not in ('date', 'set-cookie')}
                        actual = (response.content, stable_headers)
                        if baseline is None:
                            baseline = actual
                        self.assertEqual(actual, baseline)
            check.assert_not_called()
            parse.assert_not_called()
            dispatch.assert_not_called()
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)

    def test_signature_replay_across_routes_401_no_job(self):
        """A signature binds the URL even when stores share a key and the payload shop matches."""
        other = self.env['omni.store'].create({
            'name': 'Replay target', 'channel': 'shopee', 'state': 'active', 'shopee_shop_id': '990022',
            'shopee_push_partner_key': 'PUSH_KEY_SECURITY_TEST_456',
        })
        app_path = '/omni/shopee/webhook'
        store_path = f'{app_path}/{self.store.id}'
        other_path = f'{app_path}/{other.id}'
        jobs_before = self.env['queue.job'].search_count([])
        # The body always belongs to the receiving store, so only URL binding can reject it.
        for source, target, shop in [(app_path, store_path, '990011'),
                                     (store_path, app_path, '990011'),
                                     (store_path, other_path, '990022')]:
            body = json.dumps({'shop_id': shop, 'code': 3, 'data': {'ordersn': 'REPLAY'}})
            signature = self._sign(f'{self.base_url()}{source}', body, 'PUSH_KEY_SECURITY_TEST_456')
            with self.subTest(source=source, target=target):
                response = self.url_open(target, data=body, headers={
                    'Authorization': signature, 'Content-Type': 'application/json',
                })
                self.assertEqual(response.status_code, 401)
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)
