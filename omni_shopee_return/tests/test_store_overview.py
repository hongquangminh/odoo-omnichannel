# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,missing-class-docstring,missing-function-docstring
"""Overview kanban: the count of returns still waiting for their origin order."""
from odoo.exceptions import AccessError

from .common import ShopeeReturnCase


class TestReturnStoreOverview(ShopeeReturnCase):

    def test_counts_only_unresolved_returns_of_the_store(self):
        Pending = self.env['omni.shopee.order.skipped.return']
        Pending._shopee_remember(self.shopee_store, 'ORD1', 'RET1')
        Pending._shopee_remember(self.shopee_store, 'ORD2', 'RET2')
        Pending.search([('return_sn', '=', 'RET2')]).sudo().write({'processed_at': '2026-10-01 00:00:00'})
        self.assertEqual(self.shopee_store.with_user(self.manager_a).return_awaiting_count, 1)

    def test_action_opens_the_unresolved_returns_of_the_store(self):
        Pending = self.env['omni.shopee.order.skipped.return']
        Pending._shopee_remember(self.shopee_store, 'ORD1', 'RET1')
        action = self.shopee_store.action_omni_open_returns_awaiting()
        self.assertEqual(Pending.search(action['domain']).mapped('return_sn'), ['RET1'])

    def test_counter_is_hidden_from_a_user_without_accounting_or_manager_rights(self):
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.user_a).return_awaiting_count  # pylint: disable=pointless-statement
