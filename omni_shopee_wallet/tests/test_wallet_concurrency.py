# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name,import-error
# pylint: disable=no-name-in-module,too-many-locals,no-member
"""Exercise wallet and escrow concurrency with independent PostgreSQL transactions."""
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial
from threading import Barrier, Event
from unittest.mock import Mock, patch

import psycopg2.errors

from odoo import SUPERUSER_ID
from odoo.exceptions import UserError
from odoo.modules.registry import Registry
from odoo.tests.common import get_db_name
from odoo.tools import mute_logger

from odoo.addons.base.models import ir_cron
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job

from ..const import T_ESCROW_ADD, T_FSF
from .common import ShopeeWalletCase
from .test_wallet_job import CommittedCase, CommittedWallet

SYNC_CLOCK = 'odoo.addons.omni_shopee_wallet.models.omni_store_wallet_sync.time'
SHARED_FIELDS = ('shopee_vendor_partner_id', 'shopee_fee_clearing_account_id', 'shopee_adjustment_account_id',
                 'shopee_wallet_suspense_account_id', 'shopee_wallet_bank_journal_id')
STAGES = ('_shopee_wallet_sync', '_shopee_wallet_backlog', '_shopee_wallet_withdrawal_watch',
          '_shopee_wallet_recompute')


class WalletConcurrencyCase(CommittedCase, ShopeeWalletCase):

    @classmethod
    def setUpClass(cls):
        # Independent cursors must see the wallet currency active before the class transaction starts.
        with Registry(get_db_name()).cursor() as cursor:
            cursor.execute("UPDATE res_currency SET active = true WHERE name = 'VND'")
        super().setUpClass()


class TestWalletConcurrency(WalletConcurrencyCase):

    # -- helpers ------------------------------------------------------------------------------------
    def _build_fixture(self, env, tag, number, ids, stores=1):
        """A committed company with ``stores`` wallet stores ready for the cron, a ``new`` transaction on the
        first one, a cron user and a probe partner row for the real conflicts."""
        wallet = CommittedWallet(env, tag, number, ids)
        env = wallet.env  # allowed companies: the committed company only
        user = wallet.user('op')
        first = wallet.store
        created = [first]
        for index in range(1, stores):
            journal = wallet.journal(f'JX{index}', 'bank')
            (journal.inbound_payment_method_line_ids | journal.outbound_payment_method_line_ids).write({
                'payment_account_id': journal.default_account_id.id})
            shared = {name: first[name].id for name in SHARED_FIELDS}   # one configuration for every store
            store = env['omni.store'].create({
                **shared, 'name': f'{tag} store {index + 1}', 'channel': 'shopee', 'company_id': wallet.company_id,
                'shopee_shop_id': f'990101{number + index:04d}', 'shop_tz': 'Asia/Ho_Chi_Minh',
                'shopee_escrow_start_date': '2026-09-01', 'shopee_wallet_start_date': '2026-09-01',
                'shopee_wallet_journal_id': journal.id})
            store._shopee_wallet_state().write({
                'opening_balance': 0.0, 'opening_set': True, 'last_create_time': '2026-09-01 00:00:00'})
            created.append(store)
        for store in created:
            store.write({'state': 'active', 'shopee_wallet_sync_enabled': True})
        tx = wallet.tx(T_FSF, -1500)
        probe = wallet.partner('probe')
        ids.update(tx=tx.id, user=user.id, stores=[store.id for store in created], probe=probe.id)
        env.cr.commit()
        return wallet, user, created

    def _pin_snapshot(self, env, ids):
        """Start the REPEATABLE READ snapshot of ``env`` by reading the probe row."""
        env.cr.execute('SELECT comment FROM res_partner WHERE id = %s', [ids['probe']])

    def _conflicting_commit(self, ids):
        """Another transaction updates the probe row and commits after the snapshot was taken."""
        with self.cursor_env() as other:
            other.cr.execute("UPDATE res_partner SET comment = 'other' WHERE id = %s", [ids['probe']])
            other.cr.commit()

    @mute_logger('odoo.sql_db', 'odoo.addons.base.models.ir_cron')
    def test_cron_rotates_past_shop_with_recurring_sql_error(self):
        """After one failure, exercise both a last and a middle failure through the real scheduler."""
        for failure_in_middle in (False, True):
            with self.subTest(failure_in_middle=failure_in_middle):
                self._check_cron_failure_schedule(failure_in_middle)

    def _check_cron_failure_schedule(self, failure_in_middle):
        attempted = []
        with self.committed('T278') as ids, self.cursor_env() as build_env:
            _wallet, operator, stores = self._build_fixture(build_env, 'T278', 78, ids, stores=3)
            failing = stores[0]
            early = stores[1]
            late = stores[2]
            now = build_env.cr.now()
            early._shopee_wallet_state().last_cron_at = now - timedelta(days=2)
            late._shopee_wallet_state().last_cron_at = now + timedelta(days=1 if failure_in_middle else -1)
            cron = build_env.ref('omni_shopee_wallet.ir_cron_shopee_wallet').copy({'user_id': operator.id})
            # Authorize the test action for the ordinary operator without granting store write access.
            cron.ir_actions_server_id.group_ids = build_env.ref('omni_core.group_omni_user')
            build_env.cr.commit()

            def sync(store):
                attempted.append(store.id)
                if store.id == failing.id:
                    store.env.cr.execute('SELECT 1/0')

            # Make retries deterministic and bound a broken run without changing the scheduler's control flow.
            clock = Mock(monotonic=lambda: ir_cron.MIN_TIME_PER_JOB if len(attempted) > 3 else 0)
            second_run = [early.id, failing.id] if failure_in_middle else [early.id, late.id, failing.id]
            try:
                with patch.object(type(failing), '_shopee_wallet_sync', autospec=True, side_effect=sync), \
                        patch.object(ir_cron, 'time', clock), patch.object(ir_cron, 'MIN_RUNS_PER_JOB', 1):
                    for count, expected in enumerate(([failing.id], second_run), 1):
                        attempted.clear()
                        with self.cursor_env() as env:
                            scheduled = env['ir.cron'].browse(cron.id)
                            scheduled.nextcall = env.cr.now()
                            env.cr.commit()
                            job = scheduled._acquire_one_job(env.cr, scheduled.id)
                            scheduled._process_job(env.cr, job)
                            env.cr.commit()
                            triggers = env['ir.cron.trigger'].search_count([('cron_id', '=', scheduled.id)])
                            self.assertEqual((attempted, scheduled.failure_count, triggers), (expected, count, 0))
            finally:
                with self.cursor_env() as env:
                    scheduled = env['ir.cron'].browse(cron.id)
                    action = scheduled.ir_actions_server_id
                    scheduled.unlink()
                    action.exists().unlink()
                    env.cr.commit()

    # -- a real serialization failure is never swallowed ---------------------------------------------
    def scalar(self, env, sql, params):
        env.cr.execute(sql, params)
        return env.cr.fetchone()[0]

    @mute_logger('odoo.sql_db')
    def test_a_real_serialization_failure_in_the_listing_stops_the_whole_run(self):
        """The first store really writes (a wallet transaction, its watermark, its jobs); the second store's listing
        then hits a real ``SerializationFailure`` between two REPEATABLE READ cursors. The error leaves the cron and
        the rollback takes the first store's work with it, proven by a third cursor."""
        now = int(time.time())
        recent = datetime.fromtimestamp(now - 2 * 3600, tz=timezone.utc).replace(tzinfo=None)  # one slice per store
        with self.committed('T8S') as ids, self.cursor_env() as build_env:
            wallet, user, stores = self._build_fixture(build_env, 'T8S', 60, ids, stores=2)
            first, second = stores[0], stores[1]
            build_env.cr.execute('UPDATE omni_shopee_wallet_sync_state SET last_create_time = %s '
                                 'WHERE store_id = ANY(%s)', [recent, [first.id, second.id]])
            anchor = wallet.env['omni.shopee.wallet.transaction'].browse(ids['tx']).current_balance
            build_env.cr.commit()
            item = ShopeeWalletCase.raw_tx(T_FSF, -700, ts=now - 1800, balance=anchor - 700)
            tx_sql = 'SELECT count(*) FROM omni_shopee_wallet_transaction WHERE store_id = %s'
            new_sql = 'SELECT count(*) FROM omni_shopee_wallet_transaction WHERE store_id = %s AND transaction_id = %s'
            cursor_sql = 'SELECT last_create_time FROM omni_shopee_wallet_sync_state WHERE store_id = %s'
            jobs_sql = ("SELECT count(*) FROM queue_job WHERE identity_key LIKE 'shopee_wallet_tx:%%' "
                        "AND company_id = %s")
            with self.cursor_env(user.id) as env:
                self.assertFalse(env.su)
                self._pin_snapshot(env, ids)
                self._conflicting_commit(ids)
                model = env['omni.store']
                Store = type(model)
                listed, stages, seen = [], [], {}
                originals = {name: getattr(Store, name) for name in STAGES}
                before = self.scalar(env, cursor_sql, [first.id])
                self.assertEqual(before, recent)
                self.assertEqual(self.scalar(env, new_sql, [first.id, str(item['transaction_id'])]), 0)

                def listing(store, time_from, time_to):
                    listed.append(store.id)
                    if store.id == first.id:
                        return [dict(item)] if time_from <= item['create_time'] <= time_to else []
                    # the second store lists only after the first one finished every stage: what it wrote is
                    # in this still open transaction, and this is what the rollback must remove
                    seen.update(
                        stages=list(stages), tx=self.scalar(env, new_sql, [first.id, str(item['transaction_id'])]),
                        cursor=self.scalar(env, cursor_sql, [first.id]),
                        jobs=self.scalar(env, jobs_sql, [ids['company']]))
                    env.cr.execute("UPDATE res_partner SET comment = 'cron' WHERE id = %s", [ids['probe']])
                    return []

                def spy(name):
                    def wrapper(store, *args, **kwargs):
                        stages.append((name, store.id))
                        return originals[name](store, *args, **kwargs)
                    return wrapper

                with patch.object(Store, '_shopee_wallet_list_window', autospec=True, side_effect=listing), \
                        patch.multiple(Store, **{name: spy(name) for name in STAGES}):
                    with self.assertRaises(psycopg2.errors.SerializationFailure):
                        model._cron_shopee_wallet()
                self.assertEqual(len(listed), 2)                  # the first store was read, then the second one
                self.assertEqual(listed, [first.id, second.id])
                self.assertEqual(seen['stages'], [(name, first.id) for name in STAGES] + [(STAGES[0], second.id)])
                self.assertEqual(seen['tx'], 1)                   # the first store really wrote its transaction ...
                self.assertGreater(seen['cursor'], before)        # ... moved its watermark ...
                self.assertGreaterEqual(seen['jobs'], 1)          # ... and queued its jobs, all uncommitted
                self.assertEqual(stages[-1], (STAGES[0], second.id))   # no later step ran after the error
                env.cr.rollback()
            with self.cursor_env() as check:
                self.assertEqual(self.scalar(check, new_sql, [first.id, str(item['transaction_id'])]), 0)
                self.assertEqual(self.scalar(check, tx_sql, [first.id]), 1)     # only the committed fixture row
                self.assertEqual(self.scalar(check, cursor_sql, [first.id]), before)
                self.assertEqual(self.scalar(check, cursor_sql, [second.id]), before)
                self.assertEqual(self.scalar(check, jobs_sql, [ids['company']]), 0)
                self.assertEqual(self.scalar(check, 'SELECT comment FROM res_partner WHERE id = %s', [ids['probe']]),
                                 'other')                         # only the other transaction's write remains

    def _fresh_wallet(self, env, ids, tag, number):
        store = CommittedWallet(env, tag, number, ids).store
        store._shopee_wallet_state().unlink()
        store.shopee_wallet_start_date = '2026-09-02'
        env.cr.commit()
        return store

    @mute_logger('odoo.sql_db')
    def test_first_slice_retries_after_start_date_edit(self):
        """An edit committed during listing moves the line from pre-start into the ledger."""
        noon = int(datetime(2026, 9, 1, 12, tzinfo=timezone.utc).timestamp())
        item = self.raw_tx(T_FSF, -100, ts=noon, balance=900)
        with self.committed('T408A') as ids, self.cursor_env() as env, patch(
                SYNC_CLOCK, Mock(time=lambda: noon + 86400)):
            store = self._fresh_wallet(env, ids, 'T408A', 408)

            def listing(_start, _end):
                with self.cursor_env() as editor:
                    editor.cr.execute("SET LOCAL lock_timeout = '2s'")
                    editor['omni.store'].browse(store.id).shopee_wallet_start_date = '2026-09-01'
                    editor.cr.commit()
                return [item]

            with patch.object(type(store), '_shopee_wallet_list_window', side_effect=listing):
                with self.assertRaises(psycopg2.errors.SerializationFailure):
                    store._shopee_wallet_sync()
            env.cr.rollback()
            ledger = env['omni.shopee.wallet.transaction']
            domain = [('store_id', '=', store.id)]
            self.assertFalse(ledger.search(domain))
            self.assertFalse(store._shopee_wallet_state().last_create_time)
            with patch.object(type(store), '_shopee_wallet_list_window', return_value=[item]):
                self.assertTrue(store._shopee_wallet_sync())
            line = ledger.search(domain)
            self.assertEqual(len(line), 1)
            self.assertFalse(line.pre_start)
            self.assertEqual(store._shopee_wallet_state().opening_balance, 1000)

    @mute_logger('odoo.sql_db')
    def test_stale_start_date_edit_retries_after_first_slice(self):
        """Even an empty first slice freezes the date for an editor with an older snapshot."""
        now = int(datetime(2026, 9, 2, 12, tzinfo=timezone.utc).timestamp())
        with self.committed('T408B') as ids, self.cursor_env() as env, self.cursor_env() as editor:
            store = self._fresh_wallet(env, ids, 'T408B', 409)
            stale = editor['omni.store'].browse(store.id)
            self.assertEqual(str(stale.shopee_wallet_start_date), '2026-09-02')
            with patch(SYNC_CLOCK, Mock(time=lambda: now)), \
                    patch.object(type(store), '_shopee_wallet_list_window', return_value=[]):
                self.assertTrue(store._shopee_wallet_sync())
            env.cr.commit()
            with self.assertRaises(psycopg2.errors.SerializationFailure):
                stale.shopee_wallet_start_date = '2026-09-01'
                editor.cr.flush()
            editor.cr.rollback()
            with self.assertRaisesRegex(UserError, 'Reset the wallet opening balance'):
                stale.shopee_wallet_start_date = '2026-09-01'

    def test_reset_between_slices_stops_old_sync(self):
        now = int(datetime(2026, 9, 18, 12, tzinfo=timezone.utc).timestamp())
        with self.committed('T408C') as ids, self.cursor_env() as env, patch(SYNC_CLOCK, Mock(time=lambda: now)):
            store = self._fresh_wallet(env, ids, 'T408C', 410)
            company_id = store.company_id.id

            def reset(*_args, **_kwargs):
                env.cr.commit()
                with self.cursor_env() as editor:
                    other = editor['omni.store'].browse(store.id).with_company(company_id)
                    other._shopee_wallet_state().action_reset_opening()
                    other.shopee_wallet_start_date = '2026-09-01'
                    editor.cr.commit()
                return True

            with patch.object(type(store), '_omni_cron_commit_progress', side_effect=reset), \
                    patch.object(type(store), '_shopee_wallet_list_window', return_value=[]) as listing:
                self.assertFalse(store._shopee_wallet_sync())
            listing.assert_called_once()
            self.assertFalse(store._shopee_wallet_state().last_create_time)

    # -- a busy sync state skips only that store's sync step -----------------------------------------
    @mute_logger('odoo.sql_db')
    def test_a_busy_sync_state_lock_skips_only_that_stores_sync_step(self):
        with self.committed('T8B') as ids, self.cursor_env() as build_env:
            _wallet, user, stores = self._build_fixture(build_env, 'T8B', 70, ids, stores=2)
            busy, free = stores[0], stores[1]
            with self.cursor_env() as holder, self.cursor_env(user.id) as env:
                holder.cr.execute(
                    'SELECT id FROM omni_shopee_wallet_sync_state WHERE store_id = %s FOR UPDATE', [busy.id])
                model = env['omni.store']
                Store = type(model)
                listed, stages = [], []
                originals = {name: getattr(Store, name) for name in STAGES}

                def listing(store, _time_from, _time_to):
                    listed.append(store.id)
                    return []

                def spy(name):
                    def wrapper(store, *args, **kwargs):
                        stages.append((name, store.id))
                        return originals[name](store, *args, **kwargs)
                    return wrapper

                with patch.object(Store, '_shopee_wallet_list_window', autospec=True, side_effect=listing), \
                        patch.multiple(Store, **{name: spy(name) for name in STAGES}):
                    model._cron_shopee_wallet()
                self.assertEqual(set(listed), {free.id})          # slices of the free store only; never the busy one
                for store in (busy, free):
                    self.assertEqual([name for name, sid in stages if sid == store.id], list(STAGES))
                jobs = env['queue.job'].sudo().search([('identity_key', 'like', 'shopee_wallet_tx:')])
                self.assertEqual(jobs.mapped('identity_key'), [f'shopee_wallet_tx:{busy.id}:{ids["tx"]}'])
                self.assertEqual((jobs.user_id.id, jobs.company_id.id), (user.id, ids['company']))
                state = env['omni.shopee.wallet.sync.state'].sudo()
                free_state = state.search([('store_id', '=', free.id)])
                busy_state = state.search([('store_id', '=', busy.id)])
                self.assertGreater(free_state.last_create_time, datetime(2026, 9, 2))   # read up to now
                self.assertEqual(busy_state.last_create_time, datetime(2026, 9, 1))     # untouched
                holder.cr.rollback()

    @mute_logger('odoo.sql_db')
    def test_escrow_reopen_yields_to_concurrent_suspense_booking(self):
        sn = 'REOPEN-CONCURRENT-SUSPENSE'
        with self.committed('RCS') as ids, self.cursor_env() as build_env:
            wallet = CommittedWallet(build_env, 'RCS', 75, ids)
            user = wallet.user('reopen')
            _order, _invoice, escrow = wallet.order_flow(sn)
            tx = wallet.tx(T_ESCROW_ADD, 100, sn)
            build_env.cr.commit()
            company = wallet.company_id
            with self.cursor_env() as holder:
                accounting = holder(context={'allowed_company_ids': [company]})
                booking_tx = accounting['omni.shopee.wallet.transaction'].browse(tx.id)
                booking_tx._process_one()
                self.assertEqual(booking_tx.state, 'booked')
                with self.cursor_env(user.id) as worker:
                    worker = worker(context={'allowed_company_ids': [company]})
                    candidate = worker['omni.shopee.escrow'].browse(escrow.id)
                    candidate.store_id._shopee_escrow_reopen_no_order()
                    self.assertEqual((candidate.state, candidate.no_order_checked_at), ('skipped', False))
                    self.assertFalse(candidate.order_id)
                holder.cr.commit()
            with self.cursor_env(user.id) as worker:
                worker = worker(context={'allowed_company_ids': [company]})
                candidate = worker['omni.shopee.escrow'].browse(escrow.id)
                candidate.store_id._shopee_escrow_reopen_no_order()
                self.assertEqual((candidate.state, candidate.skip_reason), ('skipped', 'no_order'))
                self.assertFalse(candidate.order_id)
                self.assertIn(tx.transaction_id, candidate.review_reason)
                self.assertEqual(len(candidate.activity_ids), 1)

    def _order_lock(self, env, store_id, sn):
        return env['omni.shopee.wallet.order.lock']._acquire(env['omni.store'].browse(store_id), sn)

    def _assert_no_order_locks(self, env):
        self.assertEqual(self.scalar(env, """
            SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid() AND locktype IN ('advisory', 'tuple')
        """, []), 0)

    def _run_while_held(self, holder, worker, callback, limit=1.0):
        """Measure without a PostgreSQL timeout and inspect the contender before releasing the holder."""
        pid = self.scalar(worker, 'SELECT pg_backend_pid()', [])
        start = Barrier(2, timeout=10)

        def run():
            start.wait()
            return callback(worker)

        with self.cursor_env() as observer, ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run)
            started = time.monotonic()
            start.wait()
            try:
                result = future.result(timeout=limit)
            except TimeoutError:
                waiting = self.scalar(observer, 'SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s', [pid])
                holder.cr.rollback()  # release the old implementation before joining the thread
                raise AssertionError(f'Contender exceeded {limit}s while the holder was active ({waiting=}).') from None
            elapsed = time.monotonic() - started
            waiting = self.scalar(observer, 'SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s', [pid])
            self.assertNotEqual(waiting, 'Lock')
            self.assertLess(elapsed, limit)
            return result

    def _assert_returns_while_held(self, holder, callback, uid=SUPERUSER_ID):
        # Odoo holds its registry lock in the main thread during test startup.
        with self.cursor_env(uid) as worker:
            result = self._run_while_held(holder, worker, callback)
            worker.cr.commit()
            return result

    @mute_logger('odoo.sql_db')
    def test_updated_row_and_first_insert_return_immediately_then_retry(self):
        with self.committed('ROL') as ids, self.cursor_env() as build:
            wallet = CommittedWallet(build, 'ROL', 76, ids)
            build.cr.commit()
            store_id = wallet.store.id
            for exists in (True, False):
                sn = f'REOPEN-LOCK-PRESENT-{exists}'
                with self.subTest(exists=exists), self.cursor_env() as holder:
                    if exists:
                        self._order_lock(holder, store_id, sn)
                        holder.cr.commit()
                    acquired = self._order_lock(holder, store_id, sn)
                    self.assertEqual(self._order_lock(holder, store_id, sn), acquired)

                    def attempt(worker, order_sn=sn):
                        with self.assertRaises(UserError):
                            self._order_lock(worker, store_id, order_sn)
                        self._assert_no_order_locks(worker)

                    self._assert_returns_while_held(holder, attempt)
                    holder.cr.commit()
                    with self.cursor_env() as worker:
                        self.assertEqual(self._order_lock(worker, store_id, sn).id, acquired.id)
                        self.assertEqual(worker['omni.shopee.wallet.order.lock'].search_count([
                            ('store_id', '=', store_id), ('order_sn', '=', sn),
                        ]), 1)
                        worker.cr.rollback()
                        self._assert_no_order_locks(worker)

    @mute_logger('odoo.sql_db')
    def test_simultaneous_first_creators_have_one_winner(self):
        with self.committed('ROC') as ids, self.cursor_env() as build:
            wallet = CommittedWallet(build, 'ROC', 77, ids)
            build.cr.commit()
            for index in range(50):
                sn = f'REOPEN-LOCK-CREATORS-{index}'
                before_acquire = Barrier(3, timeout=10)
                loser_finished = Event()

                def acquire(env, order_sn, barrier, retrying):
                    self.scalar(env, 'SELECT txid_current_snapshot()', [])
                    barrier.wait()
                    try:
                        record = self._order_lock(env, wallet.store.id, order_sn)
                    except (UserError, psycopg2.errors.SerializationFailure):
                        retrying.set()
                        return None
                    self.assertTrue(retrying.wait(5), 'The other creator waited instead of retrying.')
                    return record.id

                with self.cursor_env() as first, self.cursor_env() as second, self.cursor_env() as observer:
                    pids = [self.scalar(env, 'SELECT pg_backend_pid()', []) for env in (first, second)]
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        attempts = [pool.submit(acquire, env, sn, before_acquire, loser_finished)
                                    for env in (first, second)]
                        started = time.monotonic()
                        before_acquire.wait()
                        results = [future.result(timeout=5) for future in attempts]
                    self.assertLess(time.monotonic() - started, 1.0)
                    self.assertEqual(self.scalar(observer, """
                        SELECT count(*) FROM pg_stat_activity WHERE pid = ANY(%s) AND wait_event_type = 'Lock'
                    """, [pids]), 0)
                    winners = [result for result in results if result]
                    for env, result in zip((first, second), results):
                        if result:
                            env.cr.commit()
                with self.cursor_env() as check:
                    self.assertEqual(len(winners), 1)
                    self.assertEqual(check['omni.shopee.wallet.order.lock'].search([
                        ('store_id', '=', wallet.store.id), ('order_sn', '=', sn),
                    ]).ids, winners)

    @mute_logger('odoo.sql_db')
    def test_stale_snapshot_retries_after_insert_or_update(self):
        with self.committed('ROS') as ids, self.cursor_env() as build:
            wallet = CommittedWallet(build, 'ROS', 78, ids)
            build.cr.commit()
            for exists in (True, False):
                sn = f'REOPEN-LOCK-STALE-{exists}'
                with self.subTest(exists=exists), self.cursor_env() as updater, self.cursor_env() as stale:
                    if exists:
                        self._order_lock(updater, wallet.store.id, sn)
                        updater.cr.commit()
                    stale.cr.execute("SET LOCAL lock_timeout = '2500ms'")
                    self.scalar(stale, 'SELECT txid_current_snapshot()', [])
                    record = self._order_lock(updater, wallet.store.id, sn)
                    updater.cr.commit()
                    with self.assertRaises(psycopg2.errors.SerializationFailure):
                        self._order_lock(stale, wallet.store.id, sn)
                    self.assertEqual(self.scalar(stale, 'SHOW lock_timeout', []), '2500ms')
                    stale.cr.rollback()
                    self._assert_no_order_locks(stale)
                    self.assertEqual(self._order_lock(stale, wallet.store.id, sn).id, record.id)

    @mute_logger('odoo.sql_db')
    def test_reopen_yields_on_busy_order_lock_and_recovers_the_next_pass(self):
        sn = 'REOPEN-BUSY-ORDER'
        with self.committed('ROB') as ids, self.cursor_env() as build:
            wallet = CommittedWallet(build, 'ROB', 79, ids)
            user = wallet.user('reopen')
            order, _invoice, candidate = wallet.order_flow(sn)
            _other_order, _other_invoice, other = wallet.order_flow('REOPEN-FREE-ORDER')
            build.cr.commit()

            def reopen(worker):
                worker = worker(context={'allowed_company_ids': [wallet.company_id]})
                record = worker['omni.shopee.escrow'].browse(candidate.id)
                record.store_id._shopee_escrow_reopen_no_order()
                untouched = (record.state, record.order_id.id, record.no_order_checked_at)
                recovered = worker['omni.shopee.escrow'].browse(other.id).state
                return untouched, recovered

            with self.cursor_env(user.id) as stale, self.cursor_env() as holder:
                self.scalar(stale, 'SELECT txid_current_snapshot()', [])
                self._order_lock(wallet.env, wallet.store.id, sn)
                build.cr.commit()
                holder.cr.rollback()
                self._order_lock(holder, wallet.store.id, sn)
                result = self._run_while_held(holder, stale, reopen)
                self.assertEqual(result, (('skipped', False, False), 'ready'))
                holder.cr.commit()
                stale.cr.commit()
            with self.cursor_env(user.id) as worker:
                self.assertEqual(reopen(worker), (('ready', order.id, False), 'ready'))
                worker.cr.commit()

    @mute_logger('odoo.sql_db')
    def test_settlement_cancellation_retries_while_wallet_holds_order(self):
        sn = 'REOPEN-CANCEL-MATCHED'
        with self.committed('ROX') as ids, self.cursor_env() as build:
            wallet = CommittedWallet(build, 'ROX', 80, ids)
            order, _invoice, escrow = wallet.order_flow(sn)
            escrow.order_id = order
            escrow._sync_state_after_apply()
            escrow._try_post()
            self.assertEqual(escrow.state, 'posted')
            matched = wallet.tx(T_ESCROW_ADD, 100, sn)
            matched._process_one()
            self.assertEqual(matched.state, 'matched')
            fee = wallet.tx(T_FSF, -10, sn)
            manager = wallet.user('manager', groups='account.group_account_manager')
            build.cr.commit()

            def cancel(worker):
                worker = worker(context={'allowed_company_ids': [wallet.company_id]})
                record = worker['omni.shopee.escrow'].browse(escrow.id)
                try:
                    with worker.cr.savepoint():
                        record.action_cancel_settlement('Concurrency test')
                except UserError as error:
                    self.assertIn('being processed', str(error))
                    return record.state
                return record.state

            with self.cursor_env() as holder:
                holder = holder(context={'allowed_company_ids': [wallet.company_id]})
                processing = holder['omni.shopee.wallet.transaction'].browse(fee.id)
                processing._process_one()
                self.assertEqual(processing.state, 'booked')
                self.assertEqual(self._assert_returns_while_held(holder, cancel, manager.id), 'posted')
                holder.cr.commit()
            with self.cursor_env(manager.id) as worker:
                self.assertEqual(cancel(worker), 'to_review')
                worker.cr.commit()
            with self.cursor_env() as check:
                self.assertEqual(check['omni.shopee.wallet.transaction'].browse(matched.id).state, 'new')
                self.assertEqual(check['omni.shopee.wallet.booking'].search_count([
                    ('wallet_tx_id', '=', fee.id),
                ]), 1)
                settlements = check['omni.shopee.escrow'].browse(escrow.id).settlement_log_ids
                self.assertEqual(len(settlements), 1)
                self.assertTrue(settlements.cancelled_at)

    @mute_logger('odoo.sql_db')
    def test_order_import_job_retries_and_links_fee_booked_while_order_was_absent(self):
        sn = 'REOPEN-IMPORT-COD'
        with self.committed('ROI') as ids, self.cursor_env() as build:
            wallet = CommittedWallet(build, 'ROI', 81, ids)
            fee = wallet.tx(T_FSF, -10, sn)
            buyer = wallet.partner('buyer')
            record = wallet.env['omni.input.record'].create({
                'store_id': wallet.store.id, 'name': sn, 'raw_data': {}, 'update_required': False,
            })
            record.process()
            uuid = record.job_uuid
            ids['jobs'].append(uuid)
            build.cr.commit()
            adapter = Mock()
            adapter.parse_order.return_value = {'id': sn}
            order_vals = {'company_id': wallet.company_id, 'omni_store_id': wallet.store.id,
                          'partner_id': buyer.id, 'omni_payment_type': 'cod'}

            def import_order(worker):
                job = Job.load(worker, uuid)
                store_type = type(job.recordset)
                with (patch.object(store_type, '_omni_get_adapter', return_value=adapter),
                      patch.object(store_type, '_omni_prepare_order_vals', return_value=order_vals)):
                    try:
                        with worker.cr.savepoint():
                            job.perform()
                    except RetryableJobError as error:
                        self.assertEqual(error.seconds, 30)
                        self.assertFalse(worker['omni.input.record'].browse(record.id).order_id)
                        self.assertFalse(worker['omni.external.mapping'].search([
                            ('store_id', '=', wallet.store.id), ('code', '=', sn),
                        ]))
                        return None
                order = worker['omni.input.record'].browse(record.id).order_id
                self.assertEqual(order.omni_cod_status, 'failed_loss')
                return order.id

            with self.cursor_env() as holder:
                holder = holder(context={'allowed_company_ids': [wallet.company_id]})
                processing = holder['omni.shopee.wallet.transaction'].browse(fee.id)
                processing._process_one()
                self.assertEqual(processing.state, 'booked')
                self.assertFalse(processing.order_id)
                self.assertIsNone(self._assert_returns_while_held(holder, import_order))
                holder.cr.commit()
            with self.cursor_env() as worker:
                order_id = import_order(worker)
                self.assertTrue(order_id)
                self.assertEqual(import_order(worker), order_id)
                worker.cr.commit()
            with self.cursor_env() as check:
                self.assertEqual(check['omni.shopee.wallet.transaction'].browse(fee.id).order_id.id, order_id)
                self.assertEqual(check['omni.shopee.wallet.booking'].search_count([
                    ('wallet_tx_id', '=', fee.id),
                ]), 1)

    def _assert_order_busy(self, worker, store_id, sn):
        with self.assertRaisesRegex(UserError, 'being processed'):
            with worker.cr.savepoint(flush=False):
                self._order_lock(worker, store_id, sn)

    @mute_logger('odoo.sql_db')
    def test_three_transactions_old_snapshot_never_waits_for_new_updater(self):
        sn = 'REOPEN-LOCK-THREE'
        with self.committed('ROT') as ids, self.cursor_env() as creator:
            wallet = CommittedWallet(creator, 'ROT', 82, ids)
            store_id = wallet.store.id
            creator.cr.commit()
            with self.cursor_env() as stale, self.cursor_env() as updater:
                self.scalar(stale, 'SELECT txid_current_snapshot()', [])
                record = self._order_lock(creator, store_id, sn)
                creator.cr.commit()
                updater.cr.rollback()  # ensure a snapshot newer than the creator's commit
                self._order_lock(updater, store_id, sn)
                self._run_while_held(updater, stale, lambda env: self._assert_order_busy(env, store_id, sn))
                self._assert_no_order_locks(stale)
                updater.cr.commit()
                stale.cr.rollback()
                self.assertEqual(self._order_lock(stale, store_id, sn).id, record.id)

    @mute_logger('odoo.sql_db')
    def test_order_lock_holder_and_snapshot_matrix(self):
        with self.committed('ROM') as ids, self.cursor_env() as creator:
            wallet = CommittedWallet(creator, 'ROM', 83, ids)
            store_id = wallet.store.id
            creator.cr.commit()
            for state in ('insert', 'update', 'advisory', 'committed'):
                for age in ('old', 'visible', 'fresh'):
                    with self.subTest(state=state, age=age), self.cursor_env() as worker, self.cursor_env() as holder:
                        sn = f'REOPEN-MATRIX-{state}-{age}'
                        if age == 'old':
                            self.scalar(worker, 'SELECT txid_current_snapshot()', [])
                        if state != 'insert':
                            self._order_lock(creator, store_id, sn)
                            creator.cr.commit()
                            holder.cr.rollback()
                        if state in ('insert', 'update'):
                            self._order_lock(holder, store_id, sn)
                        elif state == 'advisory':
                            self.assertTrue(self._hold_expected_advisory(holder, store_id, sn))
                        if age == 'visible':
                            # The row now exists, even if the holder has not committed the insert.
                            self.scalar(worker, 'SELECT txid_current_snapshot()', [])
                        if state != 'committed':
                            attempt = partial(self._assert_order_busy, store_id=store_id, sn=sn)
                            self._run_while_held(holder, worker, attempt)
                        elif age == 'old':
                            with self.assertRaises(psycopg2.errors.SerializationFailure):
                                self._order_lock(worker, store_id, sn)
                        else:
                            self.assertTrue(self._order_lock(worker, store_id, sn))

    def _hold_expected_advisory(self, env, store_id, sn):
        return self.scalar(env, 'SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))',
                           [f'omni.shopee.wallet.order.lock:{store_id}:{sn}'])

    @mute_logger('odoo.sql_db')
    def test_lock_key_stays_stable_and_opposite_order_never_waits(self):
        first, second = 'REOPEN-ORDER-A', 'REOPEN-ORDER-B'
        with self.committed('ROK') as ids, self.cursor_env() as left, self.cursor_env() as right:
            wallet = CommittedWallet(left, 'ROK', 84, ids)
            store_id = wallet.store.id
            left.cr.commit()
            right.cr.rollback()
            self._order_lock(left, store_id, first)
            self.assertFalse(self._hold_expected_advisory(right, store_id, first))
            self._order_lock(right, store_id, second)
            self._run_while_held(right, left, lambda env: self._assert_order_busy(env, store_id, second))
            self._run_while_held(left, right, lambda env: self._assert_order_busy(env, store_id, first))
            left.cr.rollback()
            right.cr.rollback()
            self._assert_no_order_locks(left)
            self._assert_no_order_locks(right)
            with left.cr.savepoint(flush=False) as point:
                self._order_lock(left, store_id, first)
                point.rollback()
            self._assert_no_order_locks(left)
            self.assertTrue(self._order_lock(right, store_id, first))
            right.cr.commit()
            self._assert_no_order_locks(right)

    @mute_logger('odoo.sql_db')
    def test_legacy_writer_nowait_and_insert_timeout_restore_previous_setting(self):
        sn = 'REOPEN-LEGACY-WRITER'
        with self.committed('ROG') as ids, self.cursor_env() as creator:
            wallet = CommittedWallet(creator, 'ROG', 85, ids)
            store_id = wallet.store.id
            creator.cr.commit()
            with self.cursor_env() as stale, self.cursor_env() as updater:
                stale.cr.execute("SET LOCAL lock_timeout = '2500ms'")
                self.scalar(stale, 'SELECT txid_current_snapshot()', [])
                record = self._order_lock(creator, store_id, sn)
                creator.cr.commit()
                updater.cr.rollback()
                updater.cr.execute('UPDATE omni_shopee_wallet_order_lock SET touched_at = now() WHERE id = %s',
                                   [record.id])
                with self.cursor_env() as visible:
                    self._run_while_held(updater, visible, lambda env: self._assert_order_busy(env, store_id, sn))

                def timed_insert(env):
                    # There is no caller savepoint to mask a failed restoration or aborted transaction.
                    with self.assertRaisesRegex(UserError, 'being processed'):
                        self._order_lock(env, store_id, sn)

                started = time.monotonic()
                self._run_while_held(updater, stale, timed_insert, limit=1.5)
                self.assertGreaterEqual(time.monotonic() - started, 0.9)
                self.assertEqual(self.scalar(stale, 'SHOW lock_timeout', []), '2500ms')
                updater.cr.commit()
                stale.cr.rollback()
                stale.cr.execute("SET LOCAL lock_timeout = '2500ms'")
                self.assertTrue(self._order_lock(stale, store_id, 'REOPEN-NEW-TIMEOUT'))
                self.assertEqual(self.scalar(stale, 'SHOW lock_timeout', []), '2500ms')

    @mute_logger('odoo.sql_db')
    def test_suspense_booking_and_cancellation_leave_busy_order_untouched(self):
        sn = 'REOPEN-SUSPENSE-POINTER'
        with self.committed('ROP') as ids, self.cursor_env() as build:
            wallet = CommittedWallet(build, 'ROP', 86, ids)
            _order, _invoice, _escrow = wallet.order_flow(sn)
            tx = wallet.tx(T_ESCROW_ADD, 100, sn)
            manager = wallet.user('manager', groups='account.group_account_manager')
            lock_id = self._order_lock(wallet.env, wallet.store.id, sn).id
            build.cr.commit()

            def check_busy(holder, operation, state, booking_id, pointer):
                holder_lock = self._order_lock(holder, wallet.store.id, sn)

                def contend(worker):
                    worker = worker(context={'allowed_company_ids': [wallet.company_id]})
                    candidate = worker['omni.shopee.wallet.transaction'].browse(tx.id)
                    lock_state = worker['omni.shopee.wallet.order.lock'].browse(lock_id).read(
                        ['suspense_tx_id', 'touched_at'])
                    execute = worker.cr.execute
                    writes = []

                    def record_write(query, params=None, log_exceptions=True):
                        sql = worker.cr.mogrify(query, params).lstrip().upper()
                        if sql.startswith((b'INSERT ', b'UPDATE ', b'DELETE ')):
                            writes.append(sql.split(maxsplit=1)[0])
                        return execute(query, params, log_exceptions=log_exceptions)

                    with patch.object(worker.cr, 'execute', side_effect=record_write):
                        with self.assertRaisesRegex(UserError, 'being processed'):
                            operation(candidate)
                    self.assertEqual(writes, [])
                    self.assertEqual((candidate.state, candidate.booking_id.id), (state, booking_id))
                    self.assertFalse(candidate.booking_id.cancelled_at)
                    self.assertEqual(lock_state[0]['suspense_tx_id'] and lock_state[0]['suspense_tx_id'][0], pointer)
                    self.assertEqual(worker['omni.shopee.wallet.order.lock'].browse(lock_id).read(
                        ['suspense_tx_id', 'touched_at']), lock_state)

                self._assert_returns_while_held(holder, contend)
                self.assertEqual(holder_lock.suspense_tx_id.id, pointer)
                holder.cr.commit()

            with self.cursor_env() as holder:
                check_busy(holder, lambda record: record._handle_escrow(), 'new', False, False)
            with self.cursor_env() as worker:
                worker = worker(context={'allowed_company_ids': [wallet.company_id]})
                booking_tx = worker['omni.shopee.wallet.transaction'].browse(tx.id)
                booking_tx._handle_escrow()
                booking_id = booking_tx.booking_id.id
                self.assertTrue(booking_id)
                self.assertEqual(worker['omni.shopee.wallet.order.lock'].browse(lock_id).suspense_tx_id, booking_tx)
                worker.cr.commit()

            with self.cursor_env() as holder:
                check_busy(holder, lambda record: record.with_user(manager.id).action_cancel_booking('Retry'),
                           'booked', booking_id, tx.id)
            with self.cursor_env() as worker:
                worker = worker(context={'allowed_company_ids': [wallet.company_id]})
                cancelled = worker['omni.shopee.wallet.transaction'].browse(tx.id)
                cancelled.with_user(manager.id).action_cancel_booking('Retry')
                self.assertEqual(cancelled.state, 'to_review')
                self.assertTrue(worker['omni.shopee.wallet.booking'].browse(booking_id).cancelled_at)
                self.assertFalse(worker['omni.shopee.wallet.order.lock'].browse(lock_id).suspense_tx_id)

    @mute_logger('odoo.sql_db')
    def test_cancel_retries_after_first_wallet_match(self):
        sn = 'TEST-CANCEL-FIRST-MATCH'
        with self.committed('WST') as ids, self.cursor_env() as build:
            wallet = CommittedWallet(build, 'WST', 89, ids)
            order, _invoice, escrow = wallet.order_flow(sn)
            escrow.order_id = order
            escrow._sync_state_after_apply()
            escrow._try_post()
            self.assertEqual(escrow.state, 'posted')
            tx = wallet.tx(T_ESCROW_ADD, 100, sn)
            manager = wallet.user('manager', groups='account.group_account_manager')
            build.cr.commit()
            with self.cursor_env(manager.id) as stale:
                stale = stale(context={'allowed_company_ids': [wallet.company_id]})
                self.scalar(stale, 'SELECT txid_current_snapshot()', [])
                tx._process_one()
                self.assertEqual(tx.state, 'matched')
                build.cr.commit()
                with self.assertRaises(psycopg2.errors.SerializationFailure):
                    stale['omni.shopee.escrow'].browse(escrow.id).action_cancel_settlement('Cancel settlement')
            with self.cursor_env(manager.id) as retry:
                retry = retry(context={'allowed_company_ids': [wallet.company_id]})
                retry['omni.shopee.escrow'].browse(escrow.id).action_cancel_settlement('Cancel settlement')
                retry.cr.commit()
            with self.cursor_env() as check:
                check = check(context={'allowed_company_ids': [wallet.company_id]})
                cancelled = check['omni.shopee.escrow'].browse(escrow.id)
                observed = check['omni.shopee.wallet.transaction'].browse(tx.id)
                self.assertEqual(cancelled.state, 'to_review')
                self.assertEqual((observed.state, observed.payment_id.id, observed.escrow_id.id), ('new', False, False),
                                 'A wallet transaction still matches a cancelled settlement')


class TestWalletDisableLock(WalletConcurrencyCase):
    """Disabling wallet sync while another transaction holds the sync-state lock."""

    @mute_logger('odoo.sql_db')
    def test_disable_sync_is_refused_while_the_state_lock_is_held(self):
        """With no unfinished pass, a held sync-state lock still refuses disabling sync."""
        with self.committed('T8N3') as ids, self.cursor_env() as build_env:
            wallet = CommittedWallet(build_env, 'T8N3', 81, ids)
            store = wallet.store
            store.write({'state': 'active', 'shopee_wallet_sync_enabled': True})
            build_env.cr.commit()
            state = store._shopee_wallet_state()
            self.assertTrue(store.shopee_wallet_sync_enabled)
            self.assertFalse(state.sync_resume_time or state.sync_resume_date
                             or state.sync_pass_from or state.sync_replaying)
            with self.cursor_env() as holder, self.cursor_env() as env:
                holder.cr.execute(
                    'SELECT id FROM omni_shopee_wallet_sync_state WHERE store_id = %s FOR UPDATE', [store.id])
                other = env['omni.store'].browse(store.id).with_company(wallet.company_id)
                with self.assertRaises(UserError):
                    other.shopee_wallet_sync_enabled = False
                env.cr.rollback()
                holder.cr.rollback()
            with self.cursor_env() as check:
                checked = check['omni.store'].browse(store.id).with_company(wallet.company_id)
                checked_state = checked._shopee_wallet_state()
                self.assertTrue(checked.shopee_wallet_sync_enabled)
                self.assertFalse(checked_state.sync_resume_time)
                self.assertFalse(checked_state.sync_pass_from)
                self.assertEqual(checked_state.last_create_time, datetime(2026, 9, 1))
