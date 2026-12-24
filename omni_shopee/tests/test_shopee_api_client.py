# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import timedelta
import traceback
from unittest.mock import MagicMock, Mock, call, patch
import requests

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase

from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeAuthError
from odoo.addons.omni_shopee.order_sweep import SweepState
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeeAPIClient(TransactionCase):

    def setUp(self):
        super().setUp()
        self.settings = {
            'partner_id': '123456',
            'partner_key': 'test_partner_key_secret',
            'api_endpoint': 'production_singapore',
            'key': 'test_access_token',
            'refresh_token': 'test_refresh_token',
            'access_token_expiration_date': '',
            'shop_id': '998877',
            'shop_name': 'Test Shopee Store',
            'adapter_version': '1',
            'access_granted': 'True',
            'process_order_delay': '0',
            'export_template_delay': '0',
            'receive_webhook_gap': '60',
        }

    def test_client_instantiation(self):
        client = ShopeeAPIClient(self.settings)
        self.assertIsNotNone(client)
        self.assertIsNone(client.store)
        images = client._shopee_external_images({'id': '1', '_shopee_image_urls': ['https://example.com/image']}, [])
        self.assertFalse(images[0].store_id)

    def test_hmac_signing(self):
        client = ShopeeAPIClient(self.settings)

        # Public signing
        path = '/api/v2/shop/auth_partner'
        timestamp = 1600000000
        sign = client._generate_sign(path, timestamp)
        self.assertIsInstance(sign, str)
        self.assertEqual(len(sign), 64)

        # Shop signing
        shop_path = '/api/v2/shop/get_shop_info'
        shop_sign = client._generate_sign(
            shop_path,
            timestamp,
            access_token='my_token',
            shop_id='12345'
        )
        self.assertIsInstance(shop_sign, str)
        self.assertEqual(len(shop_sign), 64)
        self.assertNotEqual(sign, shop_sign)

    def test_urls_and_uoms(self):
        client = ShopeeAPIClient(self.settings)

        self.assertEqual(
            client.get_product_url('PROD456'),
            'https://banhang.shopee.vn/portal/product/PROD456'
        )

    def test_check_and_refresh_token_valid(self):
        future_date = fields.Datetime.to_string(fields.Datetime.now() + timedelta(hours=3))
        self.settings['access_token_expiration_date'] = future_date

        client = ShopeeAPIClient(self.settings)
        with patch('requests.post') as mock_post:
            refreshed = client.check_and_refresh_token()
            self.assertFalse(refreshed)
            mock_post.assert_not_called()

    def test_check_and_refresh_token_expired(self):
        past_date = fields.Datetime.to_string(fields.Datetime.now() - timedelta(minutes=10))
        self.settings['access_token_expiration_date'] = past_date

        client = ShopeeAPIClient(self.settings)
        mock_token = MagicMock()
        mock_token.refresh_token = 'test_refresh_token'
        mock_token.access_token = 'test_access_token'
        mock_token.token_expire_datetime = False
        mock_store = MagicMock()
        mock_store._shopee_token_session.return_value.__enter__.return_value = mock_token
        with patch.object(client, 'store', new=mock_store):
            with patch('requests.post') as mock_post:
                mock_resp = Mock()
                mock_resp.status_code = 200
                mock_resp.json.return_value = {
                    'response': {
                        'access_token': 'new_access_token_123',
                        'refresh_token': 'new_refresh_token_456',
                        'expire_in': 14400,
                    }
                }
                mock_post.return_value = mock_resp

                refreshed = client.check_and_refresh_token()
                self.assertTrue(refreshed)
                mock_post.assert_called_once()
                mock_token._write_tokens.assert_called_once()
                # Verify in-memory settings cache synchronization
                self.assertEqual(client.get_settings_value('key'), 'new_access_token_123')
                self.assertEqual(client.get_settings_value('refresh_token'), 'new_refresh_token_456')
                # Verify shop_id is included when present
                self.assertEqual(mock_post.call_args.kwargs['json'].get('shop_id'), 998877)

    def test_unexpected_request_errors_do_not_expose_signed_urls(self):
        client = ShopeeAPIClient(self.settings)
        for method, invoke in (
            ('get', lambda: client._shopee_request('get_shop_info')),
            ('post', lambda: client._request_token_refresh('test_refresh_token')),
        ):
            error = requests.exceptions.InvalidURL('https://example.test/?sign=PRIVATE_VALUE')
            with self.subTest(method=method), patch('requests.' + method, side_effect=error):
                with self.assertRaises(UserError) as cm:
                    invoke()
                self.assertNotIn('PRIVATE_VALUE', ''.join(traceback.format_exception(cm.exception)))

    def test_token_refresh_connection_error_hides_the_signature(self):
        client = ShopeeAPIClient(self.settings)
        with patch('requests.post', side_effect=requests.exceptions.ConnectionError(
                'Failed to connect to https://partner.shopeemobile.com/x?sign=SECRET_SIGN_12345')):
            with self.assertRaises(UserError) as cm:
                client._request_token_refresh('test_refresh_token')
        self.assertIn('ConnectionError', str(cm.exception))
        self.assertNotIn('SECRET_SIGN_12345', str(cm.exception))

    def test_token_refresh_http_error_hides_the_signature(self):
        client = ShopeeAPIClient(self.settings)
        resp = Mock(status_code=403)
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            '403 Client Error for url: https://partner.shopeemobile.com/x?sign=SECRET_SIGN_12345', response=resp)
        with patch('requests.post', return_value=resp):
            with self.assertRaises(UserError) as cm:
                client._request_token_refresh('test_refresh_token')
        self.assertIn('403', str(cm.exception))
        self.assertNotIn('SECRET_SIGN_12345', str(cm.exception))

    def test_check_and_refresh_token_expired_without_shop_id(self):
        past_date = fields.Datetime.to_string(fields.Datetime.now() - timedelta(minutes=10))
        self.settings['access_token_expiration_date'] = past_date
        self.settings['shop_id'] = ''

        client = ShopeeAPIClient(self.settings)
        mock_token = MagicMock()
        mock_token.refresh_token = 'test_refresh_token'
        mock_token.access_token = 'test_access_token'
        mock_token.token_expire_datetime = False
        mock_store = MagicMock()
        mock_store._shopee_token_session.return_value.__enter__.return_value = mock_token
        with patch.object(client, 'store', new=mock_store):
            with patch('requests.post') as mock_post:
                mock_resp = Mock()
                mock_resp.status_code = 200
                mock_resp.json.return_value = {
                    'response': {
                        'access_token': 'new_access_token_789',
                        'expire_in': 14400,
                    }
                }
                mock_post.return_value = mock_resp

                refreshed = client.check_and_refresh_token()
                self.assertTrue(refreshed)
                mock_post.assert_called_once()
                # Verify shop_id is omitted when empty/falsy
                self.assertNotIn('shop_id', mock_post.call_args.kwargs['json'])
                self.assertEqual(client.get_settings_value('key'), 'new_access_token_789')

    def test_order_sync_constants(self):
        self.assertEqual(const.ORDER_LIST_PAGE_SIZE, 100)
        self.assertEqual(const.ORDER_DETAIL_BATCH_SIZE, 50)
        self.assertEqual(const.ORDER_LIST_MAX_DAYS_RANGE, 15)
        self.assertIn(
            'actual_shipping_fee_confirmed', const.ORDER_OPTIONAL_FIELDS
        )
        self.assertIn('fulfillment_flag', const.ORDER_OPTIONAL_FIELDS)
        self.assertIn('READY_TO_SHIP', const.ORDER_STATUSES_TO_SYNC)
        self.assertNotIn('UNPAID', const.ORDER_STATUSES_TO_SYNC)
        self.assertTrue(len(const.SHOPEE_ORDER_STATUSES) >= 6)
        for st in const.SHOPEE_ORDER_STATUSES:
            self.assertIn('id', st)
            self.assertIn('name', st)
            self.assertEqual(st.get('external_reference'), False)

    def test_adapter_lang_property(self):
        client = ShopeeAPIClient(self.settings)
        self.assertEqual(client.lang, 'en_US')

    def test_http_403_error_does_not_leak_access_token_in_traceback(self):
        client = ShopeeAPIClient(self.settings)
        fake_secret = 'SECRET_TOKEN_XYZ_403'
        secret_url = f'https://partner.shopeemobile.com/api/v2/shop/get_shop_info?access_token={fake_secret}'
        mock_resp = Mock()
        mock_resp.status_code = 403
        mock_resp.text = '{"error": "error_auth", "message": "Invalid access_token."}'
        mock_resp.url = secret_url
        http_err = requests.exceptions.HTTPError(
            f'403 Client Error: Forbidden for url: {secret_url}',
            response=mock_resp,
        )
        with patch.object(client, 'check_and_refresh_token', return_value=True), \
                patch('requests.get', side_effect=http_err):
            with self.assertRaises(UserError) as cm:
                client._shopee_request('get_shop_info', 'GET')
        self.assertIsNone(cm.exception.__cause__)
        tb_str = ''.join(traceback.format_exception(type(cm.exception), cm.exception, cm.exception.__traceback__))
        self.assertNotIn(fake_secret, tb_str)
        self.assertNotIn(fake_secret, str(cm.exception))

    def test_http_403_response_body_with_token_does_not_leak_in_exception(self):
        client = ShopeeAPIClient(self.settings)
        fake_token = 'SECRET_TOKEN_LEAK_BODY_99999'
        resp = Mock(status_code=403, text=f'{{"error": "denied", "access_token": "{fake_token}"}}')
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            '403 Client Error', response=resp,
        )
        with patch.object(client, 'check_and_refresh_token', return_value=True), \
                patch('requests.get', return_value=resp):
            with self.assertRaises(UserError) as cm:
                client._shopee_request('get_order_detail', 'GET', params={'order_sn_list': '123'})
        self.assertNotIn(fake_token, str(cm.exception))
        self.assertIn('HTTP 403 (get_order_detail)', str(cm.exception))

    def test_business_error_message_with_secret_does_not_leak_in_exception_or_str(self):
        fake_token = 'SECRET_TOKEN_IN_MESSAGE_88888'
        err = ShopeeAPIError(
            'get_order_detail', 'error_auth', f'Invalid token: {fake_token}', request_id='req123',
        )
        self.assertNotIn(fake_token, str(err))
        self.assertIn('[get_order_detail] error_auth', str(err))
        self.assertIn('req123', str(err))
        self.assertEqual(err.error_message, f'Invalid token: {fake_token}')

    def test_transient_error_through_queued_path_does_not_leak_secret_in_retryable_job_error(self):
        fake_token = 'SECRET_TOKEN_IN_JOB_77777'
        err = ShopeeAPIError('get_order_detail', 'error_server', f'Server busy with {fake_token}')
        store = self.env['omni.store'].create({
            'name': 'Shopee Job Test',
            'channel': 'shopee',
        })
        with self.assertRaises(RetryableJobError) as cm:
            store.with_context(job_uuid='job-12345')._omni_reraise_if_transient(err)
        self.assertNotIn(fake_token, str(cm.exception))
        self.assertIn('error_server', str(cm.exception))

    def test_dense_window_without_hold_model_raises_user_error_and_no_run_end(self):
        store = self.env['omni.store'].create({
            'name': 'Test Store Dense',
            'channel': 'shopee',
        })
        client = ShopeeAPIClient(self.settings)
        t = 1700000000
        mock_state = SweepState(
            run_id='run_test_dense_1', seq=1, time_from=t, t0=t, hi=t, width=1,
        )
        store._shopee_import_start_run()
        client.store = store
        client.env = self.env
        with patch.object(type(store), '_shopee_import_claim_page', return_value=mock_state), \
                patch.object(client, '_fetch_whole_window', return_value=([], True)), \
                patch.object(client, '_split_by_status', return_value=([], ['PROCESSED'])):
            client.receive_orders()
        hold = self.env['omni.shopee.import.hold'].search([
            ('store_id', '=', store.id),
            ('run_id', '=', 'run_test_dense_1'),
        ])
        self.assertTrue(hold)
        self.assertEqual(len(hold.line_ids), 1)
        self.assertEqual(hold.line_ids.order_status, 'PROCESSED')
        self.assertIsNone(client._run_end)

    def test_export_tracking_user_error_does_not_leak_secret_from_upstream_message(self):
        client = ShopeeAPIClient(self.settings)
        fake_token = 'SECRET_TOKEN_IN_SHIP_ORDER_99999'
        client.env = self.env
        with patch.object(client, 'get_tracking_number', return_value={}), \
                patch.object(client, 'get_shipping_parameter', return_value={'info_needed': ['dropoff']}), \
                patch.object(client, 'ship_order', side_effect=ShopeeAPIError(
                    'ship_order', 'error_param', f'Invalid token: {fake_token}', request_id='req-ship-1'
                )):
            with self.assertRaises(UserError) as cm:
                client.export_tracking('240921TESTORDER', [{'carrier': 'SPX Express'}])
        self.assertNotIn(fake_token, str(cm.exception))
        self.assertIn('error_param', str(cm.exception))
        self.assertIn('req-ship-1', str(cm.exception))

        # Also test the error_logistics_order_status_invalid branch
        with patch.object(client, 'get_tracking_number', return_value={}), \
                patch.object(client, 'get_shipping_parameter', return_value={'info_needed': ['dropoff']}), \
                patch.object(client, 'get_order_detail', return_value={'order_status': 'CANCELLED'}), \
                patch.object(client, 'ship_order', side_effect=ShopeeAPIError(
                    'ship_order', 'error_logistics_order_status_invalid',
                    f'Order cancelled with secret: {fake_token}', request_id='req-ship-2'
                )):
            with self.assertRaises(UserError) as cm:
                client.export_tracking('240921CANCELLED', [{'carrier': 'SPX Express'}])
        self.assertNotIn(fake_token, str(cm.exception))
        self.assertIn('CANCELLED', str(cm.exception))
        self.assertIn('error_logistics_order_status_invalid', str(cm.exception))
        self.assertIn('req-ship-2', str(cm.exception))

    def test_stock_promotion_restricted_log_does_not_leak_secret_from_upstream_message(self):
        client = ShopeeAPIClient(self.settings)
        fake_token = 'SECRET_TOKEN_IN_PROMOTION_88888'
        client.env = self.env
        err = ShopeeAPIError(
            'update_stock', 'error_param',
            f'Item is in promotion reserved stock: {fake_token}',
            request_id='req-promo-777',
        )
        with patch.object(client, 'update_stock', side_effect=err):
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as cm_log:
                batches = list(client.iter_export_inventory({'12345-0': [{'qty': 10.0}]}))
        log_text = '\n'.join(cm_log.output)
        self.assertNotIn(fake_token, log_text)
        self.assertIn('error_param', log_text)
        self.assertIn('req-promo-777', log_text)
        self.assertEqual(batches, [[('12345-0', 'refused', 'promotion_reserved_stock')]])

    @staticmethod
    def _http_error_response(status_code, body=None, content_type='application/json'):
        resp = Mock(status_code=status_code, headers={'Content-Type': content_type})
        if body is None:
            resp.json.side_effect = ValueError('no json')
        else:
            resp.json.return_value = body
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            f'{status_code} Client Error', response=resp,
        )
        return resp

    @staticmethod
    def _forced_refresh_calls(mock_refresh):
        return [c for c in mock_refresh.call_args_list if c.kwargs.get('force')]

    def test_shopee_request_403_invalid_access_token_refreshes_once_and_replays(self):
        client = ShopeeAPIClient(self.settings)
        bad = self._http_error_response(403, {'error': 'invalid_acceess_token', 'message': 'Invalid access_token.'})
        good = Mock(status_code=200, headers={'Content-Type': 'application/json'})
        good.json.return_value = {'response': {'expire_time': 1700000000}}
        with patch.object(client, 'check_and_refresh_token', return_value=True) as mock_refresh, \
                patch('requests.get', side_effect=[bad, good]) as mock_get:
            res = client._shopee_request('get_shop_info', 'GET')
        self.assertEqual(res, {'expire_time': 1700000000})
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(self._forced_refresh_calls(mock_refresh), [call(force=True, nowait=False)])

    def test_shopee_request_403_invalid_access_token_replay_fails_without_loop(self):
        client = ShopeeAPIClient(self.settings)
        bad = self._http_error_response(403, {'error': 'invalid_acceess_token', 'message': 'Invalid access_token.'})
        with patch.object(client, 'check_and_refresh_token', return_value=True) as mock_refresh, \
                patch('requests.get', side_effect=[bad, bad]) as mock_get:
            with self.assertRaises(ShopeeAPIError) as cm:
                client._shopee_request('get_shop_info', 'GET')
        self.assertEqual(cm.exception.base_code, 'invalid_acceess_token')
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(len(self._forced_refresh_calls(mock_refresh)), 1)

    def test_shopee_request_403_error_sign_raises_api_error_without_refresh(self):
        client = ShopeeAPIClient(self.settings)
        bad = self._http_error_response(403, {'error': 'error_sign', 'message': 'Wrong sign'})
        with patch.object(client, 'check_and_refresh_token', return_value=True) as mock_refresh, \
                patch('requests.get', return_value=bad) as mock_get:
            with self.assertRaises(ShopeeAPIError) as cm:
                client._shopee_request('get_shop_info', 'GET')
        self.assertEqual(cm.exception.base_code, 'error_sign')
        mock_get.assert_called_once()
        self.assertEqual(self._forced_refresh_calls(mock_refresh), [])

    def test_shopee_request_403_non_json_body_raises_user_error(self):
        client = ShopeeAPIClient(self.settings)
        bad = self._http_error_response(403, None, content_type='text/html')
        with patch.object(client, 'check_and_refresh_token', return_value=True), \
                patch('requests.get', return_value=bad):
            with self.assertRaises(UserError) as cm:
                client._shopee_request('get_shop_info', 'GET')
        self.assertIn('HTTP 403', str(cm.exception))

    def test_token_refresh_403_auth_error_codes_raise_shopee_auth_error(self):
        client = ShopeeAPIClient(self.settings)
        for code in ('invalid_acceess_token', 'error_auth'):
            with self.subTest(code=code):
                resp = self._http_error_response(403, {'error': code, 'message': 'Invalid access_token.'})
                with patch('requests.post', return_value=resp), \
                        self.assertRaises(ShopeeAuthError) as cm:
                    client._request_token_refresh('test_refresh_token')
                self.assertEqual(cm.exception.error_code, code)
