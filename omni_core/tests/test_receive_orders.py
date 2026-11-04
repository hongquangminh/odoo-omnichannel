# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods,too-many-lines
# pylint: disable=missing-function-docstring,too-many-arguments,duplicate-code
# pylint: disable=too-many-positional-arguments,unused-argument
"""Behavioral test suite verifying order ingestion pagination, checkpoints, and scheduling."""
from datetime import datetime
import logging
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests.common import tagged

from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module

from ..exceptions import OmniError
from .common import FakeOmniAdapter, OmniCase

MODULE_LOGGER = "odoo.addons.omni_core.models.omni_store_receive"


class JobEnqueueCapture:
    """Captures background queue jobs enqueued during test execution."""

    def __init__(self, test_case, jobs):
        self._tc = test_case
        self.jobs = jobs

    def assert_called_once_with(self, **kwargs):
        self._tc.assertEqual(
            len(self.jobs), 1, f"Expected exactly one enqueued job, got {len(self.jobs)}"
        )
        job = self.jobs[0]
        params = dict(job.kwargs or {})
        arg_keys = ["page_token", "page_no", "max_updated_at", "update_dt"]
        if job.args:
            for idx, arg_val in enumerate(job.args):
                if idx < len(arg_keys) and arg_keys[idx] not in params:
                    params[arg_keys[idx]] = arg_val
        for param_key, expected_val in kwargs.items():
            self._tc.assertIn(param_key, params)
            self._tc.assertEqual(
                params[param_key],
                expected_val,
                f"Job parameter '{param_key}' expected {expected_val!r}, found {params.get(param_key)!r}",
            )

    def assert_not_called(self):
        self._tc.assertEqual(
            len(self.jobs), 0, f"Expected no enqueued jobs, but found {len(self.jobs)}"
        )


@tagged("post_install", "-at_install")
class TestReceiveOrdersPagination(OmniCase):
    """Verifies that store import checkpointing strictly adheres to multi-page ingestion rules."""

    TARGET_RUN_END = datetime(2026, 6, 22, 6, 0, 0)

    def setUp(self):
        super().setUp()
        self.store.write({
            "import_enabled": True,
            "last_receive_orders_datetime": False,
            "last_order_sync_datetime": False,
        })

    def _make_order(self, order_code, mod_time):
        return {
            "id": order_code,
            "order_sn": order_code,
            "data": {"order_sn": order_code},
            "updated_at": mod_time,
            "created_at": mod_time,
        }

    def _execute_page_job(
        self,
        store,
        adapter_output,
        page_token=None,
        max_updated_at=None,
        page_no=1,
        target_cutoff=None,
        update_dt=True,
    ):
        FakeOmniAdapter.receive_orders_side_effect = lambda *a, **kw: adapter_output
        FakeOmniAdapter.shared_run_end = target_cutoff
        prior_jobs = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
        ])
        store.with_context(omni_skip_create_order=True)._omni_receive_orders_page(
            page_token=page_token,
            page_no=page_no,
            max_updated_at=max_updated_at,
            update_dt=update_dt,
        )
        subsequent_jobs = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
        ])
        return JobEnqueueCapture(self, subsequent_jobs - prior_jobs)

    def _execute_sync_import(self, store, pages_stream, target_cutoff=None):
        stream = iter(pages_stream)
        FakeOmniAdapter.receive_orders_side_effect = lambda *a, **kw: next(stream)
        FakeOmniAdapter.shared_run_end = target_cutoff
        prior_jobs = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
        ])
        store.with_context(omni_skip_create_order=True)._omni_import_recent_orders()
        subsequent_jobs = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
        ])
        return JobEnqueueCapture(self, subsequent_jobs - prior_jobs)

    def test_empty_complete_run_moves_resume_date_to_the_run_end(self):
        shop = self.store
        shop.last_receive_orders_datetime = datetime(2026, 5, 1, 0, 0, 0)
        self._execute_page_job(shop, ([], None), page_token="tok_finish", target_cutoff=self.TARGET_RUN_END)
        self.assertEqual(
            shop.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 59, 59)
        )

    def test_manual_empty_complete_run_moves_resume_date_to_the_run_end(self):
        shop = self.store
        shop.last_receive_orders_datetime = datetime(2026, 5, 1, 0, 0, 0)
        self._execute_sync_import(shop, [([], "cursor_a"), ([], None)], target_cutoff=self.TARGET_RUN_END)
        self.assertEqual(
            shop.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 59, 59)
        )

    def test_empty_run_without_a_run_end_keeps_the_resume_date(self):
        shop = self.store
        initial_marker = datetime(2026, 5, 1, 0, 0, 0)
        shop.last_receive_orders_datetime = initial_marker
        self._execute_page_job(shop, ([], None), page_token="tok_none", target_cutoff=None)
        self._execute_sync_import(shop, [([], None)], target_cutoff=None)
        self.assertEqual(shop.last_receive_orders_datetime, initial_marker)

    def test_a_run_end_that_is_not_a_datetime_is_ignored(self):
        shop = self.store
        baseline_dt = datetime(2026, 5, 1, 0, 0, 0)
        shop.last_receive_orders_datetime = baseline_dt
        for invalid_end in ["2026-06-22 06:00:00", MagicMock()]:
            self._execute_page_job(shop, ([], None), page_token="tok_bad", target_cutoff=invalid_end)
            self._execute_sync_import(shop, [([], None)], target_cutoff=invalid_end)
            self.assertEqual(shop.last_receive_orders_datetime, baseline_dt)

    def test_empty_run_that_stopped_early_keeps_the_resume_date(self):
        shop = self.store
        starting_point = datetime(2026, 5, 1, 0, 0, 0)
        shop.last_receive_orders_datetime = starting_point
        with self.assertLogs(MODULE_LOGGER, logging.ERROR):
            self._execute_page_job(
                shop, ([], "loop_token"), page_token="loop_token", target_cutoff=self.TARGET_RUN_END
            )
            self._execute_page_job(
                shop,
                ([], "next_token"),
                page_token="prev_token",
                target_cutoff=self.TARGET_RUN_END,
                page_no=10_000,
            )
        self._execute_page_job(
            shop, ([], None), page_token="tok_finish", target_cutoff=self.TARGET_RUN_END, update_dt=False
        )
        self.assertEqual(shop.last_receive_orders_datetime, starting_point)

    def test_a_run_the_connector_holds_on_purpose_is_not_reported_as_a_pagination_bug(self):
        shop = self.store
        base_checkpoint = datetime(2026, 5, 1, 0, 0, 0)
        shop.last_receive_orders_datetime = base_checkpoint
        FakeOmniAdapter.shared_run_is_held = True
        FakeOmniAdapter.shared_run_end = self.TARGET_RUN_END

        with self.assertNoLogs(MODULE_LOGGER, logging.ERROR):
            capture = self._execute_page_job(
                shop, ([], "deliberate_repeat"), page_token="deliberate_repeat", target_cutoff=self.TARGET_RUN_END
            )
            capture.assert_not_called()
            self._execute_sync_import(shop, [([], "deliberate_repeat")] * 2, target_cutoff=self.TARGET_RUN_END)

        self.assertEqual(shop.last_receive_orders_datetime, base_checkpoint)

    def test_terminal_held_run_does_not_advance_checkpoint(self):
        shop = self.store
        starting_ts = datetime(2026, 5, 1, 0, 0, 0)
        shop.last_receive_orders_datetime = starting_ts

        # Async terminal page with hold enabled
        FakeOmniAdapter.shared_run_is_held = True
        self._execute_page_job(shop, ([], None), page_token="term_token", target_cutoff=self.TARGET_RUN_END)
        self.assertEqual(shop.last_receive_orders_datetime, starting_ts)

        # Sync terminal page with hold enabled
        self._execute_sync_import(shop, [([], None)], target_cutoff=self.TARGET_RUN_END)
        self.assertEqual(shop.last_receive_orders_datetime, starting_ts)

        # Without hold, terminal run advances checkpoint normally
        FakeOmniAdapter.shared_run_is_held = False
        self._execute_page_job(shop, ([], None), page_token="term_token", target_cutoff=self.TARGET_RUN_END)
        self.assertEqual(shop.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 59, 59))

    def test_manual_empty_run_stalled_or_handed_off_keeps_the_resume_date(self):
        shop = self.store
        original_ts = datetime(2026, 5, 1, 0, 0, 0)
        shop.last_receive_orders_datetime = original_ts
        with self.assertLogs(MODULE_LOGGER, logging.ERROR):
            self._execute_sync_import(shop, [([], "stuck_tok")] * 3, target_cutoff=self.TARGET_RUN_END)
        with patch("odoo.addons.omni_core.models.omni_store_receive.MANUAL_IMPORT_MAX_PAGES", 1), \
                self.assertLogs(MODULE_LOGGER, logging.WARNING):
            self._execute_sync_import(shop, [([], "hand_off_tok")], target_cutoff=self.TARGET_RUN_END)
        self.assertEqual(shop.last_receive_orders_datetime, original_ts)

    def test_orders_met_keep_the_max_updated_at_rule_whatever_the_run_end(self):
        shop = self.store
        shop.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)
        batch = [self._make_order("ORD_P1", "2026-06-22T05:20:00Z")]
        self._execute_page_job(shop, (batch, None), page_token="fin", target_cutoff=self.TARGET_RUN_END)
        self.assertEqual(
            shop.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 19, 59)
        )

    def test_the_boundary_order_met_again_does_not_hold_the_resume_date(self):
        shop = self.store
        shop.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 20, 59)
        boundary_batch = [self._make_order("ORD_BND", "2026-06-22T05:21:00Z")]
        self._execute_page_job(shop, (boundary_batch, None), page_token="fin", target_cutoff=self.TARGET_RUN_END)
        self.assertEqual(
            shop.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 59, 59)
        )
        shop.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 20, 59)
        self._execute_sync_import(shop, [(boundary_batch, None)], target_cutoff=self.TARGET_RUN_END)
        self.assertEqual(
            shop.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 59, 59)
        )

    def test_the_boundary_order_without_a_run_end_keeps_the_old_rule(self):
        shop = self.store
        shop.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 20, 59)
        boundary_batch = [self._make_order("ORD_BND", "2026-06-22T05:21:00Z")]
        self._execute_page_job(shop, (boundary_batch, None), page_token="fin", target_cutoff=None)
        self.assertEqual(
            shop.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 20, 59)
        )

    def test_an_empty_run_never_moves_the_resume_date_back(self):
        shop = self.store
        forward_dt = datetime(2026, 6, 22, 7, 0, 0)
        shop.last_receive_orders_datetime = forward_dt
        self._execute_page_job(shop, ([], None), page_token="fin", target_cutoff=self.TARGET_RUN_END)
        self._execute_sync_import(shop, [([], None)], target_cutoff=self.TARGET_RUN_END)
        self.assertEqual(shop.last_receive_orders_datetime, forward_dt)

    def test_non_empty_stale_orders_never_regress_checkpoint(self):
        shop = self.store
        future_dt = datetime(2026, 6, 22, 7, 0, 0)
        shop.last_receive_orders_datetime = future_dt
        stale_batch = [self._make_order("ORD_STALE", "2026-06-22T05:30:00Z")]

        self._execute_page_job(shop, (stale_batch, None), page_token="fin", target_cutoff=None)
        self.assertEqual(shop.last_receive_orders_datetime, future_dt)

        self._execute_sync_import(shop, [(stale_batch, None)], target_cutoff=None)
        self.assertEqual(shop.last_receive_orders_datetime, future_dt)

    def test_resume_date_held_while_more_pages(self):
        shop = self.store
        anchor = datetime(2026, 6, 22, 5, 0, 0)
        shop.last_receive_orders_datetime = anchor

        items = [
            self._make_order("ORD_1", "2026-06-22T05:08:00Z"),
            self._make_order("ORD_2", "2026-06-22T05:40:00Z"),
        ]
        capture = self._execute_page_job(shop, (items, "tok_cursor_1"))

        self.assertEqual(shop.last_receive_orders_datetime, anchor)
        capture.assert_called_once_with(
            page_token="tok_cursor_1",
            max_updated_at="2026-06-22T05:40:00Z",
            update_dt=True,
            page_no=2,
        )

    def test_resume_date_moves_forward_on_last_page(self):
        shop = self.store
        shop.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        terminal_items = [
            self._make_order("ORD_2", "2026-06-22T05:20:00Z"),
            self._make_order("ORD_3", "2026-06-22T05:25:00Z"),
        ]
        capture = self._execute_page_job(shop, (terminal_items, None), page_token="tok_cursor_1")

        self.assertEqual(
            shop.last_receive_orders_datetime,
            datetime(2026, 6, 22, 5, 24, 59),
        )
        capture.assert_not_called()

    def test_async_resume_uses_max_across_pages_not_last_page(self):
        shop = self.store
        shop.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        last_page_items = [self._make_order("ORD_OLDER", "2026-06-22T05:12:00Z")]
        self._execute_page_job(
            shop,
            (last_page_items, None),
            page_token="tok_cursor_2",
            max_updated_at="2026-06-22T05:59:00Z",
        )

        self.assertEqual(
            shop.last_receive_orders_datetime,
            datetime(2026, 6, 22, 5, 58, 59),
        )

    def test_async_empty_last_page_still_moves_resume_date(self):
        shop = self.store
        shop.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        self._execute_page_job(
            shop,
            ([], None),
            page_token="tok_cursor_2",
            max_updated_at="2026-06-22T05:30:00Z",
        )

        self.assertEqual(
            shop.last_receive_orders_datetime,
            datetime(2026, 6, 22, 5, 29, 59),
        )

    def test_manual_import_fetches_all_pages_via_token(self):
        shop = self.store
        shop.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        pg1 = [
            self._make_order("ORD_A1", "2026-06-22T05:08:00Z"),
            self._make_order("ORD_PEAK", "2026-06-22T05:59:59Z"),
        ]
        pg2 = [self._make_order("ORD_A2", "2026-06-22T05:12:00Z")]

        token_history = []

        def side_effect(page_token=None):
            token_history.append(page_token)
            return (pg1, "tok_pg2") if len(token_history) == 1 else (pg2, None)

        FakeOmniAdapter.receive_orders_side_effect = side_effect
        shop.with_context(omni_skip_create_order=True)._omni_import_recent_orders()

        self.assertEqual(token_history, [None, "tok_pg2"])
        self.assertEqual(
            shop.last_receive_orders_datetime,
            datetime(2026, 6, 22, 5, 59, 58),
        )

    def test_manual_import_stops_on_repeated_token(self):
        shop = self.store
        start_stamp = datetime(2026, 6, 22, 5, 0, 0)
        shop.last_receive_orders_datetime = start_stamp

        fixed_batch = [self._make_order("ORD_FIXED", "2026-06-22T05:10:00Z")]
        recorded_calls = []

        def repeated_tok_generator(page_token=None):
            recorded_calls.append(page_token)
            return (fixed_batch, "repeated_cursor")

        FakeOmniAdapter.receive_orders_side_effect = repeated_tok_generator
        with self.assertLogs(MODULE_LOGGER, logging.ERROR) as captured:
            shop.with_context(omni_skip_create_order=True)._omni_import_recent_orders()

        self.assertTrue(any("repeated_cursor" in msg for msg in captured.output))
        self.assertEqual(len(recorded_calls), 2)
        self.assertEqual(shop.last_receive_orders_datetime, start_stamp)

    def test_async_stops_on_repeated_token(self):
        shop = self.store
        initial_ts = datetime(2026, 6, 22, 5, 0, 0)
        shop.last_receive_orders_datetime = initial_ts

        payload = [self._make_order("ORD_R", "2026-06-22T05:20:00Z")]
        with self.assertLogs(MODULE_LOGGER, logging.ERROR) as captured:
            capture = self._execute_page_job(
                shop, (payload, "stuck_cursor"), page_token="stuck_cursor"
            )

        self.assertTrue(any("stuck_cursor" in msg for msg in captured.output))
        capture.assert_not_called()
        self.assertEqual(shop.last_receive_orders_datetime, initial_ts)

    def test_async_page_cap_bounds_the_job_chain(self):
        shop = self.store
        start_ts = datetime(2026, 6, 22, 5, 0, 0)
        shop.last_receive_orders_datetime = start_ts

        payload = [self._make_order("ORD_CAP", "2026-06-22T05:20:00Z")]
        with self.assertLogs(MODULE_LOGGER, logging.ERROR) as captured:
            capture = self._execute_page_job(
                shop,
                (payload, "unbounded_tok"),
                page_token="tok_prev",
                page_no=10_000,
                max_updated_at="2026-06-22T05:20:00Z",
            )

        self.assertTrue(any("page cap" in msg for msg in captured.output))
        capture.assert_not_called()
        self.assertEqual(shop.last_receive_orders_datetime, start_ts)

    def test_manual_import_hands_off_after_page_cap(self):
        shop = self.store
        base_marker = datetime(2026, 6, 22, 5, 0, 0)
        shop.last_receive_orders_datetime = base_marker

        pages = [
            ([self._make_order("O_M1", "2026-06-22T05:10:00Z")], "tok_step1"),
            ([self._make_order("O_M2", "2026-06-22T05:20:00Z")], "tok_step2"),
        ]
        stream = iter(pages)
        FakeOmniAdapter.receive_orders_side_effect = lambda *a, **kw: next(stream)

        with self.assertLogs(MODULE_LOGGER, logging.WARNING) as captured, \
                patch("odoo.addons.omni_core.models.omni_store_receive.MANUAL_IMPORT_MAX_PAGES", 2):
            capture = self._execute_sync_import(shop, pages)

        self.assertTrue(any("manual page cap" in msg for msg in captured.output))
        capture.assert_called_once_with(
            page_token="tok_step2",
            max_updated_at="2026-06-22T05:20:00Z",
            update_dt=True,
            page_no=3,
        )
        self.assertEqual(shop.last_receive_orders_datetime, base_marker)

    def test_async_full_chain_advances_resume_to_global_max(self):
        shop = self.store
        shop.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        sequence = [
            ([self._make_order("O_CHAIN1", "2026-06-22T05:59:00Z")], "tok_ch1"),
            ([self._make_order("O_CHAIN2", "2026-06-22T05:30:00Z")], "tok_ch2"),
            ([self._make_order("O_CHAIN3", "2026-06-22T05:10:00Z")], None),
        ]
        stream = iter(sequence)
        FakeOmniAdapter.receive_orders_side_effect = lambda *a, **kw: next(stream)

        shop.with_context(omni_skip_create_order=True)._omni_receive_orders_page()

        while True:
            active_jobs = self.env["queue.job"].search([
                ("model_name", "=", "omni.store"),
                ("method_name", "=", "_omni_receive_orders_page"),
                ("state", "=", "pending"),
            ], order="id")
            if not active_jobs:
                break
            for j in active_jobs:
                j.state = "done"
                Job.load(self.env, j.uuid).perform()

        self.assertEqual(
            shop.last_receive_orders_datetime,
            datetime(2026, 6, 22, 5, 58, 59),
        )

    def test_input_file_creation_is_idempotent(self):
        order_dict = {
            "id": "DUP_EXT_REF",
            "order_sn": "DUP_EXT_REF",
            "data": {"attribute": "sample_val"},
            "updated_at": "2026-06-22T05:00:00Z",
            "created_at": "2026-06-22T05:00:00Z",
        }
        rec1 = self.store._omni_create_input_record(order_dict)
        rec2 = self.store._omni_create_input_record(order_dict)

        self.assertEqual(rec1, rec2)
        total_rows = self.env["omni.input.record"].search_count([
            ("store_id", "=", self.store.id),
            ("name", "=", "DUP_EXT_REF"),
        ])
        self.assertEqual(total_rows, 1)

    def test_keyset_survives_order_leaving_set_mid_run(self):
        shop = self.store
        shop.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        chunk_size = 2
        mock_db = {
            "items": [(num, f"2026-06-22T05:0{num}:00Z") for num in range(1, 6)],
            "invocations": 0,
        }

        def dynamic_keyset_query(page_token=None):
            mock_db["invocations"] += 1
            threshold = int(page_token) if page_token else 0
            matching_rows = [x for x in mock_db["items"] if x[0] > threshold][:chunk_size]
            if mock_db["invocations"] == 1:
                mock_db["items"] = [x for x in mock_db["items"] if x[0] != 2]
            records = [self._make_order(str(idx), stamp) for idx, stamp in matching_rows]
            next_token = str(matching_rows[-1][0]) if len(matching_rows) == chunk_size else None
            return records, next_token

        FakeOmniAdapter.receive_orders_side_effect = dynamic_keyset_query

        collected_ids = []
        original_creation_fn = type(shop)._omni_create_input_record

        def capture_and_create(store_inst, payload):
            collected_ids.append(payload["id"])
            return original_creation_fn(store_inst, payload)

        with patch.object(type(shop), "_omni_create_input_record", side_effect=capture_and_create, autospec=True):
            shop.with_context(omni_skip_create_order=True)._omni_import_recent_orders()

        self.assertEqual(sorted(collected_ids), ["1", "2", "3", "4", "5"])


@tagged("post_install", "-at_install")
class TestReceiveOrdersRunOverlap(OmniCase):
    """Verifies that concurrent and overlapping sync attempts do not duplicate runs or jobs."""

    def setUp(self):
        super().setUp()
        self.store.write({
            "state": "active",
            "import_enabled": True,
        })
        self.store_prefix = f"omni-receive-orders-{self.store.id}"

    def _query_store_jobs(self):
        return self.env["queue.job"].search(
            [("identity_key", "=like", f"{self.store_prefix}%")], order="id"
        )

    def test_scheduled_run_skipped_while_a_page_runs(self):
        self.store._omni_receive_orders_start()
        self._query_store_jobs().write({"state": "started", "date_started": fields.Datetime.now()})
        trigger_result = self.store._omni_receive_orders_start()
        self.assertTrue(trigger_result)
        self.assertEqual(len(self._query_store_jobs()), 1)

    def test_scheduled_run_skipped_while_the_next_page_waits(self):
        # Run a real non-final page through _omni_receive_orders_page to produce a pending continuation job
        continuation_batch = [{"id": "O_P1", "updated_at": "2026-06-22T05:10:00Z"}]
        FakeOmniAdapter.receive_orders_side_effect = lambda *a, **kw: (continuation_batch, "continuation_cursor")
        self.store.with_context(omni_skip_create_order=True)._omni_receive_orders_page(
            page_token=None, page_no=0
        )
        self.assertEqual(len(self._query_store_jobs()), 1)
        self.assertEqual(self._query_store_jobs().state, "pending")

        # Scheduled trigger observes the pending continuation and skips enqueueing
        trigger_result = self.store._omni_receive_orders_start()
        self.assertTrue(trigger_result)
        self.assertEqual(len(self._query_store_jobs()), 1)

    def test_next_page_is_not_merged_into_a_waiting_scheduled_run(self):
        # 1. Enqueue scheduled first-page job and leave it pending in the queue
        self.store._omni_receive_orders_start()
        jobs_step1 = self._query_store_jobs()
        self.assertEqual(len(jobs_step1), 1)
        self.assertEqual(jobs_step1.identity_key, f"omni-receive-orders-{self.store.id}")
        self.assertEqual(jobs_step1.state, "pending")

        # 2. Execute a non-final page through production _omni_receive_orders_page
        next_page_items = [{"id": "O_PAGE_ORD", "updated_at": "2026-06-22T05:20:00Z"}]
        FakeOmniAdapter.receive_orders_side_effect = lambda *a, **kw: (next_page_items, "cursor_p2")
        self.store.with_context(omni_skip_create_order=True)._omni_receive_orders_page(
            page_token=None, page_no=0
        )

        # 3. Both jobs must exist: the original first-page job and the production-created continuation job
        all_jobs = self._query_store_jobs()
        self.assertEqual(len(all_jobs), 2)
        job_keys = sorted(all_jobs.mapped("identity_key"))
        expected_keys = sorted([
            f"omni-receive-orders-{self.store.id}",
            f"omni-receive-orders-{self.store.id}-page-2",
        ])
        self.assertEqual(job_keys, expected_keys)

    def test_run_of_another_store_does_not_block(self):
        second_store = self.store.copy({"name": "Distinct Store B", "state": "active"})
        second_store.import_enabled = True
        second_store._omni_receive_orders_start()
        self.assertTrue(self.store._omni_receive_orders_start())
        self.assertEqual(len(self._query_store_jobs()), 1)

    def test_job_started_long_ago_does_not_block(self):
        self.store._omni_receive_orders_start()
        self._query_store_jobs().write({"state": "started", "date_started": datetime(2026, 1, 1)})
        self.assertTrue(self.store._omni_receive_orders_start())
        self.assertEqual(len(self._query_store_jobs()), 2)

    def test_sync_date_written_after_the_store_answered(self):
        shop = self.store
        shop.last_order_sync_datetime = False
        captured_sync_stamps = []

        def recording_network_call(page_token=None):
            captured_sync_stamps.append(shop.last_order_sync_datetime)
            return ([], None)

        FakeOmniAdapter.receive_orders_side_effect = recording_network_call
        shop.with_context(omni_skip_create_order=True)._omni_receive_orders_page()
        self.assertEqual(captured_sync_stamps, [False])
        self.assertTrue(bool(shop.last_order_sync_datetime))

    def test_manual_sync_date_written_after_the_store_answered(self):
        shop = self.store
        shop.last_order_sync_datetime = False
        captured_sync_stamps = []

        def recording_manual_call(page_token=None):
            captured_sync_stamps.append(shop.last_order_sync_datetime)
            return ([], None)

        FakeOmniAdapter.receive_orders_side_effect = recording_manual_call
        shop.with_context(omni_skip_create_order=True)._omni_import_recent_orders()
        self.assertEqual(captured_sync_stamps, [False])
        self.assertTrue(bool(shop.last_order_sync_datetime))


@tagged("post_install", "-at_install")
class TestSingleOrderImportAndEligible(OmniCase):
    """Verifies targeted single-order import paths and eligibility filter rules."""

    def setUp(self):
        super().setUp()
        self.store.write({
            "state": "active",
            "import_enabled": True,
            "orders_cut_off_datetime": datetime(2026, 6, 1, 0, 0, 0),
        })

    def test_import_order_not_found(self):
        FakeOmniAdapter.shared_orders.clear()
        outcome = self.store._omni_import_order("NON_EXISTENT_ORD")
        self.assertFalse(outcome)
        self.assertEqual(len(outcome), 0)

    def test_import_order_not_found_raise_error(self):
        FakeOmniAdapter.shared_orders.clear()
        with self.assertRaises(OmniError):
            self.store._omni_import_order("NON_EXISTENT_ORD", raise_error=True)

    def test_import_order_filtered_out(self):
        order_data = {"id": "FILTER_ME", "order_sn": "FILTER_ME", "data": {}}
        FakeOmniAdapter.shared_orders.append(order_data)
        with patch.object(type(self.store), "_omni_filter_received_orders", return_value=[]):
            outcome = self.store._omni_import_order("FILTER_ME")
        self.assertFalse(outcome)
        self.assertEqual(len(outcome), 0)
        self.assertFalse(
            self.env["omni.input.record"].search([
                ("store_id", "=", self.store.id),
                ("name", "=", "FILTER_ME"),
            ])
        )

    def test_import_order_success(self):
        order_data = {"id": "VALID_SINGLE_ORD", "order_sn": "VALID_SINGLE_ORD", "data": {"qty": 1}}
        FakeOmniAdapter.shared_orders.append(order_data)
        record = self.store._omni_import_order("VALID_SINGLE_ORD")
        self.assertTrue(record)
        self.assertEqual(record.name, "VALID_SINGLE_ORD")
        self.assertEqual(record.state, "pending")
        matching_job = self.env["queue.job"].search([("uuid", "=", record.job_uuid)])
        self.assertTrue(matching_job)
        self.assertEqual(matching_job.company_id, self.store.company_id)

    def test_import_order_duplicate_call(self):
        order_data = {"id": "IDEMPOTENT_ORD", "order_sn": "IDEMPOTENT_ORD", "data": {}}
        FakeOmniAdapter.shared_orders.append(order_data)
        first_call_rec = self.store._omni_import_order("IDEMPOTENT_ORD")
        job_tally = self.env["queue.job"].search_count([
            ("identity_key", "=", f"omni-create-order-{first_call_rec.id}")
        ])
        self.assertEqual(job_tally, 1)

        second_call_rec = self.store._omni_import_order("IDEMPOTENT_ORD")
        self.assertEqual(first_call_rec, second_call_rec)
        job_tally_after = self.env["queue.job"].search_count([
            ("identity_key", "=", f"omni-create-order-{first_call_rec.id}")
        ])
        self.assertEqual(job_tally_after, 1)

    def test_import_order_if_eligible_import_disabled(self):
        self.store.import_enabled = False
        result = self.store._omni_import_order_if_eligible(
            "ELIG_OFF", status="PAID", date_order=datetime(2026, 6, 15, 0, 0, 0)
        )
        self.assertFalse(result)
        pending_jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ELIG_OFF")
        ])
        self.assertEqual(len(pending_jobs), 0)

    def test_import_order_if_eligible_status_not_importable(self):
        with patch.object(type(self.store), "_omni_is_importable_status", return_value=False):
            result = self.store._omni_import_order_if_eligible(
                "ELIG_BAD_STATUS", status="CANCELLED", date_order=datetime(2026, 6, 15, 0, 0, 0)
            )
        self.assertFalse(result)
        pending_jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ELIG_BAD_STATUS")
        ])
        self.assertEqual(len(pending_jobs), 0)

    def test_import_order_if_eligible_before_cutoff(self):
        result = self.store._omni_import_order_if_eligible(
            "ELIG_PAST_CUTOFF", status="PAID", date_order=datetime(2026, 5, 20, 0, 0, 0)
        )
        self.assertFalse(result)
        pending_jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ELIG_PAST_CUTOFF")
        ])
        self.assertEqual(len(pending_jobs), 0)

    def test_import_order_if_eligible_already_exists(self):
        existing_doc = self.store._omni_create_input_record({"id": "ALREADY_PRESENT", "data": {}})
        result = self.store._omni_import_order_if_eligible(
            "ALREADY_PRESENT", status="PAID", date_order=datetime(2026, 6, 15, 0, 0, 0)
        )
        self.assertEqual(result, existing_doc)
        enqueued_jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ALREADY_PRESENT")
        ])
        self.assertEqual(len(enqueued_jobs), 0)

    def test_import_order_if_eligible_success(self):
        result = self.store._omni_import_order_if_eligible(
            "ELIGIBLE_TARGET", status="PAID", date_order=datetime(2026, 6, 15, 0, 0, 0)
        )
        self.assertFalse(result)
        scheduled_job = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ELIGIBLE_TARGET")
        ])
        self.assertEqual(len(scheduled_job), 1)
        self.assertEqual(scheduled_job.model_name, "omni.store")
        self.assertEqual(scheduled_job.method_name, "_omni_import_order")
        self.assertEqual(scheduled_job.company_id, self.store.company_id)
        self.assertEqual(scheduled_job.channel, f"root.{self.store.channel}")


@tagged("post_install", "-at_install")
class TestReceiveOrdersCronAndCompany(OmniCase):
    """Verifies scheduled action setup, privilege boundaries, and company isolation."""

    def test_cron_creation_and_import_enabled_toggle(self):
        shop = self.env["omni.store"].create({
            "name": "Standalone Cron Shop",
            "channel": "none",
            "state": "active",
            "company_id": self.company.id,
        })
        cron_record = shop.receive_orders_cron_id
        self.assertTrue(cron_record)
        self.assertFalse(cron_record.active)
        self.assertFalse(shop.import_enabled)
        self.assertFalse(shop.is_order_import_enabled)
        self.assertEqual(cron_record.interval_number, 5)
        self.assertEqual(cron_record.interval_type, "minutes")
        self.assertIn(f"model.browse({shop.id})._omni_receive_orders_start()", cron_record.code)

        # Store administrator can enable import without direct ir.cron ACL write permission
        shop.with_user(self.manager_a).write({"import_enabled": True})
        self.assertTrue(shop.import_enabled)
        self.assertTrue(cron_record.active)
        self.assertTrue(shop.is_order_import_enabled)

        # Inactive store status disables order import regardless of cron state
        shop.write({"state": "inactive"})
        self.assertTrue(shop.import_enabled)
        self.assertFalse(shop.is_order_import_enabled)

        saved_cron_id = cron_record.id
        shop.unlink()
        self.assertFalse(self.env["ir.cron"].sudo().browse(saved_cron_id).exists())

    def test_manager_cannot_set_cron_id(self):
        foreign_cron = self.env["ir.cron"].sudo().create({
            "name": "Foreign Independent Action",
            "model_id": self.env["ir.model"]._get_id("omni.store"),
            "interval_number": 1,
            "interval_type": "hours",
            "active": True,
            "code": "pass",
            "user_id": self.env.ref("base.user_root").id,
        })
        # Direct creation with receive_orders_cron_id raises AccessError
        with self.assertRaises(AccessError):
            self.env["omni.store"].with_user(self.manager_a).create({
                "name": "Exploit Store",
                "channel": "none",
                "state": "active",
                "company_id": self.company.id,
                "receive_orders_cron_id": foreign_cron.id,
            })

        # Direct write with receive_orders_cron_id raises AccessError
        with self.assertRaises(AccessError):
            self.store.with_user(self.manager_a).write({
                "receive_orders_cron_id": foreign_cron.id,
            })

        # Foreign cron remains completely intact and active
        self.assertTrue(foreign_cron.exists())
        self.assertTrue(foreign_cron.active)

    def test_multi_company_job_context(self):
        multi_company_admin = self.env["res.users"].create({
            "name": "Dual Company Administrator",
            "login": "dual_admin",
            "email": "dual_admin@example.com",
            "company_id": self.company.id,
            "company_ids": [(6, 0, [self.company.id, self.company_b.id])],
            "group_ids": [(6, 0, [
                self.env.ref("base.group_user").id,
                self.env.ref("omni_core.group_omni_manager").id,
            ])],
        })
        store_in_comp_b = self.env["omni.store"].create({
            "name": "Branch Store B",
            "channel": "none",
            "state": "active",
            "company_id": self.company_b.id,
            "import_enabled": True,
        })
        caller_session = store_in_comp_b.with_user(multi_company_admin).with_context(
            allowed_company_ids=[self.company.id, self.company_b.id]
        )
        self.assertEqual(caller_session.env.company, self.company)

        job_result = caller_session._omni_receive_orders_start()
        self.assertTrue(job_result)
        persisted_job = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-receive-orders-{store_in_comp_b.id}")
        ])
        self.assertTrue(persisted_job)
        self.assertEqual(persisted_job.company_id, self.company_b)
