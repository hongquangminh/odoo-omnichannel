# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Scale-oriented inventory enqueue and payload: one SQL insert, batched mappings and quantities."""
from odoo.fields import Command
from odoo.tests.common import tagged

from .common import InventoryDispatchCase


@tagged("post_install", "-at_install")
class TestInventoryScale(InventoryDispatchCase):
    """Full-sync enqueue and payload stay accurate after the batched SQL/read path."""

    def test_full_sync_queues_only_this_store_active_mapped_products(self):
        """INSERT…SELECT DISTINCT maps only active product.product rows of the requested store."""
        store = self.store
        peer = self.env["omni.store"].create({
            "name": "Peer Store Scale",
            "channel": "none",
            "state": "active",
            "company_id": self.company.id,
        })
        mapped = self.create_product("Scale Mapped")
        also_mapped = self.create_product("Scale Mapped Duplicate Code")
        inactive = self.create_product("Scale Inactive")
        peer_only = self.create_product("Scale Peer Only")
        self.create_mapping(mapped, store, "SCALE-A")
        mapped._omni_create_mapping(store, code="SCALE-A2")
        self.create_mapping(also_mapped, store, "SCALE-B")
        self.create_mapping(inactive, store, "SCALE-INACTIVE")
        self.create_mapping(peer_only, peer, "SCALE-PEER")
        inactive.active = False
        requested_at = self.clock.now
        store.write({"inventory_full_sync_requested_at": requested_at})

        self.env["omni.store"]._omni_inventory_queue_full_syncs(store)
        self.env["omni.inventory.queue"].invalidate_model()
        store.invalidate_recordset(["inventory_full_sync_requested_at"])

        queued = self.queue_rows(store)
        self.assertEqual(set(queued.product_id.ids), {mapped.id, also_mapped.id})
        self.assertEqual(set(queued.mapped("priority")), {"full"})
        self.assertEqual(set(queued.mapped("first_seen")), {requested_at})
        self.assertEqual(set(queued.mapped("pending_since")), {requested_at})
        self.assertFalse(any(queued.mapped("bom_changed")))
        self.assertFalse(self.queue_rows(peer))
        self.assertFalse(store.inventory_full_sync_requested_at)

    def test_payload_batches_mappings_and_location_quantities(self):
        """Payload uses batched mappings and per-location qty reads, including a zero after BoM change."""
        store = self.make_eligible(self.store)
        loc_b = self.env["stock.location"].create({
            "name": "Scale Loc B",
            "usage": "internal",
            "company_id": self.company.id,
        })
        self.env["omni.store.location"].create({
            "store_id": store.id,
            "external_location_id": "loc-b",
            "name": "loc-b",
            "location_ids": [Command.set(loc_b.ids)],
        })
        storable = self.create_product("Scale Storable")
        storable._omni_create_mapping(store, code="SCALE-Q1")
        storable._omni_create_mapping(store, code="SCALE-Q2")
        kit_like = self.create_product("Scale Consumable Kit", is_storable=False)
        self.create_mapping(kit_like, store, "SCALE-KIT")
        self.set_qty(storable, 7, location=self.stock_location)
        self.set_qty(storable, 3, location=loc_b)

        storable_row = self.add_queue_row(store, storable)
        kit_row = self.add_queue_row(store, kit_like, bom_changed=True)
        data, rows_by_code, revisions = store._omni_inventory_payload(storable_row | kit_row)

        self.assertEqual(
            {item["external_location_id"]: item["qty"] for item in data["SCALE-Q1"]},
            {"default": 7.0, "loc-b": 3.0},
        )
        self.assertEqual(data["SCALE-Q1"], data["SCALE-Q2"])
        self.assertEqual(
            {item["external_location_id"]: item["qty"] for item in data["SCALE-KIT"]},
            {"default": 0.0, "loc-b": 0.0},
        )
        self.assertEqual(rows_by_code["SCALE-Q1"], storable_row)
        self.assertEqual(rows_by_code["SCALE-Q2"], storable_row)
        self.assertEqual(rows_by_code["SCALE-KIT"], kit_row)
        self.assertEqual(revisions[storable_row.id], storable_row.revision)
        self.assertEqual(revisions[kit_row.id], kit_row.revision)
