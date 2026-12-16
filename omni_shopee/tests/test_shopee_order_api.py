# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import timedelta
from unittest.mock import Mock, patch

from odoo import fields
from odoo.tests.common import BaseCase

from .. import const, order_sweep
from ..exceptions import ShopeeResponseFormatError
from ..shopee_api import ShopeeAPIClient
from .import_reliability_common import DAY, NOW, ImportCase, as_dt


class TestShopeeOrderAPI(BaseCase):

    def setUp(self):
        super().setUp()
        future_exp = fields.Datetime.to_string(fields.Datetime.now() + timedelta(hours=3))
        self.settings = {
            'partner_id': '123456',
            'partner_key': 'test_partner_key_secret',
            'api_endpoint': 'production_singapore',
            'key': 'test_access_token',
            'refresh_token': 'test_refresh_token',
            'access_token_expiration_date': future_exp,
            'shop_id': '998877',
            'shop_name': 'Test Shopee Store',
        }
        self.client = ShopeeAPIClient(self.settings)

    def test_get_sale_order_statuses_format(self):
        statuses = self.client.get_sale_order_statuses()
        self.assertIsInstance(statuses, list)
        self.assertEqual(len(statuses), len(const.SHOPEE_ORDER_STATUSES))
        for st in statuses:
            self.assertIn('id', st)
            self.assertIn('name', st)
            self.assertEqual(st.get('external_reference'), False)

    @patch('requests.get')
    def test_fetch_order_list_pagination(self, mock_get):
        mock_resp = Mock()
        mock_resp.json.return_value = {
            'response': {
                'order_list': [{'order_sn': 'SN001'}, {'order_sn': 'SN002'}],
                'next_cursor': 'cursor_page_2',
                'more': True,
            }
        }
        mock_resp.raise_for_status = Mock()
        mock_get.return_value = mock_resp

        sn_list, next_cursor, more = self.client._fetch_order_list(
            time_from=1600000000, time_to=1600500000, cursor=''
        )
        self.assertEqual(sn_list, ['SN001', 'SN002'])
        self.assertEqual(next_cursor, 'cursor_page_2')
        self.assertTrue(more)

    def test_fetch_order_list_accepts_a_valid_empty_page(self):
        with patch.object(ShopeeAPIClient, '_shopee_request',
                          return_value={'order_list': [], 'more': False, 'next_cursor': ''}):
            self.assertEqual(self.client._fetch_order_list(1, 2), ([], '', False))

    def test_fetch_order_list_rejects_malformed_pages(self):
        valid = {'order_sn': 'TEST-SN'}
        for page, field in (
            ([], 'response'),
            ({}, 'more'),
            ({'order_list': []}, 'more'),
            ({'order_list': [], 'more': None}, 'more'),
            ({'order_list': [], 'more': 0}, 'more'),
            ({'order_list': [], 'more': 'false'}, 'more'),
            ({'more': False}, 'order_list'),
            ({'order_list': None, 'more': False}, 'order_list'),
            ({'order_list': {}, 'more': False}, 'order_list'),
            ({'order_list': [valid, None], 'more': False}, 'order_list'),
            ({'order_list': [valid, {}], 'more': False}, 'order_sn'),
            ({'order_list': [valid, {'order_sn': ''}], 'more': False}, 'order_sn'),
            ({'order_list': [valid, {'order_sn': 1}], 'more': False}, 'order_sn'),
        ):
            with self.subTest(page=page), \
                    patch.object(ShopeeAPIClient, '_shopee_request', return_value=page), \
                    self.assertRaises(ShopeeResponseFormatError) as caught:
                self.client._fetch_order_list(1, 2)
            self.assertEqual((caught.exception.operation, caught.exception.field), ('get_order_list', field))

    @patch('requests.get')
    def test_fetch_order_list_requires_the_response_envelope(self, mock_get):
        mock_get.return_value.json.return_value = {'error': '', 'order_list': [], 'more': False}
        with self.assertRaises(ShopeeResponseFormatError) as caught:
            self.client._fetch_order_list(1, 2)
        self.assertEqual(caught.exception.field, 'response')

    @patch('requests.get')
    def test_fetch_order_details_batching(self, mock_get):
        def side_effect(*args, **kwargs):
            mock_resp = Mock()
            mock_resp.raise_for_status = Mock()
            param_list = kwargs.get('params', {}).get('order_sn_list', '').split(',')
            mock_resp.json.return_value = {
                'response': {
                    'order_list': [{'order_sn': sn} for sn in param_list if sn]
                }
            }
            return mock_resp

        mock_get.side_effect = side_effect

        sn_list = [f'SN_{i}' for i in range(75)]
        details = self.client._fetch_order_details(sn_list)
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(len(details), 75)

    @patch('requests.get')
    def test_fetch_order_escrow_resilience(self, mock_get):
        mock_resp = Mock()
        mock_resp.json.return_value = {'error': 'error_not_found', 'message': 'Escrow not ready'}
        mock_resp.raise_for_status = Mock()
        mock_get.return_value = mock_resp

        escrow = self.client._fetch_order_escrow('SN001')
        self.assertEqual(escrow, {})

    @patch.object(ShopeeAPIClient, '_fetch_order_escrow')
    def test_attach_order_escrow_without_buyer_payment_info(self, mock_escrow):
        mock_escrow.return_value = {'order_income': {'coins': 300.0}}
        detail = {}
        self.client._attach_order_escrow(detail, 'SN001')
        self.assertEqual(detail, {'order_income': {'coins': 300.0}, 'buyer_payment_info': {}})

    @patch.object(ShopeeAPIClient, '_fetch_order_escrow')
    @patch.object(ShopeeAPIClient, '_fetch_order_details')
    def test_receive_order_singular(self, mock_details, mock_escrow):
        mock_details.return_value = [{
            'order_sn': 'SN001',
            'order_status': 'READY_TO_SHIP',
            'update_time': 1726568000,
            'create_time': 1726567200,
        }]
        mock_escrow.return_value = {
            'order_income': {'buyer_paid_shipping_fee': 20000.0},
            'buyer_payment_info': {'shopeevip_subtotal': 79000.0},
        }

        order_dict = self.client.receive_order('SN001')
        self.assertEqual(order_dict['id'], 'SN001')
        self.assertEqual(order_dict['data']['order_income'], {'buyer_paid_shipping_fee': 20000.0})
        self.assertEqual(order_dict['data']['buyer_payment_info'], {'shopeevip_subtotal': 79000.0})

    def test_parse_order_delegation(self):
        input_file = {
            'order_sn': 'SN001',
            'order_status': 'READY_TO_SHIP',
            'create_time': 1726567200,
            'total_amount': 100000.0,
            'currency': 'VND',
        }
        with self.assertLogs('odoo.addons.omni_shopee.order_parser', level='WARNING') as cm:
            parsed = self.client.parse_order(input_file)
        self.assertTrue(any('has no payment_method' in m for m in cm.output))
        self.assertEqual(parsed['id'], 'SN001')
        self.assertEqual(parsed['gift_data'], {})
        self.assertEqual(parsed['discount_data'], {})

    def test_post_shipment_statuses_are_known_sub_statuses(self):
        ids = [s['id'] for s in const.SHOPEE_ORDER_STATUSES]
        self.assertIn('TO_CONFIRM_RECEIVE', ids)
        self.assertIn('TO_RETURN', ids)


class TestShopeeOrderRunEnd(ImportCase):
    """The connector reports when the last receive_orders call ended so the framework can advance the resume date
    even when no orders were imported, but keeps it unknown when a dense window holds the date or on errors."""

    def _start_run(self):
        run_id = self.integration._shopee_import_start_run()
        token = order_sweep.start_token(run_id)
        return self.integration.adapter, token

    def test_run_end_unknown_before_call_or_on_error(self):
        adapter, token = self._start_run()
        self.assertIsNone(adapter.run_end_datetime())
        # First call succeeds
        adapter.receive_orders(page_token=token)
        expected = as_dt(self.clock - const.ORDER_LIST_RUN_END_MARGIN)
        self.assertEqual(adapter.run_end_datetime(), expected)
        # Second run starts and raises error -> run_end_datetime reset to None
        adapter, token2 = self._start_run()
        with patch.object(ShopeeAPIClient, '_fetch_whole_window', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                adapter.receive_orders(page_token=token2)
        self.assertIsNone(adapter.run_end_datetime())

    def test_normal_completed_run_reports_t0_less_safety_margin(self):
        adapter, token = self._start_run()
        _orders, next_token = adapter.receive_orders(page_token=token)
        self.assertIsNone(next_token)
        expected = as_dt(self.clock - const.ORDER_LIST_RUN_END_MARGIN)
        self.assertEqual(adapter.run_end_datetime(), expected)

    def capture_run_adapter(self):
        captured = []
        orig = type(self.integration)._omni_get_adapter

        def wrapped(*args, **kwargs):
            ad = orig(*args, **kwargs)
            captured.append(ad)
            return ad

        patcher = patch.object(type(self.integration), '_omni_get_adapter', autospec=True, side_effect=wrapped)
        return patcher, captured

    def test_held_run_reports_no_run_end(self):
        self.set_resume(NOW - 100)
        for i in range(150):
            self.fake.add(f'D{i:03d}', NOW - 50, status='READY_TO_SHIP')
        patcher, captured = self.capture_run_adapter()
        with patcher:
            self.run_import_held()
        self.assertTrue(self.integration.shopee_import_is_held)
        self.assertTrue(captured)
        self.assertIsNone(captured[-1].run_end_datetime())

    def test_quiet_forty_day_run_ends_at_the_first_page_clock(self):
        """Review of 9.5b, M3: the run end is t0 of the first page, not the clock of the last one, so the resume
        date never passes an order updated while the run was still sweeping (the clock moves between pages)."""
        self.set_resume(NOW - 40 * DAY)

        def tick(_fake, _params):
            self.clock += 1000
        self.fake.on_list = tick
        patcher, captured = self.capture_run_adapter()
        with patcher, self.assertLogs('odoo.addons.omni_shopee.models.omni_store_import_run', level='WARNING') as cm:
            self.run_import()
        self.assertTrue(any('run.backlog' in m for m in cm.output))
        self.assertGreater(self.clock, NOW + 1000, 'the run took several pages')
        self.assertTrue(captured)
        self.assertEqual(captured[-1].run_end_datetime(), as_dt(NOW - const.ORDER_LIST_RUN_END_MARGIN))
        self.assertLessEqual(self.resume_ts(), NOW - const.ORDER_LIST_RUN_END_MARGIN)
        self.assertGreater(self.resume_ts(), NOW - 40 * DAY)

    def test_run_with_only_unsynced_statuses_still_advances_the_resume_date(self):
        """Review of 9.5b, M3: orders in a status the import ignores (UNPAID) are listed but not received; the run
        end is known, so the resume date moves on."""
        self.set_resume(NOW - 3600)
        self.fake.add('U1', NOW - 1800, status='UNPAID')
        self.fake.add('U2', NOW - 900, status='UNPAID')
        patcher, captured = self.capture_run_adapter()
        with patcher:
            self.run_import()
        self.assertFalse(self.input_file('U1') or self.input_file('U2'))
        self.assertTrue(captured)
        self.assertEqual(captured[-1].run_end_datetime(), as_dt(NOW - const.ORDER_LIST_RUN_END_MARGIN))
        self.assertGreater(self.resume_ts(), NOW - 3600)
