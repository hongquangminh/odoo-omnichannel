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
        self.enterContext(patch('odoo.addons.omni_shopee.controllers.webhook._APP_RATE_WINDOWS', {}))
        self.dbname = self.env.cr.dbname
        self.integration = self.env['omni.store'].create({
            'name': 'Webhook resource test', 'channel': 'shopee', 'state': 'active',
            'shopee_shop_id': '123456', 'shopee_partner_key': 'test_primary_partner_key',
        })

    def test_candidate_url_with_pipe_cannot_authenticate(self):
        """A valid HMAC cannot authenticate an ambiguous URL/body delimiter."""
        from ..controllers.webhook import ShopeeWebhook
        controller = ShopeeWebhook()
        path = f'/omni/shopee/webhook/{self.integration.id}'
        body = b'{"shop_id":123456,"code":99,"data":{}}'
        for query, accepted in (('separator=ok', True), ('separator=|', False), ('separator=%7C', False)):
            fake = Request(EnvironBuilder(path=path, query_string=query, method='POST', data=body).get_environ())
            signature = hmac.new(b'test_primary_partner_key', fake.url.encode() + b'|' + body,
                                 hashlib.sha256).hexdigest()
            fake.environ['HTTP_AUTHORIZATION'] = signature
            with self.subTest(query=query), self._mock_request(fake), \
                 patch.object(type(self.integration), 'get_base_url_config', return_value=''), \
                 self.assertNoLogs('odoo.addons.omni_core', level='DEBUG'), \
                 self.assertNoLogs('odoo.addons.omni_shopee', level='DEBUG'):
                response = controller.receive_store_webhook(store_id=self.integration.id)
                self.assertEqual(response.status_code, 200 if accepted else 401)
                self.assertEqual(controller._omni_check_signature(self.integration, signature), accepted)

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

    def test_missing_authorization_does_not_consume_app_quota(self):
        from ..controllers import webhook
        params = self.env['ir.config_parameter'].sudo()
        params.set_int('omni_shopee.webhook_app_rate_limit_per_minute', 1)
        params.set_int('omni_shopee.webhook_app_rate_limit_per_ip_per_minute', 1)
        controller = webhook.ShopeeWebhook()
        path = '/omni/shopee/webhook'
        body = '{"shop_id":123456,"code":99,"data":{}}'
        signature = self._generate_shopee_signature(
            f'https://odoo.example.com{path}', body, 'test_primary_partner_key',
        )
        with patch.object(webhook, 'monotonic', return_value=100):
            missing = Request(EnvironBuilder(
                path=path, base_url='https://odoo.example.com', method='POST', data=body,
            ).get_environ())
            with self._mock_request(missing):
                self.assertEqual(controller.receive_app_webhook().status_code, 401)
            admitted = Request(EnvironBuilder(
                path=path, base_url='https://odoo.example.com', method='POST', data=body,
                headers={'Authorization': signature},
            ).get_environ())
            with self._mock_request(admitted):
                self.assertEqual(controller.receive_app_webhook().status_code, 200)

    def test_noisy_ip_cannot_exhaust_quota_for_another_ip(self):
        from ..controllers import webhook
        params = self.env['ir.config_parameter'].sudo()
        params.set_int('omni_shopee.webhook_app_rate_limit_per_minute', 5)
        params.set_int('omni_shopee.webhook_app_rate_limit_per_ip_per_minute', 2)
        controller = webhook.ShopeeWebhook()
        path = '/omni/shopee/webhook'
        body = '{"shop_id":123456,"code":99,"data":{}}'
        signature = self._generate_shopee_signature(
            f'https://odoo.example.com{path}', body, 'test_primary_partner_key',
        )
        with patch.object(webhook, 'monotonic', return_value=100):
            for index, status in enumerate((200, 200, 401, 401)):
                noisy = Request(EnvironBuilder(
                    path=path, base_url='https://odoo.example.com', method='POST', data=body,
                    headers={'Authorization': signature}, environ_base={'REMOTE_ADDR': '192.0.2.10'},
                ).get_environ())
                with self.subTest(noisy_index=index), self._mock_request(noisy):
                    self.assertEqual(controller.receive_app_webhook().status_code, status)
            other = Request(EnvironBuilder(
                path=path, base_url='https://odoo.example.com', method='POST', data=body,
                headers={'Authorization': signature}, environ_base={'REMOTE_ADDR': '192.0.2.20'},
            ).get_environ())
            with self._mock_request(other):
                self.assertEqual(controller.receive_app_webhook().status_code, 200)

    def test_app_rate_limit_has_per_ip_and_total_budgets(self):
        from ..controllers import webhook
        params = self.env['ir.config_parameter'].sudo()
        params.set_int('omni_shopee.webhook_app_rate_limit_per_minute', 2)
        params.set_int('omni_shopee.webhook_app_rate_limit_per_ip_per_minute', 1)
        controller = webhook.ShopeeWebhook()
        path = '/omni/shopee/webhook'
        body = '{"shop_id":123456,"code":99,"data":{}}'
        signature = self._generate_shopee_signature(f'https://odoo.example.com{path}', body,
                                                    'test_primary_partner_key')
        with patch.object(webhook, 'monotonic', return_value=100):
            for address, status in [('192.0.2.1', 200), ('192.0.2.1', 429),
                                    ('192.0.2.2', 200), ('192.0.2.3', 429)]:
                fake = Request(EnvironBuilder(path=path, base_url='https://odoo.example.com',
                                              method='POST', data=body, headers={'Authorization': signature},
                                              environ_base={'REMOTE_ADDR': address}).get_environ())
                with self.subTest(address=address, status=status), self._mock_request(fake):
                    self.assertEqual(controller.receive_app_webhook().status_code, status)

    def test_distinct_raw_bodies_have_distinct_hmac_messages(self):
        """Issue #26: lossy UTF-8 replacement must never collapse distinct signed bytes."""
        prefix = b'{"shop_id":123456,"code":3,"data":{"ordersn":"'
        bodies = [prefix + byte + b'"}}' for byte in (b'\xff', b'\xfe')]
        self.assertNotEqual(*bodies)
        self.assertEqual(*(body.decode('utf-8', errors='replace') for body in bodies))
        for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.integration.id}']:
            url = f'https://odoo.example.com{path}'
            legacy = self._generate_shopee_signature(
                url, bodies[0].decode('utf-8', errors='replace'), 'test_primary_partner_key',
            )
            signatures = []
            for body in bodies:
                with self.subTest(path=path, body=body), \
                        patch('hmac.new', wraps=hmac.new) as digest, \
                        patch('hmac.compare_digest', wraps=hmac.compare_digest) as compare:
                    response = self._call_webhook(path, body, legacy)
                    signatures.append(compare.call_args_list[0].args[0])
                    self.assertEqual(digest.call_args_list[0].args[1], url.encode('utf-8') + b'|' + body)
                    self.assertEqual(response.status_code, 401)
            self.assertNotEqual(*signatures)
            self.assertNotIn(legacy, signatures)


class TestWebhookBodyLimits(HttpCase):

    def setUp(self):
        super().setUp()
        self.enterContext(patch('odoo.addons.omni_shopee.controllers.webhook._APP_RATE_WINDOWS', {}))
        self.store = self.env['omni.store'].create({
            'name': 'Webhook limit store', 'channel': 'shopee', 'state': 'active',
            'shopee_shop_id': '990011', 'shopee_push_partner_key': 'PUSH_KEY_SECURITY_TEST_456',
        })

    def _sign(self, url, body_str, secret):
        return hmac.new(secret.encode('utf-8'), f"{url}|{body_str}".encode('utf-8'), hashlib.sha256).hexdigest()

    def _response_snapshot(self, response):
        stable_headers = {k.lower(): v for k, v in response.headers.items()
                          if k.lower() not in ('date', 'set-cookie')}
        return response.content, stable_headers

    def test_raw_throttle_skips_hmac_and_recovers_in_next_window(self):
        from ..controllers import webhook
        params = self.env['ir.config_parameter'].sudo()
        params.set_int('omni_shopee.webhook_app_rate_limit_per_minute', 3)
        path = '/omni/shopee/webhook'
        body = '{"shop_id":"990011","code":99,"data":{}}'
        signature = self._sign(f'{self.base_url()}{path}', body, 'PUSH_KEY_SECURITY_TEST_456')
        headers = {'Authorization': signature, 'Content-Type': 'application/json'}

        with patch.object(webhook, 'monotonic', return_value=100) as clock:
            self.assertEqual(self.url_open(path, data=body, headers=headers).status_code, 200)
            baseline = self.url_open(path, data=body, headers=dict(headers, Authorization='0' * 64))
            self.assertEqual(baseline.status_code, 401)
            self.assertEqual(self.url_open(path, data=body, headers=headers).status_code, 200)

            with patch.object(webhook.ShopeeWebhook, '_omni_check_signature') as check:
                for endpoint in (path, f'{path}/{self.store.id}'):
                    throttled = self.url_open(endpoint, data=body, headers=headers)
                    self.assertEqual(throttled.status_code, 429)
                    self.assertEqual(throttled.headers['Retry-After'], '60')
                check.assert_not_called()

            clock.return_value += 60
            self.assertEqual(self.url_open(path, data=body, headers=headers).status_code, 200)

    def test_authenticated_shop_burst_of_400_pushes(self):
        from ..controllers import webhook
        path = '/omni/shopee/webhook'
        body = '{"shop_id":"990011","code":3,"data":{"ordersn":"BURST","status":"READY_TO_SHIP"}}'
        signature = self._sign(f'{self.base_url()}{path}', body, 'PUSH_KEY_SECURITY_TEST_456')
        headers = {'Authorization': signature, 'Content-Type': 'application/json'}
        with patch.object(webhook, 'monotonic', return_value=100), \
                patch.object(type(self.store), '_shopee_dispatch_webhook_event') as dispatch:
            for index in range(400):
                response = self.url_open(path, data=body, headers=headers)
                self.assertEqual(response.status_code, 200, f'Push {index + 1}')
            self.assertEqual(dispatch.call_count, 400)

    def test_shop_throttle_uses_authenticated_store_and_shares_routes(self):
        from ..controllers import webhook
        params = self.env['ir.config_parameter'].sudo()
        params.set_int('omni_shopee.webhook_shop_rate_limit_per_minute', 1)
        params.set_int('omni_shopee.webhook_failed_auth_threshold_per_ip_per_minute', 1)
        other = self.env['omni.store'].create({
            'name': 'Other webhook limit store', 'channel': 'shopee', 'state': 'active',
            'shopee_shop_id': '990022', 'shopee_push_partner_key': 'PUSH_KEY_SECURITY_TEST_456',
        })
        path = '/omni/shopee/webhook'
        store_path = f'{path}/{self.store.id}'
        body = '{"shop_id":"990011","code":99,"data":{}}'
        other_body = '{"shop_id":"990022","code":99,"data":{}}'
        headers = {'Content-Type': 'application/json'}

        def send(endpoint, payload, signed=True):
            signature = self._sign(f'{self.base_url()}{endpoint}', payload, 'PUSH_KEY_SECURITY_TEST_456')
            return self.url_open(endpoint, data=payload,
                                 headers=dict(headers, Authorization=signature if signed else '0' * 64))

        with patch.object(webhook, 'monotonic', return_value=100) as clock:
            with self.assertLogs(webhook._logger, level='WARNING') as alerts:
                first_failure = send(path, body, signed=False)
                self.assertEqual(first_failure.status_code, 401)
                self.assertEqual(send(path, body, signed=False).status_code, 401)
            self.assertEqual(len(alerts.output), 1)
            self.assertEqual(send(path, body).status_code, 200)
            clock.return_value += 15.5
            throttled = send(store_path, body)
            self.assertEqual(throttled.status_code, 429)
            self.assertEqual(throttled.headers['Retry-After'], '45')
            failure = send(store_path, other_body)
            self.assertEqual(failure.status_code, 401)
            self.assertEqual(self._response_snapshot(failure), self._response_snapshot(first_failure))
            self.assertEqual(send(f'{path}/{other.id}', other_body).status_code, 200)
            clock.return_value += 44.5
            self.assertEqual(send(store_path, body).status_code, 200)

    def test_non_ascii_utf8_payload_authenticates_and_dispatches(self):
        """Issue #26: literal Vietnamese UTF-8 bytes authenticate unchanged on both routes."""
        from ..controllers.webhook import ShopeeWebhook
        data = {'ordersn': 'ĐƠN-HÀNG-26', 'status': 'READY_TO_SHIP'}
        body = json.dumps({'shop_id': '990011', 'code': 3, 'data': data}, ensure_ascii=False).encode('utf-8')
        self.assertIn('ĐƠN-HÀNG'.encode('utf-8'), body)
        for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.store.id}']:
            signature = hmac.new(b'PUSH_KEY_SECURITY_TEST_456',
                                 f'{self.base_url()}{path}'.encode('utf-8') + b'|' + body,
                                 hashlib.sha256).hexdigest()
            with self.subTest(path=path), \
                    patch.object(type(self.store), '_shopee_dispatch_webhook_event') as dispatch, \
                    patch.object(ShopeeWebhook, '_parse_post_json', wraps=ShopeeWebhook()._parse_post_json) as parse:
                response = self.url_open(path, data=body, headers={
                    'Authorization': signature, 'Content-Type': 'application/json',
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {'code': 0, 'message': 'Success'})
                dispatch.assert_called_once_with(3, data)
                parse.assert_called_once()

    def test_invalid_utf8_uniform_401_for_raw_and_legacy_signatures(self):
        """Issue #26: even correctly signed invalid UTF-8 never reaches JSON, logs or dispatch."""
        from ..controllers.webhook import ShopeeWebhook
        body = b'{"shop_id":"990011","code":3,"data":{"ordersn":"\xffSECRET_MARKER"}}'
        jobs_before = self.env['queue.job'].search_count([])
        baseline = None
        with patch.object(ShopeeWebhook, '_parse_post_json',
                          side_effect=AssertionError('Invalid UTF-8 reached JSON parser')) as parse, \
                patch.object(type(self.store), '_shopee_dispatch_webhook_event') as dispatch, \
                self.assertNoLogs('odoo.addons.omni_core', level='DEBUG'), \
                self.assertNoLogs('odoo.addons.omni_shopee', level='DEBUG'):
            for path in ['/omni/shopee/webhook', f'/omni/shopee/webhook/{self.store.id}']:
                raw_signature = hmac.new(b'PUSH_KEY_SECURITY_TEST_456',
                                         f'{self.base_url()}{path}'.encode('utf-8') + b'|' + body,
                                         hashlib.sha256).hexdigest()
                legacy_signature = self._sign(f'{self.base_url()}{path}', body.decode('utf-8', errors='replace'),
                                              'PUSH_KEY_SECURITY_TEST_456')
                for signature in ['0' * 64, raw_signature, legacy_signature]:
                    with self.subTest(path=path, signature=signature):
                        response = self.url_open(path, data=body, headers={
                            'Authorization': signature, 'Content-Type': 'application/json',
                        })
                        self.assertEqual(response.status_code, 401)
                        self.assertEqual(response.json(), {'error': 'Unauthorized'})
                        actual = self._response_snapshot(response)
                        if baseline is None:
                            baseline = actual
                        self.assertEqual(actual, baseline)
            parse.assert_not_called()
            dispatch.assert_not_called()
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)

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
                        actual = self._response_snapshot(response)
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
