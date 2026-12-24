# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name
# pylint: disable=too-many-public-methods
"""Wallet ledger models: transactions, bookings, order locks, dirty days and the document guards."""
import calendar
import warnings
from datetime import date, datetime, timedelta
from unittest.mock import DEFAULT, patch

import psycopg2.errors
from psycopg2 import IntegrityError

from odoo import fields
from odoo.exceptions import AccessError, ConcurrencyError, UserError
from odoo.fields import Command
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger

from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module

from ..const import T_ADJ_CENTER, T_ESCROW_ADD, T_FSF, WALLET_PAYMENT_STATES
from .common import RELEASE_TS, ShopeeWalletCase

FROZEN = 'matched or booked'
GUARD = 'belongs to Shopee wallet transaction'
FAKE_ORDER = '990101ORDR0001'


class WalletLedgerCase(ShopeeWalletCase):
    """Shared builders: matched and booked transactions with real documents."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.salesman = new_test_user(
            cls.env, login='wallet_salesman', groups='sales_team.group_sale_salesman',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)])

    def _entry(self, post=True, day='2026-10-02'):
        """An entry on the wallet account, optionally posted."""
        move = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.wallet.id, 'date': day,
            'line_ids': [
                Command.create({'account_id': self.suspense.id, 'debit': 1000}),
                Command.create({'account_id': self.wallet.default_account_id.id, 'credit': 1000}),
            ],
        })
        if post:
            move.action_post()
        return move

    def _book(self, tx, move, cancelled=False):
        booking = self.env['omni.shopee.wallet.booking'].sudo().create({
            'wallet_tx_id': tx.id, 'kind': 'entry', 'move_id': move.id,
            'cancelled_at': fields.Datetime.now() if cancelled else False,
        })
        tx._wallet_write({'state': 'booked', 'booking_id': booking.id})
        return booking

    def _booked(self, cancelled=False):
        tx = self.make_tx(T_FSF, -1000)
        move = self._entry()
        return tx, move, self._book(tx, move, cancelled=cancelled)

    def _matched(self):
        order_sn = self.escrow_alias(278080)
        _order, escrow = self.settle_escrow(order_sn)
        payment = escrow.payment_id
        tx = self.make_tx(T_ESCROW_ADD, payment.amount, order_sn=order_sn)
        tx._wallet_write({'state': 'matched', 'payment_id': payment.id, 'escrow_id': escrow.id})
        return tx, payment


class TestWalletModels(WalletLedgerCase):

    def test_one_sync_state_per_integration(self):
        self.assertEqual(self.shopee_store._shopee_wallet_state(), self.shopee_store._shopee_wallet_state())
        self.assertTrue(self.wallet_state._lock())

    @mute_logger('odoo.sql_db')
    def test_sync_state_creation_recovers_after_a_duplicate_insert(self):
        state = self.wallet_state
        empty = state.browse()
        # Miss the first lookup so create hits the real unique constraint.
        with patch.object(type(state), 'search', wraps=state.sudo().search, side_effect=[empty, DEFAULT]):
            self.assertEqual(self.wallet_state, state)
        # A repeatable-read snapshot can still miss the winner after the savepoint rolls back.
        with patch.object(type(state), 'search', side_effect=[empty, empty]):
            with self.assertRaises(ConcurrencyError):
                self.shopee_store._shopee_wallet_state()
        self.assertEqual(self.wallet_state, state)

    def test_type_account_falls_back_to_clearing(self):
        self.assertEqual(self.shopee_store._shopee_wallet_type_account(T_FSF), self.clearing)
        self.env['omni.shopee.wallet.account.map'].create({
            'store_id': self.shopee_store.id, 'transaction_type': T_FSF, 'account_id': self.adjust.id,
        })
        self.assertEqual(self.shopee_store._shopee_wallet_type_account(T_FSF), self.adjust)

    def test_start_utc(self):
        self.assertEqual(self.shopee_store._shopee_wallet_start_utc(), self.utc(1788195600))
        self.assertGreater(RELEASE_TS, 1788195600)

    def test_tx_values(self):
        tx = self.make_tx(T_FSF, -41300, reason='fake reason')
        self.assertEqual(tx.local_date, date(2026, 10, 2))  # 04:42 UTC = 11:42 Asia/Ho_Chi_Minh
        self.assertEqual(tx.sequence_key, tx.transaction_id.zfill(20))
        self.assertEqual(tx.currency_id, self.env.ref('base.VND'))
        self.assertEqual(tx.state, 'new')
        self.assertTrue(tx.chain_ok)

    def test_pre_start_is_skipped(self):
        tx = self.make_tx(T_FSF, -41300, pre_start=True)
        self.assertEqual((tx.state, tx.skip_reason, tx.chain_ok), ('skipped', 'pre_start', False))

    @mute_logger('odoo.sql_db')
    def test_transaction_id_unique_per_integration(self):
        tx = self.make_tx(T_FSF, -1)
        with self.assertRaises(IntegrityError), self.env.cr.savepoint():
            self.Tx.sudo().create(dict(tx.copy_data()[0], transaction_id=tx.transaction_id))

    def test_users_read_only(self):
        tx = self.make_tx(T_FSF, -1)
        for user in (self.accountant, self.manager):
            tx.with_user(user).read(['amount'])
            with self.assertRaises(AccessError):
                tx.with_user(user).write({'review_reason': 'x'})
            with self.assertRaises(AccessError):
                self.Tx.with_user(user).create({'store_id': self.shopee_store.id})

    def test_freeze_needs_the_server_side_grant(self):
        tx = self.make_tx(T_FSF, -1)
        tx.write({'state': 'booked'})  # new → booked: not frozen before this write
        with self.assertRaisesRegex(UserError, FROZEN):
            tx.write({'amount': -2})
        with self.assertRaisesRegex(UserError, FROZEN):  # the old key, with or without su, opens nothing
            tx.sudo().with_context(shopee_wallet_unfreeze=True).write({'amount': -2})
        with self.assertRaisesRegex(UserError, FROZEN):
            tx.with_user(self.manager).with_context(shopee_wallet_unfreeze=True).write({'amount': -2})
        with self.Tx._wallet_grant(tx):
            tx.write({'amount': -2})
        self.assertEqual(tx.amount, -2)
        tx.sudo().write({'withdrawal_completed': True})  # not a frozen field

    def test_unlink_booked_refused(self):
        tx = self.make_tx(T_FSF, -1)
        tx.write({'state': 'booked'})
        with self.assertRaises(UserError):
            tx.sudo().unlink()

    def test_state_change_marks_dirty(self):
        tx = self.make_tx(T_FSF, -1)
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        before = Dirty.search_count([('store_id', '=', self.shopee_store.id)])
        tx._to_review('other', 'x')
        marks = Dirty.search([('store_id', '=', self.shopee_store.id)])
        self.assertEqual(len(marks), before + 1)
        self.assertIn(date(2026, 10, 2), marks.mapped('date'))

    def test_sync_state_fields_resolve_without_registry_warning(self):
        State = self.env['omni.shopee.wallet.sync.state']
        names = ('last_create_time', 'opening_balance', 'opening_set', 'break_count', 'break_info')
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            for name in names:
                list(State._fields[name].resolve_depends(self.registry))
        self.assertFalse([str(w.message) for w in caught if 'should be searchable' in str(w.message)])
        store_fields = self.env['omni.store']._fields
        self.assertFalse([name for name in store_fields if name.startswith('shopee_wallet_') and name.endswith((
            'state_id', 'last_create_time', 'opening_balance', 'opening_set', 'break_count', 'break_info'))])
        state = self.wallet_state
        self.assertEqual(State.search([('store_id', '=', self.shopee_store.id)]), state)
        state.write({'opening_set': True, 'opening_balance': 12.0, 'last_create_time': datetime(2026, 9, 2)})
        self.assertEqual((state.opening_set, state.opening_balance, state.last_create_time),
                         (True, 12.0, datetime(2026, 9, 2)))

    def test_store_name_label_and_no_store_read(self):
        twin = self.env['omni.store'].create({
            'name': self.shopee_store.name, 'channel': 'shopee', 'company_id': self.company.id,
            'shopee_shop_id': 'wallet-twin',
        })
        item = {
            'transaction_id': '990101000000000099', 'create_time': RELEASE_TS, 'transaction_type': T_FSF,
            'status': 'COMPLETED', 'amount': -1.0, 'current_balance': 0.0, 'order_sn': '', 'withdrawal_id': '',
            'reason': '', 'description': '', 'transaction_fee': 0.0, 'raw_data': {},
        }
        tx_a = self.make_tx(T_FSF, -1)
        tx_b = self.Tx.sudo().create(twin._shopee_wallet_tx_vals(item))
        label_a, label_b = f'{self.shopee_store.name} (#{self.shopee_store.id})', f'{twin.name} (#{twin.id})'
        self.assertEqual((tx_a.store_name, tx_b.store_name), (label_a, label_b))
        self.assertNotEqual(label_a, label_b)
        state_a, state_b = self.wallet_state, twin.sudo().env['omni.shopee.wallet.sync.state'].create(
            {'store_id': twin.id})
        self.assertEqual((state_a.store_name, state_b.store_name), (label_a, label_b))
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.accountant).read(['name'])
        for user in (self.accountant, self.manager):
            txs = self.Tx.with_user(user)
            self.assertEqual(txs.search([('store_name', '=', label_b)]), tx_b)
            self.assertEqual(txs.search([('id', 'in', (tx_a | tx_b).ids)]), tx_a | tx_b)
            self.assertEqual(txs.browse(tx_a.id).read(['store_name', 'amount'])[0]['store_name'], label_a)
            states = self.env['omni.shopee.wallet.sync.state'].with_user(user)
            self.assertEqual(states.search([('store_name', '=', label_b)]), state_b)
            self.assertEqual(states.browse(state_a.id).read(['store_name'])[0]['store_name'], label_a)

    def test_wait_helpers_and_review(self):
        now = fields.Datetime.now()
        tx = self.make_tx(T_FSF, -1, ts=calendar.timegm((now - timedelta(days=1)).timetuple()))
        self.assertFalse(tx._wait_expired())  # wait_days = 2
        tx._wait_or_review('no_escrow', 'inside the window')
        self.assertEqual(tx.state, 'new')
        old = self.make_tx(T_FSF, -1, ts=calendar.timegm((now - timedelta(days=3)).timetuple()))
        self.assertTrue(old._wait_expired())
        old._wait_or_review('no_escrow', 'after the window')
        self.assertEqual(
            (old.state, old.review_kind, old.review_reason), ('to_review', 'no_escrow', 'after the window'))

    def test_find_escrow_uses_the_callers_rights(self):
        order_sn = self.escrow_alias(278080)
        _order, escrow = self.settle_escrow(order_sn)
        tx = self.make_tx(T_ESCROW_ADD, 1.0, order_sn=order_sn)
        self.assertEqual(tx.sudo()._find_escrow(), escrow)
        for user in (self.accountant, self.manager):
            self.assertEqual(tx.with_user(user)._find_escrow(), escrow)
        self.assertFalse(self.make_tx(T_FSF, -1)._find_escrow())

    def test_order_lock_is_idempotent_bound_to_the_caller_and_chained(self):
        Lock = self.env['omni.shopee.wallet.order.lock']
        lock = Lock.with_user(self.accountant)._acquire(self.shopee_store, FAKE_ORDER)
        self.assertEqual((lock.env.uid, lock.env.su), (self.accountant.id, False))
        self.assertEqual(Lock.with_user(self.accountant)._acquire(self.shopee_store, FAKE_ORDER), lock)
        self.assertEqual(Lock.sudo().search([('store_id', '=', self.shopee_store.id)]).order_sn, FAKE_ORDER)
        tx = self.make_tx(T_ADJ_CENTER, 5, order_sn=FAKE_ORDER)
        self.assertEqual(tx._lock_chain(), lock.sudo())
        self.assertFalse(self.make_tx(T_FSF, -1)._lock_chain())

    def test_busy_locks_are_transient_in_and_out_of_a_job(self):
        Lock = self.env['omni.shopee.wallet.order.lock']
        tx = self.make_tx(T_FSF, -1, order_sn=FAKE_ORDER)
        cursor_class = type(self.env.cr)
        original = cursor_class.execute

        def busy(cursor, query, *args, **kwargs):
            if 'NOWAIT' in str(getattr(query, 'code', query)):
                raise psycopg2.errors.LockNotAvailable('busy')
            return original(cursor, query, *args, **kwargs)

        with patch.object(cursor_class, 'execute', busy):
            with self.assertRaisesRegex(UserError, 'being processed'):
                Lock._acquire(self.shopee_store, FAKE_ORDER)
            with self.assertRaisesRegex(UserError, 'being processed'):
                tx._lock_tx()
            with self.assertRaises(RetryableJobError):
                self.perform_job(tx._lock_tx)
            with self.assertRaises(RetryableJobError):
                self.perform_job(Lock._acquire, self.shopee_store, FAKE_ORDER)

    def test_active_suspense_txs_reads_with_the_caller_env(self):
        tx = self.make_tx(T_ADJ_CENTER, 5, order_sn=FAKE_ORDER)
        other = self.make_tx(T_ADJ_CENTER, 5, order_sn='990101ORDR0002')
        Booking = self.env['omni.shopee.wallet.booking']
        for item in (tx, other):
            Booking.sudo().create({'wallet_tx_id': item.id, 'kind': 'suspense'})
        Booking.sudo().create({'wallet_tx_id': tx.id, 'kind': 'suspense', 'cancelled_at': fields.Datetime.now()})
        Lock = self.env['omni.shopee.wallet.order.lock'].with_user(self.accountant)
        Lock._acquire(self.shopee_store, FAKE_ORDER)
        seen = []
        original = type(Booking).search

        def measuring(model, *args, **kwargs):
            seen.append((model.env.su, model.env.uid))
            return original(model, *args, **kwargs)

        with patch.object(type(Booking), 'search', autospec=True, side_effect=measuring):
            found = Lock._active_suspense_txs(self.shopee_store.id, FAKE_ORDER)
        self.assertEqual(seen, [(False, self.accountant.id)])
        self.assertEqual(found, tx)
        self.assertEqual(found, self.env['omni.shopee.wallet.order.lock'].sudo()._active_suspense_txs(
            self.shopee_store.id, FAKE_ORDER))

    def test_booking_document_and_cancellable_check(self):
        tx, move, booking = self._booked()
        self.assertEqual(booking._document_move(), move)
        booking._check_cancellable()
        booking.partial_snapshot = [{'id': 1}]  # a partial recorded but no longer there
        with self.assertRaisesRegex(UserError, 'removed by hand'):
            booking._check_cancellable()
        self.assertEqual(tx.move_id, move)

    def test_sales_cannot_read_wallet_money_fields_but_the_accountant_can(self):
        """SA7-M1: Sales may read a transaction to get its alert, never the raw Shopee payload or the balances."""
        tx = self.make_tx(T_FSF, -1500, balance=-1500)
        tx.sudo().chain_break_note = 'accepted by hand'
        hidden = ('raw_data', 'current_balance', 'chain_break_note')
        for field_name in hidden:
            self.assertEqual(self.Tx._fields[field_name].groups, 'account.group_account_readonly', field_name)
        tx.with_user(self.salesman).read(['amount', 'state', 'transaction_id'])
        for user in (self.salesman, self.billing):
            for field_name in hidden:
                with self.subTest(user=user.login, field=field_name), self.assertRaises(AccessError):
                    tx.with_user(user).read([field_name])
        values = tx.with_user(self.accountant).read(list(hidden))[0]
        self.assertEqual((values['current_balance'], values['chain_break_note']), (-1500, 'accepted by hand'))
        self.assertTrue(values['raw_data'])

    def test_ledger_acls_and_company_rules(self):
        tx, _move, booking = self._booked()
        lock = self.env['omni.shopee.wallet.order.lock']._acquire(self.shopee_store, FAKE_ORDER)
        dirty = self.env['omni.shopee.wallet.dirty.date'].search([('store_id', '=', self.shopee_store.id)], limit=1)
        self.assertTrue(dirty)
        readable = {
            self.accountant: (tx, booking), self.manager: (tx, booking, lock, dirty), self.salesman: (tx,)}
        everything = (tx, booking, lock, dirty)
        for user, records in readable.items():
            for record in everything:
                if record in records:
                    record.with_user(user).read()
                else:
                    with self.assertRaises(AccessError):
                        record.with_user(user).read()
        writes = {tx: {'review_reason': 'x'}, booking: {'cancel_reason': 'x'},
                  lock: {'order_sn': 'x'}, dirty: {'date': '2026-10-09'}}
        for user in (self.accountant, self.manager):
            for record in (tx, booking, lock, dirty):
                with self.assertRaises(AccessError):
                    record.with_user(user).write(writes[record])
                with self.assertRaises(AccessError):
                    record.with_user(user).unlink()
        self.assert_company_isolated(tx, user=self.accountant_b)
        self.assert_company_isolated(booking, user=self.accountant_b)
        self.assert_company_isolated(lock, user=self.acc_manager_b)
        self.assert_company_isolated(dirty, user=self.acc_manager_b)

    def test_timing_warning(self):
        tx, payment = self._matched()
        tx.invalidate_recordset()
        self.assertEqual(tx.move_id, payment.move_id)
        self.assertEqual(tx.timing_warning, abs((payment.date - tx.local_date).days) > 1)


class TestWalletGrant(WalletLedgerCase):

    def _frozen(self):
        tx = self.make_tx(T_FSF, -1)
        tx._wallet_write({'state': 'matched'})
        return tx

    def _refused(self, exc_type, regex, func, *args, **kwargs):
        """assertRaises without Odoo's savepoint: its rollback clears ``cr.cache``, which holds the grants."""
        try:
            func(*args, **kwargs)
        except exc_type as exc:
            self.assertRegex(str(exc), regex)
            return
        self.fail(f'{exc_type.__name__} not raised')

    def _blocked(self, tx):
        self._refused(UserError, FROZEN, tx.write, {'amount': -9})

    def test_grant_is_cleared_after_the_block_and_after_an_exception(self):
        tx, move, _booking = self._booked()
        frozen = self._frozen()
        with self.Tx._wallet_grant(frozen, move):
            frozen.write({'amount': -2})
        self._blocked(frozen)
        with self.assertRaisesRegex(UserError, GUARD):
            move.button_draft()
        with self.assertRaises(ZeroDivisionError), self.Tx._wallet_grant(frozen, move):
            frozen.write({'amount': -3})
            raise ZeroDivisionError
        self._blocked(frozen)
        with self.assertRaisesRegex(UserError, GUARD):
            move.button_draft()
        self.assertEqual(move.state, 'posted')
        self.assertEqual(tx.booking_id.move_id, move)

    def test_grant_covers_only_the_registered_records(self):
        tx_a, _move_a, _booking_a = self._booked()
        tx_b, move_b, _booking_b = self._booked()
        with self.Tx._wallet_grant(tx_a):
            tx_a.write({'amount': -2})
            self._blocked(tx_b)
            # one record outside refuses the whole batch
            self._refused(UserError, FROZEN, (tx_a | tx_b).write, {'amount': -4})
            self.assertEqual((tx_a.amount, tx_b.amount), (-2, -1000))
            self._refused(UserError, GUARD, move_b.button_draft)
            self.assertFalse(self.Tx._wallet_unfreeze_allowed(tx_a | tx_b))
            self.assertTrue(self.Tx._wallet_unfreeze_allowed(tx_a))
        with self.Tx._wallet_grant(move_b):
            move_b.button_draft()
        self.assertEqual(move_b.state, 'draft')

    def test_nested_grants_on_the_same_id_keep_the_outer_one(self):
        tx = self._frozen()
        with self.Tx._wallet_grant(tx):
            with self.Tx._wallet_grant(tx):
                tx.write({'amount': -2})
            tx.write({'amount': -3})  # the inner exit did not close the outer grant
            self.assertEqual(tx.amount, -3)
        self._blocked(tx)

    def test_nested_grants_on_different_ids_use_only_the_top_frame(self):
        tx_a, tx_b = self._frozen(), self._frozen()
        with self.Tx._wallet_grant(tx_a):
            with self.Tx._wallet_grant(tx_b):
                tx_b.write({'amount': -2})
                self._blocked(tx_a)
                self.assertFalse(self.Tx._wallet_unfreeze_allowed(tx_a))
            tx_a.write({'amount': -3})
            self._blocked(tx_b)
        self._blocked(tx_a)

    def test_grant_is_bound_to_the_actor(self):
        tx = self._frozen()
        with self.Tx._wallet_grant(tx):
            self._refused(UserError, FROZEN, tx.with_user(self.manager).write, {'amount': -2})
            self.assertFalse(self.Tx.with_user(self.manager)._wallet_unfreeze_allowed(tx))
        with self.Tx.with_user(self.manager)._wallet_grant(tx):
            self._blocked(tx)  # the granted actor is the manager, this is the superuser
            self.assertTrue(self.Tx.with_user(self.manager)._wallet_unfreeze_allowed(tx))
            # past the guard: the model is read-only for the manager
            self._refused(AccessError, 'not allowed to modify', tx.with_user(self.manager).write, {'amount': -2})

    def test_grant_does_not_survive_a_rolled_back_savepoint_or_an_old_cursor_call(self):
        tx = self._frozen()
        with self.assertRaises(ZeroDivisionError), self.env.cr.savepoint():
            with self.Tx._wallet_grant(tx):
                tx.write({'amount': -2})
                raise ZeroDivisionError
        self.assertEqual(tx.amount, -1)
        self.assertFalse(self.Tx._wallet_unfreeze_allowed(tx))
        self._blocked(tx)
        with self.Tx._wallet_grant(tx):
            pass
        self.assertFalse(self.Tx._wallet_unfreeze_allowed(tx))

    def test_a_rollback_inside_the_block_drops_the_grant_and_never_widens_it(self):
        """Odoo 20 clears ``cr.cache`` on a savepoint rollback: the grant is lost (refused), never kept by mistake."""
        tx = self._frozen()
        with self.Tx._wallet_grant(tx):
            tx.write({'amount': -2})
            with self.assertRaises(ZeroDivisionError):  # Odoo's assertRaises rolls back a savepoint
                raise ZeroDivisionError
            self.assertFalse(self.Tx._wallet_unfreeze_allowed(tx))
            self._blocked(tx)
        self._blocked(tx)

    def test_context_key_and_su_cannot_open_the_guard(self):
        tx, move, _booking = self._booked()
        key = {'shopee_wallet_unfreeze': True}
        for env_tx, env_move in ((tx.sudo().with_context(**key), move.sudo().with_context(**key)),
                                 (tx.with_context(**key), move.with_context(**key))):
            with self.assertRaisesRegex(UserError, FROZEN):
                env_tx.write({'amount': -2})
            with self.assertRaisesRegex(UserError, GUARD):
                env_move.button_draft()
        self.assertFalse(self.Tx.sudo().with_context(**key)._wallet_unfreeze_allowed(tx))


class TestWalletDocumentGuard(WalletLedgerCase):

    def test_direct_unlink_of_a_booked_move_is_refused(self):
        _tx, move, _booking = self._booked()
        with self.assertRaisesRegex(UserError, GUARD):
            move.with_user(self.billing).unlink()
        self.assertTrue(move.exists())
        self.assertEqual(move.state, 'posted')

    def test_payment_state_set_for_the_guard(self):
        tx, payment = self._matched()
        self.assertEqual(WALLET_PAYMENT_STATES, ('paid', 'reconciled'))
        self.assertIn(payment.state, WALLET_PAYMENT_STATES)
        for state in ('reconciled', 'paid'):  # Odoo moves paid ↔ reconciled by itself: not a guard case
            payment.with_user(self.billing).write({'state': state})
            self.assertEqual(payment.state, state)
        for state in ('draft', 'canceled', 'rejected'):
            with self.assertRaisesRegex(UserError, GUARD):
                payment.with_user(self.billing).write({'state': state})
            self.assertEqual(payment.state, 'paid')
        self.assertEqual(tx.state, 'matched')

    def test_identity_change_of_a_booked_move_is_refused_even_for_billing(self):
        _tx, move, _booking = self._booked()
        other_journal = self.env['account.journal'].create({
            'name': 'Other', 'code': 'SPOT1', 'type': 'general', 'company_id': self.company.id})
        values = {
            'partner_id': self.partner.id, 'company_id': self.company.id,
            'currency_id': self.company.currency_id.id, 'move_type': 'entry', 'journal_id': other_journal.id,
        }
        for field, value in values.items():
            with self.subTest(field=field), self.assertRaisesRegex(UserError, GUARD):
                move.with_user(self.billing).write({field: value})
        move.with_user(self.billing).write({'ref': 'free text'})  # not an identity field

    def test_identity_of_an_unbooked_move_stays_editable(self):
        move = self._entry(post=False)  # same wallet journal, no booking
        other_journal = self.env['account.journal'].create({
            'name': 'Other', 'code': 'SPOT2', 'type': 'general', 'company_id': self.company.id})
        for values in ({'partner_id': self.partner.id}, {'currency_id': self.company.currency_id.id},
                       {'move_type': 'entry'}, {'company_id': self.company.id}, {'journal_id': other_journal.id}):
            move.with_user(self.billing).write(values)
        self.assertEqual((move.partner_id, move.journal_id), (self.partner, other_journal))
        move.with_user(self.billing).action_post()
        self.assertEqual(move.state, 'posted')

    def test_a_cancelled_booking_document_cannot_be_reposted_outside_the_wallet(self):
        tx = self.make_tx(T_FSF, -1000)
        posted, draft = self._entry(), self._entry(post=False)
        self._book(tx, posted, cancelled=True)
        self._book(self.make_tx(T_FSF, -1000), draft, cancelled=True)
        as_billing = (posted.with_user(self.billing), draft.with_user(self.billing))
        with self.assertRaisesRegex(UserError, GUARD):
            as_billing[1].action_post()
        with self.assertRaisesRegex(UserError, GUARD):
            as_billing[0].button_draft()
        with self.assertRaisesRegex(UserError, GUARD):
            as_billing[1].write({'state': 'posted'})
        with self.assertRaisesRegex(UserError, GUARD):
            as_billing[1].unlink()
        with self.assertRaisesRegex(UserError, GUARD):
            as_billing[0].unlink()
        self.assertEqual((posted.state, draft.state), ('posted', 'draft'))
        self.assertTrue((posted | draft).exists())

    def test_identity_guard_covers_the_whole_batch_even_when_another_record_changes_state(self):
        """The identity fields of a wallet document are checked whatever the other records of the batch do."""
        tx = self.make_tx(T_FSF, -1000)
        outside = self._entry()  # posted, no booking: free to go back to draft
        cancelled = self._entry(post=False)
        self._book(tx, cancelled, cancelled=True)
        batch = (outside | cancelled).with_user(self.billing)
        with self.assertRaisesRegex(UserError, GUARD):
            batch.write({'state': 'draft', 'partner_id': self.partner.id})
        self.assertEqual((outside.state, outside.partner_id, cancelled.partner_id),
                         ('posted', self.env['res.partner'], self.env['res.partner']))
        batch.write({'ref': 'free text'})  # a field outside the guard still goes through for both

    def test_direct_date_write_on_a_posted_wallet_entry_marks_both_days_dirty(self):
        """``skip_readonly_check`` lets Odoo 20 write the date of a posted entry without any reset."""
        self.enable_sync()
        move = self._entry(day='2026-10-02')
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        domain = [('store_id', '=', self.shopee_store.id)]
        Dirty.search(domain).unlink()
        move.with_user(self.billing).with_context(skip_readonly_check=True).write({'date': '2026-10-09'})
        self.assertEqual(move.date, date(2026, 10, 9))
        self.assertCountEqual(Dirty.search(domain).mapped('date'), [date(2026, 10, 2), date(2026, 10, 9)])
        # same value: nothing moved, nothing marked
        Dirty.search(domain).unlink()
        move.with_user(self.billing).with_context(skip_readonly_check=True).write({'date': '2026-10-09'})
        self.assertFalse(Dirty.search(domain))

    def test_date_written_while_leaving_posted_marks_only_the_old_day_and_a_draft_marks_nothing(self):
        self.enable_sync()
        move = self._entry(day='2026-10-02')
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        domain = [('store_id', '=', self.shopee_store.id)]
        Dirty.search(domain).unlink()
        move.write({'state': 'draft', 'date': '2026-10-09'})
        self.assertEqual(Dirty.search(domain).mapped('date'), [date(2026, 10, 2)])
        Dirty.search(domain).unlink()
        move.write({'date': '2026-10-11'})  # a draft is not in any balance
        self.assertFalse(Dirty.search(domain))

    def test_reverse_of_a_wallet_document_is_refused_outside_the_grant(self):
        _tx, move, _booking = self._booked()
        with self.assertRaisesRegex(UserError, GUARD):
            move.with_user(self.billing)._reverse_moves(cancel=True)
        self.assertEqual(move.state, 'posted')
        self.assertFalse(self.env['account.move'].search([('reversed_entry_id', '=', move.id)]))

    def test_cancel_of_a_wallet_document_is_refused_outside_the_grant(self):
        _tx, move, _booking = self._booked()
        with self.assertRaisesRegex(UserError, GUARD):
            move.with_user(self.billing).button_cancel()
        self.assertEqual(move.state, 'posted')
        draft = self._entry(post=False)
        self._book(self.make_tx(T_FSF, -1000), draft)
        with self.assertRaisesRegex(UserError, GUARD):
            draft.with_user(self.billing).button_cancel()
        self.assertEqual(draft.state, 'draft')

    def test_payment_without_move_is_still_refused_on_unlink(self):
        """Odoo unlinks the move first; with no move the payment itself must still be guarded."""
        _tx, payment = self._matched()
        self.env.cr.execute('UPDATE account_payment SET move_id = NULL WHERE id = %s', [payment.id])
        payment.invalidate_recordset(['move_id'])
        self.assertFalse(payment.move_id)
        with self.assertRaisesRegex(UserError, GUARD):
            payment.with_user(self.billing).unlink()
        self.assertTrue(payment.exists())

    def test_payment_move_link_cannot_be_changed(self):
        _tx, payment = self._matched()
        state = payment.state
        move = payment.move_id
        other = self._entry(post=False)
        with self.assertRaisesRegex(UserError, GUARD):
            payment.with_user(self.billing).write({'move_id': other.id})
        self.assertEqual((payment.move_id, payment.state), (move, state))
        with self.assertRaisesRegex(UserError, GUARD):
            payment.with_user(self.billing).unlink()
        self.assertTrue(payment.exists())

    def test_date_change_of_a_posted_wallet_document_marks_both_days_dirty(self):
        """Odoo 20 refuses ``write({'date'})`` on a posted move: the date moves through reset, edit, repost."""
        self.enable_sync()
        move = self._entry(day='2026-10-02')
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        domain = [('store_id', '=', self.shopee_store.id)]
        self.assertEqual(Dirty.search(domain).mapped('date'), [date(2026, 10, 2)])
        Dirty.search(domain).unlink()
        move.button_draft()
        self.assertEqual(Dirty.search(domain).mapped('date'), [date(2026, 10, 2)])  # the day it leaves
        move.write({'date': '2026-10-05'})
        move.action_post()
        self.assertCountEqual(Dirty.search(domain).mapped('date'), [date(2026, 10, 2), date(2026, 10, 5)])

    def test_post_of_a_wallet_journal_entry_marks_its_day_dirty_only_when_sync_is_on(self):
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        domain = [('store_id', '=', self.shopee_store.id)]
        self._entry()
        self.assertFalse(Dirty.search(domain))
        self.enable_sync()
        self._entry(day='2026-10-03')
        self.assertEqual(Dirty.search(domain).mapped('date'), [date(2026, 10, 3)])
        unrelated = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.wallet.id, 'date': '2026-10-04',
            'line_ids': [Command.create({'account_id': self.suspense.id, 'debit': 1}),
                         Command.create({'account_id': self.clearing.id, 'credit': 1})]})
        unrelated.action_post()
        self.assertEqual(Dirty.search(domain).mapped('date'), [date(2026, 10, 3)])
