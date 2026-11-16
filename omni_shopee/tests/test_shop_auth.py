# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=import-error,no-name-in-module,missing-class-docstring,missing-function-docstring,unused-argument
"""Tests for Shopee store authorization expiry check, notifications, and refresh error handling."""

from datetime import timedelta
from unittest.mock import Mock, patch
import requests

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase
from odoo.addons.queue_job.exception import RetryableJobError

from .. import const, order_sweep
from ..exceptions import ShopeeAPIError, ShopeeAuthError
from ..shopee_api import ShopeeAPIClient


class TestShopAuth(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env = self.env(user=self.env.ref('base.user_admin'))
        self.integration = self.env['omni.store'].create({
            'name': 'Shopee Shop Auth Store',
            'channel': 'shopee',
            'shopee_shop_id': '88776655',
            'state': 'active',
        })

    def activities(self):
        return self.env['mail.activity'].search([
            ('res_model', '=', 'omni.store'),
            ('res_id', '=', self.integration.id),
            ('summary', '=', self.env._(const.SHOP_AUTH_ACTIVITY_SUMMARY)),
        ])

    def check(self, expire=None, error=None):
        def answer(*args, **kwargs):
            if error:
                raise error
            return expire
        with patch.object(ShopeeAPIClient, 'get_shop_auth_expiry', autospec=True, side_effect=answer):
            self.env['omni.store']._cron_shopee_shop_auth_check()
        self.integration.invalidate_recordset()

    def in_days(self, days):
        return int((fields.Datetime.now() + timedelta(days=days)).timestamp())

    def test_31_days_no_activity_30_days_one(self):
        self.check(self.in_days(31))
        self.assertFalse(self.activities())
        self.assertEqual(self.integration.shopee_auth_state, 'ok')
        self.check(self.in_days(30) - 60)
        self.assertEqual(len(self.activities()), 1)
        self.assertEqual(self.integration.shopee_auth_state, 'expiring')
        self.check(self.in_days(30) - 60)
        self.assertEqual(len(self.activities()), 1)

    def test_closed_activity_is_recreated(self):
        self.check(self.in_days(10))
        self.activities().action_feedback(feedback='đã xem')
        self.check(self.in_days(9))
        self.assertEqual(len(self.activities()), 1)

    def test_auth_error_means_expired(self):
        self.check(error=ShopeeAPIError('get_shop_info', 'error_auth', 'expired'))
        self.assertEqual(len(self.activities()), 1)
        self.assertIn('expired', self.activities().note)
        self.integration.invalidate_recordset()
        self.env['mail.activity'].search([]).unlink()
        self.check(error=ShopeeAuthError('error_auth', 'refresh refused'))
        self.assertEqual(len(self.activities()), 1)

    def test_transient_errors_never_mean_expired(self):
        for error in (
            requests.exceptions.Timeout('t'),
            ShopeeAPIError('get_shop_info', 'error_server', 'x'),
            UserError('Shopee token refresh server error 503. Retrying...'),
        ):
            with self.subTest(error=type(error).__name__):
                with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_shop_auth', level='WARNING') as cm:
                    self.check(error=error)
                    self.assertFalse(self.activities())
                self.assertTrue(any('shop authorisation not checked' in log for log in cm.output))

    def test_retryable_job_error_is_transient(self):
        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_shop_auth', level='WARNING') as cm:
            self.check(error=RetryableJobError('token refresh timed out', seconds=60))
            self.assertFalse(self.activities())
        self.assertTrue(any('shop authorisation not checked' in log for log in cm.output))

    def test_a_programming_error_is_not_swallowed(self):
        """Only the errors of a call to Shopee are retried tomorrow; a bug in the check must not look like one."""
        with patch.object(
            ShopeeAPIClient,
            'get_shop_auth_expiry',
            autospec=True,
            side_effect=AttributeError("'NoneType' object has no attribute 'expire_time'"),
        ):
            with self.assertRaises(AttributeError):
                self.integration._shopee_check_shop_auth()

    def test_wizard_records_expiry_and_alert_user(self):
        expire = self.in_days(200)
        self.integration._shopee_record_shop_auth(expire, user=self.env.user)
        self.assertEqual(self.integration.alert_user_ids, self.env.user)
        other = self.env['res.users'].create({'name': 'Owner', 'login': 'p95b_owner'})
        self.integration.alert_user_ids = other
        self.integration._shopee_record_shop_auth(expire, user=self.env.user)
        self.assertEqual(self.integration.alert_user_ids, other)
        self.assertEqual(order_sweep.utc_ts(self.integration.shopee_auth_expire_datetime), expire)

    def test_connection_test_of_the_wizard_records_the_expiry(self):
        wizard = self.env['omni.shopee.auth.wizard'].create({
            'store_id': self.integration.id,
            'partner_id': '112233',
            'partner_key': 'key_445566',
            'api_endpoint': 'production_singapore',
            'key': 'token',
            'shop_id': '99999',
        })
        expire = self.in_days(200)
        response = Mock(status_code=200)
        response.json.return_value = {'response': {'shop_name': 'Shop', 'expire_time': expire}}
        with patch('requests.get', return_value=response):
            wizard._build_and_test_client_from_wizard()
        self.integration.invalidate_recordset()
        self.assertEqual(order_sweep.utc_ts(self.integration.shopee_auth_expire_datetime), expire)
        self.assertEqual(self.integration.alert_user_ids, self.env.user)

    def test_activity_goes_to_the_alert_user_or_the_store_creator(self):
        self.check(self.in_days(10))
        self.assertEqual(self.activities().user_id, self.integration.create_uid)
        self.activities().unlink()
        other = self.env['res.users'].create({'name': 'Owner', 'login': 'p95b_owner2'})
        self.integration.alert_user_ids = other
        self.check(self.in_days(10))
        self.assertEqual(self.activities().user_id, other)

    def test_auth_state_unknown_and_expired(self):
        self.assertEqual(self.integration.shopee_auth_state, 'unknown')
        self.integration.shopee_auth_expire_datetime = fields.Datetime.now() - timedelta(minutes=1)
        self.assertEqual(self.integration.shopee_auth_state, 'expired')

    def refresh_client(self):
        return ShopeeAPIClient({
            'fields': {
                'partner_id': {'value': '123456'},
                'partner_key': {'value': 'test_partner_key_secret'},
                'api_endpoint': {'value': 'production_singapore'},
                'shop_id': {'value': '998877'},
                'key': {'value': 'a'},
                'refresh_token': {'value': 'rt'},
                'access_token_expiration_date': {'value': ''},
            }
        })

    def test_refresh_auth_failure_is_typed(self):
        resp = type('R', (), {
            'raise_for_status': lambda s: None,
            'json': lambda s: {'error': 'error_auth', 'message': 'refresh expired'},
        })()
        with patch('requests.post', return_value=resp) as post, self.assertRaises(ShopeeAuthError):
            self.refresh_client()._request_token_refresh('rt')
        post.assert_called_once()

    def test_refresh_with_a_clock_too_far_off_is_retried_in_a_job(self):
        resp = type('R', (), {
            'raise_for_status': lambda s: None,
            'json': lambda s: {'error': 'error_param', 'message': 'Timestamp is expired.'},
        })()
        job_env = self.env(context=dict(self.env.context, job_uuid='uuid'))
        with patch('requests.post', return_value=resp), \
                patch.object(ShopeeAPIClient, '_bound_env', return_value=job_env), \
                self.assertRaises(RetryableJobError):
            self.refresh_client()._request_token_refresh('rt')

    def test_refresh_with_a_clock_too_far_off_is_a_readable_error_outside_a_job(self):
        resp = type('R', (), {
            'raise_for_status': lambda s: None,
            'json': lambda s: {'error': 'error_param', 'message': 'Timestamp is expired.'},
        })()
        with patch('requests.post', return_value=resp), \
                patch.object(ShopeeAPIClient, '_bound_env', return_value=self.env), \
                self.assertRaises(UserError) as ctx:
            self.refresh_client()._request_token_refresh('rt')
        self.assertNotIsInstance(ctx.exception, (RetryableJobError, ShopeeAuthError))
        self.assertIn('Timestamp is expired', str(ctx.exception))

    def test_refresh_other_failure_is_not_an_auth_error(self):
        resp = type('R', (), {
            'raise_for_status': lambda s: None,
            'json': lambda s: {'error': 'error_param', 'message': 'bad request'},
        })()
        with patch('requests.post', return_value=resp), self.assertRaises(UserError) as ctx:
            self.refresh_client()._request_token_refresh('rt')
        self.assertNotIsInstance(ctx.exception, ShopeeAuthError)

    def test_unrelated_order_alert_retains_core_recipient(self):
        user_auth = self.env['res.users'].create({'name': 'Shop Auth Contact', 'login': 'auth_contact_user'})
        user_core = self.env['res.users'].create({'name': 'Core Store Assigned', 'login': 'core_store_user'})
        self.integration.write({
            'user_id': user_core.id,
        })
        act_auth = self.integration._omni_alert(
            summary='Shop Auth Expiring',
            note='Shop auth note',
            key='shopee_shop_auth',
        )
        self.assertEqual(act_auth.user_id, self.integration.create_uid)

        self.integration.write({'alert_user_ids': [fields.Command.set([user_auth.id])]})
        act_auth_custom = self.integration._omni_alert(
            summary='Shop Auth Expiring 2',
            note='Shop auth note 2',
            key='shopee_shop_auth_2',
        )
        self.assertEqual(act_auth_custom.user_id, user_auth)

        act_order = self.integration._omni_alert(
            summary='Order sync failed',
            note='Order note',
            key='order_status_check_failed',
        )
        self.assertEqual(act_order.user_id, user_auth)
