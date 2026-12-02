# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,import-error,no-name-in-module
"""Overview kanban: the Shopee authorization badge and the held-import counter."""
from lxml import etree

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
