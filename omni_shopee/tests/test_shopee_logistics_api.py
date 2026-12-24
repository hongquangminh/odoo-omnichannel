# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
import traceback
from unittest.mock import MagicMock, patch
import requests

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase

from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.exceptions import (
    ShopeeAPIError,
    raise_transient_error,
)
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeeLogisticsSetup(TransactionCase):

    def test_shopee_api_error_attributes(self):
        err = ShopeeAPIError(
            operation='ship_order',
            error_code='error_logistics_order_status_invalid',
            message='Order status is not READY_TO_SHIP',
            request_id='req_123',
            response={'error': 'error_logistics_order_status_invalid'},
        )
        self.assertEqual(err.operation, 'ship_order')
        self.assertEqual(err.error_code, 'error_logistics_order_status_invalid')
        self.assertEqual(err.message, 'Order status is not READY_TO_SHIP')
        self.assertEqual(err.request_id, 'req_123')
        self.assertEqual(err.response, {'error': 'error_logistics_order_status_invalid'})
        self.assertIn('[ship_order]', str(err))

    def test_fulfillment_type_mapping(self):
        self.assertEqual(const.FULFILLMENT_TYPE_MAPPING['fulfilled_by_local_seller'], 'fbm')
        self.assertEqual(const.FULFILLMENT_TYPE_MAPPING['fulfilled_by_shopee'], 'fbs')
        self.assertEqual(const.FULFILLMENT_TYPE_MAPPING['fulfilled_by_cb_seller'], 'hybrid')

    def test_raise_transient_error_uses_queue_context(self):
        with self.assertRaises(UserError) as cm:
            raise_transient_error(self.env, 'Tracking not ready yet. Retrying...')
        self.assertEqual(str(cm.exception), 'Tracking not ready yet.')
        self.assertNotIn('Retrying...', str(cm.exception))

        with self.assertRaises(RetryableJobError) as cm_job:
            raise_transient_error(
                self.env['omni.store'].with_context(job_uuid='job-test-1').env,
                'Tracking not ready yet. Retrying...',
            )
        self.assertIn('Retrying...', str(cm_job.exception))


class TestShopeeLogisticsEndpoints(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Shopee Test Store',
            'channel': 'shopee',
        })

    def _get_client(self):
        # Uses real adapter property so CURRENT_ENV binds self.env properly
        return self.integration.adapter

    @patch('odoo.addons.omni_shopee.shopee_api.requests.get')
    def test_connection_error_message_hides_the_token(self, mock_get):
        mock_get.side_effect = requests.exceptions.ConnectionError(
            'Failed to connect to '
            'https://partner.shopeemobile.com/api/v2/logistics/get_shipping_parameter?access_token=SECRET_TOKEN_12345'
        )
        client = self._get_client()
        with self.assertRaises(UserError) as cm:
            client.get_shipping_parameter('240921TEST1')
        self.assertNotIn('SECRET_TOKEN_12345', str(cm.exception))
        self.assertIn('ConnectionError', str(cm.exception))
        self.assertNotIn('SECRET_TOKEN_12345', ''.join(traceback.format_exception(cm.exception)))

    @patch('odoo.addons.omni_shopee.shopee_api.requests.get')
    def test_shopee_request_response_truthiness_on_http_error(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 503
        mock_resp.text = "Service Unavailable"
        mock_resp.__bool__.return_value = False  # requests.Response truthiness behavior
        mock_get.return_value = mock_resp
        mock_resp.raise_for_status.side_effect = requests.exceptions.HTTPError(response=mock_resp)

        client = self._get_client()
        with self.assertRaises(UserError) as cm:
            client.get_shipping_parameter('240921TEST1')
        self.assertIn('503', str(cm.exception))

    @patch('odoo.addons.omni_shopee.shopee_api.requests.get')
    def test_shopee_request_http_400_is_permanent_user_error(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.text = 'Invalid logistics request'
        mock_resp.__bool__.return_value = False
        mock_resp.raise_for_status.side_effect = requests.exceptions.HTTPError(response=mock_resp)
        mock_get.return_value = mock_resp

        with self.assertRaises(UserError) as cm:
            self._get_client().get_shipping_parameter('240921BAD')
        self.assertIn('400', str(cm.exception))

    @patch('odoo.addons.omni_shopee.shopee_api.requests.get')
    def test_shopee_request_transient_error_in_queue_job_raises_retryable_job_error(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 503
        mock_resp.text = "Service Unavailable"
        mock_resp.__bool__.return_value = False
        mock_get.return_value = mock_resp
        mock_resp.raise_for_status.side_effect = requests.exceptions.HTTPError(response=mock_resp)

        # Inside queue job (job_uuid in context) -> RetryableJobError
        client_job = self.integration.with_context(job_uuid='job-uuid-12345').adapter
        with self.assertRaises(RetryableJobError):
            client_job.get_shipping_parameter('240921TEST1')

    @patch('odoo.addons.omni_shopee.shopee_api.requests.get')
    def test_busy_error_in_queue_job_is_retryable(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {'Content-Type': 'application/json'}
        mock_resp.json.return_value = {
            'error': 'error_busi_system_busy',
            'message': 'busy',
        }
        mock_get.return_value = mock_resp

        client_job = self.integration.with_context(job_uuid='job-uuid-12345').adapter
        with self.assertRaises(RetryableJobError):
            client_job.get_shipping_parameter('240921TEST1')

    @patch('odoo.addons.omni_shopee.shopee_api.requests.post')
    def test_shopee_request_raises_structured_shopee_api_error(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {'Content-Type': 'application/json'}
        mock_resp.json.return_value = {
            'error': 'error_logistics_order_status_invalid',
            'message': 'Order cannot be shipped in current status',
            'request_id': 'req_xyz',
        }
        mock_post.return_value = mock_resp

        client = self._get_client()
        with self.assertRaises(ShopeeAPIError) as cm:
            client.ship_order('240921TEST1', dropoff={})
        self.assertEqual(cm.exception.error_code, 'error_logistics_order_status_invalid')

    @patch.object(ShopeeAPIClient, '_shopee_request')
    def test_create_and_download_shipping_document_payloads(self, mock_req):
        client = self._get_client()

        client.ship_order('240921TEST1', dropoff={})
        mock_req.assert_called_with(
            'ship_order',
            method='POST',
            body={'order_sn': '240921TEST1', 'dropoff': {}},
        )

        client.ship_order(
            '240921TEST1',
            pickup={'address_id': 10, 'pickup_time_id': 'SLOT-1'},
        )
        mock_req.assert_called_with(
            'ship_order',
            method='POST',
            body={
                'order_sn': '240921TEST1',
                'pickup': {'address_id': 10, 'pickup_time_id': 'SLOT-1'},
            },
        )

        client.create_shipping_document('240921TEST1', 'TRK123')
        mock_req.assert_called_with(
            'create_shipping_document',
            method='POST',
            body={'order_list': [{'order_sn': '240921TEST1', 'tracking_number': 'TRK123'}]},
        )

        client.download_shipping_document('240921TEST1')
        mock_req.assert_called_with(
            'download_shipping_document',
            method='POST',
            body={'order_list': [{'order_sn': '240921TEST1'}]},
            is_file=True,
        )

    @patch('odoo.addons.omni_shopee.shopee_api.requests.post')
    def test_download_shipping_document_returns_binary_pdf(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.headers = {'Content-Type': 'application/pdf'}
        mock_resp.content = b'%PDF-1.4 binary test'
        mock_post.return_value = mock_resp

        result = self._get_client().download_shipping_document('240921TEST1')
        self.assertEqual(result, b'%PDF-1.4 binary test')

    @patch.object(ShopeeAPIClient, '_fetch_order_details')
    def test_get_order_detail_interface(self, mock_fetch):
        mock_fetch.return_value = [{'order_sn': '240921TEST1', 'order_status': 'CANCELLED'}]
        client = self._get_client()
        res = client.get_order_detail('240921TEST1')
        self.assertEqual(res['order_status'], 'CANCELLED')
        mock_fetch.assert_called_once_with(['240921TEST1'])

    @patch.object(ShopeeAPIClient, 'get_tracking_number')
    @patch.object(ShopeeAPIClient, 'ship_order')
    def test_export_tracking_already_has_tracking_skips_ship(self, mock_ship, mock_track):
        mock_track.return_value = {'tracking_number': 'VN123456'}
        client = self._get_client()
        res = client.export_tracking('240921ORDER1', [{'carrier': 'SPX Express'}])
        self.assertEqual(res, [{'tracking': 'VN123456', 'carrier': 'SPX Express'}])
        mock_ship.assert_not_called()

    @patch.object(ShopeeAPIClient, 'get_tracking_number')
    def test_export_tracking_precheck_preserves_retryable_job_error(self, mock_track):
        mock_track.side_effect = RetryableJobError("Connection timeout", seconds=60)
        client = self._get_client()
        with self.assertRaises(RetryableJobError):
            client.export_tracking('240921ORDER1', [{'carrier': 'SPX Express'}])

    @patch.object(ShopeeAPIClient, 'get_tracking_number')
    @patch.object(ShopeeAPIClient, 'ship_order')
    def test_export_tracking_fbs_order_skips_ship_order(self, mock_ship, mock_track):
        mock_track.side_effect = [{}, {'tracking_number': 'FBS_TRK_001'}]
        client = self._get_client()
        res = client.export_tracking(
            '240921FBS1',
            [{'carrier': 'Shopee SBS'}],
            shopee_fulfillment_type='fbs',
        )
        self.assertEqual(res, [{'tracking': 'FBS_TRK_001', 'carrier': 'Shopee SBS'}])
        mock_ship.assert_not_called()

    @patch.object(ShopeeAPIClient, 'get_tracking_number')
    @patch.object(ShopeeAPIClient, 'get_shipping_parameter')
    @patch.object(ShopeeAPIClient, 'ship_order')
    def test_export_tracking_already_shipped_error_code_proceeds(self, mock_ship, mock_param, mock_track):
        for code, msg in (
            ('logistics.package_already_shipped', 'Package already shipped'),
            ('logistics.error_param', 'Order has been shipped'),
        ):
            with self.subTest(code=code):
                mock_track.side_effect = [{}, {'tracking_number': 'ALREADY_SHIPPED_TRK'}]
                mock_param.return_value = {'info_needed': ['dropoff']}
                mock_ship.side_effect = ShopeeAPIError('ship_order', code, msg)

                client = self._get_client()
                res = client.export_tracking('240921TEST1', [{'carrier': 'SPX Express'}])
                self.assertEqual(res, [{'tracking': 'ALREADY_SHIPPED_TRK', 'carrier': 'SPX Express'}])

    @patch.object(ShopeeAPIClient, 'get_tracking_number')
    @patch.object(ShopeeAPIClient, 'get_shipping_parameter')
    @patch.object(ShopeeAPIClient, 'ship_order')
    def test_export_tracking_status_invalid_with_tracking_returns_immediately(self, mock_ship, mock_param, mock_track):
        for code, msg in (
            ('logistics.error_order_state', 'Invalid order state'),
            ('logistics.ship_order_not_ready_to_ship', 'Order is not ready to ship'),
            ('logistics.error_param', 'Order is not ready to ship'),
        ):
            with self.subTest(code=code):
                mock_track.reset_mock()
                # mock_track called twice: 1st in pre-check (empty), 2nd in status recovery (tracking)
                mock_track.side_effect = [{}, {'tracking_number': 'RECOVERED_TRK'}]
                mock_param.return_value = {'info_needed': ['dropoff']}
                mock_ship.side_effect = ShopeeAPIError('ship_order', code, msg)

                client = self._get_client()
                res = client.export_tracking('240921TEST1', [{'carrier': 'SPX Express'}])
                self.assertEqual(res, [{'tracking': 'RECOVERED_TRK', 'carrier': 'SPX Express'}])
                self.assertEqual(mock_track.call_count, 2)

    @patch.object(ShopeeAPIClient, 'get_order_detail')
    @patch.object(ShopeeAPIClient, 'get_tracking_number')
    @patch.object(ShopeeAPIClient, 'get_shipping_parameter')
    @patch.object(ShopeeAPIClient, 'ship_order')
    def test_export_tracking_status_invalid_no_tracking_raises_user_error(
        self, mock_ship, mock_param, mock_track, mock_detail,
    ):
        mock_track.return_value = {}  # No tracking exists
        mock_param.return_value = {'info_needed': ['dropoff']}
        mock_ship.side_effect = ShopeeAPIError(
            'ship_order', 'logistics.error_order_state', 'Order is cancelled',
        )
        mock_detail.return_value = {'order_status': 'CANCELLED'}

        client = self._get_client()
        with self.assertRaises(UserError) as cm:
            client.export_tracking('240921CANCELLED', [{'carrier': 'SPX Express'}])
        self.assertIn('CANCELLED', str(cm.exception))

    @patch.object(ShopeeAPIClient, 'get_order_detail')
    @patch.object(ShopeeAPIClient, 'get_tracking_number')
    @patch.object(ShopeeAPIClient, 'get_shipping_parameter')
    @patch.object(ShopeeAPIClient, 'ship_order')
    def test_status_invalid_on_a_processed_order_without_tracking_is_retried(
        self, mock_ship, mock_param, mock_track, mock_detail
    ):
        mock_track.return_value = {}
        mock_param.return_value = {'info_needed': ['dropoff']}
        mock_ship.side_effect = ShopeeAPIError(
            operation='ship_order',
            error_code='logistics.ship_order_not_ready_to_ship',
            message='Order cannot be shipped in current status',
        )
        mock_detail.return_value = {'order_status': 'PROCESSED'}

        client_job = self.integration.with_context(job_uuid='job-uuid-12345').adapter
        with self.assertRaises(RetryableJobError):
            client_job.export_tracking('240921PROCESSED', [{'carrier': 'SPX Express'}])

    @patch.object(ShopeeAPIClient, 'get_tracking_number')
    @patch.object(ShopeeAPIClient, 'get_shipping_parameter')
    @patch.object(ShopeeAPIClient, 'ship_order')
    def test_export_tracking_auto_handover_uses_default_pickup_address(self, mock_ship, mock_param, mock_track):
        mock_track.side_effect = [{}, {'tracking_number': 'PICKUP_TRK'}]
        mock_param.return_value = {
            'info_needed': ['pickup'],
            'pickup': {
                'address_list': [
                    {
                        'address_id': 10,
                        'address_flag': [],
                        'time_slot_list': [],
                    },
                    {
                        'address_id': 20,
                        'address_flag': ['default_address'],
                        'time_slot_list': [{'pickup_time_id': 'SLOT-20'}],
                    },
                ],
            },
        }

        result = self._get_client().export_tracking(
            '240921PICKUP',
            [{'carrier': 'SPX Express'}],
            shopee_handover_mode='auto',
        )

        self.assertEqual(result[0]['tracking'], 'PICKUP_TRK')
        mock_ship.assert_called_once_with(
            '240921PICKUP',
            dropoff=None,
            pickup={'address_id': 20, 'pickup_time_id': 'SLOT-20'},
        )
