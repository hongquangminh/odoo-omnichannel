# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests.common import BaseCase

from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShipCutoffApi(BaseCase):

    def setUp(self):
        super().setUp()
        future_exp = fields.Datetime.to_string(fields.Datetime.now() + timedelta(hours=3))
        self.client = ShopeeAPIClient({
            'partner_id': '123456',
            'partner_key': 'test_partner_key_secret',
            'api_endpoint': 'production_singapore',
            'key': 'test_access_token',
            'refresh_token': 'test_refresh_token',
            'access_token_expiration_date': future_exp,
            'shop_id': '998877',
            'shop_name': 'Test Shopee Store',
        })

    def test_pickup_done_time_is_requested(self):
        self.assertIn('pickup_done_time', const.ORDER_OPTIONAL_FIELDS.split(','))

    def test_fetch_order_list_default_params_unchanged(self):
        with patch.object(ShopeeAPIClient, '_shopee_request',
                          return_value={'order_list': [{'order_sn': 'A'}], 'more': False}) as req:
            self.assertEqual(self.client._fetch_order_list(1, 2), (['A'], '', False))
        params = req.call_args.kwargs['params']
        self.assertEqual(params['time_range_field'], 'update_time')
        self.assertNotIn('order_status', params)

    def test_fetch_order_list_create_time_and_status(self):
        with patch.object(ShopeeAPIClient, '_shopee_request',
                          return_value={'order_list': [], 'more': False}) as req:
            self.client._fetch_order_list(1, 2, time_range_field='create_time', order_status='PROCESSED')
        params = req.call_args.kwargs['params']
        self.assertEqual(params['time_range_field'], 'create_time')
        self.assertEqual(params['order_status'], 'PROCESSED')
