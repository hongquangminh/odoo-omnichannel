# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Regression tests for Shopee code 3 events without a usable timestamp."""

from datetime import datetime
from unittest.mock import patch

from requests import Response
from requests.exceptions import ConnectionError as RequestConnectionError, Timeout

from odoo.tests.common import TransactionCase
# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.queue_job.exception import RetryableJobError

from ..exceptions import ShopeeAPIError
from ..shopee_api import ShopeeAPIClient


class TestStatusWebhookFallback(TransactionCase):
    """Exercise the real status ordering and workflow with Shopee responses mocked."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.integration = cls.env['omni.store'].create({
            'name': 'Shopee Status Fallback Test',
            'channel': 'shopee',
            'state': 'active',
        })
        cls.previous = datetime(2000, 1, 2)
        cls.order = cls.env['sale.order'].create({
            'partner_id': cls.env.user.partner_id.id,
            'company_id': cls.integration.company_id.id,
            'omni_store_id': cls.integration.id,
            'omni_external_ref': 'STATUS-ORDER',
            'omni_status_code': 'READY_TO_SHIP',
            'omni_status_time': cls.previous,
        })

    def _process_status(self, status, update_time=None, *, queued=False):
        store = self.integration.with_context(job_uuid='test-status-job') if queued else self.integration
        # pylint: disable-next=protected-access
        return store._shopee_process_order_status_webhook(self.order.omni_external_ref, status, update_time)

    def test_dated_push_skips_order_detail(self):
        """Apply the dated push without asking Shopee for order detail."""
        current = datetime(2000, 1, 3)
        with patch.object(ShopeeAPIClient, 'get_order_detail') as detail:
            self.assertTrue(self._process_status('IN_CANCEL', '2000-01-03 00:00:00'))
            detail.assert_not_called()
        self.assertEqual(self.order.omni_status_time, current)
        self.assertEqual(self.order.omni_status_applied_code, 'IN_CANCEL')

    def test_undated_order_skips_order_detail(self):
        """An undated order can still apply an undated push."""
        self.order.omni_status_time = False
        with patch.object(ShopeeAPIClient, 'get_order_detail') as detail:
            self.assertTrue(self._process_status('IN_CANCEL'))
            detail.assert_not_called()
        self.assertFalse(self.order.omni_status_time)
        self.assertEqual(self.order.omni_status_applied_code, 'IN_CANCEL')

    def test_newer_detail_applies_its_workflow(self):
        """Use the new status and timestamp from the same detail response."""
        with patch.object(ShopeeAPIClient, 'get_order_detail', return_value={
            'order_status': 'IN_CANCEL', 'update_time': '2000-01-03 00:00:00',
        }) as detail:
            self.assertTrue(self._process_status('PROCESSED', '1e999'))
            detail.assert_called_once_with(self.order.omni_external_ref)
        self.assertEqual(self.order.omni_status_code, 'IN_CANCEL')
        self.assertEqual(self.order.omni_status_time, datetime(2000, 1, 3))
        self.assertEqual(self.order.omni_status_applied_code, 'IN_CANCEL')
        self.assertTrue(self.order.activity_ids.filtered(
            lambda activity: activity.omni_alert_key == 'shopee_cancellation_request'
        ))

    def test_older_or_conflicting_equal_detail_preserves_status(self):
        """An older event or a different code at the same time cannot replace the stored status."""
        self.order.omni_state_error = 'Workflow error'
        for update_time in (datetime(2000, 1, 1), self.previous):
            with self.subTest(update_time=update_time), patch.object(
                ShopeeAPIClient, 'get_order_detail',
                return_value={'order_status': 'CANCELLED', 'update_time': update_time},
            ) as detail:
                self.assertTrue(self._process_status('CANCELLED'))
                detail.assert_called_once_with(self.order.omni_external_ref)
                self.assertEqual(self.order.state, 'draft')
                self.assertEqual(self.order.omni_status_code, 'READY_TO_SHIP')
                self.assertEqual(self.order.omni_status_time, self.previous)
                self.assertEqual(self.order.omni_state_error, 'Workflow error')

    def test_equal_detail_retries_failed_workflow(self):
        """Retry an equal event only when its matching workflow failed."""
        self.order.omni_status_code = 'IN_CANCEL'
        with patch.object(ShopeeAPIClient, 'get_order_detail', return_value={
            'order_status': 'IN_CANCEL', 'update_time': self.previous,
        }):
            self.assertTrue(self._process_status('PROCESSED'))
            self.assertFalse(self.order.omni_status_applied_code)
            self.assertFalse(self.order.activity_ids)
            self.order.omni_state_error = 'Workflow error'
            self.assertTrue(self._process_status('PROCESSED'))
        self.assertEqual(self.order.omni_status_code, 'IN_CANCEL')
        self.assertEqual(self.order.omni_status_time, self.previous)
        self.assertEqual(self.order.omni_status_applied_code, 'IN_CANCEL')
        self.assertFalse(self.order.omni_state_error)
        self.assertTrue(self.order.activity_ids)

    def test_detail_network_error_retries_job(self):
        """A connection failure or timeout retries the job."""
        for exc in (Timeout('test timeout'), RequestConnectionError('test connection failure')):
            with self.subTest(error=exc), patch.object(
                ShopeeAPIClient, 'get_order_detail', side_effect=exc,
            ), self.assertRaises(RetryableJobError):
                self._process_status('CANCELLED', queued=True)
        self.assertEqual(self.order.omni_status_code, 'READY_TO_SHIP')
        self.assertEqual(self.order.omni_status_time, self.previous)
        self.assertFalse(self.integration.activity_ids.filtered(
            lambda record: record.omni_alert_key == f'shopee-status-detail-{self.order.id}'
        ))

    def test_detail_http_429_and_5xx_retry_job(self):
        """The API transport turns rate limiting and server errors into queue retries."""
        for status_code in (429, 501, 503):
            response = Response()
            response.status_code = status_code
            with self.subTest(status_code=status_code), patch.object(
                ShopeeAPIClient, 'check_and_refresh_token',
            ), patch('odoo.addons.omni_shopee.api.transport.requests.get', return_value=response) as get:
                with self.assertRaises(RetryableJobError):
                    self._process_status('CANCELLED', queued=True)
                get.assert_called_once()
        self.assertEqual(self.order.omni_status_code, 'READY_TO_SHIP')
        self.assertEqual(self.order.omni_status_time, self.previous)
        self.assertFalse(self.integration.activity_ids.filtered(
            lambda record: record.omni_alert_key == f'shopee-status-detail-{self.order.id}'
        ))

    def test_detail_incomplete_or_permanent_failure_alerts_once(self):
        """Incomplete and permanent failures keep the status and create one warning per order."""
        for payload, error in (
            ({'order_status': 'CANCELLED'}, None),
            ({'update_time': '2000-01-03 00:00:00'}, None),
            ({'order_status': 'CANCELLED', 'update_time': 'invalid'}, None),
            ({}, ShopeeAPIError('get_order_detail', 'error_permission', 'test sensitive API message')),
        ):
            with self.subTest(payload=payload, error=error), patch.object(
                ShopeeAPIClient, 'get_order_detail', return_value=payload, side_effect=error,
            ), self.assertLogs('odoo.addons.omni_shopee.models.omni_store', level='WARNING') as logs:
                self.assertFalse(self._process_status('CANCELLED'))
            self.assertNotIn('test sensitive API message', ' '.join(logs.output))
            self.assertEqual(self.order.state, 'draft')
            self.assertEqual(self.order.omni_status_code, 'READY_TO_SHIP')
            self.assertEqual(self.order.omni_status_time, self.previous)
            activity = self.integration.activity_ids.filtered(
                lambda record: record.omni_alert_key == f'shopee-status-detail-{self.order.id}'
            )
            self.assertEqual(len(activity), 1)
            self.assertNotIn('test sensitive API message', activity.note)
