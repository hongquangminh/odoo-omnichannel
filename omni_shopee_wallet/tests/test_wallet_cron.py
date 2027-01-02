# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-class-docstring,missing-function-docstring,too-many-public-methods
# pylint: disable=invalid-name,import-error,no-name-in-module,too-many-locals,no-member
"""The hourly wallet cron: who runs it, what it queues, and which errors stop the run (Task 8)."""
import time
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import call, patch

import psycopg2.errors
import requests

from odoo import fields
from odoo.exceptions import UserError, ValidationError
from odoo.tools import mute_logger

from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient
from odoo.addons.queue_job.job import Job

from ..const import ALERT_WITHDRAWAL_LATE, T_ESCROW_ADD, T_FSF, T_WD_CREATED
from ..models import omni_store_wallet_cron
from .common import WalletSyncCase

STAGES = ('_shopee_wallet_sync', '_shopee_wallet_backlog', '_shopee_wallet_withdrawal_watch',
          '_shopee_wallet_recompute')
CRON_LOGGER = 'odoo.addons.omni_shopee_wallet.models.omni_store_wallet_cron'
SAFETY_LOGGER = 'odoo.addons.omni_core.models.omni_store'
SECRET = 'LEAKMARK990101'


class TestWalletCron(WalletSyncCase):

    def setUp(self):
        super().setUp()
        self.enable_sync()
        self.set_alert_user()

    # -- helpers ------------------------------------------------------------------------------------
    def cron_store(self, store=None):
        """The store as the real cron user sees it: not the superuser, no sudo."""
        return self.cron_env().browse((store or self.shopee_store).id)

    def second_store(self):
        """Another active store of the same company with its own wallet journal and an opened ledger."""
        first = self.shopee_store
        journal = self.env['account.journal'].create({
            'name': 'Shopee wallet 2', 'type': 'bank', 'code': 'SPW2', 'company_id': self.company.id})
        (journal.inbound_payment_method_line_ids | journal.outbound_payment_method_line_ids).write({
            'payment_account_id': journal.default_account_id.id})
        store = self.env['omni.store'].create({
            'name': 'Wallet store two', 'channel': 'shopee', 'state': 'active', 'company_id': self.company.id,
            'shopee_shop_id': '990101000002', 'shop_tz': 'Asia/Ho_Chi_Minh',
            'shopee_escrow_start_date': '2026-09-01', 'shopee_wallet_journal_id': journal.id,
            'shopee_vendor_partner_id': first.shopee_vendor_partner_id.id,
            'shopee_fee_clearing_account_id': first.shopee_fee_clearing_account_id.id,
            'shopee_adjustment_account_id': first.shopee_adjustment_account_id.id,
            'shopee_wallet_start_date': '2026-09-01',
            'shopee_wallet_suspense_account_id': self.suspense.id,
            'shopee_wallet_bank_journal_id': self.bank.id,
            'shopee_wallet_sync_enabled': True,
        })
        store._shopee_wallet_state().sudo().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': '2026-09-01 00:00:00'})
        return store

    def test_store_rejects_shared_wallet_liquidity(self):
        second = self.second_store()
        second.shopee_wallet_sync_enabled = False
        journal = second.shopee_wallet_journal_id
        journal.default_account_id = self.wallet.default_account_id
        (journal.inbound_payment_method_line_ids | journal.outbound_payment_method_line_ids).write({
            'payment_account_id': journal.default_account_id.id})
        with self.assertRaisesRegex(ValidationError, 'dedicated liquidity account'):
            second.shopee_wallet_sync_enabled = True

    def test_journal_rejects_shared_wallet_liquidity(self):
        journal = self.second_store().shopee_wallet_journal_id
        with self.assertRaisesRegex(ValidationError, 'dedicated liquidity account'):
            journal.default_account_id = self.wallet.default_account_id

    def active_stores(self):
        return self.cron_env().search([
            ('channel', '=', 'shopee'), ('state', '=', 'active'), ('shopee_wallet_sync_enabled', '=', True)])

    def spy_stages(self, calls, stages=STAGES):
        """Record ``(stage, store id)`` of every stage and let it run unchanged."""
        Store = type(self.env['omni.store'])
        stack = ExitStack()
        for name in stages:
            original = getattr(Store, name)

            def wrapper(store, *args, _name=name, _original=original, **kwargs):
                calls.append((_name, store.id))
                return _original(store, *args, **kwargs)

            stack.enter_context(patch.object(Store, name, autospec=True, side_effect=wrapper))
        self.addCleanup(stack.close)
        return stack

    def jobs(self, identity=None, like=None):
        domain = [('identity_key', '=', identity)] if identity else [('identity_key', 'like', like)]
        return self.env['queue.job'].search(domain)

    def stuck_escrow_tx(self, amount=278080):
        """An escrow wallet line whose wait expired before Phase 7 posted the escrow."""
        tx = self.make_tx(T_ESCROW_ADD, amount, order_sn=self.escrow_alias(278080))
        tx._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'no_escrow'))
        return tx

    def rematch_jobs(self, tx):
        return self.jobs(f'shopee_wallet_rematch:{tx.store_id.id}:{tx.id}')

    def perform(self, job):
        """Run the stored job as a worker does: loaded by its UUID, as the user who queued it."""
        return Job.load(self.env, job.uuid).perform()

    # -- the cron: stages, errors, safety ------------------------------------------------------------
    def test_cron_runs_every_stage_when_one_fails(self):
        Store = type(self.shopee_store)
        patchers = {name: patch.object(Store, name, autospec=True) for name in STAGES}
        mocks = {name: patcher.start() for name, patcher in patchers.items()}
        self.addCleanup(lambda: [patcher.stop() for patcher in patchers.values()])
        mocks['_shopee_wallet_sync'].side_effect = RuntimeError(SECRET)
        with self.assertLogs(CRON_LOGGER, level='WARNING') as captured:
            self.cron_env()._cron_shopee_wallet()
        for name in STAGES:
            self.assertTrue(mocks[name].called, name)
        message = '\n'.join(captured.output)
        self.assertIn('RuntimeError', message)
        self.assertNotIn(SECRET, message)            # the class name only, never the message

    def test_cron_refuses_superuser_before_any_work(self):
        self.make_tx(T_FSF, -1)
        model = self.cron_env()
        before = self.env['queue.job'].search([])
        Store = type(model)
        for elevated in (model.with_user(1), model.with_env(model.env(su=True))):
            with self.subTest(uid=elevated.env.uid):
                self.assertTrue(elevated.env.su)
                with ExitStack() as stack:
                    blocked = [stack.enter_context(patch.object(Store, method, autospec=True))
                               for method in ('search', 'write', 'with_delay')]
                    blocked.append(stack.enter_context(patch.object(type(self.Tx), 'with_delay', autospec=True)))
                    api_call = stack.enter_context(patch.object(ShopeeAPIClient, '_shopee_request', autospec=True))
                    with self.assertLogs(SAFETY_LOGGER, level='ERROR') as captured:
                        self.assertIs(elevated._cron_shopee_wallet(), False)
                    for operation in [*blocked, api_call]:
                        operation.assert_not_called()
                self.assertIn('omni_shopee_wallet.ir_cron_shopee_wallet', captured.records[0].getMessage())
                self.assertEqual(self.env['queue.job'].search([]), before)

    def test_cron_by_an_ordinary_user_queues_jobs_with_that_uid_and_su_false(self):
        txs = self.make_tx(T_FSF, -1) | self.make_tx(T_FSF, -2)
        self.assertFalse(self.cron_env().env.su)
        with self.serve([]):
            self.cron_env()._cron_shopee_wallet()
        queued = self.env['queue.job']
        for tx in txs:
            job = self.jobs(f'shopee_wallet_tx:{self.shopee_store.id}:{tx.id}')
            self.assertEqual(len(job), 1)
            queued |= job
            recordset = Job.load(self.env, job.uuid).recordset
            self.assertEqual((recordset.env.uid, recordset.env.su), (self.cron_operator.id, False))
            self.assertEqual((job.user_id, job.company_id), (self.cron_operator, self.company))
        self.assertEqual(len(queued), 2)

    def test_timeout_at_the_first_store_sync_still_runs_its_other_steps_and_the_second_store(self):
        second = self.second_store()
        first, last = self.active_stores()[:2]
        self.assertEqual(set((first | last).ids), {self.shopee_store.id, second.id})
        calls = []
        self.spy_stages(calls)
        Store = type(self.shopee_store)

        def listing(store, _time_from, _time_to):
            if store.id == first.id:
                raise requests.Timeout(SECRET)
            return []

        with patch.object(Store, '_shopee_wallet_list_window', autospec=True, side_effect=listing), \
                self.assertLogs(CRON_LOGGER, level='WARNING') as captured:
            self.cron_env()._cron_shopee_wallet()
        self.assertEqual(calls, [(stage, store.id) for store in (first, last) for stage in STAGES])
        self.assertIn('Timeout', '\n'.join(captured.output))
        self.assertNotIn(SECRET, '\n'.join(captured.output))

    def test_a_business_error_in_the_configuration_check_does_not_stop_later_stores(self):
        second = self.second_store()
        first = self.active_stores()[:1]
        calls = []
        self.spy_stages(calls)
        Store = type(self.shopee_store)
        original = Store._shopee_wallet_config_missing

        def config(store):
            if store.id == first.id:
                raise UserError(SECRET)
            return original(store)

        with patch.object(Store, '_shopee_wallet_config_missing', autospec=True, side_effect=config), \
                self.serve([]), self.assertLogs(CRON_LOGGER, level='WARNING') as captured:
            self.cron_env()._cron_shopee_wallet()
        self.assertEqual({store_id for _stage, store_id in calls}, {self.shopee_store.id, second.id})
        for store_id in (self.shopee_store.id, second.id):
            self.assertEqual([stage for stage, sid in calls if sid == store_id], list(STAGES))
        self.assertIn('UserError', '\n'.join(captured.output))
        self.assertNotIn(SECRET, '\n'.join(captured.output))

    def test_a_failing_configuration_check_does_not_stop_the_run(self):
        """P5: even a plain error of the configuration check never stops sync, enqueue or the next store."""
        second = self.second_store()
        calls = []
        self.spy_stages(calls)
        Store = type(self.shopee_store)
        with patch.object(Store, '_shopee_wallet_config_missing', autospec=True, side_effect=ValueError(SECRET)), \
                self.serve([]), self.assertLogs(CRON_LOGGER, level='WARNING') as captured:
            self.cron_env()._cron_shopee_wallet()
        self.assertEqual({store_id for _stage, store_id in calls}, {self.shopee_store.id, second.id})
        self.assertEqual(len(calls), 2 * len(STAGES))
        self.assertIn('ValueError', '\n'.join(captured.output))
        self.assertNotIn(SECRET, '\n'.join(captured.output))

    def test_missing_configuration_is_logged_and_does_not_skip_the_store(self):
        calls = []
        self.spy_stages(calls)
        # The constraint refuses this on a store with the wallet on: unset it in SQL, as an old install could be.
        self.env.cr.execute('UPDATE omni_store SET shopee_wallet_suspense_account_id = NULL WHERE id = %s',
                            [self.shopee_store.id])
        self.env.invalidate_all()
        self.assertTrue(self.cron_store()._shopee_wallet_config_missing())
        with self.serve([]), self.assertLogs(CRON_LOGGER, level='WARNING') as captured:
            self.cron_env()._cron_shopee_wallet()
        self.assertEqual([stage for stage, _store in calls], list(STAGES))
        self.assertIn('configuration incomplete', '\n'.join(captured.output))

    @mute_logger('odoo.sql_db')
    def test_a_plain_sql_error_inside_the_listing_stops_the_whole_run(self):
        """A real SQL error is not a business error: it leaves the cron and the transaction is rolled back, so the
        first store's real transaction and cursor never survive a run that cannot finish."""
        second = self.second_store()
        first, last = self.active_stores()[:2]
        self.assertEqual(set((first | last).ids), {self.shopee_store.id, second.id})
        Store = type(self.shopee_store)
        original = Store._shopee_wallet_list_window
        item = self.chain(0, [(10, T_FSF, -1500)])
        seen = {'second': 0, 'tx_when_second_lists': None, 'cursor_when_second_lists': None}
        before = {store.id: store._shopee_wallet_state().last_create_time for store in (first, last)}

        def listing(store, time_from, time_to):
            if store.id == first.id:
                return [dict(row) for row in item if time_from <= row['create_time'] <= time_to]
            seen['second'] += 1
            seen['tx_when_second_lists'] = self.Tx.search_count([('store_id', '=', first.id)])
            seen['cursor_when_second_lists'] = first._shopee_wallet_state().last_create_time
            store.env.cr.execute('SELECT 1/0')
            return original(store, time_from, time_to)

        with patch.object(Store, '_shopee_wallet_list_window', autospec=True, side_effect=listing):
            with self.assertRaises(psycopg2.errors.DivisionByZero), self.env.cr.savepoint():
                self.cron_env()._cron_shopee_wallet()
        self.assertEqual(seen['second'], 1)
        self.assertEqual(seen['tx_when_second_lists'], 1)                  # store one had really written
        self.assertTrue(seen['cursor_when_second_lists'])                  # ... and moved its watermark
        self.assertNotEqual(seen['cursor_when_second_lists'], before[first.id])
        self.env.invalidate_all()                                          # rolled back with the failed run
        self.assertEqual(self.Tx.search_count([('store_id', '=', first.id)]), 0)
        self.assertEqual(first._shopee_wallet_state().last_create_time, before[first.id])
        self.assertFalse(self.env['queue.job'].search([('identity_key', 'like', 'shopee_wallet_tx:')]))

    def test_cron_rotates_to_starved_shop_after_time_budget_stop(self):
        """GitHub #221: a second shop must not starve when the wallet cron stops after the first shop."""
        second = self.second_store()
        store_type = type(self.shopee_store)
        seen = []

        def record(store):
            seen.append(store.id)

        with patch.object(store_type, '_shopee_wallet_log_config', autospec=True, side_effect=record), \
                patch.object(store_type, '_shopee_wallet_sync', autospec=True), \
                patch.object(store_type, '_shopee_wallet_backlog', autospec=True), \
                patch.object(store_type, '_shopee_wallet_withdrawal_watch', autospec=True), \
                patch.object(store_type, '_shopee_wallet_recompute', autospec=True), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False) as progress:
            self.cron_env()._cron_shopee_wallet()
            self.cron_env()._cron_shopee_wallet()
        self.assertEqual(seen, [self.shopee_store.id, second.id])
        self.assertEqual(progress.call_args_list, [
            call(0, remaining=0), call(1, remaining=0), call(0, remaining=1),
        ] * 2)

    def test_wallet_sync_commits_per_slice_and_stops_when_time_budget_ends(self):
        """GitHub #227: multi-slice wallet backfill commits each saved slice and stops when time is up."""
        self.shopee_store.shopee_wallet_start_date = fields.Date.today() - timedelta(days=35)
        self.shopee_store._shopee_wallet_state().sudo().write({'last_create_time': False})
        listed = []

        def fake_list(_store, time_from, time_to):
            listed.append((time_from, time_to))
            return []

        store_type = type(self.shopee_store)
        with patch.object(store_type, '_shopee_wallet_list_window', autospec=True, side_effect=fake_list), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False) as progress:
            done = self.shopee_store._shopee_wallet_sync()
        self.assertFalse(done)
        self.assertEqual(len(listed), 1)
        self.assertEqual(progress.call_args_list, [call(0, remaining=0)])
        state = self.shopee_store._shopee_wallet_state()
        self.assertFalse(state.last_create_time)
        self.assertTrue(state.sync_resume_time)

    def test_cron_stamp_skips_when_sync_state_row_is_locked(self):
        """GitHub #221: stamping last_cron_at uses NOWAIT so a busy sync_state row never deadlocks the cron."""
        state = self.shopee_store._shopee_wallet_state().sudo()
        state.last_cron_at = False
        cr = self.env.cr
        real_execute = cr.execute

        def locked(query, params=None, *args, **kwargs):  # pylint: disable=keyword-arg-before-vararg
            if 'FOR UPDATE NOWAIT' in str(query) and 'omni_shopee_wallet_sync_state' in str(query):
                raise psycopg2.errors.LockNotAvailable('row is locked')
            return real_execute(query, params, *args, **kwargs)

        with patch.object(cr, 'execute', side_effect=locked):
            self.assertFalse(self.shopee_store._omni_stamp_sync_state_cron(state))
        self.assertFalse(state.last_cron_at)

    @mute_logger('odoo.sql_db')
    def test_cron_keeps_wallet_work_when_stamp_cannot_serialize(self):
        store = self.shopee_store
        state = store._shopee_wallet_state().sudo()
        cursor = '2026-10-01 00:00:00'
        real_execute = self.env.cr.execute

        def execute(query, *args, **kwargs):
            if 'FOR UPDATE NOWAIT' in str(query) and 'omni_shopee_wallet_sync_state' in str(query):
                return real_execute("DO $$ BEGIN RAISE EXCEPTION 'stamp conflict' USING ERRCODE = '40001'; END $$")
            return real_execute(query, *args, **kwargs)

        def sync(shop):
            shop._shopee_wallet_state().sudo().last_create_time = cursor

        with patch.object(self.env.cr, 'execute', side_effect=execute), \
                patch.object(type(store), '_shopee_wallet_sync', autospec=True, side_effect=sync):
            self.cron_env()._cron_shopee_wallet()
        self.assertEqual(str(state.last_create_time), cursor)
        self.assertFalse(state.last_cron_at)

    # -- backlog: one job per transaction, only once the ledger is open ------------------------------
    def test_backlog_enqueues_one_job_per_new_transaction(self):
        txs = self.make_tx(T_FSF, -1) | self.make_tx(T_FSF, -2)
        store = self.cron_store()
        store._shopee_wallet_backlog()
        store._shopee_wallet_backlog()
        jobs = self.jobs(like='shopee_wallet_tx:%')
        self.assertEqual(sorted(jobs.mapped('identity_key')),
                         sorted(f'shopee_wallet_tx:{self.shopee_store.id}:{tx.id}' for tx in txs))
        self.assertEqual(set(jobs.mapped('channel')), {'root.shopee'})

    def test_backlog_stops_when_only_pending_transactions_remain(self):
        txs = self.make_tx(T_FSF, -1) | self.make_tx(T_FSF, -2) | self.make_tx(T_FSF, -3)
        store_type = type(self.shopee_store)
        with patch.object(omni_store_wallet_cron, 'BACKLOG_BATCH_LIMIT', 2), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=True):
            self.cron_store()._shopee_wallet_backlog()
            self.cron_store()._shopee_wallet_backlog()
        self.assertEqual(len(self.jobs(like=f'shopee_wallet_tx:{self.shopee_store.id}:%')), len(txs))

    def test_backlog_waits_for_opening(self):
        tx = self.make_tx(T_FSF, -1)
        self.wallet_state.sudo().opening_set = False
        self.cron_store()._shopee_wallet_backlog()
        self.assertFalse(self.jobs(f'shopee_wallet_tx:{self.shopee_store.id}:{tx.id}'))

    def test_job_enqueued_with_identity(self):
        tx = self.make_tx(T_FSF, -1500)
        store = self.cron_store()
        store._shopee_wallet_backlog()
        store._shopee_wallet_backlog()
        job = self.jobs(f'shopee_wallet_tx:{self.shopee_store.id}:{tx.id}')
        self.assertEqual((len(job), job.method_name, job.channel), (1, '_shopee_wallet_process', 'root.shopee'))
        self.assertIn(tx.transaction_id, job.name)
        self.assertEqual((job.user_id, job.company_id), (self.cron_operator, self.company))
        loaded = Job.load(self.env, job.uuid)
        self.assertEqual((loaded.recordset, loaded.recordset.env.su), (tx, False))
        self.assertEqual(self.env['queue.job'].search_count([('uuid', '=', job.uuid)]), 1)
        self.perform(job)                                     # the stored job really books it, as its user
        self.assertEqual((tx.state, tx.booking_id.kind), ('booked', 'entry'))

    def test_backlog_rematches_no_escrow_once_escrow_posted(self):
        tx = self.stuck_escrow_tx()
        store = self.cron_store()
        store._shopee_wallet_backlog()
        self.assertFalse(self.rematch_jobs(tx))               # escrow not posted yet: nothing to rematch
        _order, escrow = self.settle_escrow(self.escrow_alias(278080))
        store._shopee_wallet_backlog()
        store._shopee_wallet_backlog()
        job = self.rematch_jobs(tx)
        self.assertEqual((len(job), job.method_name, job.channel), (1, '_shopee_wallet_rematch', 'root.shopee'))
        self.perform(job)
        self.assertEqual((tx.state, tx.escrow_id, tx.payment_id, tx.review_kind),
                         ('matched', escrow, escrow.payment_id, False))
        self.assertFalse(tx.booking_ids)

    def test_rematch_amount_differs_goes_to_amount_mismatch(self):
        tx = self.stuck_escrow_tx(amount=278081)
        self.settle_escrow(self.escrow_alias(278080))
        self.cron_store()._shopee_wallet_backlog()
        self.perform(self.rematch_jobs(tx))
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'amount_mismatch'))
        self.assertFalse(tx.booking_ids)

    def test_rematch_without_posted_escrow_stays_and_never_books_suspense(self):
        tx = self.stuck_escrow_tx()
        self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': self.escrow_alias(278080),
            'state': 'skipped', 'skip_reason': 'cancelled_empty'})
        self.cron_store()._shopee_wallet_backlog()
        self.assertFalse(self.rematch_jobs(tx))
        tx.with_user(self.cron_operator)._shopee_wallet_rematch()     # even called directly: matching only
        self.assertEqual((tx.state, tx.review_kind, tx.suspense), ('to_review', 'no_escrow', False))
        self.assertFalse(tx.booking_ids)

    def test_rematch_ignores_other_review_kinds(self):
        tx = self.stuck_escrow_tx()
        tx._to_review('escrow_review', 'checked by hand')
        self.settle_escrow(self.escrow_alias(278080))
        self.cron_store()._shopee_wallet_backlog()
        self.assertFalse(self.rematch_jobs(tx))
        tx.with_user(self.cron_operator)._shopee_wallet_rematch()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'escrow_review'))

    def test_rematch_job_function_on_shopee_channel(self):
        function = self.env.ref('omni_shopee_wallet.job_function_shopee_wallet_rematch')
        self.assertEqual((function.method, function.channel_id),
                         ('_shopee_wallet_rematch', self.env.ref('omni_shopee.channel_shopee')))

    def test_backlog_jobs_carry_no_superuser_and_one_job_per_transaction(self):
        """SA7-I7: each job is its own record set, in its own company, never a batch run as superuser."""
        txs = self.make_tx(T_FSF, -1) | self.make_tx(T_FSF, -2) | self.make_tx(T_FSF, -3)
        self.cron_store()._shopee_wallet_backlog()
        for tx in txs:
            job = self.jobs(f'shopee_wallet_tx:{self.shopee_store.id}:{tx.id}')
            self.assertEqual(Job.load(self.env, job.uuid).recordset, tx)
            self.assertEqual(job.company_id, self.company)

    def test_backlog_drains_multiple_batches_and_stops_when_time_budget_ends(self):
        """GitHub #228: backlog loops in BACKLOG_BATCH_LIMIT batches until empty or cron time runs out."""
        txs = [self.make_tx(T_FSF, -(idx + 1)) for idx in range(5)]
        store = self.cron_store()
        with patch.object(omni_store_wallet_cron, 'BACKLOG_BATCH_LIMIT', 2):
            store._shopee_wallet_backlog()
            queued = [tx for tx in txs if self.jobs(f'shopee_wallet_tx:{self.shopee_store.id}:{tx.id}')]
            self.assertEqual(queued, txs)

    def test_backlog_stops_on_time_budget_and_resumes_from_cursor_skipping_pending(self):
        """GitHub #228: when cron time ends after a batch, cursor is saved and next run resumes cleanly."""
        txs = [self.make_tx(T_FSF, -(idx + 1)) for idx in range(5)]
        store = self.cron_store()
        store_type = type(store)
        with patch.object(omni_store_wallet_cron, 'BACKLOG_BATCH_LIMIT', 2), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False) as progress:
            store._shopee_wallet_backlog()
            queued = [tx for tx in txs if self.jobs(f'shopee_wallet_tx:{self.shopee_store.id}:{tx.id}')]
            self.assertEqual(queued, txs[:2])
            self.assertEqual(progress.call_args_list, [call(0, remaining=0)])

            store._shopee_wallet_backlog()
            queued = [tx for tx in txs if self.jobs(f'shopee_wallet_tx:{self.shopee_store.id}:{tx.id}')]
            self.assertEqual(queued, txs[:4])

            store._shopee_wallet_backlog()
            queued = [tx for tx in txs if self.jobs(f'shopee_wallet_tx:{self.shopee_store.id}:{tx.id}')]
            self.assertEqual(queued, txs)

    def test_backlog_rotates_past_completed_jobs_for_waiting_transactions_and_wraps(self):
        timestamp = int(time.time())
        tx1 = self.make_tx(T_ESCROW_ADD, 1, ts=timestamp, order_sn='990101WAIT0001')
        tx2 = self.make_tx(T_ESCROW_ADD, 2, ts=timestamp, order_sn='990101WAIT0002')
        store = self.cron_store()
        prefix = f'shopee_wallet_tx:{store.id}:'
        finished = self.env['queue.job']

        with patch.object(omni_store_wallet_cron, 'BACKLOG_BATCH_LIMIT', 1), \
                patch.object(type(store), '_omni_cron_commit_progress', return_value=False):
            for tx in (tx1, tx2):
                store._shopee_wallet_backlog()
                job = self.jobs(like=f'{prefix}%') - finished
                self.assertEqual(job.mapped('identity_key'), [f'{prefix}{tx.id}'])
                self.perform(job)
                job.button_done()
                self.assertEqual((job.state, tx.state), ('done', 'new'))
                finished |= job

            store._shopee_wallet_backlog()
            job = self.jobs(like=f'{prefix}%') - finished
            self.assertEqual(job.mapped('identity_key'), [f'{prefix}{tx1.id}'])

    # -- balance check actions -----------------------------------------------------------------------
    def test_balance_check_actions_open_the_right_records(self):
        self.init_opening(0)
        tx = self.make_tx(T_FSF, -1, balance=-1)
        _order, escrow = self.settle_escrow(self.escrow_alias(278080))      # a Phase 7 payment with no wallet line
        self.wallet_state.sudo().last_create_time = escrow.release_time.replace(year=2027)   # synced past it
        check = self.env['omni.shopee.wallet.balance.check']._recompute(
            self.shopee_store, tx.local_date, tx.local_date)
        self.assertEqual(self.Tx.search(check.action_open_unprocessed()['domain']), tx)
        self.assertEqual(self.env['omni.shopee.escrow'].search(check.action_open_orphans()['domain']), escrow)
        self.assertEqual(check.orphan_payment_count, 1)

    # -- withdrawals that never complete -------------------------------------------------------------
    def test_withdrawal_watch_alerts_once(self):
        old = self.make_tx(T_WD_CREATED, -1000, withdrawal_id=990101001)
        older = self.make_tx(T_WD_CREATED, -2000, withdrawal_id=990101002, ts=1790916131 - 3600)
        recent = self.make_tx(T_WD_CREATED, -3000, withdrawal_id=990101003, ts=int(time.time()) - 3600)
        done = self.make_tx(T_WD_CREATED, -4000, withdrawal_id=990101004, ts=1790916131 - 7200)
        for tx in (old, older, recent, done):
            tx._process_one()
            self.assertEqual(tx.state, 'booked')
        done.withdrawal_completed = True
        store = self.cron_store()
        store._shopee_wallet_withdrawal_watch()
        store._shopee_wallet_withdrawal_watch()                      # a re-run adds nothing
        self.assertEqual(len(self.alerts(ALERT_WITHDRAWAL_LATE, old)), 1)
        self.assertEqual(len(self.alerts(ALERT_WITHDRAWAL_LATE, older)), 1)
        self.assertFalse(self.alerts(ALERT_WITHDRAWAL_LATE, recent))
        self.assertFalse(self.alerts(ALERT_WITHDRAWAL_LATE, done))
        activities = self.env['mail.activity'].sudo().search([('omni_alert_key', '=', ALERT_WITHDRAWAL_LATE)])
        self.assertEqual(len(activities), 2)
        self.assertEqual(activities.mapped('user_id'), self.accountant)
        self.assertEqual(set(activities.mapped('res_model')), {'omni.shopee.wallet.transaction'})
        self.assertEqual(set(activities.mapped('res_id')), {old.id, older.id})
        # marking one Done must not bring it back on the next hourly watch (#359)
        activities.filtered(lambda activity: activity.res_id == old.id).action_feedback()
        self.assertFalse(self.alerts(ALERT_WITHDRAWAL_LATE, old))
        store._shopee_wallet_withdrawal_watch()
        self.assertFalse(self.alerts(ALERT_WITHDRAWAL_LATE, old))
        archived = self.env['mail.activity'].sudo().with_context(active_test=False).search([
            ('res_model', '=', old._name), ('res_id', '=', old.id), ('omni_alert_key', '=', ALERT_WITHDRAWAL_LATE)])
        self.assertEqual(len(archived), 1)
        self.assertFalse(archived.active)
        self.assertEqual(len(self.alerts(ALERT_WITHDRAWAL_LATE, older)), 1)

    # -- dirty days are read for the store only -------------------------------------------------------
    def test_recompute_reads_and_consumes_only_the_marks_of_its_own_store(self):
        self.init_opening(0)
        Dirty = self.env['omni.shopee.wallet.dirty.date']
        Dirty.search([]).unlink()
        other = self.second_store()
        mine = Dirty.create({'store_id': self.shopee_store.id, 'date': '2026-09-10'})
        theirs = Dirty.create({'store_id': other.id, 'date': '2026-09-05'})
        self.cron_store()._shopee_wallet_recompute()
        self.assertFalse(mine.exists())
        self.assertTrue(theirs.exists())
        Check = self.env['omni.shopee.wallet.balance.check']
        self.assertTrue(Check.search([('store_id', '=', self.shopee_store.id), ('date', '=', '2026-09-10')]))
        self.assertFalse(Check.search([('store_id', '=', other.id)]))
        self.assertIn(self.company.id, self.cron_env().env.companies.ids)
