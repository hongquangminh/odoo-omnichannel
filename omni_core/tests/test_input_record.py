# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code
"""Tests for omni.input.record model, state computation, jobs, and security."""
import threading
from unittest.mock import patch
import psycopg2.errors

from lxml import etree

from odoo.exceptions import AccessError
from odoo.fields import Command
from odoo.orm.registry import Registry
from odoo.tests.common import DummyRLock, tagged
from odoo.tools import mute_logger

from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module

from ..exceptions import OmniError, RetryableJobError
from .common import OmniCase, create_store_without_default_products


@tagged("post_install", "-at_install")
class TestOmniInputRecord(OmniCase):
    """Test omni.input.record model, state machine, job enqueueing, and security."""

    def test_01_create_input_record_with_job_and_pending_state(self):
        """Creating an input record enqueues an order creation job and sets pending state."""
        raw_order = {"id": "ORD_01", "order_sn": "ORD_01", "data": {"items": [1, 2]}}
        record = self.store._omni_create_input_record(raw_order)

        self.assertEqual(record.name, "ORD_01")
        self.assertEqual(record.raw_data, {"items": [1, 2]})
        self.assertEqual(record.store_id, self.store)
        self.assertTrue(record.update_required)
        self.assertFalse(record.skipped)
        self.assertFalse(record.order_id)
        self.assertTrue(record.job_uuid)
        self.assertEqual(record.state, "pending")
        self.assertFalse(record.last_error)

        job_record = self.env["queue.job"].sudo().search([("uuid", "=", record.job_uuid)])
        self.assertTrue(job_record)
        self.assertEqual(job_record.model_name, "omni.store")
        self.assertEqual(job_record.method_name, "_omni_create_order_from_input")
        self.assertEqual(job_record.identity_key, f"omni-create-order-{record.id}")
        self.assertEqual(job_record.channel, f"root.{self.store.channel}")
        self.assertEqual(job_record.company_id, self.store.company_id)
        self.assertEqual(job_record.state, "pending")

    def test_01b_enqueue_company_context_regression(self):
        """User with active company A retrying store in company B enqueues job with company B."""
        multi_user = self.env["res.users"].create({
            "name": "Multi Company User",
            "login": "multi_user",
            "email": "multi_user@example.com",
            "company_id": self.company.id,
            "company_ids": [Command.set([self.company.id, self.company_b.id])],
            "group_ids": [Command.set([
                self.env.ref("base.group_user").id,
                self.env.ref("omni_core.group_omni_user").id,
            ])],
        })
        store_b = self.env["omni.store"].create({
            "name": "Store Company B",
            "channel": "none",
            "state": "active",
            "company_id": self.company_b.id,
        })
        user_store_b = store_b.with_user(multi_user).with_context(
            allowed_company_ids=[self.company.id, self.company_b.id],
        )
        self.assertEqual(user_store_b.env.company, self.company)

        record_b = user_store_b._omni_create_input_record({
            "id": "ORD_COMP_B",
            "data": {},
        })
        job_b = self.env["queue.job"].sudo().search([("uuid", "=", record_b.job_uuid)])
        self.assertTrue(job_b)
        self.assertEqual(job_b.company_id, self.company_b)
        self.assertEqual(record_b.state, "pending")

    def test_02_process_idempotent_when_pending(self):
        """Calling process() again while record state is pending does not create a new job."""
        record = self.store._omni_create_input_record({"id": "ORD_02", "data": {"items": []}})
        first_uuid = record.job_uuid
        self.assertTrue(first_uuid)

        jobs_before = self.env["queue.job"].sudo().search_count([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_create_order_from_input"),
            ("identity_key", "=", f"omni-create-order-{record.id}"),
        ])
        self.assertEqual(jobs_before, 1)

        result = record.process()
        self.assertFalse(result)
        self.assertEqual(record.job_uuid, first_uuid)

        jobs_after = self.env["queue.job"].sudo().search_count([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_create_order_from_input"),
            ("identity_key", "=", f"omni-create-order-{record.id}"),
        ])
        self.assertEqual(jobs_after, 1)

    def test_process_skips_terminal_records_in_batch(self):
        """Only the draft input gets a job when processing a mixed batch."""
        partner = self.env['res.partner'].create({'name': 'Process batch partner'})
        order = self.env['sale.order'].create({'partner_id': partner.id, 'company_id': self.company.id})
        done, skipped, draft = self.env['omni.input.record'].with_context(default_store_id=self.store.id).create([
            {'name': 'BATCH-DONE', 'order_id': order.id},
            {'name': 'BATCH-SKIPPED', 'skipped': True},
            {'name': 'BATCH-DRAFT'},
        ])

        self.assertFalse(done.process())
        self.assertFalse(skipped.process())
        jobs = (done | skipped | draft).process()

        self.assertEqual(jobs.uuid, draft.job_uuid)
        self.assertEqual((done.state, skipped.state, draft.state), ('done', 'skipped', 'pending'))
        self.assertFalse((done | skipped).filtered('job_uuid'))

    def test_03_failed_job_reflects_in_record_state_and_last_error(self):
        """A failed queue.job sets record state to failed and exposes exc_message."""
        record = self.store._omni_create_input_record({"id": "ORD_03", "data": {}})
        job_record = self.env["queue.job"].sudo().search([("uuid", "=", record.job_uuid)])
        job_record.write({
            "state": "failed",
            "exc_message": "External validation failed on checkout",
        })

        self.assertEqual(record.state, "failed")
        self.assertEqual(record.last_error, "External validation failed on checkout")

    def test_03b_matching_done_job_without_order_is_draft_and_order_precedence(self):
        """A matching done queue job without order_id results in draft state.
        When order_id is set, state is done regardless of job state."""
        record = self.store._omni_create_input_record({"id": "ORD_03B", "data": {}})
        job_record = self.env["queue.job"].sudo().search([("uuid", "=", record.job_uuid)])
        job_record.write({"state": "done"})

        # Matching job is done, but order_id is not set: must NOT be done (falls back to draft)
        self.assertEqual(record.state, "draft")
        self.assertFalse(record.last_error)

        # When order_id is set, state is done regardless of job state (even if job is failed)
        partner = self.env["res.partner"].create({"name": "Partner ORD_03B"})
        sale_order = self.env["sale.order"].create({
            "partner_id": partner.id,
            "company_id": self.company.id,
        })
        job_record.write({"state": "failed", "exc_message": "Some old error"})
        record.order_id = sale_order.id
        self.assertEqual(record.state, "done")
        self.assertFalse(record.last_error)

    def test_04_action_retry_creates_second_job_and_recovers_to_done(self):
        """Retrying a failed record enqueues a second job whose success transitions record to done."""
        record = self.store._omni_create_input_record({"id": "ORD_04", "data": {}})
        old_job = self.env["queue.job"].sudo().search([("uuid", "=", record.job_uuid)])
        old_job.write({
            "state": "failed",
            "exc_message": "Network timeout during customer creation",
        })
        self.assertEqual(record.state, "failed")

        retry_res = record.action_retry()
        self.assertTrue(retry_res)

        jobs = self.env["queue.job"].sudo().search([
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_create_order_from_input"),
            ("identity_key", "=", f"omni-create-order-{record.id}"),
        ], order="id asc")
        self.assertEqual(len(jobs), 2)
        new_job = jobs[-1]
        self.assertNotEqual(new_job.uuid, old_job.uuid)
        self.assertEqual(record.job_uuid, new_job.uuid)
        self.assertEqual(record.state, "pending")
        self.assertEqual(old_job.state, "failed")

        partner = self.env["res.partner"].create({"name": "Test Partner ORD_04"})
        sale_order = self.env["sale.order"].create({
            "partner_id": partner.id,
            "company_id": self.company.id,
        })

        def _omni_create_order_from_input(store, input_record):
            del store
            if input_record.order_id:
                return input_record.order_id
            input_record.order_id = sale_order.id
            return sale_order

        store_cls = type(self.store)
        with patch.object(store_cls, "_omni_create_order_from_input", _omni_create_order_from_input):
            self.perform_jobs(method_name="_omni_create_order_from_input")

        self.assertEqual(record.state, "done")
        self.assertEqual(record.order_id, sale_order)
        self.assertFalse(record.last_error)
        self.assertEqual(old_job.state, "failed")

    def test_05_reexecuting_job_when_order_exists_does_not_create_second_order(self):
        """Replaying or re-executing job via queue when order already exists returns existing order."""
        record = self.store._omni_create_input_record({
            "id": "ORD_05_REPLAY", "data": {},
        })
        partner = self.env["res.partner"].create({"name": "Test Partner ORD_05"})
        so_count_start = self.env["sale.order"].search_count([])

        def _omni_create_order_from_input(store, input_record):
            del store
            if input_record.order_id:
                return input_record.order_id
            created_so = self.env["sale.order"].create({
                "partner_id": partner.id,
                "company_id": self.company.id,
            })
            input_record.order_id = created_so.id
            return created_so

        store_cls = type(self.store)
        with patch.object(store_cls, "_omni_create_order_from_input", _omni_create_order_from_input):
            # 1. First execution through perform_jobs
            self.perform_jobs(method_name="_omni_create_order_from_input")
            self.assertEqual(record.state, "done")
            self.assertTrue(record.order_id)
            first_order = record.order_id
            self.assertEqual(self.env["sale.order"].search_count([]), so_count_start + 1)

            # 2. Re-execution of the same job via Job.load(...).perform()
            replay_res = Job.load(self.env, record.job_uuid).perform()
            self.assertEqual(replay_res, first_order)
            self.assertEqual(self.env["sale.order"].search_count([]), so_count_start + 1)

            # 3. Action retry skips already-done records without enqueueing another job
            retry_job = record.action_retry()
            self.assertFalse(retry_job)
            self.assertEqual(record.order_id, first_order)
            self.assertEqual(self.env["sale.order"].search_count([]), so_count_start + 1)

    def test_06_context_omni_skip_create_order(self):
        """Context omni_skip_create_order suppresses job creation."""
        record = self.store.with_context(omni_skip_create_order=True)._omni_create_input_record({
            "id": "ORD_06", "data": {},
        })
        self.assertEqual(record.name, "ORD_06")
        self.assertFalse(record.job_uuid)
        self.assertEqual(record.state, "draft")
        self.assertFalse(record.last_error)

        jobs = self.env["queue.job"].sudo().search([
            ("identity_key", "=", f"omni-create-order-{record.id}"),
        ])
        self.assertFalse(jobs)

        process_res = record.with_context(omni_skip_create_order=True).process()
        self.assertFalse(process_res)
        self.assertFalse(record.job_uuid)
        self.assertEqual(record.state, "draft")

    def test_07_duplicate_store_name_returns_existing_record(self):
        """Creating an input record with same store and name returns existing unchanged."""
        first = self.store._omni_create_input_record({"id": "ORD_07", "data": {"step": 1}})
        second = self.store._omni_create_input_record({"id": "ORD_07", "data": {"step": 2}})

        self.assertEqual(first.id, second.id)
        records = self.env["omni.input.record"].search([
            ("store_id", "=", self.store.id),
            ("name", "=", "ORD_07"),
        ])
        self.assertEqual(len(records), 1)

    def test_08_concurrent_creation_race_converts_to_retryable_job_error(self):
        """Two concurrent transactions creating the same order code trigger UniqueViolation,
        which _omni_create_input_record transforms into RetryableJobError."""
        # pylint: disable=too-many-locals,too-many-statements
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store_rec = create_store_without_default_products(setup_env, {
            "name": "Store Input Race Test",
            "channel": "none",
            "company_id": self.company.id,
        })
        setup_cr.commit()
        store_id = store_rec.id

        def cleanup_committed_records():
            clean_cr = self.registry.cursor()
            clean_env = self.env(cr=clean_cr)
            clean_store = clean_env["omni.store"].browse(store_id)
            if clean_store.exists():
                clean_env["omni.input.record"].search([("store_id", "=", store_id)]).unlink()
                clean_store.unlink()
            clean_cr.commit()
            clean_cr.close()

        self.addCleanup(cleanup_committed_records)

        cr_a = self.registry.cursor()
        self.addCleanup(cr_a.close)
        cr_b = self.registry.cursor()
        self.addCleanup(cr_b.close)

        env_a = self.env(cr=cr_a)
        env_b = self.env(cr=cr_b)
        store_a = env_a["omni.store"].browse(store_id)
        store_b = env_b["omni.store"].browse(store_id)

        # 1. Cursor A creates input record and flushes to table, but cr_a remains uncommitted
        rec_a = store_a.with_context(omni_skip_create_order=True)._omni_create_input_record({
            "id": "ORD_RACE_CONCURRENT",
            "data": {"v": 1},
        })
        self.assertTrue(rec_a)
        env_a.flush_all()

        # 2. Worker B will run _omni_create_input_record for same (store_id, name).
        # It will block on the unique index insertion until cr_a commits.
        thread_result = {"exception": None, "query_ok": False}
        b_reached_create = threading.Event()
        input_record_cls = self.env["omni.input.record"].__class__
        orig_create = input_record_cls.create

        def wrapped_create(self_model, vals_list):
            if threading.current_thread() is thread:
                b_reached_create.set()
            return orig_create(self_model, vals_list)

        def worker_b():
            try:
                with mute_logger("odoo.sql_db"):
                    store_b.with_context(
                        omni_skip_create_order=True,
                        job_uuid="test-input-race-uuid",
                    )._omni_create_input_record({
                        "id": "ORD_RACE_CONCURRENT",
                        "data": {"v": 2},
                    })
            except Exception as ex:  # pylint: disable=broad-exception-caught
                thread_result["exception"] = ex
                # Verify transaction B is still usable after savepoint rollback
                try:
                    env_b.cr.execute("SELECT 1")
                    thread_result["query_ok"] = True
                except Exception:  # pylint: disable=broad-exception-caught
                    thread_result["query_ok"] = False

        with patch.object(input_record_cls, "create", wrapped_create):
            with patch.object(Registry, "_lock", DummyRLock()):
                thread = threading.Thread(target=worker_b)
                thread.start()

                self.assertTrue(
                    b_reached_create.wait(timeout=10),
                    "Thread B did not reach record creation",
                )

                # Commit cr_a, which releases the lock and raises UniqueViolation on B
                cr_a.commit()
                thread.join(timeout=10)

        self.assertFalse(thread.is_alive(), "Thread B timed out or hung on lock")
        self.assertIsInstance(
            thread_result["exception"],
            RetryableJobError,
            f"Expected RetryableJobError inside job, got {thread_result['exception']!r}",
        )
        self.assertTrue(thread_result["query_ok"], "Transaction B should remain usable")

        # Outside a job (no job_uuid), UniqueViolation on omni_input_record_store_name_uniq raises OmniError
        class UniqViolation(psycopg2.errors.UniqueViolation):
            """Simulated UniqueViolation for input record uniqueness."""

            @property
            def diag(self):
                """Return simulated diagnostic error record."""
                return type("Diag", (), {"constraint_name": "omni_input_record_store_name_uniq"})()

        uniq_error = UniqViolation("duplicate key violates omni_input_record_store_name_uniq")
        with patch.object(input_record_cls, "create", side_effect=uniq_error):
            with self.assertRaises(OmniError):
                self.store.with_context(omni_skip_create_order=True)._omni_create_input_record({
                    "id": "ORD_NO_JOB_RACE",
                    "data": {},
                })

        # Other UniqueViolation constraint errors must NOT be converted to RetryableJobError or OmniError
        class OtherUniqueViolation(psycopg2.errors.UniqueViolation):
            """Simulated UniqueViolation with custom constraint name."""

            @property
            def diag(self):
                """Simulated diagnostics object."""
                return type("Diag", (), {"constraint_name": "other_uniq_constraint"})()

        other_error = OtherUniqueViolation("duplicate key violates other_uniq_constraint")
        with patch.object(input_record_cls, "create", side_effect=other_error):
            with self.assertRaises(psycopg2.errors.UniqueViolation):
                self.store.with_context(omni_skip_create_order=True)._omni_create_input_record({
                    "id": "ORD_OTHER_ERROR",
                    "data": {},
                })

    def test_09_company_isolation(self):
        """Cross-company access is blocked for omni.input.record."""
        record = self.store.with_context(omni_skip_create_order=True)._omni_create_input_record({
            "id": "ORD_09", "data": {},
        })
        self.assert_company_isolated(record)

    def test_10_identity_key_format(self):
        """Job identity key matches omni-create-order-<record.id> format."""
        record = self.store._omni_create_input_record({"id": "ORD_10", "data": {}})
        job_record = self.env["queue.job"].sudo().search([("uuid", "=", record.job_uuid)])
        self.assertEqual(job_record.identity_key, f"omni-create-order-{record.id}")

    def test_11_job_uuid_protected_from_direct_write_and_create(self):
        """Writing or creating job_uuid directly always raises AccessError, even for False."""
        record = self.store.with_context(omni_skip_create_order=True)._omni_create_input_record({
            "id": "ORD_11", "data": {},
        })

        with self.assertRaises(AccessError):
            record.with_user(self.user_a).write({"job_uuid": "tampered_uuid"})

        with self.assertRaises(AccessError):
            record.with_user(self.user_a).with_context(omni_internal_job_link=True).write({
                "job_uuid": "tampered_uuid",
            })

        with self.assertRaises(AccessError):
            record.with_user(self.user_a).write({"job_uuid": False})

        with self.assertRaises(AccessError):
            record.with_user(self.manager_a).write({"job_uuid": "mgr_tampered"})

        with self.assertRaises(AccessError):
            self.env["omni.input.record"].with_user(self.user_a).create({
                "store_id": self.store.id,
                "name": "ORD_11_TAMPERED",
                "job_uuid": "created_uuid",
            })

        with self.assertRaises(AccessError):
            self.env["omni.input.record"].with_user(self.user_a).with_context(
                default_job_uuid="default_tampered"
            ).create({
                "store_id": self.store.id,
                "name": "ORD_11_DEF_1",
            })

        with self.assertRaises(AccessError):
            self.env["omni.input.record"].with_user(self.user_a).with_context(
                default_job_uuid=False
            ).create({
                "store_id": self.store.id,
                "name": "ORD_11_DEF_2",
            })

    def test_staff_cannot_change_channel_order_data(self):
        """Staff calls cannot replace what the channel sent; managers still can."""
        record = self.env["omni.input.record"].create({
            "store_id": self.store.id, "name": "ORD_LOCKED", "raw_data": {"total": 100}, "update_required": False,
        })
        other_store = create_store_without_default_products(self.env, {
            "name": "Other Store", "channel": "none", "company_id": self.company.id,
        })
        order = self.env["sale.order"].create({
            "partner_id": self.user_a.partner_id.id, "company_id": self.company.id,
        })
        self.env.flush_all()
        for vals in (
            {"raw_data": {"total": 1}},
            {"order_id": order.id},
            {"skipped": True},
            {"name": "ORD_RENAMED"},
            {"store_id": other_store.id},
            {"update_required": False},
        ):
            with self.subTest(vals=vals), self.assertRaises(AccessError), self.env.cr.savepoint():
                record.with_user(self.user_a).write(vals)
        self.assertEqual(record.raw_data, {"total": 100})

        record.with_user(self.user_a).write({"update_required": True, "skip_reason": "Asked the shop"})
        self.assertTrue(record.update_required)
        record.with_user(self.manager_a).write({"skipped": True})
        self.assertEqual(record.state, "skipped")

    def test_staff_cannot_create_forged_channel_order_data(self):
        """Creating a record, directly or through context defaults, cannot carry order data either."""
        order = self.env["sale.order"].create({
            "partner_id": self.user_a.partner_id.id, "company_id": self.company.id,
        })
        self.env.flush_all()
        inputs = self.env["omni.input.record"].with_user(self.user_a)
        for vals in (
            {"raw_data": {"total": 1}}, {"order_id": order.id}, {"skipped": True}, {"update_required": False},
        ):
            context = {f"default_{field}": value for field, value in vals.items()}
            with self.subTest(vals=vals), self.assertRaises(AccessError), self.env.cr.savepoint():
                inputs.create({"store_id": self.store.id, "name": "ORD_FORGED", **vals})
            with self.subTest(context=context), self.assertRaises(AccessError), self.env.cr.savepoint():
                inputs.with_context(**context).create({"store_id": self.store.id, "name": "ORD_FORGED"})

    def test_staff_form_locks_import_decisions(self):
        """Staff see the skip switch read-only; managers can still change it."""
        for user, locked in ((self.user_a, True), (self.manager_a, False)):
            with self.subTest(user=user.login):
                form = etree.fromstring(
                    self.env["omni.input.record"].with_user(user).get_view(view_type="form")["arch"])
                nodes = form.xpath("//field[@name='skipped']")
                self.assertEqual(len(nodes), 1)
                self.assertEqual(bool(nodes[0].get("readonly")), locked)

    def test_12_mismatched_or_foreign_job_uuid_ignored_in_state(self):
        """Job from another company or mismatched signature does not affect state or last_error."""
        record = self.store.with_context(omni_skip_create_order=True)._omni_create_input_record({
            "id": "ORD_12", "data": {},
        })

        foreign_store = self.env["omni.store"].create({
            "name": "Store B",
            "channel": "none",
            "company_id": self.company_b.id,
        })
        foreign_job = foreign_store.with_delay(
            channel="root.none",
            identity_key=f"foreign-job-{record.id}",
        )._omni_create_order_from_input(record)
        foreign_job_rec = foreign_job.db_record()
        foreign_job_rec.write({
            "state": "failed",
            "exc_message": "Foreign store job failed",
        })

        # Test helper _omni_link_job sets job_uuid on record
        record._omni_link_job(foreign_job_rec)
        self.assertEqual(record.job_uuid, foreign_job_rec.uuid)

        # Because the job belongs to foreign store / company B, record state ignores it
        self.assertNotEqual(record.state, "failed")
        self.assertEqual(record.state, "draft")
        self.assertFalse(record.last_error)

    def test_13_skipped_record_state(self):
        """Skipped record displays skipped state and skip_reason."""
        record = self.store.with_context(omni_skip_create_order=True)._omni_create_input_record({
            "id": "ORD_13", "data": {},
        })
        record.write({
            "skipped": True,
            "skip_reason": "Order cutoff reached before import",
        })

        self.assertEqual(record.state, "skipped")
        self.assertFalse(record.last_error)
        self.assertEqual(record.skip_reason, "Order cutoff reached before import")

    def test_14_to_dict_helper(self):
        """_to_dict() returns parsed dictionary from raw_data."""
        record = self.store.with_context(omni_skip_create_order=True)._omni_create_input_record({
            "id": "ORD_14",
            "data": {"order_sn": "ORD_14", "amount": 100.0},
        })
        self.assertEqual(record._to_dict(), {"order_sn": "ORD_14", "amount": 100.0})

    def test_15_autovacuum_purges_old_raw_data_with_order_only(self):
        """GitHub #233: autovacuum clears raw_data only on ordered records older than retention."""
        partner = self.env["res.partner"].create({"name": "GC Buyer"})
        order = self.env["sale.order"].create({"partner_id": partner.id, "company_id": self.store.company_id.id})
        old_ordered = self.env["omni.input.record"].create({
            "store_id": self.store.id,
            "name": "ORD_15_OLD_DONE",
            "order_id": order.id,
            "raw_data": {"buyer": "Alice", "phone": "0900000001"},
        })
        old_unlinked = self.env["omni.input.record"].create({
            "store_id": self.store.id,
            "name": "ORD_15_OLD_OPEN",
            "raw_data": {"buyer": "Bob"},
        })
        recent_ordered = self.env["omni.input.record"].create({
            "store_id": self.store.id,
            "name": "ORD_15_RECENT",
            "order_id": order.id,
            "raw_data": {"buyer": "Carol"},
        })
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE omni_input_record SET write_date = NOW() AT TIME ZONE 'UTC' - INTERVAL '100 days' "
            "WHERE id IN %s",
            ((old_ordered.id, old_unlinked.id),),
        )
        self.env.invalidate_all()
        self.env["omni.input.record"]._gc_old_raw_data()
        self.assertFalse(old_ordered.raw_data)
        self.assertEqual(old_ordered.order_id, order)
        self.assertEqual(old_unlinked.raw_data, {"buyer": "Bob"})
        self.assertEqual(recent_ordered.raw_data, {"buyer": "Carol"})

    def test_16_autovacuum_purges_old_done_and_stopped_import_runs(self):
        """GitHub #233: autovacuum removes both done and stopped import runs past retention, keeping running."""
        run_model = self.env["omni.import.run"].sudo()
        old_done = run_model.create({"store_id": self.store.id, "state": "done"})
        old_stopped = run_model.create({"store_id": self.store.id, "state": "stopped"})
        old_running = run_model.create({"store_id": self.store.id, "state": "running"})
        recent_done = run_model.create({"store_id": self.store.id, "state": "done"})
        self.env.cr.execute(
            "UPDATE omni_import_run SET ended_at = NOW() AT TIME ZONE 'UTC' - INTERVAL '45 days', "
            "write_date = NOW() AT TIME ZONE 'UTC' - INTERVAL '45 days' WHERE id IN %s",
            ((old_done.id, old_stopped.id, old_running.id),),
        )
        self.env.invalidate_all()
        run_model._gc_stopped_import_runs()
        self.assertFalse(old_done.exists())
        self.assertFalse(old_stopped.exists())
        self.assertTrue(old_running.exists())
        self.assertTrue(recent_done.exists())
