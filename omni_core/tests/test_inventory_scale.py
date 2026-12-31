# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Scale-oriented inventory enqueue and payload: one SQL insert, batched mappings and quantities."""
from datetime import timedelta
from unittest.mock import patch

from odoo.fields import Command
from odoo.tests.common import tagged

from ..models import omni_store_inventory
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
        self.create_mapping(mapped, store, "SCALE-A2")
        self.create_mapping(also_mapped, store, "SCALE-B")
        self.create_mapping(inactive, store, "SCALE-INACTIVE")
        self.create_mapping(peer_only, peer, "SCALE-PEER")
        inactive.active = False
        requested_at = self.clock.now
        store.write({"inventory_full_sync_requested_at": requested_at})

        self.queue_full_syncs(store)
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
        self.create_mapping(storable, store, "SCALE-Q1")
        self.create_mapping(storable, store, "SCALE-Q2")
        kit_like = self.create_product("Scale Consumable Kit", is_storable=False)
        self.create_mapping(kit_like, store, "SCALE-KIT")
        self.set_qty(storable, 7, location=self.stock_location)
        self.set_qty(storable, 3, location=loc_b)

        storable_row = self.add_queue_row(store, storable)
        kit_row = self.add_queue_row(store, kit_like, bom_changed=True)
        data, rows_by_code, revisions = self.inventory_payload(store, storable_row | kit_row)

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

    def test_ingest_drains_backlog_in_bounded_batches(self):
        """Ingest reads and deletes at most INVENTORY_INGEST_BATCH_SIZE rows per call."""
        store = self.make_eligible(self.store)
        store.write({"inventory_full_sync_requested_at": False})
        products = [self.create_mapping(self.create_product(f"Batch P{i}"), store, f"BATCH-{i}") for i in range(5)]
        for product in products:
            self.log_change(product, self.clock.now)

        change_model = self.env["omni.inventory.change"]
        with patch.object(omni_store_inventory, "INVENTORY_INGEST_BATCH_SIZE", 2):
            self.ingest_inventory()
            self.assertEqual(change_model.search_count([]), 3)
            self.assertEqual(len(self.queue_rows(store)), 2)

            self.ingest_inventory()
            self.assertEqual(change_model.search_count([]), 1)
            self.assertEqual(len(self.queue_rows(store)), 4)

            self.ingest_inventory()
            self.assertEqual(change_model.search_count([]), 0)
            self.assertEqual(set(self.queue_rows(store).product_id.ids), {p.id for p in products})

    def test_dispatch_rotates_stores_across_budget_limited_runs(self):
        """Two consecutive budget-limited runs service both stores instead of starving the second."""
        store_a = self.make_eligible(self.store)
        store_b = self.make_eligible(self.env["omni.store"].create({
            "name": "Peer Fair Store",
            "channel": "none",
            "state": "active",
            "company_id": self.company.id,
        }))
        (store_a | store_b).write({"inventory_full_sync_requested_at": False})
        prod_a1 = self.create_mapping(self.create_product("Fair A1"), store_a, "FAIR-A1")
        prod_a2 = self.create_mapping(self.create_product("Fair A2"), store_a, "FAIR-A2")
        prod_b1 = self.create_mapping(self.create_product("Fair B1"), store_b, "FAIR-B1")
        self.add_queue_row(store_a, prod_a1)
        self.add_queue_row(store_a, prod_a2)
        self.add_queue_row(store_b, prod_b1)
        self.fake_adapter.set_inventory_chunk_size(1)

        spent = [False]

        def one_request_budget(_self_model, processed=0, remaining=0):
            _ = remaining
            if processed:
                spent[0] = True
            return 0.0 if spent[0] else omni_store_inventory.INVENTORY_MIN_BUDGET

        with patch.object(type(self.env["omni.store"]), "_omni_inventory_commit", one_request_budget):
            self.run_dispatch()
            self.assertEqual(len(self.queue_rows(store_a)), 1)
            self.assertEqual(len(self.queue_rows(store_b)), 1)

            spent[0] = False
            self.run_dispatch()
            self.assertEqual(len(self.queue_rows(store_a)), 1)
            self.assertEqual(len(self.queue_rows(store_b)), 0)

    def _run_one_request_per_pass(self, runs):
        """Run ``runs`` dispatcher passes where each pass can afford only one request."""
        spent = [False]

        def one_request_budget(_self_model, processed=0, remaining=0):
            _ = remaining
            if processed:
                spent[0] = True
            return 0.0 if spent[0] else omni_store_inventory.INVENTORY_MIN_BUDGET

        with patch.object(type(self.env["omni.store"]), "_omni_inventory_commit", one_request_budget):
            for _ in range(runs):
                spent[0] = False
                self.run_dispatch()

    def test_two_listings_make_progress_across_runs(self):
        """Two listings on one product finish across two one-request runs without repeating the first."""
        store = self.make_eligible(self.store)
        store.write({"inventory_full_sync_requested_at": False})
        product = self.create_product("Shared Two Listings")
        for code in ("100-0", "200-0"):
            self.create_mapping(product, store, code)
        self.set_qty(product, 5)
        self.add_queue_row(store, product)
        self.fake_adapter.set_inventory_chunk_size(1)

        self._run_one_request_per_pass(2)

        self.assertEqual(self.fake_adapter.shared_inventory_calls, [["100-0"], ["200-0"]])
        self.assertFalse(self.queue_rows(store))

    def test_two_listings_stock_change_refreshes_done_codes(self):
        """A stock change between short runs resets done_codes so every listing receives the new qty."""
        store = self.make_eligible(self.store)
        store.write({"inventory_full_sync_requested_at": False})
        product = self.create_product("Shared Stock Change")
        for code in ("100-0", "200-0"):
            self.create_mapping(product, store, code)
        self.set_qty(product, 5)
        self.log_change(product, self.clock.now)
        self.fake_adapter.set_inventory_chunk_size(1)

        self._run_one_request_per_pass(1)
        self.assertEqual(self.fake_adapter.shared_inventory_calls, [["100-0"]])

        self.set_qty(product, 3)
        self.log_change(product, self.clock.now)
        self.env.invalidate_all()

        self._run_one_request_per_pass(2)

        self.assertEqual(self.fake_adapter.shared_inventory_calls, [["100-0"], ["100-0"], ["200-0"]])
        self.assertEqual(self.fake_adapter.shared_exported_inventory[1]["100-0"][0]["qty"], 8.0)
        self.assertEqual(self.fake_adapter.shared_exported_inventory[2]["200-0"][0]["qty"], 8.0)
        self.assertFalse(self.queue_rows(store))

    def test_two_listings_mapping_added_and_removed_midway(self):
        """Adding a mapping sends it too; removing the only remaining mapping drops the queue row."""
        store = self.make_eligible(self.store)
        store.write({"inventory_full_sync_requested_at": False})
        prod_add = self.create_product("Shared Add Mapping")
        for code in ("100-0", "200-0"):
            self.create_mapping(prod_add, store, code)
        self.add_queue_row(store, prod_add)
        self.fake_adapter.set_inventory_chunk_size(1)

        self._run_one_request_per_pass(1)
        self.create_mapping(prod_add, store, "300-0")
        self._run_one_request_per_pass(2)

        self.assertEqual(
            self.fake_adapter.shared_inventory_calls,
            [["100-0"], ["200-0"], ["300-0"]],
        )
        self.assertFalse(self.queue_rows(store))

        self.fake_adapter.reset()
        self.fake_adapter.set_inventory_chunk_size(1)
        prod_rm = self.create_product("Shared Remove Mapping")
        for code in ("400-0", "500-0"):
            self.create_mapping(prod_rm, store, code)
        self.add_queue_row(store, prod_rm)

        self._run_one_request_per_pass(1)
        self.env["omni.external.mapping"].search([
            ("store_id", "=", store.id),
            ("res_model", "=", "product.product"),
            ("code", "=", "500-0"),
        ]).unlink()
        self._run_one_request_per_pass(1)

        self.assertEqual(self.fake_adapter.shared_inventory_calls, [["400-0"]])
        self.assertFalse(self.queue_rows(store))

    def _dispatch_with_hook(self, after_request, hook, cut_after=None):
        """Run one pass, calling ``hook`` after a request and optionally stopping after another."""
        requests = [0]

        def commit(_self_model, processed=0, remaining=0):
            _ = remaining
            if processed:
                requests[0] += 1
                if requests[0] == after_request:
                    hook()
            return 0.0 if cut_after and requests[0] >= cut_after else 600.0

        with patch.object(type(self.env["omni.store"]), "_omni_inventory_commit", commit):
            self.run_dispatch()

    def _last_batch_quantities(self):
        """Quantity per code in the latest batch handed to the adapter."""
        return {code: payload[0]["qty"] for code, payload in self.fake_adapter.shared_exported_inventory[-1].items()}

    def _full_sync_mid_pass(self, cut_after):
        """Move the store to a warehouse holding 12 units after the first of three requests."""
        store = self.make_eligible(self.store)
        store.write({"inventory_full_sync_requested_at": False})
        product = self.create_product("Full Sync Mid Pass")
        for code in ("100-0", "200-0", "300-0"):
            self.create_mapping(product, store, code)
        self.set_qty(product, 5)
        new_location = self.env["stock.location"].create({
            "name": "Second Warehouse", "usage": "internal", "company_id": self.company.id,
        })
        self.set_qty(product, 12, location=new_location)
        self.add_queue_row(store, product, attempts=3)
        self.fake_adapter.set_inventory_chunk_size(1)

        def request_full_sync():
            store.location_ids.write({"location_ids": [Command.set(new_location.ids)]})
            store.write({"inventory_full_sync_requested_at": self.clock.now})

        self._dispatch_with_hook(1, request_full_sync, cut_after=cut_after)
        row = self.queue_row(store, product)
        self.assertTrue(row, "the full sync request must outlive results of the older quantity")
        self.assertEqual((row.priority, row.attempts), ("change", 3))
        self.fake_adapter.reset()
        self.fake_adapter.set_inventory_chunk_size(1)
        self.run_dispatch()
        self.assertCountEqual(self.fake_adapter.shared_inventory_calls, [["100-0"], ["200-0"], ["300-0"]])
        self.assertEqual(self._last_batch_quantities(), {"100-0": 12.0, "200-0": 12.0, "300-0": 12.0})
        self.assertFalse(self.queue_rows(store))

    def test_full_sync_between_requests_of_a_cut_pass(self):
        """A result of the old warehouse must not count as progress of the new full sync."""
        self._full_sync_mid_pass(cut_after=2)

    def test_full_sync_between_requests_of_a_finished_pass(self):
        """Finishing every listing with the old warehouse must not drop the new full sync."""
        self._full_sync_mid_pass(cut_after=None)

    def _reassign_listing_and_back(self, move):
        """Listing 100-0 goes P, Q, P while P still waits for 200-0; ``move(mapping, product)`` moves it."""
        store = self.make_eligible(self.store)
        store.write({"inventory_full_sync_requested_at": False})
        product_p, product_q = self.create_product("Listing Owner P"), self.create_product("Listing Owner Q")
        for code in ("100-0", "200-0"):
            self.create_mapping(product_p, store, code)
        self.set_qty(product_p, 5)
        self.set_qty(product_q, 9)
        self.add_queue_row(store, product_p)
        self.fake_adapter.set_inventory_chunk_size(1)
        self._run_one_request_per_pass(1)

        mapping = self.env["omni.external.mapping"].search([("store_id", "=", store.id), ("code", "=", "100-0")])
        mapping = move(mapping, product_q)
        self.add_queue_row(store, product_q, first_seen=self.clock.now - timedelta(minutes=1))
        self._run_one_request_per_pass(1)
        self.assertEqual(self.fake_adapter.shared_inventory_calls, [["100-0"], ["100-0"]])
        self.assertEqual(self._last_batch_quantities()["100-0"], 9.0)

        move(mapping, product_p)
        self.run_dispatch()
        self.assertCountEqual(self.fake_adapter.shared_inventory_calls[2:], [["100-0"], ["200-0"]])
        self.assertEqual(self._last_batch_quantities(), {"100-0": 5.0, "200-0": 5.0})
        self.assertFalse(self.queue_rows(store))

    def test_listing_reassigned_and_back_by_write(self):
        """A manager moving a listing away and back gets the first product's quantity sent again."""
        def move(mapping, product):
            mapping.write({"res_id": product.id})
            return mapping
        self._reassign_listing_and_back(move)

    def test_listing_reassigned_and_back_by_import(self):
        """The import path skips write(), so it must refresh the progress too."""
        def move(mapping, product):
            mapping._omni_write_from_channel({"res_id": product.id})  # pylint: disable=protected-access
            return mapping
        self._reassign_listing_and_back(move)

    def test_listing_reassigned_and_back_by_recreation(self):
        """Deleting and recreating the mapping is the same change as moving it."""
        def move(mapping, product):
            store, code = mapping.store_id, mapping.code
            mapping.unlink()
            return product._omni_create_mapping(store, code=code)  # pylint: disable=protected-access
        self._reassign_listing_and_back(move)

    def _return_listing_after_queue_drains(self, move):
        """Listing 100-0 goes P, Q, P with every queue row sent and gone before it returns to P."""
        store = self.make_eligible(self.store)
        store.write({"inventory_full_sync_requested_at": False})
        product_p, product_q = self.create_product("Drained Owner P"), self.create_product("Drained Owner Q")
        for code in ("100-0", "200-0"):
            self.create_mapping(product_p, store, code)
        self.set_qty(product_p, 5)
        self.set_qty(product_q, 9)
        self.add_queue_row(store, product_p)
        self.run_dispatch()
        self.assertFalse(self.queue_rows(store))

        for product, qty in ((product_q, 9.0), (product_p, 5.0)):
            mapping = self.env["omni.external.mapping"].search([("store_id", "=", store.id), ("code", "=", "100-0")])
            self.fake_adapter.reset()
            move(mapping, product)
            self.run_dispatch()
            self.assertEqual(len(self.fake_adapter.shared_exported_inventory), 1)
            self.assertEqual(self._last_batch_quantities()["100-0"], qty)
            self.assertFalse(self.queue_rows(store))

    def test_listing_returned_after_queue_drains_by_write(self):
        """No queue row is left to refresh, so moving the listing must queue its product itself."""
        self._return_listing_after_queue_drains(lambda mapping, product: mapping.write({"res_id": product.id}))

    def test_listing_returned_after_queue_drains_by_import(self):
        """The import path queues the new product as well."""
        self._return_listing_after_queue_drains(
            lambda mapping, product: mapping._omni_write_from_channel(  # pylint: disable=protected-access
                {"res_id": product.id}))

    def test_listing_returned_after_queue_drains_by_recreation(self):
        """Deleting and recreating the listing after the queue drained must send the new quantity."""
        def move(mapping, product):
            store, code = mapping.store_id, mapping.code
            mapping.unlink()
            return product._omni_create_mapping(store, code=code)  # pylint: disable=protected-access
        self._return_listing_after_queue_drains(move)

    def test_reuse_code_after_rename(self):
        """Renaming a listing frees the old code; mapping that code again must send the new quantity."""
        store = self.make_eligible(self.store)
        store.write({"inventory_full_sync_requested_at": False})
        product_p, product_q = self.create_product("Rename Owner P"), self.create_product("Rename Owner Q")
        self.create_mapping(product_p, store, "100-0")
        self.set_qty(product_p, 5)
        self.set_qty(product_q, 9)
        self.add_queue_row(store, product_p)
        self.run_dispatch()
        self.assertFalse(self.queue_rows(store))

        mapping = self.env["omni.external.mapping"].search([("store_id", "=", store.id), ("code", "=", "100-0")])
        mapping.write({"code": "200-0"})
        self.run_dispatch()
        self.assertFalse(self.queue_rows(store))
        self.assertEqual(self._last_batch_quantities()["200-0"], 5.0)

        self.fake_adapter.reset()
        self.create_mapping(product_q, store, "100-0")
        self.run_dispatch()
        self.assertEqual(len(self.fake_adapter.shared_exported_inventory), 1)
        self.assertEqual(self._last_batch_quantities()["100-0"], 9.0)
        self.assertFalse(self.queue_rows(store))

    def test_mapping_write_without_a_new_target_queues_nothing(self):
        """Same target, new SKU or a deleted product: no stock to resend, and no failed insert."""
        product = self.create_product("Same Target")
        self.create_mapping(product, self.store, "100-0")
        mapping = self.env["omni.external.mapping"].search([("store_id", "=", self.store.id), ("code", "=", "100-0")])
        changes = self.env["omni.inventory.change"]
        before = changes.search_count([])
        mapping.write({"res_id": product.id, "code": "100-0", "reference": "NEW-SKU"})
        missing_id = self.env["product.product"].search([], order="id desc", limit=1).id + 1000
        with self.assertNoLogs("odoo.addons.omni_core.models.omni_inventory_change", level="WARNING"):
            mapping.write({"res_id": missing_id})
        self.assertEqual(changes.search_count([]), before)
