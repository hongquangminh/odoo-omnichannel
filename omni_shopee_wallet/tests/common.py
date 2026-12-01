# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=invalid-name,protected-access,too-many-instance-attributes,missing-function-docstring
"""Shared synthetic fixtures for Shopee wallet tests."""

import copy
from datetime import datetime, timezone

from odoo.fields import Command
from odoo.tests.common import new_test_user

from odoo.addons.omni_shopee_payment.tests.common import (  # pylint: disable=import-error,no-name-in-module
    RELEASE_TS,
    ShopeePaymentCase,
)
from odoo.addons.omni_shopee_payment.tests.escrow_fixtures import (  # pylint: disable=import-error,no-name-in-module
    ESCROW_FIXTURES,
)

__all__ = ['RELEASE_TS', 'ShopeeWalletCase']


class ShopeeWalletCase(ShopeePaymentCase):
    """Payment foundation plus the wallet configuration required by this slice."""

    company_currency_xmlid = 'base.VND'
    _next_id = 990101000000000000

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company.tax_calculation_rounding_method = 'round_per_line'
        cls.company.partner_id.vat = '0300000002'
        default = cls.wallet.default_account_id
        (cls.wallet.inbound_payment_method_line_ids | cls.wallet.outbound_payment_method_line_ids).write({
            'payment_account_id': default.id,
        })
        cls.suspense = cls._make_account('SPSUS1', 'Shopee wallet suspense', 'asset_current', reconcile=True)
        cls.fee_account = cls._make_account('SPWFE1', 'Shopee withdrawal fee', 'expense')
        cls.bank = cls.env['account.journal'].create({
            'name': 'Shopee wallet bank', 'type': 'bank', 'code': 'SPBK1', 'company_id': cls.company.id,
        })
        if not cls.company.transfer_account_id:
            cls.company.transfer_account_id = cls._make_account(
                'SPLT1', 'Liquidity Transfer', 'asset_current', reconcile=True)
        cls.transfer = cls.company.transfer_account_id
        cls.shopee_store.write({
            'shopee_wallet_start_date': '2026-09-01',
            'shopee_wallet_suspense_account_id': cls.suspense.id,
            'shopee_wallet_bank_journal_id': cls.bank.id,
        })
        cls.manager_plain = cls.manager
        cls.cron_operator = new_test_user(
            cls.env, login='wallet_cron_operator',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)],
        )
        matches = {}
        for original, detail in ESCROW_FIXTURES.items():
            amount = detail['order_income'].get('escrow_amount_after_adjustment')
            if amount in (267123, 84333):
                matches.setdefault(amount, []).append(original)
        assert all(len(matches[amount]) == 1 for amount in (267123, 84333))
        cls._escrow_original_by_alias = {
            f'990101ESCR000{index}': matches[amount][0]
            for index, amount in enumerate((267123, 84333), start=1)
        }
        cls._escrow_alias_by_amount = dict(zip((267123, 84333), cls._escrow_original_by_alias))

    @property
    def Tx(self):
        """Resolve the transaction model only after Task 4 installs it."""
        return self.env['omni.shopee.wallet.transaction']

    @property
    def wallet_state(self):
        return self.shopee_store._shopee_wallet_state()

    def cron_env(self):
        return self.env['omni.store'].with_user(self.cron_operator)

    def escrow_alias(self, amount):
        return self._escrow_alias_by_amount[amount]

    def fixture(self, order_sn):
        original = self._escrow_original_by_alias.get(order_sn, order_sn)
        detail = copy.deepcopy(super().fixture(original))
        if original != order_sn:
            detail['order_sn'] = order_sn
        return detail

    def invoice_amount(self, order_sn):
        return super().invoice_amount(self._escrow_original_by_alias.get(order_sn, order_sn))

    def enable_sync(self):
        self.shopee_store.shopee_wallet_sync_enabled = True

    def init_opening(self, balance=0.0):
        self.wallet_state.sudo().write({
            'opening_balance': balance,
            'opening_set': True,
            'last_create_time': datetime(2026, 9, 1),
        })

    def assertBlocked(self, needle):
        with self.assertRaisesRegex(Exception, needle):
            self.enable_sync()

    @staticmethod
    def utc(timestamp):
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).replace(tzinfo=None)
