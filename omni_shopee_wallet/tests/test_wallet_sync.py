# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name
"""Hourly wallet sync: strict slices, watermark, alerts and the narrow except policy."""
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import psycopg2

from odoo.exceptions import AccessError, UserError
from odoo.tools import mute_logger
from odoo import fields

from odoo.addons.omni_shopee import const as shopee_const  # pylint: disable=import-error,no-name-in-module
from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module

from ..const import ALERT_BREAK, ALERT_FORMAT, ALERT_STALLED, PRE_START_SECONDS, T_ESCROW_ADD, T_FSF, T_WD_CREATED
from ..models.omni_store_wallet_sync import WalletListingIncomplete
from ..wallet_normalizer import normalize_wallet_tx
from .common import WalletSyncCase

DAY = 86400
CLOCK = 'odoo.addons.omni_shopee_wallet.models.omni_store_wallet_sync.time'
LOGGER = 'odoo.addons.omni_shopee_wallet.models.omni_store_wallet_sync'
MARKER = 'LEAKMARK990101'


class TestWalletSync(WalletSyncCase):

    def test_first_sync_pre_start_opening_and_ledger(self):
        pre = self.raw_tx(T_ESCROW_ADD, 70, ts=self.start_ts - 1, balance=1000, order_sn='990101PRE1')
        items = [pre] + self.chain(
            1000,
            [(10, T_FSF, -30), (20, T_ESCROW_ADD, 100), (30, T_FSF, -5), (40, T_FSF, -1)],
        )
        with self.serve(items):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        pre_tx = self.Tx.search([('transaction_id', '=', str(pre['transaction_id']))])
        self.assertEqual((pre_tx.pre_start, pre_tx.state, pre_tx.skip_reason), (True, 'skipped', 'pre_start'))
        self.assertEqual(len(self.ledger()), 4)
        self.assertTrue(all(self.ledger().mapped('chain_ok')))
        state = self.wallet_state
        self.assertTrue(state.opening_set)
        self.assertEqual(state.opening_balance, 1000)
        self.assertGreater(state.last_create_time, self.ledger()[-1].create_time)

    def test_pre_start_capture_spans_runs_before_start(self):
        pre = self.chain(970, [(-offset, T_ESCROW_ADD, 10) for offset in (5 * DAY // 2, 3 * DAY // 2, DAY // 2)])
        items = pre + self.chain(1000, [(10, T_FSF, -30), (20, T_FSF, -5)])
        pre_ids = sorted(str(item['transaction_id']) for item in pre)

        def stored_pre():
            return self.Tx.search([('store_id', '=', self.shopee_store.id), ('pre_start', '=', True)])

        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: self.start_ts - 2 * DAY)):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())  # enabled two days before the start
        self.assertEqual(stored_pre().mapped('transaction_id'), pre_ids[:1])
        self.assertFalse(self.wallet_state.opening_set)
        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: self.start_ts + DAY)):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(sorted(stored_pre().mapped('transaction_id')), pre_ids)  # none lost, none twice
        self.assertEqual(len(self.ledger()), 2)
        self.assertEqual((self.wallet_state.opening_set, self.wallet_state.opening_balance), (True, 1000))
        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: self.start_ts + 2 * DAY)):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())  # opening set: back to the normal window
        self.assertEqual(len(stored_pre()) + len(self.ledger()), 5)

    def test_resync_with_overlap_adds_nothing(self):
        items = self.chain(0, [(10, T_FSF, -30), (20, T_FSF, -5)])
        with self.serve(items):
            self.shopee_store._shopee_wallet_sync()
            self.shopee_store._shopee_wallet_sync()
        self.assertEqual(len(self.ledger()), 2)

    def test_overlap_re_read_with_changed_stored_values_keeps_the_watermark(self):
        # A first run stores one transaction and moves the watermark up to the first run's end.
        first_now = self.start_ts + 3600
        second_now = self.start_ts + 7200
        stored = self.chain(1000, [(10, T_FSF, -30)])  # amount -30, balance 970
        with self.serve(stored), patch(CLOCK, SimpleNamespace(time=lambda: first_now)):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(len(self.ledger()), 1)
        watermark = self.wallet_state.last_create_time
        self.assertEqual(watermark, self.utc(first_now))
        # Re-read the overlap: Shopee returns the stored transaction with different amount/balance, plus a new one.
        changed = dict(stored[0])
        changed.update(amount=-10.0, current_balance=990.0)
        new_tx = self.raw_tx(T_FSF, 50, ts=second_now, balance=1040)
        with self.serve([changed, new_tx]), patch(CLOCK, SimpleNamespace(time=lambda: second_now)):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        state = self.wallet_state
        # The watermark did not move and the new transaction was not written: the stored chain is preserved.
        self.assertEqual(state.last_create_time, watermark)
        self.assertEqual(len(self.ledger()), 1)
        self.assertEqual(state.break_count, 1)
        self.assertEqual(state.break_tx_ref, str(stored[0]['transaction_id']))
        self.assertEqual(state.break_info, (
            f"Transaction {stored[0]['transaction_id']} ({self.utc(stored[0]['create_time'])}) is already stored "
            'with amount -30.0, balance 970.0 and fee 0.0, but Shopee now returns amount -10.0, '
            'balance 990.0 and fee 0.0. Changed fields: amount, current_balance.'))
        self.assertTrue(state.break_stored_mismatch)  # the re-read mismatch, not a plain balance break

    def test_a_changed_amount_or_balance_is_a_mismatch_in_either_direction(self):
        # Every case differs from the stored amount -30 / balance 970 by +-20 in one field only (the other
        # stays equal), so each sign and each field must be caught on its own, not only through the sum.
        stored = self.chain(1000, [(10, T_FSF, -30)])
        self.assertTrue(self.sync_at(stored, self.start_ts + 3600))
        tx_id, created = stored[0]['transaction_id'], self.utc(stored[0]['create_time'])
        cases = [(-10.0, 970.0), (-50.0, 970.0), (-30.0, 990.0), (-30.0, 950.0)]
        for run, (amount, balance) in enumerate(cases, start=1):
            with self.subTest(amount=amount, balance=balance):
                changed = dict(stored[0], amount=amount, current_balance=balance)
                self.assertFalse(self.sync_at([changed], self.start_ts + 7200 + run))
                state = self.wallet_state
                self.assertEqual((state.break_count, state.break_tx_ref, state.break_stored_mismatch),
                                 (run, str(tx_id), True))
                field = 'current_balance' if amount == -30.0 else 'amount'
                self.assertEqual(state.break_info, (
                    f'Transaction {tx_id} ({created}) is already stored with amount -30.0, balance 970.0 '
                    f'and fee 0.0, but Shopee now returns amount {amount}, balance {balance} and fee 0.0. '
                    f'Changed fields: {field}.'))

    def test_the_same_transaction_id_in_another_store_is_not_a_stored_transaction(self):
        twin = self.env['omni.store'].create({
            'name': 'Wallet twin', 'channel': 'shopee', 'company_id': self.company.id,
            'shopee_shop_id': 'wallet-twin-sync',
        })
        items = self.chain(1000, [(10, T_FSF, -30), (20, T_FSF, -5)])
        # the twin store already holds the first transaction id with other values
        other = normalize_wallet_tx(dict(items[0], amount=-99.0, current_balance=1.0))
        twin_tx = self.Tx.sudo().create(twin._shopee_wallet_tx_vals(other))
        self.assertTrue(self.sync_at(items, self.start_ts + 3600))
        state = self.wallet_state
        self.assertEqual((state.break_count, state.break_tx_ref, state.break_stored_mismatch), (0, False, False))
        self.assertEqual(self.ledger().mapped('transaction_id'), [str(item['transaction_id']) for item in items])
        self.assertEqual((twin_tx.amount, twin_tx.current_balance), (-99.0, 1.0))  # the twin row is untouched

    def test_a_gap_at_an_unchanged_stored_transaction_is_a_plain_break_not_a_mismatch(self):
        t1, late, t2, reread = self.late_line_between_stored_transactions()
        self.assertFalse(self.sync_at(reread, self.start_ts + 7200))
        state = self.wallet_state
        self.assertEqual((state.break_count, state.break_tx_ref, state.break_stored_mismatch),
                         (1, str(t2['transaction_id']), False))
        self.assertEqual(state.break_info, (
            f"Transaction {t2['transaction_id']} ({self.utc(t2['create_time'])}, {T_FSF}, -5.0): "
            'Shopee balance 965.0, expected 963.0.'))
        self.assertEqual(self.ledger().mapped('transaction_id'),
                         [str(item['transaction_id']) for item in (t1, late, t2)])

    def test_a_stored_mismatch_keeps_the_valid_lines_before_it_and_stores_nothing_after_it(self):
        items = self.chain(1000, [(10, T_FSF, -30), (30, T_FSF, -5)])
        t1, t3 = items[0], items[1]
        self.assertTrue(self.sync_at([t1, t3], self.start_ts + 3600))
        early = self.raw_tx(T_FSF, -2, ts=self.start_ts + 20, balance=968)  # new, chains after T1
        changed = dict(t3, amount=-3.0)  # stored with -5.0: the chain is still consistent, the values are not
        after = self.raw_tx(T_FSF, -1, ts=self.start_ts + 40, balance=964)  # new, behind the mismatch
        self.assertFalse(self.sync_at([t1, early, changed, after], self.start_ts + 7200))
        state = self.wallet_state
        self.assertEqual(self.ledger().mapped('transaction_id'),
                         [str(item['transaction_id']) for item in (t1, early, t3)])  # the valid early line is kept
        self.assertEqual(state.last_create_time, self.utc(early['create_time']))  # the mark stops at the last good line
        self.assertEqual((state.break_tx_ref, state.break_stored_mismatch), (str(t3['transaction_id']), True))
        self.assertEqual(self.ledger().filtered(lambda tx: tx.transaction_id == str(t3['transaction_id'])).amount, -5.0)
        self.assertNotIn(str(after['transaction_id']), self.ledger().mapped('transaction_id'))

    def test_the_stored_mismatch_flag_clears_when_shopee_returns_the_stored_values_again(self):
        stored = self.store_then_break_on_changed_values()
        self.assertTrue(self.sync_at([stored], self.start_ts + 7300))
        state = self.wallet_state
        self.assertEqual((state.break_count, state.break_tx_ref, state.break_info, state.break_stored_mismatch),
                         (0, False, False, False))

    def test_a_later_plain_break_replaces_the_stored_mismatch_flag(self):
        stored = self.store_then_break_on_changed_values()
        later = self.raw_tx(T_FSF, -5, ts=self.start_ts + 30, balance=960)  # 970 - 5 = 965 would chain
        self.assertFalse(self.sync_at([stored, later], self.start_ts + 7300))
        state = self.wallet_state
        self.assertEqual((state.break_count, state.break_tx_ref, state.break_stored_mismatch),
                         (2, str(later['transaction_id']), False))

    def test_break_keeps_prefix_and_watermark(self):
        items = self.chain(0, [(10, T_FSF, -30), (20, T_FSF, -5), (30, T_FSF, -7), (40, T_FSF, -1)])
        items[2]['current_balance'] += 3  # Shopee shows a gap before the third transaction
        with self.serve(items):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(
            self.ledger().mapped('transaction_id'),
            [str(items[0]['transaction_id']), str(items[1]['transaction_id'])],
        )
        state = self.wallet_state
        self.assertEqual(state.last_create_time, self.utc(items[1]['create_time']))
        self.assertEqual((state.break_count, state.break_tx_ref), (1, str(items[2]['transaction_id'])))
        self.assertIn(str(items[2]['transaction_id']), state.break_info)

    def test_first_slice_break_stores_opening_with_prefix(self):
        items = self.chain(500, [(10, T_FSF, -30), (20, T_FSF, -5)])
        items[1]['current_balance'] += 1
        with self.serve(items):
            self.shopee_store._shopee_wallet_sync()
        state = self.wallet_state
        self.assertEqual((state.opening_set, state.opening_balance), (True, 500))
        self.assertEqual(len(self.ledger()), 1)

    def test_failure_before_commit_stores_nothing_then_resumes(self):
        items = self.chain(500, [(10, T_FSF, -30), (20, T_FSF, -5)])
        Store = type(self.shopee_store)
        original = Store._shopee_wallet_tx_vals
        calls = []

        def flaky(store, item, pre_start=False, chain_note=False):
            calls.append(item['transaction_id'])
            if len(calls) == 2:
                raise RuntimeError('crash after the opening balance was computed')
            return original(store, item, pre_start=pre_start, chain_note=chain_note)

        with self.serve(items), patch.object(Store, '_shopee_wallet_tx_vals', autospec=True, side_effect=flaky):
            with self.assertRaises(RuntimeError), self.env.cr.savepoint():
                self.shopee_store._shopee_wallet_sync()
        self.env.invalidate_all()
        self.assertFalse(self.wallet_state.opening_set)
        self.assertFalse(self.ledger())
        with self.serve(items):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(len(self.ledger()), 2)
        self.assertEqual(self.wallet_state.opening_balance, 500)

    def test_page_error_keeps_watermark(self):
        first_slice_from = self.start_ts - 3 * DAY
        second_slice_from = first_slice_from + 14 * DAY
        items = self.chain(0, [(10, T_FSF, -30), (12 * DAY, T_FSF, -5)])  # second item in the second slice
        self.failing.add((second_slice_from, 1))
        with self.serve(items):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(len(self.ledger()), 1)
        self.assertEqual(self.wallet_state.last_create_time, self.utc(second_slice_from))
        self.failing.clear()
        with self.serve(items):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(len(self.ledger()), 2)

    def test_third_break_alerts_once_for_one_valid_recipient(self):
        self.set_alert_user()
        items = self.chain(0, [(10, T_FSF, -30), (20, T_FSF, -5)])
        items[1]['current_balance'] += 3
        with self.serve(items):
            for _run in range(2):
                self.shopee_store._shopee_wallet_sync()
            self.assertFalse(self.alerts(ALERT_BREAK))
            self.shopee_store._shopee_wallet_sync()
            self.shopee_store._shopee_wallet_sync()
        activities = self.alerts(ALERT_BREAK)
        self.assertEqual(len(activities), 1)
        self.assertEqual(activities.user_id, self.accountant)
        self.assertEqual(self.wallet_state.break_count, 4)

    def test_busy_sync_skips(self):
        State = type(self.wallet_state)
        with self.serve(self.chain(0, [(10, T_FSF, -30)])), \
                patch.object(State, '_lock', autospec=True, return_value=False):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertFalse(self.ledger())
        self.assertFalse(self.requests)

    def test_a_slice_with_too_many_pages_is_split_until_it_fits(self):
        items = self.chain(1000, [(day * 86400 + 10, T_FSF, -1) for day in range(6)])
        with patch.object(shopee_const, 'WALLET_LIST_MAX_PAGES', 2):
            with self.serve(items):
                self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(len(self.ledger()), 6)

    def test_slice_size_recovers_after_a_dense_window(self):
        start = self.start_ts - PRE_START_SECONDS
        now = start + 3 * DAY
        attempts = []

        # A one-row page overflows until the two transactions fall in separate slices.
        items = [self.raw_tx(T_FSF, -1, ts=start + 10, balance=10),
                 self.raw_tx(T_FSF, -1, ts=start + DAY // 4 + 10, balance=9)]

        def pages(time_from, time_to, _page_no):
            attempts.append(time_to - time_from)
            window = [item for item in items if time_from <= item['create_time'] <= time_to]
            return {'transaction_list': window[:1], 'more': len(window) > 1}

        with patch.multiple(shopee_const, WALLET_LIST_MAX_WINDOW_DAYS=1, WALLET_LIST_MIN_SLICE_SECONDS=DAY // 4,
                            WALLET_LIST_MAX_PAGES=1), self.mock_wallet(pages), \
                patch(CLOCK, SimpleNamespace(time=lambda: now)):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(attempts, [DAY, DAY // 2, DAY // 4, DAY // 2, DAY, DAY, DAY // 4])
        self.assertEqual(self.wallet_state.last_create_time, self.utc(now))

    def test_a_slice_too_dense_at_one_hour_stops_and_alerts_once(self):
        self.set_alert_user()
        items = self.chain(1000, [(10 * k, T_FSF, -1) for k in range(6)])
        with patch.object(shopee_const, 'WALLET_LIST_MAX_PAGES', 2):
            with self.serve(items):
                self.shopee_store._shopee_wallet_sync()
                result = self.shopee_store._shopee_wallet_sync()
        self.assertFalse(result)
        # the empty slices before the dense hour are stored and move the watermark; it must stay before the
        # unread dense slice, whose items are not stored
        dense_from = self.utc(min(i['create_time'] for i in items))
        self.assertLessEqual(self.wallet_state.last_create_time, dense_from)
        self.assertFalse(self.Tx.search([('transaction_id', 'in', [str(i['transaction_id']) for i in items])]))
        activities = self.alerts(ALERT_STALLED)
        self.assertEqual(len(activities), 1)
        self.assertEqual(activities.summary, 'Shopee wallet sync stopped')
        self.assertFalse(self.alerts(ALERT_STALLED, self.shopee_store))  # never on the store
        # an accountant outside Omnichannel is the assignee and can open the alert on the sync state
        self.assertEqual(activities.user_id, self.accountant)
        self.assertFalse(self.accountant.has_group('omni_core.group_omni_user'))
        visible = self.env['mail.activity'].with_user(self.accountant).search([
            ('res_model', '=', self.wallet_state._name), ('res_id', '=', self.wallet_state.id)])
        self.assertEqual(visible, activities)
        self.assertTrue(self.wallet_state.with_user(self.accountant).has_access('read'))

    def test_wallet_transactions_created_in_batch_with_mail_nolog(self):
        pre = self.raw_tx(T_ESCROW_ADD, 70, ts=self.start_ts - 1, balance=1000, order_sn='990101PRE1')
        items = [pre] + self.chain(1000, [(10, T_FSF, -30), (20, T_ESCROW_ADD, 100)])
        created_batches = []
        original_create = type(self.Tx).create

        def spy_create(records, vals_list):
            created_batches.append((records.env.context.get('mail_create_nolog'), vals_list))
            return original_create(records, vals_list)

        with self.serve(items), patch.object(type(self.Tx), 'create', autospec=True, side_effect=spy_create):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())

        self.assertEqual(len(created_batches), 2)
        for mail_nolog, vals in created_batches:
            self.assertTrue(mail_nolog)
            self.assertIsInstance(vals, list)
        self.assertEqual(len(created_batches[0][1]), 1)
        self.assertEqual(len(created_batches[1][1]), 2)


class TestWalletCursorProgress(WalletSyncCase):

    def test_audit_cursor_progress(self):
        """#409: 21h slices with a 24h re-read must not move the cursor backwards across cron runs."""
        hour = 3600
        slice_seconds = 21 * hour
        caught_up_at = self.start_ts + 3 * DAY  # 17:00 UTC, matching the audit reproduction
        items = self.chain(1000, [(10, T_FSF, -30)])
        self.assertTrue(self.sync_at(items, caught_up_at))
        watermark = self.wallet_state.last_create_time
        self.assertEqual(watermark, self.utc(caught_up_at))
        self.assertFalse(self.wallet_state.sync_incomplete)

        store_type = type(self.shopee_store)
        original_list = store_type._shopee_wallet_list_window

        def split_to_21h(store, time_from, time_to):
            if time_to - time_from > slice_seconds:
                raise WalletListingIncomplete('audit forces 21 hour slices')
            return original_list(store, time_from, time_to)

        cursors = [watermark]
        unfinished = []
        # One saved slice per run, same clock: remaining work is the 24h overlap plus nothing new.
        for _run in range(8):
            with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                    patch.object(store_type, '_shopee_wallet_list_window', autospec=True, side_effect=split_to_21h), \
                    patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
                done = self.shopee_store._shopee_wallet_sync()
            state = self.wallet_state
            cursors.append(state.last_create_time)
            unfinished.append(done)
            self.assertGreaterEqual(
                state.last_create_time, cursors[-2],
                f'wallet sync cursor moved backwards: {cursors[-2]} -> {state.last_create_time}')
            if done:
                break
            self.assertFalse(done, 'sync reported caught up while the cursor is still behind')
            self.assertTrue(state.sync_resume_time, 'unfinished read must keep a resume point')
            self.assertLess(state.sync_resume_time, self.utc(caught_up_at))
        self.assertFalse(unfinished[0], 'the first budget-limited overlap run must stay unfinished')
        self.assertTrue(unfinished[-1], f'sync never caught up: cursors={cursors}')
        self.assertEqual(self.wallet_state.last_create_time, self.utc(caught_up_at))
        self.assertFalse(self.wallet_state.sync_resume_time)
        self.assertFalse(self.wallet_state.sync_incomplete)
        self.assertEqual(len(self.ledger()), 1)
        self.assertGreaterEqual(len(cursors), 3)


class TestWalletOpeningBoundary(WalletSyncCase):

    def test_first_ledger_row_must_chain_from_pre_start_balance(self):
        pre = self.raw_tx(T_ESCROW_ADD, 70, ts=self.start_ts - 1, balance=1000, order_sn='990101PRE1')
        first = self.chain(950, [(10, T_FSF, -30)])[0]
        self.assertFalse(self.sync_at([pre, first], self.start_ts + 900))
        state = self.wallet_state
        self.assertEqual(state.break_tx_ref, str(first['transaction_id']))
        self.assertEqual(state.break_snapshot['gap'], -50)
        self.assertFalse(state.opening_set)
        self.assertFalse(self.ledger())

    def test_first_ledger_row_checks_balance_from_an_earlier_run(self):
        pre = self.raw_tx(T_FSF, -30, ts=self.start_ts - 2 * DAY, balance=0)
        self.assertTrue(self.sync_at([pre], self.start_ts - 900))
        self.assertFalse(self.sync_at(self.chain(50, [(10, T_FSF, -30)]), self.start_ts + 900))
        self.assertEqual(self.wallet_state.break_snapshot['gap'], 50)
        self.assertFalse(self.ledger())

    def test_changing_start_after_empty_sync_requires_reset(self):
        self.assertTrue(self.sync_at([], self.start_ts + 900))
        store = self.shopee_store
        with self.assertRaisesRegex(UserError, 'Reset the wallet opening balance'):
            store.shopee_wallet_start_date = fields.Date.add(store.shopee_wallet_start_date, days=1)

    def test_changing_the_opening_cut_by_cutoff_or_timezone_requires_reset(self):
        store = self.shopee_store
        store.orders_cut_off_datetime = self.utc(self.start_ts + 3600)
        self.assertTrue(self.sync_at([], self.start_ts + 7200))
        with self.assertRaisesRegex(UserError, 'Reset the wallet opening balance'):
            store.orders_cut_off_datetime = False
        with self.assertRaisesRegex(UserError, 'Reset the wallet opening balance'):
            store.shop_tz = 'UTC'
        self.assertEqual(store.orders_cut_off_datetime, self.utc(self.start_ts + 3600))
        self.assertEqual(store.shop_tz, 'Asia/Ho_Chi_Minh')

    def test_timezone_frozen_even_when_cutoff_masks_midnight(self):
        store = self.shopee_store
        store.orders_cut_off_datetime = self.utc(self.start_ts + 10 * 3600)
        instant = self.start_ts + 27 * 3600
        row = self.raw_tx(T_FSF, -30, ts=instant, balance=970)
        self.assertTrue(self.sync_at([row], instant + 900))
        self.assertEqual(self.ledger().local_date, fields.Date.add(self.utc(instant).date(), days=1))
        with self.assertRaisesRegex(UserError, 'Reset the wallet opening balance'):
            store.shop_tz = 'UTC'
        self.assertEqual(store.shop_tz, 'Asia/Ho_Chi_Minh')
        self.wallet_state.action_reset_opening()
        store.shop_tz = 'UTC'
        self.assertTrue(self.sync_at([row], instant + 900))
        self.assertEqual(self.ledger().local_date, self.utc(instant).date())

    def test_edits_that_keep_the_opening_cut_are_saved_after_sync(self):
        store = self.shopee_store
        self.assertTrue(self.sync_at([], self.start_ts + 900))
        cut = store._shopee_wallet_start_utc()
        store.write({'orders_cut_off_datetime': self.utc(self.start_ts - 7200), 'shop_tz': 'Asia/Ho_Chi_Minh'})
        self.assertEqual(store._shopee_wallet_start_utc(), cut)
        self.assertEqual(store.orders_cut_off_datetime, self.utc(self.start_ts - 7200))

    def test_changing_start_after_pre_start_capture_requires_reset(self):
        row = self.raw_tx(T_FSF, -30, ts=self.start_ts - 3600, balance=970)
        self.assertTrue(self.sync_at([row], self.start_ts - 900))
        store = self.shopee_store
        self.assertFalse(self.wallet_state.opening_set)
        earlier = fields.Date.subtract(store.shopee_wallet_start_date, days=1)
        with self.assertRaisesRegex(UserError, 'Reset the wallet opening balance'):
            store.shopee_wallet_start_date = earlier
        self.wallet_state.action_reset_opening()
        store.shopee_wallet_start_date = earlier
        self.assertTrue(self.sync_at([row], self.start_ts + 900))
        self.assertTrue(self.sync_at([row], self.start_ts + 1800))
        self.assertEqual(self.ledger().mapped('transaction_id'), [str(row['transaction_id'])])


class TestWithdrawalStatusSync(WalletSyncCase):

    def pending_withdrawal(self, balance=50):
        return self.raw_tx(T_WD_CREATED, -50, ts=self.start_ts + 20, balance=balance,
                           status='PENDING', transaction_fee=2)

    def test_completion_recovers_existing_break_and_stores_following_row(self):
        self.shopee_store.orders_cut_off_datetime = self.utc(self.start_ts)
        pending = self.pending_withdrawal()
        self.assertTrue(self.sync_at([pending], self.start_ts + 3600))
        tx = self.ledger()
        tx.with_user(self.accountant)._process_one()
        review = (tx.state, tx.review_kind, tx.review_reason)
        self.assertEqual(review[:2], ('to_review', 'withdrawal_mixed'))

        state = self.wallet_state
        state.sudo().write({
            'break_count': 2, 'break_stored_mismatch': True, 'sync_incomplete': True,
            'break_tx_ref': tx.transaction_id,
        })
        completed = dict(pending, status='COMPLETED', buyer_name='Synthetic buyer')
        later = self.raw_tx(T_FSF, -5, ts=self.start_ts + 30, balance=45)
        with patch.object(self, 'shopee_store', self.shopee_store.with_user(self.cron_operator)):
            self.assertTrue(self.sync_at([completed, later], self.start_ts + 7200))
        self.assertEqual((state.break_count, state.break_stored_mismatch, state.sync_incomplete), (0, False, False))
        self.assertEqual(state.last_create_time, self.utc(self.start_ts + 7200))
        self.assertEqual(self.ledger().mapped('transaction_id'), [tx.transaction_id, str(later['transaction_id'])])
        self.assertEqual((tx.status, tx.raw_data), ('COMPLETED', normalize_wallet_tx(completed)['raw_data']))
        self.assertEqual((tx.state, tx.review_kind, tx.review_reason), review)
        self.assertFalse(tx.booking_ids)
        audit = tx.message_ids.filtered(lambda msg: 'PENDING' in msg.body and 'COMPLETED' in msg.body)
        self.assertEqual(len(audit), 1)

        with patch.object(type(tx), '_wallet_write', autospec=True) as wallet_write:
            self.assertTrue(self.sync_at([completed, later], self.start_ts + 7300))
        wallet_write.assert_not_called()
        self.assertEqual(len(self.ledger()), 2)
        self.assertFalse(tx.booking_ids)
        self.assertEqual(tx.message_ids.filtered(lambda msg: 'PENDING' in msg.body and 'COMPLETED' in msg.body), audit)

    def test_completion_keeps_the_booked_move_and_lines(self):
        self.shopee_store.write({'shopee_wallet_withdrawal_fee_enabled': True,
                                 'shopee_wallet_withdrawal_fee_account_id': self.fee_account.id})
        pending = self.pending_withdrawal(balance=-50)
        self.assertTrue(self.sync_at([pending], self.start_ts + 3600))
        tx = self.ledger()
        tx.with_user(self.accountant)._process_one()
        booking = tx.booking_id
        move = booking.move_id
        self.assertEqual((tx.state, move.state), ('booked', 'posted'))
        lines = move.line_ids.read(['account_id', 'debit', 'credit'])
        self.assertTrue(self.sync_at([dict(pending, status='COMPLETED')], self.start_ts + 7200))
        self.assertEqual((tx.status, tx.state, tx.booking_ids, move.state), ('COMPLETED', 'booked', booking, 'posted'))
        self.assertEqual(move.line_ids.read(['account_id', 'debit', 'credit']), lines)

    def test_completion_does_not_change_a_row_behind_a_break(self):
        earlier = self.raw_tx(T_FSF, -10, ts=self.start_ts + 10, balance=100)
        pending = self.pending_withdrawal()
        self.assertTrue(self.sync_at([earlier, pending], self.start_ts + 3600))
        tx = self.ledger()[-1]
        self.assertFalse(self.sync_at([dict(earlier, amount=-11), dict(pending, status='COMPLETED')],
                                      self.start_ts + 7200))
        self.assertEqual(self.wallet_state.break_tx_ref, str(earlier['transaction_id']))
        self.assertEqual((tx.status, tx.raw_data), ('PENDING', pending))

    def test_only_completion_without_other_changes_is_allowed(self):
        pending = self.pending_withdrawal()
        completed = self.raw_tx(T_WD_CREATED, -5, ts=self.start_ts + 30, balance=45)
        other = self.raw_tx(T_FSF, -5, ts=self.start_ts + 40, balance=40, status='PENDING')
        self.assertTrue(self.sync_at([pending, completed, other], self.start_ts + 3600))
        cases = (
            (pending, {'status': 'COMPLETED', 'transaction_fee': 3}, 'transaction_fee, status'),
            (pending, {'status': 'COMPLETED', 'amount': -49}, 'amount, status'),
            (pending, {'status': 'COMPLETED', 'current_balance': 51}, 'current_balance, status'),
            (pending, {'status': 'COMPLETED', 'description': '990101ALTERED1'}, 'status, extracted_order_sn'),
            (pending, {'status': 'FAILED'}, 'status'),
            (pending, {'status': 'CANCELLED'}, 'status'),
            (pending, {'status': 'UNKNOWN'}, 'status'),
            (completed, {'status': 'PENDING'}, 'status'),
            (other, {'status': 'COMPLETED'}, 'status'),
        )
        state = self.wallet_state
        for saved, changes, changed_fields in cases:
            with self.subTest(changes=changes, transaction_type=saved['transaction_type']):
                changed = [dict(row, **changes) if row is saved else row for row in (pending, completed, other)]
                self.assertFalse(self.sync_at(changed, self.start_ts + 7200))
                self.assertEqual((state.break_tx_ref, state.break_stored_mismatch),
                                 (str(saved['transaction_id']), True))
                self.assertIn(f'Changed fields: {changed_fields}.', state.break_info)
                self.assertIn(f"Status changed from {saved['status']} to {changes['status']}.", state.break_info)
                self.assertEqual(self.ledger().mapped('status'), ['PENDING', 'COMPLETED', 'PENDING'])


class TestWalletSyncStrict(WalletSyncCase):
    """A slice that was not read or checked whole is dropped whole (spec 5.3)."""

    def test_resync_detects_changed_withdrawal_fee(self):
        withdrawal = self.raw_tx(T_WD_CREATED, -50, ts=self.start_ts + 10, balance=50, transaction_fee=2)
        self.assertTrue(self.sync_at([withdrawal], self.start_ts + 3600))
        self.assertFalse(self.sync_at([dict(withdrawal, transaction_fee=3)], self.start_ts + 7200))
        state = self.wallet_state
        self.assertTrue(state.break_stored_mismatch)
        self.assertEqual(state.break_tx_ref, str(withdrawal['transaction_id']))
        self.assertEqual(self.ledger().transaction_fee, 2)

    def first_slice_from(self):
        return self.start_ts - 3 * DAY

    def test_empty_final_page_advances_only_after_the_whole_window(self):
        items = self.chain(100, [(10, T_FSF, -30), (20, T_FSF, -5)])
        pages = [
            {'transaction_list': items[:1], 'more': True},
            {'transaction_list': items[1:], 'more': True},
            {'transaction_list': [], 'more': False},
        ]
        now = self.start_ts + 3600
        with self.mock_wallet(lambda _start, _end, n: pages[n - 1]), patch(CLOCK, SimpleNamespace(time=lambda: now)):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(self.requests, [(self.first_slice_from(), n) for n in (1, 2, 3)])
        self.assertEqual(len(self.ledger()), 2)
        self.assertEqual(self.wallet_state.last_create_time, self.utc(now))

    def test_empty_middle_page_holds_checkpoint_and_retries_without_duplicates(self):
        now = self.start_ts + 3600
        self.assertTrue(self.sync_at([], now))
        self.assertEqual(self.wallet_state.last_create_time, self.utc(now))
        items = self.chain(100, [(3610, T_FSF, -30), (3620, T_FSF, -5)])
        pages = [
            {'transaction_list': items[:1], 'more': True},
            {'transaction_list': [], 'more': True},
            {'transaction_list': items[1:], 'more': False},
        ]
        self.requests.clear()
        with self.mock_wallet(lambda _start, _end, n: pages[n - 1]), \
                patch(CLOCK, SimpleNamespace(time=lambda: now + 60)), self.assertLogs(LOGGER, 'WARNING'):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertEqual([page for _, page in self.requests], [1, 2])
        self.assertFalse(self.ledger())
        self.assertTrue(self.wallet_state.sync_incomplete)
        self.assertEqual(self.wallet_state.last_create_time, self.utc(now))
        self.assertEqual(len(self.alerts(ALERT_FORMAT)), 1)
        self.assertTrue(self.sync_at(items, now + 60))
        self.assertFalse(self.wallet_state.sync_incomplete)
        self.assertEqual(self.wallet_state.last_create_time, self.utc(now + 60))
        self.assertEqual(len(self.ledger()), 2)

    def test_a_middle_page_without_more_keeps_the_watermark_before_the_slice(self):
        items = self.chain(0, [(10, T_FSF, -30), (20, T_FSF, -5), (30, T_FSF, -7)])

        def pages(time_from, _time_to, page_no):
            if time_from != self.first_slice_from():
                return {'transaction_list': [], 'more': False}
            if page_no == 1:
                return {'transaction_list': items[:2], 'more': True}
            return {'transaction_list': items[2:], 'more': 'yes'}  # a middle answer without a boolean more

        with self.mock_wallet(pages), self.assertLogs(LOGGER, 'WARNING') as logs:
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertFalse(self.ledger())
        self.assertFalse(self.wallet_state.last_create_time)
        self.assertEqual(len(self.alerts(ALERT_FORMAT)), 1)
        self.assertIn('ShopeeResponseFormatError', ' '.join(logs.output))
        self.assertIn('field more', ' '.join(logs.output))

    def test_an_empty_object_page_is_a_format_error_and_holds_the_watermark(self):
        with self.mock_wallet(lambda *_args: {}), self.assertLogs(LOGGER, 'WARNING') as logs:
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertFalse(self.wallet_state.last_create_time)
        self.assertEqual(self.requests, [(self.first_slice_from(), 1)])  # stopped at the first bad answer
        self.assertEqual(len(self.alerts(ALERT_FORMAT)), 1)
        self.assertIn('operation get_wallet_transaction_list', ' '.join(logs.output))

    def test_a_last_page_without_transaction_list_is_a_format_error(self):
        items = self.chain(0, [(10, T_FSF, -30), (20, T_FSF, -5)])

        def pages(time_from, _time_to, page_no):
            if time_from != self.first_slice_from():
                return {'transaction_list': [], 'more': False}
            if page_no == 1:
                return {'transaction_list': items, 'more': True}
            return {'more': False}  # the last page lost its transaction_list

        with self.mock_wallet(pages), self.assertLogs(LOGGER, 'WARNING') as logs:
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertFalse(self.ledger())
        self.assertFalse(self.wallet_state.opening_set)
        self.assertFalse(self.wallet_state.last_create_time)
        self.assertIn('field transaction_list', ' '.join(logs.output))
        self.assertEqual(len(self.alerts(ALERT_FORMAT)), 1)

    def test_a_format_error_in_the_second_slice_keeps_the_first_slice_and_one_alert(self):
        self.set_alert_user()
        second_from = self.first_slice_from() + 14 * DAY
        items = self.chain(0, [(10, T_FSF, -30), (20, T_FSF, -5)])

        def pages(time_from, time_to, _page_no):
            if time_from > self.start_ts + DAY:  # the second slice, and the same slice of the next run (overlap)
                return {'transaction_list': [], 'more': 'maybe'}
            window = [dict(i) for i in items if time_from <= i['create_time'] <= time_to]
            return {'transaction_list': window, 'more': False}

        with self.mock_wallet(pages):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(len(self.ledger()), 2)  # first slice kept
        self.assertEqual(self.wallet_state.last_create_time, self.utc(second_from))
        self.assertEqual(len(self.alerts(ALERT_FORMAT)), 1)  # two runs, one open activity

    def test_one_invalid_item_drops_the_whole_slice(self):
        items = self.chain(500, [(10, T_FSF, -30), (20, T_FSF, -5), (30, T_FSF, -1)])
        del items[1]['amount']
        with self.serve(items), self.assertLogs(LOGGER, 'WARNING') as logs:
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertFalse(self.Tx.search([('store_id', '=', self.shopee_store.id)]))  # not even the valid first item
        state = self.wallet_state
        self.assertFalse(state.opening_set)  # the opening is never set from a slice that failed
        self.assertFalse(state.last_create_time)
        self.assertIn('WalletFormatError, field amount', ' '.join(logs.output))
        self.assertEqual(len(self.alerts(ALERT_FORMAT)), 1)

    def test_conflicting_duplicates_across_pages_hold_the_watermark(self):
        items = self.chain(0, [(10, T_FSF, -30), (20, T_FSF, -5)])

        def pages(_time_from, _time_to, page_no):
            if page_no == 1:
                return {'transaction_list': items, 'more': True}
            duplicate = dict(items[0], transaction_fee=1)
            return {'transaction_list': [duplicate], 'more': False}

        with self.mock_wallet(pages):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertFalse(self.ledger())
        self.assertFalse(self.wallet_state.last_create_time)
        self.assertEqual(len(self.alerts(ALERT_FORMAT)), 1)

    def test_missing_amount_does_not_become_a_skipped_zero_transaction(self):
        items = self.chain(0, [(10, T_FSF, -30)])
        del items[0]['amount']
        with self.serve(items):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertFalse(self.Tx.search([('transaction_id', '=', str(items[0]['transaction_id']))]))
        self.assertFalse(self.Tx.search([('store_id', '=', self.shopee_store.id)]))

    def test_alert_and_log_carry_no_payload(self):
        items = self.chain(500, [(10, T_FSF, -30), (20, T_FSF, -5)])
        items[0]['reason'] = MARKER
        items[1]['description'] = MARKER
        items[1]['amount'] = MARKER  # not a number: the format error names the field, never the value
        self.set_alert_user()
        with self.serve(items), self.assertLogs(LOGGER, 'WARNING') as logs:
            self.shopee_store._shopee_wallet_sync()
        activities = self.alerts(ALERT_FORMAT)
        self.assertEqual(len(activities), 1)
        self.assertNotIn(MARKER, activities.note or '')
        self.assertNotIn(MARKER, activities.summary or '')
        self.assertNotIn(MARKER, ' '.join(logs.output))
        self.assertIn('field amount', ' '.join(logs.output))
        self.assertIn('amount', activities.note)
        self.assertNotIn(self.shopee_store.name, ' '.join(logs.output))  # the store id, not its name

    def test_api_error_log_has_no_request_id(self):
        self.failing.add((self.first_slice_from(), 1))
        with self.serve([]), self.assertLogs(LOGGER, 'WARNING') as logs:
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        text = ' '.join(logs.output)
        self.assertIn('ShopeeAPIError', text)
        self.assertIn('get_wallet_transaction_list', text)
        self.assertNotIn('REQID990101', text)
        self.assertNotIn('error_server', text)
        self.assertFalse(self.alerts(ALERT_FORMAT))
        self.assertFalse(self.wallet_state.last_create_time)

    def test_a_database_error_inside_the_listing_is_not_swallowed(self):
        Store = type(self.shopee_store)
        cr = self.env.cr

        def broken(_store, _time_from, _time_to):
            cr.execute('SELECT 1/0')  # a real PostgreSQL error, not a Shopee one
            return []

        with patch.object(Store, '_shopee_wallet_list_window', broken), mute_logger('odoo.sql_db'):
            with self.assertRaises(psycopg2.Error), cr.savepoint():
                self.shopee_store._shopee_wallet_sync()
                # reached only when the sync swallowed the error: fail cleanly and roll the savepoint back
                self.fail('the sync returned instead of letting the PostgreSQL error escape')
        # the savepoint is rolled back: the aborted transaction is usable again
        self.env.invalidate_all()
        self.assertFalse(self.wallet_state.last_create_time)  # the watermark did not move
        self.assertFalse(self.Tx.search([('store_id', '=', self.shopee_store.id)]))  # nothing half written

    def test_a_retryable_job_error_is_not_swallowed(self):
        Store = type(self.shopee_store)

        def busy(_store, _time_from, _time_to):
            raise RetryableJobError('the store is busy, retry the job later')

        with patch.object(Store, '_shopee_wallet_list_window', busy):
            with self.assertRaises(RetryableJobError):
                self.shopee_store._shopee_wallet_sync()
        self.assertFalse(self.wallet_state.last_create_time)
        self.assertFalse(self.alerts(ALERT_FORMAT))
        self.assertFalse(self.alerts(ALERT_STALLED))

    def test_the_sync_resolves_stalled_and_format_alerts_after_a_full_read(self):
        self.set_alert_user()
        with self.serve([]):
            self.failing.add((self.first_slice_from(), 1))
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        state = self.wallet_state
        alerts = self.env['omni.shopee.wallet.alert']
        alerts._notify(state, ALERT_FORMAT, 'format', 'note')
        alerts._notify(state, ALERT_STALLED, 'stalled', 'note')
        alerts._notify(state, ALERT_BREAK, 'break', 'note')
        self.failing.clear()
        with self.serve([]):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertFalse(self.alerts(ALERT_FORMAT))
        self.assertFalse(self.alerts(ALERT_STALLED))
        self.assertEqual(len(self.alerts(ALERT_BREAK)), 1)  # only the manager's acceptance (Task 7) closes it

    def test_the_sync_reads_the_ledger_like_superuser_without_sudo(self):
        """Reads (anchor, duplicate lookup) run with the cron user's rights and see what superuser sees."""
        items = self.chain(1000, [(10, T_FSF, -30), (20, T_FSF, -5)])
        with self.serve(items):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
            store = self.shopee_store.with_user(self.cron_operator)
            state = store._shopee_wallet_state()
            first = {'create_time': items[1]['create_time'], 'transaction_id': str(items[1]['transaction_id'])}
            as_user = store._shopee_wallet_anchor(state, first)
            as_root = self.shopee_store._shopee_wallet_anchor(self.wallet_state, first)
            self.assertEqual(as_user, as_root)
            self.assertEqual(as_user, 970)
            self.assertTrue(store._shopee_wallet_sync())  # a second run as the cron user adds nothing
        self.assertEqual(len(self.ledger()), 2)

    def test_the_sync_as_the_cron_user_writes_through_narrow_grants_only(self):
        items = self.chain(1000, [(10, T_FSF, -30)])
        store = self.shopee_store.with_user(self.cron_operator)
        with self.serve(items):
            self.assertTrue(store._shopee_wallet_sync())
        self.assertEqual(len(self.ledger()), 1)
        with self.assertRaises(AccessError):
            self.wallet_state.with_user(self.cron_operator).write({'break_count': 9})  # the state stays read-only

    def test_overlap_re_read_with_conflicting_order_sn_breaks_sync(self):
        """Same transaction_id in a subsequent window with a different order_sn must break, not be accepted."""
        first_now = self.start_ts + 60 * 60
        second_now = self.start_ts + 2 * 60 * 60
        tx1 = self.raw_tx(T_ESCROW_ADD, 100, ts=self.start_ts + 10, balance=1100, order_sn='990101ORD_A')
        with self.serve([tx1]), patch(CLOCK, SimpleNamespace(time=lambda: first_now)):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(self.ledger().order_sn, '990101ORD_A')

        # Second window returns the exact same transaction_id and amounts, but a different order_sn.
        conflicting = dict(tx1, order_sn='990101ORD_B')
        with self.serve([conflicting]), patch(CLOCK, SimpleNamespace(time=lambda: second_now)):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        state = self.wallet_state
        self.assertTrue(state.break_stored_mismatch)
        self.assertTrue(state.sync_incomplete)
        self.assertEqual(state.break_tx_ref, str(tx1['transaction_id']))
        self.assertEqual(self.ledger().order_sn, '990101ORD_A')


class TestWalletCalendar(WalletSyncCase):

    def test_equivalent_timezone_keeps_calendar(self):
        store = self.shopee_store
        store.shop_tz = 'UTC'
        self.assertTrue(self.sync_at([], self.start_ts + DAY))
        cut = store._shopee_wallet_start_utc()
        store.shop_tz = 'Etc/UTC'
        self.assertEqual(store._shopee_wallet_start_utc(), cut)
        self.assertEqual(store.shop_tz, 'Etc/UTC')

    def test_posted_calendar_transition_preserves_overlap_and_move(self):
        store = self.shopee_store
        store.orders_cut_off_datetime = self.utc(self.start_ts + 10 * 3600)
        items = self.chain(1000, [(27 * 3600, T_FSF, -30), (42 * 3600, T_FSF, -10), (75 * 3600, T_FSF, -5)])
        self.make_order('990101CALENDAR', 100)
        for item in items:
            item['order_sn'] = '990101CALENDAR'
        checkpoint = self.start_ts + 64 * 3600
        early = self.start_ts + 43 * 3600
        self.assertTrue(self.sync_at(items[:2], early))
        first, second = self.ledger()
        first._process_one()
        second._process_one()
        move = first.booking_id.move_id
        self.assertEqual(move.state, 'posted')
        cut = store._shopee_wallet_start_utc()
        with self.assertRaisesRegex(ValueError, 'stored wallet day'):
            store._shopee_wallet_transition('UTC', self.utc(early))
        self.assertEqual(store.shop_tz, 'Asia/Ho_Chi_Minh')
        with self.assertRaises(UserError):
            store.with_context(wallet_transition=True).write({'shop_tz': 'UTC'})
        self.assertTrue(self.sync_at(items[:2], checkpoint))
        with self.assertRaises(ValueError):
            store._shopee_wallet_transition('UTC', self.utc(checkpoint - DAY))
        self.assertEqual(store.shop_tz, 'Asia/Ho_Chi_Minh')
        store._shopee_wallet_transition('UTC', self.utc(checkpoint))
        self.assertEqual(self.wallet_state.last_create_time, self.utc(checkpoint))
        self.assertEqual(store._shopee_wallet_start_utc(), cut)
        self.assertTrue(self.sync_at(items, self.start_ts + 76 * 3600))
        self.assertEqual(self.ledger()[:2], first | second)
        self.assertEqual(first.booking_id.move_id, move)
        self.assertEqual(move.state, 'posted')
        self.assertEqual(self.ledger().mapped('local_date'), [date(2026, 9, 2), date(2026, 9, 2), date(2026, 9, 3)])

    def test_wallet_calendar_blocks_timezone_change_even_when_opening_cut_is_unchanged(self):
        """Changing shop_tz after a checkpoint is blocked even if order cut-off keeps the opening cut unchanged."""
        self.shopee_store.write({
            'shop_tz': 'Asia/Ho_Chi_Minh',
            'shopee_escrow_start_date': date(2026, 10, 1),
            'shopee_wallet_start_date': date(2026, 10, 1),
            'orders_cut_off_datetime': datetime(2026, 10, 1, 3, 0, 0),
        })
        self.assertEqual(self.shopee_store._shopee_wallet_start_utc(), datetime(2026, 10, 1, 3, 0, 0))
        tx_ts = int(datetime(2026, 10, 2, 20, 0, 0, tzinfo=timezone.utc).timestamp())
        tx_item = self.raw_tx(T_FSF, -100, ts=tx_ts, balance=900)
        self.assertTrue(self.sync_at([tx_item], tx_ts + 60))
        first_tx = self.ledger()
        self.assertEqual(first_tx.local_date, date(2026, 10, 3))

        # Switching to UTC keeps _shopee_wallet_start_utc() at 03:00 UTC, but would flip 20:00 UTC to Oct 2.
        with self.assertRaises(UserError):
            self.shopee_store.write({'shop_tz': 'UTC'})
        self.assertEqual(self.shopee_store.shop_tz, 'Asia/Ho_Chi_Minh')

        # Moving the opening cut via orders_cut_off_datetime is also blocked.
        with self.assertRaises(UserError):
            self.shopee_store.write({'orders_cut_off_datetime': datetime(2026, 10, 1, 4, 0, 0)})

        # A no-op timezone write keeps both the cut and calendar intact and succeeds.
        self.shopee_store.write({'shop_tz': 'Asia/Ho_Chi_Minh'})

        # After resetting the opening balance, changing shop_tz is allowed again.
        self.wallet_state.with_user(self.manager).action_reset_opening()
        self.shopee_store.write({'shop_tz': 'UTC'})
        self.assertEqual(self.shopee_store.shop_tz, 'UTC')

    def test_cutoff_edit_without_moving_opening_cut_or_calendar_is_allowed(self):
        """Editing orders_cut_off_datetime before local midnight keeps the opening cut and calendar unchanged."""
        self.shopee_store.write({
            'shop_tz': 'Asia/Ho_Chi_Minh',
            'shopee_escrow_start_date': date(2026, 10, 1),
            'shopee_wallet_start_date': date(2026, 10, 1),
            'orders_cut_off_datetime': datetime(2026, 9, 20, 0, 0, 0),
        })
        # Empty sync sets the checkpoint without opening_set.
        sync_now = int(datetime(2026, 10, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp())
        self.assertTrue(self.sync_at([], sync_now))
        self.assertTrue(self.wallet_state.last_create_time)

        # Cut-off still precedes local midnight (2026-09-30 17:00 UTC): write succeeds.
        self.shopee_store.write({'orders_cut_off_datetime': datetime(2026, 9, 25, 0, 0, 0)})
        self.assertEqual(self.shopee_store.orders_cut_off_datetime, datetime(2026, 9, 25, 0, 0, 0))

        # Even with only an empty checkpoint, changing shop_tz is blocked until reset.
        with self.assertRaises(UserError):
            self.shopee_store.write({'shop_tz': 'UTC'})
        self.wallet_state.with_user(self.manager).action_reset_opening()
        self.shopee_store.write({'shop_tz': 'UTC'})
        self.assertEqual(self.shopee_store.shop_tz, 'UTC')
