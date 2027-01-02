# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name
"""Wallet sync cursor progress, resume, overlap replay and upgrade NULL handling."""
from datetime import timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from odoo import fields

from odoo.addons.omni_shopee import const as shopee_const  # pylint: disable=import-error,no-name-in-module

from ..const import OVERLAP_SECONDS, PRE_START_SECONDS, T_ESCROW_ADD, T_FSF
from ..models.omni_store_wallet_sync import WalletListingIncomplete
from .common import WalletSyncCase

DAY = 86400
CLOCK = 'odoo.addons.omni_shopee_wallet.models.omni_store_wallet_sync.time'


class TestWalletCursorProgress(WalletSyncCase):

    def state(self):
        self.env.invalidate_all()
        return self.shopee_store._shopee_wallet_state()

    def split_to(self, slice_seconds):
        store_type = type(self.shopee_store)
        original_list = store_type._shopee_wallet_list_window

        def limited(store, time_from, time_to):
            if time_to - time_from > slice_seconds:
                raise WalletListingIncomplete('audit forces a short slice')
            return original_list(store, time_from, time_to)

        return patch.object(store_type, '_shopee_wallet_list_window', autospec=True, side_effect=limited)

    def ledger_ids(self):
        return self.ledger().mapped('transaction_id')

    def test_audit_cursor_progress(self):
        """#409: 21h slices with a 24h re-read must not move the cursor backwards across cron runs."""
        hour = 3600
        caught_up_at = self.start_ts + 3 * DAY  # 17:00 UTC, matching the audit reproduction
        items = self.chain(1000, [(10, T_FSF, -30)])
        self.assertTrue(self.sync_at(items, caught_up_at))
        watermark = self.state().last_create_time
        self.assertEqual(watermark, self.utc(caught_up_at))

        store_type = type(self.shopee_store)
        cursors = [watermark]
        unfinished = []
        for _run in range(8):
            with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                    self.split_to(21 * hour), \
                    patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
                done = self.shopee_store._shopee_wallet_sync()
            state = self.state()
            cursors.append(state.last_create_time)
            unfinished.append(done)
            self.assertGreaterEqual(
                state.last_create_time, cursors[-2],
                f'wallet sync cursor moved backwards: {cursors[-2]} -> {state.last_create_time}')
            if done:
                self.assertEqual(state.last_create_time, self.utc(caught_up_at))
                self.assertFalse(state.sync_incomplete)
                break
            self.assertEqual(state.last_create_time, watermark)
            self.assertTrue(state.sync_resume_time)
            self.assertTrue(state.sync_incomplete)
            self.assertLess(state.sync_resume_time, self.utc(caught_up_at))
        self.assertFalse(unfinished[0], 'the first budget-limited overlap run must stay unfinished')
        self.assertTrue(unfinished[-1], f'sync never caught up: cursors={cursors}')
        self.assertFalse(self.state().sync_resume_time)
        self.assertFalse(self.state().sync_incomplete)
        self.assertEqual(self.ledger_ids(), [str(items[0]['transaction_id'])])
        self.assertGreaterEqual(len(cursors), 3)

    def test_cron_cursor_advances_while_new_rows_arrive(self):
        """Several cron passes with the clock moving forward keep every boundary row and advance the cursor."""
        self.enable_sync()
        first_now = self.start_ts + 2 * DAY
        items = self.chain(1000, [
            (10, T_FSF, -30),
            (DAY, T_FSF, -5),
            (2 * DAY, T_FSF, -1),
        ])
        self.assertTrue(self.sync_at(items[:1], first_now))
        cursors = [self.state().last_create_time]
        seen = set(self.ledger_ids())
        for step in range(1, 4):
            now = first_now + step * DAY
            arrived = items[:step + 1]
            with self.serve(arrived), patch(CLOCK, SimpleNamespace(time=lambda now=now: now)), \
                    patch.object(shopee_const, 'WALLET_LIST_MAX_WINDOW_DAYS', 1):
                self.cron_env()._cron_shopee_wallet()
            state = self.state()
            self.assertGreaterEqual(state.last_create_time, cursors[-1])
            cursors.append(state.last_create_time)
            seen.update(self.ledger_ids())
        self.assertGreater(cursors[-1], cursors[0])
        self.assertEqual(sorted(seen), sorted(str(item['transaction_id']) for item in items))
        self.assertGreaterEqual(len(cursors), 4)

    def test_slice_boundary_transactions_are_stored_by_id(self):
        first_from = self.start_ts - PRE_START_SECONDS
        boundary = first_from + DAY
        items = self.chain(1000, [
            (first_from - self.start_ts, T_ESCROW_ADD, 10),
            (boundary - self.start_ts, T_FSF, -5),
            (boundary - self.start_ts + 1, T_FSF, -1),
        ])
        now = boundary + DAY
        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: now)), \
                patch.object(shopee_const, 'WALLET_LIST_MAX_WINDOW_DAYS', 1):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        stored = set(self.Tx.search([('store_id', '=', self.shopee_store.id)]).mapped('transaction_id'))
        self.assertEqual(stored, {str(item['transaction_id']) for item in items})

    def test_finished_resume_replays_overlap_and_late_row(self):
        hour = 3600
        caught_up_at = self.start_ts + 3 * DAY
        first = self.chain(1000, [(10, T_FSF, -30)])
        self.assertTrue(self.sync_at(first, caught_up_at))
        store_type = type(self.shopee_store)
        with self.serve(first), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                self.split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertTrue(self.state().sync_resume_time)
        late = self.raw_tx(T_FSF, -2, ts=caught_up_at - 2 * hour, balance=968)
        items = first + [late]
        for _run in range(8):
            with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                    self.split_to(21 * hour), \
                    patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
                if self.shopee_store._shopee_wallet_sync():
                    break
        self.assertFalse(self.state().sync_resume_time)
        self.requests.clear()
        later = caught_up_at + hour
        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: later)):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(self.requests[0][0], caught_up_at - OVERLAP_SECONDS)
        self.assertIn(str(late['transaction_id']), self.ledger_ids())

    def test_stale_resume_rereads_overlap_and_late_row(self):
        hour = 3600
        caught_up_at = self.start_ts + 3 * DAY
        first = self.chain(1000, [(10, T_FSF, -30)])
        self.assertTrue(self.sync_at(first, caught_up_at))
        store_type = type(self.shopee_store)
        with self.serve(first), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                self.split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertTrue(self.state().sync_resume_time)
        late = self.raw_tx(T_FSF, -2, ts=caught_up_at - 10 * hour, balance=968)
        self.state().sudo().write({
            'sync_resume_date': fields.Datetime.now() - timedelta(seconds=OVERLAP_SECONDS + 60),
        })
        later = caught_up_at + OVERLAP_SECONDS + hour
        self.requests.clear()
        with self.serve(first + [late]), patch(CLOCK, SimpleNamespace(time=lambda: later)), \
                self.split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.shopee_store._shopee_wallet_sync()
        self.assertEqual(self.requests[0][0], caught_up_at - OVERLAP_SECONDS)
        self.assertIn(str(late['transaction_id']), self.ledger_ids())

    def test_continue_next_slice_runs_when_budget_remains(self):
        items = self.chain(1000, [(10, T_FSF, -30), (DAY + 10, T_FSF, -5)])
        now = self.start_ts + 2 * DAY
        store_type = type(self.shopee_store)
        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: now)), \
                patch.object(shopee_const, 'WALLET_LIST_MAX_WINDOW_DAYS', 1), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=True) as progress:
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertGreaterEqual(progress.call_count, 1)
        self.assertEqual(self.ledger_ids(), [str(item['transaction_id']) for item in items])
        self.assertEqual(self.state().last_create_time, self.utc(now))
        self.assertFalse(self.state().sync_resume_time)

    def test_resume_clears_on_error_break_reset_transition_and_disable(self):
        hour = 3600
        caught_up_at = self.start_ts + 3 * DAY
        items = self.chain(1000, [(11 * hour, T_FSF, -30)])
        self.shopee_store.orders_cut_off_datetime = self.utc(self.start_ts + 10 * hour)
        self.assertTrue(self.sync_at(items, caught_up_at))
        self.assertTrue(self.state().opening_set)
        store_type = type(self.shopee_store)

        def leave_resume():
            with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                    self.split_to(21 * hour), \
                    patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
                self.assertFalse(self.shopee_store._shopee_wallet_sync())
            self.assertTrue(self.state().sync_resume_time)

        leave_resume()
        self.failing.add((caught_up_at - 3 * hour, 1))
        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                self.split_to(21 * hour):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.failing.clear()
        self.assertFalse(self.state().sync_resume_time)

        leave_resume()
        resume_ts = int(self.state().sync_resume_time.replace(tzinfo=timezone.utc).timestamp())
        broken = self.raw_tx(T_FSF, -1, ts=resume_ts + 10, balance=1)
        with self.serve(items + [broken]), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                self.split_to(21 * hour):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertFalse(self.state().sync_resume_time)

        self.wallet_state.sudo().write({
            'break_count': 0, 'break_tx_ref': False, 'break_info': False, 'sync_incomplete': False,
            'break_stored_mismatch': False,
        })
        leave_resume()
        self.shopee_store.shopee_wallet_sync_enabled = False
        self.assertFalse(self.state().sync_resume_time)
        self.shopee_store.shopee_wallet_sync_enabled = True

        self.shopee_store.shopee_wallet_sync_enabled = False
        transition_now = self.start_ts + 88 * hour
        self.state().sudo().write({'sync_incomplete': False, 'break_count': 0, 'break_tx_ref': False})
        self.assertTrue(self.sync_at(items, transition_now))
        checkpoint = self.state().last_create_time
        self.state().sudo().write({
            'sync_resume_time': checkpoint, 'sync_resume_date': fields.Datetime.now(), 'sync_incomplete': False,
        })
        self.shopee_store._shopee_wallet_transition('UTC', checkpoint)
        self.assertFalse(self.state().sync_resume_time)

        self.wallet_state.with_user(self.manager).action_reset_opening()
        self.assertFalse(self.state().sync_resume_time)
        self.assertFalse(self.state().sync_resume_date)

    def test_upgrade_null_resume_uses_overlap(self):
        items = self.chain(1000, [(10, T_FSF, -30)])
        now = self.start_ts + DAY
        self.assertTrue(self.sync_at(items, now))
        self.env.cr.execute(
            'UPDATE omni_shopee_wallet_sync_state SET sync_resume_time = NULL, sync_resume_date = NULL '
            'WHERE id = %s',
            [self.wallet_state.id],
        )
        self.env.invalidate_all()
        self.assertFalse(self.state().sync_resume_time)
        self.requests.clear()
        later = now + 60
        self.assertTrue(self.sync_at(items, later))
        self.assertEqual(self.requests[0][0], max(self.start_ts, now - OVERLAP_SECONDS))
        self.assertEqual(self.ledger_ids(), [str(items[0]['transaction_id'])])

    def test_late_row_after_forward_slice_is_reread(self):
        """P1: a slice that advances the cursor must still re-read the 24h overlap on the next run."""
        hour = 3600
        watermark = self.start_ts + DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 19 * hour)), \
                self.split_to(42 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(self.state().last_create_time, self.utc(watermark + 18 * hour))
        late = self.raw_tx(T_FSF, -10, ts=watermark + 17 * hour, balance=-10)
        for now in (watermark + 42 * hour, watermark + 43 * hour):
            with self.serve([late]), patch(CLOCK, SimpleNamespace(time=lambda now=now: now)):
                self.assertTrue(self.shopee_store._shopee_wallet_sync())
            self.assertEqual(self.ledger_ids(), [str(late['transaction_id'])])
        self.assertEqual(len(self.ledger()), 1)

    def test_budget_stop_keeps_reconciliation_pending(self):
        """P2: a cron timeout leaves the day pending until the missing wallet row is synchronized."""
        hour = 3600
        day_start = self.start_ts + DAY  # 2026-09-02 00:00 Asia/Ho_Chi_Minh
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(day_start),
        })
        item = self.raw_tx(T_FSF, -10, ts=day_start + hour, balance=-10)
        store_type = type(self.shopee_store)
        with self.serve([item]), patch(CLOCK, SimpleNamespace(time=lambda: day_start + 2 * hour)), \
                self.split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            done = self.shopee_store._shopee_wallet_sync()
        state = self.state()
        self.assertFalse(done)
        self.assertTrue(state.sync_incomplete)
        self.assertFalse(self.ledger())
        day = self.shopee_store._shopee_local_date(self.utc(day_start))
        checks = self.env['omni.shopee.wallet.balance.check']._recompute(self.shopee_store, day, day)
        self.assertEqual(checks.status, 'pending')
        self.assertTrue(self.env['omni.shopee.wallet.dirty.date'].sudo().search([
            ('store_id', '=', self.shopee_store.id), ('date', '=', day)]))
        with self.serve([item]), patch(CLOCK, SimpleNamespace(time=lambda: day_start + 2 * hour)):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(self.ledger_ids(), [str(item['transaction_id'])])
        self.assertFalse(self.state().sync_incomplete)
        self.ledger()._process_one()
        checks = self.env['omni.shopee.wallet.balance.check']._recompute(self.shopee_store, day, day)
        self.assertEqual(checks.status, 'ok')
        with self.serve([item]), patch(CLOCK, SimpleNamespace(time=lambda: day_start + 3 * hour)):
            self.assertTrue(self.shopee_store._shopee_wallet_sync())
        self.assertEqual(len(self.ledger()), 1)
