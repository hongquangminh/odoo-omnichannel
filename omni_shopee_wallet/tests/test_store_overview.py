# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,missing-class-docstring,missing-function-docstring,invalid-name
# pylint: disable=c-extension-no-member,expression-not-assigned,import-error,no-name-in-module
"""Overview kanban: the count of wallet transactions that need review."""
from lxml import etree

from odoo.exceptions import AccessError

from ..const import T_FSF
from ..wallet_normalizer import normalize_wallet_tx
from .common import ShopeeWalletCase


class TestWalletStoreOverview(ShopeeWalletCase):

    def _tx(self, state):
        item = normalize_wallet_tx(self.raw_tx(T_FSF, -1))
        tx = self.env['omni.shopee.wallet.transaction'].sudo().create(
            self.shopee_store._shopee_wallet_tx_vals(item, pre_start=True))
        tx.write({'state': state})
        return tx

    def test_counts_only_transactions_to_review(self):
        self._tx('to_review')
        self.assertEqual(self.shopee_store.with_user(self.accountant).wallet_review_count, 1)

    def test_action_opens_the_transactions_to_review_of_the_store(self):
        tx = self._tx('to_review')
        action = self.shopee_store.action_omni_open_wallet_review()
        self.assertEqual(self.env['omni.shopee.wallet.transaction'].search(action['domain']), tx)

    def test_counter_is_hidden_from_a_user_without_accounting_rights(self):
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.user_a).wallet_review_count  # pylint: disable=pointless-statement

    def _pages(self, user):
        arch = etree.fromstring(self.env['omni.store'].with_user(user).get_view(view_type='form')['arch'])
        return arch, [page.get('name') for page in arch.xpath('//notebook/page')]

    def test_tab_comes_after_the_payments_tab_for_a_manager_only(self):
        _arch, pages = self._pages(self.manager_a)
        self.assertGreater(pages.index('shopee_wallet'), pages.index('shopee_payment'))
        _arch, pages = self._pages(self.user_a)
        self.assertNotIn('shopee_wallet', pages)

    def test_tab_stays_within_its_field_budget(self):
        arch, _pages = self._pages(self.manager_a)
        count = len(arch.xpath("//notebook/page[@name='shopee_wallet']//field[not(ancestor::list)]"))
        self.assertLessEqual(count, 15)
