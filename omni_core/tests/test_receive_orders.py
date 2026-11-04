# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods,too-many-lines
# pylint: disable=missing-function-docstring,too-many-arguments,duplicate-code
# pylint: disable=too-many-positional-arguments,unused-argument
"""Integration test suite covering paged import scheduling, checkpoints, and concurrency guards."""
from datetime import datetime
import logging
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests.common import tagged

from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module

from ..exceptions import OmniError
from .common import FakeOmniAdapter, OmniCase

RECEIVE_LOGGER = "odoo.addons.omni_core.models.omni_store_receive"


class QueueJobInspector:
    """Helper inspecting queue.job records produced by tested actions."""

    def __init__(self, test_instance, jobs):
        self._test = test_instance
        self.jobs = jobs

    def assert_single_job_enqueued(self, **expected_kwargs):
        self._test.assertEqual(
            len(self.jobs), 1, f"Expected 1 queue job, found {len(self.jobs)}"
        )
        enqueued_job = self.jobs[0]
        params = dict(enqueued_job.kwargs or {})
        known_arg_order = ["page_token", "page_no", "max_updated_at", "update_dt"]
        if enqueued_job.args:
            for idx, value in enumerate(enqueued_job.args):
                if idx < len(known_arg_order) and known_arg_order[idx] not in params:
                    params[known_arg_order[idx]] = value
        for key, expected_value in expected_kwargs.items():
            self._test.assertIn(key, params)
            self._test.assertEqual(
                params[key],
                expected_value,
                f"Queue job param '{key}' expected {expected_value!r}, got {params.get(key)!r}",
            )

    def assert_no_jobs_enqueued(self):
        self._test.assertEqual(
            len(self.jobs), 0, f"Expected 0 queue jobs, found {len(self.jobs)}"
        )


@tagged("post_install", "-at_install")
class TestReceiveOrdersPagination(OmniCase):
    """Evaluates multi-page order fetch lifecycle and timestamp checkpoint calculations."""

    CUTOFF_DATETIME = datetime(2027, 11, 14, 12, 0, 0)
    EXPECTED_CUTOFF_MINUS_ONE = datetime(2027, 11, 14, 11, 59, 59)

    def setUp(self):
        super().setUp()
        self.store.write({
            "import_enabled": True,
            "last_receive_orders_datetime": False,
            "last_order_sync_datetime": False,
        })

    def _create_order_stub(self, ref_id, updated_str):
        return {
            "id": ref_id,
            "order_sn": ref_id,
            "data": {"order_sn": ref_id, "amount": 100},
            "updated_at": updated_str,
            "created_at": updated_str,
        }

    def _trigger_page_job(
        self,
        orders_payload,
        next_token,
        current_token=None,
        carried_max=None,
        page_num=1,
        cutoff=None,
        update_flag=True,
    ):
        FakeOmniAdapter.set_pages([(orders_payload, next_token)])
        FakeOmniAdapter.set_run_end(cutoff)
        initial_job_ids = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
        ]).ids
        self.store.with_context(omni_skip_create_order=True)._omni_receive_orders_page(
            page_token=current_token,
            page_no=page_num,
            max_updated_at=carried_max,
            update_dt=update_flag,
        )
        final_jobs = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
            ("id", "not in", initial_job_ids),
        ])
        return QueueJobInspector(self, final_jobs)

    def _trigger_sync_import(self, pages_sequence, cutoff=None):
        FakeOmniAdapter.set_pages(pages_sequence)
        FakeOmniAdapter.set_run_end(cutoff)
        initial_job_ids = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
        ]).ids
        self.store.with_context(omni_skip_create_order=True)._omni_import_recent_orders()
        final_jobs = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
            ("id", "not in", initial_job_ids),
        ])
        return QueueJobInspector(self, final_jobs)

    def test_empty_complete_run_moves_resume_date_to_the_run_end(self):
        self.store.last_receive_orders_datetime = datetime(2027, 10, 1, 0, 0, 0)
        self._trigger_page_job([], None, current_token="pg_done", cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(self.store.last_receive_orders_datetime, self.EXPECTED_CUTOFF_MINUS_ONE)

    def test_manual_empty_complete_run_moves_resume_date_to_the_run_end(self):
        self.store.last_receive_orders_datetime = datetime(2027, 10, 1, 0, 0, 0)
        self._trigger_sync_import([([], "intermediate_token"), ([], None)], cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(self.store.last_receive_orders_datetime, self.EXPECTED_CUTOFF_MINUS_ONE)

    def test_empty_run_without_a_run_end_keeps_the_resume_date(self):
        saved_mark = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = saved_mark
        self._trigger_page_job([], None, current_token="no_cutoff_tok", cutoff=None)
        self._trigger_sync_import([([], None)], cutoff=None)
        self.assertEqual(self.store.last_receive_orders_datetime, saved_mark)

    def test_a_run_end_that_is_not_a_datetime_is_ignored(self):
        baseline_stamp = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = baseline_stamp
        for malformed_val in ["2027-11-14 12:00:00", MagicMock(), 1731585600]:
            with self.subTest(invalid_end=malformed_val):
                self._trigger_page_job([], None, current_token="inv_tok", cutoff=malformed_val)
                self._trigger_sync_import([([], None)], cutoff=malformed_val)
                self.assertEqual(self.store.last_receive_orders_datetime, baseline_stamp)

    def test_empty_run_that_stopped_early_keeps_the_resume_date(self):
        anchor = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = anchor

        with self.assertLogs(RECEIVE_LOGGER, logging.ERROR):
            # Terminated by repeated page token
            self._trigger_page_job([], "identical_tok", current_token="identical_tok", cutoff=self.CUTOFF_DATETIME)
            # Terminated by maximum pagination limit
            self._trigger_page_job(
                [], "more_pending", current_token="curr_tok", page_num=10_000, cutoff=self.CUTOFF_DATETIME
            )

        # Terminated with update_dt disabled
        self._trigger_page_job(
            [], None, current_token="done_tok", cutoff=self.CUTOFF_DATETIME, update_flag=False
        )
        self.assertEqual(self.store.last_receive_orders_datetime, anchor)

    def test_a_run_the_connector_holds_on_purpose_is_not_reported_as_a_pagination_bug(self):
        initial_dt = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = initial_dt
        FakeOmniAdapter.set_held(True)
        FakeOmniAdapter.set_run_end(self.CUTOFF_DATETIME)

        with self.assertNoLogs(RECEIVE_LOGGER, logging.ERROR):
            inspector = self._trigger_page_job(
                [], "hold_token", current_token="hold_token", cutoff=self.CUTOFF_DATETIME
            )
            inspector.assert_no_jobs_enqueued()
            self._trigger_sync_import([([], "hold_token")] * 2, cutoff=self.CUTOFF_DATETIME)

        self.assertEqual(self.store.last_receive_orders_datetime, initial_dt)

    def test_terminal_held_run_does_not_advance_checkpoint(self):
        preset_checkpoint = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = preset_checkpoint

        # 1. Async terminal page while held
        FakeOmniAdapter.set_held(True)
        self._trigger_page_job([], None, current_token="held_term", cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(self.store.last_receive_orders_datetime, preset_checkpoint)

        # 2. Sync terminal page while held
        self._trigger_sync_import([([], None)], cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(self.store.last_receive_orders_datetime, preset_checkpoint)

        # 3. Same run without hold advances checkpoint to run end - 1s
        FakeOmniAdapter.set_held(False)
        self._trigger_page_job([], None, current_token="held_term", cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(self.store.last_receive_orders_datetime, self.EXPECTED_CUTOFF_MINUS_ONE)

    def test_manual_empty_run_stalled_or_handed_off_keeps_the_resume_date(self):
        initial_mark = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = initial_mark

        with self.assertLogs(RECEIVE_LOGGER, logging.ERROR):
            self._trigger_sync_import([([], "loop_token")] * 3, cutoff=self.CUTOFF_DATETIME)

        with patch("odoo.addons.omni_core.models.omni_store_receive.MANUAL_IMPORT_MAX_PAGES", 1), \
                self.assertLogs(RECEIVE_LOGGER, logging.WARNING):
            self._trigger_sync_import([([], "hand_off_token")], cutoff=self.CUTOFF_DATETIME)

        self.assertEqual(self.store.last_receive_orders_datetime, initial_mark)

    def test_orders_met_keep_the_max_updated_at_rule_whatever_the_run_end(self):
        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 0, 0)
        orders = [self._create_order_stub("ORD_NEW_1", "2027-11-14T08:45:00Z")]
        self._trigger_page_job(orders, None, current_token="p_final", cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(
            self.store.last_receive_orders_datetime, datetime(2027, 11, 14, 8, 44, 59)
        )

    def test_the_boundary_order_met_again_does_not_hold_the_resume_date(self):
        # Current checkpoint at 08:45:59. Boundary order updated_at is 08:46:00 -> 08:46:00 - 1s = 08:45:59
        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 45, 59)
        boundary_batch = [self._create_order_stub("ORD_BND_REPEAT", "2027-11-14T08:46:00Z")]

        self._trigger_page_job(boundary_batch, None, current_token="p_final", cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(self.store.last_receive_orders_datetime, self.EXPECTED_CUTOFF_MINUS_ONE)

        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 45, 59)
        self._trigger_sync_import([(boundary_batch, None)], cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(self.store.last_receive_orders_datetime, self.EXPECTED_CUTOFF_MINUS_ONE)

    def test_the_boundary_order_without_a_run_end_keeps_the_old_rule(self):
        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 45, 59)
        boundary_batch = [self._create_order_stub("ORD_BND_REPEAT", "2027-11-14T08:46:00Z")]
        self._trigger_page_job(boundary_batch, None, current_token="p_final", cutoff=None)
        self.assertEqual(
            self.store.last_receive_orders_datetime, datetime(2027, 11, 14, 8, 45, 59)
        )

    def test_an_empty_run_never_moves_the_resume_date_back(self):
        future_checkpoint = datetime(2027, 11, 14, 15, 0, 0)
        self.store.last_receive_orders_datetime = future_checkpoint
        self._trigger_page_job([], None, current_token="fin", cutoff=self.CUTOFF_DATETIME)
        self._trigger_sync_import([([], None)], cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(self.store.last_receive_orders_datetime, future_checkpoint)

    def test_non_empty_stale_orders_never_regress_checkpoint(self):
        future_checkpoint = datetime(2027, 11, 14, 15, 0, 0)
        self.store.last_receive_orders_datetime = future_checkpoint
        stale_orders = [self._create_order_stub("ORD_HISTORICAL", "2027-11-14T09:00:00Z")]

        self._trigger_page_job(stale_orders, None, current_token="fin", cutoff=None)
        self.assertEqual(self.store.last_receive_orders_datetime, future_checkpoint)

        self._trigger_sync_import([(stale_orders, None)], cutoff=None)
        self.assertEqual(self.store.last_receive_orders_datetime, future_checkpoint)

    def test_resume_date_held_while_more_pages(self):
        original_time = datetime(2027, 11, 14, 8, 0, 0)
        self.store.last_receive_orders_datetime = original_time

        page_data = [
            self._create_order_stub("O_CHUNK_1", "2027-11-14T08:15:00Z"),
            self._create_order_stub("O_CHUNK_2", "2027-11-14T08:50:00Z"),
        ]
        inspector = self._trigger_page_job(page_data, "cont_token_1")
        self.assertEqual(self.store.last_receive_orders_datetime, original_time)
        inspector.assert_single_job_enqueued(
            page_token="cont_token_1",
            max_updated_at="2027-11-14T08:50:00Z",
            update_dt=True,
            page_no=2,
        )

    def test_resume_date_moves_forward_on_last_page(self):
        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 0, 0)
        final_orders = [
            self._create_order_stub("O_FIN_1", "2027-11-14T08:20:00Z"),
            self._create_order_stub("O_FIN_2", "2027-11-14T08:35:00Z"),
        ]
        inspector = self._trigger_page_job(final_orders, None, current_token="cont_token_1")
        self.assertEqual(
            self.store.last_receive_orders_datetime, datetime(2027, 11, 14, 8, 34, 59)
        )
        inspector.assert_no_jobs_enqueued()

    def test_async_resume_uses_max_across_pages_not_last_page(self):
        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 0, 0)
        older_tail_order = [self._create_order_stub("O_TAIL", "2027-11-14T08:10:00Z")]
        self._trigger_page_job(
            older_tail_order,
            None,
            current_token="last_tok",
            carried_max="2027-11-14T09:20:00Z",
        )
        self.assertEqual(
            self.store.last_receive_orders_datetime, datetime(2027, 11, 14, 9, 19, 59)
        )

    def test_async_empty_last_page_still_moves_resume_date(self):
        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 0, 0)
        self._trigger_page_job(
            [],
            None,
            current_token="empty_term_tok",
            carried_max="2027-11-14T08:40:00Z",
        )
        self.assertEqual(
            self.store.last_receive_orders_datetime, datetime(2027, 11, 14, 8, 39, 59)
        )

    def test_manual_import_fetches_all_pages_via_token(self):
        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 0, 0)
        page1 = [
            self._create_order_stub("ORD_S1", "2027-11-14T08:10:00Z"),
            self._create_order_stub("ORD_S_MAX", "2027-11-14T09:30:00Z"),
        ]
        page2 = [self._create_order_stub("ORD_S2", "2027-11-14T08:25:00Z")]

        self._trigger_sync_import([(page1, "cursor_p2"), (page2, None)])

        imported_refs = self.env["omni.input.record"].search([
            ("store_id", "=", self.store.id)
        ]).mapped("name")
        self.assertEqual(sorted(imported_refs), ["ORD_S1", "ORD_S2", "ORD_S_MAX"])
        self.assertEqual(
            self.store.last_receive_orders_datetime, datetime(2027, 11, 14, 9, 29, 59)
        )

    def test_manual_import_stops_on_repeated_token(self):
        base_time = datetime(2027, 11, 14, 8, 0, 0)
        self.store.last_receive_orders_datetime = base_time

        repeated_payload = [self._create_order_stub("ORD_REP", "2027-11-14T08:15:00Z")]
        FakeOmniAdapter.set_pages([(repeated_payload, "cycle_tok")] * 3)

        with self.assertLogs(RECEIVE_LOGGER, logging.ERROR) as logs:
            self.store.with_context(omni_skip_create_order=True)._omni_import_recent_orders()

        self.assertTrue(any("cycle_tok" in line for line in logs.output))
        self.assertEqual(self.store.last_receive_orders_datetime, base_time)

    def test_async_stops_on_repeated_token(self):
        start_time = datetime(2027, 11, 14, 8, 0, 0)
        self.store.last_receive_orders_datetime = start_time

        chunk = [self._create_order_stub("ORD_ASYNC_STALL", "2027-11-14T08:30:00Z")]
        with self.assertLogs(RECEIVE_LOGGER, logging.ERROR) as logs:
            inspector = self._trigger_page_job(
                chunk, "stuck_cursor", current_token="stuck_cursor"
            )

        self.assertTrue(any("stuck_cursor" in line for line in logs.output))
        inspector.assert_no_jobs_enqueued()
        self.assertEqual(self.store.last_receive_orders_datetime, start_time)

    def test_async_page_cap_bounds_the_job_chain(self):
        anchor_time = datetime(2027, 11, 14, 8, 0, 0)
        self.store.last_receive_orders_datetime = anchor_time

        chunk = [self._create_order_stub("ORD_OVERFLOW", "2027-11-14T08:30:00Z")]
        with self.assertLogs(RECEIVE_LOGGER, logging.ERROR) as logs:
            inspector = self._trigger_page_job(
                chunk,
                "overflow_cursor",
                current_token="prior_tok",
                page_num=10_000,
                carried_max="2027-11-14T08:30:00Z",
            )

        self.assertTrue(any("page cap" in line for line in logs.output))
        inspector.assert_no_jobs_enqueued()
        self.assertEqual(self.store.last_receive_orders_datetime, anchor_time)

    def test_manual_import_hands_off_after_page_cap(self):
        base_marker = datetime(2027, 11, 14, 8, 0, 0)
        self.store.last_receive_orders_datetime = base_marker

        pages = [
            ([self._create_order_stub("ORD_M_P1", "2027-11-14T08:10:00Z")], "cursor_handoff_1"),
            ([self._create_order_stub("ORD_M_P2", "2027-11-14T08:25:00Z")], "cursor_handoff_2"),
        ]

        with self.assertLogs(RECEIVE_LOGGER, logging.WARNING) as logs, \
                patch("odoo.addons.omni_core.models.omni_store_receive.MANUAL_IMPORT_MAX_PAGES", 2):
            inspector = self._trigger_sync_import(pages)

        self.assertTrue(any("manual page cap" in line for line in logs.output))
        inspector.assert_single_job_enqueued(
            page_token="cursor_handoff_2",
            max_updated_at="2027-11-14T08:25:00Z",
            update_dt=True,
            page_no=3,
        )
        self.assertEqual(self.store.last_receive_orders_datetime, base_marker)

    def test_async_full_chain_advances_resume_to_global_max(self):
        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 0, 0)
        chain_pages = [
            ([self._create_order_stub("CHAIN_A", "2027-11-14T09:45:00Z")], "link_1"),
            ([self._create_order_stub("CHAIN_B", "2027-11-14T08:30:00Z")], "link_2"),
            ([self._create_order_stub("CHAIN_C", "2027-11-14T08:15:00Z")], None),
        ]
        FakeOmniAdapter.set_pages(chain_pages)

        self.store.with_context(omni_skip_create_order=True)._omni_receive_orders_page()

        while True:
            pending_jobs = self.env["queue.job"].search([
                ("model_name", "=", "omni.store"),
                ("method_name", "=", "_omni_receive_orders_page"),
                ("state", "=", "pending"),
            ], order="id")
            if not pending_jobs:
                break
            for job_entry in pending_jobs:
                job_entry.state = "done"
                Job.load(self.env, job_entry.uuid).perform()

        self.assertEqual(
            self.store.last_receive_orders_datetime, datetime(2027, 11, 14, 9, 44, 59)
        )

    def test_input_file_creation_is_idempotent(self):
        payload = {
            "id": "UNIQ_ID_999",
            "order_sn": "UNIQ_ID_999",
            "data": {"status": "created"},
            "updated_at": "2027-11-14T08:00:00Z",
            "created_at": "2027-11-14T08:00:00Z",
        }
        first_input = self.store._omni_create_input_record(payload)
        second_input = self.store._omni_create_input_record(payload)

        self.assertEqual(first_input.id, second_input.id)
        persisted_count = self.env["omni.input.record"].search_count([
            ("store_id", "=", self.store.id),
            ("name", "=", "UNIQ_ID_999"),
        ])
        self.assertEqual(persisted_count, 1)

    def test_keyset_survives_order_leaving_set_mid_run(self):
        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 0, 0)
        # 7 items across 3 pages with keyset pagination:
        # Page 1: items 10, 11, 12 with next token '12'
        # Page 2: items 13, 14, 15 with next token '15'
        # Page 3: item 16 with token None
        # Order 13 was read on page 2. In a keyset query (id > token), whether order 13 is removed from the dataset
        # after fetch 2 does not disrupt keyset progression because page 3 queries id > '15'.
        pg1 = ([self._create_order_stub(f"K_{i}", f"2027-11-14T08:{i}:00Z") for i in (10, 11, 12)], "12")
        pg2 = ([self._create_order_stub(f"K_{i}", f"2027-11-14T08:{i}:00Z") for i in (13, 14, 15)], "15")
        pg3 = ([self._create_order_stub("K_16", "2027-11-14T08:16:00Z")], None)
        FakeOmniAdapter.set_pages([pg1, pg2, pg3])

        self.store.with_context(omni_skip_create_order=True)._omni_import_recent_orders()

        imported_items = self.env["omni.input.record"].search([
            ("store_id", "=", self.store.id)
        ]).mapped("name")
        expected_items = [f"K_{i}" for i in range(10, 17)]
        self.assertEqual(sorted(imported_items), sorted(expected_items))


@tagged("post_install", "-at_install")
class TestReceiveOrdersRunOverlap(OmniCase):
    """Evaluates concurrency guards and deduplication keys during scheduled and ongoing imports."""

    def setUp(self):
        super().setUp()
        self.store.write({
            "state": "active",
            "import_enabled": True,
        })
        self.base_key = f"omni-receive-orders-{self.store.id}"

    def _get_store_jobs(self):
        return self.env["queue.job"].search(
            [("identity_key", "=like", f"{self.base_key}%")], order="id"
        )

    def test_scheduled_run_skipped_while_a_page_runs(self):
        self.store._omni_receive_orders_start()
        self._get_store_jobs().write({"state": "started", "date_started": fields.Datetime.now()})
        res = self.store._omni_receive_orders_start()
        self.assertTrue(res)
        self.assertEqual(len(self._get_store_jobs()), 1)

    def test_scheduled_run_skipped_while_the_next_page_waits(self):
        # Execute non-final page through production _omni_receive_orders_page to leave page-2 job pending
        items = [{"id": "P_ITEM_A", "updated_at": "2027-11-14T08:10:00Z"}]
        FakeOmniAdapter.set_pages([(items, "cursor_next")])
        self.store.with_context(omni_skip_create_order=True)._omni_receive_orders_page(
            page_token=None, page_no=0
        )
        self.assertEqual(len(self._get_store_jobs()), 1)
        self.assertEqual(self._get_store_jobs().state, "pending")

        # Scheduled trigger detects pending continuation job and does not enqueue duplicate
        res = self.store._omni_receive_orders_start()
        self.assertTrue(res)
        self.assertEqual(len(self._get_store_jobs()), 1)

    def test_next_page_is_not_merged_into_a_waiting_scheduled_run(self):
        # 1. Enqueue scheduled initial job (leaves pending job with base key)
        self.store._omni_receive_orders_start()
        jobs_initial = self._get_store_jobs()
        self.assertEqual(len(jobs_initial), 1)
        self.assertEqual(jobs_initial.identity_key, f"omni-receive-orders-{self.store.id}")
        self.assertEqual(jobs_initial.state, "pending")

        # 2. Execute non-final page via production method, which triggers continuation enqueue
        items = [{"id": "P_ITEM_B", "updated_at": "2027-11-14T08:20:00Z"}]
        FakeOmniAdapter.set_pages([(items, "cursor_p2")])
        self.store.with_context(omni_skip_create_order=True)._omni_receive_orders_page(
            page_token=None, page_no=0
        )

        # 3. Production code must produce a distinct continuation job without merging into initial job
        current_jobs = self._get_store_jobs()
        self.assertEqual(len(current_jobs), 2)
        expected_keys = {
            f"omni-receive-orders-{self.store.id}",
            f"omni-receive-orders-{self.store.id}-page-2",
        }
        self.assertEqual(set(current_jobs.mapped("identity_key")), expected_keys)

    def test_run_of_another_store_does_not_block(self):
        other_store = self.store.copy({"name": "Peer Store Beta", "state": "active"})
        other_store.import_enabled = True
        other_store._omni_receive_orders_start()
        self.assertTrue(self.store._omni_receive_orders_start())
        self.assertEqual(len(self._get_store_jobs()), 1)

    def test_job_started_long_ago_does_not_block(self):
        self.store._omni_receive_orders_start()
        self._get_store_jobs().write({"state": "started", "date_started": datetime(2020, 1, 1)})
        self.assertTrue(self.store._omni_receive_orders_start())
        self.assertEqual(len(self._get_store_jobs()), 2)

    def test_sync_date_written_after_the_store_answered(self):
        self.store.last_order_sync_datetime = False
        captured_sync_dates = []

        def call_spy(page_token=None):
            captured_sync_dates.append(self.store.last_order_sync_datetime)
            return ([], None)

        FakeOmniAdapter.receive_orders_side_effect = call_spy
        self.store.with_context(omni_skip_create_order=True)._omni_receive_orders_page()
        self.assertEqual(captured_sync_dates, [False])
        self.assertTrue(bool(self.store.last_order_sync_datetime))

    def test_manual_sync_date_written_after_the_store_answered(self):
        self.store.last_order_sync_datetime = False
        event_log = []

        def tracked_receive(page_token=None):
            event_log.append(("fetch", page_token))
            if not page_token:
                return [{"id": "ORD_M_1", "updated_at": "2027-11-14T08:10:00Z"}], "tok_step2"
            return [], None

        orig_checkpoint = type(self.store)._omni_write_checkpoint

        def tracked_checkpoint(store_self, vals):
            event_log.append(("checkpoint", dict(vals)))
            return orig_checkpoint(store_self, vals)

        FakeOmniAdapter.receive_orders_side_effect = tracked_receive
        with patch.object(type(self.store), "_omni_write_checkpoint", side_effect=tracked_checkpoint, autospec=True):
            self.store.with_context(omni_skip_create_order=True)._omni_import_recent_orders()

        # Call sequence must be: fetch 1, fetch 2, then the single checkpoint write
        action_names = [e[0] for e in event_log]
        self.assertEqual(action_names, ["fetch", "fetch", "checkpoint"])
        self.assertEqual(event_log[0], ("fetch", None))
        self.assertEqual(event_log[1], ("fetch", "tok_step2"))
        self.assertIn("last_order_sync_datetime", event_log[2][1])
        self.assertTrue(bool(self.store.last_order_sync_datetime))


@tagged("post_install", "-at_install")
class TestSingleOrderImportAndEligible(OmniCase):
    """Validates single order retrieval and eligibility filtering."""

    def setUp(self):
        super().setUp()
        self.store.write({
            "state": "active",
            "import_enabled": True,
            "orders_cut_off_datetime": datetime(2027, 6, 1, 0, 0, 0),
        })

    def test_import_order_not_found(self):
        FakeOmniAdapter.shared_orders.clear()
        res = self.store._omni_import_order("NON_EXISTING_SN")
        self.assertFalse(res)
        self.assertEqual(len(res), 0)

    def test_import_order_not_found_raise_error(self):
        FakeOmniAdapter.shared_orders.clear()
        with self.assertRaises(OmniError):
            self.store._omni_import_order("NON_EXISTING_SN", raise_error=True)

    def test_import_order_filtered_out(self):
        order_dict = {"id": "FILTER_TARGET", "order_sn": "FILTER_TARGET", "data": {}}
        FakeOmniAdapter.shared_orders.append(order_dict)
        with patch.object(type(self.store), "_omni_filter_received_orders", return_value=[]):
            res = self.store._omni_import_order("FILTER_TARGET")
        self.assertFalse(res)
        self.assertEqual(len(res), 0)
        self.assertFalse(
            self.env["omni.input.record"].search([
                ("store_id", "=", self.store.id),
                ("name", "=", "FILTER_TARGET"),
            ])
        )

    def test_import_order_success(self):
        order_dict = {"id": "VALID_SN_55", "order_sn": "VALID_SN_55", "data": {"qty": 2}}
        FakeOmniAdapter.shared_orders.append(order_dict)
        input_record = self.store._omni_import_order("VALID_SN_55")
        self.assertTrue(input_record)
        self.assertEqual(input_record.name, "VALID_SN_55")
        self.assertEqual(input_record.state, "pending")
        created_job = self.env["queue.job"].search([("uuid", "=", input_record.job_uuid)])
        self.assertTrue(created_job)
        self.assertEqual(created_job.company_id, self.store.company_id)

    def test_import_order_duplicate_call(self):
        order_dict = {"id": "IDEMPOTENT_SN_66", "order_sn": "IDEMPOTENT_SN_66", "data": {}}
        FakeOmniAdapter.shared_orders.append(order_dict)
        rec1 = self.store._omni_import_order("IDEMPOTENT_SN_66")
        job_count = self.env["queue.job"].search_count([
            ("identity_key", "=", f"omni-create-order-{rec1.id}")
        ])
        self.assertEqual(job_count, 1)

        rec2 = self.store._omni_import_order("IDEMPOTENT_SN_66")
        self.assertEqual(rec1, rec2)
        job_count_after = self.env["queue.job"].search_count([
            ("identity_key", "=", f"omni-create-order-{rec1.id}")
        ])
        self.assertEqual(job_count_after, 1)

    def test_import_order_if_eligible_import_disabled(self):
        self.store.import_enabled = False
        res = self.store._omni_import_order_if_eligible(
            "ELIG_OFF_01", status="CONFIRMED", date_order=datetime(2027, 7, 1, 0, 0, 0)
        )
        self.assertFalse(res)
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ELIG_OFF_01")
        ])
        self.assertEqual(len(jobs), 0)

    def test_import_order_if_eligible_status_not_importable(self):
        with patch.object(type(self.store), "_omni_is_importable_status", return_value=False):
            res = self.store._omni_import_order_if_eligible(
                "ELIG_BAD_STAT", status="UNCONFIRMED", date_order=datetime(2027, 7, 1, 0, 0, 0)
            )
        self.assertFalse(res)
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ELIG_BAD_STAT")
        ])
        self.assertEqual(len(jobs), 0)

    def test_import_order_if_eligible_before_cutoff(self):
        res = self.store._omni_import_order_if_eligible(
            "ELIG_BEFORE_CUTOFF", status="CONFIRMED", date_order=datetime(2027, 5, 1, 0, 0, 0)
        )
        self.assertFalse(res)
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ELIG_BEFORE_CUTOFF")
        ])
        self.assertEqual(len(jobs), 0)

    def test_import_order_if_eligible_already_exists(self):
        existing_rec = self.store._omni_create_input_record({"id": "PRESENT_SN_88", "data": {}})
        res = self.store._omni_import_order_if_eligible(
            "PRESENT_SN_88", status="CONFIRMED", date_order=datetime(2027, 7, 1, 0, 0, 0)
        )
        self.assertEqual(res, existing_rec)
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-PRESENT_SN_88")
        ])
        self.assertEqual(len(jobs), 0)

    def test_import_order_if_eligible_success(self):
        res = self.store._omni_import_order_if_eligible(
            "ELIGIBLE_ORDER_99", status="CONFIRMED", date_order=datetime(2027, 7, 1, 0, 0, 0)
        )
        self.assertFalse(res)
        job = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ELIGIBLE_ORDER_99")
        ])
        self.assertEqual(len(job), 1)
        self.assertEqual(job.model_name, "omni.store")
        self.assertEqual(job.method_name, "_omni_import_order")
        self.assertEqual(job.company_id, self.store.company_id)
        self.assertEqual(job.channel, f"root.{self.store.channel}")


@tagged("post_install", "-at_install")
class TestReceiveOrdersCronAndCompany(OmniCase):
    """Validates cron configuration security, privilege isolation, and multi-company context."""

    def test_cron_creation_and_import_enabled_toggle(self):
        shop = self.env["omni.store"].create({
            "name": "Auto Cron Store",
            "channel": "none",
            "state": "active",
            "company_id": self.company.id,
        })
        cron = shop.receive_orders_cron_id
        self.assertTrue(cron)
        self.assertFalse(cron.active)
        self.assertFalse(shop.import_enabled)
        self.assertFalse(shop.is_order_import_enabled)
        self.assertEqual(cron.interval_number, 5)
        self.assertEqual(cron.interval_type, "minutes")
        self.assertIn(f"model.browse({shop.id})._omni_receive_orders_start()", cron.code)

        # Store administrator modifies import_enabled
        shop.with_user(self.manager_a).write({"import_enabled": True})
        self.assertTrue(shop.import_enabled)
        self.assertTrue(cron.active)
        self.assertTrue(shop.is_order_import_enabled)

        # Inactive store status overrides import_enabled
        shop.write({"state": "inactive"})
        self.assertTrue(shop.import_enabled)
        self.assertFalse(shop.is_order_import_enabled)

        linked_cron_id = cron.id
        shop.unlink()
        self.assertFalse(self.env["ir.cron"].sudo().browse(linked_cron_id).exists())

    def test_manager_cannot_set_cron_id(self):
        foreign_cron = self.env["ir.cron"].sudo().create({
            "name": "Independent System Cron",
            "model_id": self.env["ir.model"]._get_id("omni.store"),
            "interval_number": 1,
            "interval_type": "hours",
            "active": True,
            "code": "pass",
            "user_id": self.env.ref("base.user_root").id,
        })

        # 1. Direct creation with receive_orders_cron_id is blocked
        with self.assertRaises(AccessError):
            self.env["omni.store"].with_user(self.manager_a).create({
                "name": "Unauthorized Store 1",
                "channel": "none",
                "state": "active",
                "company_id": self.company.id,
                "receive_orders_cron_id": foreign_cron.id,
            })

        # 2. Direct write with receive_orders_cron_id is blocked
        with self.assertRaises(AccessError):
            self.store.with_user(self.manager_a).write({
                "receive_orders_cron_id": foreign_cron.id,
            })

        # 3. Setting via saved ir.default is ignored
        self.env["ir.default"].with_user(self.manager_a).set(
            "omni.store", "receive_orders_cron_id", foreign_cron.id, user_id=True
        )
        created_store = self.env["omni.store"].with_user(self.manager_a).create({
            "name": "Default Exploit Test Store",
            "channel": "none",
            "state": "active",
            "company_id": self.company.id,
            "import_enabled": False,
        })
        self.assertNotEqual(created_store.receive_orders_cron_id, foreign_cron)
        self.assertTrue(foreign_cron.exists())
        self.assertTrue(foreign_cron.active)
        self.assertEqual(foreign_cron.name, "Independent System Cron")

    def test_multi_company_job_context(self):
        dual_admin = self.env["res.users"].create({
            "name": "Multi Company Manager User",
            "login": "dual_comp_mgr",
            "email": "dual_comp_mgr@example.com",
            "company_id": self.company.id,
            "company_ids": [(6, 0, [self.company.id, self.company_b.id])],
            "group_ids": [(6, 0, [
                self.env.ref("base.group_user").id,
                self.env.ref("omni_core.group_omni_manager").id,
            ])],
        })
        store_b = self.env["omni.store"].create({
            "name": "Store Branch Company B",
            "channel": "none",
            "state": "active",
            "company_id": self.company_b.id,
            "import_enabled": True,
        })
        session_store_b = store_b.with_user(dual_admin).with_context(
            allowed_company_ids=[self.company.id, self.company_b.id]
        )
        self.assertEqual(session_store_b.env.company, self.company)

        start_job = session_store_b._omni_receive_orders_start()
        self.assertTrue(start_job)
        enqueued_job = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-receive-orders-{store_b.id}")
        ])
        self.assertTrue(enqueued_job)
        self.assertEqual(enqueued_job.company_id, self.company_b)
