# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,too-many-lines,too-many-public-methods,too-many-locals
"""Tests covering the inventory dispatcher, stock locations, and cron lifecycle."""
from datetime import datetime, timedelta

from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Command
from odoo.tests.common import tagged

from .common import FakeOmniAdapter, InventoryDispatchCase


@tagged("post_install", "-at_install")
class TestInventory(InventoryDispatchCase):
    """Inventory dispatcher behaviour and stock location configuration."""

    def _inventory_jobs(self, store=None):
        """Inventory queue jobs of this store: the dispatcher must never create one."""
        store = store or self.store
        return self.env["queue.job"].search([
            ("method_name", "=like", "%inventory%"),
        ]).filtered(lambda job: store.id in job.records.get("ids", []))

    def _create_store_location(self, store, external_id="default", name="Default Location",
                               stock_locations=None):
        """Helper creating omni.store.location for store."""
        stock_locs = stock_locations if stock_locations is not None else self.stock_location
        return self.env["omni.store.location"].create({
            "store_id": store.id,
            "external_location_id": external_id,
            "name": name,
            "location_ids": [Command.set(stock_locs.ids)],
        })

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

        # Toggle inventory_export_enabled updates cron.active and asks for a full sync
        self.store.write({"inventory_export_enabled": True})
        self.assertTrue(cron.active)
        self.assertTrue(self.store.inventory_export_enabled)
        self.assertEqual(self.store.inventory_full_sync_requested_at, self.clock.now)

        self.store.write({"inventory_export_enabled": False})
        self.assertFalse(cron.active)
        self.assertFalse(self.store.inventory_export_enabled)

        # Name update syncs cron name
        self.store.write({"name": "Renamed Store"})
        self.assertEqual(cron.name, "Omnichannel Store Renamed Store: Export Inventory")

        # Inactive export: cron does not request a sync
        self.store.write({
            "inventory_export_enabled": False,
            "inventory_full_sync_requested_at": False,
        })
        self.assertFalse(self.store._omni_export_inventory_cron())
        self.assertFalse(self.store.inventory_full_sync_requested_at)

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
        """Verify only tracked mapped products reach the adapter."""
        self._create_store_location(self.store, "default", "Default Loc")
        self.store.write({"inventory_export_enabled": True})

        prod_storable_mapped = self.create_product("Storable Mapped")
        self.create_mapping(prod_storable_mapped, self.store, "SM-01")
        self.set_qty(prod_storable_mapped, 10)

        prod_storable_unmapped = self.create_product("Storable Unmapped")
        self.set_qty(prod_storable_unmapped, 20)

        prod_consu_mapped = self.create_product("Consumable Mapped", is_storable=False)
        self.create_mapping(prod_consu_mapped, self.store, "CM-01")
        self.log_change(prod_storable_mapped, self.clock.now)
        self.log_change(prod_storable_unmapped, self.clock.now)
        self.log_change(prod_consu_mapped, self.clock.now)

        self.run_dispatch()

        self.assertEqual(len(FakeOmniAdapter.shared_exported_inventory), 1)
        exported = FakeOmniAdapter.shared_exported_inventory[0]
        self.assertEqual(list(exported), ["SM-01"])
        self.assertEqual(exported["SM-01"][0]["qty"], 10.0)
        self.assertEqual(exported["SM-01"][0]["external_location_id"], "default")

    # 4. Store without a location mapping is not eligible: nothing is sent, rows are dropped
    def test_no_location_mapping_raises_error(self):
        """A store with no location mapping is not eligible: rows are dropped, no request is made."""
        self.assertFalse(self.store.location_ids)
        prod = self.create_product("Prod")
        self.create_mapping(prod, self.store, "P-01")
        self.log_change(prod, self.clock.now)

        self.run_dispatch()

        self.assertFalse(FakeOmniAdapter.shared_exported_inventory)
        self.assertFalse(self.queue_rows(self.store))

    # 5. Quantity field configuration affects exported value
    def test_qty_field_affects_exported_quantity(self):
        """Export reflects the qty field selected on store (free_qty vs qty_available)."""
        self._create_store_location(self.store, "default", "Default Loc")
        self.store.write({"inventory_export_enabled": True})
        prod = self.create_product("Prod Qty")
        self.create_mapping(prod, self.store, "PQ-01")
        self.set_qty(prod, 50)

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
        self.log_change(prod, self.clock.now)
        self.run_dispatch()
        self.assertEqual(FakeOmniAdapter.shared_exported_inventory[-1]["PQ-01"][0]["qty"], 40.0)

        # With qty_available: physical quantity = 50
        FakeOmniAdapter.reset()
        self.store.write({"inventory_qty_field": "qty_available"})
        self.log_change(prod, self.clock.now)
        self.run_dispatch()
        self.assertEqual(FakeOmniAdapter.shared_exported_inventory[-1]["PQ-01"][0]["qty"], 50.0)

    # 6. Batching by 50 rows, then the next batch
    def test_batch_of_50_then_next_batch(self):
        """A batch selects at most 50 rows and the next pass picks up the rest."""
        self._create_store_location(self.store, "default", "Default Loc")
        self.store.write({"inventory_export_enabled": True})
        for i in range(75):
            product = self.create_product(f"Batch Prod {i}")
            self.create_mapping(product, self.store, f"BATCH-{i:03d}")
            self.set_qty(product, 5)
            self.log_change(product, self.clock.now)

        self.run_dispatch()

        self.assertEqual([len(call) for call in FakeOmniAdapter.shared_inventory_calls], [50, 25])
        self.assertEqual(self.queue_rows(self.store), self.env["omni.inventory.queue"])
        exported_codes = set()
        for call in FakeOmniAdapter.shared_exported_inventory:
            exported_codes.update(call)
        self.assertEqual(len(exported_codes), 75)

    # 7. Manual button and hourly cron only queue a full sync
    def test_manual_button_and_cron_only_queue(self):
        """The manual button and the hourly cron only record a full-sync request."""
        self._create_store_location(self.store, "default", "Default Loc")
        self.store.write({"inventory_export_enabled": True})
        self.store.write({"inventory_full_sync_requested_at": False})

        self.store.action_omni_export_inventory()
        self.assertEqual(self.store.inventory_full_sync_requested_at, self.clock.now)
        self.assertFalse(FakeOmniAdapter.shared_exported_inventory)
        self.assertFalse(self.env["queue.job"].search([("state", "=", "pending")]))

        self.store.write({"inventory_full_sync_requested_at": False})
        self.assertTrue(self.store._omni_export_inventory_cron())
        self.assertEqual(self.store.inventory_full_sync_requested_at, self.clock.now)

    # 8. Two different product groups both reach the adapter
    def test_two_different_groups_both_exported(self):
        """Two distinct product groups both reach the adapter without losing a code."""
        self._create_store_location(self.store, "default", "Default Loc")
        self.store.write({"inventory_export_enabled": True})

        for name, code in (
            ("P1", "G1-P1"), ("P2", "G1-P2"), ("P3", "G2-P3"), ("P4", "G2-P4"),
        ):
            product = self.create_product(name)
            self.create_mapping(product, self.store, code)
            self.set_qty(product, 1)
            self.log_change(product, self.clock.now)

        self.run_dispatch()

        exported_codes = set()
        for call in FakeOmniAdapter.shared_exported_inventory:
            exported_codes.update(call)
        self.assertEqual(exported_codes, {"G1-P1", "G1-P2", "G2-P3", "G2-P4"})

    # 9. Company isolation for omni.store.location
    def test_store_location_company_isolation(self):
        """Verify omni.store.location respects multi-company isolation."""
        loc = self._create_store_location(self.store, "loc_iso", "Isolated Loc")
        self.assert_company_isolated(loc)

    def _create_stock_shelf(self, name):
        """Create an internal location under the fixture stock location."""
        return self.env["stock.location"].create({
            "name": name,
            "usage": "internal",
            "location_id": self.stock_location.id,
            "company_id": self.company.id,
        })

    def test_store_location_rejects_duplicate_stock_location(self):
        """Two external warehouses in one store cannot map to the same location."""
        self.create_store_location(self.store, external_id="warehouse-a")
        with self.assertRaises(ValidationError):
            self.create_store_location(self.store, external_id="warehouse-b")

    def test_store_location_rejects_child_after_parent(self):
        """A second external warehouse cannot map to a child of the first."""
        shelf = self._create_stock_shelf("Shelf A")
        self.create_store_location(self.store, external_id="warehouse-a")
        with self.assertRaises(ValidationError):
            self.create_store_location(self.store, location=shelf, external_id="warehouse-b")

    def test_store_location_rejects_parent_after_child(self):
        """A second external warehouse cannot map to a parent of the first."""
        shelf = self._create_stock_shelf("Shelf A")
        self.create_store_location(self.store, location=shelf, external_id="warehouse-a")
        with self.assertRaises(ValidationError):
            self.create_store_location(self.store, external_id="warehouse-b")

    def test_store_location_allows_sibling_stock_locations(self):
        """Two external warehouses in one store can map to disjoint shelves."""
        shelf_a = self._create_stock_shelf("Shelf A")
        shelf_b = self._create_stock_shelf("Shelf B")
        mapping_a = self.create_store_location(self.store, location=shelf_a, external_id="warehouse-a")
        mapping_b = self.create_store_location(self.store, location=shelf_b, external_id="warehouse-b")
        self.assertEqual(mapping_a.location_ids, shelf_a)
        self.assertEqual(mapping_b.location_ids, shelf_b)

    # 10. Refused codes are removed and reported once
    def test_error_codes_refused_with_activity(self):
        """A refused code is deleted from the queue and raises one activity, without queue jobs."""
        self._create_store_location(self.store, "default", "Default Loc")
        self.store.write({"inventory_export_enabled": True})
        bad = self.create_product("Prod Refused")
        self.create_mapping(bad, self.store, "ERR-01")
        good = self.create_product("Prod OK")
        self.create_mapping(good, self.store, "OK-01")
        self.set_qty(bad, 1)
        self.set_qty(good, 1)
        self.log_change(bad, self.clock.now)
        self.log_change(good, self.clock.now)

        FakeOmniAdapter.set_inventory_outcome(
            lambda adapter, codes, index: {"ERR-01": ("refused", "invalid_external_code")}
        )
        self.run_dispatch()

        self.assertFalse(self.queue_row(self.store, bad))
        self.assertFalse(self.queue_row(self.store, good))
        self.assertFalse(self._inventory_jobs())
        activity = self.store.activity_ids.filtered(
            lambda act: act.omni_alert_key == f"omni_inventory_refused:{self.store.id}"
        )
        self.assertEqual(len(activity), 1)
        self.assertIn("ERR-01", activity.note)

    # 11. Singleton product reaches the adapter in its own batch
    def test_singleton_product_reaches_adapter(self):
        """A single queued product is sent in one request."""
        self._create_store_location(self.store, "default", "Default Loc")
        self.store.write({"inventory_export_enabled": True})
        prod = self.create_product("Single Prod")
        self.create_mapping(prod, self.store, "SP-01")
        self.set_qty(prod, 3)
        self.log_change(prod, self.clock.now)

        self.run_dispatch()

        self.assertEqual(FakeOmniAdapter.shared_inventory_calls, [["SP-01"]])
        self.assertEqual(FakeOmniAdapter.shared_exported_inventory[0]["SP-01"][0]["qty"], 3.0)

    # 12. Transient errors back off instead of retrying immediately or raising
    def test_transient_failure_backs_off_without_raising(self):
        """A transient adapter error backs the row off; the failure never escapes the dispatcher."""
        self._create_store_location(self.store, "default", "Default Loc")
        self.store.write({"inventory_export_enabled": True})
        prod = self.create_product("Retry Prod")
        self.create_mapping(prod, self.store, "RP-01")
        self.set_qty(prod, 2)
        self.log_change(prod, self.clock.now)

        FakeOmniAdapter.set_inventory_outcome(
            lambda adapter, codes, index: TimeoutError("Gateway Timeout")
        )
        self.run_dispatch()

        row = self.queue_row(self.store, prod)
        self.assertTrue(row)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.last_error, "TimeoutError")
        self.assertEqual(row.next_attempt_at, self.clock_start + timedelta(minutes=1))
        self.assertEqual(row.first_seen, self.clock.now)
        self.assertFalse(self._inventory_jobs(), "a failed push never becomes a queue job")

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
        self.store.write({"inventory_export_enabled": True})
        self.store.write({"inventory_full_sync_requested_at": False})
        self.store.with_user(self.manager_a).action_omni_export_inventory()
        self.assertTrue(self.store.inventory_full_sync_requested_at)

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

    def test_dispatcher_cron_definition(self):
        """The global dispatcher cron runs every minute as the root user."""
        cron = self.env.ref("omni_core.ir_cron_omni_inventory_dispatch")
        self.assertEqual(cron.interval_number, 1)
        self.assertEqual(cron.interval_type, "minutes")
        self.assertEqual(cron.user_id, self.env.ref("base.user_root"))
        self.assertTrue(cron.active)
        self.assertIn("_omni_inventory_dispatch_cron", cron.code)
        self.assertNotEqual(cron.nextcall.date(), datetime(1970, 1, 1).date())
