# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access
"""Tests for omni.store model, security rules, alerts, and checkpoint management."""
from datetime import datetime
import requests

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests.common import tagged

from ..exceptions import OmniError, RetryableJobError
from .common import OmniCase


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
        """Concurrent transactions attempting same alert key produce exactly one open activity."""
        # pylint: disable=too-many-locals
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        store_rec = setup_env["omni.store"].create({
            "name": "Store Concurrency Test",
            "channel": "none",
            "company_id": self.company.id,
        })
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

        cr1 = self.registry.cursor()
        self.addCleanup(cr1.close)
        cr2 = self.registry.cursor()
        self.addCleanup(cr2.close)

        env1 = self.env(cr=cr1)
        env2 = self.env(cr=cr2)
        s1 = env1["omni.store"].browse(store_id)
        s2 = env2["omni.store"].browse(store_id)

        act1 = s1._omni_alert("Alert T1", "Note T1", key="concurrent_key")
        cr1.commit()

        act2 = s2._omni_alert("Alert T2", "Note T2", key="concurrent_key")
        cr2.commit()

        # Exactly one activity was created across both transactions
        verify_cr = self.registry.cursor()
        self.addCleanup(verify_cr.close)
        verify_env = self.env(cr=verify_cr)
        open_acts = verify_env["mail.activity"].search([
            ("res_model", "=", "omni.store"),
            ("res_id", "=", store_id),
            ("omni_alert_key", "=", "concurrent_key"),
            ("active", "=", True),
        ])
        self.assertEqual(len(open_acts), 1)
        self.assertTrue(act1)
        self.assertIsNone(act2)

        # Mark done and verify new alert with same key is permitted
        open_acts.action_done()
        verify_cr.commit()

        act3 = s1._omni_alert("Alert T3", "Note T3", key="concurrent_key")
        self.assertTrue(act3)
        self.assertNotEqual(act3.id, open_acts.id)
        cr1.commit()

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
        """_omni_reraise_if_transient maps transient network errors to RetryableJobError."""
        # 1. requests.Timeout raises RetryableJobError
        with self.assertRaises(RetryableJobError):
            self.store._omni_reraise_if_transient(requests.Timeout("Connection timed out"))

        # 2. requests.ConnectionError raises RetryableJobError
        with self.assertRaises(RetryableJobError):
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
