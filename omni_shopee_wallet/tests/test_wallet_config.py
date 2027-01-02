# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access
"""Wallet store configuration tests."""
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command

from .common import ShopeeWalletCase


class TestWalletConfig(ShopeeWalletCase):

    def _other_currency(self):
        return self.env.ref('base.USD')

    def test_enable_with_spec_config(self):
        self.enable_sync()
        self.assertEqual(self.shopee_store._shopee_wallet_config_missing(), [])

    def test_method_line_on_other_account_blocks(self):
        self.wallet.inbound_payment_method_line_ids[:1].payment_account_id = self.outstanding
        self.assertBlocked('default account')

    def test_journal_currency_must_be_wallet_currency(self):
        self.wallet.currency_id = self._other_currency()
        self.assertBlocked('currency')

    def test_start_before_escrow_start_blocks(self):
        self.shopee_store.shopee_wallet_start_date = '2026-08-01'
        self.assertBlocked('cannot be earlier')

    def test_payment_through_old_outstanding_account_blocks(self):
        lines = self.wallet.inbound_payment_method_line_ids | self.wallet.outbound_payment_method_line_ids
        lines.payment_account_id = self.outstanding
        order_sn = self.escrow_alias(278080)
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(order)
        self.sync(order_sn)
        lines.payment_account_id = self.wallet.default_account_id
        self.assertBlocked('then cancel and repost those payments')
        self.env['res.lang']._activate_lang('vi_VN')
        problems = self.shopee_store.with_context(lang='vi_VN')._shopee_wallet_enable_errors()
        self.assertEqual(len(problems), 1)
        self.assertIn('hủy và hạch toán lại', problems[0])
        self.shopee_store.shopee_wallet_start_date = '2026-10-03'
        self.enable_sync()

    def test_transfer_account_required(self):
        self.company.transfer_account_id = False
        self.assertBlocked('Liquidity Transfer')

    def test_suspense_and_fee_accounts_required(self):
        self.shopee_store.shopee_wallet_suspense_account_id = False
        self.assertBlocked('suspense account')
        self.shopee_store.shopee_wallet_suspense_account_id = self.suspense
        self.shopee_store.shopee_wallet_withdrawal_fee_enabled = True
        self.assertBlocked('withdrawal fee account')

    def test_preflight_sees_journal_edit_after_enable(self):
        self.enable_sync()
        self.wallet.outbound_payment_method_line_ids[:1].payment_account_id = self.outstanding
        self.assertTrue(self.shopee_store._shopee_wallet_config_missing())

    def test_journal_without_payment_method_lines_is_a_missing_configuration_and_sends_to_config(self):
        """SA7-L3 / FC6-01: the journal needs an incoming and an outgoing payment method line; removing one after
        the sync was enabled must put the next booking under review ``config``, not ``other``."""
        self.enable_sync()
        self.assertFalse(self.shopee_store._shopee_wallet_config_missing())
        for kind in ('inbound', 'outbound'):
            with self.subTest(kind=kind), self.env.cr.savepoint():
                lines = self.wallet[f'{kind}_payment_method_line_ids']
                self.assertTrue(lines)
                lines.unlink()
                missing = self.shopee_store._shopee_wallet_config_missing()
                self.assertTrue(any(kind in problem.lower() or 'payment method' in problem.lower()
                                    for problem in missing), missing)
                tx = self.make_tx('WITHDRAWAL_CREATED', -1000, withdrawal_id=990101901)
                tx._process_one()
                self.assertEqual((tx.state, tx.review_kind), ('to_review', 'config'))
                self.assertFalse(tx.booking_ids)

    def test_start_date_locked_once_opening_set(self):
        self.init_opening(500.0)
        with self.assertRaises(UserError):
            self.shopee_store.shopee_wallet_start_date = '2026-09-15'

    def test_settings_work_for_accountant_without_omnichannel(self):
        self.env['omni.shopee.wallet.account.map'].create({
            'store_id': self.shopee_store.id,
            'transaction_type': 'FSF_COST_PASSING_DEDUCT',
            'account_id': self.adjust.id,
        })
        store = self.shopee_store.with_user(self.accountant)
        settings = store._shopee_wallet_settings()
        self.assertEqual(settings['suspense_account'], self.suspense)
        self.assertEqual(settings['transfer_account'], self.transfer)
        self.assertEqual(settings['type_accounts'].account_id, self.adjust)
        with self.assertRaises(AccessError):
            store.read(['name'])

    def test_settings_refuse_store_of_other_company(self):
        with self.assertRaises(AccessError):
            self.foreign_store.with_user(self.accountant)._shopee_wallet_settings()

    def test_config_missing_and_state_work_for_a_manager_without_store_read(self):
        store = self.shopee_store.with_user(self.manager_plain)
        with self.assertRaises(AccessError):
            store.read(['name'])
        self.assertEqual(store._shopee_wallet_config_missing(), [])
        state = store._shopee_wallet_state()
        self.assertFalse(state.env.su)
        self.assertEqual(state.env.uid, self.manager_plain.id)
        self.assertEqual(store._shopee_wallet_state(), state)

    def test_fixture_company_is_vnd(self):
        self.assertEqual(self.company.currency_id, self.env.ref('base.VND'))
        self.assertEqual(self.company.currency_id.rounding, 1)
        self.assertEqual(self.wallet.currency_id or self.company.currency_id, self.env.ref('base.VND'))
        self.assertEqual(self.company.tax_calculation_rounding_method, 'round_per_line')
        self.assertEqual(self.company.vat, '0300000002')

    def test_sync_state_and_account_map_are_company_isolated(self):
        state = self.shopee_store._shopee_wallet_state()
        account_map = self.env['omni.shopee.wallet.account.map'].create({
            'store_id': self.shopee_store.id,
            'transaction_type': 'FSF_COST_PASSING_DEDUCT',
            'account_id': self.adjust.id,
        })
        self.assert_company_isolated(state, user=self.accountant_b)
        self.assert_company_isolated(account_map, user=self.accountant_b)

    def test_account_map_refuses_account_of_another_company(self):
        foreign_account = self.env['account.account'].with_company(self.company_b).create({
            'name': 'Foreign wallet counterpart', 'code': 'FXW01', 'account_type': 'expense',
            'company_ids': [Command.set(self.company_b.ids)],
        })
        with self.assertRaisesRegex(ValidationError, 'does not belong to the store company'), \
                self.env.cr.savepoint():
            self.env['omni.shopee.wallet.account.map'].create({
                'store_id': self.shopee_store.id,
                'transaction_type': 'FSF_COST_PASSING_DEDUCT',
                'account_id': foreign_account.id,
            })
        account_map = self.env['omni.shopee.wallet.account.map'].create({
            'store_id': self.shopee_store.id,
            'transaction_type': 'FSF_COST_PASSING_DEDUCT',
            'account_id': self.adjust.id,
        })
        with self.assertRaisesRegex(ValidationError, 'does not belong to the store company'), \
                self.env.cr.savepoint():
            account_map.write({'account_id': foreign_account.id})
        self.assertEqual(account_map.account_id, self.adjust)


class TestWalletCurrencyUsd(ShopeeWalletCase):
    company_currency_xmlid = 'base.USD'

    def test_wallet_currency_is_always_vnd(self):
        self.assertNotEqual(self.company.currency_id, self.env.ref('base.VND'))
        self.assertEqual(self.shopee_store._shopee_wallet_currency(), self.env.ref('base.VND'))

    def test_wallet_is_vnd_whatever_the_company_currency(self):
        vnd = self.env.ref('base.VND')
        self.assertEqual(self.shopee_store._shopee_wallet_currency(), vnd)
        with self.assertRaisesRegex(UserError, 'VND'):
            self.shopee_store.shopee_wallet_sync_enabled = True
        self.wallet.currency_id = vnd
        self.enable_sync()
        tx = self.make_tx('FSF_COST_PASSING_DEDUCT', -41300)
        self.assertEqual(tx.currency_id, vnd)
