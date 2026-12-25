# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
# pylint: disable=invalid-name,inconsistent-return-statements,translation-required,cell-var-from-loop
from collections import Counter
from datetime import date
import json
import math
from unittest.mock import patch

import psycopg2.errors

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger

from .. import const, order_sweep
from ..exceptions import ShopeeAPIError, ShopeeResponseFormatError
from ..models.omni_shopee_import_hold import BLOCKING_OUTCOMES, MEMBER_OUTCOMES
from ..shopee_api import ShopeeAPIClient
from .import_reliability_common import DAY, NOW, ImportCase

JOB = '_shopee_recovery_step'


class TestImportRecovery(ImportCase):
    """Spec criteria 7c-7e. A dense READY_TO_SHIP second in the middle of the run (spec 3.1a)."""

    DENSE = NOW - 50

    def setUp(self):
        super().setUp()
        self.set_resume(NOW - 100)
        for ts in (NOW - 90, NOW - 80, NOW - 70):
            self.fake.add(f'OLD{ts}', ts)
        for i in range(150):
            self.fake.add(f'D{i:03d}', self.DENSE, status='READY_TO_SHIP', create_time=NOW - 5 * DAY - i)
        self.L = date(2026, 1, 1)
        self.integration.sudo().write({'shopee_orders_since': self.L, 'shopee_order_history_floor': self.L})

    # -- helpers ------------------------------------------------------------------------------------------
    def held_run(self):
        self.run_import_held()
        hold = self.env['omni.shopee.import.hold'].search([('store_id', '=', self.integration.id)])
        self.assertEqual(hold.state, 'held')
        return hold

    def start(self, hold, pasted=''):
        wizard = self.env['omni.shopee.dense.window.resolve'].create({
            'hold_id': hold.id, 'pasted_order_sns': pasted
        })
        wizard.action_start()
        return wizard

    def recover(self, hold, pasted=''):
        self.start(hold, pasted)
        self.drain_recovery()
        hold.invalidate_recordset()
        return hold.line_ids

    def pending_jobs(self):
        return self.env['queue.job'].search([('method_name', '=', JOB), ('state', '=', 'pending')], order='id')

    def drain_recovery(self, limit=500):
        """Perform the recovery jobs one by one, each in its own savepoint like the job runner (a failing job is
        rolled back and marked failed; the checkpoints of the jobs before it stay). Returns [(Shopee calls of
        every kind, paced)] per job."""
        stats = []
        for _n in range(limit):
            job = self.pending_jobs()[:1]
            if not job:
                return stats
            before = len(self.fake.calls)
            try:
                with self.env.cr.savepoint():
                    self.perform(job)
            except Exception:
                job.state = 'failed'
                raise
            stats.append((len(self.fake.calls) - before, bool(job.eta)))
        self.fail('recovery does not end')

    def blind(self, *sns):
        """The cursor walks never return these orders (the premise of criteria 7c and 7e). Set after the held
        run, so the sweep itself is not affected."""
        self.fake.cursor_blind |= set(sns)

    def add_processed(self):
        """A second dense status in the same second: two lines in one hold."""
        for i in range(150):
            self.fake.add(f'P{i:03d}', self.DENSE, status='PROCESSED', create_time=NOW - 5 * DAY - i)

    # 7c --------------------------------------------------------------------------------------------------
    def test_history_scan_starts_at_store_local_midnight(self):
        self.integration.shop_tz = 'America/Sao_Paulo'
        hold = self.held_run()
        self.start(hold)
        _kind, scan = order_sweep.decode(hold.line_ids[0].recovery_scan_state)
        # 2026-01-01 00:00 in Sao Paulo is 03:00 UTC (the previous day in Vietnam is different).
        self.assertEqual(scan.time_from, 1767236400)

    def test_history_scan_finds_what_the_cursor_missed(self):
        hold = self.held_run()
        self.fake.add('X90', self.DENSE, status='READY_TO_SHIP', create_time=NOW - 90 * DAY)
        self.fake.update('D007', NOW + 30, status='PROCESSED')          # changed while the date was held
        self.blind('X90', 'D003')
        adapter, cursor, seen = self.integration.adapter, '', set()
        while True:                                                       # premise: one real cursor walk misses X90
            page, cursor, more = adapter._fetch_order_list(self.DENSE - 1, self.DENSE + 1, cursor=cursor,
                                                           order_status='READY_TO_SHIP')
            seen.update(page)
            if not more or not cursor:
                break
        self.assertTrue(seen)
        self.assertNotIn('X90', seen)
        line = self.recover(hold)
        self.assertEqual(line.state, 'resolved', line.blocking_reason)
        self.assertEqual(line.method, 'auto')
        self.assertEqual(line.orders_since, self.L)
        self.assertTrue(self.input_file('X90'))
        self.assertTrue(self.input_file('D003'))
        self.assertEqual(hold.state, 'resolved')
        self.assertEqual(self.resume_ts(), max(line.hi for line in hold.line_ids) + 1)
        self.clock = NOW + 600
        self.run_import()
        self.assert_all_received()

    def test_release_keeps_the_run_end_margin_for_an_older_dense_window(self):
        """Review of !222, point 2: orders updated in the last minutes before t0 may not have been listed yet,
        so the date is not t0 - 1 but t0 - ORDER_LIST_RUN_END_MARGIN (and never back)."""
        hold = self.held_run()
        hold.line_ids.write({'lo': NOW - 2001, 'hi': NOW - 2000, 'state': 'resolved', 'method': 'auto',
                             'pin_orders_since': self.L, 'pin_history_floor': self.L})
        self.set_resume(NOW - 5000)
        self.assertTrue(hold._shopee_try_release())
        self.assertEqual(self.resume_ts(), hold.t0 - const.ORDER_LIST_RUN_END_MARGIN)

    def test_release_advances_past_a_dense_window_at_t0(self):
        """A resolved window with hi >= t0 must resume after hi, not clamp back into it."""
        hold = self.held_run()
        hold.line_ids.write({
            'lo': hold.t0 - 1,
            'hi': hold.t0 + 1,
            'state': 'resolved',
            'method': 'auto',
            'pin_orders_since': self.L,
            'pin_history_floor': self.L,
        })
        self.set_resume(NOW - 5000)
        self.assertTrue(hold._shopee_try_release())
        max_hi = max(hold.line_ids.mapped('hi'))
        self.assertGreater(self.resume_ts(), max_hi)
        self.assertEqual(self.resume_ts(), max_hi + 1)

    def test_sliding_cursor_over_a_reshuffled_list(self):
        """A real sliding cursor: every call reshuffles the second, so the three cursor walks skip some orders
        and repeat others. Recovery must not depend on them."""
        self.use_fake(type(self.fake)(order='shuffle', seed=3))
        for ts in (NOW - 90, NOW - 80, NOW - 70):
            self.fake.add(f'OLD{ts}', ts)
        for i in range(150):
            self.fake.add(f'D{i:03d}', self.DENSE, status='READY_TO_SHIP', create_time=NOW - 5 * DAY - i)
        hold = self.held_run()
        line = self.recover(hold)
        self.assertEqual(line.state, 'resolved', line.blocking_reason)
        self.assert_all_received()

    def test_recovery_is_chunked_and_paced(self):
        """Every kind of Shopee call counts, escrow included (150 imports = 150 escrow calls)."""
        hold = self.held_run()
        self.start(hold)
        escrow = self.fake.count('get_escrow_detail')
        stats = self.drain_recovery()
        hold.invalidate_recordset()
        self.assertEqual(hold.line_ids.state, 'resolved', hold.line_ids.blocking_reason)
        self.assertEqual(self.fake.count('get_escrow_detail') - escrow, 150)
        self.assertGreater(len(stats), 6)
        for calls, paced in stats:
            self.assertLessEqual(calls, const.RECOVERY_API_CALLS_PER_JOB)
            self.assertTrue(paced)

    def test_members_found_only_by_the_history_scan_are_imported_over_several_jobs(self):
        """The history job reaches the import budget: the remaining members wait as pending candidates."""
        hold = self.held_run()
        self.blind(*[f'D{i:03d}' for i in range(150)])
        self.start(hold)
        stats = self.drain_recovery()
        hold.invalidate_recordset()
        self.assertEqual(hold.line_ids.state, 'resolved', hold.line_ids.blocking_reason)
        self.assert_all_received()
        for calls, _paced in stats:
            self.assertLessEqual(calls, const.RECOVERY_API_CALLS_PER_JOB)

    def test_cursor_that_cycles_is_bounded(self):
        """A -> B -> A: a repeated token is not enough, the walk ends after RECOVERY_CURSOR_MAX_PAGES."""
        hold = self.held_run()
        real = ShopeeAPIClient._fetch_order_list
        cursors = []

        def cycling(client, time_from, time_to, cursor='', page_size=100, time_range_field='update_time',
                    order_status=None):
            if time_range_field == 'update_time':
                cursors.append(cursor)
                return ['D001'], ('B' if cursor == 'A' else 'A'), True
            return real(client, time_from, time_to, cursor=cursor, page_size=page_size,
                        time_range_field=time_range_field, order_status=order_status)
        with patch.object(ShopeeAPIClient, '_fetch_order_list', autospec=True, side_effect=cycling):
            line = self.recover(hold)
        self.assertEqual(len(cursors), 3 * const.RECOVERY_CURSOR_MAX_PAGES)
        self.assertEqual(line.state, 'resolved', line.blocking_reason)

    def test_failure_midway_then_continue_does_not_scan_again(self):
        hold = self.held_run()
        failed = {}

        def fail_once(fake, params):
            history = [p for p in fake.list_params() if p['time_range_field'] == 'create_time']
            if len(history) == 3 and not failed:
                failed['window'] = (params['time_from'], params['time_to'])
                raise UserError('Shopee is down')
        self.fake.on_list = fail_once
        line_cls = type(self.env['omni.shopee.import.hold.line'])
        with patch.object(line_cls, '_RECOVERY_HISTORY_LIST_CALLS', 1):      # one list call per job
            self.start(hold)
            with self.assertRaises(UserError):
                self.drain_recovery()          # per-job savepoints: earlier jobs keep their checkpoints
            self.env.invalidate_all()
            self.assertEqual(hold.line_ids.state, 'open')
            self.recover(hold)                                                 # "Tiếp tục": same pass, new chain
        self.assertEqual(hold.line_ids.state, 'resolved', hold.line_ids.blocking_reason)
        windows = Counter((p['time_from'], p['time_to']) for p in self.fake.list_params()
                          if p['time_range_field'] == 'create_time')
        self.assertEqual([w for w, n in windows.items() if n > 1], [failed['window']])   # only the failed call again

    # 7d --------------------------------------------------------------------------------------------------
    @mute_logger('odoo.sql_db')
    def test_recovery_propagates_database_conflicts_for_queue_retry(self):
        line = self.held_run().line_ids
        detail = self.fake.orders['D001']
        for code, error in [('40001', psycopg2.errors.SerializationFailure),
                            ('40P01', psycopg2.errors.DeadlockDetected),
                            ('55P03', psycopg2.errors.LockNotAvailable)]:
            with self.subTest(code=code):
                def conflict(*args):
                    self.env.cr.execute("DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = %s; END $$", [code])

                with patch.object(type(self.integration), '_omni_create_input_record',
                                  side_effect=conflict), self.assertRaises(error):
                    line._shopee_import(self.integration, self.integration.adapter, detail, NOW)
                self.assertFalse(self.input_file('D001'))
                self.assertEqual(line.state, 'open')
        outcome, message = line._shopee_import(self.integration, self.integration.adapter, detail, NOW)
        self.assertEqual((outcome, message), ('imported', False))
        self.assertTrue(self.input_file('D001'))

    def test_missing_detail_keeps_the_line_open(self):
        hold = self.held_run()
        resume = self.resume_ts()
        self.fake.drop_details['D005'] = math.inf
        line = self.recover(hold, pasted='D005\nD006')
        self.assertEqual(line.state, 'open')
        self.assertIn('D005', line.blocking_reason)
        self.assertEqual(self.resume_ts(), resume)
        self.fake.drop_details.clear()
        line = self.recover(hold)                           # next click: the blocked candidate is tried again
        self.assertEqual(line.state, 'resolved', line.blocking_reason)

    def test_detail_without_update_time_keeps_the_line_open(self):
        """Membership cannot be decided without update_time: never treated as 0 (not_member)."""
        hold = self.held_run()
        resume = self.resume_ts()
        real = ShopeeAPIClient._fetch_order_details

        def strip(client, sns):
            return [{k: v for k, v in d.items() if not (k == 'update_time' and d['order_sn'] == 'D010')}
                    for d in real(client, sns)]
        with patch.object(ShopeeAPIClient, '_fetch_order_details', autospec=True, side_effect=strip):
            line = self.recover(hold)
        self.assertEqual(line.state, 'open')
        self.assertEqual(line.candidate_ids.filtered(lambda c: c.order_sn == 'D010').outcome, 'error')
        self.assertEqual(hold.state, 'held')
        self.assertEqual(self.resume_ts(), resume)
        line = self.recover(hold)
        self.assertEqual(line.state, 'resolved', line.blocking_reason)

    @mute_logger('odoo.addons.omni_shopee.models.omni_store')
    def test_status_not_applied_counts_as_error(self):
        """rev.7 point 4: the existing file keeps its old snapshot and the function does not raise."""
        hold = self.held_run()
        file = self.env['omni.input.record'].create({
            'store_id': self.integration.id, 'name': 'D001',
            'raw_data': json.dumps({'order_sn': 'D001', 'order_status': 'UNPAID'})})
        partner = self.env['res.partner'].create({'name': 'Buyer D001'})
        order = self.env['sale.order'].create({
            'partner_id': partner.id, 'omni_store_id': self.integration.id
        })
        order._omni_create_mapping(self.integration, 'D001')
        file.order_id = order
        with patch.object(type(self.integration), '_shopee_process_order_status_webhook',
                          side_effect=ValueError('boom')):
            line = self.recover(hold)
        self.assertEqual(line.state, 'open')
        cand = line.candidate_ids.filtered(lambda c: c.order_sn == 'D001')
        self.assertEqual(cand.outcome, 'error')

    # 7e --------------------------------------------------------------------------------------------------
    def test_member_only_found_by_the_cursor_blocks(self):
        hold = self.held_run()
        self.fake.history_floor = NOW - 5 * DAY - 10       # the create_time listing silently drops D011..
        line = self.recover(hold)
        self.assertEqual(line.state, 'open')
        self.assertIn('D011', line.blocking_reason)

    def test_missing_l_or_floor_blocks_with_a_tech_activity(self):
        for values in ({'shopee_orders_since': False},
                       {'shopee_order_history_floor': False},
                       {'shopee_order_history_floor': date(2026, 6, 1)}):
            with self.subTest(values=values):
                savepoint = self.env.cr.savepoint()
                try:
                    hold = self.held_run()
                    self.integration.sudo().write(values)
                    line = self.recover(hold)
                    self.assertEqual(line.state, 'open')
                    self.assertTrue(self.env['mail.activity'].search_count([
                        ('res_id', '=', self.integration.id), ('res_model', '=', 'omni.store'),
                        ('summary', '=', 'Shopee: dense window needs technical attention')]))
                finally:
                    savepoint.close(rollback=True)
                    self.env.invalidate_all()

    def test_silent_api_cut_with_unknown_floor_blocks(self):
        """rev.6 point 1: Shopee drops orders created before F without error; L < F; X created before F."""
        hold = self.held_run()
        self.fake.add('X', self.DENSE, status='READY_TO_SHIP', create_time=NOW - 200 * DAY)
        self.fake.history_floor = NOW - 100 * DAY
        self.integration.sudo().shopee_order_history_floor = False
        self.blind('X')
        line = self.recover(hold)
        self.assertEqual(line.state, 'open')
        self.assertFalse(self.input_file('X'))

    def test_dense_history_window_blocks_and_is_retried_on_continue(self):
        """A history window with more than 100 orders blocks the line; once the data changed, "Tiếp tục" retries
        the failed window (the checkpoint is kept) and the line resolves."""
        hold = self.held_run()
        for i in range(120):
            self.fake.add(f'H{i:03d}', NOW - 30 * DAY, status='READY_TO_SHIP', create_time=NOW - 40 * DAY)
        line = self.recover(hold)
        self.assertEqual(line.state, 'open')
        self.assertTrue(line.history_error)
        self.assertTrue(line.recovery_scan_state)
        for i in range(120):                                       # the second is not dense any more
            self.fake.orders[f'H{i:03d}']['create_time'] = NOW - 40 * DAY - i * 100
        line = self.recover(hold)
        self.assertEqual(line.state, 'resolved', line.blocking_reason)
        self.assertFalse(line.history_error)

    def refuse_listing_by(self, field):
        """Shopee refuses every listing by ``field`` with a permanent error (e.g. a range that is too old)."""
        def refuse(_fake, params):
            if params['time_range_field'] == field:
                raise ShopeeAPIError('get_order_list', 'error_param', 'time range is too old')
        self.fake.on_list = refuse

    def test_permanent_error_of_the_history_scan_is_recorded_and_retried(self):
        """Review of 9.5b, finding 1: a permanent Shopee error is recorded on every line (not a failed job that
        stops the chain); "Tiếp tục" retries once Shopee answers again."""
        self.add_processed()
        hold = self.held_run()
        self.assertEqual(len(hold.line_ids), 2)
        self.refuse_listing_by('create_time')
        lines = self.recover(hold)                       # no job fails: drain_recovery would re-raise it
        self.assertEqual(set(lines.mapped('state')), {'open'})
        for line in lines:
            self.assertIn('error_param', line.history_error or '')
            self.assertTrue(line.recovery_scan_state)
        self.assertTrue(self.env['mail.activity'].search_count([
            ('res_id', '=', self.integration.id), ('res_model', '=', 'omni.store'),
            ('summary', '=', 'Shopee: dense window needs technical attention')]))
        self.fake.on_list = None
        lines = self.recover(hold)
        self.assertEqual(set(lines.mapped('state')), {'resolved'}, lines.mapped('blocking_reason'))
        self.assertEqual(hold.state, 'resolved')

    def test_every_blocked_line_reaches_the_technical_activity(self):
        """Review of 9.5b, finding 5: one to-do per store, but the reasons of every blocked line are in it
        (and the same text is not appended twice)."""
        self.add_processed()
        hold = self.held_run()
        self.refuse_listing_by('create_time')
        self.recover(hold)
        activity = self.env['mail.activity'].search([
            ('res_id', '=', self.integration.id), ('res_model', '=', 'omni.store'),
            ('summary', '=', 'Shopee: dense window needs technical attention')])
        self.assertEqual(len(activity), 1)
        for status in ('READY_TO_SHIP', 'PROCESSED'):
            self.assertEqual(activity.note.count(f'({status})'), 1, activity.note)
        self.recover(hold)                            # the same reasons again: nothing is appended
        for status in ('READY_TO_SHIP', 'PROCESSED'):
            self.assertEqual(activity.note.count(f'({status})'), 1, activity.note)

    def test_permanent_error_of_the_cursor_walk_is_recorded_and_the_scan_still_runs(self):
        """Same finding for the secondary source: the history scan (the primary one) still runs; the line stays
        open with the error until "Tiếp tục" walks the cursor again."""
        hold = self.held_run()
        self.refuse_listing_by('update_time')
        line = self.recover(hold)
        self.assertEqual(line.state, 'open')
        self.assertIn('error_param', line.cursor_error or '')
        self.assertTrue(self.input_file('D001'), 'the history scan ran although the cursor walk failed')
        self.fake.on_list = None
        line = self.recover(hold)
        self.assertEqual(line.state, 'resolved', line.blocking_reason)
        self.assertFalse(line.cursor_error)

    def test_secret_in_error_message_does_not_appear_in_hold_reason_or_activity(self):
        """Item 2: Upstream error secrets must not appear in errors, hold reason, or activity note."""
        fake_secret = 'SUPER_SECRET_TOKEN_99999'
        self.add_processed()
        hold = self.held_run()

        def refuse_with_secret(_fake, _p):
            raise ShopeeAPIError(
                'get_order_list', 'error_param', f'Invalid token: {fake_secret}', request_id='req-sec-1'
            )
        self.fake.on_list = refuse_with_secret
        lines = self.recover(hold)
        for line in lines:
            self.assertNotIn(fake_secret, line.history_error or '')
            self.assertNotIn(fake_secret, line.cursor_error or '')
            self.assertNotIn(fake_secret, line.blocking_reason or '')
        activity = self.env['mail.activity'].search([
            ('res_id', '=', self.integration.id), ('res_model', '=', 'omni.store'),
            ('summary', '=', 'Shopee: dense window needs technical attention'),
        ])
        for act in activity:
            self.assertNotIn(fake_secret, act.note or '')

    def test_shop_start_after_the_window_sends_no_inverted_range(self):
        """Review of 9.5b, minor 4: L later than the window means no history to scan (an order cannot be created
        after it was updated); Shopee never gets time_from > time_to."""
        hold = self.held_run()
        late = date(2027, 3, 1)
        self.integration.sudo().write({'shopee_orders_since': late, 'shopee_order_history_floor': late})
        self.recover(hold)
        for params in self.fake.list_params():
            self.assertLessEqual(int(params['time_from']), int(params['time_to']), params)

    def test_a_member_in_a_status_the_import_ignores_does_not_block(self):
        """The extra outcome of 9.5b: a window member whose current status is not imported is processed (nothing to
        import), unlike a missing detail or an error."""
        line = self.held_run().line_ids
        detail = {'order_sn': 'U1', 'order_status': 'UNPAID', 'update_time': self.DENSE}
        outcome, message = line._shopee_membership(detail, self.DENSE, NOW)
        self.assertEqual((outcome, message), ('not_synced_status', False))
        self.assertIn('not_synced_status', MEMBER_OUTCOMES)
        self.assertNotIn('not_synced_status', BLOCKING_OUTCOMES)
        detail['order_status'] = 'READY_TO_SHIP'
        self.assertEqual(line._shopee_membership(detail, self.DENSE, NOW), (None, False))     # a member to import
        self.assertEqual(line._shopee_membership(detail, NOW + 1, NOW)[0], 'newer')
        self.assertEqual(line._shopee_membership(detail, self.DENSE - 1000, NOW)[0], 'not_member')

    def test_changing_l_starts_a_new_pass(self):
        """rev.7 point 3: pass pinned with L1; L moved to L0 < L1 before resolution; X created in [L0, L1)."""
        hold = self.held_run()
        late = date(2026, 12, 1)
        self.integration.sudo().write({'shopee_orders_since': late, 'shopee_order_history_floor': late})
        self.fake.add('X', self.DENSE, status='READY_TO_SHIP',
                      create_time=order_sweep.shop_day_start_ts(date(2026, 11, 15)))
        self.blind('X')
        with patch.object(type(self.env['omni.shopee.import.hold.line']), '_shopee_recovery_evaluate',
                          autospec=True, side_effect=lambda line: None):
            self.start(hold)
            self.drain_recovery()              # the L1 pass scanned everything but did not evaluate
        line = hold.line_ids
        self.integration.sudo().write({'shopee_orders_since': date(2026, 1, 1),
                                       'shopee_order_history_floor': date(2026, 1, 1)})
        line._shopee_recovery_evaluate()       # an old pass never resolves under a changed scope
        self.assertEqual(line.state, 'open')
        line = self.recover(hold)              # "Tiếp tục": new pass from L0
        self.assertTrue(self.input_file('X'))
        self.assertEqual(line.state, 'resolved')

    def test_resolved_line_is_reopened_when_l_moves_earlier(self):
        """Review of the plan, point 4: line A resolved with a late L, line B still open; L is corrected. A's
        proof no longer covers [L0, L1): the next click reopens A, and the hold is released only after both."""
        self.add_processed()
        hold = self.held_run()
        self.assertEqual(len(hold.line_ids), 2)
        late = date(2026, 12, 1)
        self.integration.sudo().write({'shopee_orders_since': late, 'shopee_order_history_floor': late})
        self.fake.add('X', self.DENSE, status='READY_TO_SHIP',
                      create_time=order_sweep.shop_day_start_ts(date(2026, 11, 15)))
        self.blind('X')
        self.fake.drop_details['P005'] = math.inf         # keeps the PROCESSED line open
        self.recover(hold)
        by_status = {line.order_status: line for line in hold.line_ids}
        self.assertEqual(by_status['READY_TO_SHIP'].state, 'resolved')      # proved with the late L
        self.assertEqual(by_status['PROCESSED'].state, 'open')
        self.assertFalse(self.input_file('X'))
        self.assertEqual(hold.state, 'held')
        self.fake.drop_details.clear()
        self.integration.sudo().write({'shopee_orders_since': self.L, 'shopee_order_history_floor': self.L})
        self.start(hold)
        self.assertEqual({line.order_status: line.state for line in hold.line_ids},
                         {'READY_TO_SHIP': 'open', 'PROCESSED': 'open'})    # A was reopened by the click
        self.assertEqual(len(self.pending_jobs()), 1)                        # one chain at a time per hold
        self.drain_recovery()
        hold.invalidate_recordset()
        self.assertTrue(self.input_file('X'))
        self.assertEqual(hold.state, 'resolved')

    def test_release_refuses_a_line_proved_under_another_scope(self):
        """Defence in depth: the configuration changes after the lines were evaluated, before the release."""
        hold = self.held_run()
        line = hold.line_ids
        line.sudo().write({'state': 'resolved', 'method': 'auto', 'recovery_pass_id': 'p',
                           'pin_orders_since': date(2026, 12, 1), 'pin_history_floor': date(2026, 12, 1)})
        self.assertFalse(hold._shopee_try_release())
        self.assertEqual(line.state, 'open')
        self.assertEqual(hold.state, 'held')

    def test_stale_or_retried_recovery_job_is_refused(self):
        hold = self.held_run()
        self.start(hold)
        first = self.pending_jobs()[:1]
        self.perform(first)
        first.state = 'pending'                # retry of a finished job
        with self.assertRaises(UserError):
            self.perform(first)
        self.start(hold)                       # second click: new chain; the old chain's next job is stale
        stale = self.pending_jobs()[:1]
        with self.assertRaises(UserError):
            self.perform(stale)
        self.drain_recovery()
        self.assertEqual(hold.line_ids.state, 'resolved')

    def test_no_manual_resolution_path(self):
        """Q5: no field, button or RPC resolves a line without the proof."""
        hold = self.held_run()
        manager = new_test_user(self.env, login='p95b_m2',
                                groups='base.group_user,omni_core.group_omni_manager')
        with self.assertRaises(AccessError):
            hold.line_ids.with_user(manager).write({'state': 'resolved'})
        wizard_fields = self.env['omni.shopee.dense.window.resolve']._fields
        self.assertFalse({'confirm', 'confirmed', 'force'} & set(wizard_fields))

    def test_other_company_manager_cannot_start_recovery(self):
        hold = self.held_run()
        other = self.env['res.company'].create({'name': 'Other Co (recovery)'})
        manager = new_test_user(self.env, login='p95b_m_other',
                                groups='base.group_user,omni_core.group_omni_manager',
                                company_id=other.id, company_ids=[(6, 0, other.ids)])
        with self.assertRaises(AccessError):
            self.env['omni.shopee.dense.window.resolve'].with_user(manager).create({'hold_id': hold.id}).action_start()
        self.assertFalse(self.pending_jobs())

    # Review Focus 4
    def test_pasted_list_with_commas_and_duplicates(self):
        hold = self.held_run()
        line = self.recover(hold, pasted='D001, D001;D002\n\n')
        pasted = line.candidate_ids.filtered('from_pasted').mapped('order_sn')
        self.assertEqual(sorted(pasted), ['D001', 'D002'])

    # Review Focus 5
    def test_recovery_on_a_store_set_to_draft(self):
        hold = self.held_run()
        self.start(hold)
        self.integration.state = 'draft'
        self.drain_recovery()
        self.assertEqual(hold.line_ids.state, 'resolved')

    def test_classify_records_permanent_order_detail_fetch_errors(self):
        hold = self.held_run()
        line = hold.line_ids
        for err, expected in (
            (ShopeeAPIError('get_order_detail', 'error_param', 'Invalid order_sn'), 'error_param'),
            (ShopeeResponseFormatError('get_order_detail', 'response.order_list'), 'response.order_list'),
        ):
            with self.subTest(error=type(err).__name__):
                pass_id = f'pass-{type(err).__name__}'
                line.sudo().write({'recovery_pass_id': pass_id})
                with patch.object(ShopeeAPIClient, '_fetch_order_details', side_effect=err):
                    line._shopee_classify({'TYPO-SN': {'from_pasted'}}, {'imports': 5})
                cand = line.candidate_ids.filtered(lambda c: c.pass_id == pass_id and c.order_sn == 'TYPO-SN')
                self.assertEqual(len(cand), 1)
                self.assertEqual(cand.outcome, 'error')
                self.assertIn(expected, cand.message)
                self.assertFalse(line._shopee_pending().filtered(lambda c: c.order_sn == 'TYPO-SN'))

    def test_multiple_dense_lines_same_status_share_one_history_scan(self):
        """GitHub #243: two dense lines of the same status share a single create_time history scan."""
        hold = self.held_run()
        second_dense = self.DENSE - 100
        self.fake.add('S001', second_dense, status='READY_TO_SHIP', create_time=NOW - 5 * DAY - 20)
        self.fake.add('S002', second_dense, status='READY_TO_SHIP', create_time=NOW - 5 * DAY - 21)
        hold.sudo()._shopee_add_line(second_dense, second_dense + 1, 'READY_TO_SHIP')
        # Simulate a fresh recovery start on a multi-line hold (before any line ran a pass).
        hold.line_ids.sudo().write({'recovery_pass_id': False, 'recovery_scan_state': False})
        self.fake.calls.clear()
        lines = self.recover(hold).sorted('id')
        self.assertEqual(len(lines), 2)
        self.assertEqual(set(lines.mapped('state')), {'resolved'})
        self.assertEqual(hold.state, 'resolved')
        self.assertGreater(lines[0].recovery_list_calls, 3)
        # Sibling line only runs its 3 cursor walks; it never restarts the create_time history scan.
        self.assertEqual(lines[1].recovery_list_calls, 3)
        imported = set(self.env['omni.input.record'].search([('store_id', '=', self.integration.id)]).mapped('name'))
        self.assertTrue({'S001', 'S002'}.issubset(imported))
