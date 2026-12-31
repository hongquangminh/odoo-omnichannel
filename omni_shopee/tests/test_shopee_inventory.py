# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
# pylint: disable=invalid-name,duplicate-code
"""Tests for Shopee inventory operations and warehouse integration."""

from contextlib import contextmanager
from datetime import timedelta
import time
from unittest.mock import Mock, patch
import requests

from odoo import fields
from odoo.fields import Command
from odoo.tests.common import TransactionCase

from odoo.addons.omni_core.tests.common import InventoryDispatchCase
from .. import const
from ..exceptions import ShopeeAPIError
from ..shopee_api import ShopeeAPIClient


def _json_response(payload):
    response = Mock(status_code=200, headers={'Content-Type': 'application/json'})
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


class TestShopeeInventory(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Test Shopee Store',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'shopee_partner_id': '2000001',
            'shopee_partner_key': 'test_partner_key',
        })
        self.adapter = self.integration.adapter

    def _write_tokens(self, expires_in_minutes):
        self.integration._shopee_store_tokens({
            'key': 'STALE_ACCESS',
            'refresh_token': 'STALE_REFRESH',
            'access_token_expiration_date': fields.Datetime.to_string(
                fields.Datetime.now() + timedelta(minutes=expires_in_minutes)
            ),
        })

    def _hold_token_lock(self):
        lock_cr = self.registry.cursor()
        self.addCleanup(lock_cr.close)
        lock_cr.execute(
            'SELECT pg_advisory_xact_lock(%s, %s)',
            (const.TOKEN_LOCK_NAMESPACE, self.integration.id),
        )
        return lock_cr

    def test_01_api_operations_registered(self):
        """Verify warehouse and stock endpoints are properly registered in const.py."""
        self.assertIn('get_warehouse_detail', const.API_OPERATIONS_MAPPING)
        self.assertEqual(
            const.API_OPERATIONS_MAPPING['get_warehouse_detail'],
            {'url_path': '/api/v2/shop/get_warehouse_detail', 'api_type': 'shop'},
        )
        self.assertIn('update_stock', const.API_OPERATIONS_MAPPING)
        self.assertEqual(
            const.API_OPERATIONS_MAPPING['update_stock'],
            {'url_path': '/api/v2/product/update_stock', 'api_type': 'product'},
        )
        self.assertEqual(const.DEFAULT_LOCATION_ID, 'default')
        self.assertEqual(const.STOCK_CHUNK_SIZE, 50)

    def test_02_get_warehouse_detail_api(self):
        """Verify get_warehouse_detail invokes GET /api/v2/shop/get_warehouse_detail."""
        with patch.object(ShopeeAPIClient, '_shopee_request') as mock_request:
            mock_request.return_value = {
                'warehouse_list': [{'location_id': 'WH01', 'warehouse_name': 'Main WH'}]
            }
            res = self.adapter.get_warehouse_detail()
            mock_request.assert_called_once_with('get_warehouse_detail', method='GET')
            self.assertEqual(res['warehouse_list'][0]['location_id'], 'WH01')

    def test_03_update_stock_api(self):
        """Verify update_stock serializes item_id and stock_list to POST /api/v2/product/update_stock."""
        with patch.object(ShopeeAPIClient, '_shopee_request') as mock_request:
            mock_request.return_value = {'success_stock': []}
            stock_list = [{'model_id': 0, 'normal_stock': 15}]
            self.adapter.update_stock(123456, stock_list)
            mock_request.assert_called_once_with(
                'update_stock',
                method='POST',
                body={'item_id': 123456, 'stock_list': stock_list},
                replay_on_auth=True,
                token_nowait=False,
            )

    def test_04_get_locations_multi_warehouse(self):
        """Verify get_locations parses Shopee multi-warehouse list into framework location dicts."""
        with patch.object(ShopeeAPIClient, 'get_warehouse_detail') as mock_wh:
            mock_wh.return_value = {
                'warehouse_list': [
                    {'location_id': 'WH_NORTH_01', 'warehouse_name': 'Kho Ha Noi'},
                    {'location_id': 'WH_SOUTH_01', 'warehouse_name': 'Kho TP HCM'},
                ]
            }
            locations = self.adapter.get_locations()
            self.assertEqual(len(locations), 2)
            self.assertEqual(locations[0], {'id': 'WH_NORTH_01', 'name': 'Kho Ha Noi'})
            self.assertEqual(locations[1], {'id': 'WH_SOUTH_01', 'name': 'Kho TP HCM'})

    def test_05_get_locations_single_warehouse_fallback(self):
        """Verify get_locations falls back to default warehouse if warehouse_list is empty."""
        with patch.object(ShopeeAPIClient, 'get_warehouse_detail') as mock_wh:
            mock_wh.return_value = {'warehouse_list': []}
            locations = self.adapter.get_locations()
            self.assertEqual(locations, [{'id': 'default', 'name': 'Shopee Default Warehouse'}])

    def test_06_get_locations_api_error_fallback(self):
        """Verify get_locations falls back gracefully to default warehouse if API raises an error."""
        with patch.object(ShopeeAPIClient, 'get_warehouse_detail') as mock_wh:
            mock_wh.side_effect = ShopeeAPIError('get_warehouse_detail', 'error_not_found', 'Feature not supported')
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING'):
                locations = self.adapter.get_locations()
            self.assertEqual(locations, [{'id': 'default', 'name': 'Shopee Default Warehouse'}])

    def test_07_export_inventory_simple_product(self):
        """Verify a simple product is delivered and default location_id is omitted."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': [{'model_id': 0, 'normal_stock': 20}]}
            inventory = {
                '123456': [
                    {'qty': 20.0, 'external_reference': 'SKU-SIMPLE', 'external_location_id': 'default'},
                ]
            }
            batches = list(self.adapter.iter_export_inventory(inventory))
            self.assertEqual(batches, [[('123456', 'delivered', '')]])
            mock_update.assert_called_once_with(
                123456,
                [{'model_id': 0, 'normal_stock': 20}],
                replay_on_auth=False,
                token_nowait=True,
            )

    def test_08_export_inventory_variants_grouped(self):
        """Verify variants of the same item are grouped into one request."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': [{'model_id': 1}, {'model_id': 2}]}
            inventory = {
                '1000-1': [{'qty': 10.0, 'external_reference': 'VAR-1', 'external_location_id': 'default'}],
                '1000-2': [{'qty': 15.0, 'external_reference': 'VAR-2', 'external_location_id': 'default'}],
            }
            batches = list(self.adapter.iter_export_inventory(inventory))
            self.assertEqual(batches, [[
                ('1000-1', 'delivered', ''),
                ('1000-2', 'delivered', ''),
            ]])
            mock_update.assert_called_once_with(
                1000,
                [
                    {'model_id': 1, 'normal_stock': 10},
                    {'model_id': 2, 'normal_stock': 15},
                ],
                replay_on_auth=False,
                token_nowait=True,
            )

    def test_09_export_inventory_negative_and_float_stock(self):
        """Verify negative stock is clamped to 0 and float quantities are truncated to int."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': []}
            inventory = {
                '2000': [{'qty': -5.5, 'external_reference': 'NEG', 'external_location_id': 'default'}],
                '3000': [{'qty': 8.9, 'external_reference': 'FLT', 'external_location_id': 'default'}],
            }
            list(self.adapter.iter_export_inventory(inventory))
            mock_update.assert_any_call(
                2000, [{'model_id': 0, 'normal_stock': 0}],
                replay_on_auth=False, token_nowait=True,
            )
            mock_update.assert_any_call(
                3000, [{'model_id': 0, 'normal_stock': 8}],
                replay_on_auth=False, token_nowait=True,
            )

    def test_10_export_inventory_multi_warehouse_location_id(self):
        """Verify non-default external_location_id is included in the stock_list payload."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': []}
            inventory = {
                '4000': [{'qty': 30.0, 'external_reference': 'SBS', 'external_location_id': 'WH_SBS_VN'}],
            }
            list(self.adapter.iter_export_inventory(inventory))
            mock_update.assert_called_once_with(
                4000,
                [{'model_id': 0, 'normal_stock': 30, 'location_id': 'WH_SBS_VN'}],
                replay_on_auth=False,
                token_nowait=True,
            )

    def test_11_export_inventory_chunking_over_50_models(self):
        """Verify items with >50 models are chunked into batches of 50."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': []}
            inventory = {}
            for i in range(1, 75):
                inventory[f'5000-{i}'] = [{
                    'qty': 1.0,
                    'external_reference': f'M-{i}',
                    'external_location_id': 'default',
                }]
            batches = list(self.adapter.iter_export_inventory(inventory))
            self.assertEqual([len(batch) for batch in batches], [50, 24])
            self.assertEqual(mock_update.call_count, 2)
            first_call_stock_list = mock_update.call_args_list[0][0][1]
            second_call_stock_list = mock_update.call_args_list[1][0][1]
            self.assertEqual(len(first_call_stock_list), 50)
            self.assertEqual(len(second_call_stock_list), 24)

    def test_12_export_inventory_api_exception_return_contract(self):
        """Verify a business API error makes the code failed with a safe reason."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.side_effect = ShopeeAPIError('update_stock', 'error_item_not_found', 'Item not found')
            inventory = {
                '6000-1': [{'qty': 5.0, 'external_reference': 'VAR-E1', 'external_location_id': 'default'}],
            }
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='ERROR'):
                batches = list(self.adapter.iter_export_inventory(inventory))
            ext_code, status, reason = batches[0][0]
            self.assertEqual(ext_code, '6000-1')
            self.assertEqual(status, 'failed')
            self.assertIn('error_item_not_found', reason)

    def test_13_export_inventory_failure_stock_handling(self):
        """Verify failure_stock entries map to failed by model and success_stock to delivered."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {
                'success_stock': [{'model_id': 10, 'normal_stock': 5}],
                'failure_stock': [{'model_id': 20, 'failed_reason': 'Stock update failed'}],
            }
            inventory = {
                '7000-10': [{'qty': 5.0, 'external_reference': 'VAR-OK', 'external_location_id': 'default'}],
                '7000-20': [{'qty': 10.0, 'external_reference': 'VAR-FAIL', 'external_location_id': 'default'}],
            }
            batches = list(self.adapter.iter_export_inventory(inventory))
            self.assertEqual(batches, [[
                ('7000-10', 'delivered', ''),
                ('7000-20', 'failed', 'stock_update_failed'),
            ]])

    def test_export_inventory_malformed_failure_entries(self):
        """Unattributable failure data keeps every requested model pending (#158)."""
        inventory = {
            '7-0': [{'qty': 5}],
            '7-20': [{'qty': 10}],
        }
        for field in ('failure_list', 'failure_stock'):
            for malformed in (1, {'model_id': 20}, [
                None, 'invalid', {'model_id': [20]}, {'model_id': {'id': 20}}, {},
                {'model_id': False}, {'model_id': 0.0}, {'model_id': 'invalid'},
            ]):
                with self.subTest(field=field, payload=malformed), patch.object(
                    ShopeeAPIClient, 'update_stock', return_value={
                        'success_list': [{'model_id': 0}],
                        field: malformed,
                    },
                ):
                    self.assertEqual(list(self.adapter.iter_export_inventory(inventory)), [[
                        ('7-0', 'failed', 'stock_update_failed'),
                        ('7-20', 'failed', 'stock_update_failed'),
                    ]])

    def test_export_inventory_failure_overrides_success(self):
        """Recognize string model IDs and keep explicit failures with incomplete reasons."""
        inventory = {'7-20': [{'qty': 10}], '7-30': [{'qty': 15}]}
        for field in ('failure_list', 'failure_stock'):
            with self.subTest(field=field), patch.object(
                ShopeeAPIClient, 'update_stock', return_value={
                    'success_list': [{'model_id': 20}, {'model_id': 30}],
                    field: [{'model_id': '20'}, {'model_id': 30, 'failed_reason': ['invalid']}],
                },
            ):
                self.assertEqual(list(self.adapter.iter_export_inventory(inventory)), [[
                    ('7-20', 'failed', 'stock_update_failed'),
                    ('7-30', 'failed', 'stock_update_failed'),
                ]])

    def test_14_export_inventory_malformed_external_code(self):
        """Verify a malformed external code is refused without crashing."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            inventory = {
                'INVALID_CODE': [{'qty': 10.0, 'external_reference': 'BAD', 'external_location_id': 'default'}],
            }
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='ERROR'):
                batches = list(self.adapter.iter_export_inventory(inventory))
            self.assertEqual(batches, [[('INVALID_CODE', 'refused', 'invalid_external_code')]])
            mock_update.assert_not_called()

    def test_15_export_inventory_deduplicates_multi_location_results(self):
        """Verify each external_code produces exactly one result even with multiple locations."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': [{'model_id': 0, 'normal_stock': 10}]}
            inventory = {
                '8000': [
                    {'qty': 10.0, 'external_reference': 'LOC1', 'external_location_id': 'WH_A'},
                    {'qty': 20.0, 'external_reference': 'LOC2', 'external_location_id': 'WH_B'},
                ],
            }
            batches = list(self.adapter.iter_export_inventory(inventory))
            self.assertEqual(batches, [[('8000', 'delivered', '')]])

    def test_promotion_refused(self):
        """A promotion rejection is refused, whether returned as failure_stock or raised."""
        inventory = {'6000': [{'qty': 2.0, 'external_reference': 'PROMO', 'external_location_id': 'default'}]}
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.side_effect = ShopeeAPIError(
                'update_stock',
                'error_param',
                'normal_stock cannot be less than promotion reserved_stock',
            )
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING'):
                batches = list(self.adapter.iter_export_inventory(inventory))
            self.assertEqual(batches, [[('6000', 'refused', 'promotion_reserved_stock')]])

        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {
                'failure_stock': [{'model_id': 0, 'failed_reason': 'Promotion reserved stock'}],
            }
            batches = list(self.adapter.iter_export_inventory(inventory))
            self.assertEqual(batches, [[('6000', 'refused', 'promotion_reserved_stock')]])

    def test_17_export_inventory_transient_error_retry(self):
        """Verify a transient server error fails the pending codes instead of raising."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.side_effect = ShopeeAPIError('update_stock', 'error_server', 'Shopee Gateway Timeout')
            inventory = {
                '7000': [{'qty': 10.0, 'external_reference': 'TIMEOUT', 'external_location_id': 'default'}],
            }
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING'):
                batches = list(self.adapter.iter_export_inventory(inventory))
            self.assertEqual(batches, [[('7000', 'failed', 'ShopeeAPIError')]])

    def test_iter_yields_after_each_request(self):
        """Two items mean two requests and therefore two yields."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': [{'model_id': 0}]}
            inventory = {
                '1000': [{'qty': 1.0, 'external_location_id': 'default'}],
                '2000': [{'qty': 2.0, 'external_location_id': 'default'}],
            }
            batches = list(self.adapter.iter_export_inventory(inventory))
            self.assertEqual(len(batches), 2)
            self.assertEqual(batches[0], [('1000', 'delivered', '')])
            self.assertEqual(batches[1], [('2000', 'delivered', '')])

    def test_split_code_failed_fragment_not_delivered(self):
        """A code split across requests stays pending, then fails when its last part fails."""
        inventory = {}
        for variant in range(1, 18):
            inventory[f'1000-{variant}'] = [
                {'qty': float(variant), 'external_location_id': f'WH{location}'}
                for location in range(3)
            ]
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.side_effect = [
                {'success_stock': [{'model_id': model_id} for model_id in range(1, 18)]},
                {'failure_stock': [{'model_id': 17, 'failed_reason': 'Stock update failed'}]},
            ]
            batches = list(self.adapter.iter_export_inventory(inventory))
        self.assertEqual(mock_update.call_count, 2)
        self.assertEqual(len(batches[0]), 16)
        self.assertTrue(all(status == 'delivered' for _, status, _ in batches[0]))
        self.assertEqual(batches[1], [('1000-17', 'failed', 'stock_update_failed')])

        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.side_effect = [
                {
                    'success_stock': [{'model_id': model_id} for model_id in range(1, 17)],
                    'failure_stock': [{'model_id': 17, 'failed_reason': 'Stock update failed'}],
                },
                {'success_stock': [{'model_id': 17}]},
            ]
            batches = list(self.adapter.iter_export_inventory(inventory))
        self.assertEqual(mock_update.call_count, 2)
        self.assertEqual(len(batches[0]), 16)
        self.assertTrue(all(status == 'delivered' for _, status, _ in batches[0]))
        self.assertEqual(batches[1], [('1000-17', 'failed', 'stock_update_failed')])

    def test_invalid_code_refused(self):
        """A malformed code is refused in the first yield while the valid code is still pushed."""
        inventory = {
            'BAD-CODE': [{'qty': 1.0, 'external_location_id': 'default'}],
            '12345': [{'qty': 3.0, 'external_location_id': 'default'}],
        }
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.return_value = {'success_stock': [{'model_id': 0}]}
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='ERROR'):
                batches = list(self.adapter.iter_export_inventory(inventory))
            self.assertEqual(batches[0], [('BAD-CODE', 'refused', 'invalid_external_code')])
            self.assertEqual(batches[1], [('12345', 'delivered', '')])
            mock_update.assert_called_once_with(
                12345, [{'model_id': 0, 'normal_stock': 3}],
                replay_on_auth=False, token_nowait=True,
            )

    def test_transient_marks_unresolved_failed(self):
        """A transient error after a successful request fails only the codes still pending."""
        inventory = {
            '1000': [{'qty': 1.0, 'external_location_id': 'default'}],
            '2000': [{'qty': 2.0, 'external_location_id': 'default'}],
        }
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            mock_update.side_effect = [
                {'success_stock': [{'model_id': 0}]},
                requests.exceptions.Timeout('request timed out'),
            ]
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING'):
                batches = list(self.adapter.iter_export_inventory(inventory))
        self.assertEqual(batches[0], [('1000', 'delivered', '')])
        self.assertEqual(batches[1], [('2000', 'failed', 'Timeout')])

    def test_token_lock_busy_no_wait(self):
        """An expired token behind another transaction's lock fails fast instead of waiting."""
        self._write_tokens(expires_in_minutes=-10)
        adapter = self.integration.adapter
        self._hold_token_lock()
        with patch('odoo.addons.omni_shopee.shopee_api.requests.post') as post_mock, \
                patch('odoo.addons.omni_shopee.shopee_api.requests.get') as get_mock, \
                self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as logs:
            started = time.monotonic()
            batches = list(adapter.iter_export_inventory({'12345': [{'qty': 1.0}]}))
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        self.assertEqual(batches, [[('12345', 'failed', 'ShopeeTokenBusy')]])
        self.assertEqual(len(logs.output), 1)
        self.assertIn('inventory export stopped on item 12345: ShopeeTokenBusy', logs.output[0])
        post_mock.assert_not_called()
        get_mock.assert_not_called()

    def test_auth_rejection_no_inline_replay(self):
        """An auth rejection refreshes the token outside the request and never resends it."""
        self._write_tokens(expires_in_minutes=180)
        adapter = self.integration.adapter

        def fake_post(url, **kwargs):
            if 'update_stock' in url:
                return _json_response({
                    'error': 'error_auth',
                    'message': 'Invalid access_token.',
                    'request_id': 'req-auth-1',
                })
            return _json_response({'response': {
                'access_token': 'new_access_token',
                'refresh_token': 'new_refresh_token',
                'expire_in': 14400,
            }})

        session_nowait = []

        @contextmanager
        def token_session(store, nowait=False):
            session_nowait.append(nowait)
            yield store.env['omni.shopee.token'].sudo().search(
                [('store_id', '=', store.id)], limit=1,
            )

        with patch.object(type(self.integration), '_shopee_token_session', token_session), \
                patch('odoo.addons.omni_shopee.shopee_api.requests.post', side_effect=fake_post) as post_mock, \
                self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as logs:
            batches = list(adapter.iter_export_inventory({'12345': [{'qty': 2.0}]}))

        update_calls = [call for call in post_mock.call_args_list if 'update_stock' in call.args[0]]
        refresh_calls = [call for call in post_mock.call_args_list if 'access_token' in call.args[0]]
        self.assertEqual(len(update_calls), 1)
        self.assertEqual(len(refresh_calls), 1)
        self.assertEqual(session_nowait, [True])
        self.assertEqual(len(logs.output), 2)
        self.assertTrue(any('rejected the access token' in line for line in logs.output))
        self.assertTrue(any(
            line.startswith('ERROR:') and 'failed to update stock for item 12345' in line
            for line in logs.output
        ))
        self.assertEqual(batches, [[('12345', 'failed', '[update_stock] error_auth (request_id: req-auth-1)')]])
        self.integration.invalidate_recordset()
        self.assertEqual(self.integration._shopee_ensure_token().access_token, 'new_access_token')

    def test_auth_replay_forwards_nowait(self):
        """An auth replay forwards token_nowait to the refresh before replaying once."""
        adapter = self.integration.adapter
        auth_error = ShopeeAPIError('update_stock', 'error_auth', 'Invalid access_token.')
        with patch.object(adapter, '_shopee_request_once', side_effect=[auth_error, {'ok': True}]) as once, \
                patch.object(adapter, 'check_and_refresh_token') as refresh, \
                self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as logs:
            result = adapter._shopee_request(
                'update_stock', method='POST', body={'item_id': 1, 'stock_list': []},
                replay_on_auth=True, token_nowait=True,
            )
        self.assertEqual(result, {'ok': True})
        refresh.assert_called_once_with(force=True, nowait=True)
        self.assertEqual(once.call_count, 2)
        self.assertTrue(any('rejected the access token, refreshing once' in line for line in logs.output))

    def test_failed_reason_has_no_secret(self):
        """Failure reasons and logs never carry the access token."""
        secret = 'access_token=SECRET_VALUE_123'
        inventory = {'12345': [{'qty': 1.0}]}
        with patch.object(ShopeeAPIClient, 'update_stock', side_effect=ShopeeAPIError(
                'update_stock', 'error_param', f'invalid {secret}')):
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='ERROR') as logs:
                batches = list(self.adapter.iter_export_inventory(inventory))
        self.assertNotIn('access_token', '\n'.join(logs.output))
        self.assertNotIn('access_token', ' '.join(reason for _, _, reason in batches[0]))

        with patch.object(ShopeeAPIClient, 'update_stock', side_effect=RuntimeError(f'boom {secret}')):
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as logs:
                batches = list(self.adapter.iter_export_inventory(inventory))
        self.assertNotIn('access_token', '\n'.join(logs.output))
        self.assertNotIn('access_token', ' '.join(reason for _, _, reason in batches[0]))

    def test_flags_forwarded_through_real_chain(self):
        """The real request chain forwards both flags and takes the token lock without waiting."""
        self._write_tokens(expires_in_minutes=180)
        adapter = self.integration.adapter
        generator = adapter.iter_export_inventory({'12345': [{'qty': 1.0}]})
        adapter._load_tokens({
            'key': 'STALE_ACCESS',
            'refresh_token': 'STALE_REFRESH',
            'access_token_expiration_date': fields.Datetime.to_string(
                fields.Datetime.now() - timedelta(minutes=10)
            ),
        })
        self._hold_token_lock()
        with patch.object(adapter, 'update_stock', wraps=adapter.update_stock) as update_spy, \
                patch.object(adapter, '_shopee_request', wraps=adapter._shopee_request) as request_spy, \
                patch.object(adapter, '_shopee_request_once', wraps=adapter._shopee_request_once) as once_spy, \
                patch.object(adapter, 'check_and_refresh_token',
                             wraps=adapter.check_and_refresh_token) as check_spy, \
                patch('odoo.addons.omni_shopee.shopee_api.requests.post') as post_mock, \
                self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING') as logs:
            started = time.monotonic()
            batches = list(generator)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        self.assertEqual(batches, [[('12345', 'failed', 'ShopeeTokenBusy')]])
        self.assertEqual(len(logs.output), 1)
        self.assertIn('inventory export stopped on item 12345: ShopeeTokenBusy', logs.output[0])
        self.assertEqual(update_spy.call_args.kwargs, {'replay_on_auth': False, 'token_nowait': True})
        self.assertFalse(request_spy.call_args.kwargs['replay_on_auth'])
        self.assertTrue(request_spy.call_args.kwargs['token_nowait'])
        self.assertEqual(once_spy.call_count, 1)
        self.assertEqual(once_spy.call_args.kwargs, {'token_nowait': True})
        self.assertEqual(check_spy.call_args.kwargs, {'nowait': True})
        post_mock.assert_not_called()

    def test_all_invalid_no_http(self):
        """A payload of only malformed codes is refused without any HTTP call."""
        with patch.object(ShopeeAPIClient, 'update_stock') as mock_update:
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='ERROR'):
                batches = list(self.adapter.iter_export_inventory({
                    'bad': [{'qty': 1.0}],
                    'x-y': [{'qty': 2.0}],
                }))
        self.assertEqual(batches, [[
            ('bad', 'refused', 'invalid_external_code'),
            ('x-y', 'refused', 'invalid_external_code'),
        ]])
        mock_update.assert_not_called()


class TestShopeeInventoryDispatch(InventoryDispatchCase):
    """The real Shopee generator behind the dispatcher, with only the network mocked."""

    adapter_class = None

    def setUp(self):
        super().setUp()
        self.shopee_store = self.env['omni.store'].create({
            'name': 'Shopee Dispatch Store',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '7654321',
            'shopee_partner_id': '2000003',
            'shopee_partner_key': 'test_partner_key',
        })
        self.make_eligible(self.shopee_store)
        self.env['omni.store'].invalidate_model()

    def test_shared_product_stock_reaches_both_listings(self):
        """TC-106-03: both listings receive the same free quantity."""
        product = self.create_product("Shared stock fixture")
        for code in ("601-0", "602-0"):
            self.create_mapping(product, self.shopee_store, code)
        self.set_qty(product, 15, location=self.store_location(self.shopee_store))
        self.log_change(product, self.clock_start)

        with patch.object(ShopeeAPIClient, "update_stock", return_value={"success_stock": [{"model_id": 0}]}) as update:
            self.run_dispatch()

        self.assertEqual(
            [(call.args[0], call.args[1]) for call in update.call_args_list],
            [(601, [{"model_id": 0, "normal_stock": 15}]), (602, [{"model_id": 0, "normal_stock": 15}])],
        )
        self.assertFalse(self.queue_row(self.shopee_store, product))

    def test_shared_stock_row_survives_rate_limit_on_second_listing(self):
        """TC-106-04: a later 429 keeps the row queued and retries only the unsent listing."""
        product = self.create_product("Partial stock push fixture")
        for code in ("601-0", "602-0"):
            self.create_mapping(product, self.shopee_store, code)
        self.set_qty(product, 15, location=self.store_location(self.shopee_store))
        self.log_change(product, self.clock_start)
        response = Mock(status_code=429)
        error = requests.HTTPError(response=response)
        responses = [{"success_stock": [{"model_id": 0}]}, error]
        with patch.object(ShopeeAPIClient, "update_stock", side_effect=responses) as update:
            with self.assertLogs('odoo.addons.omni_shopee.shopee_api', 'WARNING'):
                self.run_dispatch()

        self.assertEqual([call.args[0] for call in update.call_args_list], [601, 602])
        row = self.queue_row(self.shopee_store, product)
        self.assertTrue(row)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.next_attempt_at, self.clock_start + timedelta(minutes=1))
        self.clock.advance(61)
        with patch.object(ShopeeAPIClient, "update_stock", return_value={"success_stock": [{"model_id": 0}]}) as retry:
            self.run_dispatch()
        self.assertEqual([call.args[0] for call in retry.call_args_list], [602])
        self.assertFalse(self.queue_row(self.shopee_store, product))

    def test_split_code_retained_until_all_fragments_delivered(self):
        """A code split over requests stays queued until every fragment is answered."""
        variants = 17
        products = {}
        for variant in range(1, variants + 1):
            product = self.create_product(f'Split Variant {variant}')
            self.create_mapping(product, self.shopee_store, f'9000-{variant}')
            products[variant] = product
        # One code carries one stock entry per external location, so three mapped locations make
        # 17 x 3 = 51 parts: a 50-part request and a 1-part request for the split code.
        extra_locations = []
        for index in range(1, 3):
            extra = self.env['stock.location'].create({
                'name': f'Split Stock {index}',
                'usage': 'internal',
                'company_id': self.company.id,
            })
            self.env['omni.store.location'].create({
                'store_id': self.shopee_store.id,
                'external_location_id': f'WH{index}',
                'name': f'WH{index}',
                'location_ids': [Command.set(extra.ids)],
            })
            extra_locations.append(extra)
        self.env['omni.inventory.change'].search([]).unlink()
        for variant, product in products.items():
            for location in [self.store_location(self.shopee_store), *extra_locations]:
                self.set_qty(product, variant, location=location)
            self.log_change(product, self.clock_start)

        sent = []

        def fake_update_stock(adapter, item_id, stock_list, **kwargs):
            del adapter, kwargs
            sent.append((item_id, len(stock_list)))
            if len(sent) == 2:
                return {'failure_stock': [{'model_id': variants, 'failed_reason': 'Stock update failed'}]}
            return {'success_stock': stock_list}

        with patch.object(ShopeeAPIClient, 'update_stock', autospec=True,
                          side_effect=fake_update_stock):
            self.run_dispatch()

        self.assertEqual(sent, [(9000, 50), (9000, 1)])
        self.assertTrue(
            self.queue_row(self.shopee_store, products[variants]),
            'the code whose last fragment failed stays queued',
        )
        for variant in range(1, variants):
            self.assertFalse(
                self.queue_row(self.shopee_store, products[variant]),
                f'variant {variant} finished every fragment and must be dropped',
            )
        self.assertFalse(
            self.env['queue.job'].search([('method_name', '=like', '%inventory%')]).filtered(
                lambda job: self.shopee_store.id in job.records.get('ids', [])
            ),
            'the dispatcher creates no retry job for this store',
        )

        sent.clear()
        self.clock.advance(61)
        with patch.object(
            ShopeeAPIClient, 'update_stock',
            side_effect=lambda item_id, stock_list, **kwargs: {'success_stock': stock_list},
        ):
            self.run_dispatch()

        self.assertFalse(
            self.queue_row(self.shopee_store, products[variants]),
            'after the backoff every fragment succeeds and the row is dropped',
        )

    def test_dispatch_retains_stock_with_unattributed_or_string_failure_id(self):
        """A failure with an uncertain model ID keeps the requested stock eligible for retry."""
        cases = (
            ('601-17', {'model_id': 17}),
            ('602-17', {'model_id': '17'}),
            ('603-0', {'model_id': '0'}),
            ('604-0', {'model_id': 0}),
            ('605-17', {}),
            ('606-17', {'model_id': 'invalid'}),
            ('607-17', {'model_id': 18}),
            ('608-17', {'model_id': 17.5}),
        )
        responses = {}
        products = {}
        for code, failure in cases:
            product = self.create_product(f'Failure ID fixture {code}')
            self.create_mapping(product, self.shopee_store, code)
            self.log_change(product, self.clock_start)
            item_id = int(code.split('-', maxsplit=1)[0])
            responses[item_id] = {
                'failure_stock': [dict(failure, failed_reason='Stock update failed')],
            }
            products[code] = product

        def update_stock(item_id, _stock_list, **_kwargs):
            return responses[item_id]

        with patch.object(ShopeeAPIClient, 'update_stock', side_effect=update_stock):
            self.run_dispatch()

        for code, product in products.items():
            with self.subTest(code=code):
                row = self.queue_row(self.shopee_store, product)
                self.assertTrue(row)
                self.assertEqual(row.attempts, 1)
                self.assertEqual(row.last_error, 'stock_update_failed')

    def test_dispatch_prioritizes_retryable_failure_over_promotion(self):
        """A promotion in either position cannot hide a retryable failure in the same response."""
        products = {}
        for model_id in (17, 18, 19):
            product = self.create_product(f'Failure priority fixture {model_id}')
            self.create_mapping(product, self.shopee_store, f'601-{model_id}')
            self.log_change(product, self.clock_start)
            products[model_id] = product

        failures = [
            {'model_id': model_id, 'failed_reason': reason}
            for model_id, reason in (
                (17, 'Stock update failed'),
                (17, 'Promotion reserved stock'),
                ('18', 'Promotion reserved stock'),
                (18, 'Stock update failed'),
                (19, 'Promotion reserved stock'),
            )
        ]
        with patch.object(ShopeeAPIClient, 'update_stock', return_value={'failure_stock': failures}) as update:
            self.run_dispatch()

        update.assert_called_once()
        for model_id in (17, 18):
            with self.subTest(model_id=model_id):
                row = self.queue_row(self.shopee_store, products[model_id])
                self.assertTrue(row)
                self.assertEqual(row.last_error, 'stock_update_failed')
        self.assertFalse(self.queue_row(self.shopee_store, products[19]))

    def test_dispatch_retries_unconfirmed_stock_models(self):
        """An empty or partial acknowledgement keeps the affected stock rows pending."""
        first = self.create_product('First acknowledgement fixture')
        second = self.create_product('Second acknowledgement fixture')
        for product, code in ((first, '601-17'), (second, '601-18')):
            self.create_mapping(product, self.shopee_store, code)
            self.log_change(product, self.clock_start)

        with patch.object(ShopeeAPIClient, 'update_stock', return_value={}):
            self.run_dispatch()
        for product in (first, second):
            row = self.queue_row(self.shopee_store, product)
            self.assertTrue(row)
            self.assertEqual(row.attempts, 1)
            self.assertEqual(row.last_error, 'stock_update_unconfirmed')
            self.assertEqual(row.next_attempt_at, self.clock_start + timedelta(minutes=1))

        self.clock.advance(61)
        with patch.object(ShopeeAPIClient, 'update_stock', return_value={
            'success_stock': [{'model_id': 17, 'normal_stock': 0}],
            'failure_stock': [],
        }):
            self.run_dispatch()
        self.assertFalse(self.queue_row(self.shopee_store, first))
        row = self.queue_row(self.shopee_store, second)
        self.assertEqual(row.attempts, 2)
        self.assertEqual(row.last_error, 'stock_update_unconfirmed')
        self.assertEqual(row.next_attempt_at, self.clock.now + timedelta(minutes=2))

        self.clock.advance(121)
        with patch.object(ShopeeAPIClient, 'update_stock', return_value={
            'success_list': [{'model_id': 18, 'stock': 0}],
            'failure_list': [],
        }):
            self.run_dispatch()
        self.assertFalse(self.queue_row(self.shopee_store, second))

    def test_failure_stock_reason_not_leaked_to_queue_or_activity(self):
        """failure_stock text must become a controlled code on the queue and in late activities."""
        token = 'SYNTHETIC_SECRET_MARKER_775544'
        product = self.create_product('Fail Stock Product')
        self.create_mapping(product, self.shopee_store, '8000-99')
        old = self.clock_start - timedelta(minutes=8)
        self.log_change(product, old)
        self.env['omni.store']._omni_inventory_ingest()
        row = self.queue_row(self.shopee_store, product)
        row.write({'first_seen': old, 'pending_since': old})
        with patch.object(ShopeeAPIClient, 'update_stock', return_value={
            'success_stock': [],
            'failure_list': [{'model_id': 99, 'failed_reason': f'Access refused with {token}'}],
        }):
            self.run_dispatch()
        row = self.queue_row(self.shopee_store, product)
        self.assertEqual(row.last_error, 'stock_update_failed')
        self.assertNotIn(token, row.last_error)
        activity = self.shopee_store.activity_ids.filtered(
            lambda act: act.omni_alert_key == f"omni_inventory_late:{self.shopee_store.id}",
        )
        self.assertTrue(activity)
        self.assertNotIn(token, activity.note or '')
