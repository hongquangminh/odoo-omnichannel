# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from odoo.exceptions import UserError
from odoo.addons.queue_job.exception import RetryableJobError

from .. import const, order_sweep
from .import_reliability_common import NOW, ImportCase

MANUAL_RUN_CONTEXT_KEY = 'shopee_manual_import_run_id'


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
        self.assertIn(order_sweep.start_token(run_id), job.kwargs.get('page_token') or str(job.args))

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
            self.integration._omni_receive_orders_page(page_token=None)
        # the test-tab button "Import Orders" lands here too: the message must not blame an upgrade only
        self.assertIn('tab Kiểm thử', str(caught.exception))
        self.assertEqual(self.integration.shopee_import_run_id, run_id)
        self.assertFalse(self.fake.calls)

    def test_none_token_with_a_stale_manual_context_is_refused(self):
        """Spec 3.1b: page_token=None is accepted only when the context run id is the current run."""
        self.first_job()
        run_id = self.integration.shopee_import_run_id
        stale = self.integration.with_context(**{MANUAL_RUN_CONTEXT_KEY: 'a-run-that-is-over'})
        with self.assertRaises(UserError):
            stale._omni_receive_orders_page(page_token=None)
        self.assertEqual(self.integration.shopee_import_run_id, run_id)
        self.assertFalse(self.fake.calls)
        self.integration.with_context(**{MANUAL_RUN_CONTEXT_KEY: run_id})._omni_receive_orders_page(
            page_token=None)
        self.assertTrue(self.fake.calls)

    def test_manual_import_still_works(self):
        self.integration._omni_import_recent_orders()
        self.assert_all_received()
        self.assertFalse(self.integration.shopee_import_run_id)
        self.assertEqual(self.resume_ts(), NOW - const.ORDER_LIST_RUN_END_MARGIN)

    def test_manual_import_refused_while_a_run_is_in_progress(self):
        self.first_job()
        with self.assertRaises(UserError):
            self.integration._omni_import_recent_orders()

    # Review Focus 3
    def test_inactive_store_starts_no_run(self):
        self.integration.state = 'draft'
        self.assertFalse(self.integration._omni_receive_orders_start())
        self.assertFalse(self.integration.shopee_import_run_id)
