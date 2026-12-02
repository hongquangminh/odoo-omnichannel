# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,missing-class-docstring,missing-function-docstring,invalid-name
# pylint: disable=c-extension-no-member,expression-not-assigned,import-error,no-name-in-module
"""Overview kanban: the count of escrows that need review."""
from lxml import etree

from odoo.exceptions import AccessError
from odoo.fields import Command
from odoo.tests.common import new_test_user

from .common import ShopeePaymentCase


class TestPaymentStoreOverview(ShopeePaymentCase):

    def _escrow(self, order_sn, state):
        return self.env['omni.shopee.escrow'].sudo().create({
            'store_id': self.shopee_store.id, 'order_sn': order_sn, 'state': state})

    def test_counts_only_escrows_to_review_of_the_store(self):
        self._escrow('OV1', 'to_review')
        self._escrow('OV2', 'to_review')
        self._escrow('OV3', 'pending')
        self.env['omni.shopee.escrow'].sudo().create({
            'store_id': self.foreign_store.id, 'order_sn': 'OV4', 'state': 'to_review'})
        self.assertEqual(self.shopee_store.with_user(self.accountant).escrow_review_count, 2)
        self.assertEqual(self.foreign_store.with_user(self.accountant).escrow_review_count, 0)

    def test_action_opens_the_escrows_to_review_of_the_store(self):
        escrow = self._escrow('OV1', 'to_review')
        self._escrow('OV2', 'ready')
        action = self.shopee_store.action_omni_open_escrow_review()
        self.assertEqual(self.env['omni.shopee.escrow'].search(action['domain']), escrow)

    def test_counter_is_hidden_from_a_user_without_accounting_rights(self):
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.user_a).escrow_review_count  # pylint: disable=pointless-statement

    def _pages(self, user):
        arch = etree.fromstring(self.env['omni.store'].with_user(user).get_view(view_type='form')['arch'])
        return arch, [page.get('name') for page in arch.xpath('//notebook/page')]

    def test_tab_comes_after_the_orders_tab_for_a_manager_only(self):
        _arch, pages = self._pages(self.manager_a)
        self.assertEqual(pages.index('shopee_payment'), pages.index('shopee_orders') + 1)
        _arch, pages = self._pages(self.user_a)
        self.assertNotIn('shopee_payment', pages)

    def test_tab_stays_within_its_field_budget(self):
        arch, _pages = self._pages(self.manager_a)
        count = len(arch.xpath("//notebook/page[@name='shopee_payment']//field[not(ancestor::list)]"))
        self.assertLessEqual(count, 20)

    def test_counter_is_seen_by_an_accounting_manager_who_is_also_an_omnichannel_manager(self):
        """Odoo 20: Accounting Administrator does not imply Accountant, so both groups must open the counter."""
        self._escrow('OVM1', 'to_review')
        user = new_test_user(
            self.env, login='ov_payment_acc_mgr', groups='account.group_account_manager,omni_core.group_omni_manager',
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)])
        self.assertFalse(user.has_group('account.group_account_user'))
        store = self.shopee_store.with_user(user)
        self.assertEqual(store.escrow_review_count, 1)
        self.assertEqual(store.action_omni_open_escrow_review()['res_model'].startswith('omni.shopee'), True)
        arch = self.env['omni.store'].with_user(user).get_view(view_type='kanban')['arch']
        self.assertTrue(etree.fromstring(arch).xpath("//a[@name='action_omni_open_escrow_review']"))
        menu = self.env.ref('omni_shopee_payment.menu_shopee_escrow')
        self.assertIn(menu.id, self.env['ir.ui.menu'].with_user(user)._visible_menu_ids(False))
