# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,missing-class-docstring,missing-function-docstring,invalid-name
# pylint: disable=c-extension-no-member,expression-not-assigned,import-error,no-name-in-module
"""Overview kanban: the Shopee authorization badge and the held-import counter."""
from types import SimpleNamespace
from unittest.mock import patch

from lxml import etree

from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests.common import tagged

from odoo.addons.omni_core.tests.common import OmniCase


@tagged('post_install', '-at_install')
class TestShopeeStoreOverview(OmniCase):

    def setUp(self):
        super().setUp()
        self.shop = self.env['omni.store'].create({
            'name': 'Overview Shopee', 'channel': 'shopee', 'company_id': self.company.id,
            'shopee_shop_id': 'overview-1'})
        self.hold = self.env['omni.shopee.import.hold']

    def _hold(self, run_id, state):
        return self.hold.sudo().create({
            'store_id': self.shop.id, 'run_id': run_id, 't0': 1, 'time_from': 1, 'state': state})

    def test_held_counter_counts_only_held_runs(self):
        self._hold('a', 'held')
        self._hold('b', 'scanning')
        self._hold('c', 'resolved')
        self.assertEqual(self.shop.with_user(self.manager_a).shopee_held_count, 1)

    def test_held_counter_opens_the_same_records(self):
        held = self._hold('a', 'held')
        action = self.shop.action_omni_open_held_imports()
        self.assertEqual(action['res_model'], 'omni.shopee.import.hold')
        self.assertEqual(self.hold.search(action['domain'] + [('state', '=', 'held')]), held)

    def test_held_counter_is_hidden_from_a_user_who_is_not_a_manager(self):
        self._hold('a', 'held')
        with self.assertRaises(AccessError):
            self.shop.with_user(self.user_a).shopee_held_count  # pylint: disable=pointless-statement

    def test_kanban_shows_the_auth_badge_and_the_counter_to_a_manager_only(self):
        manager_arch = etree.fromstring(
            self.env['omni.store'].with_user(self.manager_a).get_view(view_type='kanban')['arch'])
        user_arch = etree.fromstring(
            self.env['omni.store'].with_user(self.user_a).get_view(view_type='kanban')['arch'])
        self.assertTrue(manager_arch.xpath("//field[@name='shopee_auth_state']"))
        self.assertTrue(manager_arch.xpath("//field[@name='shopee_held_count']"))
        self.assertTrue(user_arch.xpath("//field[@name='shopee_auth_state']"))
        self.assertFalse(user_arch.xpath("//field[@name='shopee_held_count']"))

    def _form_pages(self, user):
        arch = etree.fromstring(self.env['omni.store'].with_user(user).get_view(view_type='form')['arch'])
        return arch, [page.get('name') for page in arch.xpath('//notebook/page')]

    def test_form_tabs_follow_the_design_order(self):
        _arch, pages = self._form_pages(self.manager_a)
        self.assertEqual(pages[:5], ['products', 'inventory', 'checkpoints', 'shopee_connection', 'shopee_orders'])

    def test_connection_view_only_offers_uat_and_legacy_credentials_to_managers_in_debug(self):
        debug_group = self.env.ref("base.group_no_one")
        (self.manager_a | self.user_a).write({"group_ids": [Command.link(debug_group.id)]})
        names = ('shopee_partner_key', 'shopee_push_partner_key', 'shopee_partner_id', 'shopee_endpoint')
        button = "//page[@name='shopee_connection']//button[@name='action_shopee_paste_token']"
        legacy = "//group[@name='shopee_legacy_credentials']"
        manager_arch, _pages = self._form_pages(self.manager_a)
        self.assertFalse(manager_arch.xpath(button + "[not(@invisible='1')]"))
        self.assertFalse(manager_arch.xpath(legacy + "[not(@invisible='1')]"))
        with patch('odoo.addons.base.models.res_users.request', SimpleNamespace(session=SimpleNamespace(debug='1'))):
            self.assertTrue(self.user_a.has_group('base.group_no_one'))
            self.assertFalse(self.user_a.has_group('omni_core.group_omni_manager'))
            manager_arch, _pages = self._form_pages(self.manager_a)
            user_arch, _pages = self._form_pages(self.user_a)
        self.assertTrue(manager_arch.xpath(legacy + "[not(@invisible='1')]"))
        self.assertFalse(user_arch.xpath(legacy))
        raw_arch = etree.fromstring(self.env.ref('omni_shopee.view_omni_store_form_shopee').arch_db)
        manager_ancestor = "ancestor::*[@groups='omni_core.group_omni_manager']"
        for path in (button, legacy):
            self.assertEqual(len(raw_arch.xpath(path + f"[@groups='base.group_no_one'][{manager_ancestor}]")), 1)
        self.assertTrue(manager_arch.xpath(button + "[@invisible=\"channel != 'shopee'\"]"))
        self.assertFalse(user_arch.xpath(button))
        self.assertTrue(manager_arch.xpath("//field[@name='channel_account_id']"))
        self.assertFalse(user_arch.xpath("//field[@name='channel_account_id']"))
        self.assertTrue(user_arch.xpath("//field[@name='channel_account_display_name']"))
        self.assertFalse(manager_arch.xpath("//field[@name='channel_account_display_name']"))
        for name in names:
            path = f"//group[@name='shopee_legacy_credentials']//field[@name='{name}'][@readonly='1']"
            self.assertTrue(manager_arch.xpath(path), name)
            self.assertFalse(user_arch.xpath(f"//field[@name='{name}']"), name)

    def test_the_orders_tab_is_hidden_from_a_user_who_is_not_a_manager(self):
        _arch, pages = self._form_pages(self.user_a)
        self.assertEqual(pages[:4], ['products', 'inventory', 'checkpoints', 'shopee_connection'])
        self.assertNotIn('shopee_orders', pages)

    def test_no_tab_has_more_than_fifteen_fields(self):
        arch, _pages = self._form_pages(self.manager_a)
        for name in ('products', 'inventory', 'checkpoints', 'shopee_connection', 'shopee_orders'):
            count = len(arch.xpath(f"//notebook/page[@name='{name}']//field[not(ancestor::list)]"))
            self.assertLessEqual(count, 15, name)
