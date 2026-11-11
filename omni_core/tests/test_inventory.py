# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,too-many-lines,too-many-public-methods
"""Tests covering inventory export, stock locations, chunking, and cron lifecycle."""
import hashlib
import requests

from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module
from odoo.exceptions import AccessError
from odoo.fields import Command
from odoo.tests.common import tagged

from ..exceptions import OmniError, RetryableJobError
from .common import FakeOmniAdapter, OmniCase


@tagged("post_install", "-at_install")
class TestInventory(OmniCase):
    """Test suite for inventory export and stock locations."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Find an internal stock location for cls.company
        cls.stock_location = cls.env["stock.location"].search([
            ("usage", "=", "internal"),
            ("company_id", "in", [cls.company.id, False]),
        ], limit=1)
        if not cls.stock_location:
            cls.stock_location = cls.env["stock.location"].create({
                "name": "Internal Stock Location A",
                "usage": "internal",
                "company_id": cls.company.id,
            })

    def _create_product(self, name, is_storable=True, default_code=None):
        """Helper creating product.product for inventory tests."""
        return self.env["product.product"].create({
            "name": name,
            "is_storable": is_storable,
            "default_code": default_code,
            "company_id": self.company.id,
        })

    def _create_store_location(self, store, external_id="default", name="Default Location", stock_locations=None):
        """Helper creating omni.store.location for store."""
        stock_locs = stock_locations if stock_locations is not None else self.stock_location
        return self.env["omni.store.location"].create({
            "store_id": store.id,
            "external_location_id": external_id,
            "name": name,
            "location_ids": [Command.set(stock_locs.ids)],
        })

    def _update_stock_qty(self, product, location, qty):
        """Set stock quantity for product in location."""
        self.env["stock.quant"]._update_available_quantity(product, location, qty)

    # 1. Default qty field & switching
    def test_default_qty_field_and_change(self):
        """Verify default synchronise field is free_qty and can switch to available or virtual."""
        self.assertEqual(self.store.inventory_qty_field, "free_qty")
        self.store.write({"inventory_qty_field": "qty_available"})
        self.assertEqual(self.store.inventory_qty_field, "qty_available")
        self.store.write({"inventory_qty_field": "virtual_available"})
        self.assertEqual(self.store.inventory_qty_field, "virtual_available")

    # 2. Cron creation, lifecycle, and access guards
    def test_cron_creation_and_guard(self):
        """Verify inventory cron lifecycle, name sync, and security guards."""
        cron = self.store.inventory_cron_id
        self.assertTrue(cron)
        self.assertFalse(cron.active)
        self.assertFalse(self.store.inventory_export_enabled)

        # Toggle inventory_export_enabled updates cron.active
        self.store.write({"inventory_export_enabled": True})
        self.assertTrue(cron.active)
        self.assertTrue(self.store.inventory_export_enabled)

        self.store.write({"inventory_export_enabled": False})
        self.assertFalse(cron.active)
        self.assertFalse(self.store.inventory_export_enabled)

        # Name update syncs cron name
        self.store.write({"name": "Renamed Store"})
        self.assertEqual(cron.name, "Omnichannel Store Renamed Store: Export Inventory")

        # Inactive export: cron does not trigger export
        self.store.write({"inventory_export_enabled": False})
        res = self.store._omni_export_inventory_cron()
        self.assertFalse(res)

        # Direct set/write of inventory_cron_id blocked
        foreign_cron = self.env["ir.cron"].sudo().create({
            "name": "Foreign Inventory Cron",
            "model_id": self.env["ir.model"]._get_id("omni.store"),
            "interval_number": 1,
            "interval_type": "hours",
            "code": "pass",
            "user_id": self.env.ref("base.user_root").id,
        })
        with self.assertRaises(AccessError):
            self.env["omni.store"].with_user(self.manager_a).create({
                "name": "Exploit Store",
                "channel": "none",
                "state": "active",
                "company_id": self.company.id,
                "inventory_cron_id": foreign_cron.id,
            })
        with self.assertRaises(AccessError):
            self.store.with_user(self.manager_a).write({
                "inventory_cron_id": foreign_cron.id,
            })

        # Context default is blocked
        with self.assertRaises(AccessError):
            self.env["omni.store"].with_user(self.manager_a).with_context(
                default_inventory_cron_id=foreign_cron.id
            ).create({
                "name": "Context Default Exploit Store",
                "channel": "none",
                "state": "active",
                "company_id": self.company.id,
            })

        # Saved ir.default is ignored
        self.env["ir.default"].with_user(self.manager_a).set(
            "omni.store", "inventory_cron_id", foreign_cron.id, user_id=True
        )
        created_store = self.env["omni.store"].with_user(self.manager_a).create({
            "name": "IrDefault Store",
            "channel": "none",
            "state": "active",
            "company_id": self.company.id,
        })
        self.assertNotEqual(created_store.inventory_cron_id, foreign_cron)

        # Store deletion unlinks linked cron
        linked_cron_id = created_store.inventory_cron_id.id
        created_store.unlink()
        self.assertFalse(self.env["ir.cron"].sudo().browse(linked_cron_id).exists())

    # 3. Non-storable or unmapped products are skipped
    def test_non_storable_or_unmapped_products_skipped(self):
        """Verify only storable mapped products are included in exported inventory."""
        self._create_store_location(self.store, "default", "Default Loc")

        prod_storable_mapped = self._create_product("Storable Mapped", is_storable=True)
        prod_storable_mapped._omni_create_mapping(self.store, code="SM-01")
        self._update_stock_qty(prod_storable_mapped, self.stock_location, 10)

        prod_storable_unmapped = self._create_product("Storable Unmapped", is_storable=True)
        self._update_stock_qty(prod_storable_unmapped, self.stock_location, 20)

        prod_consu_mapped = self._create_product("Consumable Mapped", is_storable=False)
        prod_consu_mapped._omni_create_mapping(self.store, code="CM-01")

        self.store._omni_export_inventory()
        self.perform_jobs()

        self.assertEqual(len(FakeOmniAdapter.shared_exported_inventory), 1)
        exported = FakeOmniAdapter.shared_exported_inventory[0]
        self.assertIn("SM-01", exported)
        self.assertNotIn("CM-01", exported)
        self.assertEqual(len(exported), 1)
        self.assertEqual(exported["SM-01"][0]["qty"], 10.0)
        self.assertEqual(exported["SM-01"][0]["external_location_id"], "default")

    # 4. No location mapping raises clear error
    def test_no_location_mapping_raises_error(self):
        """Calling export inventory without location mappings raises OmniError."""
        self.assertFalse(self.store.location_ids)
        prod = self._create_product("Prod", is_storable=True)
        prod._omni_create_mapping(self.store, code="P-01")

        with self.assertRaises(OmniError) as cm:
            self.store._omni_export_inventory()
        self.assertIn("location", str(cm.exception).lower())

    # 5. Quantity field configuration affects exported value
    def test_qty_field_affects_exported_quantity(self):
        """Export reflects the qty field selected on store (free_qty vs qty_available)."""
        self._create_store_location(self.store, "default", "Default Loc")
        prod = self._create_product("Prod Qty", is_storable=True)
        prod._omni_create_mapping(self.store, code="PQ-01")
        self._update_stock_qty(prod, self.stock_location, 50)

        # Simulate reservation of 10 items
        order = self.env["sale.order"].create({
            "partner_id": self.env["res.partner"].create({"name": "Test Partner"}).id,
            "company_id": self.company.id,
            "order_line": [Command.create({
                "product_id": prod.id,
                "product_uom_qty": 10,
            })],
        })
        order.action_confirm()

        # With free_qty: available minus reserved = 40
        self.store.write({"inventory_qty_field": "free_qty"})
        self.store._omni_export_inventory()
        self.perform_jobs()
        self.assertEqual(FakeOmniAdapter.shared_exported_inventory[-1]["PQ-01"][0]["qty"], 40.0)

        # With qty_available: physical quantity = 50
        FakeOmniAdapter.reset()
        self.store.write({"inventory_qty_field": "qty_available"})
        self.store._omni_export_inventory()
        self.perform_jobs()
        self.assertEqual(FakeOmniAdapter.shared_exported_inventory[-1]["PQ-01"][0]["qty"], 50.0)

    # 6. Chunking by 50 models
    def test_export_chunking_50(self):
        """Exporting >50 items splits into chunks of 50."""
        self._create_store_location(self.store, "default", "Default Loc")
        for i in range(75):
            p = self._create_product(f"Batch Prod {i}", is_storable=True)
            p._omni_create_mapping(self.store, code=f"BATCH-{i:03d}")
            self._update_stock_qty(p, self.stock_location, 5)

        self.store._omni_export_inventory()
        self.perform_jobs()

        self.assertEqual(len(FakeOmniAdapter.shared_exported_inventory), 2)
        chunk_0 = FakeOmniAdapter.shared_exported_inventory[0]
        chunk_1 = FakeOmniAdapter.shared_exported_inventory[1]
        self.assertEqual(len(chunk_0), 50)
        self.assertEqual(len(chunk_1), 25)

    # 7. Manual button and identity keys
    def test_manual_button_and_identity_keys(self):
        """Manual action creates only 1 pending job with proper channel and company."""
        self._create_store_location(self.store, "default", "Default Loc")
        self.store.write({"inventory_export_enabled": True})
        self.store.action_omni_export_inventory()
        self.store.action_omni_export_inventory()

        jobs = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-export-inventory-{self.store.id}"),
            ("state", "=", "pending"),
        ])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs.channel, f"root.{self.store.channel}")
        self.assertEqual(jobs.company_id, self.store.company_id)

    # 8. Two different groups both reach adapter even if chunk 0 of first is pending
    def test_two_different_groups_both_exported(self):
        """Two distinct product groups enqueued while chunk 0 of first is pending both reach adapter."""
        self._create_store_location(self.store, "default", "Default Loc")

        p1 = self._create_product("P1", is_storable=True)
        p1._omni_create_mapping(self.store, code="G1-P1")
        p2 = self._create_product("P2", is_storable=True)
        p2._omni_create_mapping(self.store, code="G1-P2")

        p3 = self._create_product("P3", is_storable=True)
        p3._omni_create_mapping(self.store, code="G2-P3")
        p4 = self._create_product("P4", is_storable=True)
        p4._omni_create_mapping(self.store, code="G2-P4")

        group1 = [p1.id, p2.id]
        group2 = [p3.id, p4.id]

        g1_hash = hashlib.sha1(",".join(str(i) for i in sorted(group1)).encode()).hexdigest()
        g2_hash = hashlib.sha1(",".join(str(i) for i in sorted(group2)).encode()).hexdigest()

        # Enqueue group 1 via real export entrypoint
        self.store._omni_export_inventory(products=self.env["product.product"].browse(group1))
        # Perform ONLY the parent job of group 1 so chunk 0 of group 1 is enqueued and left pending
        self.perform_jobs(method_name="_omni_export_inventory_job")

        g1_chunk_job = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-export-inventory-{self.store.id}-{g1_hash}-chunk-0"),
            ("state", "=", "pending"),
        ])
        self.assertTrue(g1_chunk_job)

        # While group 1 chunk 0 is still pending, enqueue group 2 via real entrypoint
        self.store._omni_export_inventory(products=self.env["product.product"].browse(group2))
        # Perform group 2 parent job
        self.perform_jobs(method_name="_omni_export_inventory_job")

        g2_chunk_job = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-export-inventory-{self.store.id}-{g2_hash}-chunk-0"),
            ("state", "=", "pending"),
        ])
        self.assertTrue(g2_chunk_job)

        # Now execute all chunk jobs
        self.perform_jobs()

        # Both groups reached adapter
        exported_codes = set()
        for call in FakeOmniAdapter.shared_exported_inventory:
            exported_codes.update(call.keys())
        self.assertIn("G1-P1", exported_codes)
        self.assertIn("G1-P2", exported_codes)
        self.assertIn("G2-P3", exported_codes)
        self.assertIn("G2-P4", exported_codes)

    # 9. Company isolation for omni.store.location
    def test_store_location_company_isolation(self):
        """Verify omni.store.location respects multi-company isolation."""
        loc = self._create_store_location(self.store, "loc_iso", "Isolated Loc")
        self.assert_company_isolated(loc)

    # 10. Error codes split into separate jobs
    def test_error_codes_separate_job(self):
        """Adapter error codes trigger separate individual jobs for problematic items."""
        self._create_store_location(self.store, "default", "Default Loc")
        p1 = self._create_product("Prod Err", is_storable=True)
        p1._omni_create_mapping(self.store, code="ERR-01")
        p2 = self._create_product("Prod OK", is_storable=True)
        p2._omni_create_mapping(self.store, code="OK-01")

        FakeOmniAdapter.set_export_errors([("ERR-01", "Stock locked for promotion")])

        self.store._omni_export_inventory()
        self.perform_jobs(catch_exceptions=True)

        # A separate retry job was enqueued for the failed product p1 and executed
        retry_job = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-export-inventory-{self.store.id}-{p1.id}"),
        ])
        self.assertTrue(retry_job)
        self.assertEqual(retry_job.method_name, "_omni_export_inventory_retry_job")
        self.assertEqual(retry_job.state, "failed")
        self.assertIn("Stock locked for promotion", retry_job.exc_message)

    # 11. Singleton product group uses normal chunk loop
    def test_singleton_product_group_enqueues_child_chunk(self):
        """Single product group enqueues through the normal chunk loop (chunk 0 child job)."""
        self._create_store_location(self.store, "default", "Default Loc")
        prod = self._create_product("Single Prod", is_storable=True)
        prod._omni_create_mapping(self.store, code="SP-01")

        g_hash = hashlib.sha1(str(prod.id).encode()).hexdigest()

        # Enqueue single product
        self.store._omni_export_inventory(products=prod)

        # Perform ONLY the parent job
        self.perform_jobs(method_name="_omni_export_inventory_job")

        # Adapter must be untouched
        self.assertEqual(len(FakeOmniAdapter.shared_exported_inventory), 0)

        # Child job chunk-0 must be pending
        child_job = self.env["queue.job"].search([
            ("identity_key", "=", f"omni-export-inventory-{self.store.id}-{g_hash}-chunk-0"),
            ("state", "=", "pending"),
        ])
        self.assertTrue(child_job)

        # Now perform the child job
        self.perform_jobs()
        self.assertEqual(len(FakeOmniAdapter.shared_exported_inventory), 1)
        self.assertIn("SP-01", FakeOmniAdapter.shared_exported_inventory[0])

    # 12. Transient adapter error conversion and business error propagation
    def test_transient_error_conversion_and_business_error_handling(self):
        """Adapter transient errors convert to RetryableJobError; business errors re-raise unchanged."""
        self._create_store_location(self.store, "default", "Default Loc")
        prod = self._create_product("Retry Prod", is_storable=True)
        prod._omni_create_mapping(self.store, code="RP-01")

        # Enqueue product export
        self.store._omni_export_inventory(products=prod)
        self.perform_jobs(method_name="_omni_export_inventory_job")

        chunk_job = self.env["queue.job"].search([
            ("identity_key", "=like", f"omni-export-inventory-{self.store.id}-%-chunk-0"),
            ("state", "=", "pending"),
        ], limit=1)
        self.assertTrue(chunk_job)

        # 1. Timeout converts to RetryableJobError
        FakeOmniAdapter.export_inventory_side_effect = requests.Timeout("Gateway Timeout")
        with self.assertRaises(RetryableJobError):
            Job.load(self.env, chunk_job.uuid).perform()

        # 2. Plain business error (ValueError) is re-raised unchanged
        FakeOmniAdapter.export_inventory_side_effect = ValueError("Business payload error")
        with self.assertRaises(ValueError) as cm:
            Job.load(self.env, chunk_job.uuid).perform()
        self.assertEqual(str(cm.exception), "Business payload error")

        # 3. Direct call without queue job context propagates requests.Timeout unchanged
        FakeOmniAdapter.export_inventory_side_effect = requests.Timeout("Direct call timeout")
        with self.assertRaises(requests.Timeout):
            self.store._omni_export_inventory_chunk(prod, is_retry=False)

    # 13. Import locations action
    def test_import_locations(self):
        """Action import locations fetches and creates omni.store.location records."""
        FakeOmniAdapter.set_locations([
            {"id": "WH_NORTH", "name": "Warehouse North"},
            {"id": "WH_SOUTH", "name": "Warehouse South"},
        ])
        self.store.action_omni_import_locations()

        loc_north = self.env["omni.store.location"].search([
            ("store_id", "=", self.store.id),
            ("external_location_id", "=", "WH_NORTH"),
        ])
        self.assertTrue(loc_north)
        self.assertEqual(loc_north.name, "Warehouse North")

        loc_south = self.env["omni.store.location"].search([
            ("store_id", "=", self.store.id),
            ("external_location_id", "=", "WH_SOUTH"),
        ])
        self.assertTrue(loc_south)
        self.assertEqual(loc_south.name, "Warehouse South")

    def test_manager_only_export_inventory_and_import_locations_actions(self):
        """action_omni_export_inventory and action_omni_import_locations require manager rights;
        group_omni_user gets AccessError."""
        with self.assertRaises(AccessError):
            self.store.with_user(self.user_a).action_omni_export_inventory()

        with self.assertRaises(AccessError):
            self.store.with_user(self.user_a).action_omni_import_locations()

        FakeOmniAdapter.set_locations([{"id": "WH_MGR", "name": "Warehouse Mgr"}])
        self.store.with_user(self.manager_a).action_omni_import_locations()
        loc = self.env["omni.store.location"].search([("store_id", "=", self.store.id)], limit=1)
        loc.location_ids = self.stock_location
        self.store.with_user(self.manager_a).action_omni_export_inventory()

    def test_omni_user_cannot_create_write_unlink_store_location(self):
        """omni.store.location is read-only for group_omni_user; manager keeps CRUD."""
        loc = self.env["omni.store.location"].with_user(self.manager_a).create({
            "store_id": self.store.id,
            "name": "Location Mgr",
            "external_location_id": "LOC_MGR_01",
        })
        self.assertTrue(loc)

        user_loc = loc.with_user(self.user_a)
        self.assertEqual(user_loc.name, "Location Mgr")

        with self.assertRaises(AccessError):
            user_loc.write({"name": "Hacked Name"})

        with self.assertRaises(AccessError):
            self.env["omni.store.location"].with_user(self.user_a).create({
                "store_id": self.store.id,
                "name": "User Created",
                "external_location_id": "LOC_USR_01",
            })

        with self.assertRaises(AccessError):
            user_loc.unlink()

        loc.with_user(self.manager_a).write({"name": "Manager Updated"})
        self.assertEqual(loc.name, "Manager Updated")
        loc.with_user(self.manager_a).unlink()
        self.assertFalse(loc.exists())
