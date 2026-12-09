# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from unittest.mock import Mock, patch

from odoo.tests.common import BaseCase

from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeResponseFormatError
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeeWalletApi(BaseCase):

    def setUp(self):
        super().setUp()
        # Same settings shape as tests/test_shopee_escrow_api.py; _shopee_request is mocked.
        self.client = ShopeeAPIClient({
            'partner_id': '123456', 'partner_key': 'k',
            'api_endpoint': 'production_singapore',
            'key': 'FAKE-ACCESS-TOKEN',
            'refresh_token': 'r', 'access_token_expiration_date': '',
            'shop_id': '998877', 'shop_name': 'S', 'adapter_version': '1',
            'access_granted': 'True', 'process_order_delay': '0',
            'export_template_delay': '0', 'receive_webhook_gap': '60',
        })

    def _response(self, payload=None, json_error=None):
        response = Mock(status_code=200, headers={'Content-Type': 'application/json'})
        response.raise_for_status.return_value = None
        if json_error:
            response.json.side_effect = json_error
        else:
            response.json.return_value = payload
        return response

    @patch.object(ShopeeAPIClient, '_shopee_request')
    def test_page_keeps_ids_exact(self, mock_request):
        mock_request.return_value = {
            'transaction_list': [{'transaction_id': 990101000000000007,
                                  'withdrawal_id': 990101000000000009,
                                  'root_withdrawal_id': 0, 'amount': -73194628}],
            'more': True,
        }
        items, more = self.client.get_wallet_transaction_list(100, 200, page_no=2)
        self.assertTrue(more)
        self.assertEqual(items[0]['transaction_id'], 990101000000000007)
        self.assertIsInstance(items[0]['transaction_id'], int)
        self.assertEqual(items[0]['withdrawal_id'], 990101000000000009)
        self.assertIsInstance(items[0]['withdrawal_id'], int)
        self.assertEqual(items[0]['root_withdrawal_id'], 0)
        self.assertIsInstance(items[0]['root_withdrawal_id'], int)
        self.assertEqual(items[0]['amount'], -73194628)
        mock_request.assert_called_once_with('get_wallet_transaction_list', method='GET', params={
            'create_time_from': 100, 'create_time_to': 200,
            'page_no': 2, 'page_size': const.WALLET_LIST_PAGE_SIZE,
        }, strict_envelope=True)

    @patch.object(ShopeeAPIClient, '_shopee_request')
    def test_first_page_is_one(self, mock_request):
        mock_request.return_value = {'transaction_list': [], 'more': False}
        self.assertEqual(self.client.get_wallet_transaction_list(1, 2), ([], False))
        self.assertEqual(mock_request.call_args.kwargs['params']['page_no'], 1)

    @patch.object(ShopeeAPIClient, '_shopee_request', return_value={})
    def test_empty_object_is_a_format_error(self, _mock_request):
        with self.assertRaises(ShopeeResponseFormatError) as caught:
            self.client.get_wallet_transaction_list(1, 2)
        self.assertEqual(caught.exception.field, 'more')

    @patch.object(ShopeeAPIClient, '_shopee_request', return_value={'transaction_list': []})
    def test_missing_more_is_a_format_error(self, _mock_request):
        with self.assertRaises(ShopeeResponseFormatError) as caught:
            self.client.get_wallet_transaction_list(1, 2)
        self.assertEqual(caught.exception.field, 'more')

    def test_non_boolean_more_is_a_format_error(self):
        for value in ('false', 0, None):
            with self.subTest(value=value):
                with patch.object(self.client, '_shopee_request', return_value={
                        'transaction_list': [], 'more': value,
                }), self.assertRaises(ShopeeResponseFormatError) as caught:
                    self.client.get_wallet_transaction_list(1, 2)
                self.assertEqual(caught.exception.field, 'more')

    def test_missing_or_non_list_transaction_list_is_a_format_error(self):
        for page in ({'more': False}, {'more': False, 'transaction_list': None},
                     {'more': False, 'transaction_list': {}}):
            with self.subTest(page=page):
                with patch.object(self.client, '_shopee_request', return_value=page), \
                        self.assertRaises(ShopeeResponseFormatError) as caught:
                    self.client.get_wallet_transaction_list(1, 2)
                self.assertEqual(caught.exception.field, 'transaction_list')

    def test_non_object_item_or_response_is_a_format_error(self):
        cases = (
            (None, 'response'),
            ({'more': False, 'transaction_list': ['not-an-object']}, 'transaction_list'),
        )
        for page, field in cases:
            with self.subTest(field=field):
                with patch.object(self.client, '_shopee_request', return_value=page), \
                        self.assertRaises(ShopeeResponseFormatError) as caught:
                    self.client.get_wallet_transaction_list(1, 2)
                self.assertEqual(caught.exception.field, field)

    def test_format_error_names_the_field_not_the_value(self):
        marker = 'SENSITIVE-WALLET-MARKER'
        with patch.object(self.client, '_shopee_request', return_value={
                'more': marker, 'transaction_list': [],
        }), self.assertRaises(ShopeeResponseFormatError) as caught:
            self.client.get_wallet_transaction_list(1, 2)
        self.assertEqual(caught.exception.operation, 'get_wallet_transaction_list')
        self.assertEqual(caught.exception.field, 'more')
        self.assertNotIn(marker, str(caught.exception))
        self.assertNotIn(marker, caught.exception.field)

    def test_success_with_an_empty_error_field_is_accepted(self):
        for error in ('', None):
            payload = {
                'error': error,
                'message': '',
                'response': {'transaction_list': [], 'more': False},
            }
            with self.subTest(error=error), patch.object(
                    self.client, 'check_and_refresh_token', return_value=False,
            ), patch('odoo.addons.omni_shopee.shopee_api.requests.get',
                     return_value=self._response(payload)):
                self.assertEqual(self.client.get_wallet_transaction_list(1, 2), ([], False))

    def test_strict_envelope_is_kept_on_the_replay_after_a_token_refresh(self):
        auth_error = self._response({'error': 'error_auth', 'message': 'expired'})
        invalid_envelope = self._response([])
        with patch.object(self.client, 'check_and_refresh_token', return_value=True), patch(
                'odoo.addons.omni_shopee.shopee_api.requests.get',
                side_effect=[auth_error, invalid_envelope],
        ), self.assertLogs(
                'odoo.addons.omni_shopee.shopee_api', level='WARNING',
        ) as logs:
            with self.assertRaises(ShopeeResponseFormatError) as caught:
                self.client.get_wallet_transaction_list(1, 2)
        self.assertEqual(caught.exception.field, 'envelope')
        self.assertTrue(any('get_wallet_transaction_list' in line for line in logs.output))
        self.assertNotIn('FAKE-ACCESS-TOKEN', '\n'.join(logs.output))

    def test_error_with_an_object_message_is_a_format_error(self):
        payload = {'error': 'error_auth', 'message': {'unsafe': 'shape'}}
        with patch.object(self.client, 'check_and_refresh_token', return_value=False), patch(
                'odoo.addons.omni_shopee.shopee_api.requests.get',
                return_value=self._response(payload),
        ), self.assertRaises(ShopeeResponseFormatError) as caught:
            self.client.get_wallet_transaction_list(1, 2)
        self.assertEqual(caught.exception.field, 'envelope')

    def test_error_code_must_be_string_or_integer(self):
        for error in (True, {'unsafe': 'shape'}):
            payload = {'error': error, 'message': 'request rejected'}
            with self.subTest(error=error):
                with patch.object(self.client, 'check_and_refresh_token', return_value=False), \
                        patch('odoo.addons.omni_shopee.shopee_api.requests.get',
                              return_value=self._response(payload)), \
                        self.assertRaises(ShopeeResponseFormatError) as caught:
                    self.client.get_wallet_transaction_list(1, 2)
                self.assertEqual(caught.exception.field, 'envelope')

    def test_non_json_body_is_a_format_error(self):
        with patch.object(self.client, 'check_and_refresh_token', return_value=False), patch(
                'odoo.addons.omni_shopee.shopee_api.requests.get',
                return_value=self._response(json_error=ValueError('not json')),
        ), self.assertRaises(ShopeeResponseFormatError) as caught:
            self.client.get_wallet_transaction_list(1, 2)
        self.assertEqual(caught.exception.field, 'envelope')

    def test_top_level_list_or_null_is_a_format_error(self):
        for payload in ([], None):
            with self.subTest(payload=payload):
                with patch.object(self.client, 'check_and_refresh_token', return_value=False), \
                        patch('odoo.addons.omni_shopee.shopee_api.requests.get',
                              return_value=self._response(payload)), \
                        self.assertRaises(ShopeeResponseFormatError) as caught:
                    self.client.get_wallet_transaction_list(1, 2)
                self.assertEqual(caught.exception.field, 'envelope')

    def test_api_error_wins_over_missing_page_fields(self):
        payload = {'error': 990101, 'message': 'request rejected'}
        with patch.object(self.client, 'check_and_refresh_token', return_value=False), patch(
                'odoo.addons.omni_shopee.shopee_api.requests.get',
                return_value=self._response(payload),
        ), self.assertRaises(ShopeeAPIError):
            self.client.get_wallet_transaction_list(1, 2)

    def test_missing_response_object_is_a_format_error(self):
        for payload in ({'error': ''}, {'error': '', 'response': None},
                        {'error': '', 'response': []}):
            with self.subTest(payload=payload):
                with patch.object(self.client, 'check_and_refresh_token', return_value=False), \
                        patch('odoo.addons.omni_shopee.shopee_api.requests.get',
                              return_value=self._response(payload)), \
                        self.assertRaises(ShopeeResponseFormatError) as caught:
                    self.client.get_wallet_transaction_list(1, 2)
                self.assertEqual(caught.exception.field, 'response')

    def test_order_and_escrow_calls_require_a_response_envelope(self):
        for payload in (
            {'error': '', 'order_list': []},
            {'error': '', 'response': []},
            {'error': True, 'response': {}},
        ):
            for fetch in (self.client.get_order_detail, self.client.get_escrow_detail_full):
                with self.subTest(payload=payload, fetch=fetch.__name__), \
                        patch.object(self.client, 'check_and_refresh_token', return_value=False), \
                        patch('odoo.addons.omni_shopee.shopee_api.requests.get',
                              return_value=self._response(payload)), \
                        self.assertRaises(ShopeeResponseFormatError):
                    fetch('TEST-ORDER')

    def test_operation_registered(self):
        self.assertEqual(const.API_OPERATIONS_MAPPING['get_wallet_transaction_list']['url_path'],
                         '/api/v2/payment/get_wallet_transaction_list')
        self.assertEqual(const.WALLET_LIST_MAX_WINDOW_DAYS, 14)
