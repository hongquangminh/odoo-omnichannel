# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods,too-many-lines
# pylint: disable=missing-function-docstring,too-many-arguments,duplicate-code
# pylint: disable=too-many-positional-arguments,unused-argument
"""Tests for paged order import, resume date calculation, run guard, and cron."""
from datetime import datetime
import logging
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.tests.common import tagged

from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module

from ..exceptions import OmniError
from .common import FakeOmniAdapter, OmniCase

LOGGER_NAME = "odoo.addons.omni_core.models.omni_store_receive"


class RetriggerHelper:
    """Helper to inspect enqueued _omni_receive_orders_page background jobs."""

    def __init__(self, test_case, jobs):
        self.test_case = test_case
        self.jobs = jobs

    def assert_called_once_with(self, **expected_kwargs):
        self.test_case.assertEqual(
            len(self.jobs), 1, f"Expected 1 enqueued job, found {len(self.jobs)}"
        )
        job = self.jobs[0]
        job_kwargs = dict(job.kwargs or {})
        param_names = ["page_token", "page_no", "max_updated_at", "update_dt"]
        if job.args:
            for idx, arg in enumerate(job.args):
                if idx < len(param_names) and param_names[idx] not in job_kwargs:
                    job_kwargs[param_names[idx]] = arg
        for key, val in expected_kwargs.items():
            self.test_case.assertIn(key, job_kwargs)
            self.test_case.assertEqual(
                job_kwargs[key],
                val,
                f"Mismatch for kwarg '{key}': expected {val}, got {job_kwargs.get(key)}",
            )

    def assert_not_called(self):
        self.test_case.assertEqual(
            len(self.jobs), 0, f"Expected 0 enqueued jobs, found {len(self.jobs)}"
        )


@tagged("post_install", "-at_install")
class TestReceiveOrdersPagination(OmniCase):
    """The resume date (last_receive_orders_datetime) moves forward only when the whole
    import run is complete, and to max(updated_at) across ALL pages of the run. Pages are
    ordered by the connector's immutable id, so the newest order may sit on any page (or
    before an empty final page); the driver carries that max through the run.
    """

    RUN_END = datetime(2026, 6, 22, 6, 0, 0)

    def setUp(self):
        super().setUp()
        self.store.write({
            "import_enabled": True,
            "last_receive_orders_datetime": False,
            "last_order_sync_datetime": False,
        })

    def _order(self, oid, updated_at):
        return {
            "id": oid,
            "order_sn": oid,
            "data": {"order_sn": oid},
            "updated_at": updated_at,
            "created_at": updated_at,
        }

    def _run_receive(
        self,
        integration,
        receive_result,
        page_token=None,
        max_updated_at=None,
        page_no=1,
        run_end=None,
        update_dt=True,
    ):
        FakeOmniAdapter.receive_orders_side_effect = lambda *a, **kw: receive_result
        FakeOmniAdapter.shared_run_end = run_end
        jobs_before = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
        ])
        integration.with_context(omni_skip_create_order=True)._omni_receive_orders_page(
            page_token=page_token,
            page_no=page_no,
            max_updated_at=max_updated_at,
            update_dt=update_dt,
        )
        jobs_after = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
        ])
        new_jobs = jobs_after - jobs_before
        return RetriggerHelper(self, new_jobs)

    def _run_manual(self, integration, pages, run_end=None):
        page_iter = iter(pages)
        FakeOmniAdapter.receive_orders_side_effect = lambda *a, **kw: next(page_iter)
        FakeOmniAdapter.shared_run_end = run_end
        jobs_before = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
        ])
        integration.with_context(omni_skip_create_order=True)._omni_import_recent_orders()
        jobs_after = self.env["queue.job"].search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_receive_orders_page"),
        ])
        new_jobs = jobs_after - jobs_before
        return RetriggerHelper(self, new_jobs)

    def test_empty_complete_run_moves_resume_date_to_the_run_end(self):
        integration = self.store
        integration.last_receive_orders_datetime = datetime(2026, 5, 1, 0, 0, 0)
        self._run_receive(integration, ([], None), page_token="c2", run_end=self.RUN_END)
        self.assertEqual(
            integration.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 59, 59)
        )

    def test_manual_empty_complete_run_moves_resume_date_to_the_run_end(self):
        integration = self.store
        integration.last_receive_orders_datetime = datetime(2026, 5, 1, 0, 0, 0)
        self._run_manual(integration, [([], "c1"), ([], None)], run_end=self.RUN_END)
        self.assertEqual(
            integration.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 59, 59)
        )

    def test_empty_run_without_a_run_end_keeps_the_resume_date(self):
        integration = self.store
        start = datetime(2026, 5, 1, 0, 0, 0)
        integration.last_receive_orders_datetime = start
        self._run_receive(integration, ([], None), page_token="c2", run_end=None)
        self._run_manual(integration, [([], None)], run_end=None)
        self.assertEqual(integration.last_receive_orders_datetime, start)

    def test_a_run_end_that_is_not_a_datetime_is_ignored(self):
        """The hook is a contract with every connector: a wrong answer must not reach the resume date."""
        integration = self.store
        start = datetime(2026, 5, 1, 0, 0, 0)
        integration.last_receive_orders_datetime = start
        for run_end in ("2026-06-22 06:00:00", MagicMock()):
            self._run_receive(integration, ([], None), page_token="c2", run_end=run_end)
            self._run_manual(integration, [([], None)], run_end=run_end)
            self.assertEqual(integration.last_receive_orders_datetime, start)

    def test_empty_run_that_stopped_early_keeps_the_resume_date(self):
        integration = self.store
        start = datetime(2026, 5, 1, 0, 0, 0)
        integration.last_receive_orders_datetime = start
        with self.assertLogs(LOGGER_NAME, logging.ERROR):
            self._run_receive(
                integration, ([], "same"), page_token="same", run_end=self.RUN_END
            )  # stalled
            self._run_receive(
                integration,
                ([], "more"),
                page_token="prev",
                run_end=self.RUN_END,
                page_no=10_000,
            )  # page cap
        self._run_receive(
            integration, ([], None), page_token="c2", run_end=self.RUN_END, update_dt=False
        )
        self.assertEqual(integration.last_receive_orders_datetime, start)

    def test_a_run_the_connector_holds_on_purpose_is_not_reported_as_a_pagination_bug(self):
        """A connector may end a run by returning the same token on purpose (it holds the resume date and has
        logged why). The core still stops the run and keeps the date, but must not blame the connector.
        """
        integration = self.store
        start = datetime(2026, 5, 1, 0, 0, 0)
        integration.last_receive_orders_datetime = start
        FakeOmniAdapter.shared_run_is_held = True
        FakeOmniAdapter.shared_run_end = self.RUN_END

        # assertNoLogs ensures no ERROR line is produced when adapter.run_is_held() is True
        with self.assertNoLogs(LOGGER_NAME, logging.ERROR):
            retrigger = self._run_receive(
                integration, ([], "same"), page_token="same", run_end=self.RUN_END
            )
            retrigger.assert_not_called()
            self._run_manual(integration, [([], "same")] * 2, run_end=self.RUN_END)

        self.assertEqual(integration.last_receive_orders_datetime, start)

    def test_manual_empty_run_stalled_or_handed_off_keeps_the_resume_date(self):
        integration = self.store
        start = datetime(2026, 5, 1, 0, 0, 0)
        integration.last_receive_orders_datetime = start
        with self.assertLogs(LOGGER_NAME, logging.ERROR):
            self._run_manual(integration, [([], "same")] * 3, run_end=self.RUN_END)  # token repeats
        with patch("odoo.addons.omni_core.models.omni_store_receive.MANUAL_IMPORT_MAX_PAGES", 1), \
                self.assertLogs(LOGGER_NAME, logging.WARNING):
            self._run_manual(integration, [([], "next")], run_end=self.RUN_END)  # handed off
        self.assertEqual(integration.last_receive_orders_datetime, start)

    def test_orders_met_keep_the_max_updated_at_rule_whatever_the_run_end(self):
        integration = self.store
        integration.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)
        page = [self._order("A", "2026-06-22T05:20:00Z")]
        self._run_receive(integration, (page, None), page_token="c2", run_end=self.RUN_END)
        self.assertEqual(
            integration.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 19, 59)
        )

    def test_the_boundary_order_met_again_does_not_hold_the_resume_date(self):
        """The 1 second overlap lists the newest order of the last run again in every run: only that order
        coming back is no progress, the run is as good as empty.
        """
        integration = self.store
        integration.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 20, 59)
        page = [self._order("A", "2026-06-22T05:21:00Z")]
        self._run_receive(integration, (page, None), page_token="c2", run_end=self.RUN_END)
        self.assertEqual(
            integration.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 59, 59)
        )
        integration.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 20, 59)
        self._run_manual(integration, [(page, None)], run_end=self.RUN_END)
        self.assertEqual(
            integration.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 59, 59)
        )

    def test_the_boundary_order_without_a_run_end_keeps_the_old_rule(self):
        integration = self.store
        integration.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 20, 59)
        page = [self._order("A", "2026-06-22T05:21:00Z")]
        self._run_receive(integration, (page, None), page_token="c2", run_end=None)
        self.assertEqual(
            integration.last_receive_orders_datetime, datetime(2026, 6, 22, 5, 20, 59)
        )

    def test_an_empty_run_never_moves_the_resume_date_back(self):
        integration = self.store
        ahead = datetime(2026, 6, 22, 7, 0, 0)
        integration.last_receive_orders_datetime = ahead
        self._run_receive(integration, ([], None), page_token="c2", run_end=self.RUN_END)
        self._run_manual(integration, [([], None)], run_end=self.RUN_END)
        self.assertEqual(integration.last_receive_orders_datetime, ahead)

    def test_resume_date_held_while_more_pages(self):
        integration = self.store
        start = datetime(2026, 6, 22, 5, 0, 0)
        integration.last_receive_orders_datetime = start

        page = [
            self._order("A", "2026-06-22T05:08:00Z"),
            self._order("B", "2026-06-22T05:40:00Z"),
        ]
        retrigger = self._run_receive(integration, (page, "cursor-1"))

        self.assertEqual(integration.last_receive_orders_datetime, start)
        retrigger.assert_called_once_with(
            page_token="cursor-1",
            max_updated_at="2026-06-22T05:40:00Z",
            update_dt=True,
            page_no=2,
        )

    def test_resume_date_moves_forward_on_last_page(self):
        integration = self.store
        integration.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        page = [
            self._order("B", "2026-06-22T05:20:00Z"),
            self._order("C", "2026-06-22T05:25:00Z"),
        ]
        retrigger = self._run_receive(integration, (page, None), page_token="cursor-1")

        self.assertEqual(
            integration.last_receive_orders_datetime,
            datetime(2026, 6, 22, 5, 24, 59),
        )
        retrigger.assert_not_called()

    def test_async_resume_uses_max_across_pages_not_last_page(self):
        integration = self.store
        integration.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        page = [self._order("B", "2026-06-22T05:12:00Z")]
        self._run_receive(
            integration,
            (page, None),
            page_token="cursor-2",
            max_updated_at="2026-06-22T05:59:00Z",
        )

        self.assertEqual(
            integration.last_receive_orders_datetime,
            datetime(2026, 6, 22, 5, 58, 59),
        )

    def test_async_empty_last_page_still_moves_resume_date(self):
        integration = self.store
        integration.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        self._run_receive(
            integration,
            ([], None),
            page_token="cursor-2",
            max_updated_at="2026-06-22T05:30:00Z",
        )

        self.assertEqual(
            integration.last_receive_orders_datetime,
            datetime(2026, 6, 22, 5, 29, 59),
        )

    def test_manual_import_fetches_all_pages_via_token(self):
        integration = self.store
        integration.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        page1 = [
            self._order("A", "2026-06-22T05:08:00Z"),
            self._order("NEWEST", "2026-06-22T05:59:59Z"),
        ]
        page2 = [self._order("B", "2026-06-22T05:12:00Z")]

        call_args = []

        def side_effect(page_token=None):
            call_args.append(page_token)
            if len(call_args) == 1:
                return (page1, "cursor-1")
            return (page2, None)

        FakeOmniAdapter.receive_orders_side_effect = side_effect
        integration.with_context(omni_skip_create_order=True)._omni_import_recent_orders()

        self.assertEqual(len(call_args), 2)
        self.assertEqual(call_args[0], None)
        self.assertEqual(call_args[1], "cursor-1")
        self.assertEqual(
            integration.last_receive_orders_datetime,
            datetime(2026, 6, 22, 5, 59, 58),
        )

    def test_manual_import_stops_on_repeated_token(self):
        integration = self.store
        start = datetime(2026, 6, 22, 5, 0, 0)
        integration.last_receive_orders_datetime = start

        page = [self._order("A", "2026-06-22T05:10:00Z")]
        calls = []

        def side_effect(page_token=None):
            calls.append(page_token)
            return (page, "stuck-token")

        FakeOmniAdapter.receive_orders_side_effect = side_effect
        with self.assertLogs(LOGGER_NAME, logging.ERROR) as captured:
            integration.with_context(omni_skip_create_order=True)._omni_import_recent_orders()

        self.assertTrue(any("stuck-token" in line for line in captured.output))
        self.assertEqual(len(calls), 2)
        self.assertEqual(integration.last_receive_orders_datetime, start)

    def test_async_stops_on_repeated_token(self):
        integration = self.store
        start = datetime(2026, 6, 22, 5, 0, 0)
        integration.last_receive_orders_datetime = start

        page = [self._order("A", "2026-06-22T05:20:00Z")]
        with self.assertLogs(LOGGER_NAME, logging.ERROR) as captured:
            retrigger = self._run_receive(
                integration, (page, "stuck-token"), page_token="stuck-token"
            )

        self.assertTrue(any("stuck-token" in line for line in captured.output))
        retrigger.assert_not_called()
        self.assertEqual(integration.last_receive_orders_datetime, start)

    def test_async_page_cap_bounds_the_job_chain(self):
        integration = self.store
        start = datetime(2026, 6, 22, 5, 0, 0)
        integration.last_receive_orders_datetime = start

        page = [self._order("A", "2026-06-22T05:20:00Z")]
        with self.assertLogs(LOGGER_NAME, logging.ERROR) as captured:
            retrigger = self._run_receive(
                integration,
                (page, "more-token"),
                page_token="prev-token",
                page_no=10_000,
                max_updated_at="2026-06-22T05:20:00Z",
            )

        self.assertTrue(any("page cap" in line for line in captured.output))
        retrigger.assert_not_called()
        self.assertEqual(integration.last_receive_orders_datetime, start)

    def test_manual_import_hands_off_after_page_cap(self):
        integration = self.store
        start = datetime(2026, 6, 22, 5, 0, 0)
        integration.last_receive_orders_datetime = start

        page1 = [self._order("A", "2026-06-22T05:10:00Z")]
        page2 = [self._order("B", "2026-06-22T05:20:00Z")]

        pages = [(page1, "cursor-1"), (page2, "cursor-2")]
        page_iter = iter(pages)
        FakeOmniAdapter.receive_orders_side_effect = lambda *a, **kw: next(page_iter)

        with self.assertLogs(LOGGER_NAME, logging.WARNING) as captured, \
                patch("odoo.addons.omni_core.models.omni_store_receive.MANUAL_IMPORT_MAX_PAGES", 2):
            retrigger = self._run_manual(integration, pages)

        self.assertTrue(any("manual page cap" in line for line in captured.output))
        retrigger.assert_called_once_with(
            page_token="cursor-2",
            max_updated_at="2026-06-22T05:20:00Z",
            update_dt=True,
            page_no=3,
        )
        self.assertEqual(integration.last_receive_orders_datetime, start)

    def test_async_full_chain_advances_resume_to_global_max(self):
        integration = self.store
        integration.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        pages = [
            ([self._order("A", "2026-06-22T05:59:00Z")], "cursor-1"),
            ([self._order("B", "2026-06-22T05:30:00Z")], "cursor-2"),
            ([self._order("C", "2026-06-22T05:10:00Z")], None),
        ]
        page_iter = iter(pages)
        FakeOmniAdapter.receive_orders_side_effect = lambda *a, **kw: next(page_iter)

        integration.with_context(omni_skip_create_order=True)._omni_receive_orders_page()

        while True:
            pending = self.env["queue.job"].search([
                ("model_name", "=", "omni.store"),
                ("method_name", "=", "_omni_receive_orders_page"),
                ("state", "=", "pending"),
            ], order="id")
            if not pending:
                break
            for job_rec in pending:
                job_rec.state = "done"
                Job.load(self.env, job_rec.uuid).perform()

        self.assertEqual(
            integration.last_receive_orders_datetime,
            datetime(2026, 6, 22, 5, 58, 59),
        )

    def test_input_file_creation_is_idempotent(self):
        data = {
            "id": "EXT-1",
            "order_sn": "EXT-1",
            "data": {"foo": "bar"},
            "updated_at": "2026-06-22T05:00:00Z",
            "created_at": "2026-06-22T05:00:00Z",
        }
        first = self.store._omni_create_input_record(data)
        second = self.store._omni_create_input_record(data)

        self.assertEqual(first, second)
        self.assertEqual(
            self.env["omni.input.record"].search_count([
                ("store_id", "=", self.store.id),
                ("name", "=", "EXT-1"),
            ]),
            1,
        )

    def test_keyset_survives_order_leaving_set_mid_run(self):
        integration = self.store
        integration.last_receive_orders_datetime = datetime(2026, 6, 22, 5, 0, 0)

        page_size = 2
        state = {
            "orders": [(i, f"2026-06-22T05:0{i}:00Z") for i in range(1, 6)],
            "calls": 0,
        }

        def keyset_receive(page_token=None):
            state["calls"] += 1
            last_id = int(page_token) if page_token else 0
            rows = [o for o in state["orders"] if o[0] > last_id][:page_size]
            if state["calls"] == 1:
                state["orders"] = [o for o in state["orders"] if o[0] != 2]
            result = [self._order(str(oid), upd) for oid, upd in rows]
            next_token = str(rows[-1][0]) if len(rows) == page_size else None
            return result, next_token

        FakeOmniAdapter.receive_orders_side_effect = keyset_receive

        imported = []
        orig_create = type(integration)._omni_create_input_record

        def track_create(store_self, order):
            imported.append(order["id"])
            return orig_create(store_self, order)

        with patch.object(type(integration), "_omni_create_input_record", side_effect=track_create, autospec=True):
            integration.with_context(omni_skip_create_order=True)._omni_import_recent_orders()

        self.assertEqual(sorted(imported), ["1", "2", "3", "4", "5"])


@tagged("post_install", "-at_install")
class TestReceiveOrdersRunOverlap(OmniCase):
    """The scheduler must not start a second import run while one is still going."""

    def setUp(self):
        super().setUp()
        self.store.write({
            "state": "active",
            "import_enabled": True,
        })
        self.key = f"omni-receive-orders-{self.store.id}"

    def _jobs(self):
        return self.env["queue.job"].search(
            [("identity_key", "=like", f"{self.key}%")], order="id"
        )

    def test_scheduled_run_skipped_while_a_page_runs(self):
        self.store._omni_receive_orders_start()
        self._jobs().write({"state": "started", "date_started": fields.Datetime.now()})
        self.assertTrue(self.store._omni_receive_orders_start())
        self.assertEqual(len(self._jobs()), 1)

    def test_scheduled_run_skipped_while_the_next_page_waits(self):
        self.store.with_company(self.store.company_id).with_delay(
            channel=f"root.{self.store.channel}",
            identity_key=f"omni-receive-orders-{self.store.id}-page-2",
        )._omni_receive_orders_page(page_token="cursor-1", page_no=2)
        self.assertTrue(self.store._omni_receive_orders_start())
        self.assertEqual(len(self._jobs()), 1)

    def test_next_page_is_not_merged_into_a_waiting_scheduled_run(self):
        self.store._omni_receive_orders_start()
        self.store.with_company(self.store.company_id).with_delay(
            channel=f"root.{self.store.channel}",
            identity_key=f"omni-receive-orders-{self.store.id}-page-2",
        )._omni_receive_orders_page(page_token="cursor-1", page_no=2)
        self.assertEqual(len(self._jobs()), 2)

    def test_run_of_another_store_does_not_block(self):
        other = self.store.copy({"name": "Other store", "state": "active"})
        other.import_enabled = True
        other._omni_receive_orders_start()
        self.assertTrue(self.store._omni_receive_orders_start())
        self.assertEqual(len(self._jobs()), 1)

    def test_job_started_long_ago_does_not_block(self):
        self.store._omni_receive_orders_start()
        self._jobs().write({"state": "started", "date_started": datetime(2026, 1, 1)})
        self.assertTrue(self.store._omni_receive_orders_start())
        self.assertEqual(len(self._jobs()), 2)

    def test_sync_date_written_after_the_store_answered(self):
        store = self.store
        store.last_order_sync_datetime = False
        seen = []

        def custom_receive(page_token=None):
            seen.append(store.last_order_sync_datetime)
            return ([], None)

        FakeOmniAdapter.receive_orders_side_effect = custom_receive
        store.with_context(omni_skip_create_order=True)._omni_receive_orders_page()
        self.assertEqual(seen, [False])
        self.assertTrue(store.last_order_sync_datetime)


@tagged("post_install", "-at_install")
class TestSingleOrderImportAndEligible(OmniCase):
    """Test _omni_import_order and _omni_import_order_if_eligible edge cases."""

    def setUp(self):
        super().setUp()
        self.store.write({
            "state": "active",
            "import_enabled": True,
            "orders_cut_off_datetime": datetime(2026, 6, 1, 0, 0, 0),
        })

    def test_import_order_not_found(self):
        FakeOmniAdapter.shared_orders.clear()
        res = self.store._omni_import_order("NON_EXISTENT")
        self.assertFalse(res)
        self.assertEqual(len(res), 0)

    def test_import_order_not_found_raise_error(self):
        FakeOmniAdapter.shared_orders.clear()
        with self.assertRaises(OmniError):
            self.store._omni_import_order("NON_EXISTENT", raise_error=True)

    def test_import_order_filtered_out(self):
        order = {"id": "ORD_FILTERED", "order_sn": "ORD_FILTERED", "data": {}}
        FakeOmniAdapter.shared_orders.append(order)
        with patch.object(type(self.store), "_omni_filter_received_orders", return_value=[]):
            res = self.store._omni_import_order("ORD_FILTERED")
        self.assertFalse(res)
        self.assertEqual(len(res), 0)
        self.assertFalse(
            self.env["omni.input.record"].search([
                ("store_id", "=", self.store.id),
                ("name", "=", "ORD_FILTERED"),
            ])
        )

    def test_import_order_success(self):
        order = {"id": "ORD_OK", "order_sn": "ORD_OK", "data": {"items": [1]}}
        FakeOmniAdapter.shared_orders.append(order)
        res = self.store._omni_import_order("ORD_OK")
        self.assertTrue(res)
        self.assertEqual(res.name, "ORD_OK")
        self.assertEqual(res.state, "pending")
        job = self.env["queue.job"].search([("uuid", "=", res.job_uuid)])
        self.assertTrue(job)
        self.assertEqual(job.company_id, self.store.company_id)

    def test_import_order_duplicate_call(self):
        order = {"id": "ORD_DUP", "order_sn": "ORD_DUP", "data": {"items": [2]}}
        FakeOmniAdapter.shared_orders.append(order)
        first = self.store._omni_import_order("ORD_DUP")
        jobs_count = self.env["queue.job"].search_count([
            ("identity_key", "=", f"omni-create-order-{first.id}")
        ])
        self.assertEqual(jobs_count, 1)

        second = self.store._omni_import_order("ORD_DUP")
        self.assertEqual(first, second)
        jobs_count_after = self.env["queue.job"].search_count([
            ("identity_key", "=", f"omni-create-order-{first.id}")
        ])
        self.assertEqual(jobs_count_after, 1)

    def test_import_order_if_eligible_import_disabled(self):
        self.store.import_enabled = False
        res = self.store._omni_import_order_if_eligible(
            "ORD_ELIG_1", status="READY_TO_SHIP", date_order=datetime(2026, 6, 15, 0, 0, 0)
        )
        self.assertFalse(res)
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ORD_ELIG_1")
        ])
        self.assertEqual(len(jobs), 0)

    def test_import_order_if_eligible_status_not_importable(self):
        with patch.object(type(self.store), "_omni_is_importable_status", return_value=False):
            res = self.store._omni_import_order_if_eligible(
                "ORD_ELIG_2", status="UNPAID", date_order=datetime(2026, 6, 15, 0, 0, 0)
            )
        self.assertFalse(res)
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ORD_ELIG_2")
        ])
        self.assertEqual(len(jobs), 0)

    def test_import_order_if_eligible_before_cutoff(self):
        res = self.store._omni_import_order_if_eligible(
            "ORD_ELIG_3", status="READY_TO_SHIP", date_order=datetime(2026, 5, 15, 0, 0, 0)
        )
        self.assertFalse(res)
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ORD_ELIG_3")
        ])
        self.assertEqual(len(jobs), 0)

    def test_import_order_if_eligible_already_exists(self):
        existing = self.store._omni_create_input_record({"id": "ORD_ELIG_4", "data": {}})
        res = self.store._omni_import_order_if_eligible(
            "ORD_ELIG_4", status="READY_TO_SHIP", date_order=datetime(2026, 6, 15, 0, 0, 0)
        )
        self.assertEqual(res, existing)
        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ORD_ELIG_4")
        ])
        self.assertEqual(len(jobs), 0)

    def test_import_order_if_eligible_success(self):
        res = self.store._omni_import_order_if_eligible(
            "ORD_ELIG_5", status="READY_TO_SHIP", date_order=datetime(2026, 6, 15, 0, 0, 0)
        )
        self.assertFalse(res)
        job = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-import-order-{self.store.id}-ORD_ELIG_5")
        ])
        self.assertEqual(len(job), 1)
        self.assertEqual(job.model_name, "omni.store")
        self.assertEqual(job.method_name, "_omni_import_order")
        self.assertEqual(job.company_id, self.store.company_id)
        self.assertEqual(job.channel, f"root.{self.store.channel}")


@tagged("post_install", "-at_install")
class TestReceiveOrdersCronAndCompany(OmniCase):
    """Test cron lifecycle and company isolation for order import jobs."""

    def test_cron_creation_and_import_enabled_toggle(self):
        store = self.env["omni.store"].create({
            "name": "Cron Test Store",
            "channel": "none",
            "state": "active",
            "company_id": self.company.id,
        })
        cron = store.receive_orders_cron_id
        self.assertTrue(cron)
        self.assertFalse(cron.active)
        self.assertFalse(store.import_enabled)
        self.assertFalse(store.is_order_import_enabled)
        self.assertEqual(cron.interval_number, 5)
        self.assertEqual(cron.interval_type, "minutes")
        self.assertIn(f"model.browse({store.id})._omni_receive_orders_start()", cron.code)

        # Omni manager toggles import_enabled without access error on ir.cron
        store.with_user(self.manager_a).write({"import_enabled": True})
        self.assertTrue(store.import_enabled)
        self.assertTrue(cron.active)
        self.assertTrue(store.is_order_import_enabled)

        # Inactive store
        store.write({"state": "inactive"})
        self.assertTrue(store.import_enabled)
        self.assertFalse(store.is_order_import_enabled)

        cron_id = cron.id
        store.unlink()
        self.assertFalse(self.env["ir.cron"].sudo().browse(cron_id).exists())

    def test_multi_company_job_context(self):
        multi_user = self.env["res.users"].create({
            "name": "Multi Company Manager",
            "login": "multi_manager",
            "email": "multi_manager@example.com",
            "company_id": self.company.id,
            "company_ids": [(6, 0, [self.company.id, self.company_b.id])],
            "group_ids": [(6, 0, [
                self.env.ref("base.group_user").id,
                self.env.ref("omni_core.group_omni_manager").id,
            ])],
        })
        store_b = self.env["omni.store"].create({
            "name": "Store Company B",
            "channel": "none",
            "state": "active",
            "company_id": self.company_b.id,
            "import_enabled": True,
        })
        user_store_b = store_b.with_user(multi_user).with_context(
            allowed_company_ids=[self.company.id, self.company_b.id]
        )
        self.assertEqual(user_store_b.env.company, self.company)
        job = user_store_b._omni_receive_orders_start()
        self.assertTrue(job)
        job_record = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-receive-orders-{store_b.id}")
        ])
        self.assertTrue(job_record)
        self.assertEqual(job_record.company_id, self.company_b)
