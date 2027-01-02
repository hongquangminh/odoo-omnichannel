# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name
"""Record-level alerts: who is told, one open activity per record and key, who may close it."""
from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.fields import Command
from odoo.tests.common import new_test_user

from odoo.addons.omni_shopee import const as shopee_const  # pylint: disable=import-error,no-name-in-module

from ..const import ALERT_BREAK, ALERT_FORMAT, ALERT_STALLED, OVERLAP_SECONDS, T_FSF
from .common import WalletSyncCase

ALERT_LOGGER = 'odoo.addons.omni_shopee_wallet.models.omni_shopee_wallet_alert'


class TestWalletAlerts(WalletSyncCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.sales_a = new_test_user(
            cls.env, login='wallet_sales_a', groups='sales_team.group_sale_salesman',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])
        cls.sales_store = new_test_user(
            cls.env, login='wallet_sales_store', groups='sales_team.group_sale_salesman',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])
        cls.plain_user = new_test_user(
            cls.env, login='wallet_plain', groups='base.group_user',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])
        cls.portal = new_test_user(
            cls.env, login='wallet_portal', groups='base.group_portal',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])
        cls.cron_operator2 = new_test_user(
            cls.env, login='wallet_cron_operator2',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])
        cls.cron_ab = new_test_user(
            cls.env, login='wallet_cron_ab',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=cls.company.id, company_ids=[Command.set((cls.company | cls.company_b).ids)])
        cls.company_c = cls.env['res.company'].create({'name': 'Wallet alert company C'})
        cls.store_c = cls.env['omni.store'].create({
            'name': 'Wallet alert store C', 'channel': 'shopee', 'company_id': cls.company_c.id,
            'shopee_shop_id': 'alert-c',
        })

    @property
    def alert(self):
        return self.env['omni.shopee.wallet.alert']

    def state_of(self, store):
        return self.env['omni.shopee.wallet.sync.state'].sudo().create({'store_id': store.id})

    def tx_with_order(self, order_user=None):
        """A real ledger transaction linked to a real order whose salesperson is ``order_user``."""
        order = self.make_order('990101ORDR0001', 1000)
        order.user_id = order_user
        tx = self.make_tx(T_FSF, -10)
        tx._wallet_write({'order_id': order.id})
        return tx

    def set_store(self, alert_users=(), salesperson=None):
        self.shopee_store.write({
            'alert_user_ids': [Command.set([user.id for user in alert_users])],
            'user_id': salesperson.id if salesperson else False,
        })

    def test_recipient_order(self):
        tx = self.tx_with_order(self.sales_a)
        self.set_store([self.accountant], self.sales_store)
        self.assertEqual(self.alert._alert_user(tx), self.accountant)  # alert users of the store come first
        self.set_store([], self.sales_store)
        self.assertEqual(self.alert._alert_user(tx), self.sales_a)  # then the salesperson of the order
        tx.sudo().order_id = False
        self.assertEqual(self.alert._alert_user(tx), self.sales_store)  # then the salesperson of the store

    def test_recipient_must_be_internal_active_in_company_and_read_the_record(self):
        tx = self.make_tx(T_FSF, -10)
        gone = new_test_user(
            self.env, login='wallet_gone', groups='account.group_account_user',
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)])
        gone.active = False
        others = [self.portal, gone, self.accountant_b, self.plain_user]
        for user in others:
            self.assertFalse(self.alert._alert_user_valid(user, tx), user.login)
        self.assertTrue(self.alert._alert_user_valid(self.accountant, tx))
        self.set_store([*others, self.accountant])
        self.assertEqual(self.alert._alert_user(tx), self.accountant)

    def test_a_portal_user_is_refused_even_when_an_access_grant_lets_it_read(self):
        tx = self.make_tx(T_FSF, -10)
        self.env['ir.access'].create({
            'name': 'test portal read', 'model_id': self.env['ir.model']._get_id(tx._name),
            'group_id': self.env.ref('base.group_portal').id, 'operation': 'r'})
        self.assertTrue(self.portal.share)
        self.assertTrue(tx.with_user(self.portal).has_access('read'))  # reading alone would accept it
        self.assertFalse(self.alert._alert_user_valid(self.portal, tx))
        self.set_store([self.portal, self.accountant])
        self.assertEqual(self.alert._alert_user(tx), self.accountant)

    def test_salesperson_is_chosen_for_a_wallet_transaction_but_not_for_the_sync_state(self):
        tx = self.tx_with_order(self.sales_a)
        state = self.wallet_state
        self.set_store([], self.sales_store)
        self.assertEqual(self.alert._alert_user(tx), self.sales_a)  # sales may read transactions
        self.assertFalse(self.sales_store.has_group('account.group_account_user'))
        self.assertFalse(self.alert._alert_user_valid(self.sales_a, state))  # but not the sync state
        self.assertFalse(self.alert._alert_user_valid(self.sales_store, state))
        chosen = self.alert._alert_user(state)
        self.assertNotIn(chosen, self.sales_a | self.sales_store)
        self.assertTrue(chosen.has_group('account.group_account_manager'))
        self.assertTrue(self.alert._alert_user_valid(chosen, state))

    def test_user_of_another_company_is_never_chosen(self):
        tx = self.make_tx(T_FSF, -10)
        self.set_store([self.accountant_b, self.acc_manager_b])
        chosen = self.alert._alert_user(tx)
        self.assertTrue(chosen)
        self.assertIn(self.company, chosen.company_ids)
        self.assertNotIn(chosen, self.accountant_b | self.acc_manager_b)
        for user in (self.accountant_b, self.acc_manager_b):
            self.assertFalse(self.alert._alert_user_valid(user, tx))

    def test_cron_with_companies_a_and_b_still_picks_a_candidate_who_only_belongs_to_b(self):
        state_b = self.state_of(self.foreign_store)
        self.foreign_store.alert_user_ids = [Command.set(self.accountant_b.ids)]
        alert = self.alert.with_user(self.cron_ab).with_context(
            allowed_company_ids=[self.company.id, self.company_b.id])
        self.assertEqual(alert.env.companies, self.company | self.company_b)
        record = state_b.with_user(self.cron_ab)
        self.assertEqual(alert._alert_user(record), self.accountant_b)
        activity = alert._notify(record, ALERT_BREAK, 'Break', 'note')
        self.assertEqual(activity.user_id, self.accountant_b)

    def test_manager_fallback_uses_the_same_validity_check(self):
        state_b = self.state_of(self.foreign_store)  # no alert user, no salesperson: only the managers remain
        checked = []
        original = type(self.alert)._alert_user_valid

        def spy(model, user, record):
            checked.append(user)
            return original(model, user, record)

        with patch.object(type(self.alert), '_alert_user_valid', autospec=True, side_effect=spy):
            chosen = self.alert._alert_user(state_b)
        self.assertEqual(chosen, self.acc_manager_b)
        self.assertIn(chosen, checked)
        self.assertNotIn(self.manager, [user for user in checked if user == chosen])
        self.assertFalse(self.alert._alert_user_valid(self.manager, state_b))  # company A manager: refused
        self.assertTrue(self.alert._alert_user_valid(self.acc_manager_b, state_b))

    def test_no_valid_recipient_logs_a_missing_configuration_warning(self):
        state_c = self.state_of(self.store_c)  # a company where nobody can read the record
        with self.assertLogs(ALERT_LOGGER, 'WARNING') as logs:
            activity = self.alert._notify(state_c, ALERT_STALLED, 'Stalled', 'note')
        self.assertFalse(activity)
        text = ' '.join(logs.output)
        self.assertIn(ALERT_STALLED, text)
        self.assertIn('no valid recipient', text)
        self.assertIn(str(state_c.id), text)
        self.assertFalse(self.env['mail.activity'].sudo().search([
            ('res_model', '=', state_c._name), ('res_id', '=', state_c.id)]))

    def test_rerun_does_not_create_a_second_activity(self):
        self.set_store([self.accountant])
        state = self.wallet_state
        first = self.alert._notify(state, ALERT_BREAK, 'Break', 'first')
        second = self.alert._notify(state, ALERT_BREAK, 'Break', 'second')
        self.assertEqual(first, second)
        self.assertEqual(len(self.alerts(ALERT_BREAK)), 1)
        self.assertEqual(first.user_id, self.accountant)
        other = self.alert._notify(state, ALERT_FORMAT, 'Format', 'note')  # another key: its own activity
        self.assertNotEqual(other, first)
        self.assertEqual(len(self.alerts(ALERT_FORMAT)), 1)
        self.assertEqual(len(self.alerts(ALERT_BREAK)), 1)

    def test_later_slice_break_alerts_after_three_failed_sync_runs(self):
        self.set_store([self.accountant])
        items = self.chain(0, [(10, T_FSF, -30), (OVERLAP_SECONDS + 20, T_FSF, -5)])
        broken = items[1]
        broken['current_balance'] += 3
        self.assertTrue(self.sync_at(items[:1], self.start_ts + 60))
        # Match the slice width to the overlap so each retry reads the good slice before the break.
        second_slice_from = self.start_ts + OVERLAP_SECONDS
        state = self.wallet_state
        with patch.object(shopee_const, 'WALLET_LIST_MAX_WINDOW_DAYS', 1):
            for run in range(1, 4):
                with self.subTest(run=run):
                    self.requests.clear()
                    self.assertFalse(self.sync_at(items, broken['create_time'] + run))
                    self.assertEqual(self.requests, [(self.start_ts, 1), (second_slice_from, 1)])
                    self.assertEqual(state.break_tx_ref, str(broken['transaction_id']))
                    self.assertEqual(state.last_create_time, self.utc(self.start_ts + 60))
                    activities = self.alerts(ALERT_BREAK)
                    self.assertEqual((state.break_count, activities.user_id.ids),
                                     (run, self.accountant.ids if run == 3 else []))

    def test_rerun_reassigns_the_same_activity_when_the_assignee_lost_the_company(self):
        self.set_store([self.accountant, self.manager])
        state = self.wallet_state
        creator = self.alert.with_user(self.cron_operator)
        activity = creator._notify(state.with_user(self.cron_operator), ALERT_BREAK, 'Break', 'note')
        self.assertEqual(activity.user_id, self.accountant)
        self.accountant.write({'company_id': self.company_b.id, 'company_ids': [Command.set(self.company_b.ids)]})
        other = self.cron_operator2
        self.assertNotIn(other, activity.create_uid | activity.user_id)  # neither creator nor assignee
        self.assertFalse(state.with_user(other).has_access('write'))  # cannot edit the wallet record
        again = self.alert.with_user(other)._notify(state.with_user(other), ALERT_BREAK, 'Break', 'note')
        self.assertEqual(again, activity)  # the same activity, not a second one
        self.assertEqual(len(self.alerts(ALERT_BREAK)), 1)
        self.assertEqual(activity.user_id, self.manager)

    def test_ordinary_cron_user_creates_the_alert_but_cannot_edit_the_wallet_record_directly(self):
        self.set_store([self.accountant])
        state = self.wallet_state.with_user(self.cron_operator)
        self.assertFalse(state.has_access('write'))
        with self.assertRaises(AccessError):
            state.write({'break_count': 5})
        activity = self.alert.with_user(self.cron_operator)._notify(state, ALERT_BREAK, 'Break', 'note')
        self.assertEqual((activity.res_model, activity.res_id, activity.omni_alert_key),
                         (state._name, state.id, ALERT_BREAK))
        self.assertEqual(activity.user_id, self.accountant)
        self.assertEqual(self.wallet_state.break_count, 0)

    def test_resolving_by_key_survives_a_language_change(self):
        self.set_store([self.accountant])
        state = self.wallet_state
        activity = self.alert._notify(state, ALERT_BREAK, 'Break', 'note')
        self.env['res.lang']._activate_lang('vi_VN')
        activity.sudo().summary = 'Đứt chuỗi số dư ví'  # the summary is whatever language it was written in
        self.alert.with_context(lang='vi_VN')._resolve(state, ALERT_BREAK, 'Đã xử lý')
        self.assertFalse(self.alerts(ALERT_BREAK))
        self.assertFalse(activity.sudo().active)

    def test_resolve_by_a_user_who_neither_created_nor_was_assigned_the_activity(self):
        self.set_store([self.accountant])
        state = self.wallet_state
        state_b = self.state_of(self.foreign_store)
        self.foreign_store.alert_user_ids = [Command.set(self.accountant_b.ids)]
        creator = self.alert.with_user(self.cron_operator)
        stalled = creator._notify(state.with_user(self.cron_operator), ALERT_STALLED, 'Stalled', 'note')
        formatted = creator._notify(state.with_user(self.cron_operator), ALERT_FORMAT, 'Format', 'note')
        broken = creator._notify(state.with_user(self.cron_operator), ALERT_BREAK, 'Break', 'note')
        elsewhere = self.alert.with_user(self.accountant_b)._notify(
            state_b.with_user(self.accountant_b), ALERT_STALLED, 'Stalled', 'note')
        actor = self.cron_operator2
        for activity in (stalled, formatted, broken):
            self.assertNotIn(actor, activity.create_uid | activity.user_id)
        # direct call: only the activity of this record and key is closed
        self.alert.with_user(actor)._resolve(state.with_user(actor), ALERT_STALLED, 'done')
        self.assertFalse(self.alerts(ALERT_STALLED))
        self.assertEqual(self.alerts(ALERT_FORMAT), formatted)
        self.assertEqual(self.alerts(ALERT_BREAK), broken)
        self.assertEqual(self.alerts(ALERT_STALLED, state_b), elsewhere)
        # through a full sync run by that same actor: the stalled and format alerts close, the break one does not
        self.alert._notify(state, ALERT_STALLED, 'Stalled', 'again')
        self.assertEqual(len(self.alerts(ALERT_STALLED)), 1)
        with self.serve([]):
            self.assertTrue(self.shopee_store.with_user(actor)._shopee_wallet_sync())
        self.assertFalse(self.alerts(ALERT_STALLED))
        self.assertFalse(self.alerts(ALERT_FORMAT))
        self.assertEqual(self.alerts(ALERT_BREAK), broken)
        self.assertEqual(self.alerts(ALERT_STALLED, state_b), elsewhere)

    def test_resolve_refuses_a_record_of_a_company_the_actor_does_not_have(self):
        state_b = self.state_of(self.foreign_store)
        self.foreign_store.alert_user_ids = [Command.set(self.accountant_b.ids)]
        elsewhere = self.alert.with_user(self.accountant_b)._notify(
            state_b.with_user(self.accountant_b), ALERT_BREAK, 'Break', 'note')
        actor = self.alert.with_user(self.cron_operator)
        with self.assertRaisesRegex(AccessError, 'company'):
            actor._resolve(state_b.with_user(self.cron_operator), ALERT_BREAK, 'done')
        with self.assertRaisesRegex(AccessError, 'company'):
            actor._notify(state_b.with_user(self.cron_operator), ALERT_FORMAT, 'Format', 'note')
        self.assertEqual(self.alerts(ALERT_BREAK, state_b), elsewhere)
        self.assertFalse(self.alerts(ALERT_FORMAT, state_b))
