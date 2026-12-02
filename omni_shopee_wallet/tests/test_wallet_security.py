# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,too-many-public-methods
# pylint: disable=import-error,no-name-in-module
"""Access matrix, company isolation and refused actions of the Shopee wallet (Slice 3B Task 9)."""

from datetime import date

from odoo.exceptions import AccessError
from odoo.fields import Command
from odoo.tests.common import new_test_user

from ..const import T_FSF
from .common import ShopeeWalletCase

NONE = (False,) * 4
READ = (True, False, False, False)
CRUD = (True,) * 4
LOCK = 'omni.shopee.wallet.order.lock'
DIRTY = 'omni.shopee.wallet.dirty.date'
WIZARD = 'omni.shopee.wallet.reason.wizard'
MODELS = ('omni.shopee.wallet.sync.state', 'omni.shopee.wallet.account.map', 'omni.shopee.wallet.transaction',
          'omni.shopee.wallet.booking', 'omni.shopee.wallet.balance.check', LOCK, DIRTY, WIZARD)


class TestWalletSecurity(ShopeeWalletCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.omni_user = new_test_user(
            cls.env, login='wallet_omni_only', groups='omni_core.group_omni_user',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])
        cls.salesman = new_test_user(
            cls.env, login='wallet_salesman', groups='sales_team.group_sale_salesman',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])
        cls.plain = new_test_user(
            cls.env, login='wallet_plain', groups='base.group_user',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])

    def _rights(self, user, model):
        return tuple(self.env[model].with_user(user).has_access(mode) for mode in ('read', 'write', 'create', 'unlink'))

    def _review_tx(self, amount=-1):
        tx = self.make_tx(T_FSF, amount)
        tx._to_review('config', 'x')
        return tx

    def test_access_matrix(self):
        """Every wallet model and the wizard, for each kind of user; nothing is granted by the model alone."""
        expected = {
            'omni.shopee.wallet.sync.state': {'accountant': READ, 'manager': READ},
            'omni.shopee.wallet.account.map': {'accountant': READ, 'manager': CRUD},
            'omni.shopee.wallet.transaction': {'accountant': READ, 'manager': READ, 'salesman': READ},
            'omni.shopee.wallet.booking': {'accountant': READ, 'manager': READ},
            'omni.shopee.wallet.balance.check': {'accountant': READ, 'manager': READ},
            LOCK: {'manager': READ},
            DIRTY: {'manager': READ},
            WIZARD: {'accountant': CRUD, 'manager': CRUD},
        }
        users = {'accountant': self.accountant, 'manager': self.manager, 'salesman': self.salesman,
                 'billing': self.billing, 'omni_user': self.omni_user, 'plain': self.plain}
        self.assertEqual(set(expected), set(MODELS))
        for model, per_user in expected.items():
            for name, user in users.items():
                with self.subTest(model=model, user=name):
                    self.assertEqual(self._rights(user, model), per_user.get(name, NONE))

    def test_the_record_rule_hides_other_companies_for_every_model(self):
        store_b = self.foreign_store
        self.init_opening(0)
        tx = self.make_tx(T_FSF, -2)
        tx._process_one()
        self.assertTrue(tx.booking_id)
        account_map = self.env['omni.shopee.wallet.account.map'].create({
            'store_id': self.shopee_store.id, 'transaction_type': T_FSF, 'account_id': self.fee_account.id})
        check_model = self.env['omni.shopee.wallet.balance.check']
        check_model._recompute(self.shopee_store, date(2026, 10, 2), date(2026, 10, 2))
        own_check = check_model.search([('store_id', '=', self.shopee_store.id)], limit=1)
        lock = self.env[LOCK].sudo().create({
            'store_id': self.shopee_store.id, 'order_sn': '990101SECLOCK1'})
        dirty = self.env[DIRTY].sudo().create({'store_id': self.shopee_store.id, 'date': '2026-10-02'})
        wizard = self.env[WIZARD].with_user(self.accountant).create({
            'wallet_tx_id': self._review_tx(-3).id, 'action': 'manual', 'reason': 'x'})
        records = {
            'omni.shopee.wallet.sync.state': (self.wallet_state, self.accountant_b),
            'omni.shopee.wallet.account.map': (account_map, self.accountant_b),
            'omni.shopee.wallet.transaction': (tx, self.accountant_b),
            'omni.shopee.wallet.booking': (tx.booking_id, self.accountant_b),
            'omni.shopee.wallet.balance.check': (own_check, self.accountant_b),
            # the models whose ACL reads only for a manager: a manager of company B, so that only the record rule
            # can be what hides the row (with an accountant the missing ACL would hide it on its own)
            LOCK: (lock, self.acc_manager_b),
            DIRTY: (dirty, self.acc_manager_b),
            # a wizard has no company: its rule keeps it to the user who opened it (Odoo does not do that alone)
            WIZARD: (wizard, self.accountant_b),
        }
        self.assertEqual(set(records), set(MODELS))
        for model, (record, user) in records.items():
            with self.subTest(model=model):
                self.assertTrue(record, f'fixture: no {model} record')
                self.assert_company_isolated(record, user=user)
        # the counter-proof: the same manager of company B does read a row of its own company, so the rule is
        # the only thing that hid the others
        own_lock = self.env[LOCK].sudo().create({'store_id': store_b.id, 'order_sn': '990101SECLOCK2'})
        own_dirty = self.env[DIRTY].sudo().create({'store_id': store_b.id, 'date': '2026-10-02'})
        for record in (own_lock, own_dirty):
            with self.subTest(own=record._name):
                self.assertEqual(record.with_user(self.acc_manager_b).read(['store_id'])[0]['store_id'][0], store_b.id)
        self.assertNotIn(lock.id, self.env[LOCK].with_user(self.acc_manager_b).search([]).ids)
        self.assertNotIn(dirty.id, self.env[DIRTY].with_user(self.acc_manager_b).search([]).ids)

    def test_actions_refuse_users_without_the_group(self):
        tx = self._review_tx(-4)
        state = self.wallet_state
        check = self.env['omni.shopee.wallet.balance.check']
        check._recompute(self.shopee_store, date(2026, 10, 2), date(2026, 10, 2))
        check = check.search([('store_id', '=', self.shopee_store.id)], limit=1)
        wizard_vals = {'wallet_tx_id': tx.id, 'reason': 'x'}
        accountant_actions = (
            ('action_book_suspense', lambda rec: rec.action_book_suspense()),
            ('action_retry', lambda rec: rec.action_retry()),
            ('action_bulk_retry', lambda rec: rec.with_context(shopee_wallet_bulk_retry=True).action_retry()),
            ('action_mark_manual', lambda rec: rec.action_mark_manual('x')),
        )
        manager_actions = (
            ('action_close_credit_note_with_difference', lambda rec: rec.action_close_credit_note_with_difference()),
            ('action_cancel_booking', lambda rec: rec.action_cancel_booking('x')),
            ('action_reopen', lambda rec: rec.action_reopen()),
        )
        state_actions = (
            ('action_reset_opening', lambda rec: rec.action_reset_opening()),
            ('action_open_accept_break', lambda rec: rec.action_open_accept_break()),
            ('action_accept_break', lambda rec: rec.action_accept_break('x')),
        )
        drill_downs = (('action_open_unprocessed', None), ('action_open_orphans', None), ('action_open_timing', None))
        # users who must be refused every action: no accounting group at all, an Omnichannel user among them
        for user in (self.billing, self.omni_user, self.plain, self.salesman):
            for name, call in accountant_actions + manager_actions:
                with self.subTest(user=user.login, action=name), self.assertRaises(AccessError):
                    call(tx.with_user(user))
            for name, call in state_actions:
                with self.subTest(user=user.login, action=name), self.assertRaises(AccessError):
                    call(state.with_user(user))
            for name, _call in drill_downs:
                with self.subTest(user=user.login, action=name), self.assertRaises(AccessError):
                    getattr(check.with_user(user), name)()
            for action in ('manual', 'cancel_booking', 'accept_break'):
                with self.subTest(user=user.login, wizard=action), self.assertRaises(AccessError):
                    self.env[WIZARD].with_user(user).create({**wizard_vals, 'action': action})
        # an accountant may not use what is reserved to the managers
        for name, call in manager_actions:
            with self.subTest(user='accountant', action=name), self.assertRaises(AccessError):
                call(tx.with_user(self.accountant))
        for name, call in state_actions:
            with self.subTest(user='accountant', action=name), self.assertRaises(AccessError):
                call(state.with_user(self.accountant))
        for action in ('cancel_booking', 'accept_break'):
            with self.subTest(user='accountant', wizard=action), self.assertRaises(AccessError):
                self.env[WIZARD].with_user(self.accountant).create({
                    **wizard_vals, 'state_id': state.id, 'action': action}).action_confirm()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'config'))
        self.assertTrue(self.wallet_state.exists())
