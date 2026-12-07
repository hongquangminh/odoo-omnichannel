# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member
"""Tests for omni.store model, security rules, alerts, and checkpoint management."""
from datetime import datetime
import threading
from unittest.mock import patch
import psycopg2.errors
import requests

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.orm.registry import Registry
from odoo.tests.common import DummyRLock, tagged
from odoo.tools import mute_logger

from ..exceptions import OmniError, RetryableJobError
from .common import OmniCase, create_store_without_default_products


@tagged("post_install", "-at_install")
class TestOmniStore(OmniCase):
    """Test omni.store model, security rules, alerts, and checkpoint writes."""

    def test_01_store_creation_and_computed_fields(self):
        """Store creates successfully with correct default and computed fields."""
        self.assertEqual(self.store.name, "Test Store A")
        self.assertEqual(self.store.channel, "none")
        self.assertEqual(self.store.state, "active")
        self.assertTrue(self.store.is_active)
        self.assertTrue(self.store.auto_create_products)
        self.assertEqual(self.store.company_id, self.company)

        # Inactive state computation
        self.store.state = "draft"
        self.assertFalse(self.store.is_active)
        self.store.state = "inactive"
        self.assertFalse(self.store.is_active)
        self.store.state = "active"
        self.assertTrue(self.store.is_active)

    def test_02_store_company_isolation(self):
        """Cross-company access is blocked for omni.store."""
        self.assert_company_isolated(self.store)

    def test_03_warehouse_check_company(self):
        """Assigning a warehouse from another company is blocked by check_company."""
        warehouse_a = self.env["stock.warehouse"].search(
            [("company_id", "=", self.company.id)],
            limit=1,
        )
        if not warehouse_a:
            warehouse_a = self.env["stock.warehouse"].create({
                "name": "Warehouse A",
                "code": "WHA",
                "company_id": self.company.id,
            })

        store_b = self.env["omni.store"].create({
            "name": "Store Company B",
            "channel": "none",
            "state": "active",
            "company_id": self.company_b.id,
        })

        with self.assertRaises((UserError, ValidationError)):
            store_b.warehouse_id = warehouse_a

    def test_04_user_cannot_edit_store_manager_can(self):
        """Normal user cannot edit store; manager can."""
        store_user = self.store.with_user(self.user_a)
        with self.assertRaises(AccessError):
            store_user.write({"name": "Modified by User"})

        store_mgr = self.store.with_user(self.manager_a)
        store_mgr.write({"name": "Modified by Manager"})
        self.assertEqual(self.store.name, "Modified by Manager")

    def test_user_can_only_read_order_state_manager_keeps_crud(self):
        """Import users read workflow configuration; only managers can change it."""
        vals = {"store_id": self.store.id, "code": "ACL", "name": "ACL state"}
        state = self.env["omni.order.state"].with_user(self.manager_a).create(vals)
        user_state = state.with_user(self.user_a)
        self.assertEqual(user_state.read(["code"])[0]["code"], "ACL")
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            self.env["omni.order.state"].with_user(self.user_a).create(dict(vals, code="DENIED"))
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            user_state.write({"name": "Denied"})
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            user_state.unlink()
        state.write({"name": "Manager edit"})
        self.assertEqual(state.name, "Manager edit")
        state.unlink()
        self.assertFalse(state.exists())

    def test_user_keeps_import_data_create_write_but_cannot_unlink(self):
        """Jobs retain create/read/write on inputs/mappings, managers retain deletion."""
        records = [
            self.env["omni.input.record"].with_user(self.user_a).create({
                "store_id": self.store.id, "name": "ACL input", "raw_data": {"order_sn": "ACL"},
            }),
            self.env["omni.external.mapping"].with_user(self.user_a).create({
                "store_id": self.store.id, "res_model": "res.partner", "res_id": self.user_a.partner_id.id,
                "code": "ACL", "name": "ACL mapping",
            }),
        ]
        for record in records:
            with self.subTest(model=record._name):
                record.write({"name": "Updated by import job"})
                self.assertEqual(record.read(["name"])[0]["name"], "Updated by import job")
                with self.assertRaises(AccessError), self.env.cr.savepoint():
                    record.unlink()
                record.with_user(self.manager_a).unlink()
                self.assertFalse(record.exists())

    def test_05_omni_alert_deduplication_and_recreation(self):
        """_omni_alert creates one open activity per key; allows recreation after completion."""
        self.store.alert_user_ids = self.user_a

        # 1. First alert creates activity
        act1 = self.store._omni_alert("Alert Summary", "Alert Note", key="order_sync_stalled")
        self.assertTrue(act1)
        self.assertEqual(act1.summary, "Alert Summary")
        self.assertIn("Alert Note", act1.note)
        self.assertEqual(act1.user_id, self.user_a)
        self.assertIn(act1, self.store.activity_ids)

        # 2. Second alert with same key returns None / creates no duplicate
        act2 = self.store._omni_alert("Alert Summary 2", "Alert Note 2", key="order_sync_stalled")
        self.assertFalse(act2)
        active_alerts = self.store.activity_ids.filtered(lambda a: a.omni_alert_key == "order_sync_stalled")
        self.assertEqual(len(active_alerts), 1)

        # 3. Mark the activity as done
        act1.action_done()
        self.assertFalse(self.store.activity_ids.filtered(lambda a: a.omni_alert_key == "order_sync_stalled"))

        # 4. New alert with same key is now permitted
        act3 = self.store._omni_alert("Alert Summary 3", "Alert Note 3", key="order_sync_stalled")
        self.assertTrue(act3)
        self.assertEqual(act3.summary, "Alert Summary 3")
        self.assertNotEqual(act3.id, act1.id)

    def test_feedback_allows_rescheduling_same_alert_in_one_transaction(self):
        """A replacement can use the same key immediately after the first activity closes."""
        key = "rescheduled_alert"
        activity = self.store.activity_schedule("mail.mail_activity_data_todo", omni_alert_key=key)
        self.env.flush_all()

        activity.action_feedback()
        replacement = self.store.activity_schedule("mail.mail_activity_data_todo", omni_alert_key=key)
        self.env.flush_all()

        self.assertFalse(activity.active)
        self.assertTrue(replacement.active)

    def test_alert_skips_archived_owners_and_uses_running_user(self):
        """Archived alert owners and salespeople cannot receive an open reminder."""
        self.store.write({"alert_user_ids": self.user_a.ids, "user_id": self.manager_a.id})
        self.user_a.active = False
        self.assertEqual(self.store._omni_alert_user("archived"), self.manager_a)
        self.manager_a.active = False
        self.assertEqual(self.store._omni_alert_user("archived"), self.env.user)
        activity = self.store._omni_alert("Owner fallback", "Needs attention", "archived")
        self.assertEqual(activity.user_id, self.env.user)

    def test_05b_omni_alert_user_access(self):
        """Same-company read-only user creates alerts; foreign company user is blocked."""
        # Same company user with read-only store access can create an alert
        act_user_a = self.store.with_user(self.user_a)._omni_alert(
            "User A Alert", "Created by user A", key="user_a_key"
        )
        self.assertTrue(act_user_a)
        self.assertIn(act_user_a, self.store.activity_ids)

        # Foreign company user calling _omni_alert gets AccessError
        with self.assertRaises(AccessError):
            self.store.with_user(self.user_b)._omni_alert(
                "User B Alert", "Created by user B", key="user_b_key"
            )

    def test_05c_fake_adapter_shared_orders(self):
        """Orders appended to fake_adapter are accessible to adapters resolved by store."""
        self.fake_adapter.orders.append({"code": "ORDER_SHARED_1", "order_sn": "ORDER_SHARED_1"})
        resolved_adapter = self.store._omni_get_adapter()
        found = resolved_adapter.receive_order("ORDER_SHARED_1")
        self.assertEqual(found, {"code": "ORDER_SHARED_1", "order_sn": "ORDER_SHARED_1"})

    def test_05d_concurrent_alert_deduplication(self):
        """Concurrent overlapping transactions attempting same alert key produce exactly one activity."""
        # pylint: disable=too-many-locals,too-many-statements
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store_rec = create_store_without_default_products(setup_env, {
            "name": "Store Concurrency Test",
            "channel": "none",
            "company_id": self.company.id,
        })
        store_rec.message_subscribe(partner_ids=[setup_env.user.partner_id.id])
        setup_cr.commit()
        store_id = store_rec.id

        def cleanup_committed_store():
            clean_cr = self.registry.cursor()
            clean_env = self.env(cr=clean_cr)
            clean_store = clean_env["omni.store"].browse(store_id)
            if clean_store.exists():
                clean_env["mail.activity"].search([
                    ("res_model", "=", "omni.store"),
                    ("res_id", "=", store_id),
                ]).unlink()
                clean_store.unlink()
            clean_cr.commit()
            clean_cr.close()

        self.addCleanup(cleanup_committed_store)

        cr_a = self.registry.cursor()
        self.addCleanup(cr_a.close)
        cr_b = self.registry.cursor()
        self.addCleanup(cr_b.close)

        env_a = self.env(cr=cr_a)
        env_b = self.env(cr=cr_b)
        store_a = env_a["omni.store"].browse(store_id)
        store_b = env_b["omni.store"].browse(store_id)

        # 1. Cursor A calls _omni_alert, inserting but leaving cr_a uncommitted
        act_a = store_a._omni_alert("Alert A", "Note A", key="thread_race_key")
        self.assertTrue(act_a)

        # 2. Deterministic synchronization: Thread B signals once it passes the absence
        #    check and reaches activity_schedule.
        thread_result = {"act_b": "not_run", "exception": None, "query_ok": False}
        b_reached_create = threading.Event()
        store_cls = self.env["omni.store"].__class__
        orig_activity_schedule = store_cls.activity_schedule

        def wrapped_activity_schedule(record, *args, **kwargs):
            if threading.current_thread() is thread:
                b_reached_create.set()
            return orig_activity_schedule(record, *args, **kwargs)

        def worker_b():
            try:
                with mute_logger("odoo.sql_db"):
                    act_b = store_b._omni_alert("Alert B", "Note B", key="thread_race_key")
                thread_result["act_b"] = act_b
                # Verify transaction B is still usable after conflict resolution
                env_b.cr.execute("SELECT 1")
                thread_result["query_ok"] = True
                cr_b.commit()
            except Exception as ex:  # pylint: disable=broad-exception-caught
                thread_result["exception"] = ex

        with patch.object(store_cls, "activity_schedule", wrapped_activity_schedule):
            with patch.object(Registry, "_lock", DummyRLock()):
                thread = threading.Thread(target=worker_b)
                thread.start()

                # Deterministically wait for thread B to pass absence check and enter create
                self.assertTrue(
                    b_reached_create.wait(timeout=10),
                    "Thread B did not reach activity creation",
                )

                # 3. Main thread commits cursor A, unblocking thread B
                cr_a.commit()
                thread.join(timeout=10)

        self.assertFalse(thread.is_alive(), "Thread B timed out or hung on lock")

        # 4. Verify thread B entered creation, returned None via conflict handler, and kept transaction valid
        self.assertTrue(b_reached_create.is_set(), "Thread B never reached activity creation")
        self.assertIsNone(
            thread_result["exception"],
            f"Thread B raised exception: {thread_result['exception']}",
        )
        self.assertIsNone(thread_result["act_b"])
        self.assertTrue(thread_result["query_ok"])

        # 5. Exactly one open activity exists across both
        verify_cr = self.registry.cursor()
        self.addCleanup(verify_cr.close)
        verify_env = self.env(cr=verify_cr)
        open_acts = verify_env["mail.activity"].search([
            ("res_model", "=", "omni.store"),
            ("res_id", "=", store_id),
            ("omni_alert_key", "=", "thread_race_key"),
            ("active", "=", True),
        ])
        self.assertEqual(len(open_acts), 1)
        self.assertEqual(open_acts.id, act_a.id)

        # 6. Mark done and verify new alert with same key is permitted
        open_acts.action_done()
        verify_cr.commit()

        act3 = store_a._omni_alert("Alert A2", "Note A2", key="thread_race_key")
        self.assertTrue(act3)
        self.assertNotEqual(act3.id, open_acts.id)
        cr_a.commit()

    def test_05e_unrelated_unique_violation_propagates(self):
        """Unrelated unique constraint violation in transaction propagates out of _omni_alert."""
        # Stage an unflushed write violating an unrelated unique constraint (product_tag_name_uniq)
        savepoint = self.env.cr.savepoint(flush=False)
        try:
            self.env["product.tag"].create({"name": "OmniTag1"})
            self.env.flush_all()
            tag2 = self.env["product.tag"].create({"name": "OmniTag2"})
            self.env.flush_all()
            tag2.name = "OmniTag1"  # in-memory modification pending flush
            caught_ex = None
            try:
                with mute_logger("odoo.sql_db"):
                    self.store._omni_alert("Alert Unrelated", "Note", key="unrelated_key")
            except psycopg2.errors.UniqueViolation as ex:
                caught_ex = ex
            self.assertIsNotNone(caught_ex, "Expected UniqueViolation was not raised")
            self.assertEqual(caught_ex.diag.constraint_name, "product_tag_name_uniq")
        finally:
            savepoint.close(rollback=True)
            self.env.invalidate_all()

    def test_06_checkpoint_write_security(self):
        """_omni_write_checkpoint enforces company access and field whitelisting."""
        now = datetime(2026, 11, 4, 10, 0, 0)

        # 1. User from company B cannot write checkpoint on company A store
        store_user_b = self.store.with_user(self.user_b)
        with self.assertRaises(AccessError):
            store_user_b._omni_write_checkpoint({"last_receive_orders_datetime": now})

        # 2. User from company A cannot write fields outside whitelist
        store_user_a = self.store.with_user(self.user_a)
        with self.assertRaises(AccessError):
            store_user_a._omni_write_checkpoint({"name": "Hacked Name"})

        # 3. User from company A can write whitelisted fields
        store_user_a._omni_write_checkpoint({
            "last_receive_orders_datetime": now,
            "last_order_sync_datetime": now,
        })
        self.assertEqual(self.store.last_receive_orders_datetime, now)
        self.assertEqual(self.store.last_order_sync_datetime, now)

    def test_07_reraise_if_transient(self):
        """_omni_reraise_if_transient maps network errors to RetryableJobError only inside a queue job."""
        # 1. Inside job context: requests.Timeout / ConnectionError raise RetryableJobError
        job_store = self.store.with_context(job_uuid="test-uuid")
        with self.assertRaises(RetryableJobError):
            job_store._omni_reraise_if_transient(requests.Timeout("Connection timed out"))

        with self.assertRaises(RetryableJobError):
            job_store._omni_reraise_if_transient(requests.ConnectionError("Connection refused"))

        # 2. Outside job context: requests.Timeout / ConnectionError are re-raised unchanged
        with self.assertRaises(requests.Timeout):
            self.store._omni_reraise_if_transient(requests.Timeout("Connection timed out"))

        with self.assertRaises(requests.ConnectionError):
            self.store._omni_reraise_if_transient(requests.ConnectionError("Connection refused"))

        # 3. RetryableJobError is passed through
        with self.assertRaises(RetryableJobError):
            self.store._omni_reraise_if_transient(RetryableJobError("Queue retry"))

        # 4. UserError / other errors are ignored (not raised)
        result = self.store._omni_reraise_if_transient(UserError("Business error"))
        self.assertIsNone(result)

    def test_08_omni_get_lang(self):
        """_omni_get_lang returns store lang_id or falls back to active lang."""
        en_lang = self.env["res.lang"].search([("code", "=", "en_US")], limit=1)
        if en_lang:
            self.store.lang_id = en_lang
            self.assertEqual(self.store._omni_get_lang(), en_lang)

        self.store.lang_id = False
        fallback_lang = self.store._omni_get_lang()
        self.assertTrue(fallback_lang)
        self.assertTrue(fallback_lang.active)

    def test_09_adapter_channel_none_raises(self):
        """_omni_adapter_class raises OmniError for channel 'none'."""
        self.fake_adapter_patcher.stop()
        try:
            with self.assertRaises(OmniError):
                self.store._omni_adapter_class()
        finally:
            self.fake_adapter_patcher.start()

    def test_10_action_activate_and_deactivate(self):
        """action_omni_activate / action_omni_deactivate allow managers to transition store state,
        while plain group_omni_user gets AccessError.
        """
        self.store.state = 'draft'
        # Manager can activate
        self.store.with_user(self.manager_a).action_omni_activate()
        self.assertEqual(self.store.state, 'active')

        # Manager can deactivate
        self.store.with_user(self.manager_a).action_omni_deactivate()
        self.assertEqual(self.store.state, 'inactive')

        # Plain user gets AccessError
        with self.assertRaises(AccessError):
            self.store.with_user(self.user_a).action_omni_activate()
        with self.assertRaises(AccessError):
            self.store.with_user(self.user_a).action_omni_deactivate()
