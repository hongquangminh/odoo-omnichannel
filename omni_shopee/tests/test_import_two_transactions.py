# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals
# pylint: disable=broad-exception-caught,unnecessary-pass
"""Real concurrent transactions (spec 3.4 b, 3.1b, 3.1a). Each test commits its own store in separate cursors
and deletes it at the end; run on the disposable test DB only."""
from contextlib import contextmanager
from datetime import date

import psycopg2.errors

from odoo import SUPERUSER_ID, api
from odoo.sql_db import db_connect
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

from odoo.addons.omni_core.tests.common import create_store_without_default_products
from odoo.addons.queue_job.exception import RetryableJobError

from .. import order_sweep


class TestImportTwoTransactions(TransactionCase):

    def _cleanup_committed_store(self, env, store_id):
        """Hook for extensions (Task 14 cleans up omni.shopee.order.skipped)."""
        pass

    @contextmanager
    def cursor_env(self, context=None):
        cr = db_connect(self.env.cr.dbname).cursor()
        try:
            yield api.Environment(cr, SUPERUSER_ID, dict(context or {}))
        finally:
            cr.rollback()
            cr.close()

    @contextmanager
    def committed_store(self):
        with self.cursor_env() as env:
            last_job_id = env['queue.job'].search([], order='id desc', limit=1).id or 0
            store = create_store_without_default_products(env, {
                'name': 'Two Tx Store',
                'channel': 'shopee',
                'state': 'active',
            })
            env.cr.commit()
            store_id = store.id
        try:
            yield store_id
        finally:
            with self.cursor_env() as env:
                self._cleanup_committed_store(env, store_id)
                env['omni.input.record'].search([('store_id', '=', store_id)]).unlink()
                env['omni.shopee.import.hold'].search([('store_id', '=', store_id)]).unlink()
                env['omni.shopee.token'].search([('store_id', '=', store_id)]).unlink()
                env['omni.store'].browse(store_id).unlink()
                env['queue.job'].search([
                    ('id', '>', last_job_id),
                    ('model_name', 'in', [
                        'omni.store',
                        'omni.shopee.import.hold',
                        'omni.shopee.import.hold.line',
                    ]),
                ]).unlink()
                env.cr.commit()

    @mute_logger('odoo.sql_db')
    def test_stale_page_cannot_commit_after_a_new_run(self):
        """7g: a page of run R still running when R' starts and commits."""
        with self.committed_store() as store_id:
            with self.cursor_env() as env_a:
                store_a = env_a['omni.store'].browse(store_id)
                run_r = store_a._shopee_import_start_run()
                env_a.cr.commit()
            with self.cursor_env() as env_old, self.cursor_env() as env_new:
                old = env_old['omni.store'].browse(store_id)
                state = old._shopee_import_claim_page(order_sweep.start_token(run_r))   # snapshot taken
                env_new['omni.store'].browse(store_id)._shopee_import_start_run()
                env_new.cr.commit()
                with self.assertRaises(psycopg2.errors.SerializationFailure):
                    old._shopee_import_finish_page(order_sweep.after_complete(state, state.hi - 2, 1))
                    old.env.flush_all()

    @mute_logger('odoo.sql_db')
    def test_two_input_files_for_one_order(self):
        with self.committed_store() as store_id:
            data = {'id': 'SAMEF', 'data': {'order_sn': 'SAMEF', 'order_status': 'READY_TO_SHIP'},
                    'updated_at': '2027-01-01 00:00:00', 'created_at': '2027-01-01 00:00:00'}
            with self.cursor_env({'job_uuid': 'tx-b', 'omni_skip_create_order': True}) as env_b, \
                    self.cursor_env({'omni_skip_create_order': True}) as env_c:
                env_b.cr.execute('SELECT 1')
                env_c['omni.store'].browse(store_id)._omni_create_input_record(data)
                env_c.cr.commit()
                with self.assertRaises(RetryableJobError):
                    env_b['omni.store'].browse(store_id)._omni_create_input_record(data)
            with self.cursor_env() as env:
                self.assertEqual(env['omni.input.record'].search_count(
                    [('store_id', '=', store_id), ('name', '=', 'SAMEF')]), 1)

    def committed_hold(self, store_id, lines=1):
        """A held run with ``lines`` recovery lines, each at the end of its pass ('done', nothing to classify),
        under a configuration that proves them. Returns (hold id, [line ids])."""
        with self.cursor_env() as env:
            store = env['omni.store'].browse(store_id)
            store.write({'shopee_orders_since': date(2026, 1, 1), 'shopee_order_history_floor': date(2026, 1, 1)})
            hold = env['omni.shopee.import.hold'].create({
                'store_id': store_id, 'run_id': 'r', 't0': 2000, 'time_from': 1000, 'state': 'held'})
            line_ids = []
            for n in range(lines):
                line = env['omni.shopee.import.hold.line'].create({
                    'hold_id': hold.id, 'lo': 1500 + 10 * n, 'hi': 1502 + 10 * n, 'order_status': 'READY_TO_SHIP',
                    'recovery_pass_id': f'p{n}', 'recovery_chain_id': f'c{n}', 'recovery_seq': 5,
                    'pin_orders_since': date(2026, 1, 1), 'pin_history_floor': date(2026, 1, 1),
                    'recovery_phase': 'done'})
                line_ids.append(line.id)
            env.cr.commit()
            return hold.id, line_ids

    @mute_logger('odoo.sql_db')
    def test_two_recovery_starts_leave_one_chain(self):
        """7e (rev.7 point 2): two clicks at the same time; one wins, the other cannot commit."""
        with self.committed_store() as store_id:
            _hold_id, (line_id,) = self.committed_hold(store_id)
            with self.cursor_env() as env_b, self.cursor_env() as env_c:
                env_b['omni.shopee.import.hold.line'].browse(line_id).read(['recovery_chain_id'])
                env_c['omni.shopee.import.hold.line'].browse(line_id)._shopee_recovery_start([])
                env_c.cr.commit()
                with self.assertRaises(psycopg2.errors.SerializationFailure):
                    env_b['omni.shopee.import.hold.line'].browse(line_id)._shopee_recovery_start([])
                    env_b.flush_all()

    @mute_logger('odoo.sql_db')
    def test_running_step_of_an_old_chain_cannot_commit_after_a_new_chain(self):
        """7e (rev.7 point 2): a job still running when "Tiếp tục" starts a new chain and commits."""
        with self.committed_store() as store_id:
            _hold_id, (line_id,) = self.committed_hold(store_id)
            with self.cursor_env() as env_old, self.cursor_env() as env_new:
                old = env_old['omni.shopee.import.hold.line'].browse(line_id)
                old.read(['recovery_chain_id'])                              # the old job's snapshot
                env_new['omni.shopee.import.hold.line'].browse(line_id)._shopee_recovery_start([])
                env_new.cr.commit()
                with self.assertRaises(psycopg2.errors.SerializationFailure):
                    old._shopee_recovery_step('c0', 5)                      # passes its own check, writes
                    old.env.flush_all()

    @mute_logger('odoo.sql_db')
    def test_two_lines_resolved_at_the_same_time_release_the_hold(self):
        """Review of the plan, point 5: each transaction resolves one line and sees the other one as open; the
        release attempt writes the shared hold row, so the second one retries and releases."""
        with self.committed_store() as store_id:
            _hold_id, (_line_a, line_b) = self.committed_hold(store_id, lines=2)
            with self.cursor_env() as env_a, self.cursor_env() as env_b:
                env_b['omni.shopee.import.hold.line'].browse(line_b).read(['state'])   # B's snapshot: A open
                env_a['omni.shopee.import.hold.line'].browse(_line_a)._shopee_recovery_step('c0', 5)
                env_a.cr.commit()
                with self.assertRaises(psycopg2.errors.SerializationFailure):
                    env_b['omni.shopee.import.hold.line'].browse(line_b)._shopee_recovery_step('c1', 5)
                    env_b.flush_all()
