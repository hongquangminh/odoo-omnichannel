# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Wallet sync cursor progress, resume, overlap replay and upgrade NULL handling."""
from datetime import timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError

from odoo.addons.omni_shopee import const as shopee_const  # pylint: disable=import-error,no-name-in-module

from ..const import ALERT_BREAK, OVERLAP_SECONDS, PRE_START_SECONDS, T_ESCROW_ADD, T_FSF
from ..models.omni_store_wallet_sync import WalletListingIncomplete
from .common import WalletSyncCase

DAY = 86400
CLOCK = 'odoo.addons.omni_shopee_wallet.models.omni_store_wallet_sync.time'


class TestWalletCursorProgress(WalletSyncCase):
    """Cursor progress, overlap replay, and unfinished-sync reconciliation."""

    def _sync_state(self):
        """Return the store sync state after dropping cached field values."""
        self.env.invalidate_all()
        return self._wallet_state_record()

    def _split_to(self, slice_seconds):
        """Force wallet listing to split any window longer than ``slice_seconds``."""
        store_type = type(self.shopee_store)
        original_list = getattr(store_type, '_shopee_wallet_list_window')

        def limited(store, time_from, time_to):
            if time_to - time_from > slice_seconds:
                raise WalletListingIncomplete('audit forces a short slice')
            return original_list(store, time_from, time_to)

        return patch.object(store_type, '_shopee_wallet_list_window', autospec=True, side_effect=limited)

    def _ledger_ids(self):
        """Transaction IDs currently stored for the test store."""
        return self.ledger().mapped('transaction_id')

    def _wallet_sync(self):
        """Run one wallet sync for the test store."""
        return getattr(self.shopee_store, '_shopee_wallet_sync')()

    def _wallet_state_record(self):
        """Sync-state row of the test store."""
        return getattr(self.shopee_store, '_shopee_wallet_state')()

    def test_audit_cursor_progress(self):
        """#409: 21h slices with a 24h re-read must not move the cursor backwards across cron runs."""
        hour = 3600
        caught_up_at = self.start_ts + 3 * DAY  # 17:00 UTC, matching the audit reproduction
        items = self.chain(1000, [(10, T_FSF, -30)])
        self.assertTrue(self.sync_at(items, caught_up_at))
        watermark = self._sync_state().last_create_time
        self.assertEqual(watermark, self.utc(caught_up_at))

        store_type = type(self.shopee_store)
        cursors = [watermark]
        unfinished = []
        for _run in range(8):
            with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                    self._split_to(21 * hour), \
                    patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
                done = self._wallet_sync()
            state = self._sync_state()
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
        self.assertFalse(self._sync_state().sync_resume_time)
        self.assertFalse(self._sync_state().sync_incomplete)
        self.assertEqual(self._ledger_ids(), [str(items[0]['transaction_id'])])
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
        cursors = [self._sync_state().last_create_time]
        seen = set(self._ledger_ids())
        for step in range(1, 4):
            now = first_now + step * DAY
            arrived = items[:step + 1]
            with self.serve(arrived), patch(CLOCK, SimpleNamespace(time=lambda now=now: now)), \
                    patch.object(shopee_const, 'WALLET_LIST_MAX_WINDOW_DAYS', 1):
                getattr(self.cron_env(), '_cron_shopee_wallet')()
            state = self._sync_state()
            self.assertGreaterEqual(state.last_create_time, cursors[-1])
            cursors.append(state.last_create_time)
            seen.update(self._ledger_ids())
        self.assertGreater(cursors[-1], cursors[0])
        self.assertEqual(sorted(seen), sorted(str(item['transaction_id']) for item in items))
        self.assertGreaterEqual(len(cursors), 4)

    def test_slice_boundary_transactions_are_stored_by_id(self):
        """Rows on a slice boundary are stored once, asserted by transaction ID."""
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
            self.assertTrue(self._wallet_sync())
        stored = set(self.Tx.search([('store_id', '=', self.shopee_store.id)]).mapped('transaction_id'))
        self.assertEqual(stored, {str(item['transaction_id']) for item in items})

    def test_finished_resume_replays_overlap_and_late_row(self):
        """After a resumed pass catches up, the next run re-reads the overlap and stores a late row."""
        hour = 3600
        caught_up_at = self.start_ts + 3 * DAY
        first = self.chain(1000, [(10, T_FSF, -30)])
        self.assertTrue(self.sync_at(first, caught_up_at))
        store_type = type(self.shopee_store)
        with self.serve(first), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                self._split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        self.assertTrue(self._sync_state().sync_resume_time)
        late = self.raw_tx(T_FSF, -2, ts=caught_up_at - 2 * hour, balance=968)
        items = first + [late]
        for _run in range(8):
            with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                    self._split_to(21 * hour), \
                    patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
                if self._wallet_sync():
                    break
        self.assertFalse(self._sync_state().sync_resume_time)
        self.requests.clear()
        later = caught_up_at + hour
        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: later)):
            self.assertTrue(self._wallet_sync())
        self.assertEqual(self.requests[0][0], caught_up_at - OVERLAP_SECONDS)
        self.assertIn(str(late['transaction_id']), self._ledger_ids())

    def test_stale_resume_rereads_overlap_and_late_row(self):
        """A resume older than the overlap window falls back to the 24h re-read."""
        hour = 3600
        caught_up_at = self.start_ts + 3 * DAY
        first = self.chain(1000, [(10, T_FSF, -30)])
        self.assertTrue(self.sync_at(first, caught_up_at))
        store_type = type(self.shopee_store)
        with self.serve(first), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                self._split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        self.assertTrue(self._sync_state().sync_resume_time)
        late = self.raw_tx(T_FSF, -2, ts=caught_up_at - 10 * hour, balance=968)
        self._sync_state().sudo().write({
            'sync_resume_date': fields.Datetime.now() - timedelta(seconds=OVERLAP_SECONDS + 60),
        })
        later = caught_up_at + OVERLAP_SECONDS + hour
        self.requests.clear()
        with self.serve(first + [late]), patch(CLOCK, SimpleNamespace(time=lambda: later)), \
                self._split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self._wallet_sync()
        self.assertEqual(self.requests[0][0], caught_up_at - OVERLAP_SECONDS)
        self.assertIn(str(late['transaction_id']), self._ledger_ids())

    def test_continue_next_slice_runs_when_budget_remains(self):
        """When cron budget remains, the sync continues into the next slice and catches up."""
        items = self.chain(1000, [(10, T_FSF, -30), (DAY + 10, T_FSF, -5)])
        now = self.start_ts + 2 * DAY
        store_type = type(self.shopee_store)
        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: now)), \
                patch.object(shopee_const, 'WALLET_LIST_MAX_WINDOW_DAYS', 1), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=True) as progress:
            self.assertTrue(self._wallet_sync())
        self.assertGreaterEqual(progress.call_count, 1)
        self.assertEqual(self._ledger_ids(), [str(item['transaction_id']) for item in items])
        self.assertEqual(self._sync_state().last_create_time, self.utc(now))
        self.assertFalse(self._sync_state().sync_resume_time)

    def test_resume_kept_on_error_and_break_and_cleared_on_reset_transition_and_disable(self):
        """An API error or chain break keeps the unfinished pass; disable and transition clear it."""
        hour = 3600
        caught_up_at = self.start_ts + 3 * DAY
        items = self.chain(1000, [(11 * hour, T_FSF, -30)])
        self.shopee_store.orders_cut_off_datetime = self.utc(self.start_ts + 10 * hour)
        self.assertTrue(self.sync_at(items, caught_up_at))
        self.assertTrue(self._sync_state().opening_set)
        store_type = type(self.shopee_store)

        def leave_resume():
            with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                    self._split_to(21 * hour), \
                    patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
                self.assertFalse(self._wallet_sync())
            self.assertTrue(self._sync_state().sync_resume_time)

        leave_resume()
        self.failing.add((caught_up_at - 3 * hour, 1))
        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                self._split_to(21 * hour):
            self.assertFalse(self._wallet_sync())
        self.failing.clear()
        state = self._sync_state()
        self.assertTrue(state.sync_resume_time)
        self.assertEqual(state.sync_pass_from, self.utc(caught_up_at - OVERLAP_SECONDS))
        self.assertFalse(state.sync_replaying)

        leave_resume()
        resume_ts = int(self._sync_state().sync_resume_time.replace(tzinfo=timezone.utc).timestamp())
        broken = self.raw_tx(T_FSF, -1, ts=resume_ts + 10, balance=1)
        with self.serve(items + [broken]), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                self._split_to(21 * hour):
            self.assertFalse(self._wallet_sync())
        self.assertTrue(self._sync_state().sync_pass_from)
        self.assertEqual(self._sync_state().last_create_time, self.utc(caught_up_at))

        self.wallet_state.sudo().write({
            'break_count': 0, 'break_tx_ref': False, 'break_info': False, 'sync_incomplete': False,
            'break_stored_mismatch': False,
        })
        leave_resume()
        self._sync_state().sudo().write({'sync_confirm_until': self.utc(caught_up_at)})
        self.shopee_store.shopee_wallet_sync_enabled = False
        self.assertFalse(self._sync_state().sync_resume_time)
        self.assertFalse(self._sync_state().sync_confirm_until)
        self.shopee_store.shopee_wallet_sync_enabled = True

        self.shopee_store.shopee_wallet_sync_enabled = False
        transition_now = self.start_ts + 88 * hour
        self._sync_state().sudo().write({'sync_incomplete': False, 'break_count': 0, 'break_tx_ref': False})
        self.assertTrue(self.sync_at(items, transition_now))
        checkpoint = self._sync_state().last_create_time
        self._sync_state().sudo().write({
            'sync_resume_time': checkpoint, 'sync_resume_date': fields.Datetime.now(),
            'sync_confirm_until': checkpoint, 'sync_incomplete': False,
        })
        getattr(self.shopee_store, '_shopee_wallet_transition')('UTC', checkpoint)
        self.assertFalse(self._sync_state().sync_resume_time)
        self.assertFalse(self._sync_state().sync_confirm_until)

    def test_upgrade_null_resume_uses_overlap(self):
        """A NULL resume left by the upgrade starts the next read from the overlap."""
        items = self.chain(1000, [(10, T_FSF, -30)])
        now = self.start_ts + DAY
        self.assertTrue(self.sync_at(items, now))
        self.env.cr.execute(
            'UPDATE omni_shopee_wallet_sync_state SET sync_resume_time = NULL, sync_resume_date = NULL, '
            'sync_pass_from = NULL, sync_replaying = NULL, sync_confirm_until = NULL WHERE id = %s',
            [self.wallet_state.id],
        )
        self.env.invalidate_all()
        state = self._sync_state()
        self.assertFalse(state.sync_resume_time)
        self.assertFalse(state.sync_resume_date)
        self.assertFalse(state.sync_pass_from)
        self.assertFalse(state.sync_replaying)
        self.assertFalse(state.sync_confirm_until)
        self.requests.clear()
        later = now + 60
        self.assertTrue(self.sync_at(items, later))
        self.assertEqual(self.requests[0][0], max(self.start_ts, now - OVERLAP_SECONDS))
        self.assertEqual(self._ledger_ids(), [str(items[0]['transaction_id'])])

    def test_late_row_after_forward_slice_is_reread(self):
        """P1: a slice that advances the cursor must still re-read the 24h overlap on the next run."""
        hour = 3600
        watermark = self.start_ts + DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 19 * hour)), \
                self._split_to(42 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        self.assertEqual(self._sync_state().last_create_time, self.utc(watermark))
        self.assertEqual(self._sync_state().sync_resume_time, self.utc(watermark + 18 * hour))
        late = self.raw_tx(T_FSF, -10, ts=watermark + 17 * hour, balance=-10)
        for now in (watermark + 42 * hour, watermark + 43 * hour):
            with self.serve([late]), patch(CLOCK, SimpleNamespace(time=lambda now=now: now)):
                self.assertTrue(self._wallet_sync())
            self.assertEqual(self._ledger_ids(), [str(late['transaction_id'])])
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
                self._split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            done = self._wallet_sync()
        state = self._sync_state()
        self.assertFalse(done)
        self.assertTrue(state.sync_incomplete)
        self.assertFalse(self.ledger())
        day = getattr(self.shopee_store, '_shopee_local_date')(self.utc(day_start))
        checks = getattr(self.env['omni.shopee.wallet.balance.check'], '_recompute')(self.shopee_store, day, day)
        self.assertEqual(checks.status, 'pending')
        self.assertTrue(self.env['omni.shopee.wallet.dirty.date'].sudo().search([
            ('store_id', '=', self.shopee_store.id), ('date', '=', day)]))
        with self.serve([item]), patch(CLOCK, SimpleNamespace(time=lambda: day_start + 2 * hour)):
            self.assertTrue(self._wallet_sync())
        self.assertEqual(self._ledger_ids(), [str(item['transaction_id'])])
        self.assertFalse(self._sync_state().sync_incomplete)
        getattr(self.ledger(), '_process_one')()
        checks = getattr(self.env['omni.shopee.wallet.balance.check'], '_recompute')(self.shopee_store, day, day)
        self.assertEqual(checks.status, 'ok')
        with self.serve([item]), patch(CLOCK, SimpleNamespace(time=lambda: day_start + 3 * hour)):
            self.assertTrue(self._wallet_sync())
        self.assertEqual(len(self.ledger()), 1)

    def test_first_day_stall(self):
        """A 21h slice on the first day must keep progressing when resume equals the watermark."""
        hour = 3600
        start = self.start_ts
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(start + hour),
        })
        item = self.raw_tx(T_FSF, -10, ts=start + 22 * hour, balance=-10)
        store_type = type(self.shopee_store)
        cursors = [self._sync_state().last_create_time]
        for now in range(start + 26 * hour, start + 32 * hour, hour):
            with self.serve([item]), patch(CLOCK, SimpleNamespace(time=lambda now=now: now)), \
                    self._split_to(21 * hour), \
                    patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
                self._wallet_sync()
            state = self._sync_state()
            self.assertGreaterEqual(
                state.last_create_time, cursors[-1],
                f'wallet sync cursor moved backwards: {cursors[-1]} -> {state.last_create_time}')
            cursors.append(state.last_create_time)
        self.assertGreater(cursors[-1], self.utc(start + 21 * hour))
        self.assertEqual(self._ledger_ids(), [str(item['transaction_id'])])
        with self.serve([item]), patch(CLOCK, SimpleNamespace(time=lambda: start + 32 * hour)):
            self._wallet_sync()
        self.assertEqual(len(self.ledger()), 1)

    def test_late_short(self):
        """A late row in an already-read short slice is stored before it leaves the 24h window."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + hour)), \
                self._split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        self.assertEqual(self._sync_state().sync_resume_time, self.utc(watermark - 3 * hour))
        late = self.raw_tx(T_FSF, -10, ts=watermark - 9 * hour, balance=-10)
        for now in (watermark + 17 * hour, watermark + 18 * hour):
            with self.serve([late]), patch(CLOCK, SimpleNamespace(time=lambda now=now: now)):
                self._wallet_sync()
        self.assertEqual(self._ledger_ids(), [str(late['transaction_id'])])
        with self.serve([late]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 19 * hour)):
            self.assertTrue(self._wallet_sync())
        self.assertEqual(len(self.ledger()), 1)

    def test_newer_sync_completed(self):
        """An older run must not mark unfinished after a newer run already caught up."""
        watermark = self.start_ts + DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        newer = self.utc(watermark + 20 * DAY)

        def complete_newer_sync(*_args, **_kwargs):
            self._wallet_state_record().sudo().write({
                'last_create_time': newer,
                'sync_incomplete': False,
                'sync_resume_time': False,
                'sync_resume_date': False,
            })
            return True

        now = watermark + 2 * DAY
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: now)), \
                patch.object(shopee_const, 'WALLET_LIST_MAX_WINDOW_DAYS', 1), \
                patch.object(store_type, '_omni_cron_commit_progress', side_effect=complete_newer_sync):
            self.assertFalse(self._wallet_sync())
        state = self._sync_state()
        self.assertEqual(state.last_create_time, newer)
        self.assertFalse(state.sync_incomplete)
        self.assertFalse(state.sync_resume_time)

    def _forward_slice_then_late_setup(self):
        """Opening 0, cursor W, one 42h slice at W+19h leaves the durable cursor at W."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 19 * hour)), \
                self._split_to(42 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        self.assertEqual(self._sync_state().last_create_time, self.utc(watermark))
        self.assertEqual(self._sync_state().sync_resume_time, self.utc(watermark + 18 * hour))
        return watermark

    def test_replay_api_retry(self):
        """An API error during the confirming re-read must not drop the late row."""
        hour = 3600
        watermark = self._forward_slice_then_late_setup()
        late = self.raw_tx(T_FSF, -10, ts=watermark + 17 * hour, balance=-10)
        self.failing.add((watermark - OVERLAP_SECONDS, 1))
        with self.serve([late]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 42 * hour)):
            self.assertFalse(self._wallet_sync())
        self.failing.clear()
        self.assertFalse(self.ledger())
        for now in (watermark + 43 * hour, watermark + 44 * hour):
            with self.serve([late]), patch(CLOCK, SimpleNamespace(time=lambda now=now: now)):
                self._wallet_sync()
            self.assertEqual(self._ledger_ids(), [str(late['transaction_id'])])
        self.assertEqual(len(self.ledger()), 1)

    def test_replay_mismatch_stays_blocked(self):
        """A stored mismatch found on replay stays blocked until Shopee returns the stored values."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        stored = self.raw_tx(T_FSF, -10, ts=watermark + 17 * hour, balance=-10)
        with self.serve([stored]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 19 * hour)), \
                self._split_to(42 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        self.assertEqual(self._ledger_ids(), [str(stored['transaction_id'])])
        changed = dict(stored, amount=-11, current_balance=-11)
        with self.serve([changed]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 42 * hour)):
            self.assertFalse(self._wallet_sync())
        state = self._sync_state()
        self.assertTrue(state.break_stored_mismatch)
        with self.serve([changed]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 43 * hour)):
            done = self._wallet_sync()
        state = self._sync_state()
        self.assertEqual((done, state.break_stored_mismatch), (False, True))
        with self.serve([stored]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 44 * hour)):
            self.assertTrue(self._wallet_sync())
        state = self._sync_state()
        self.assertFalse(state.break_stored_mismatch)
        self.assertEqual(len(self.ledger()), 1)
        self.assertEqual(self.ledger().amount, -10)

    def test_plain_break_keeps_unconfirmed_pass(self):
        """A plain break inside an unfinished pass must not move the cursor or drop a late row."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + hour)), \
                self._split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        late = self.raw_tx(T_FSF, -10, ts=watermark - 9 * hour, balance=-10)
        good = self.raw_tx(T_FSF, -10, ts=watermark + 16 * hour, balance=-20)
        broken = self.raw_tx(T_FSF, -1, ts=watermark + 17 * hour, balance=-99)
        # Run 2 resumes after the late row, so the break is the first row it can see.
        with self.serve([broken]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 18 * hour)):
            self.assertFalse(self._wallet_sync())
        state = self._sync_state()
        self.assertEqual(state.last_create_time, self.utc(watermark))
        self.assertEqual(state.sync_pass_from, self.utc(watermark - OVERLAP_SECONDS))
        self.assertEqual(state.break_tx_ref, str(broken['transaction_id']))
        self.assertGreaterEqual(state.last_create_time, self.utc(watermark))
        self.wallet_state.sudo().write({
            'break_count': 0, 'break_tx_ref': False, 'break_info': False, 'sync_incomplete': False,
        })
        fixed = self.raw_tx(T_FSF, -1, ts=watermark + 17 * hour, balance=-21)
        fixed['transaction_id'] = broken['transaction_id']
        finish_at = watermark + 19 * hour
        with self.serve([late, good, fixed]), patch(CLOCK, SimpleNamespace(time=lambda: finish_at)):
            self.assertTrue(self._wallet_sync())
        self.assertIn(str(late['transaction_id']), self._ledger_ids())
        self.assertIn(str(good['transaction_id']), self._ledger_ids())
        self.assertEqual(len(self._ledger_ids()), len(set(self._ledger_ids())))
        state = self._sync_state()
        self.assertEqual(state.last_create_time, self.utc(finish_at))
        self.assertFalse(state.sync_pass_from)
        self.assertFalse(state.sync_replaying)

    def test_break_does_not_move_the_cursor_backwards(self):
        """A break whose last good row is older than the cursor leaves the durable cursor unchanged."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        older = self.raw_tx(T_FSF, -10, ts=watermark - 10 * hour, balance=-10)
        self.make_tx(T_FSF, -10, ts=watermark - 10 * hour, balance=-10)
        broken = self.raw_tx(T_FSF, -1, ts=watermark - 9 * hour, balance=-20)
        with self.serve([older, broken]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + hour)):
            self.assertFalse(self._wallet_sync())
        state = self._sync_state()
        self.assertEqual(state.break_tx_ref, str(broken['transaction_id']))
        self.assertEqual(state.last_create_time, self.utc(watermark))
        self.assertTrue(state.sync_pass_from)

    def test_unfinished_first_pass_blocks_start_date_change(self):
        """An empty first slice still counts as an in-progress wallet pass."""
        hour = 3600
        store_type = type(self.shopee_store)
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: self.start_ts + hour)), \
                self._split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        state = self._sync_state()
        self.assertFalse(state.last_create_time)
        self.assertFalse(self.ledger())
        self.assertTrue(state.sync_resume_time)
        self.assertTrue(state.sync_pass_from)
        with self.assertRaises(UserError):
            self.shopee_store.shopee_wallet_start_date = '2026-09-15'

    def test_disable_while_lock_busy_keeps_the_pass(self):
        """Disabling sync while the state lock is busy raises and leaves the unfinished pass."""
        hour = 3600
        caught_up_at = self.start_ts + 3 * DAY
        items = self.chain(1000, [(10, T_FSF, -30)])
        self.assertTrue(self.sync_at(items, caught_up_at))
        self.enable_sync()
        store_type = type(self.shopee_store)
        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: caught_up_at)), \
                self._split_to(21 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        before = self._sync_state()
        resume = before.sync_resume_time
        pass_from = before.sync_pass_from
        with patch.object(type(before), '_lock', autospec=True, return_value=False):
            with self.assertRaises(UserError), self.env.cr.savepoint():
                self.shopee_store.shopee_wallet_sync_enabled = False
        self.env.invalidate_all()
        state = self._sync_state()
        self.assertTrue(self.shopee_store.shopee_wallet_sync_enabled)
        self.assertEqual(state.sync_resume_time, resume)
        self.assertEqual(state.sync_pass_from, pass_from)

    def test_replay_waits_when_the_cron_budget_is_gone(self):
        """The confirming re-read does not start in the same run after the cron budget ends."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 19 * hour)), \
                self._split_to(42 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        self.requests.clear()
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 42 * hour)), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        self.assertEqual([start for start, _page in self.requests], [watermark + 18 * hour])
        state = self._sync_state()
        self.assertTrue(state.sync_replaying)
        self.assertEqual(state.sync_resume_time, self.utc(watermark - OVERLAP_SECONDS))
        self.assertEqual(state.last_create_time, self.utc(watermark))


class TestWalletCursorGuards(WalletSyncCase):
    """Guards that keep the durable wallet cursor from moving backwards."""

    def _sync_state(self):
        """Return the store sync state after dropping cached field values."""
        self.env.invalidate_all()
        return getattr(self.shopee_store, '_shopee_wallet_state')()

    def _split_to(self, slice_seconds):
        """Force wallet listing to split any window longer than ``slice_seconds``."""
        store_type = type(self.shopee_store)
        original_list = getattr(store_type, '_shopee_wallet_list_window')

        def limited(store, time_from, time_to):
            if time_to - time_from > slice_seconds:
                raise WalletListingIncomplete('audit forces a short slice')
            return original_list(store, time_from, time_to)

        return patch.object(store_type, '_shopee_wallet_list_window', autospec=True, side_effect=limited)

    def _ledger_ids(self):
        """Transaction IDs currently stored for the test store."""
        return self.ledger().mapped('transaction_id')

    def _wallet_sync(self):
        """Run one wallet sync for the test store."""
        return getattr(self.shopee_store, '_shopee_wallet_sync')()

    def test_finish_sync_does_not_move_the_cursor_backwards(self):
        """The confirmed-finish writer keeps the current cursor when the new value is earlier."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        state = self.wallet_state
        getattr(self.shopee_store, '_shopee_wallet_finish_sync')(
            state, state.last_create_time, self.utc(watermark - hour))
        self.env.invalidate_all()
        self.assertEqual(self.wallet_state.last_create_time, self.utc(watermark))

    def test_reset_clears_pass_fields_that_were_set(self):
        """Reset clears resume fields only after those fields have been given values."""
        items = self.chain(1000, [(10, T_FSF, -30)])
        self.assertTrue(self.sync_at(items, self.start_ts + DAY))
        checkpoint = self.wallet_state.last_create_time
        self.wallet_state.sudo().write({
            'sync_resume_time': checkpoint, 'sync_resume_date': fields.Datetime.now(),
            'sync_pass_from': checkpoint, 'sync_replaying': True,
        })
        self.env.invalidate_all()
        state = self.wallet_state
        self.assertTrue(state.sync_resume_time)
        self.assertTrue(state.sync_resume_date)
        self.assertTrue(state.sync_pass_from)
        self.assertTrue(state.sync_replaying)
        self.wallet_state.sudo().write({'sync_confirm_until': checkpoint})
        self.env.invalidate_all()
        self.assertTrue(self.wallet_state.sync_confirm_until)
        state.with_user(self.manager).action_reset_opening()
        self.env.invalidate_all()
        state = self.wallet_state
        self.assertFalse(state.sync_resume_time)
        self.assertFalse(state.sync_resume_date)
        self.assertFalse(state.sync_pass_from)
        self.assertFalse(state.sync_replaying)
        self.assertFalse(state.sync_confirm_until)

    def test_late_during_split_replay(self):
        """A late row must still be read when the confirming replay itself is split across runs."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 19 * hour)), \
                self._split_to(42 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        continues = {'left': 1}

        def budget(*_args, **_kwargs):
            if continues['left'] <= 0:
                return False
            continues['left'] -= 1
            return True

        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 20 * hour)), \
                self._split_to(42 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', side_effect=budget):
            self.assertFalse(self._wallet_sync())
        state = self._sync_state()
        self.assertTrue(state.sync_replaying)
        self.assertEqual(state.sync_resume_time, self.utc(watermark + 18 * hour))
        self.assertEqual(state.sync_confirm_until, self.utc(watermark + 20 * hour))
        self.assertEqual(state.last_create_time, self.utc(watermark))
        late = self.raw_tx(T_FSF, -10, ts=watermark + 17 * hour, balance=-10)
        for now in (watermark + 42 * hour, watermark + 43 * hour):
            with self.serve([late]), patch(CLOCK, SimpleNamespace(time=lambda now=now: now)):
                self._wallet_sync()
            self.assertEqual(self._ledger_ids(), [str(late['transaction_id'])])
        self.assertEqual(len(self.ledger()), 1)
        self.assertEqual(self.ledger().amount, -10)
        state = self._sync_state()
        self.assertEqual(state.last_create_time, self.utc(watermark + 43 * hour))
        self.assertFalse(state.sync_replaying)
        self.assertFalse(state.sync_confirm_until)
        self.assertFalse(state.sync_pass_from)

    def test_missing_mismatch_id(self):
        """An empty re-read must not clear a stored mismatch whose transaction was not seen again."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        stored = self.raw_tx(T_FSF, -10, ts=watermark + 17 * hour, balance=-10)
        with self.serve([stored]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 19 * hour)), \
                self._split_to(42 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        changed = dict(stored, amount=-11, current_balance=-11)
        with self.serve([changed]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 42 * hour)):
            self.assertFalse(self._wallet_sync())
        self.assertTrue(self._sync_state().break_stored_mismatch)
        with self.assertLogs('odoo.addons.omni_shopee_wallet.models.omni_store_wallet_sync', level='WARNING'):
            with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 43 * hour)):
                done = self._wallet_sync()
        state = self._sync_state()
        self.assertEqual((done, state.break_stored_mismatch), (False, True))
        self.assertEqual(state.last_create_time, self.utc(watermark))
        self.assertEqual(state.sync_resume_time, state.sync_pass_from)
        self.assertEqual(state.break_tx_ref, str(stored['transaction_id']))
        self.assertEqual(state.break_count, 2)
        with self.serve([stored]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 44 * hour)):
            self.assertTrue(self._wallet_sync())
        state = self._sync_state()
        self.assertFalse(state.break_stored_mismatch)
        self.assertEqual(state.last_create_time, self.utc(watermark + 44 * hour))
        self.assertEqual(self._ledger_ids(), [str(stored['transaction_id'])])
        self.assertEqual(self.ledger().amount, -10)

    def test_missing_mismatch_id_alerts_after_repeated_empty_reads(self):
        """A disappeared mismatch transaction increments the break count and alerts at the threshold."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        stored = self.raw_tx(T_FSF, -10, ts=watermark + 17 * hour, balance=-10)
        with self.serve([stored]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 19 * hour)), \
                self._split_to(42 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        changed = dict(stored, amount=-11, current_balance=-11)
        with self.serve([changed]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 42 * hour)):
            self.assertFalse(self._wallet_sync())
        self.assertEqual(self._sync_state().break_count, 1)
        for offset in (43, 44):
            with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda offset=offset: watermark + offset * hour)):
                self.assertFalse(self._wallet_sync())
        state = self._sync_state()
        self.assertEqual(state.break_count, 3)
        self.assertTrue(state.break_stored_mismatch)
        self.assertTrue(self.alerts(ALERT_BREAK))

    def test_break_without_pass_origin_clears_confirm_until(self):
        """A break with no saved pass origin clears the frozen confirmation target."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
            'sync_confirm_until': self.utc(watermark + hour), 'sync_pass_from': False,
        })
        broken = self.raw_tx(T_FSF, -1, ts=watermark + hour, balance=-20)
        stored = getattr(self.shopee_store, '_shopee_wallet_store_slice')
        self.assertFalse(stored(self.wallet_state, [broken], self.start_ts, watermark + 2 * hour))
        self.env.invalidate_all()
        self.assertFalse(self.wallet_state.sync_confirm_until)
        self.assertEqual(self.wallet_state.break_tx_ref, str(broken['transaction_id']))

    def test_upgrade_null_confirm_until_restarts_replay(self):
        """An unfinished replay with a NULL confirmation target restarts from the saved origin."""
        hour = 3600
        watermark = self.start_ts + 3 * DAY
        self.wallet_state.sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': self.utc(watermark),
        })
        store_type = type(self.shopee_store)
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 19 * hour)), \
                self._split_to(42 * hour), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.assertFalse(self._wallet_sync())
        origin = self._sync_state().sync_pass_from
        self.env.cr.execute(
            'UPDATE omni_shopee_wallet_sync_state SET sync_replaying = TRUE, sync_confirm_until = NULL, '
            'sync_resume_time = %s, sync_resume_date = NOW() WHERE id = %s',
            [self.utc(watermark + 18 * hour), self.wallet_state.id],
        )
        self.env.invalidate_all()
        self.assertFalse(self._sync_state().sync_confirm_until)
        self.requests.clear()
        with self.serve([]), patch(CLOCK, SimpleNamespace(time=lambda: watermark + 20 * hour)):
            self.assertTrue(self._wallet_sync())
        self.assertEqual(self.requests[0][0], int(origin.replace(tzinfo=timezone.utc).timestamp()))
        state = self._sync_state()
        self.assertEqual(state.last_create_time, self.utc(watermark + 20 * hour))
        self.assertFalse(state.sync_confirm_until)
