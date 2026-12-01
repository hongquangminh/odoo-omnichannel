# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access
"""Wallet model tests."""
from ..const import T_FSF
from .common import RELEASE_TS, ShopeeWalletCase


class TestWalletModels(ShopeeWalletCase):

    def test_one_sync_state_per_integration(self):
        self.assertEqual(self.shopee_store._shopee_wallet_state(), self.shopee_store._shopee_wallet_state())
        self.assertTrue(self.wallet_state._lock())

    def test_type_account_falls_back_to_clearing(self):
        self.assertEqual(self.shopee_store._shopee_wallet_type_account(T_FSF), self.clearing)
        self.env['omni.shopee.wallet.account.map'].create({
            'store_id': self.shopee_store.id, 'transaction_type': T_FSF, 'account_id': self.adjust.id,
        })
        self.assertEqual(self.shopee_store._shopee_wallet_type_account(T_FSF), self.adjust)

    def test_start_utc(self):
        self.assertEqual(self.shopee_store._shopee_wallet_start_utc(), self.utc(1788195600))
        self.assertGreater(RELEASE_TS, 1788195600)
