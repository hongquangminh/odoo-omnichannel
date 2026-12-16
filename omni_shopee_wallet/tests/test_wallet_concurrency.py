# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name,import-error
# pylint: disable=no-name-in-module,too-many-locals,no-member
"""The hourly cron against real PostgreSQL concurrency: independent cursors, no sleep, no thread, no fake error."""
import time
from datetime import datetime, timezone
from unittest.mock import patch

import psycopg2.errors

from odoo.modules.registry import Registry
from odoo.tests.common import get_db_name
from odoo.tools import mute_logger

from ..const import T_ESCROW_ADD, T_FSF
from .common import ShopeeWalletCase
from .test_wallet_job import CommittedCase, CommittedWallet

SHARED_FIELDS = ('shopee_vendor_partner_id', 'shopee_fee_clearing_account_id', 'shopee_adjustment_account_id',
                 'shopee_wallet_suspense_account_id', 'shopee_wallet_bank_journal_id')
STAGES = ('_shopee_wallet_sync', '_shopee_wallet_backlog', '_shopee_wallet_withdrawal_watch',
          '_shopee_wallet_recompute')


class TestWalletConcurrency(CommittedCase, ShopeeWalletCase):

    @classmethod
    def setUpClass(cls):
        # Independent cursors must see the wallet currency active before the class transaction starts.
        with Registry(get_db_name()).cursor() as cursor:
            cursor.execute("UPDATE res_currency SET active = true WHERE name = 'VND'")
        super().setUpClass()

    # -- helpers ------------------------------------------------------------------------------------
    def build_fixture(self, env, tag, number, ids, stores=1):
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

    def pin_snapshot(self, env, ids):
        """Start the REPEATABLE READ snapshot of ``env`` by reading the probe row."""
        env.cr.execute('SELECT comment FROM res_partner WHERE id = %s', [ids['probe']])

    def conflicting_commit(self, ids):
        """Another transaction updates the probe row and commits after the snapshot was taken."""
        with self.cursor_env() as other:
            other.cr.execute("UPDATE res_partner SET comment = 'other' WHERE id = %s", [ids['probe']])
            other.cr.commit()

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
            wallet, user, stores = self.build_fixture(build_env, 'T8S', 60, ids, stores=2)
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
                self.pin_snapshot(env, ids)
                self.conflicting_commit(ids)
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

    # -- a busy sync state skips only that store's sync step -----------------------------------------
    @mute_logger('odoo.sql_db')
    def test_a_busy_sync_state_lock_skips_only_that_stores_sync_step(self):
        with self.committed('T8B') as ids, self.cursor_env() as build_env:
            _wallet, user, stores = self.build_fixture(build_env, 'T8B', 70, ids, stores=2)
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
