# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long
from odoo.exceptions import AccessError, ValidationError
from odoo.tests.common import new_test_user

from .common import ShopeePaymentCase


class TestEscrowModels(ShopeePaymentCase):

    def _escrow(self, integration, order_sn='X'):
        return self.env['omni.shopee.escrow'].create({
            'store_id': integration.id, 'order_sn': order_sn, 'currency_id': self.env.company.currency_id.id})

    def test_apply_detail_resolves_accounts(self):
        ams = self.env['account.account'].create({'name': 'AMS', 'code': 'SPAMS0', 'account_type': 'expense'})
        self.shopee_store.shopee_fee_account_ams_id = ams
        escrow = self._escrow(self.shopee_store)
        escrow._apply_escrow_detail(self.fixture('26092759CBNDT5'))
        by_type = {line.fee_type: line.account_id for line in escrow.line_ids}
        self.assertEqual(by_type['ams'], ams)
        self.assertEqual(by_type['commission'], self.clearing)
        self.assertEqual(escrow.fee_total, 105793 + 30974 + 30517 + 24170)
        self.assertEqual(escrow.raw_data['order_sn'], '26092759CBNDT5')
        escrow.activity_schedule('mail.mail_activity_data_todo', summary='x')  # mail.activity.mixin present
        self.assertTrue(escrow.activity_ids)

    def test_config_missing_and_wallet_constraint(self):
        self.assertEqual(self.shopee_store._shopee_payment_config_missing(), [])
        journal = self.env['account.journal'].create({'name': 'No outstanding', 'type': 'bank', 'code': 'SPNO'})
        journal.inbound_payment_method_line_ids.payment_account_id = False
        with self.assertRaises(ValidationError):
            self.shopee_store.shopee_wallet_journal_id = journal

    def test_config_must_be_same_company(self):
        other = self.company_b
        foreign_account = self.env['account.account'].with_company(other).create({
            'name': 'Foreign', 'code': 'SPFOR1', 'account_type': 'liability_payable', 'reconcile': True,
            'company_ids': [(6, 0, other.ids)]})
        with self.assertRaises(ValidationError):
            self.shopee_store.shopee_fee_clearing_account_id = foreign_account

    def test_fee_lines_follow_company_rule(self):
        other = self.company_b
        integration2 = self.env['omni.store'].create({
            'name': 'Shopee other company', 'channel': 'shopee', 'shopee_shop_id': 'other-payment',
            'company_id': other.id})
        escrow = self._escrow(integration2, 'OTHERCO')
        escrow._apply_escrow_detail(self.fixture('26092879W52MN8'))
        line = escrow.line_ids[0]
        user = new_test_user(self.env, login='sp_one_company', groups='account.group_account_user',
                             company_id=self.env.company.id, company_ids=[(6, 0, self.env.company.ids)])
        self.assertFalse(self.env['omni.shopee.escrow.line'].with_user(user).search([('id', '=', line.id)]))
        with self.assertRaises(AccessError):
            line.with_user(user).read(['amount'])
        with self.assertRaises(AccessError):
            escrow.with_user(user).read(['order_sn'])
