# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=missing-class-docstring,missing-function-docstring
"""Tests for Shopee store integration properties, auth action context, and language fallbacks."""

from odoo.tests.common import TransactionCase
from ..shopee_api import ShopeeAPIClient


class TestSaleIntegrationShopee(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Test Shopee Integration',
            'channel': 'shopee',
        })

    def test_integration_properties(self):
        self.assertEqual(self.integration.channel, 'shopee')
        self.assertIs(self.integration._omni_adapter_class(), ShopeeAPIClient)

    def test_auth_action_context(self):
        self.integration.shopee_partner_id = '555666'
        self.integration.shopee_partner_key = 'secret_key_777'
        self.integration.shopee_endpoint = 'production_singapore'

        action = self.integration.action_shopee_authorize()
        self.assertIn('context', action)
        ctx = action['context']
        self.assertEqual(ctx.get('default_store_id'), self.integration.id)
        # Ensure Partner Key and secret tokens NEVER leak into context
        self.assertFalse(any('key' in k.lower() for k in ctx))
        self.assertNotIn('default_partner_key', ctx)
        self.assertNotIn('partner_key', ctx)

    def test_auth_action_context_auto_suggests_from_existing_integration(self):
        self.integration.shopee_partner_id = '555666'
        self.integration.shopee_partner_key = 'secret_key_777'
        self.integration.shopee_endpoint = 'production_singapore'

        other_integration = self.env['omni.store'].create({
            'name': 'Shopee Store 2',
            'channel': 'shopee',
            'company_id': self.integration.company_id.id,
        })
        action = other_integration.action_shopee_authorize()
        self.assertIn('context', action)
        ctx = action['context']
        self.assertEqual(ctx.get('default_store_id'), other_integration.id)

        # Wizard default_get auto-suggests partner_id and endpoint from existing store in same company, but NEVER key
        defaults = self.env['omni.shopee.auth.wizard'].with_context(**ctx).default_get(
            ['partner_id', 'partner_key', 'api_endpoint', 'store_id']
        )
        self.assertEqual(defaults.get('partner_id'), '555666')
        self.assertEqual(defaults.get('api_endpoint'), 'production_singapore')
        self.assertFalse(defaults.get('partner_key'))

        # Also test with a source store configured on non-Singapore endpoint (production_china)
        self.integration.shopee_endpoint = 'production_china'
        defaults_china = self.env['omni.shopee.auth.wizard'].with_context(**ctx).default_get(
            ['partner_id', 'partner_key', 'api_endpoint', 'store_id']
        )
        self.assertEqual(defaults_china.get('partner_id'), '555666')
        self.assertEqual(defaults_china.get('api_endpoint'), 'production_china')
        self.assertFalse(defaults_china.get('partner_key'))

        # Also test with a source store on sandbox endpoint (test)
        self.integration.shopee_endpoint = 'test'
        defaults_test = self.env['omni.shopee.auth.wizard'].with_context(**ctx).default_get(
            ['partner_id', 'partner_key', 'api_endpoint', 'store_id']
        )
        self.assertEqual(defaults_test.get('partner_id'), '555666')
        self.assertEqual(defaults_test.get('api_endpoint'), 'test')
        self.assertFalse(defaults_test.get('partner_key'))

    def test_auth_action_ensure_one(self):
        other_integration = self.env['omni.store'].create({
            'name': 'Shopee Store 3',
            'channel': 'shopee',
        })
        multi = self.integration | other_integration
        with self.assertRaises(ValueError):
            multi.action_shopee_authorize()

    def test_shopee_language_fallbacks(self):
        # 1. When lang_id is unset, _omni_get_lang falls back to active lang
        self.integration.lang_id = False
        shop_lang = self.integration._omni_get_lang()
        self.assertTrue(shop_lang.active)

        # 2. get_integration_lang_code returns code without raising UserError
        lang_code = self.integration.get_integration_lang_code()
        self.assertEqual(lang_code, shop_lang.code)

        # 3. When lang_id is explicitly set
        en_lang = self.env['res.lang'].search([('code', '=', 'en_US')], limit=1)
        if en_lang:
            self.integration.lang_id = en_lang
            self.assertEqual(self.integration._omni_get_lang(), en_lang)
            self.assertEqual(self.integration.get_integration_lang_code(), 'en_US')
