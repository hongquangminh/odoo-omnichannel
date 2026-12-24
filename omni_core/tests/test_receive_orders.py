# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods,too-many-lines
# pylint: disable=missing-function-docstring,too-many-arguments,duplicate-code
# pylint: disable=too-many-locals,too-many-statements,broad-exception-caught,except-pass
# pylint: disable=too-many-positional-arguments,unused-argument
"""Integration test suite covering paged import scheduling, checkpoints, and concurrency guards."""
from datetime import datetime, timedelta
import logging
import threading
from unittest.mock import MagicMock, patch
import psycopg2

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.modules.registry import Registry
from odoo.tests.common import DummyRLock, tagged

from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module

from ..exceptions import OmniError
from .common import FakeOmniAdapter, OmniCase, create_store_without_default_products

RECEIVE_LOGGER = "odoo.addons.omni_core.models.omni_import_run"


class QueueJobInspector:
    """Helper inspecting queue.job records produced by tested actions."""

    def __init__(self, test_instance, jobs, run=None):
        self._test = test_instance
        self.jobs = jobs
        self.run = run

    def assert_single_job_enqueued(self, seq=None, **expected_kwargs):
        self._test.assertEqual(
            len(self.jobs), 1, f"Expected 1 queue job, found {len(self.jobs)}"
        )
        enqueued_job = self.jobs[0]
        self._test.assertTrue(
            bool(enqueued_job.args),
            f"Expected non-empty job args, got {enqueued_job.args!r}",
        )
        if seq is None:
            self._test.assertIn(
                "seq",
                expected_kwargs,
                "assert_single_job_enqueued requires 'seq' argument explicitly",
            )
            seq = expected_kwargs.pop("seq")
        self._test.assertEqual(enqueued_job.args[0], seq)

        if self.run:
            for key, expected_value in expected_kwargs.items():
                self._test.assertTrue(
                    hasattr(self.run, key),
                    f"Run has no expected attribute '{key}'",
                )
                actual = getattr(self.run, key)
                self._test.assertEqual(
                    actual,
                    expected_value,
                    f"Run param '{key}' expected {expected_value!r}, got {actual!r}",
                )
        elif expected_kwargs:
            self._test.fail(f"No run provided to inspect expected fields: {list(expected_kwargs.keys())}")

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
        carried_change=None,
        page_num=1,
        cutoff=None,
    ):
        FakeOmniAdapter.set_pages([(orders_payload, next_token)])
        FakeOmniAdapter.set_run_end(cutoff)
        initial_job_ids = self.env["queue.job"].search([
            ("model_name", "=", "omni.import.run"),
            ("method_name", "=", "_omni_import_run_page"),
        ]).ids

        run = self.env["omni.import.run"].search([
            ("store_id", "=", self.store.id),
            ("state", "=", "running"),
        ], limit=1)
        if not run:
            run = self.env["omni.import.run"].create({
                "store_id": self.store.id,
                "state": "running",
                "seq": page_num,
                "cursor": current_token or False,
                "started_at": fields.Datetime.now(),
                "orders_seen": 0,
                "newest_change": self.store._omni_parse_datetime(carried_change) if carried_change else False,
            })
        else:
            run_vals = {"seq": page_num, "cursor": current_token or False}
            if carried_change is not None:
                run_vals["newest_change"] = self.store._omni_parse_datetime(carried_change)
            run.write(run_vals)

        run.with_context(omni_skip_create_order=True)._omni_import_run_page(page_num)

        final_jobs = self.env["queue.job"].search([
            ("model_name", "=", "omni.import.run"),
            ("method_name", "=", "_omni_import_run_page"),
            ("id", "not in", initial_job_ids),
        ])
        return QueueJobInspector(self, final_jobs, run=run)

    def _drain_receive_jobs(self):
        while True:
            pending_jobs = self.env["queue.job"].search([
                ("model_name", "=", "omni.import.run"),
                ("method_name", "=", "_omni_import_run_page"),
                ("state", "=", "pending"),
            ], order="id")
            if not pending_jobs:
                break
            for job_entry in pending_jobs:
                job_entry.state = "done"
                Job.load(self.env, job_entry.uuid).perform()

    def test_empty_complete_run_moves_resume_date_to_the_run_end(self):
        self.store.last_receive_orders_datetime = datetime(2027, 10, 1, 0, 0, 0)
        self._trigger_page_job([], None, current_token="pg_done", cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(self.store.last_receive_orders_datetime, self.EXPECTED_CUTOFF_MINUS_ONE)

    def test_manual_empty_complete_run_moves_resume_date_to_the_run_end(self):
        self.store.last_receive_orders_datetime = datetime(2027, 10, 1, 0, 0, 0)
        FakeOmniAdapter.set_pages([([], "intermediate_token"), ([], None)])
        FakeOmniAdapter.set_run_end(self.CUTOFF_DATETIME)
        self.store.action_omni_import_orders_now()
        self._drain_receive_jobs()
        self.assertEqual(self.store.last_receive_orders_datetime, self.EXPECTED_CUTOFF_MINUS_ONE)

    def test_empty_run_without_a_run_end_keeps_the_resume_date(self):
        saved_mark = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = saved_mark
        self._trigger_page_job([], None, current_token="no_cutoff_tok", cutoff=None)
        self.assertEqual(self.store.last_receive_orders_datetime, saved_mark)

    def test_a_run_end_that_is_not_a_datetime_is_ignored(self):
        baseline_stamp = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = baseline_stamp
        for malformed_val in ["2027-11-14 12:00:00", MagicMock(), 1731585600]:
            with self.subTest(invalid_end=malformed_val):
                self._trigger_page_job([], None, current_token="inv_tok", cutoff=malformed_val)
                self.assertEqual(self.store.last_receive_orders_datetime, baseline_stamp)

    def test_empty_run_that_stopped_early_keeps_the_resume_date(self):
        anchor = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = anchor

        with self.assertLogs(RECEIVE_LOGGER, logging.ERROR):
            # Terminated by repeated page token
            self._trigger_page_job([], "identical_tok", current_token="identical_tok", cutoff=self.CUTOFF_DATETIME)

        # Terminated by hold
        FakeOmniAdapter.set_held(True)
        self._trigger_page_job([], "held_tok", current_token="held_tok", cutoff=self.CUTOFF_DATETIME)
        FakeOmniAdapter.set_held(False)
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

        self.assertEqual(self.store.last_receive_orders_datetime, initial_dt)

    def test_terminal_held_run_does_not_advance_checkpoint(self):
        preset_checkpoint = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = preset_checkpoint

        # 1. Async terminal page while held
        FakeOmniAdapter.set_held(True)
        self._trigger_page_job([], None, current_token="held_term", cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(self.store.last_receive_orders_datetime, preset_checkpoint)

        # 2. Same run without hold advances checkpoint to run end - 1s
        FakeOmniAdapter.set_held(False)
        self._trigger_page_job([], None, current_token="held_term", cutoff=self.CUTOFF_DATETIME)
        self.assertEqual(self.store.last_receive_orders_datetime, self.EXPECTED_CUTOFF_MINUS_ONE)

    def test_orders_met_keep_the_newest_change_rule_whatever_the_run_end(self):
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
        self.assertEqual(self.store.last_receive_orders_datetime, future_checkpoint)

    def test_non_empty_stale_orders_never_regress_checkpoint(self):
        future_checkpoint = datetime(2027, 11, 14, 15, 0, 0)
        self.store.last_receive_orders_datetime = future_checkpoint
        stale_orders = [self._create_order_stub("ORD_HISTORICAL", "2027-11-14T09:00:00Z")]

        self._trigger_page_job(stale_orders, None, current_token="fin", cutoff=None)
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
            cursor="cont_token_1",
            seq=2,
            newest_change=datetime(2027, 11, 14, 8, 50, 0),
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
            carried_change="2027-11-14T09:20:00Z",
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
            carried_change="2027-11-14T08:40:00Z",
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

        FakeOmniAdapter.set_pages([(page1, "cursor_p2"), (page2, None)])
        self.store.action_omni_import_orders_now()
        self._drain_receive_jobs()

        imported_refs = self.env["omni.input.record"].search([
            ("store_id", "=", self.store.id)
        ]).mapped("name")
        self.assertEqual(sorted(imported_refs), ["ORD_S1", "ORD_S2", "ORD_S_MAX"])
        self.assertEqual(
            self.store.last_receive_orders_datetime, datetime(2027, 11, 14, 9, 29, 59)
        )

    def test_async_stops_on_repeated_token(self):
        start_time = datetime(2027, 11, 14, 8, 0, 0)
        self.store.last_receive_orders_datetime = start_time

        chunk = [self._create_order_stub("ORD_ASYNC_STALL", "2027-11-14T08:30:00Z")]
        with self.assertLogs(RECEIVE_LOGGER, logging.ERROR) as logs:
            inspector = self._trigger_page_job(
                chunk, "stuck_cursor", current_token="stuck_cursor"
            )

        self.assertTrue(any('the cursor did not advance' in line for line in logs.output))
        inspector.assert_no_jobs_enqueued()
        self.assertEqual(self.store.last_receive_orders_datetime, start_time)

    def test_manual_import_stops_on_repeated_token(self):
        start_time = datetime(2027, 11, 14, 8, 0, 0)
        self.store.last_receive_orders_datetime = start_time
        FakeOmniAdapter.set_pages([
            ([self._create_order_stub("ORD_REPEAT", "2027-11-14T08:30:00Z")], "stuck_token"),
            ([], "stuck_token"),
        ])
        with self.assertLogs(RECEIVE_LOGGER, logging.ERROR) as logs:
            self.store.action_omni_import_orders_now()
            self._drain_receive_jobs()
        self.assertTrue(any('the cursor did not advance' in line for line in logs.output))
        self.assertEqual(self.store.last_receive_orders_datetime, start_time)

    def test_manual_empty_run_stalled_or_handed_off_keeps_the_resume_date(self):
        start_time = datetime(2027, 11, 14, 8, 0, 0)
        self.store.last_receive_orders_datetime = start_time
        FakeOmniAdapter.set_pages([([], "stuck_cursor"), ([], "stuck_cursor")])
        FakeOmniAdapter.set_run_end(self.CUTOFF_DATETIME)
        with self.assertLogs(RECEIVE_LOGGER, logging.ERROR):
            self.store.action_omni_import_orders_now()
            self._drain_receive_jobs()
        self.assertEqual(self.store.last_receive_orders_datetime, start_time)

    def test_async_full_chain_advances_resume_to_global_max(self):
        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 0, 0)
        chain_pages = [
            ([self._create_order_stub("CHAIN_A", "2027-11-14T09:45:00Z")], "link_1"),
            ([self._create_order_stub("CHAIN_B", "2027-11-14T08:30:00Z")], "link_2"),
            ([self._create_order_stub("CHAIN_C", "2027-11-14T08:15:00Z")], None),
        ]
        FakeOmniAdapter.set_pages(chain_pages)

        self.store.action_omni_import_orders_now()
        self._drain_receive_jobs()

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
        orders = [
            self._create_order_stub(str(i), f"2027-11-14T08:{i}:00Z")
            for i in range(10, 17)
        ]

        def serve_keyset_page(page_token=None, **_kwargs):
            if page_token == "15":
                orders[:] = [o for o in orders if o["id"] != "13"]
            cursor = int(page_token or 0)
            matching = [o for o in orders if int(o["id"]) > cursor]
            batch = matching[:3]
            next_token = batch[-1]["id"] if len(batch) == 3 else None
            return batch, next_token

        FakeOmniAdapter.receive_orders_side_effect = serve_keyset_page
        self.store.action_omni_import_orders_now()
        self._drain_receive_jobs()

        imported_ids = self.env["omni.input.record"].search([
            ("store_id", "=", self.store.id)
        ]).mapped("name")
        self.assertEqual(sorted(imported_ids), [str(i) for i in range(10, 17)])
        self.assertNotIn("13", [o["id"] for o in orders])

    def test_action_import_orders_now_enqueues_job_and_returns_notification(self):
        jobs_before = self.env["queue.job"].search([
            ("identity_key", "=like", f"omni-receive-orders-{self.store.id}%"),
        ])
        res = self.store.action_omni_import_orders_now()
        self.assertEqual(res.get("type"), "ir.actions.client")
        self.assertEqual(res.get("tag"), "display_notification")
        self.assertEqual(res.get("params", {}).get("type"), "success")
        jobs_after = self.env["queue.job"].search([
            ("identity_key", "=like", f"omni-receive-orders-{self.store.id}%"),
        ])
        self.assertEqual(len(jobs_after) - len(jobs_before), 1)

    def test_action_import_orders_now_disabled_raises_user_error(self):
        self.store.import_enabled = False
        jobs_before = self.env["queue.job"].search([
            ("identity_key", "=like", f"omni-receive-orders-{self.store.id}%"),
        ])
        with self.assertRaises(UserError):
            self.store.action_omni_import_orders_now()
        jobs_after = self.env["queue.job"].search([
            ("identity_key", "=like", f"omni-receive-orders-{self.store.id}%"),
        ])
        self.assertEqual(len(jobs_after) - len(jobs_before), 0)

    def test_action_import_orders_now_run_in_progress_raises_user_error_for_any_channel(self):
        """F5: action_omni_import_orders_now raises UserError when run is in progress on any channel."""
        self.assertNotEqual(self.store.channel, "shopee")
        jobs_before = self.env["queue.job"].search([
            ("identity_key", "=like", f"omni-receive-orders-{self.store.id}%"),
        ])
        with patch.object(type(self.store), "_omni_receive_orders_run_in_progress", return_value=True):
            with self.assertRaises(UserError) as cm:
                self.store.action_omni_import_orders_now()
            self.assertIn('an order import is already running in the background', str(cm.exception))
        jobs_after = self.env["queue.job"].search([
            ("identity_key", "=like", f"omni-receive-orders-{self.store.id}%"),
        ])
        self.assertEqual(len(jobs_after) - len(jobs_before), 0)

    def test_action_import_orders_now_plain_user_allowed(self):
        jobs_before = self.env["queue.job"].search([
            ("identity_key", "=like", f"omni-receive-orders-{self.store.id}%"),
        ])
        res = self.store.with_user(self.user_a).action_omni_import_orders_now()
        self.assertEqual(res.get("tag"), "display_notification")
        jobs_after = self.env["queue.job"].search([
            ("identity_key", "=like", f"omni-receive-orders-{self.store.id}%"),
        ])
        self.assertEqual(len(jobs_after) - len(jobs_before), 1)

    def test_action_import_orders_now_non_omni_user_raises_access_error(self):
        non_omni_user = self.env["res.users"].create({
            "name": "Non Omni User",
            "login": "non_omni_user",
            "email": "non_omni@example.com",
            "company_id": self.company.id,
            "company_ids": [Command.set([self.company.id])],
            "group_ids": [Command.set([self.env.ref("account.group_account_invoice").id])],
        })
        jobs_before = self.env["queue.job"].search([
            ("identity_key", "=like", f"omni-receive-orders-{self.store.id}%"),
        ])
        with self.assertRaises(AccessError):
            self.store.with_user(non_omni_user).action_omni_import_orders_now()
        jobs_after = self.env["queue.job"].search([
            ("identity_key", "=like", f"omni-receive-orders-{self.store.id}%"),
        ])
        self.assertEqual(len(jobs_after) - len(jobs_before), 0)

    def test_run_claim_stale_seq_refused_no_adapter_call(self):
        run = self.store._omni_import_open_run()
        run.seq = 2
        with patch.object(FakeOmniAdapter, "receive_orders") as mock_fetch:
            with self.assertRaises(UserError) as caught:
                run._omni_import_run_page(1)
            self.assertIn('skipping page 1', str(caught.exception))
            mock_fetch.assert_not_called()

    def test_run_claim_finished_run_refused_no_adapter_call(self):
        run = self.store._omni_import_open_run()
        run.state = "done"
        with patch.object(FakeOmniAdapter, "receive_orders") as mock_fetch:
            with self.assertRaises(UserError) as caught:
                run._omni_import_run_page(1)
            self.assertIn('skipping page 1', str(caught.exception))
            mock_fetch.assert_not_called()

    def test_start_supersedes_running_run(self):
        run1 = self.store._omni_import_open_run()
        self.assertEqual(run1.state, "running")
        run2 = self.store._omni_import_open_run()
        self.assertEqual(run1.state, "stopped")
        self.assertEqual(run1.stop_reason, "superseded")
        self.assertTrue(bool(run1.ended_at))
        self.assertEqual(run2.state, "running")

    def test_run_stopped_held_keeps_resume_date(self):
        initial_resume = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = initial_resume
        FakeOmniAdapter.set_held(True)
        FakeOmniAdapter.set_pages([([], "held_cursor")])
        run = self.store._omni_import_open_run()
        run._omni_import_run_page(1)
        FakeOmniAdapter.set_held(False)
        self.assertEqual(run.state, "stopped")
        self.assertEqual(run.stop_reason, "held")
        self.assertEqual(self.store.last_receive_orders_datetime, initial_resume)

    def test_run_stopped_too_long(self):
        run = self.store._omni_import_open_run()
        run.started_at = fields.Datetime.now() - timedelta(hours=7)
        FakeOmniAdapter.set_pages([([self._create_order_stub("TOO_LONG", "2027-11-14T08:30:00Z")], "next_tok")])
        with self.assertLogs(RECEIVE_LOGGER, logging.ERROR) as logs:
            run._omni_import_run_page(1)
        self.assertTrue(any('runtime exceeded' in line for line in logs.output))
        self.assertEqual(run.state, "stopped")
        self.assertEqual(run.stop_reason, "too_long")

    def test_newest_change_drives_resume_date(self):
        self.store.last_receive_orders_datetime = datetime(2027, 11, 14, 8, 0, 0)
        orders = [
            self._create_order_stub("ORD_NC1", "2027-11-14T09:15:00Z"),
            self._create_order_stub("ORD_NC2", "2027-11-14T09:45:00Z"),
        ]
        FakeOmniAdapter.set_pages([(orders, None)])
        FakeOmniAdapter.set_run_end(datetime(2027, 11, 14, 12, 0, 0))
        run = self.store._omni_import_open_run()
        run._omni_import_run_page(1)
        self.assertEqual(run.state, "done")
        self.assertEqual(run.newest_change, datetime(2027, 11, 14, 9, 45, 0))
        self.assertEqual(self.store.last_receive_orders_datetime, datetime(2027, 11, 14, 9, 44, 59))

    def test_import_run_acl_plain_user_can_read_cannot_write(self):
        run = self.store._omni_import_open_run()
        run_as_user = run.with_user(self.user_a)
        res = run_as_user.read(["state", "seq"])
        self.assertEqual(res[0]["state"], "running")
        with self.assertRaises(AccessError):
            run_as_user.write({"state": "done"})
        with self.assertRaises(AccessError):
            self.env["omni.import.run"].with_user(self.user_a).create({
                "store_id": self.store.id,
                "state": "running",
            })
        self.assert_company_isolated(run)

    def test_manual_import_audits_operator_and_uses_configured_cron_user(self):
        self.store.receive_orders_cron_id.user_id = self.manager_a
        store = self.store.with_user(self.user_a).with_context(force_company=self.company_b.id)
        store.action_omni_import_orders_now()

        job = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-receive-orders-{self.store.id}"),
        ])
        self.assertEqual(len(job), 1)
        self.assertEqual(job.user_id, self.manager_a)
        self.assertFalse(job.records.env.su)
        self.assertEqual(job.records.env.company, self.company)
        self.assertNotIn("force_company", job.records.env.context)
        self.assertEqual(job.records.create_uid, self.user_a)
        self.assertEqual(job.records.triggered_by_id, self.user_a)

    def test_manual_import_requires_cron_user(self):
        self.store._omni_link_cron(self.env["ir.cron"])
        with self.assertRaisesRegex(UserError, "configure a synchronization user"):
            self.store.with_user(self.user_a).action_omni_import_orders_now()

    def test_page_refused_if_user_lacks_store_access_before_adapter_call(self):
        run = self.store._omni_import_open_run()
        run_as_user_b = run.with_user(self.user_b)
        with patch.object(FakeOmniAdapter, "receive_orders") as mock_fetch:
            with self.assertRaises(AccessError):
                run_as_user_b._omni_import_run_page(1)
            mock_fetch.assert_not_called()

    def test_page_claim_serialization_failure_propagates_not_user_error(self):
        run = self.store._omni_import_open_run()
        orig_execute = self.env.cr.execute

        def failing_execute(query, *args, **kwargs):
            if isinstance(query, str) and "SELECT id FROM omni_import_run WHERE id=%s FOR UPDATE NOWAIT" in query:
                raise psycopg2.errors.SerializationFailure("could not serialize access due to concurrent update")
            return orig_execute(query, *args, **kwargs)

        with patch.object(self.env.cr, "execute", side_effect=failing_execute):
            with self.assertRaises(psycopg2.errors.SerializationFailure):
                run._omni_import_run_page(1)

    def test_start_running_run_lock_serialization_failure_propagates_not_suppressed(self):
        run = self.store._omni_import_open_run()
        self.assertEqual(run.state, "running")
        orig_execute = self.env.cr.execute

        def failing_execute(query, *args, **kwargs):
            if isinstance(query, str) and "SELECT id FROM omni_import_run WHERE id IN %s FOR UPDATE NOWAIT" in query:
                raise psycopg2.errors.SerializationFailure("could not serialize access due to concurrent update")
            return orig_execute(query, *args, **kwargs)

        with patch.object(self.env.cr, "execute", side_effect=failing_execute):
            with self.assertRaises(psycopg2.errors.SerializationFailure):
                self.store._omni_receive_orders_start()

    def test_partially_fetched_run_superseded_preserves_sync_and_resume_dates(self):
        initial_resume = datetime(2027, 10, 1, 0, 0, 0)
        self.store.last_receive_orders_datetime = initial_resume
        self.store.last_order_sync_datetime = False

        run = self.store._omni_import_open_run()
        run.write({
            "newest_change": datetime(2027, 10, 15, 12, 0, 0),
            "orders_seen": 5,
        })
        # Opening a new run supersedes the previous running run
        new_run = self.store._omni_import_open_run()
        self.assertNotEqual(run.id, new_run.id)
        run.invalidate_recordset(["state", "stop_reason", "ended_at"])
        self.assertEqual(run.state, "stopped")
        self.assertEqual(run.stop_reason, "superseded")
        self.assertTrue(bool(run.ended_at))
        self.assertFalse(
            bool(self.store.last_order_sync_datetime),
            "Superseding a run must not stamp last_order_sync_datetime on the store",
        )
        self.assertEqual(
            self.store.last_receive_orders_datetime,
            initial_resume,
            "Superseding a run must preserve the store resume date",
        )

    def test_gc_stopped_import_runs_removes_only_old_stopped_runs(self):
        old_dt = fields.Datetime.now() - timedelta(days=45)
        recent_dt = fields.Datetime.now() - timedelta(days=5)
        old_stopped = self.env["omni.import.run"].sudo().create({
            "store_id": self.store.id, "state": "stopped", "stop_reason": "superseded", "ended_at": old_dt,
        })
        recent_stopped = self.env["omni.import.run"].sudo().create({
            "store_id": self.store.id, "state": "stopped", "stop_reason": "superseded", "ended_at": recent_dt,
        })
        old_done = self.env["omni.import.run"].sudo().create({
            "store_id": self.store.id, "state": "done", "ended_at": old_dt,
        })
        recent_done = self.env["omni.import.run"].sudo().create({
            "store_id": self.store.id, "state": "done", "ended_at": recent_dt,
        })
        self.env["omni.import.run"]._gc_stopped_import_runs()
        self.assertFalse(old_stopped.exists())
        self.assertTrue(recent_stopped.exists())
        self.assertFalse(old_done.exists())
        self.assertTrue(recent_done.exists())

    def test_multipage_run_stamps_sync_date_only_at_finish(self):
        self.store.last_order_sync_datetime = False
        captured_sync_dates = []

        def call_spy(page_token=None):
            captured_sync_dates.append(self.store.last_order_sync_datetime)
            if not page_token:
                return ([self._create_order_stub("ORD_P1", "2027-11-14T08:15:00Z")], "p2_tok")
            return ([self._create_order_stub("ORD_P2", "2027-11-14T08:30:00Z")], None)

        FakeOmniAdapter.receive_orders_side_effect = call_spy
        run = self.store._omni_import_open_run()
        run.with_context(omni_skip_create_order=True)._omni_import_run_page(1)
        # After page 1 (continuation), last_order_sync_datetime must NOT be stamped yet
        self.assertFalse(
            bool(self.store.last_order_sync_datetime),
            "Intermediate page must not stamp last_order_sync_datetime",
        )
        # Drain continuation page 2
        run.with_context(omni_skip_create_order=True)._omni_import_run_page(2)
        self.assertEqual(run.state, "done")
        self.assertTrue(
            bool(self.store.last_order_sync_datetime),
            "Terminal page finish must stamp last_order_sync_datetime",
        )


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

    def test_open_run_does_not_supersede_when_job_in_progress_after_lock(self):
        """After locking the store, a live receive job must keep the current run."""
        self.store._omni_receive_orders_start()
        run1 = self.env["omni.import.run"].search([
            ("store_id", "=", self.store.id),
            ("state", "=", "running"),
        ], limit=1)
        self.assertTrue(run1)
        self.assertTrue(self.store._omni_receive_orders_run_in_progress())
        run2 = self.store._omni_import_open_run()
        self.assertFalse(run2)
        run1.invalidate_recordset(["state", "stop_reason"])
        self.assertEqual(run1.state, "running")
        self.assertFalse(run1.stop_reason)
        self.assertEqual(
            self.env["omni.import.run"].search_count([
                ("store_id", "=", self.store.id),
                ("state", "=", "running"),
            ]),
            1,
        )

    def test_scheduled_run_skipped_while_the_next_page_waits(self):
        items = [{"id": "P_ITEM_A", "updated_at": "2027-11-14T08:10:00Z"}]
        FakeOmniAdapter.set_pages([(items, "cursor_next")])
        self.store._omni_receive_orders_start()
        jobs = self._get_store_jobs()
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        job.state = "done"
        Job.load(self.env, job.uuid).perform()
        self.assertEqual(len(self._get_store_jobs()), 2)
        res = self.store._omni_receive_orders_start()
        self.assertTrue(res)
        self.assertEqual(len(self._get_store_jobs()), 2)

    def test_next_page_is_not_merged_into_a_waiting_scheduled_run(self):
        # 1. Enqueue scheduled initial job
        self.store._omni_receive_orders_start()
        jobs_initial = self._get_store_jobs()
        self.assertEqual(len(jobs_initial), 1)
        self.assertEqual(jobs_initial.identity_key, f"omni-receive-orders-{self.store.id}")
        self.assertEqual(jobs_initial.state, "pending")

        # 2. Execute a page job of the run
        items = [{"id": "P_ITEM_B", "updated_at": "2027-11-14T08:20:00Z"}]
        FakeOmniAdapter.set_pages([(items, "cursor_p2")])
        run = self.env["omni.import.run"].search([("store_id", "=", self.store.id), ("state", "=", "running")], limit=1)
        run.with_context(omni_skip_create_order=True)._omni_import_run_page(1)

        # 3. Production code produces a distinct continuation job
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
        run = self.store._omni_import_open_run()
        run.with_context(omni_skip_create_order=True)._omni_import_run_page(1)
        self.assertEqual(captured_sync_dates, [False])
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
        self.assertEqual(res, ("rejected", self.env["omni.input.record"], "import_disabled"))
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ELIG_OFF_01")
        ])
        self.assertEqual(len(jobs), 0)

    def test_import_order_if_eligible_status_not_importable(self):
        with patch.object(type(self.store), "_omni_is_importable_status", return_value=False):
            res = self.store._omni_import_order_if_eligible(
                "ELIG_BAD_STAT", status="UNCONFIRMED", date_order=datetime(2027, 5, 1, 0, 0, 0)
            )
        self.assertEqual(res, ("rejected", self.env["omni.input.record"], "status_not_importable"))
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ELIG_BAD_STAT")
        ])
        self.assertEqual(len(jobs), 0)

    def test_import_order_if_eligible_before_cutoff(self):
        res = self.store._omni_import_order_if_eligible(
            "ELIG_BEFORE_CUTOFF", status="CONFIRMED", date_order=datetime(2027, 5, 1, 0, 0, 0)
        )
        self.assertEqual(res, ("rejected", self.env["omni.input.record"], "before_cut_off"))
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ELIG_BEFORE_CUTOFF")
        ])
        self.assertEqual(len(jobs), 0)

    def test_import_order_if_eligible_already_exists(self):
        existing_rec = self.store._omni_create_input_record({"id": "PRESENT_SN_88", "data": {}})
        res = self.store._omni_import_order_if_eligible(
            "PRESENT_SN_88", status="UNCONFIRMED", date_order=datetime(2027, 5, 1, 0, 0, 0)
        )
        self.assertEqual(res, ("existing", existing_rec, ""))
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-PRESENT_SN_88")
        ])
        self.assertEqual(len(jobs), 0)

    def test_existing_origin_links_when_order_import_is_disabled(self):
        existing = self.store._omni_create_input_record({"id": "DISABLED_ORIGIN", "data": {}})
        self.store.import_enabled = False
        with patch.object(type(self.store), "with_delay") as delay:
            outcome, record, reason = self.store._omni_import_order_if_eligible(
                "DISABLED_ORIGIN", "CANCELLED")
        self.assertEqual((outcome, record, reason), ("existing", existing, ""))
        delay.assert_not_called()

    def test_import_order_if_eligible_success(self):
        res = self.store._omni_import_order_if_eligible(
            "ELIGIBLE_ORDER_99", status="CONFIRMED", date_order=datetime(2027, 7, 1, 0, 0, 0)
        )
        self.assertEqual(res, ("queued", self.env["omni.input.record"], ""))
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

    def test_sync_user_cannot_import_orders_for_an_unassigned_company(self):
        sync_user = self.env.ref("omni_core.user_omni_sync")
        other_store = create_store_without_default_products(self.env, {
            "name": "Other Company Store",
            "channel": "none",
            "state": "active",
            "company_id": self.company_b.id,
            "import_enabled": True,
        })
        self.assertNotIn(self.company_b, sync_user.company_ids)
        self.assert_company_isolated(other_store, sync_user)
        with self.assertRaises(AccessError):
            self.env["res.company"].with_user(sync_user).create({"name": "Forbidden Company"})
        with self.assertRaises(AccessError):
            self.env["res.partner"].with_user(sync_user).create({"name": "Forbidden Contact"})
        self.assertFalse(self.env["delivery.carrier"].with_user(sync_user).has_access("create"))

        cron_action = other_store.receive_orders_cron_id.ir_actions_server_id
        with self.assertRaises(AccessError):
            cron_action.with_user(sync_user).run()
        self.assertFalse(other_store.import_run_ids)

    def test_disabled_import_cron_does_not_start_a_run(self):
        cron = self.store.receive_orders_cron_id
        self.assertFalse(self.store.import_enabled)
        self.assertFalse(cron.active)
        cron.ir_actions_server_id.with_user(cron.user_id).run()
        self.assertFalse(self.store.import_run_ids)
        self.assertFalse(self.store.last_order_sync_datetime)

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


@tagged("post_install", "-at_install")
class TestReceiveOrdersConcurrency(OmniCase):
    """Verifies row locks serializing page claims and open runs."""

    def test_duplicate_page_job_for_same_run_refused_no_adapter_call_while_locked(self):
        # 1. Setup committed store and running import run
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store = create_store_without_default_products(setup_env, {
            "name": "Concurrency Lock Store",
            "channel": "none",
            "company_id": self.company.id,
            "state": "active",
            "import_enabled": True,
        })
        run = setup_env["omni.import.run"].create({
            "store_id": store.id,
            "state": "running",
            "seq": 1,
            "orders_seen": 0,
        })
        setup_cr.commit()
        store_id = store.id
        run_id = run.id

        def cleanup_data():
            clean_cr = self.registry.cursor()
            clean_env = self.env(cr=clean_cr)
            clean_jobs = clean_env["queue.job"].search([
                ("identity_key", "=like", f"omni-receive-orders-{store_id}%"),
            ])
            clean_jobs.unlink()
            clean_run = clean_env["omni.import.run"].browse(run_id)
            if clean_run.exists():
                clean_run.unlink()
            clean_store = clean_env["omni.store"].browse(store_id)
            if clean_store.exists():
                clean_store.unlink()
            clean_cr.commit()
            clean_cr.close()

        self.addCleanup(cleanup_data)

        # 2. Cursor A acquires row lock on the run
        cr_a = self.registry.cursor()
        self.addCleanup(cr_a.close)
        cr_a.execute("SELECT id FROM omni_import_run WHERE id=%s FOR UPDATE", (run_id,))

        # 3. Cursor B tries to claim the same page job
        cr_b = self.registry.cursor()
        self.addCleanup(cr_b.close)
        env_b = self.env(cr=cr_b)
        run_b = env_b["omni.import.run"].browse(run_id)

        with patch.object(FakeOmniAdapter, "receive_orders") as mock_fetch:
            with self.assertRaises(UserError) as caught:
                run_b._omni_import_run_page(1)
            self.assertIn('is being processed by another worker', str(caught.exception))
            mock_fetch.assert_not_called()

        cr_a.rollback()
        cr_b.rollback()

    def test_start_while_page_holds_lock_does_not_supersede(self):
        # 1. Setup committed store and running import run
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store = create_store_without_default_products(setup_env, {
            "name": "Concurrency Start Store",
            "channel": "none",
            "company_id": self.company.id,
            "state": "active",
            "import_enabled": True,
        })
        run = setup_env["omni.import.run"].create({
            "store_id": store.id,
            "state": "running",
            "seq": 1,
            "orders_seen": 0,
        })
        setup_cr.commit()
        store_id = store.id
        run_id = run.id

        def cleanup_data():
            clean_cr = self.registry.cursor()
            clean_env = self.env(cr=clean_cr)
            clean_jobs = clean_env["queue.job"].search([
                ("identity_key", "=like", f"omni-receive-orders-{store_id}%"),
            ])
            clean_jobs.unlink()
            clean_runs = clean_env["omni.import.run"].search([("store_id", "=", store_id)])
            clean_runs.unlink()
            clean_store = clean_env["omni.store"].browse(store_id)
            if clean_store.exists():
                clean_store.unlink()
            clean_cr.commit()
            clean_cr.close()

        self.addCleanup(cleanup_data)

        # 2. Cursor A holds lock on run (simulating active page job)
        cr_a = self.registry.cursor()
        self.addCleanup(cr_a.close)
        cr_a.execute("SELECT id FROM omni_import_run WHERE id=%s FOR UPDATE", (run_id,))

        # 3. Cursor B calls _omni_receive_orders_start()
        cr_b = self.registry.cursor()
        self.addCleanup(cr_b.close)
        env_b = self.env(cr=cr_b)
        store_b = env_b["omni.store"].browse(store_id)
        res = store_b._omni_receive_orders_start()
        self.assertIs(res, True, "Should return boolean True (in progress) when running run is locked by page job")

        # 4. Verify run was not superseded and no new job was enqueued
        cr_verify = self.registry.cursor()
        self.addCleanup(cr_verify.close)
        env_v = self.env(cr=cr_verify)
        runs_v = env_v["omni.import.run"].search([("store_id", "=", store_id)])
        self.assertEqual(len(runs_v), 1)
        self.assertEqual(runs_v.id, run_id)
        self.assertEqual(runs_v.state, "running")
        jobs_v = env_v["queue.job"].search([("identity_key", "=like", f"omni-receive-orders-{store_id}%")])
        self.assertEqual(len(jobs_v), 0, "No new job should be enqueued when start is skipped")

        cr_a.rollback()
        cr_b.rollback()

    def test_two_simultaneous_starts_give_exactly_one_running_run(self):
        # 1. Setup committed store
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store = create_store_without_default_products(setup_env, {
            "name": "Simultaneous Starts Store",
            "channel": "none",
            "company_id": self.company.id,
            "state": "active",
            "import_enabled": True,
        })
        setup_cr.commit()
        store_id = store.id

        def cleanup_data():
            clean_cr = self.registry.cursor()
            clean_env = self.env(cr=clean_cr)
            clean_jobs = clean_env["queue.job"].search([
                ("identity_key", "=like", f"omni-receive-orders-{store_id}%"),
            ])
            clean_jobs.unlink()
            clean_runs = clean_env["omni.import.run"].search([("store_id", "=", store_id)])
            clean_runs.unlink()
            clean_store = clean_env["omni.store"].browse(store_id)
            if clean_store.exists():
                clean_store.unlink()
            clean_cr.commit()
            clean_cr.close()

        self.addCleanup(cleanup_data)

        # 2. Worker B setup
        b_pid = None
        b_ready = threading.Event()
        b_attempts = []
        b_outcomes = []

        def worker_b():
            nonlocal b_pid
            for _ in range(5):
                worker_cr = None
                try:
                    worker_cr = self.registry.cursor()
                    worker_cr.execute("SELECT pg_backend_pid()")
                    b_pid = worker_cr.fetchone()[0]
                    b_ready.set()
                    env_b = self.env(cr=worker_cr)
                    store_b = env_b["omni.store"].browse(store_id)
                    res = store_b._omni_receive_orders_start()
                    b_outcomes.append(("success", res))
                    env_b.flush_all()
                    worker_cr.commit()
                    return
                except psycopg2.errors.SerializationFailure as ex:
                    b_attempts.append(("serialization_failure", ex))
                    if worker_cr:
                        worker_cr.rollback()
                    continue
                except Exception as ex:
                    b_outcomes.append(("error", ex))
                    if worker_cr:
                        worker_cr.rollback()
                    return
                finally:
                    if worker_cr:
                        try:
                            worker_cr.close()
                        except Exception:
                            pass
            b_outcomes.append(("exhausted", len(b_attempts)))

        # 3. Execution under registry patch with full failure safety
        cr_a = self.registry.cursor()
        th_b = None
        try:
            with patch.object(Registry, "_lock", DummyRLock()):
                try:
                    # Cursor A runs the FULL starter, holding the store row lock
                    env_a = self.env(cr=cr_a)
                    store_a = env_a["omni.store"].browse(store_id)
                    job_a = store_a._omni_receive_orders_start()
                    self.assertTrue(job_a, "Starter A must succeed in opening run and enqueuing job")
                    env_a.flush_all()

                    # Start Worker B thread
                    th_b = threading.Thread(target=worker_b, daemon=True)
                    th_b.start()
                    self.assertTrue(b_ready.wait(timeout=5.0), "Worker B must initialize and report PID")

                    # Observe through pg_locks that B is actually waiting on store lock
                    cr_obs = self.registry.cursor()
                    waiting = False
                    poll_event = threading.Event()
                    try:
                        for _ in range(100):  # up to 5s with 0.05s intervals
                            cr_obs.execute(
                                "SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted",
                                (b_pid,),
                            )
                            if cr_obs.fetchone():
                                waiting = True
                                break
                            poll_event.wait(0.05)
                    finally:
                        cr_obs.close()

                    self.assertTrue(waiting, "Observer must see Worker B blocked waiting on store lock")

                    # Commit Cursor A to release the store lock and allow B to proceed
                    cr_a.commit()
                finally:
                    # Failure safety: rollback or close A first
                    try:
                        cr_a.close()
                    except Exception:
                        pass
                    # Join B with timeout and assert B terminated before registry lock restored
                    if th_b:
                        th_b.join(timeout=10.0)
                        self.assertFalse(th_b.is_alive(), "Worker B thread must terminate")
        finally:
            pass

        # 4. Assert Worker B explicit outcome
        if not b_outcomes or b_outcomes[0][0] == "exhausted":
            self.fail(f"Worker B exhausted retries without completing: {b_attempts}")
        if b_outcomes[0][0] == "error":
            raise b_outcomes[0][1]

        self.assertEqual(len(b_attempts), 1, "Attempt 1 must encounter SerializationFailure from lock contention")
        self.assertIsInstance(b_attempts[0][1], psycopg2.errors.SerializationFailure)
        self.assertEqual(
            b_outcomes[0],
            ("success", True),
            "Worker B retry must start nothing because A's run is now in progress",
        )

        # 5. Check exactly one running run and exactly one new queue.job (+1 total)
        cr_verify = self.registry.cursor()
        self.addCleanup(cr_verify.close)
        env_v = self.env(cr=cr_verify)
        running = env_v["omni.import.run"].search([
            ("store_id", "=", store_id),
            ("state", "=", "running"),
        ])
        self.assertEqual(len(running), 1, "Must have exactly one running run for the store")
        jobs = env_v["queue.job"].search([
            ("identity_key", "=like", f"omni-receive-orders-{store_id}%"),
        ])
        self.assertEqual(len(jobs), 1, "Must have exactly one queue.job for the store (+1 in total)")
