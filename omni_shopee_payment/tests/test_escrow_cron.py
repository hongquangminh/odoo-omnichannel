# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,import-error,no-name-in-module,invalid-name
"""Cron source ports from XEDAP P/ at 7c945c2, plus slice 2 regressions."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from functools import partial
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import mute_logger

from odoo.addons.omni_shopee.exceptions import ShopeeResponseFormatError
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job

from . import test_return_credit_note as credit_note  # the module, so its tests are not collected twice
from .common import ShopeePaymentCase
from .test_escrow_concurrency import TestEscrowConcurrency as EscrowFixture

LIST = 'odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_escrow_list'


class TestEscrowCron(ShopeePaymentCase):
    """Preserve source discovery, paging, cursor and backlog behavior."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cron_operator = new_test_user(
            cls.env, login='sp_cron_operator_fixture',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=cls.company.id, company_ids=[(6, 0, cls.company.ids)])

    def setUp(self):
        super().setUp()
        self.env['queue.job'].search([('method_name', '=', '_shopee_sync_escrow')]).unlink()
        self.shopee_store._shopee_escrow_sync_state().last_release_time = datetime(2026, 9, 20)

    def _jobs(self):
        return self.env['queue.job'].search([('method_name', '=', '_shopee_sync_escrow')])

    def test_cron_blocks_superuser_before_any_work(self):
        """Both uid=1 and an elevated operator must stop before touching stores or jobs."""
        model = self.env['omni.store'].with_user(self.cron_operator)
        logger = 'odoo.addons.omni_core.models.omni_store'
        before = self._jobs()
        for elevated in (model.with_user(1), model.with_env(model.env(su=True))):
            with self.subTest(uid=elevated.env.uid):
                self.assertTrue(elevated.env.su)
                with ExitStack() as stack:
                    blocked = [stack.enter_context(patch.object(type(model), method, autospec=True))
                               for method in ('search', 'write', 'with_delay')]
                    api_call = stack.enter_context(patch(LIST, autospec=True))
                    with self.assertLogs(logger, level='ERROR') as captured:
                        self.assertIs(elevated._cron_shopee_escrow(), False)
                    for operation in blocked + [api_call]:
                        operation.assert_not_called()
                self.assertEqual(len(captured.records), 1)
                message = captured.records[0].getMessage()
                for hint in ('omni_shopee_payment.ir_cron_shopee_escrow', 'user_id',
                             'omni_core.group_omni_user', 'sales_team.group_sale_salesman',
                             'account.group_account_user'):
                    self.assertIn(hint, message)
                self.assertEqual(self._jobs(), before)

    def test_cron_operator_discovers_unprivileged_job(self):
        """The ordinary three-group cron user still discovers releases and queues its own job."""
        self.assertFalse(self.env['omni.store'].with_user(self.cron_operator).env.su)
        with patch(LIST, autospec=True, return_value=(
                [{'order_sn': 'CRON-ORDINARY', 'escrow_release_time': 1790916131}], False)), \
             self.assertNoLogs('odoo.addons.omni_core.models.omni_store', level='ERROR'):
            self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_escrow()
        jobs = self._jobs()
        self.assertEqual(jobs.mapped('identity_key'),
                         [f'shopee_escrow:{self.shopee_store.id}:CRON-ORDINARY'])
        job = Job.load(self.env, jobs.uuid)
        self.assertEqual((job.recordset.env.uid, job.recordset.env.su), (self.cron_operator.id, False))

    def test_discovery_pages_and_enqueues(self):
        """Every complete page contributes one job per release."""
        pages = {1: ([{'order_sn': 'A', 'escrow_release_time': 1790916131}], True),
                 2: ([{'order_sn': 'B', 'escrow_release_time': 1790916132}], False)}
        with patch(LIST, autospec=True, side_effect=lambda client, f, t, page_no=1, **kw: pages[page_no]
                   if t - f <= 14 * 86400 else ([], False)):
            self.assertTrue(self.shopee_store._shopee_escrow_discovery())
        self.assertEqual(sorted(self._jobs().mapped('identity_key')),
                         [f'shopee_escrow:{self.shopee_store.id}:A', f'shopee_escrow:{self.shopee_store.id}:B'])
        self.assertEqual(set(self._jobs().mapped('channel')), {'root.shopee'})
        self.assertGreater(self.shopee_store._shopee_escrow_sync_state().last_release_time, datetime(2026, 9, 20))

    def test_discovery_never_writes_the_integration_row(self):
        """The order import writes the integration row on every page; a discovery writing it too failed
        on a serialization error at commit and lost the whole pass while an import ran."""
        Integration = type(self.shopee_store)
        with patch(LIST, autospec=True, return_value=([], False)), \
             patch.object(Integration, 'write', autospec=True, wraps=Integration.write) as write:
            self.assertTrue(self.shopee_store._shopee_escrow_discovery())
        write.assert_not_called()
        state = self.env['omni.shopee.escrow.sync.state'].search([('store_id', '=', self.shopee_store.id)])
        self.assertEqual(len(state), 1)
        self.assertGreater(state.last_release_time, datetime(2026, 9, 20))
        self.assertEqual(self.shopee_store._shopee_escrow_sync_state().last_release_time, state.last_release_time)

    def test_window_starts_at_shop_midnight(self):
        """The start date is a shop date, like the wallet's: an escrow released at 00:18 (UTC+7) on it was
        never listed while the window started at 00:00 UTC, though the wallet expects it."""
        self.shopee_store.write({'shopee_escrow_start_date': '2026-10-01', 'shop_tz': 'Asia/Ho_Chi_Minh'})
        self.env['omni.shopee.escrow.sync.state'].search([('store_id', '=', self.shopee_store.id)]).unlink()
        released = int(datetime(2026, 9, 30, 17, 18, tzinfo=timezone.utc).timestamp())
        seen = []

        def fake(_client, f, t, _page_no=1, **_kw):
            seen.append(f)
            return ([{'order_sn': 'EARLY', 'escrow_release_time': released}] if f <= released < t else []), False

        with patch(LIST, autospec=True, side_effect=fake):
            self.assertTrue(self.shopee_store._shopee_escrow_discovery())
        self.assertEqual(seen[0], int(datetime(2026, 9, 30, 17, tzinfo=timezone.utc).timestamp()))
        self.assertEqual(self._jobs().mapped('identity_key'), [f'shopee_escrow:{self.shopee_store.id}:EARLY'])

    def test_windows_are_at_most_14_days(self):
        """Each API window respects Shopee's maximum span."""
        # start_date is the lower bound of the window (common.py sets 2026-09-01): move both back
        self.shopee_store.shopee_escrow_start_date = '2026-08-01'
        self.shopee_store._shopee_escrow_sync_state().last_release_time = datetime(2026, 8, 1)
        spans = []
        with patch(LIST, autospec=True,
                   side_effect=lambda client, f, t, page_no=1, **kw: spans.append(t - f) or ([], False)):
            self.shopee_store._shopee_escrow_discovery()
        self.assertTrue(spans)
        self.assertTrue(all(span <= 14 * 86400 for span in spans))

    def test_page_limit_bisects_window(self):
        """A full page cap narrows the window instead of losing releases."""
        calls = []

        def fake(_client, f, t, page_no=1, **_kw):
            calls.append((f, t, page_no))
            if t - f > 3 * 86400:  # "too many" escrows in a wide window: always more=True
                return [{'order_sn': f'W{f}-{page_no}', 'escrow_release_time': f}], True
            return [{'order_sn': f'N{f}', 'escrow_release_time': f}], False

        with patch('odoo.addons.omni_shopee.const.ESCROW_LIST_MAX_PAGES', 2), \
             patch(LIST, autospec=True, side_effect=fake):
            self.assertTrue(self.shopee_store._shopee_escrow_discovery())
        self.assertTrue(any(t - f <= 3 * 86400 for f, t, _p in calls))
        self.assertTrue(self._jobs())
        self.assertGreater(self.shopee_store._shopee_escrow_sync_state().last_release_time, datetime(2026, 9, 20))

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_page_limit_in_minimal_window_keeps_cursor(self):
        """An incomplete minimal window cannot advance the cursor."""
        before = self.shopee_store._shopee_escrow_sync_state().last_release_time
        with patch('odoo.addons.omni_shopee.const.ESCROW_LIST_MAX_PAGES', 1), \
             patch(LIST, autospec=True, return_value=([{'order_sn': 'A', 'escrow_release_time': 1}], True)):
            self.assertFalse(self.shopee_store._shopee_escrow_discovery())
        self.assertEqual(self.shopee_store._shopee_escrow_sync_state().last_release_time, before)

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_dense_escrow_alert_is_stable_and_closes_after_recovery(self):
        """A dense slice holds its cursor and one owner reminder until a successful scan."""
        self.shopee_store.alert_user_ids = self.accountant
        before = self.shopee_store._shopee_escrow_sync_state().last_release_time
        with patch('odoo.addons.omni_shopee.const.ESCROW_LIST_MAX_PAGES', 1), \
             patch(LIST, autospec=True, return_value=([{'order_sn': 'A', 'escrow_release_time': 1}], True)):
            self.assertFalse(self.shopee_store._shopee_escrow_discovery())
            activity = self.shopee_store.activity_ids.filtered(
                lambda act: act.omni_alert_key == 'shopee_escrow_discovery_stalled')
            self.assertEqual(len(activity), 1)
            self.assertEqual(activity.user_id, self.accountant)
            activity.summary = 'Operator edited this title'
            self.assertFalse(self.shopee_store._shopee_escrow_discovery())
            self.assertEqual(self.shopee_store.activity_ids.filtered(
                lambda act: act.omni_alert_key == 'shopee_escrow_discovery_stalled'), activity)
        self.assertEqual(self.shopee_store._shopee_escrow_sync_state().last_release_time, before)
        with patch(LIST, autospec=True, return_value=([], False)):
            self.assertTrue(self.shopee_store._shopee_escrow_discovery())
        self.assertFalse(self.shopee_store.activity_ids.filtered(
            lambda act: act.omni_alert_key == 'shopee_escrow_discovery_stalled'))

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_cursor_only_covers_completed_slices(self):
        """An error in a later slice preserves exactly the completed prefix."""
        # window_from = max(start_date, cursor - overlap) = 2026-08-01 00:00 in the shop timezone, so the
        # first slice is exactly [08-01, 08-15]; common.py's start_date (09-01) would hide the first slice.
        self.shopee_store.write({'shopee_escrow_start_date': '2026-08-01', 'shop_tz': 'UTC'})
        self.shopee_store._shopee_escrow_sync_state().last_release_time = datetime(2026, 8, 1)
        seen = []

        def fake(_client, f, _t, _page_no=1, **_kw):
            seen.append(f)
            if len(seen) > 1:
                raise Exception('boom on the second slice')  # pylint: disable=broad-exception-raised
            return [], False

        with patch(LIST, autospec=True, side_effect=fake):
            self.assertFalse(self.shopee_store._shopee_escrow_discovery())
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], int(datetime(2026, 8, 1, tzinfo=timezone.utc).timestamp()))
        # first 14-day slice listed completely, second failed: cursor = end of the first slice
        self.assertEqual(self.shopee_store._shopee_escrow_sync_state().last_release_time, datetime(2026, 8, 15))

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_cursor_stops_before_a_slice_with_a_skipped_release(self):
        """A skipped row holds the cursor at the previous slice, alerts, and queues its valid neighbour."""
        self.shopee_store.write({'shopee_escrow_start_date': '2026-08-01', 'shop_tz': 'UTC'})
        good = {'order_sn': 'GOOD', 'escrow_release_time': 1790916131}
        cases = (
            ({'order_sn': 'NO-TIME'}, 'NO-TIME'),
            ({'order_sn': 'BAD-TIME', 'escrow_release_time': 'bad'}, 'BAD-TIME'),
            ({'escrow_release_time': 1790916131}, 'missing order_sn'),
        )
        for bad, expected_marker in cases:
            with self.subTest(bad=bad):
                self._jobs().unlink()
                self.shopee_store.activity_ids.filtered(
                    lambda act: act.omni_alert_key == 'shopee_escrow_discovery_stalled').unlink()
                self.shopee_store._shopee_escrow_sync_state().last_release_time = datetime(2026, 8, 1)
                with patch(LIST, autospec=True, side_effect=[([], False), ([bad, good], False)]):
                    self.assertFalse(self.shopee_store._shopee_escrow_discovery())
                self.assertEqual(self._jobs().mapped('identity_key'), [f'shopee_escrow:{self.shopee_store.id}:GOOD'])
                self.assertEqual(
                    self.shopee_store._shopee_escrow_sync_state().last_release_time, datetime(2026, 8, 15))
                alerts = self.shopee_store.activity_ids.filtered(
                    lambda act: act.omni_alert_key == 'shopee_escrow_discovery_stalled')
                self.assertEqual(len(alerts), 1)
                self.assertIn(expected_marker, alerts.note)

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_cursor_not_moved_on_error(self):
        """A failed first slice leaves the last successful cursor untouched."""
        before = self.shopee_store._shopee_escrow_sync_state().last_release_time
        with patch(LIST, side_effect=Exception('boom')):
            self.assertFalse(self.shopee_store._shopee_escrow_discovery())
        self.assertEqual(self.shopee_store._shopee_escrow_sync_state().last_release_time, before)

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_backlog_runs_when_discovery_fails(self):
        """Ready escrows still post when discovery encounters a permanent failure."""
        order = self.make_order('SYN-ORDER-16', self.invoice_amount('SYN-ORDER-16'))
        escrow = self.sync('SYN-ORDER-16')  # waits for invoice → ready
        self.assertEqual(escrow.state, 'ready')
        self.invoice(order)
        order.user_id = self.cron_operator
        with patch(LIST, side_effect=Exception('boom')), \
             patch.object(type(self.env['omni.store']), 'search',
                          return_value=self.shopee_store.with_user(self.cron_operator).with_context(
                              queue_job__no_delay=True)):
            self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_escrow()
        self.assertEqual(escrow.state, 'posted')

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_incomplete_config_skipped(self):
        """Incomplete accounting configuration must prevent API calls."""
        self.shopee_store.shopee_fee_clearing_account_id = False
        with patch(LIST) as api, \
             patch.object(type(self.env['omni.store']), 'search',
                          return_value=self.shopee_store.with_user(self.cron_operator)):
            self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_escrow()
            api.assert_not_called()

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_escrow_cron_runs_post_release_recheck(self):
        """The cron invokes the final post-release recovery stage."""
        Integration = type(self.shopee_store)
        stages = ('_shopee_escrow_discovery', '_shopee_escrow_reopen_no_order', '_shopee_escrow_backlog',
                  '_shopee_return_credit_note_backlog', '_shopee_post_release_recheck')
        mocks = [self.startPatcher(patch.object(Integration, name, autospec=True)) for name in stages]
        self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_escrow()
        self.assertTrue(mocks[-1].called)

    def test_shop_midnight_ignores_cron_user_timezone(self):
        """The shop's first second is included even when the cron user is in another timezone."""
        store = self.shopee_store.with_context(tz='America/New_York')
        store.write({'shopee_escrow_start_date': '2026-10-01', 'shop_tz': 'Asia/Ho_Chi_Minh'})
        store._shopee_escrow_sync_state().last_release_time = False
        first_second = int(datetime(2026, 9, 30, 17, tzinfo=timezone.utc).timestamp())
        with patch(LIST, autospec=True, return_value=([], False)) as listing:
            self.assertTrue(store._shopee_escrow_discovery())
        self.assertEqual(listing.call_args_list[0].args[1], first_second)

    def test_discovery_and_return_trigger_share_unprivileged_identity(self):
        """Either enqueue order deduplicates to one real job with the operator's ordinary rights."""
        order_sn = 'SYN-ORDER-16'
        origin = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(origin)
        self.assertEqual(self.sync(order_sn).state, 'posted')
        returned = self.make_return(origin, 'CRON-JOB-IDENTITY', status='ACCEPTED')
        operator = new_test_user(
            self.env, login='sp_cron_operator',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        (origin | returned).user_id = operator
        store = self.shopee_store.with_user(operator)
        enqueue = (
            lambda: store._shopee_enqueue_escrows([{'order_sn': order_sn, 'escrow_release_time': 1790916131}]),
            lambda: store._shopee_after_return_sync(returned.with_user(operator)),
        )
        for actions in (enqueue, enqueue[::-1]):
            self._jobs().unlink()
            for action in actions:
                action()
                queued = self._jobs()
                self.assertEqual(len(queued), 1)
                self.assertEqual(queued.identity_key, f'shopee_escrow:{store.id}:{order_sn}')
                job = Job.load(self.env, queued.uuid)
                self.assertEqual((job.recordset.env.uid, job.recordset.env.su), (operator.id, False))
                self.assertEqual(job.recordset.env.company, self.company)
                self.assertEqual(job.channel, 'root.shopee')
        self._jobs().unlink()
        elevated = store.with_env(store.env(su=True))
        self.assertTrue(elevated.env.su)
        elevated._shopee_enqueue_escrows([{'order_sn': order_sn, 'escrow_release_time': 1790916131}])
        job = Job.load(self.env, self._jobs().uuid)
        self.assertEqual((job.recordset.env.uid, job.recordset.env.su), (operator.id, False))

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_cron_stage_errors_are_isolated_and_transients_retry(self):
        """Each failed stage rolls back alone; transient stages retry on the next cron pass."""
        stages = ('_shopee_escrow_discovery', '_shopee_escrow_reopen_no_order', '_shopee_escrow_backlog',
                  '_shopee_return_credit_note_backlog', '_shopee_post_release_recheck')
        store_type = type(self.shopee_store)
        for failed in stages:
            called = []

            def run(store, stage, failed, called):
                called.append(stage)
                if stage == failed:
                    store._shopee_escrow_sync_state().last_release_time = datetime(2026, 1, 1)
                    raise UserError(self.env._('business failure'))

            with self.subTest(stage=failed), ExitStack() as stack:
                for stage in stages:
                    stack.enter_context(patch.object(
                        store_type, stage, autospec=True,
                        side_effect=partial(run, stage=stage, failed=failed, called=called)))
                self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_escrow()
                self.assertEqual(called, list(stages))
                self.assertEqual(self.shopee_store._shopee_escrow_sync_state().last_release_time,
                                 datetime(2026, 9, 20))
        with patch.object(store_type, stages[0], side_effect=RetryableJobError('retry')):
            logger = 'odoo.addons.omni_shopee_payment.models.omni_store_payment'
            with self.assertLogs(logger, level='WARNING') as logged:
                self.perform_job(self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_escrow)
            self.assertIn('RetryableJobError', logged.output[0])


@tagged('post_install', '-at_install')
class TestEscrowCronFairness(ShopeePaymentCase):
    """GitHub #221: active shops rotate fairly when the cron time budget stops a run early."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cron_operator = new_test_user(
            cls.env, login='sp_cron_fairness_221',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=cls.company.id, company_ids=[(6, 0, cls.company.ids)])
        cls.shopee_store.write({'state': 'active', 'shopee_escrow_sync_enabled': True})

    def test_audit_pending_first_release_outside_next_overlap(self):
        """A recent detail-only fetch must not consume first discovery of a historical release."""
        sn = 'SYN-ORDER-16'
        self.make_order(sn, self.invoice_amount(sn))
        store = self.shopee_store
        now = fields.Datetime.now()
        released = now - timedelta(days=3)
        store.shopee_escrow_start_date = (now - timedelta(days=6)).date()
        state = store._shopee_escrow_sync_state()
        state.last_release_time = now - timedelta(days=4)
        # The same call as action_shopee_fetch_escrow, without a release timestamp.
        with self.mock_shopee(sn):
            escrow = store._shopee_sync_escrow(sn)
        self.assertEqual(escrow.state, 'pending')
        self.assertFalse(escrow.release_time)
        self.assertTrue(escrow.last_escrow_sync_at)
        release_ts = int(released.replace(tzinfo=timezone.utc).timestamp())
        seen = []

        def fake_list(_client, start, end, **_kwargs):
            if start <= release_ts < end:
                seen.append(sn)
                return [{'order_sn': sn, 'escrow_release_time': release_ts}], False
            return [], False

        with patch(LIST, autospec=True, side_effect=fake_list):
            self.assertTrue(store.with_user(self.cron_operator)._shopee_escrow_discovery())
        self.assertEqual(seen, [sn])
        self.assertGreater(state.last_release_time - timedelta(days=1), released)
        jobs = self.env['queue.job'].search([('identity_key', '=', f'shopee_escrow:{store.id}:{sn}')])
        self.assertEqual(len(jobs), 1, 'Cursor passed a pending release without queuing its release timestamp')
        self.assertEqual(Job.load(self.env, jobs.uuid).kwargs['release_time'], released)

    def test_cron_rotates_to_starved_shop_after_time_budget_stop(self):
        """GitHub #221: a second shop must not starve when the cron stops after the first shop."""
        second = self.shopee_store.copy({
            'name': 'Second Escrow Shop', 'state': 'active', 'shopee_shop_id': 'cron-second-221',
            'shopee_escrow_sync_enabled': True,
        })
        store_type = type(self.shopee_store)
        seen = []

        def record(store):
            seen.append(store.id)

        with patch.object(store_type, '_shopee_escrow_discovery', autospec=True, side_effect=record), \
                patch.object(store_type, '_shopee_escrow_reopen_no_order', autospec=True), \
                patch.object(store_type, '_shopee_escrow_backlog', autospec=True), \
                patch.object(store_type, '_shopee_return_credit_note_backlog', autospec=True), \
                patch.object(store_type, '_shopee_post_release_recheck', autospec=True), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False):
            self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_escrow()
            self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_escrow()
        self.assertEqual(seen, [self.shopee_store.id, second.id])

    def test_escrow_discovery_commits_per_slice_and_stops_when_time_budget_ends(self):
        """GitHub #227: multi-slice escrow discovery commits each saved slice and stops when time is up."""
        self.shopee_store.shopee_escrow_start_date = fields.Date.today() - timedelta(days=35)
        self.shopee_store._shopee_escrow_sync_state().sudo().write({'last_release_time': False})
        listed = []

        def fake_list(_store, time_from, time_to):
            listed.append((time_from, time_to))
            return [{'order_sn': f'SLICE-{len(listed)}', 'escrow_release_time': time_from + 60}]

        store_type = type(self.shopee_store)
        with patch.object(store_type, '_shopee_escrow_list_window', autospec=True, side_effect=fake_list), \
                patch.object(store_type, '_omni_cron_commit_progress', return_value=False) as progress:
            done = self.shopee_store._shopee_escrow_discovery()
        self.assertFalse(done)
        self.assertEqual(len(listed), 1)
        progress.assert_called_once_with(0, remaining=0)
        self.assertEqual(
            self.shopee_store._shopee_escrow_sync_state().last_release_time,
            datetime.fromtimestamp(listed[0][1], tz=timezone.utc).replace(tzinfo=None),
        )
        self.assertTrue(self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_escrow:{self.shopee_store.id}:SLICE-1'),
        ]))

    @mute_logger('odoo.sql_db')
    def test_cron_keeps_escrow_work_when_stamp_cannot_serialize(self):
        """A failed fairness stamp still allows discovery to advance its watermark."""
        store = self.shopee_store
        state = store._shopee_escrow_sync_state()
        watermark = datetime(2026, 10, 1)
        real_execute = self.env.cr.execute

        def execute(query, *args, **kwargs):
            if 'FOR UPDATE NOWAIT' in str(query) and 'omni_shopee_escrow_sync_state' in str(query):
                return real_execute("DO $$ BEGIN RAISE EXCEPTION 'stamp conflict' USING ERRCODE = '40001'; END $$")
            return real_execute(query, *args, **kwargs)

        def discover(shop):
            shop._shopee_escrow_sync_state().last_release_time = watermark

        with patch.object(self.env.cr, 'execute', side_effect=execute), \
                patch.object(type(store), '_shopee_escrow_discovery', autospec=True, side_effect=discover):
            self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_escrow()
        self.assertEqual(state.last_release_time, watermark)
        self.assertFalse(state.last_cron_at)

    @mute_logger('odoo.sql_db')
    def test_cron_continues_after_concurrent_escrow_state_creation(self):
        """Losing a first-time state creation race must leave the next shop runnable."""
        first = self.shopee_store
        second = first.copy({
            'name': 'Second Escrow Shop', 'state': 'active', 'shopee_shop_id': 'cron-second-278',
            'shopee_escrow_sync_enabled': True,
        })
        second_state = second._shopee_escrow_sync_state()
        second_state.last_cron_at = datetime(2026, 10, 1)
        watermark = datetime(2026, 10, 2)
        state_model = type(second_state)
        create = state_model.create

        def create_state(model, vals):
            if vals['store_id'] == first.id:
                # A duplicate on INSERT follows the real state helper's transient error path.
                model.env.cr.execute("DO $$ BEGIN RAISE EXCEPTION 'state exists' USING ERRCODE = '23505'; END $$")
            return create(model, vals)

        def discover(shop):
            shop._shopee_escrow_sync_state().last_release_time = watermark

        with patch.object(state_model, 'create', autospec=True, side_effect=create_state), \
                patch.object(type(first), '_shopee_escrow_discovery', autospec=True, side_effect=discover):
            self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_escrow()
        self.assertEqual(second_state.last_release_time, watermark)

    def test_return_credit_note_backlog_skips_blocked_returns(self):
        """GitHub #229: Stage C does not enqueue a credit-note job for returns blocked by the wait blocker."""
        origin_blocked = self.make_order('SYN-ORDER-229-BLK', 100000)
        ret_blocked = self.make_return(origin_blocked, 'RET-229-BLOCKED', status='REFUND_PAID')
        origin_ready = self.make_order('SYN-ORDER-229-RDY', 100000)
        self.invoice(origin_ready)
        ret_ready = self.make_return(origin_ready, 'RET-229-READY', status='REFUND_PAID')
        self.assertTrue(ret_blocked._shopee_refund_settled())
        self.assertTrue(ret_blocked._shopee_credit_note_wait_blocker())
        self.assertTrue(ret_ready._shopee_refund_settled())
        self.assertFalse(ret_ready._shopee_credit_note_wait_blocker())
        store = self.shopee_store.with_user(self.cron_operator)
        store._shopee_return_credit_note_backlog()
        self.assertFalse(self.env['queue.job'].search([('identity_key', '=', f'shopee_credit_note:{ret_blocked.id}')]))
        self.assertEqual(
            self.env['queue.job'].search_count([('identity_key', '=', f'shopee_credit_note:{ret_ready.id}')]), 1)

    def _queued_sync(self, order_sn):
        return self.env['queue.job'].search_count([
            ('identity_key', '=', f'shopee_escrow:{self.shopee_store.id}:{order_sn}')])

    def _enqueue_release(self, order_sn):
        """One discovery pass as the cron operator; True when it queued a fresh sync job for the release."""
        self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_escrow:{self.shopee_store.id}:{order_sn}')]).unlink()
        self.shopee_store.with_user(self.cron_operator)._shopee_enqueue_escrows(
            [{'order_sn': order_sn, 'escrow_release_time': 1790916131}])
        return bool(self._queued_sync(order_sn))

    def test_never_synced_escrow_is_not_skipped_by_recent_write(self):
        """GitHub #229: without a sync stamp the escrow is never skipped, however recent its write_date is."""
        order_sn = 'SYN-ORDER-229-NEW'
        escrow = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': order_sn, 'state': 'to_review'})
        self.assertFalse(escrow.last_escrow_sync_at)
        self.assertTrue(self._enqueue_release(order_sn))

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_no_order_recheck_writes_keep_sync_stamp(self):
        """GitHub #229: both no_order recheck writes leave the sync stamp alone, so the escrow is still retried."""
        order_sn = 'SYN-ORDER-229-REOPEN'
        escrow = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': order_sn, 'state': 'skipped', 'skip_reason': 'no_order',
            'currency_id': self.company.currency_id.id})
        stamp = fields.Datetime.now() - timedelta(hours=7)
        escrow.last_escrow_sync_at = stamp
        store = self.shopee_store.with_user(self.cron_operator)
        store._shopee_escrow_reopen_one(escrow, False, fields.Datetime.now())
        self.assertEqual(escrow.no_order_checked_at.date(), fields.Date.today())
        self.assertEqual(escrow.last_escrow_sync_at, stamp)
        self.assertTrue(self._enqueue_release(order_sn))

        order = self.make_order(order_sn, 100)
        with patch.object(type(escrow), '_shopee_reopen_blocker', autospec=True, return_value='Blocked'), \
                patch.object(type(escrow), '_shopee_alert_reopen_blocker', autospec=True):
            store._shopee_escrow_reopen_one(escrow, order, fields.Datetime.now())
        self.assertEqual(escrow.review_reason, 'Blocked')
        self.assertEqual(escrow.last_escrow_sync_at, stamp)
        self.assertTrue(self._enqueue_release(order_sn))

    def test_real_sync_stamp_gates_retry_until_cooldown_elapses(self):
        """GitHub #229: a real Shopee detail sync sets the stamp; retry resumes once the cooldown has passed."""
        order_sn = 'SYN-ORDER-16'
        self.make_order(order_sn, self.invoice_amount(order_sn))
        escrow = self.sync(order_sn)
        self.assertTrue(escrow.last_escrow_sync_at)
        self.assertNotEqual(escrow.state, 'posted')
        now = fields.Datetime.now()
        for hours, queued in ((0, False), (5, False), (7, True), (23, True)):
            with self.subTest(hours=hours):
                escrow.last_escrow_sync_at = now - timedelta(hours=hours)
                self.assertEqual(self._enqueue_release(order_sn), queued)


@tagged('post_install', '-at_install')
class TestEscrowCronConcurrency(TransactionCase):
    """A committed late credit note is recovered by the next cron after real NOWAIT contention."""

    cursor_env = EscrowFixture.cursor_env
    committed_escrow = EscrowFixture.committed_escrow

    @mute_logger('odoo.sql_db', 'odoo.addons.omni_shopee_payment.models.account_move',
                 'odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_cron_converges_after_credit_note_posts_under_escrow_lock(self):
        """Trigger (e) preserves the credit note; Stage D later flags its settled escrow once."""
        with self.committed_escrow() as escrow_id:
            refund_id = None
            try:
                with self.cursor_env() as env:
                    escrow = env['omni.shopee.escrow'].browse(escrow_id)
                    escrow._try_post()
                    self.assertEqual(escrow.state, 'posted')
                    escrow.store_id.write({'state': 'active', 'shopee_escrow_sync_enabled': True})
                    env.cr.commit()
                with self.cursor_env() as env_a, self.cursor_env() as env_b:
                    env_a['omni.shopee.escrow'].browse(escrow_id)._lock_row()
                    escrow = env_b['omni.shopee.escrow'].browse(escrow_id)
                    invoice = escrow.order_id.invoice_ids
                    reversal = env_b['account.move.reversal'].with_context(
                        active_model='account.move', active_ids=invoice.ids).create({
                            'journal_id': invoice.journal_id.id, 'reason': 'Task 9 late refund under lock'})
                    refund = env_b['account.move'].browse(reversal.refund_moves()['res_id'])
                    refund.action_post()
                    self.assertEqual((refund.state, refund.amount_residual), ('posted', 100))
                    self.assertFalse(escrow.post_release_return)
                    refund_id = refund.id
                    env_b.cr.commit()
                with self.cursor_env() as env:
                    operator = new_test_user(
                        env, login='sp_cron_concurrency',
                        groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user')
                    env['omni.shopee.escrow'].browse(escrow_id).order_id.user_id = operator
                    with patch(LIST, autospec=True, return_value=([], False)):
                        env['omni.store'].with_user(operator)._cron_shopee_escrow()
                        env['omni.store'].with_user(operator)._cron_shopee_escrow()
                    escrow = env['omni.shopee.escrow'].browse(escrow_id)
                    self.assertTrue(escrow.post_release_return)
                    self.assertEqual(len(escrow.activity_ids.filtered(
                        lambda activity: 'Return after escrow' in (activity.summary or ''))), 1)
            finally:
                if refund_id:
                    with self.cursor_env() as env:
                        refund = env['account.move'].browse(refund_id)
                        refund.button_draft()
                        refund.unlink()
                        env.cr.commit()


class TestEscrowDiscoveryAlerts(ShopeePaymentCase):
    """Alerting coverage when escrow discovery stalls on unverified or malformed slices."""

    def setUp(self):
        super().setUp()
        self.env['queue.job'].search([('method_name', '=', '_shopee_sync_escrow')]).unlink()
        self.shopee_store._shopee_escrow_sync_state().last_release_time = datetime(2026, 9, 20)

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_unknown_create_time_alerts_and_closes_after_recovery(self):
        """An unmapped release with unknown creation time holds the cursor, alerts once, and closes on recovery."""
        self.shopee_store.write({
            'shop_tz': 'UTC',
            'orders_cut_off_datetime': datetime(2026, 9, 1, 0, 0, 0),
            'shopee_escrow_start_date': '2026-09-01',
        })
        state = self.shopee_store._shopee_escrow_sync_state()
        state.last_release_time = datetime(2026, 9, 1)
        stalled_item = {'order_sn': 'UNKNOWN-ESCROW-01', 'escrow_release_time': 1790916131}
        fetch_details = 'odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient._fetch_order_details'
        with patch(LIST, autospec=True, return_value=([stalled_item], False)), \
             patch(fetch_details, return_value=[]):
            self.assertFalse(self.shopee_store._shopee_escrow_discovery())
            self.assertFalse(self.shopee_store._shopee_escrow_discovery())
        self.assertEqual(state.last_release_time, datetime(2026, 9, 1))
        alerts = self.shopee_store.activity_ids.filtered(
            lambda act: act.omni_alert_key == 'shopee_escrow_discovery_stalled')
        self.assertEqual(len(alerts), 1)
        self.assertIn('UNKNOWN-ESCROW-01', alerts.note)
        with patch(LIST, autospec=True, return_value=([], False)):
            self.assertTrue(self.shopee_store._shopee_escrow_discovery())
        self.assertFalse(self.shopee_store.activity_ids.filtered(
            lambda act: act.omni_alert_key == 'shopee_escrow_discovery_stalled'))

    @mute_logger('odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_escrow_list_format_error_alerts_without_moving_cursor(self):
        """A permanent listing format error holds the cursor and raises the stalled-discovery alert."""
        before = self.shopee_store._shopee_escrow_sync_state().last_release_time
        with patch(LIST, autospec=True, side_effect=ShopeeResponseFormatError('get_escrow_list', 'order_sn')):
            self.assertFalse(self.shopee_store._shopee_escrow_discovery())
        self.assertEqual(self.shopee_store._shopee_escrow_sync_state().last_release_time, before)
        alerts = self.shopee_store.activity_ids.filtered(
            lambda act: act.omni_alert_key == 'shopee_escrow_discovery_stalled')
        self.assertEqual(len(alerts), 1)


class TestRraocEscrowWaitAlertScan(ShopeePaymentCase):
    """Which overdue RRAOC returns are alerted, and who receives the to-do."""

    _rraoc_return = credit_note.TestRraocWithoutSettlingEscrow._rraoc_return
    _backdate_return = credit_note.TestRraocWithoutSettlingEscrow._backdate_return
    _wait_alerts = credit_note.TestRraocWithoutSettlingEscrow._wait_alerts

    def setUp(self):
        super().setUp()
        self.shopee_store.alert_user_ids = self.accountant

    def _overdue_return(self, key, days):
        origin, returned = self._rraoc_return(f'RRAOC-{key}', f'RET-{key}')
        self.invoice(origin)
        self._backdate_return(returned, days)
        return returned

    def test_overdue_alert_beyond_credit_note_backlog_window(self):
        """Returns older than the 90-day credit note window are still alerted."""
        for wait_days, age in ((7, 91), (100, 101)):
            with self.subTest(wait_days=wait_days):
                self.shopee_store.shopee_escrow_wait_days = wait_days
                returned = self._overdue_return(f'AGE-{age}', age)
                self.shopee_store._shopee_return_credit_note_backlog()
                self.assertEqual(len(self._wait_alerts(returned)), 1)
                self.assertFalse(returned.invoice_ids)

    def test_overdue_alert_batches_skip_alerted_and_ineligible_returns(self):
        """Alerted and ineligible returns do not use up the batch."""
        waiting = self._rraoc_return('RRAOC-BLOCKED', 'RET-BLOCKED')[1]  # origin not invoiced: not eligible
        self._backdate_return(waiting, 30)
        returns = [self._overdue_return(f'BATCH-{age}', age) for age in (20, 19, 18)]
        cron = 'odoo.addons.omni_shopee_payment.models.omni_store_payment_cron'
        with patch(f'{cron}.RRAOC_ESCROW_WAIT_ALERT_BATCH', 1, create=True):
            for run in (1, 2, 3):
                self.shopee_store._shopee_return_credit_note_backlog()
                self.assertEqual([len(self._wait_alerts(returned)) for returned in returns],
                                 [int(run == number) for number in (1, 2, 3)])
                self._wait_alerts(returns[run - 1]).action_feedback()  # Done must not hold the next batch
        self.assertFalse(self._wait_alerts(waiting))

    def test_overdue_alert_marked_done_is_not_created_again(self):
        """A to-do marked Done stays closed on later runs."""
        returned = self._overdue_return('DONE', 8)
        self.shopee_store._shopee_return_credit_note_backlog()
        self._wait_alerts(returned).action_feedback()
        for _run in range(2):
            self.shopee_store._shopee_return_credit_note_backlog()
        self.assertFalse(self._wait_alerts(returned))

    def test_overdue_alert_goes_to_the_next_user_able_to_create_the_credit_note(self):
        """Users unable to create the credit note are skipped."""
        other = self.env['res.company'].create({'name': 'Other Company'})
        outsider = new_test_user(self.env, login='wait_outsider', groups='account.group_account_user',
                                 company_id=other.id, company_ids=[(6, 0, other.ids)])
        clerk = new_test_user(self.env, login='wait_clerk', groups='sales_team.group_sale_manager')
        self.shopee_store.alert_user_ids = outsider | clerk | self.accountant
        self.assertEqual(self.shopee_store.alert_user_ids[:2], outsider | clerk)
        returned = self._overdue_return('WHO', 8)
        self.shopee_store._shopee_return_credit_note_backlog()
        self.assertEqual(self._wait_alerts(returned).user_id, self.accountant)

    def test_overdue_alert_without_valid_recipient_is_logged_and_retried(self):
        """With no valid recipient a warning is logged and a later run alerts."""
        accountants = self.env.ref('account.group_account_user').all_user_ids
        accountants.filtered(lambda user: user != self.env.user).active = False
        self.env.user.group_ids -= self.env.ref('account.group_account_manager')
        self.env.user.group_ids -= self.env.ref('account.group_account_user')
        self.assertFalse(self.env.user.has_group('account.group_account_user'))
        self.shopee_store.alert_user_ids = False
        returned = self._overdue_return('NOBODY', 8)
        with self.assertLogs('odoo.addons.omni_shopee_payment.models.omni_store_payment', 'WARNING') as logs:
            self.shopee_store._shopee_return_credit_note_backlog()
        self.assertIn('no valid recipient', logs.output[0])
        self.assertFalse(self._wait_alerts(returned))

        manager = new_test_user(self.env, login='wait_manager', groups='account.group_account_manager,'
                                'account.group_account_user', company_id=returned.company_id.id)
        self.shopee_store._shopee_return_credit_note_backlog()
        self.assertEqual(self._wait_alerts(returned).user_id, manager)
