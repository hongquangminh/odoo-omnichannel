# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from odoo.exceptions import UserError
from odoo.addons.queue_job.exception import RetryableJobError

from .. import const, order_sweep
from .import_reliability_common import NOW, ImportCase, as_dt


class TestImportRunGuard(ImportCase):

    def setUp(self):
        super().setUp()
        self.set_resume(NOW - 10 * 3600)
        for i in range(350):
            self.fake.add(f'O{i:05d}', NOW - 10 * 3600 + i * 100)

    def first_job(self):
        self.assertTrue(self.integration._omni_receive_orders_start())
        return self.pending_pages()[-1:]

    def test_first_page_job_carries_its_run_id(self):
        job = self.first_job()
        run_id = self.integration.shopee_import_run_id
        self.assertTrue(run_id)
        self.assertEqual(self.integration.shopee_import_run_seq, 1)
        run = self.env['omni.import.run'].search([
            ('store_id', '=', self.integration.id),
            ('state', '=', 'running'),
        ], limit=1)
        self.assertEqual(run.cursor, order_sweep.start_token(run_id))
        self.assertEqual(list(job.args), [1])

    def test_stale_page_of_an_older_run_is_refused(self):
        """7f: a page of run R requeued after run R' started fails before any Shopee call."""
        job_r = self.first_job()
        self.perform(job_r)
        page2_r = self.pending_pages()[:1]
        page2_r.state = 'failed'
        self.drain()                                      # nothing pending: R's chain is broken
        self.clock += 60
        self.integration._omni_receive_orders_start()     # R' (the failed job does not count as running)
        run_r2 = self.integration.shopee_import_run_id
        calls = len(self.fake.calls)
        resume = self.resume_ts()
        page2_r.state = 'pending'                        # requeue by hand
        with self.assertRaises(UserError):
            self.perform(page2_r)
        self.assertEqual(len(self.fake.calls), calls)
        self.assertEqual(self.integration.shopee_import_run_id, run_r2)
        self.assertEqual(self.resume_ts(), resume)
        self.drain()
        self.assert_all_received()

    def test_requeued_first_page_of_an_older_run_is_refused(self):
        """7g: the first-page job of R (token v2s:R) requeued after R' started."""
        job_r = self.first_job()
        job_r.state = 'failed'
        self.integration._omni_receive_orders_start()
        run_r2, seq = self.integration.shopee_import_run_id, self.integration.shopee_import_run_seq
        job_r.state = 'pending'
        with self.assertRaises(UserError):
            self.perform(job_r)
        self.assertEqual((self.integration.shopee_import_run_id, self.integration.shopee_import_run_seq),
                         (run_r2, seq))

    def test_requeued_finished_page_of_the_running_run_is_refused(self):
        """7g: no second job chain inside one run."""
        job = self.first_job()
        self.perform(job)
        job.state = 'pending'
        with self.assertRaises(UserError):
            self.perform(job)
        self.drain()
        self.assert_all_received()

    def test_two_starts_in_the_same_second_get_different_ids(self):
        first = self.integration._shopee_import_start_run()
        second = self.integration._shopee_import_start_run()
        self.assertNotEqual(first, second)
        with self.assertRaises(UserError):
            self.integration.adapter.receive_orders(page_token=order_sweep.start_token(first))
        self.integration.adapter.receive_orders(page_token=order_sweep.start_token(second))

    def test_retry_after_a_transient_error_runs_again(self):
        """The first pages only overflow and narrow (350 orders); run pages until the first one that fetches
        details, which fails on the missing details; the runner rolls it back; the retry runs it again."""
        self.first_job()
        self.fake.drop_details = {f'O{i:05d}': 2 for i in range(350)}
        for _n in range(50):
            job = self.pending_pages()[:1]
            self.assertTrue(job, 'no page fetched details')
            self.integration.invalidate_recordset()
            seq = self.integration.shopee_import_run_seq
            details_before = self.fake.count('get_order_detail')
            try:
                with self.env.cr.savepoint():       # the job runner rolls a failed job back
                    self.perform(job)
            except RetryableJobError:
                break
            self.assertEqual(self.fake.count('get_order_detail'), details_before, 'a page fetched details')
        else:
            self.fail('no page raised the transient error')
        self.env.invalidate_all()
        self.assertEqual(self.integration.shopee_import_run_seq, seq)    # nothing of the failed page committed
        self.assertEqual(job.state, 'pending')
        self.fake.drop_details = {}
        self.perform(job)
        self.drain()
        self.assert_all_received()

    def test_legacy_cursor_token_is_refused(self):
        """7h bullet 1 / scenario 13."""
        self.first_job()
        run_id, seq = self.integration.shopee_import_run_id, self.integration.shopee_import_run_seq
        with self.assertRaises(UserError):
            self.integration.adapter.receive_orders(page_token='cursor_page_2')
        self.assertEqual((self.integration.shopee_import_run_id, self.integration.shopee_import_run_seq),
                         (run_id, seq))
        self.assertFalse(self.fake.calls)

    def test_none_token_without_the_manual_context_is_refused(self):
        """7h bullet 3: a pre-upgrade first-page job carries page_token=None."""
        self.first_job()
        run_id = self.integration.shopee_import_run_id
        with self.assertRaises(UserError) as caught:
            self.integration.adapter.receive_orders(page_token=None)
        self.assertIn('Import Orders Now', str(caught.exception))
        self.assertIn('wait for the scheduled action', str(caught.exception))
        self.assertEqual(self.integration.shopee_import_run_id, run_id)
        self.assertFalse(self.fake.calls)

    def test_manual_import_still_works(self):
        jobs_before = len(self.pending_pages())
        res = self.integration.action_omni_import_orders_now()
        self.assertEqual(res['tag'], 'display_notification')
        jobs_after = len(self.pending_pages())
        self.assertEqual(jobs_after - jobs_before, 1)
        self.drain()
        self.assert_all_received()
        self.assertFalse(self.integration.shopee_import_run_id)
        self.assertEqual(self.resume_ts(), NOW - const.ORDER_LIST_RUN_END_MARGIN)

    def test_manual_import_refused_while_a_run_is_in_progress(self):
        self.first_job()
        jobs_before = len(self.pending_pages())
        with self.assertRaises(UserError) as caught:
            self.integration.action_omni_import_orders_now()
        self.assertIn('an order import is already running in the background', str(caught.exception))
        jobs_after = len(self.pending_pages())
        self.assertEqual(jobs_after - jobs_before, 0)

    def test_start_while_in_progress_returns_true_and_keeps_the_run(self):
        job = self.first_job()
        run_id = self.integration.shopee_import_run_id
        running = self.env['omni.import.run'].search([
            ('store_id', '=', self.integration.id),
            ('state', '=', 'running'),
        ])
        self.assertTrue(running)
        self.assertTrue(self.integration._omni_receive_orders_start())
        self.assertFalse(self.integration._omni_import_open_run())
        running.invalidate_recordset(['state', 'stop_reason'])
        self.assertEqual(running.state, 'running')
        self.assertEqual(self.integration.shopee_import_run_id, run_id)
        self.assertEqual(len(self.pending_pages()), len(job))

    def test_manual_import_refused_while_held(self):
        self.env['omni.shopee.import.hold'].sudo().create({
            'store_id': self.integration.id,
            'state': 'held',
            'run_id': 'held_test',
            't0': NOW,
            'time_from': NOW - 100,
        })
        jobs_before = len(self.pending_pages())
        with self.assertRaises(UserError) as caught:
            self.integration.action_omni_import_orders_now()
        self.assertIn('order import is held at a dense window', str(caught.exception))
        jobs_after = len(self.pending_pages())
        self.assertEqual(jobs_after - jobs_before, 0)
        self.assertFalse(self.pending_pages())

    def test_shopee_cursor_moved_hook(self):
        state1 = order_sweep.SweepState(
            run_id='test_run',
            seq=1,
            time_from=NOW - 1000,
            t0=NOW,
            hi=NOW,
            width=200,
        )
        token1 = order_sweep.encode(state1)
        # Same state means False
        self.assertFalse(self.integration._omni_import_cursor_moved(token1, token1))

        # Greater seq means True
        state2 = order_sweep.replace(state1, seq=2, hi=NOW - 199)
        token2 = order_sweep.encode(state2)
        self.assertTrue(self.integration._omni_import_cursor_moved(token1, token2))

        # Later window (higher window start / lo) means True
        state3 = order_sweep.replace(state1, width=100)
        token3 = order_sweep.encode(state3)
        self.assertTrue(self.integration._omni_import_cursor_moved(token1, token3))

    def test_shopee_resume_uses_run_end(self):
        run = self.integration._omni_import_open_run()
        run.newest_change = as_dt(NOW - 500)
        self.integration.last_receive_orders_datetime = as_dt(NOW - 3000)
        adapter = self.integration._omni_get_adapter()
        adapter._run_end = NOW
        adapter._run_held = False
        resume = self.integration._omni_import_resume_after(run, adapter)
        expected = as_dt(NOW - const.ORDER_LIST_RUN_END_MARGIN)
        self.assertEqual(resume, expected)

    # Review Focus 3
    def test_inactive_store_starts_no_run(self):
        self.integration.state = 'draft'
        self.assertFalse(self.integration._omni_receive_orders_start())
        self.assertFalse(self.integration.shopee_import_run_id)
