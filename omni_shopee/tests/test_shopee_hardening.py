# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments,too-many-statements
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught,invalid-name
# pylint: disable=import-outside-toplevel,except-pass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import threading
from unittest.mock import Mock, PropertyMock, patch
import psycopg2.errors
import requests
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests.common import BaseCase, TransactionCase
from odoo.tools import mute_logger

from odoo.addons.omni_core.tests.common import OmniCase, create_store_without_default_products
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job
from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.exceptions import (
    ShopeeAPIError,
    ShopeeResponseFormatError,
    format_safe_error,
    is_expired_timestamp,
    is_transient_error,
)
from odoo.addons.omni_shopee.product_code import build_product_code, pick_sku, split_product_code
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeeProductCode(BaseCase):

    def test_build_product_code(self):
        self.assertEqual(build_product_code(100, 7), '100-7')
        self.assertEqual(build_product_code(100, 0), '100-0')
        self.assertEqual(build_product_code(100), '100-0')

    def test_split_product_code_round_trip(self):
        self.assertEqual(split_product_code('100-7'), (100, 7))
        self.assertEqual(split_product_code('100-0'), (100, 0))
        self.assertEqual(split_product_code('100'), (100, 0))

    def test_split_product_code_rejects_malformed(self):
        for code in ('abc', '12-x', ''):
            with self.assertRaises(ValueError):
                split_product_code(code)

    def test_pick_sku_precedence(self):
        self.assertEqual(pick_sku({'model_sku': ' M ', 'variation_sku': 'V', 'item_sku': 'I'}), 'M')
        self.assertEqual(pick_sku({'model_sku': '', 'variation_sku': 'V', 'item_sku': 'I'}), 'V')
        self.assertEqual(pick_sku({'item_sku': 'I'}), 'I')
        self.assertEqual(pick_sku({}), '')


class TestShopeeErrorClassification(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({'name': 'Err', 'channel': 'shopee'})

    def test_is_transient_error_table(self):
        transient = [
            RetryableJobError('x'),
            requests.exceptions.Timeout(),
            requests.exceptions.ConnectionError(),
            ShopeeAPIError('op', 'error_server', 'm'),
            ShopeeAPIError('op', 'error_rate_limit', 'm'),
            ShopeeAPIError('op', 'error_busy', 'm'),
            ShopeeAPIError('op', 'common.error_server', 'm'),
            ShopeeAPIError('op', 'common.error_busy', 'm'),
        ]
        permanent = [
            ShopeeAPIError('op', 'error_param', 'm'),
            ShopeeAPIError('op', 'common.error_param', 'm'),
            ShopeeAPIError('op', 'error_server_x', 'm'),
            UserError('x'),
            ValueError('x'),
        ]
        for ex in transient:
            self.assertTrue(is_transient_error(ex), ex)
        for ex in permanent:
            self.assertFalse(is_transient_error(ex), ex)

    def test_a_numeric_error_code_is_classified_not_crashed_on(self):
        """Shopee sometimes answers with a numeric ``error`` (seen on get_order_detail): reading its base
        code used to raise AttributeError ('int' object has no attribute 'rpartition') and fail the job."""
        error = ShopeeAPIError('get_order_detail', 500, 'm')
        self.assertEqual(error.base_code, '500')
        self.assertFalse(is_expired_timestamp(error))
        self.assertFalse(is_transient_error(error))

    def test_get_locations_transient_error_is_retried(self):
        adapter = self.integration.with_context(job_uuid='job-err').adapter
        with patch.object(ShopeeAPIClient, 'get_warehouse_detail',
                          side_effect=ShopeeAPIError('op', 'error_server', 'busy')):
            with self.assertRaises(RetryableJobError):
                adapter.get_locations()

    def test_get_locations_permanent_error_falls_back(self):
        with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as cm:
            with patch.object(ShopeeAPIClient, 'get_warehouse_detail',
                              side_effect=ShopeeAPIError('op', 'error_not_found', 'n/a')):
                self.assertEqual(self.integration.adapter.get_locations()[0]['id'], 'default')
        self.assertTrue(any('falling back to default warehouse' in msg for msg in cm.output))

    def test_format_safe_error_preserves_shopee_errors_and_redacts_others(self):
        self.assertEqual(format_safe_error(ValueError('SECRET_SQL_VALUE')), 'ValueError')
        self.assertEqual(format_safe_error(UserError('Readable error')), 'Readable error')
        api_err = ShopeeAPIError('get_order_detail', 'error_param', 'raw secret', request_id='req-1')
        self.assertEqual(format_safe_error(api_err), '[get_order_detail] error_param (request_id: req-1)')
        self.assertNotIn('raw secret', format_safe_error(api_err))
        self.assertEqual(format_safe_error(ShopeeResponseFormatError('op', 'field')), '[op] field')


class TestShopeeTransientRequestErrors(TransactionCase):
    """Errors that pass once the next attempt is made are retried, not left as failed jobs."""

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Clock',
            'channel': 'shopee',
            'shopee_shop_id': '1',
            'shopee_partner_id': '2',
            'shopee_partner_key': 'k',
        })
        self.integration._shopee_store_tokens({'key': 'token'})

    def _request(self, integration, error, message):
        response = Mock(status_code=200, headers={'Content-Type': 'application/json'})
        response.json.return_value = {'error': error, 'message': message, 'request_id': 'r'}
        with patch.object(ShopeeAPIClient, 'check_and_refresh_token', return_value=True), \
                patch('odoo.addons.omni_shopee.shopee_api.requests.get', return_value=response):
            return integration.adapter._shopee_request('get_order_detail', params={'order_sn_list': 'X'})

    def test_expired_timestamp_is_retried(self):
        """2026-10-06 05:51: eight order jobs failed at once on a clock drift of the server."""
        with self.assertRaises(RetryableJobError):
            self._request(self.integration.with_context(job_uuid='clock'), 'error_param', 'Timestamp is expired.')
        with self.assertRaises(UserError):
            self._request(self.integration, 'error_param', 'Timestamp is expired.')

    def test_other_parameter_errors_are_not_retried(self):
        with self.assertRaises(ShopeeAPIError):
            self._request(self.integration.with_context(job_uuid='clock'), 'error_param', 'order_sn_list is invalid')


class TestShopeeHardening(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Shopee Hardening Store',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'shopee_partner_id': '2000001',
            'shopee_partner_key': 'test_primary_partner_key',
        })
        self.integration._shopee_store_tokens({
            'refresh_token': 'old_refresh_token',
            'key': 'old_access_token',
        })

    def _job_adapter(self):
        return self.integration.with_context(job_uuid='job-hardening').adapter

    # -- Token refresh ---------------------------------------------------------

    def test_token_refresh_is_persisted_in_independent_cursor(self):
        """Shopee rotates the refresh token, so it must be committed outside the job transaction."""
        self.integration._shopee_store_tokens({
            'access_token_expiration_date': fields.Datetime.to_string(fields.Datetime.now() - timedelta(minutes=10)),
        })
        token_resp = Mock(status_code=200)
        token_resp.json.return_value = {'response': {
            'access_token': 'new_access_token',
            'refresh_token': 'new_refresh_token',
            'expire_in': 14400,
        }}

        with self.enter_registry_test_mode():
            with patch.object(self.env.registry, 'cursor', wraps=self.env.registry.cursor) as cursor_spy, \
                    patch('odoo.addons.omni_shopee.shopee_api.requests.post', return_value=token_resp):
                self.assertTrue(self.integration.adapter.check_and_refresh_token())
            cursor_spy.assert_called()

        self.integration.invalidate_recordset()
        token = self.integration._shopee_ensure_token()
        self.assertEqual(token.refresh_token, 'new_refresh_token')
        self.assertEqual(token.access_token, 'new_access_token')

    def test_token_refresh_connection_error_in_job_is_retryable(self):
        self.integration._shopee_store_tokens({
            'access_token_expiration_date': fields.Datetime.to_string(fields.Datetime.now() - timedelta(minutes=10)),
        })
        with self.enter_registry_test_mode(), \
                patch('odoo.addons.omni_shopee.shopee_api.requests.post',
                      side_effect=requests.exceptions.ConnectionError('network down')):
            with self.assertRaises(RetryableJobError):
                self._job_adapter().check_and_refresh_token()

    # -- Retryable errors must not be swallowed ---------------------------------

    def test_escrow_transient_error_is_not_swallowed(self):
        with patch.object(ShopeeAPIClient, '_shopee_request', side_effect=RetryableJobError('HTTP 503')):
            with self.assertRaises(RetryableJobError):
                self._job_adapter()._fetch_order_escrow('SN-ESCROW')

    def test_escrow_namespaced_server_error_is_retried(self):
        """Shopee prefixes some codes with a namespace ("common.error_server: Something wrong."); read as
        "escrow not available yet", two orders were imported without their vouchers."""
        with patch.object(ShopeeAPIClient, '_shopee_request',
                          side_effect=ShopeeAPIError('get_escrow_detail', 'common.error_server', 'Something wrong.')):
            with self.assertRaises(RetryableJobError):
                self._job_adapter()._fetch_order_escrow('SN-ESCROW')

    def test_export_inventory_rate_limit_is_retried(self):
        """A rate-limited inventory push fails its codes instead of raising out of the generator."""
        inventory = {'1000-1': [{'qty': 5.0, 'external_reference': 'SKU', 'external_location_id': 'default'}]}
        with patch.object(ShopeeAPIClient, 'update_stock', side_effect=RetryableJobError('HTTP 429')):
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING'):
                generator = self._job_adapter().iter_export_inventory(inventory)
                batches = []
                with self.assertRaises(StopIteration) as stopped:
                    while True:
                        batches.append(next(generator))
        self.assertEqual(batches, [[('1000-1', 'failed', 'RetryableJobError')]])
        self.assertTrue(stopped.exception.value, "a shop-wide failure tells the dispatcher to rest the shop")
        error = ShopeeAPIError('update_stock', 'error_item_not_found', 'Item not found')
        with patch.object(ShopeeAPIClient, 'update_stock', side_effect=error):
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='ERROR'):
                generator = self._job_adapter().iter_export_inventory(inventory)
                next(generator)
                with self.assertRaises(StopIteration) as stopped:
                    next(generator)
        self.assertFalse(stopped.exception.value, "a per-item error does not rest the shop")

    def test_product_model_list_transient_error_is_retried(self):
        base_info = {'item_list': [{'item_id': 3001, 'item_name': 'Helmet', 'has_model': True}]}
        with patch.object(ShopeeAPIClient, 'get_item_base_info', return_value=base_info), \
                patch.object(ShopeeAPIClient, 'get_model_list', side_effect=RetryableJobError('HTTP 503')):
            with self.assertRaises(RetryableJobError):
                self._job_adapter().get_product_for_import('3001')

    def test_cancel_webhook_cancels_locked_order(self):
        partner = self.env['res.partner'].create({'name': 'Locked Buyer'})
        product = self.env['product.product'].create({'name': 'Locked Prod', 'type': 'consu'})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'company_id': self.integration.company_id.id,
            'omni_store_id': self.integration.id,
            'omni_external_ref': 'CANCEL_SN_LOCKED',
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        order.action_confirm()
        order.action_lock()

        self.integration._shopee_process_order_status_webhook('CANCEL_SN_LOCKED', 'CANCELLED')

        self.assertEqual(order.state, 'cancel')
        self.assertTrue(all(p.state == 'cancel' for p in order.picking_ids))

    # -- Webhook acknowledgement -----------------------------------------------

    def _post_store_webhook(self, payload_dict, secret='test_primary_partner_key'):
        from ..controllers.webhook import ShopeeWebhook
        controller = ShopeeWebhook()
        payload = json.dumps(payload_dict)
        path = f'/omni/shopee/webhook/{self.integration.id}'
        signature = hmac.new(
            secret.encode('utf-8'),
            f'https://odoo.example.com{path}|{payload}'.encode('utf-8'),
            hashlib.sha256,
        ).hexdigest()
        fake_request = Request(EnvironBuilder(
            path=path,
            base_url='https://odoo.example.com',
            method='POST',
            data=payload,
            headers={'Authorization': signature, 'Content-Type': 'application/json'},
        ).get_environ())
        mock_req = Mock(
            httprequest=fake_request,
            env=self.env,
            db=self.env.cr.dbname,
        )
        with patch('odoo.addons.omni_shopee.controllers.webhook.request', mock_req), \
                patch('odoo.addons.omni_core.controllers.webhook_base.request', mock_req), \
                patch.object(type(self.integration), 'get_base_url_config', return_value='https://odoo.example.com'), \
                patch.object(type(self.integration), '_shopee_dispatch_webhook_event') as mock_dispatch:
            resp = controller.receive_store_webhook(store_id=self.integration.id)
        return resp, mock_dispatch

    def test_webhook_unknown_push_code_is_acknowledged_without_dispatch(self):
        resp, mock_dispatch = self._post_store_webhook({'code': 99, 'shop_id': 123456, 'data': {}})
        self.assertEqual(resp.status_code, 200)
        mock_dispatch.assert_not_called()

    def test_webhook_muted_topic_is_acknowledged_without_dispatch(self):
        self.integration.shopee_webhook_order_status = False
        resp, mock_dispatch = self._post_store_webhook(
            {'code': 3, 'shop_id': 123456, 'data': {'ordersn': 'SN1', 'status': 'READY_TO_SHIP'}},
        )
        self.assertEqual(resp.status_code, 200)
        mock_dispatch.assert_not_called()

    def test_webhook_unknown_push_code_with_bad_signature_is_rejected(self):
        resp, mock_dispatch = self._post_store_webhook(
            {'code': 99, 'shop_id': 123456, 'data': {}}, secret='wrong_secret'
        )
        self.assertEqual(resp.status_code, 401)
        mock_dispatch.assert_not_called()


class TestShopeeWebhookRegistry(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Reg', 'channel': 'shopee', 'state': 'active',
            'shopee_shop_id': '123456',
        })

    def test_registry_maps_codes_to_existing_methods(self):
        handlers = self.integration._shopee_webhook_handlers()
        self.assertEqual(handlers[3][0], 'order_status_update')
        self.assertEqual(handlers[4][0], 'order_tracking_no')
        for _topic, _label, method_name in handlers.values():
            self.assertTrue(callable(getattr(self.integration, method_name, None)), method_name)

    def test_same_push_enqueued_once(self):
        payload = {'ordersn': 'SN1', 'status': 'READY_TO_SHIP', 'update_time': 1}
        self.integration._shopee_dispatch_webhook_event(3, payload)
        self.integration._shopee_dispatch_webhook_event(3, dict(payload))
        jobs = self.env['queue.job'].search([('identity_key', 'like', f'shopee:{self.integration.id}:3:%')])
        self.assertEqual(len(jobs), 1)

    def test_dispatch_string_and_invalid_codes(self):
        with patch.object(type(self.integration), 'with_delay', return_value=self.integration), \
                patch.object(type(self.integration), '_shopee_process_order_status_webhook') as handler:
            self.integration._shopee_dispatch_webhook_event('3', {'ordersn': 'SN', 'status': 'SHIPPED'})
            for bad in (None, 'abc', 99):
                self.integration._shopee_dispatch_webhook_event(bad, {'ordersn': 'SN'})
        handler.assert_called_once_with(ordersn='SN', status='SHIPPED', update_time=None)


class TestShopeeQueueChannel(TransactionCase):

    def test_webhook_jobs_bound_to_shopee_channel(self):
        channel = self.env.ref('omni_shopee.channel_shopee')
        for method in ('_shopee_process_order_status_webhook', '_shopee_process_tracking_webhook'):
            function = self.env['queue.job.function'].search([
                ('model_id.model', '=', 'omni.store'), ('method', '=', method)])
            self.assertEqual(function.channel_id, channel, method)


class TestShopeeTokenSession(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Tok',
            'channel': 'shopee',
            'shopee_shop_id': '1',
            'shopee_partner_id': '2',
            'shopee_partner_key': 'k',
        })
        self.integration._shopee_store_tokens({
            'key': 'old_access',
            'refresh_token': 'old_refresh',
            'access_token_expiration_date': fields.Datetime.to_string(
                fields.Datetime.now() - timedelta(minutes=10)
            ),
        })

    def test_refresh_reuses_token_refreshed_elsewhere(self):
        adapter = self.integration.adapter           # in-memory: expired old token
        self.integration._shopee_store_tokens({
            'key': 'fresh_access',
            'access_token_expiration_date': fields.Datetime.to_string(
                fields.Datetime.now() + timedelta(hours=3)
            ),
        })
        with self.enter_registry_test_mode(), \
                patch('odoo.addons.omni_shopee.shopee_api.requests.post') as mock_post:
            self.assertTrue(adapter.check_and_refresh_token())
            mock_post.assert_not_called()
        self.assertEqual(adapter.get_settings_value('key'), 'fresh_access')

    def test_auth_error_forces_one_refresh_and_replays(self):
        adapter = self.integration.adapter
        with patch.object(ShopeeAPIClient, '_shopee_request_once', side_effect=[
                ShopeeAPIError('get_order_detail', 'error_auth', 'expired'), {'ok': 1}]) as once, \
                patch.object(ShopeeAPIClient, 'check_and_refresh_token') as refresh, \
                self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as cm:
            self.assertEqual(adapter._shopee_request('get_order_detail'), {'ok': 1})
        refresh.assert_called_once_with(force=True, nowait=False)
        self.assertEqual(once.call_count, 2)
        self.assertTrue(any('rejected the access token' in log for log in cm.output))

    def test_second_auth_error_propagates(self):
        adapter = self.integration.adapter
        err = ShopeeAPIError('get_order_detail', 'error_auth', 'expired')
        with patch.object(ShopeeAPIClient, '_shopee_request_once', side_effect=[err, err]), \
                patch.object(ShopeeAPIClient, 'check_and_refresh_token') as refresh, \
                self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as cm:
            with self.assertRaises(ShopeeAPIError):
                adapter._shopee_request('get_order_detail')
        refresh.assert_called_once_with(force=True, nowait=False)
        self.assertTrue(any('rejected the access token' in log for log in cm.output))

    def test_concurrent_advisory_lock_contention_blocks_and_reuses_token(self):
        """Cursor A holds the advisory lock and writes a fresh token;
        session B in a thread on its own cursor blocks until A commits,
        then reuses A's token with no HTTP refresh.
        """
        from odoo.tests.common import DummyRLock
        from odoo.modules.registry import Registry
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store = create_store_without_default_products(setup_env, {
            'name': 'Contention Tok Store',
            'channel': 'shopee',
            'shopee_shop_id': '99887766',
            'shopee_partner_id': '3001',
            'shopee_partner_key': 'KEY_3001',
        })
        store._shopee_store_tokens({
            'key': 'STALE_ACCESS',
            'refresh_token': 'STALE_REFRESH',
            'access_token_expiration_date': fields.Datetime.to_string(
                fields.Datetime.now() - timedelta(minutes=10)
            ),
        })
        setup_cr.commit()
        store_id = store.id

        def cleanup_contention_store():
            clean_cr = self.registry.cursor()
            self.addCleanup(clean_cr.close)
            clean_env = self.env(cr=clean_cr)
            s = clean_env['omni.store'].browse(store_id)
            if s.exists():
                s.unlink()
                clean_cr.commit()
        self.addCleanup(cleanup_contention_store)

        thread_started = threading.Event()
        thread_finished = threading.Event()
        thread_b_result = {}
        thread_b_error = []

        def worker_b():
            worker_cr = None
            try:
                thread_started.set()
                worker_cr = self.registry.cursor()
                env_b = self.env(cr=worker_cr)
                store_b = env_b['omni.store'].browse(store_id)
                adapter_b = store_b.adapter
                with patch('odoo.addons.omni_shopee.shopee_api.requests.post') as mock_post:
                    res = adapter_b.check_and_refresh_token(force=True)
                    thread_b_result['res'] = res
                    thread_b_result['key'] = adapter_b.get_settings_value('key')
                    thread_b_result['mock_post_called'] = mock_post.called
            except Exception as e:
                thread_b_error.append(e)
            finally:
                if worker_cr:
                    try:
                        worker_cr.close()
                    except Exception:
                        pass
                thread_finished.set()

        cr_a = self.registry.cursor()
        cr_obs = self.registry.cursor()
        th_b = None
        try:
            # 1. Cursor A acquires transaction-level advisory lock
            cr_a.execute('SELECT pg_advisory_xact_lock(%s, %s)', (const.TOKEN_LOCK_NAMESPACE, store_id))

            # 2. Cursor A writes fresh token
            env_a = self.env(cr=cr_a)
            token_a = env_a['omni.shopee.token'].sudo().search([('store_id', '=', store_id)], limit=1)
            fresh_exp = fields.Datetime.now() + timedelta(hours=4)
            token_a.write({
                'access_token': 'FRESH_TOKEN_FROM_A',
                'refresh_token': 'REFRESH_TOKEN_FROM_A',
                'token_expire_datetime': fresh_exp,
            })
            env_a.flush_all()

            with patch.object(Registry, '_lock', DummyRLock()):
                try:
                    # 3. Start worker B in thread
                    th_b = threading.Thread(target=worker_b, daemon=True)
                    th_b.start()
                    self.assertTrue(thread_started.wait(timeout=5.0), "Thread B failed to start")

                    # 4. Prove B is actually waiting on the advisory lock via pg_locks
                    b_waiting = False
                    for _ in range(100):
                        cr_obs.execute(
                            """
                            SELECT 1 FROM pg_locks
                            WHERE locktype = 'advisory'
                              AND classid = %s
                              AND objid = %s
                              AND objsubid = 2
                              AND NOT granted
                            """,
                            (const.TOKEN_LOCK_NAMESPACE, store_id),
                        )
                        if cr_obs.fetchone():
                            b_waiting = True
                            break
                        if thread_finished.wait(0.05):
                            break
                    self.assertTrue(b_waiting, "Thread B was never observed waiting on the advisory lock in pg_locks")

                    # 5. Cursor A commits, releasing advisory lock
                    cr_a.commit()

                    # 6. Thread B should now unblock and finish promptly
                    self.assertTrue(thread_finished.wait(timeout=5.0), "Thread B must finish after Cursor A commits")
                finally:
                    try:
                        cr_a.rollback()
                    except Exception:
                        pass
                    if th_b and th_b.is_alive():
                        th_b.join(timeout=5.0)
                    self.assertFalse(
                        th_b.is_alive(),
                        "Worker B failed to terminate before leaving Registry._lock patch",
                    )
        finally:
            try:
                cr_a.rollback()
            except Exception:
                pass
            try:
                cr_a.close()
            except Exception:
                pass
            try:
                cr_obs.close()
            except Exception:
                pass

        if thread_b_error:
            raise thread_b_error[0]

        self.assertTrue(thread_b_result.get('res'))
        self.assertEqual(thread_b_result.get('key'), 'FRESH_TOKEN_FROM_A')
        self.assertFalse(thread_b_result.get('mock_post_called'), "Thread B must reuse A's token without HTTP POST")


class TestShopeeOrderStatusJob(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Status',
            'channel': 'shopee',
            'state': 'active',
        })
        partner = self.env['res.partner'].create({'name': 'B'})
        product = self.env['product.product'].create({'name': 'P', 'type': 'consu'})
        self.order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'company_id': self.integration.company_id.id,
            'omni_store_id': self.integration.id,
            'omni_external_ref': 'SN_STATUS',
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 10})],
        })
        self.order.action_confirm()

    def test_status_unknown_order_import_disabled(self):
        with patch.object(type(self.integration), 'is_order_import_enabled',
                          new_callable=PropertyMock, return_value=False), \
                patch.object(type(self.integration), '_omni_import_order') as fetch, \
                patch.object(ShopeeAPIClient, 'get_order_detail') as detail:
            self.integration._shopee_process_order_status_webhook('SN_NEW', 'READY_TO_SHIP')
        fetch.assert_not_called()
        detail.assert_not_called()

    def test_is_importable_order_status(self):
        self.assertTrue(self.integration._omni_is_importable_status(['READY_TO_SHIP']))
        self.assertTrue(self.integration._omni_is_importable_status(['PROCESSED']))
        self.assertTrue(self.integration._omni_is_importable_status(['CANCELLED']))
        self.assertTrue(self.integration._omni_is_importable_status(['TO_CONFIRM_RECEIVE']))
        self.assertTrue(self.integration._omni_is_importable_status(['TO_RETURN']))
        self.assertFalse(self.integration._omni_is_importable_status(['UNPAID']))
        self.assertFalse(self.integration._omni_is_importable_status(['NON_EXISTENT']))
        self.assertFalse(self.integration._omni_is_importable_status([]))

    def test_status_unknown_order_before_cut_off(self):
        self.integration.orders_cut_off_datetime = fields.Datetime.now()
        with patch.object(type(self.integration), 'is_order_import_enabled',
                          new_callable=PropertyMock, return_value=True), \
                patch.object(type(self.integration), '_omni_import_order') as fetch, \
                patch.object(ShopeeAPIClient, 'get_order_detail', return_value={'create_time': 1600000000}) as detail:
            self.integration._shopee_process_order_status_webhook('SN_OLD', 'READY_TO_SHIP')
        detail.assert_called_once_with('SN_OLD')
        fetch.assert_not_called()

    def test_status_existing_order_shipped_updates_workflow(self):
        with patch.object(type(self.order), '_omni_set_status', return_value=True) as set_status:
            self.integration._shopee_process_order_status_webhook('SN_STATUS', 'SHIPPED')
        set_status.assert_called_once_with('SHIPPED', False)

    def test_safe_cancel_outcomes(self):
        self.assertEqual(self.integration._shopee_safe_cancel(self.order, 'SN_STATUS'), 'cancelled')
        self.assertEqual(self.integration._shopee_safe_cancel(self.order, 'SN_STATUS'), 'already_cancelled')

    def test_blocked_cancel_ignores_edited_notice_title(self):
        picking = self.order.picking_ids[:1]
        picking.move_ids.quantity = 1
        picking.button_validate()
        self.integration._shopee_safe_cancel(self.order, 'SN_STATUS')
        activity = self.order.activity_ids
        activity.summary = 'Edited cancellation notice'
        self.integration._shopee_safe_cancel(self.order, 'SN_STATUS')
        self.assertEqual(self.order.activity_ids, activity)

    def test_safe_cancel_blocked_when_done_creates_one_activity(self):
        picking = self.order.picking_ids[:1]
        picking.move_ids.quantity = 1
        picking.button_validate()
        for _i in range(2):
            self.assertEqual(self.integration._shopee_safe_cancel(self.order, 'SN_STATUS'), 'blocked_done')
        self.assertEqual(self.env['mail.activity'].search_count([
            ('res_model', '=', 'sale.order'), ('res_id', '=', self.order.id)]), 1)

    def test_safe_cancel_blocked_when_posted_invoice_creates_one_activity(self):
        invoice = self.order._create_invoices()
        invoice.action_post()
        for _i in range(2):
            self.assertEqual(self.integration._shopee_safe_cancel(self.order, 'SN_STATUS'), 'blocked_invoice')
        self.assertEqual(self.order.state, 'sale')
        self.assertEqual(invoice.state, 'posted')
        self.assertEqual(self.env['mail.activity'].search_count([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('omni_alert_key', '=', 'shopee_order_cancellation'),
        ]), 1)
        self.assertTrue(any('customer invoice is already' in (msg.body or '') for msg in self.order.message_ids))

    def test_safe_cancel_draft_invoice_still_cancels_order(self):
        invoice = self.order._create_invoices()
        self.assertEqual(invoice.state, 'draft')
        self.assertEqual(self.integration._shopee_safe_cancel(self.order, 'SN_STATUS'), 'cancelled')
        self.assertEqual(self.order.state, 'cancel')
        self.assertEqual(invoice.state, 'cancel')

    def test_safe_cancel_blocked_when_done_and_posted_invoice_mentions_both(self):
        invoice = self.order._create_invoices()
        invoice.action_post()
        picking = self.order.picking_ids[:1]
        picking.move_ids.quantity = 1
        picking.button_validate()

        self.assertEqual(self.integration._shopee_safe_cancel(self.order, 'SN_BOTH'), 'blocked_done')
        self.assertEqual(self.order.state, 'sale')
        self.assertEqual(invoice.state, 'posted')
        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('omni_alert_key', '=', 'shopee_order_cancellation'),
        ])
        self.assertEqual(len(activities), 1)
        self.assertIn('already packed', activities.note)
        self.assertIn('customer invoice is already posted', activities.note)
        chatter = ' '.join(message.body or '' for message in self.order.message_ids)
        self.assertIn('hold the shipment', chatter)
        self.assertIn('customer invoice is already POSTED', chatter)


class TestShopeePollingStatusUpdate(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Polling',
            'channel': 'shopee',
            'state': 'active',
        })
        partner = self.env['res.partner'].create({'name': 'Buyer'})
        self.product = self.env['product.product'].create({'name': 'P', 'type': 'consu'})
        self.order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'company_id': self.integration.company_id.id,
            'omni_store_id': self.integration.id,
            'omni_external_ref': 'SN_POLL',
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 10})],
        })
        # Fixture leaves order in draft (no action_confirm)
        # Enable confirm_order for SHIPPED and COMPLETED
        for code, name in (('SHIPPED', 'Shipped'), ('COMPLETED', 'Completed')):
            st = self.env['omni.order.state'].search([
                ('store_id', '=', self.integration.id), ('code', '=', code)
            ], limit=1)
            if st:
                st.confirm_order = True
            else:
                self.env['omni.order.state'].create({
                    'store_id': self.integration.id,
                    'code': code,
                    'name': name,
                    'confirm_order': True,
                })
        self.input_record = self.env['omni.input.record'].create({
            'store_id': self.integration.id,
            'name': 'SN_POLL',
            'raw_data': {'order_sn': 'SN_POLL', 'order_status': 'READY_TO_SHIP'},
            'order_id': self.order.id,
        })

    def _poll(self, status):
        rec = self.integration._omni_create_input_record({
            'id': 'SN_POLL',
            'data': {'order_sn': 'SN_POLL', 'order_status': status},
        })
        for job in self.env['queue.job'].search([
            ('identity_key', '=like', f'shopee_poll_status:{self.integration.id}:%'),
            ('state', '=', 'pending'),
        ]):
            Job.load(self.env, job.uuid).perform()
            job.button_done()
        return rec

    def _poll_at(self, status, update_time=None):
        """Enqueue a polled status (not executed) the same way production polling does."""
        store = self.integration.with_context(test_queue_job_no_delay=False)
        data = {'order_sn': 'SN_POLL', 'order_status': status}
        if update_time is not None:
            data['update_time'] = update_time
        return store._omni_create_input_record({'id': 'SN_POLL', 'data': data})

    def _poll_jobs(self, status='%', state='pending'):
        return self.env['queue.job'].search([
            ('identity_key', '=like', f'shopee_poll_status:{self.integration.id}:SN_POLL:{status}:%'),
            ('state', '=', state),
        ], order='id')

    def _job_for(self, status, update_time):
        key_time = fields.Datetime.to_string(update_time) if update_time else 'none'
        return self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_poll_status:{self.integration.id}:SN_POLL:{status}:{key_time}'),
        ], limit=1)

    def _run_poll_job(self, job):
        Job.load(self.env, job.uuid).perform()
        job.button_done()

    def _error_activity_count(self):
        return self.env['mail.activity'].search_count([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('omni_alert_key', '=', 'shopee_status_update_error'),
        ])

    def test_polled_cancel_cancels_open_order(self):
        self.order.action_confirm()
        self._poll('CANCELLED')
        self.assertEqual(self.order.state, 'cancel')
        self.assertEqual(self.input_record._to_dict()['order_status'], 'CANCELLED')

    def test_untimed_poll_does_not_fetch_order_detail_again(self):
        previous = datetime(2000, 1, 2)
        self.order.write({'omni_status_code': 'READY_TO_SHIP', 'omni_status_time': previous})
        with patch.object(ShopeeAPIClient, 'get_order_detail', return_value={
            'order_status': 'CANCELLED', 'update_time': datetime(2000, 1, 3),
        }) as detail:
            self._poll('CANCELLED')
            detail.assert_not_called()
        self.assertEqual(self.order.state, 'draft')
        self.assertEqual(self.order.omni_status_code, 'READY_TO_SHIP')
        self.assertEqual(self.order.omni_status_time, previous)

    def test_cancel_after_done_delivery_is_blocked_and_polling_continues(self):
        self.order.action_confirm()
        picking = self.order.picking_ids[:1]
        picking.move_ids.quantity = 1
        picking.button_validate()
        self._poll('CANCELLED')
        self.assertNotEqual(self.order.state, 'cancel')
        self.assertEqual(self.input_record._to_dict()['order_status'], 'CANCELLED')
        self.assertEqual(self.env['mail.activity'].search_count([
            ('res_model', '=', 'sale.order'), ('res_id', '=', self.order.id)]), 1)

    def test_same_changed_status_handled_once(self):
        """Review Focus 2."""
        with patch.object(type(self.order), '_omni_set_status_result', return_value=(True, True)) as upd:
            self._poll('SHIPPED')
            self._poll('SHIPPED')
        upd.assert_called_once()

    def test_polled_status_enqueues_job_instead_of_running_inline(self):
        """GitHub #231: polled status transitions enqueue _shopee_process_order_status_webhook on root.shopee."""
        self.order.action_confirm()
        store = self.integration.with_context(test_queue_job_no_delay=False)
        payload = {'id': 'SN_POLL', 'data': {
            'order_sn': 'SN_POLL',
            'order_status': 'CANCELLED',
            'buyer_username': 'pii_buyer_name',
            'recipient_address': {'name': 'PII Receiver', 'phone': '0909123456', 'full_address': '1 PII Street'},
        }}
        store._omni_create_input_record(payload)
        store._omni_create_input_record(payload)
        key = f'shopee_poll_status:{store.id}:SN_POLL:CANCELLED:none'
        jobs = self.env['queue.job'].search([('identity_key', '=', key)])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs.method_name, '_shopee_process_order_status_webhook')
        self.assertEqual(jobs.channel, 'root.shopee')
        leaked = str(jobs.args) + str(jobs.kwargs) + str(jobs.name)
        for pii in ('pii_buyer_name', 'PII Receiver', '0909123456', '1 PII Street'):
            self.assertNotIn(pii, leaked)
        self.assertNotEqual(self.order.state, 'cancel')
        self.assertEqual(self.input_record._to_dict()['order_status'], 'READY_TO_SHIP')
        Job.load(self.env, jobs.uuid).perform()
        self.assertEqual(self.order.state, 'cancel')
        self.assertEqual(self.input_record._to_dict()['order_status'], 'CANCELLED')

    def test_out_of_order_stale_poll_job_does_not_overwrite_newer_raw_data(self):
        t1 = datetime(2024, 1, 1, 10, 0)
        t2 = datetime(2024, 1, 1, 11, 0)
        self._poll_at('SHIPPED', t1)
        self._poll_at('COMPLETED', t2)
        self._run_poll_job(self._job_for('COMPLETED', t2))
        self._run_poll_job(self._job_for('SHIPPED', t1))
        self.assertEqual(self.order.omni_status_code, 'COMPLETED')
        self.assertEqual(self.input_record._to_dict()['order_status'], 'COMPLETED')
        self.assertEqual(self._error_activity_count(), 0)

    def test_untimed_and_same_timestamp_conflict_do_not_overwrite_raw_data(self):
        t1 = datetime(2024, 1, 2, 10, 0)
        self.order.write({'omni_status_code': 'SHIPPED', 'omni_status_time': t1})
        self.input_record.raw_data = {
            'order_sn': 'SN_POLL', 'order_status': 'SHIPPED', 'update_time': t1,
        }
        self._poll_at('CANCELLED')
        self._poll_at('COMPLETED', t1)
        self._run_poll_job(self._job_for('CANCELLED', None))
        self._run_poll_job(self._job_for('COMPLETED', t1))
        self.assertEqual(self.input_record._to_dict()['order_status'], 'SHIPPED')
        self.assertEqual(self._error_activity_count(), 0)

    def test_same_status_different_timestamps_do_not_collapse_jobs(self):
        t1 = datetime(2024, 1, 3, 10, 0)
        t2 = datetime(2024, 1, 3, 11, 0)
        self._poll_at('SHIPPED', t1)
        self._poll_at('SHIPPED', t2)
        jobs = self._poll_jobs('SHIPPED')
        self.assertEqual(len(jobs), 2)
        self.assertNotEqual(jobs[0].identity_key, jobs[1].identity_key)
        self._run_poll_job(self._job_for('SHIPPED', t1))
        self._run_poll_job(self._job_for('SHIPPED', t2))
        self.assertEqual(self.order.omni_status_time, t2)

        t3 = datetime(2024, 1, 3, 12, 0)
        t4 = datetime(2024, 1, 3, 13, 0)
        self.order.write({'omni_status_code': 'READY_TO_SHIP', 'omni_status_time': False})
        self.input_record.raw_data = {'order_sn': 'SN_POLL', 'order_status': 'READY_TO_SHIP'}
        self._poll_at('SHIPPED', t3)
        self._poll_at('SHIPPED', t4)
        self._run_poll_job(self._job_for('SHIPPED', t4))
        self._run_poll_job(self._job_for('SHIPPED', t3))
        self.assertEqual(self.order.omni_status_time, t4)

    def test_polling_while_job_pending_deduplicates_same_event_and_enqueues_newer(self):
        t1 = datetime(2024, 1, 4, 10, 0)
        t2 = datetime(2024, 1, 4, 11, 0)
        self._poll_at('SHIPPED', t1)
        self._poll_at('SHIPPED', t1)
        self.assertEqual(len(self._poll_jobs('SHIPPED')), 1)
        self._poll_at('COMPLETED', t2)
        self.assertEqual(len(self._poll_jobs()), 2)
        for job in self._poll_jobs():
            self._run_poll_job(job)
        self.assertEqual(self.order.omni_status_code, 'COMPLETED')
        self.assertEqual(self.input_record._to_dict()['order_status'], 'COMPLETED')

    def test_unchanged_status_does_nothing(self):
        with patch.object(type(self.integration), '_shopee_process_order_status_webhook') as hook:
            rec = self._poll('READY_TO_SHIP')
        hook.assert_not_called()
        self.assertEqual(rec.id, self.input_record.id)
        self.assertEqual(self.order.state, 'draft')

    def test_polled_order_same_status_after_build_does_not_trigger_status_webhook(self):
        """After an import builds the order with a wrapped payload, a second poll of the same order
        with the SAME status does not call the status step and leaves the order unchanged."""
        detail = {
            'order_sn': 'SN_E2E_POLL',
            'order_status': 'READY_TO_SHIP',
            'create_time': 1700000000,
            'update_time': 1700000100,
            'buyer_user_id': 9999,
            'buyer_username': 'shopee_buyer',
            'recipient_address': {
                'name': 'Test Buyer',
                'full_address': '123 Test St',
                'phone': '0901234567',
                'city': 'Hanoi',
            },
            'item_list': [{
                'item_id': 1001,
                'model_id': 2001,
                'item_name': 'Product 1',
                'model_name': 'Var 1',
                'model_quantity_purchased': 1,
                'model_discounted_price': 100000.0,
                'model_sku': 'SKU-POLL-P1',
            }],
            'package_list': [{
                'package_number': 'PKG-001',
                'logistics_channel_id': 1,
                'shipping_carrier': 'Standard',
                'item_list': [{'item_id': 1001, 'model_id': 2001, 'model_quantity': 1}],
            }],
            'payment_method': 'ShopeePay',
            'total_amount': 100000.0,
            'currency': self.integration.company_id.currency_id.name,
        }
        wrapped = {
            'id': 'SN_E2E_POLL',
            'data': detail,
            'updated_at': '2023-11-14 10:00:00',
            'created_at': '2023-11-14 09:00:00',
        }
        shipping_prod = self.env['product.product'].create({
            'name': 'Shipping Product',
            'type': 'service',
        })
        self.integration.shipping_product_id = shipping_prod.id

        prod = self.env['product.product'].create({
            'name': 'Product 1',
            'default_code': 'SKU-POLL-P1',
            'type': 'consu',
        })
        prod._omni_create_mapping(self.integration, code='1001-2001', reference='SKU-POLL-P1')

        record = self.integration._omni_create_input_record({
            'id': 'SN_E2E_POLL',
            'data': detail,
        })
        self.assertTrue(record.update_required)

        with patch.object(ShopeeAPIClient, 'receive_order', return_value=wrapped):
            order = self.integration._omni_create_order_from_input(record)
        self.assertTrue(order)
        self.assertEqual(record.order_id, order)
        self.assertFalse(record.update_required)
        self.assertNotIn('data', record.raw_data)
        self.assertEqual(record._to_dict().get('order_status'), 'READY_TO_SHIP')

        order_write_date = order.write_date
        with patch.object(type(self.integration), '_shopee_process_order_status_webhook') as mock_webhook:
            poll_rec = self.integration._omni_create_input_record({
                'id': 'SN_E2E_POLL',
                'data': detail,
            })
            mock_webhook.assert_not_called()
        self.assertEqual(poll_rec, record)
        self.assertEqual(order.write_date, order_write_date)

    def test_input_file_without_order_only_refreshes_raw_data(self):
        """Review Focus 3."""
        uncreated_record = self.env['omni.input.record'].create({
            'store_id': self.integration.id,
            'name': 'SN_NEW',
            'raw_data': {'order_sn': 'SN_NEW', 'order_status': 'READY_TO_SHIP'},
        })
        with patch.object(type(self.integration), '_shopee_process_order_status_webhook') as hook:
            self.integration._omni_create_input_record({
                'id': 'SN_NEW',
                'data': {'order_sn': 'SN_NEW', 'order_status': 'CANCELLED'},
            })
        hook.assert_not_called()
        self.assertEqual(uncreated_record._to_dict()['order_status'], 'CANCELLED')

    def test_failed_handler_keeps_snapshot_and_flags_order_once(self):
        domain = [('res_model', '=', 'sale.order'), ('res_id', '=', self.order.id)]
        with patch.object(type(self.order), 'action_confirm', side_effect=UserError('step failure')) as spy:
            self._poll('SHIPPED')
            spy.assert_called()
        self.assertEqual(self.input_record._to_dict()['order_status'], 'READY_TO_SHIP')
        self.assertEqual(self.env['mail.activity'].search_count(domain), 1)

        # Polling again with failure does not duplicate activity
        with patch.object(type(self.order), 'action_confirm', side_effect=UserError('step failure')) as spy:
            self._poll('SHIPPED')
            spy.assert_called()
        self.assertEqual(self.env['mail.activity'].search_count(domain), 1)

    def test_failure_flag_realerts_after_activity_done(self):
        domain = [('res_model', '=', 'sale.order'), ('res_id', '=', self.order.id)]
        with patch.object(type(self.order), 'action_confirm', side_effect=UserError('step failure')) as spy:
            self._poll('SHIPPED')
            spy.assert_called()
        self.assertEqual(self.env['mail.activity'].search_count(domain), 1)

        activity = self.env['mail.activity'].search(domain, limit=1)
        activity.action_feedback(feedback='fixed')
        self.assertEqual(self.env['mail.activity'].search_count(domain), 0)

        with patch.object(type(self.order), 'action_confirm', side_effect=UserError('step failure')) as spy:
            self._poll('COMPLETED')
            spy.assert_called()
        self.assertEqual(self.env['mail.activity'].search_count(domain), 1)
        self.assertEqual(self.input_record._to_dict()['order_status'], 'READY_TO_SHIP')

    def test_concurrency_error_in_handler_propagates_for_retry(self):
        domain = [('res_model', '=', 'sale.order'), ('res_id', '=', self.order.id)]
        with patch.object(type(self.order), 'action_confirm',
                          side_effect=psycopg2.errors.SerializationFailure()) as spy:
            with self.assertRaises(psycopg2.errors.SerializationFailure):
                self._poll('SHIPPED')
            spy.assert_called()
        self.assertEqual(self.env['mail.activity'].search_count(domain), 0)

    def test_transient_handler_error_is_retryable(self):
        with patch.object(type(self.order), 'action_confirm',
                          side_effect=ShopeeAPIError('x', 'error_server', 'busy')) as spy:
            with self.assertRaises(RetryableJobError):
                self._poll('SHIPPED')
            spy.assert_called()

    def test_transient_connection_error_is_retryable(self):
        with patch.object(type(self.order), 'action_confirm',
                          side_effect=requests.ConnectionError('Network unreachable')) as spy:
            with self.assertRaises(RetryableJobError):
                self._poll('SHIPPED')
            spy.assert_called()


class TestShopeeOrderPartnerRace(TransactionCase):
    """Two order jobs of one buyer may both create the buyer's external record; the later one retries."""

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Race',
            'channel': 'shopee',
        })
        self.partner = self.env['res.partner'].create({'name': 'Buyer Race'})

    def _create_mapping(self, partner, error):
        with patch.object(type(self.env['omni.external.mapping']), 'create', side_effect=error):
            return partner._omni_create_mapping(self.integration, code='98552114', name=partner.name)

    def _make_real_unique_violation(self):
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute(
                    "INSERT INTO omni_external_mapping (store_id, res_model, res_id, code, name) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (self.integration.id, 'res.partner', self.partner.id, '98552114', 'buyer')
                )
                self.env.cr.execute(
                    "INSERT INTO omni_external_mapping (store_id, res_model, res_id, code, name) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (self.integration.id, 'res.partner', self.partner.id, '98552114', 'buyer')
                )
        except psycopg2.errors.UniqueViolation as ex:
            return ex
        return None

    @mute_logger('odoo.sql_db')
    def test_duplicate_partner_external_is_retried(self):
        error = self._make_real_unique_violation()
        with self.assertRaises(RetryableJobError):
            self._create_mapping(self.partner.with_context(job_uuid='race'), error)
        with self.assertRaises(UserError):
            self._create_mapping(self.partner, error)

    @mute_logger('odoo.sql_db')
    def test_real_duplicate_in_the_database_is_retried(self):
        self.partner._omni_create_mapping(self.integration, code='98552114', name='buyer')
        partner2 = self.env['res.partner'].create({'name': 'Buyer 2'})
        empty_mapping = self.env['omni.external.mapping']
        with patch.object(type(empty_mapping), 'search', return_value=empty_mapping), \
                self.assertRaises(RetryableJobError):
            partner2.with_context(job_uuid='race')._omni_create_mapping(
                self.integration, code='98552114', name='buyer2'
            )

    def test_other_integrity_errors_are_raised(self):
        error = psycopg2.errors.UniqueViolation('duplicate key value violates unique constraint "res_partner_ref_uniq"')
        with self.assertRaises(psycopg2.errors.UniqueViolation):
            self._create_mapping(self.partner, error)


class TestShopeeTask10Additional(OmniCase):

    def setUp(self):
        super().setUp()
        self.fake_adapter_patcher.stop()
        self.integration = self.env['omni.store'].create({
            'name': 'Additional',
            'channel': 'shopee',
            'state': 'active',
            'company_id': self.company.id,
        })
        self.partner = self.env['res.partner'].create({
            'name': 'Buyer Add',
            'company_id': self.company.id,
        })
        self.product = self.env['product.product'].create({'name': 'P Add', 'type': 'consu'})

    def test_cancelled_cancels_order_without_cancel_order_flag(self):
        """CANCELLED via polling and webhook cancels order without cancel_order flag."""
        self.env['omni.order.state'].search([('store_id', '=', self.integration.id)]).write({'cancel_order': False})

        # Test via webhook
        order1 = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.integration.company_id.id,
            'omni_store_id': self.integration.id,
            'omni_external_ref': 'SN_CANCEL_HOOK',
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 10})],
        })
        order1.action_confirm()
        self.integration._shopee_process_order_status_webhook('SN_CANCEL_HOOK', 'CANCELLED')
        self.assertEqual(order1.state, 'cancel')

        # Test via polling
        order2 = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.integration.company_id.id,
            'omni_store_id': self.integration.id,
            'omni_external_ref': 'SN_CANCEL_POLL',
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 10})],
        })
        order2.action_confirm()
        self.env['omni.input.record'].create({
            'store_id': self.integration.id,
            'name': 'SN_CANCEL_POLL',
            'raw_data': {'order_sn': 'SN_CANCEL_POLL', 'order_status': 'READY_TO_SHIP'},
            'order_id': order2.id,
        })
        self.integration._omni_create_input_record({
            'id': 'SN_CANCEL_POLL',
            'data': {'order_sn': 'SN_CANCEL_POLL', 'order_status': 'CANCELLED'},
        })
        self._run_pending_poll_status_jobs()
        self.assertEqual(order2.state, 'cancel')

    def _run_pending_poll_status_jobs(self):
        for job in self.env['queue.job'].search([
            ('identity_key', '=like', f'shopee_poll_status:{self.integration.id}:%'),
            ('state', '=', 'pending'),
        ]):
            Job.load(self.env, job.uuid).perform()
            job.button_done()

    def test_in_cancel_twice_creates_single_activity_order_stays_open(self):
        """IN_CANCEL twice -> 1 activity, order not cancelled."""
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.integration.company_id.id,
            'omni_store_id': self.integration.id,
            'omni_external_ref': 'SN_INCANCEL',
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 10})],
        })
        order.action_confirm()
        for _ in range(2):
            self.integration._shopee_process_order_status_webhook('SN_INCANCEL', 'IN_CANCEL')
        self.assertEqual(order.state, 'sale')
        self.assertEqual(self.env['mail.activity'].search_count([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', order.id),
            ('summary', '=', 'Shopee Cancellation Request: SN_INCANCEL'),
        ]), 1)

    def test_polling_error_keeps_old_raw_data_and_updates_after_fix(self):
        """Polling error keeps old raw_data, subsequent poll after config fix updates raw_data."""
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.integration.company_id.id,
            'omni_store_id': self.integration.id,
            'omni_external_ref': 'SN_FIX_POLL',
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 10})],
        })
        input_rec = self.env['omni.input.record'].create({
            'store_id': self.integration.id,
            'name': 'SN_FIX_POLL',
            'raw_data': {'order_sn': 'SN_FIX_POLL', 'order_status': 'READY_TO_SHIP'},
            'order_id': order.id,
        })
        st = self.env['omni.order.state'].search([
            ('store_id', '=', self.integration.id), ('code', '=', 'SHIPPED')
        ], limit=1)
        st.confirm_order = True

        # First poll with error in action_confirm
        with patch.object(type(order), 'action_confirm', side_effect=UserError('Cannot confirm')):
            self.integration._omni_create_input_record({
                'id': 'SN_FIX_POLL',
                'data': {'order_sn': 'SN_FIX_POLL', 'order_status': 'SHIPPED'},
            })
            self._run_pending_poll_status_jobs()
        self.assertEqual(input_rec._to_dict()['order_status'], 'READY_TO_SHIP')

        # Second poll after fix succeeds
        self.integration._omni_create_input_record({
            'id': 'SN_FIX_POLL',
            'data': {'order_sn': 'SN_FIX_POLL', 'order_status': 'SHIPPED'},
        })
        self._run_pending_poll_status_jobs()
        self.assertEqual(order.state, 'sale')
        self.assertEqual(input_rec._to_dict()['order_status'], 'SHIPPED')

    def test_status_webhook_and_polling_both_write_omni_status_time(self):
        """Status webhook and polling both write omni_status_time from update_time."""
        t1 = 1700001000
        t2 = 1700002000
        dt1 = datetime.fromtimestamp(t1, tz=timezone.utc).replace(tzinfo=None)
        dt2 = datetime.fromtimestamp(t2, tz=timezone.utc).replace(tzinfo=None)

        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.integration.company_id.id,
            'omni_store_id': self.integration.id,
            'omni_external_ref': 'SN_TIME_TEST',
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 10})],
        })
        self.env['omni.input.record'].create({
            'store_id': self.integration.id,
            'name': 'SN_TIME_TEST',
            'raw_data': {'order_sn': 'SN_TIME_TEST', 'order_status': 'READY_TO_SHIP'},
            'order_id': order.id,
        })

        # Webhook
        self.integration._shopee_process_order_status_webhook('SN_TIME_TEST', 'IN_CANCEL', update_time=t1)
        self.assertEqual(order.omni_status_time, dt1)

        # Polling
        self.integration._omni_create_input_record({
            'id': 'SN_TIME_TEST',
            'data': {'order_sn': 'SN_TIME_TEST', 'order_status': 'CANCELLED', 'update_time': t2},
        })
        self._run_pending_poll_status_jobs()
        self.assertEqual(order.omni_status_time, dt2)

    def test_omni_user_has_read_only_access_to_hold_line(self):
        """Omni users can read recovery windows but cannot modify them."""
        self.assertTrue(self.user_a.has_group('omni_core.group_omni_user'))
        self.assertFalse(self.user_a.has_group('omni_core.group_omni_manager'))
        hold = self.env['omni.shopee.import.hold'].create({
            'store_id': self.integration.id,
            'run_id': 'run_hold_line_access',
            't0': 100,
            'time_from': 100,
        })
        line_model = self.env['omni.shopee.import.hold.line']
        vals = {'hold_id': hold.id, 'lo': 100, 'hi': 100, 'order_status': 'PROCESSED'}
        line = line_model.create(vals).with_user(self.user_a)

        self.assertEqual(line.read(['order_status']), [{'id': line.id, 'order_status': 'PROCESSED'}])
        with self.assertRaises(AccessError):
            line_model.with_user(self.user_a).create(dict(vals, order_status='READY_TO_SHIP'))
        with self.assertRaises(AccessError):
            line.write({'state': 'resolved'})
        with self.assertRaises(AccessError):
            line.unlink()

    def test_hold_line_recovery_details_are_manager_only(self):
        """Basic window data and counts are readable without exposing recovery diagnostics."""
        hold = self.env['omni.shopee.import.hold'].create({
            'store_id': self.integration.id,
            'run_id': 'run_hold_details',
        })
        diagnostics = {
            'history_error': 'History error for fixture-order',
            'cursor_error': 'Cursor error for fixture-order',
            'recovery_cursor': 'fixture-cursor',
            'recovery_scan_state': 'fixture-checkpoint',
            'recovery_pasted_sns': 'fixture-order',
            'candidate_ids': [fields.Command.create({
                'pass_id': 'fixture-pass', 'order_sn': 'fixture-order', 'outcome': 'missing_detail',
            })],
        }
        line = self.env['omni.shopee.import.hold.line'].create(dict(
            diagnostics, hold_id=hold.id, lo=100, hi=100, order_status='PROCESSED',
            recovery_phase='done', recovery_pass_id='fixture-pass',
        ))
        line._shopee_recovery_evaluate()
        protected_fields = ['blocking_reason', *diagnostics]
        ordinary_line = line.with_user(self.user_a)
        result = ordinary_line.read()[0]
        self.assertEqual((result['order_status'], result['state'], result['order_count']), ('PROCESSED', 'open', 0))
        self.assertTrue(result['outcome_summary'])
        manager_result = line.with_user(self.manager_a).read(protected_fields)[0]
        self.assertIn('fixture-order (missing_detail)', manager_result['blocking_reason'])
        self.assertEqual(manager_result['candidate_ids'], line.candidate_ids.ids)
        for field in protected_fields:
            with self.subTest(field=field):
                self.assertNotIn(field, result)
                with self.assertRaises(AccessError):
                    ordinary_line.read([field])
        activity = self.env['mail.activity'].search([
            ('res_model', '=', 'omni.store'),
            ('res_id', '=', self.integration.id),
            ('activity_type_id', '=', self.env.ref(const.HOLD_TECH_ACTIVITY_TYPE).id),
        ])
        self.assertIn('Recover Dense Windows', activity.note)
        self.assertNotIn('fixture-order', activity.note)

    def test_company_isolation_hold_and_lines(self):
        """assert_company_isolated for omni.shopee.import.hold and omni.shopee.import.hold.line."""
        hold = self.env['omni.shopee.import.hold'].create({
            'store_id': self.integration.id,
            'run_id': 'run_comp_test',
            't0': 1700000000,
            'time_from': 1700000000,
        })
        line = self.env['omni.shopee.import.hold.line'].create({
            'hold_id': hold.id,
            'lo': 1700000000,
            'hi': 1700000000,
            'order_status': 'PROCESSED',
        })
        self.assert_company_isolated(hold, user=self.manager_b)
        self.assert_company_isolated(line, user=self.manager_b)
        wizard = self.env['omni.shopee.dense.window.resolve'].create({
            'hold_id': hold.id,
            'pasted_order_sns': 'SN123',
        })
        self.assert_company_isolated(wizard, user=self.manager_b)

    def test_adapter_fresh_instance_per_call_and_credential_edit(self):
        """Item 1: _omni_get_adapter() builds a fresh adapter every time and credential edit is visible."""
        ad1 = self.integration._omni_get_adapter()
        ad2 = self.integration._omni_get_adapter()
        self.assertIsNot(ad1, ad2)

        self.integration.shopee_partner_id = '999999'
        ad3 = self.integration._omni_get_adapter()
        self.assertEqual(ad3.get_settings_value('partner_id'), '999999')
        self.assertNotEqual(ad1.get_settings_value('partner_id'), '999999')

    def test_recovery_job_access_error_when_manager_company_access_revoked(self):
        """Item 4: Start recovery via real producer _shopee_recovery_start() as authorized manager;
        revoke company access; perform job -> AccessError, no progress write, no checkpoint write.
        """
        checkpoint_before = fields.Datetime.to_datetime('2026-01-01 00:00:00')
        self.integration.write({'last_receive_orders_datetime': checkpoint_before})
        hold = self.env['omni.shopee.import.hold'].create({
            'store_id': self.integration.id,
            'run_id': 'run_elev_test',
            't0': 1700000000,
            'time_from': 1700000000,
            'state': 'held',
        })
        line = self.env['omni.shopee.import.hold.line'].create({
            'hold_id': hold.id,
            'lo': 1700000000,
            'hi': 1700000000,
            'order_status': 'PROCESSED',
        })
        # Real producer call as authorized manager
        line.with_user(self.manager_a)._shopee_recovery_start()
        line.invalidate_recordset()
        initial_seq = line.recovery_seq
        initial_phase = line.recovery_phase
        self.assertEqual(initial_seq, 1)

        job = self.env['queue.job'].search([
            ('identity_key', '=', f"omni-shopee-recovery-{line.id}-{line.recovery_chain_id}-1"),
            ('state', '=', 'pending'),
        ], limit=1)
        self.assertTrue(job, 'Recovery job must be enqueued by real producer _shopee_recovery_start')

        # Revoke manager's company access
        self.manager_a.write({
            'company_id': self.company_b.id,
            'company_ids': [fields.Command.set([self.company_b.id])],
        })

        with self.assertRaises(AccessError):
            Job.load(self.env, job.uuid).perform()

        line.invalidate_recordset()
        self.assertEqual(line.recovery_seq, initial_seq)
        self.assertEqual(line.recovery_phase, initial_phase)
        self.integration.invalidate_recordset()
        self.assertEqual(self.integration.last_receive_orders_datetime, checkpoint_before)

    def test_release_hold_access_error_when_user_company_access_revoked(self):
        """Item 4: Release hold check authorizes as real user without sudo; revoking company access -> AccessError."""
        checkpoint_before = fields.Datetime.to_datetime('2026-01-01 00:00:00')
        self.integration.write({'last_receive_orders_datetime': checkpoint_before})
        hold = self.env['omni.shopee.import.hold'].create({
            'store_id': self.integration.id,
            'run_id': 'run_rel_elev_test',
            't0': 1700000000,
            'time_from': 1700000000,
            'state': 'held',
        })
        self.env['omni.shopee.import.hold.line'].create({
            'hold_id': hold.id,
            'lo': 1700000000,
            'hi': 1700000000,
            'order_status': 'PROCESSED',
            'state': 'resolved',
        })
        # manager_b has only company_b access, not store's company; sudo() simulates inherited sudo
        with self.assertRaises(AccessError):
            hold.with_user(self.manager_b).sudo()._shopee_try_release()

        hold.invalidate_recordset()
        self.assertEqual(hold.state, 'held')
        self.integration.invalidate_recordset()
        self.assertEqual(self.integration.last_receive_orders_datetime, checkpoint_before)

    def test_recovery_job_identity_deduplicates_duplicate_enqueue(self):
        """Item 5: Enqueueing the same recovery step twice results in only one pending job."""
        hold = self.env['omni.shopee.import.hold'].create({
            'store_id': self.integration.id,
            'run_id': 'run_ident_test',
            't0': 1700000000,
            'time_from': 1700000000,
        })
        line = self.env['omni.shopee.import.hold.line'].create({
            'hold_id': hold.id,
            'lo': 1700000000,
            'hi': 1700000000,
            'order_status': 'PROCESSED',
            'recovery_chain_id': 'chain_ident',
            'recovery_seq': 1,
        })
        line._shopee_recovery_enqueue()
        line._shopee_recovery_enqueue()
        expected_key = f"omni-shopee-recovery-{line.id}-chain_ident-1"
        jobs = self.env['queue.job'].search([
            ('identity_key', '=', expected_key),
            ('state', '=', 'pending'),
        ])
        self.assertEqual(len(jobs), 1)

    def test_shopee_sync_bot_import_creates_partner_and_carrier(self):
        """The configured Shopee bot can import a new buyer and carrier without global create access."""
        self.user_a.write({
            'group_ids': [fields.Command.link(self.env.ref('sales_team.group_sale_salesman').id)],
        })
        self.assertTrue(self.user_a.has_group('omni_core.group_omni_user'))
        self.assertFalse(self.user_a.has_group('base.group_partner_manager'))
        self.assertFalse(self.env['res.partner'].with_user(self.user_a).has_access('create'))
        self.env['ir.config_parameter'].set_int('omni_core.shopee_sync_user_id', self.user_a.id)
        carrier_model = self.env['delivery.carrier'].with_user(self.user_a)
        self.assertFalse(carrier_model.has_access('create'))
        carrier_name = 'Pilot test carrier'
        self.assertFalse(carrier_model.search([('name', '=', carrier_name)]))
        record = self.env['omni.input.record'].create({
            'store_id': self.integration.id,
            'name': 'SN_CARRIER_TEST',
            'update_required': False,
            'raw_data': {
                'order_sn': 'SN_CARRIER_TEST',
                'order_status': 'READY_TO_SHIP',
                'buyer_user_id': 'buyer',
                'buyer_username': 'buyer',
                'currency': self.company.currency_id.name,
                'shipping_carrier': carrier_name,
                'estimated_shipping_fee': 50.0,
            },
        }).with_user(self.user_a)

        record.process()
        self.perform_jobs(method_name='_omni_create_order_from_input')

        self.assertTrue(record.order_id)
        self.assertEqual(record.order_id.create_uid, self.user_a)
        self.assertEqual(record.order_id.partner_id.name, 'buyer')
        self.assertEqual(record.order_id.partner_id.create_uid, self.user_a)
        self.assertEqual(record.order_id.partner_id.company_id, self.integration.company_id)
        self.assert_company_isolated(record.order_id.partner_id)
        self.assertEqual(record.order_id.carrier_id.name, carrier_name)
        self.assertEqual(record.order_id.carrier_id.company_id, self.integration.company_id)

    def test_omni_user_import_end_to_end(self):
        """Item 7: Ordinary omni user (group_omni_user) end-to-end import test with mocked Shopee."""
        group_manager = self.env.ref('omni_core.group_omni_manager')
        self.assertNotIn(group_manager, self.user_a.group_ids)

        partner_manager_group = self.env.ref('base.group_partner_manager')
        salesman_group = self.env.ref('sales_team.group_sale_salesman')
        self.user_a.write({
            'group_ids': [fields.Command.link(partner_manager_group.id), fields.Command.link(salesman_group.id)],
        })
        self.assertNotIn(group_manager, self.user_a.group_ids)

        self._run_order_import_end_to_end(create_product=False)

    def test_sync_cron_import_creates_unknown_sku(self):
        self._run_order_import_end_to_end(create_product=True)

    def _run_order_import_end_to_end(self, create_product):
        start_dt = fields.Datetime.now() - timedelta(hours=2)
        t_order = int(datetime.now(timezone.utc).timestamp()) - 3600
        shipping_product = self.env['product.product'].create({'name': 'Shopee Delivery', 'type': 'service'})
        carrier = self.env['delivery.carrier'].search([
            ('name', '=', 'Shopee Shipping'),
            ('company_id', 'in', [self.integration.company_id.id, False]),
        ], limit=1)
        if not carrier:
            self.env['delivery.carrier'].create({
                'name': 'Shopee Shipping',
                'delivery_type': 'fixed',
                'product_id': shipping_product.id,
                'company_id': self.integration.company_id.id,
            })
        self.integration.write({
            'shopee_partner_id': '123456',
            'shopee_partner_key': 'test_partner_key',
            'shopee_shop_id': '998877',
            'import_enabled': True,
            'auto_create_products': create_product,
            'last_receive_orders_datetime': start_dt,
            'shipping_product_id': shipping_product.id,
            'fallback_product_id': shipping_product.id,
        })
        self.integration._shopee_store_tokens({'key': 'test_token', 'refresh_token': 'test_rt'})
        model_id = 0 if create_product else 201
        if not create_product:
            self.product.taxes_id = [fields.Command.clear()]
            self.product.default_code = 'SKU-USER-E2E'
            self.product._omni_create_mapping(self.integration, code='101-201', reference='SKU-USER-E2E')
        self.partner._omni_create_mapping(self.integration, code='1234', name='buyer_test')

        def fake_shopee_request(client, operation, method='GET', params=None, body=None, **kwargs):
            if operation == 'get_order_list':
                return {
                    'order_list': [{'order_sn': 'SN_USER_E2E'}],
                    'more': False,
                    'next_cursor': '',
                }
            if operation == 'get_order_detail':
                return {
                    'order_list': [{
                        'order_sn': 'SN_USER_E2E',
                        'order_status': 'READY_TO_SHIP',
                        'create_time': t_order,
                        'update_time': t_order,
                        'total_amount': 50000.0,
                        'currency': self.company.currency_id.name,
                        'payment_method': 'ShopeePay',
                        'buyer_user_id': 1234,
                        'buyer_username': 'buyer_test',
                        'item_list': [{
                            'item_id': 101,
                            'model_id': model_id,
                            'item_name': 'Test Item',
                            'model_name': 'Standard',
                            'model_sku': 'SKU-USER-E2E',
                            'model_quantity_purchased': 1,
                            'model_discounted_price': 50000.0,
                        }],
                    }],
                }
            if operation == 'get_escrow_detail':
                return {'order_sn': params['order_sn']}
            if operation == 'get_item_base_info':
                return {'item_list': [{
                    'item_id': 101,
                    'item_name': 'Test Item',
                    'item_sku': 'SKU-USER-E2E',
                    'has_model': False,
                }]}
            return {}

        cron = self.integration.receive_orders_cron_id
        sync_user = self.env.ref('omni_core.user_omni_sync')
        with patch.object(ShopeeAPIClient, '_shopee_request', autospec=True, side_effect=fake_shopee_request):
            if create_product:
                self.assertEqual(cron.user_id, sync_user)
                cron.ir_actions_server_id.with_user(sync_user).run()
            else:
                self.assertTrue(self.integration.with_user(self.user_a)._omni_receive_orders_start())
            self.perform_jobs()

        order = self.env['sale.order'].search([('omni_external_ref', '=', 'SN_USER_E2E')])
        self.assertTrue(order)
        self.assertEqual(order.omni_store_id, self.integration)
        self.assertEqual(order.create_uid, sync_user if create_product else self.user_a)
        if create_product:
            product = self.env['product.product']._omni_from_external(self.integration, '101-0')
            self.assertTrue(product)
            self.assertEqual(product.default_code, 'SKU-USER-E2E')
            self.assertEqual(product.company_id, self.integration.company_id)
            self.assertEqual(product.product_tmpl_id.create_uid, sync_user)
            self.assertIn(product, order.order_line.product_id)
        self.integration.invalidate_recordset()
        self.assertGreater(
            self.integration.last_receive_orders_datetime,
            start_dt,
        )

    def test_checkpoint_whitelist_excludes_config_date_fields(self):
        """M10: shopee_orders_since and shopee_order_history_floor cannot be written via checkpoint."""
        with self.assertRaises(AccessError):
            self.integration._omni_write_checkpoint({'shopee_orders_since': fields.Date.today()})
        with self.assertRaises(AccessError):
            self.integration._omni_write_checkpoint({'shopee_order_history_floor': fields.Date.today()})

    def test_code4_tracking_retries_when_input_pending_without_order(self):
        """Push 4 retries when the sale order is still being imported."""
        ordersn = 'PENDING_SN_NO_ORDER'
        rec = self.env['omni.input.record'].create({
            'store_id': self.integration.id,
            'name': ordersn,
            'raw_data': {'order_sn': ordersn},
        })
        self.assertFalse(rec.order_id)
        self.assertIn(rec.state, ('draft', 'pending'))
        with self.assertRaises(RetryableJobError) as ctx:
            self.integration._shopee_process_tracking_webhook(ordersn, 'VN_SPX_RETRY')
        self.assertEqual(ctx.exception.seconds, 60)

        self.assertIsNone(
            self.integration._shopee_process_tracking_webhook('NO_SUCH_SN', 'VN_SPX_DROP')
        )


class TestShopeeImportClaimPageMessages(OmniCase):

    def test_claim_page_none_without_run_id_message(self):
        store = self.env['omni.store'].create({'name': 'Claim Msg Store', 'channel': 'shopee'})
        with self.assertRaises(UserError) as cm:
            store._shopee_import_claim_page(None)
        self.assertIn('Click "Import Orders Now" on the store or wait for the scheduled action.', str(cm.exception))
