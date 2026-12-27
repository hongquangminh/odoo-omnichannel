# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-function-docstring
"""Activation guards run on Community too, with an optional Enterprise model double."""
from contextlib import contextmanager
from unittest.mock import Mock, patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


@contextmanager
def enterprise_shops(env, identifiers=(12345, 54321)):
    """Expose only the optional model; keep real ORM operations for everything else."""
    environment = type(env)
    contains = environment.__contains__
    getitem = environment.__getitem__
    shops = Mock()
    shops.sudo.return_value = shops
    shops.search_read.return_value = [{'shop_identifier': identifier} for identifier in identifiers]
    with patch.object(environment, '__contains__',
                      lambda self, name: name == 'shopee.shop' or contains(self, name)), \
            patch.object(environment, '__getitem__',
                         lambda self, name: shops if name == 'shopee.shop' else getitem(self, name)):
        yield shops


@tagged('post_install', '-at_install', 'omni_i18n')
class TestDualShopeeSync(TransactionCase):
    """Block activation and rebinding without making sale_shopee a dependency."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.store = cls.env['omni.store'].create({
            'name': 'Dual Sync Guard', 'channel': 'shopee', 'shopee_shop_id': '12345',
        })

    def test_activation_without_enterprise_model(self):
        if 'shopee.shop' in self.env:
            self.skipTest('Community-only branch; optional model is installed')
        self.store.action_omni_activate()
        self.assertEqual(self.store.state, 'active')

    def test_active_enterprise_shop_blocks_activation(self):
        with enterprise_shops(self.env) as shops:
            with self.assertRaises(UserError), self.env.cr.savepoint():
                self.store.action_omni_activate()
            self.assertEqual(self.store.state, 'draft')
            shops.sudo.assert_called_once_with()
            shops.search_read.assert_called_once_with([
                ('shop_identifier', 'in', [12345]), ('active', '=', True),
            ], fields=['shop_identifier'])

    def test_no_active_matching_shop_allows_activation(self):
        # No company/status restriction: an active record must block even if its
        # current Shopee status is inactive/error or its company is inaccessible.
        with enterprise_shops(self.env, identifiers=()) as shops:
            self.store.action_omni_activate()
            self.assertEqual(self.store.state, 'active')
            shops.search_read.assert_called_once_with([
                ('shop_identifier', 'in', [12345]), ('active', '=', True),
            ], fields=['shop_identifier'])

    def test_non_shopee_store_is_not_blocked(self):
        with enterprise_shops(self.env) as shops:
            self.store.channel = 'none'
            self.store.action_omni_activate()
            self.assertEqual(self.store.state, 'active')
            shops.sudo.assert_not_called()

    def test_draft_and_deactivation_are_not_blocked(self):
        self.store.action_omni_activate()
        with enterprise_shops(self.env) as shops:
            self.store.action_omni_deactivate()
            self.store.state = 'draft'
            self.store.shopee_shop_id = '54321'
            self.assertEqual(self.store.state, 'draft')
            shops.sudo.assert_not_called()

    def test_direct_state_write_cannot_bypass_guard(self):
        with enterprise_shops(self.env):
            with self.assertRaises(UserError), self.env.cr.savepoint():
                self.store.write({'state': 'active'})
        self.assertEqual(self.store.state, 'draft')

    def test_create_active_store_cannot_bypass_guard(self):
        with enterprise_shops(self.env):
            with self.assertRaises(UserError), self.env.cr.savepoint():
                self.env['omni.store'].create({
                    'name': 'Active Duplicate', 'channel': 'shopee',
                    'shopee_shop_id': '54321', 'state': 'active',
                })
        self.assertFalse(self.env['omni.store'].search([('name', '=', 'Active Duplicate')]))

    def test_active_store_rebinding_is_blocked(self):
        self.store.action_omni_activate()
        with enterprise_shops(self.env) as shops:
            with self.assertRaises(UserError), self.env.cr.savepoint():
                self.store.shopee_shop_id = '054321'
            shops.search_read.assert_called_once_with([
                ('shop_identifier', 'in', [54321]), ('active', '=', True),
            ], fields=['shop_identifier'])
        self.assertEqual(self.store.shopee_shop_id, '12345')

    def test_switching_active_channel_is_blocked(self):
        self.store.write({'channel': 'none', 'state': 'active'})
        with enterprise_shops(self.env):
            with self.assertRaises(UserError), self.env.cr.savepoint():
                self.store.channel = 'shopee'
        self.assertEqual(self.store.channel, 'none')

    def test_batch_checks_active_shops_once_in_store_order(self):
        others = self.env['omni.store'].create([
            {'name': 'First conflict', 'channel': 'shopee', 'shopee_shop_id': '054321'},
            {'name': 'Second conflict', 'channel': 'shopee', 'shopee_shop_id': '67890'},
        ])
        stores = self.store | others
        with enterprise_shops(self.env, identifiers=(67890, 54321)) as shops:
            with self.assertRaisesRegex(UserError, '054321'), self.env.cr.savepoint():
                stores.write({'state': 'active'})
            shops.search_read.assert_called_once_with([
                ('shop_identifier', 'in', [12345, 54321, 67890]), ('active', '=', True),
            ], fields=['shop_identifier'])
        self.assertEqual(stores.mapped('state'), ['draft'] * 3)

    def test_batch_activation_rolls_back_every_store(self):
        other = self.env['omni.store'].create({'name': 'Other Store', 'channel': 'none'})
        with enterprise_shops(self.env):
            with self.assertRaises(UserError), self.env.cr.savepoint():
                (other | self.store).write({'state': 'active'})
        self.assertEqual((other.state, self.store.state), ('draft', 'draft'))

    def test_missing_or_non_numeric_id_has_no_enterprise_match(self):
        with enterprise_shops(self.env) as shops:
            for shop_id in (False, 'not-a-numeric-id'):
                self.store.write({'shopee_shop_id': shop_id, 'state': 'active'})
                self.assertEqual(self.store.state, 'active')
            shops.sudo.assert_not_called()

    def test_conflict_message_in_vietnamese(self):
        self.env['res.lang']._activate_lang('vi_VN')
        self.env['ir.module.module']._load_module_terms(['omni_shopee'], ['vi_VN'], overwrite=True)
        with enterprise_shops(self.env):
            with self.assertRaises(UserError) as caught, self.env.cr.savepoint():
                self.store.with_context(lang='vi_VN').action_omni_activate()
        self.assertEqual(str(caught.exception),
                         'Không thể kích hoạt đồng bộ Shopee: shop 12345 đang được sale_shopee đồng bộ. '
                         'Hãy lưu trữ shop trong sale_shopee trước khi kích hoạt omni_shopee.')
