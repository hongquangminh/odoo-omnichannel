# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,missing-class-docstring,missing-function-docstring
"""Overview kanban: the count of escrows that need review."""
from odoo.exceptions import AccessError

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
