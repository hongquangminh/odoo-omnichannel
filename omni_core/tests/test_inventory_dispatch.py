# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,too-many-lines,too-many-public-methods,too-many-locals
# pylint: disable=too-many-arguments,too-many-positional-arguments,duplicate-code
"""Dispatcher tests for spec 5.2.4 and 5.2.5: rotation, backoff, lateness and clean context."""
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.fields import Command
from odoo.tests.common import tagged
from odoo.tools import mute_logger

from ..adapter import OmniAdapter
from ..exceptions import OmniError
from ..models.omni_store_inventory import INVENTORY_BATCH_SIZE, INVENTORY_MIN_BUDGET

from .common import (
    FakeOmniAdapter, InventoryDispatchCase, create_store_without_default_products, fixture_server_action_ids,
)


@tagged("post_install", "-at_install")
class TestInventoryDispatch(InventoryDispatchCase):
    """The one-minute dispatcher: ordering, outcomes, backoff, lateness and rotation."""

    patch_commit = False

    def setUp(self):
        super().setUp()
        self.job_watermark = max(self.env["queue.job"].search([]).ids, default=0)
        patcher = patch.object(type(self.env["ir.cron"]), "_commit_progress", self._fake_commit)
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- helpers ---------------------------------------------------------------------------

    def _mapped(self, store, name, code, qty=None, logged_at=None, bom_changed=False, company=None):
        """Create a mapped product with stock and one change-log row."""
        product = self.create_product(name, company=company)
        self.create_mapping(product, store, code)
        if qty is not None:
            self.set_qty(product, qty, location=self.store_location(store))
        if logged_at is not None:
            self.log_change(product, logged_at, bom_changed=bom_changed)
        return product

    def _outcomes(self, mapping):
        """Build a fake outcome callable returning per-code results from a mapping."""
        return lambda adapter, codes, index: {
            code: mapping.get(code, ("delivered", "")) for code in codes
        }

    def _inventory_jobs(self):
        """Inventory queue jobs created by this test, ignoring rows left by earlier installs."""
        return self.env["queue.job"].search([
            ("id", ">", self.job_watermark),
            ("method_name", "=like", "%inventory%"),
        ])

    def _late_activity(self, store):
        """This store's late-push activity, or an empty recordset."""
        return store.activity_ids.filtered(
            lambda act: act.omni_alert_key == f"omni_inventory_late:{store.id}"
        )

    def _refused_activity(self, store):
        """This store's refused-codes activity, or an empty recordset."""
        return store.activity_ids.filtered(
            lambda act: act.omni_alert_key == f"omni_inventory_refused:{store.id}"
        )

    def _second_store(self, name="Second Store"):
        """A second eligible store in the same company."""
        store = self.env["omni.store"].create({
            "name": name,
            "channel": "none",
            "state": "active",
            "company_id": self.company.id,
        })
        return self.make_eligible(store)

    # --- full sync only queues --------------------------------------------------------------

    def test_full_sync_request_only_queues(self):
        """The hourly cron, the button and re-enabling a store only queue a full row."""
        store = self.make_eligible(self.store)
        self._mapped(store, "Full Sync Product", "FULL-01", qty=4)
        store.write({"inventory_full_sync_requested_at": False})

        store.action_omni_export_inventory()
        store._omni_export_inventory_cron()
        store.write({"inventory_export_enabled": False})
        store.write({"inventory_export_enabled": True})

        self.assertTrue(store.inventory_full_sync_requested_at)
        self.assertFalse(FakeOmniAdapter.shared_exported_inventory, "no request before the cron")
        self.assertFalse(self._inventory_jobs(), "no queue job may be created")

        self.run_dispatch()

        exported = FakeOmniAdapter.shared_exported_inventory[0]
        self.assertEqual(list(exported), ["FULL-01"])
        self.assertEqual(exported["FULL-01"][0]["qty"], 4.0)
        self.assertFalse(self.queue_rows(store))

    def test_large_listing_fanout_logs_warning(self):
        """Large listing counts warn without dropping stock updates."""
        store = self.make_eligible(self.store)
        product = self._mapped(store, "Large listing fanout", "LISTING-0", qty=1, logged_at=self.clock.now)
        for i in range(1, 21):
            self.create_mapping(product, store, f"LISTING-{i}")
        logger = "odoo.addons.omni_core.models.omni_store_inventory"
        with self.assertLogs(logger, "WARNING") as warning:
            self.run_dispatch()
        self.assertIn("21 external mappings", warning.output[0])
        self.assertEqual(len(FakeOmniAdapter.shared_exported_inventory[0]), 21)

    def test_alias_failures_defer_once_and_preserve_refusal_alert(self):
        """A shared row backs off once and retains the refused listing's alert."""
        store = self.make_eligible(self.store)
        product = self._mapped(store, "Aliased product", "FAIL-X", qty=1, logged_at=self.clock.now)
        for code in ("FAIL-Y", "REFUSED", "DELIVERED"):
            self.create_mapping(product, store, code)
        FakeOmniAdapter.set_inventory_outcome(self._outcomes({
            "FAIL-X": ("failed", "timeout"), "FAIL-Y": ("failed", "server_busy"),
            "REFUSED": ("refused", "listing_unavailable"),
        }))
        self.run_dispatch()
        row = self.queue_row(store, product)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.last_error, "timeout")
        self.assertIn("REFUSED", self._refused_activity(store).note)

        self.clock.advance(61)
        FakeOmniAdapter.set_inventory_outcome(self._outcomes({"REFUSED": ("refused", "listing_unavailable")}))
        self.run_dispatch()
        self.assertFalse(self.queue_row(store, product))

    def test_change_sent_before_full(self):
        """A change row is selected before the full-sync rows of the same store."""
        store = self.make_eligible(self.store)
        changed = self._mapped(store, "Changed Product", "CHG-01", qty=1, logged_at=self.clock.now)
        full = self._mapped(store, "Full Product", "FULL-02", qty=2)
        store.write({"inventory_full_sync_requested_at": self.clock_start - timedelta(minutes=1)})

        self.env["omni.store"]._omni_inventory_ingest()
        rows = store._omni_inventory_select()
        self.assertEqual([row.product_id for row in rows], [changed, full])
        self.assertEqual([row.priority for row in rows], ["change", "full"])

        self.run_dispatch()

        self.assertEqual(
            set(FakeOmniAdapter.shared_exported_inventory[0]), {"CHG-01", "FULL-02"},
        )
        self.assertFalse(self.queue_rows(store))

    # --- outcomes ---------------------------------------------------------------------------

    def test_mixed_outcome_only_delivered_removed(self):
        """Only delivered and refused rows leave the queue; a failed row is retried after backoff."""
        store = self.make_eligible(self.store)
        good = self._mapped(store, "Good Product", "GOOD-01", qty=5, logged_at=self.clock.now)
        bad = self._mapped(store, "Bad Product", "BAD-01", qty=5, logged_at=self.clock.now)
        FakeOmniAdapter.set_inventory_outcome(
            self._outcomes({"GOOD-01": ("delivered", ""), "BAD-01": ("failed", "stock_update_unconfirmed")})
        )

        self.run_dispatch()

        self.assertFalse(self.queue_row(store, good))
        row = self.queue_row(store, bad)
        self.assertTrue(row)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.next_attempt_at, self.clock_start + timedelta(minutes=1))
        self.assertEqual(row.last_error, "stock_update_unconfirmed")
        self.assertFalse(self._inventory_jobs(), "a retry never becomes a queue job")

        FakeOmniAdapter.reset()
        self.clock.advance(59)
        self.run_dispatch()
        self.assertFalse(FakeOmniAdapter.shared_inventory_calls)
        self.assertEqual(self.queue_row(store, bad).attempts, 1)

        self.clock.advance(2)
        self.run_dispatch()
        self.assertEqual(FakeOmniAdapter.shared_inventory_calls, [["BAD-01"]])
        self.assertFalse(self.queue_row(store, bad))

    def test_refused_row_deleted_one_activity(self):
        """Refusals in separate requests and runs stay listed on one activity, without duplicates."""
        store = self.make_eligible(self.store)
        first = self._mapped(store, "Refused One", "REF-01", qty=1, logged_at=self.clock.now)
        FakeOmniAdapter.set_inventory_outcome(
            self._outcomes({"REF-01": ("refused", "invalid_external_code")})
        )
        self.run_dispatch()

        second = self._mapped(store, "Refused Two", "REF-02", qty=1, logged_at=self.clock.now)
        FakeOmniAdapter.reset()
        FakeOmniAdapter.set_inventory_outcome(
            self._outcomes({"REF-02": ("refused", "promotion_reserved_stock")})
        )
        self.run_dispatch()

        self.assertFalse(self.queue_row(store, first))
        self.assertFalse(self.queue_row(store, second))
        activity = self._refused_activity(store)
        self.assertEqual(len(activity), 1)
        self.assertIn("REF-01", activity.note)
        self.assertIn("invalid_external_code", activity.note)
        self.assertIn("REF-02", activity.note)
        self.assertIn("promotion_reserved_stock", activity.note)

        self.log_change(second, self.clock.now)
        self.run_dispatch()
        self.assertEqual(self._refused_activity(store), activity)
        self.assertEqual(activity.note.count("REF-02"), 1)

    def test_refused_list_is_capped_then_completed(self):
        """A note lists at most 20 new codes; codes left out are listed when they are refused again."""
        store = self.make_eligible(self.store)
        codes = [f"CAP-{index:02d}" for index in range(22)]
        products = [self._mapped(store, code, code, qty=1, logged_at=self.clock.now) for code in codes]
        FakeOmniAdapter.set_inventory_outcome(
            self._outcomes({code: ("refused", "promotion_reserved_stock") for code in codes})
        )
        self.run_dispatch()
        activity = self._refused_activity(store)
        self.assertEqual(len(activity), 1)
        self.assertIn("20 product code(s) refused", activity.note)
        self.assertIn("2 more not listed", activity.note)
        self.assertIn("CAP-19", activity.note)
        self.assertNotIn("CAP-20", activity.note)

        for product in products[20:]:
            self.log_change(product, self.clock.now)
        self.run_dispatch()
        self.assertEqual(self._refused_activity(store), activity)
        self.assertIn("CAP-20", activity.note)
        self.assertIn("CAP-21", activity.note)
        self.assertEqual(activity.note.count("CAP-00"), 1)

    def test_refused_activity_done_by_user_starts_a_new_list(self):
        """Once a user marks the activity done, the next refusal opens a fresh one for that code only."""
        store = self.make_eligible(self.store)
        first = self._mapped(store, "Done One", "DONE-01", qty=1, logged_at=self.clock.now)
        FakeOmniAdapter.set_inventory_outcome(
            self._outcomes({"DONE-01": ("refused", "invalid_external_code")})
        )
        self.run_dispatch()
        self._refused_activity(store).action_feedback()
        self.assertFalse(self._refused_activity(store))

        second = self._mapped(store, "Done Two", "DONE-02", qty=1, logged_at=self.clock.now)
        FakeOmniAdapter.reset()
        FakeOmniAdapter.set_inventory_outcome(
            self._outcomes({"DONE-02": ("refused", "invalid_external_code")})
        )
        self.run_dispatch()
        activity = self._refused_activity(store)
        self.assertEqual(len(activity), 1)
        self.assertIn("DONE-02", activity.note)
        self.assertNotIn("DONE-01", activity.note)
        self.assertFalse(self.queue_row(store, first))
        self.assertFalse(self.queue_row(store, second))

    def test_upsert_mapping_queries_do_not_grow_with_stores(self):
        """One mapping lookup serves all stores and each store queues its company's share."""
        companies = self.company | self.company_b
        stores = self.env["omni.store"].create([
            {
                "name": f"Batch Mapping Store {index}",
                "channel": "none",
                "state": "active",
                "company_id": companies[index % len(companies)].id,
            }
            for index in range(8)
        ])
        product_a, product_b = self.env["product.product"].create([
            {"name": "Batch Mapping A", "company_id": False},
            {"name": "Batch Mapping B", "company_id": False},
        ])
        for store in stores:
            self.create_mapping(product_a, store, "BATCH-A")
            self.create_mapping(product_b, store, "BATCH-B")
        self.create_mapping(product_a, stores[0], "BATCH-ALIAS")
        expected_by_company = {self.company.id: product_a, self.company_b.id: product_b}
        batch = {
            "logged_at_by_product": {},
            "pending_by_product": {},
            "batch_times": (self.clock.now, self.clock.now),
            "bom_changed_ids": set(),
            "affected_by_company": {
                company_id: {product.id} for company_id, product in expected_by_company.items()
            },
        }

        def lookup_queries(selected_stores):
            self.env.flush_all()
            self.env.invalidate_all()
            before = self.env.cr.sql_log_count
            stores._omni_inventory_upsert_changes(selected_stores, batch)
            # Each store still runs one queue upsert.
            return self.env.cr.sql_log_count - before - len(selected_stores)

        single = lookup_queries(stores[:1])
        multiple = lookup_queries(stores)
        for store in stores:
            self.assertEqual(self.queue_rows(store).product_id, expected_by_company[store.company_id.id])
        self.assertEqual(multiple, single, f"Lookup queries for eight stores: {multiple}, for one: {single}")

    def test_drop_stale_query_count_does_not_grow_with_rows(self):
        """Checking 30 or 120 queued rows for staleness costs the same handful of queries."""
        store = self.make_eligible(self.store)

        def drop_stale_queries():
            self.env.flush_all()
            self.env.invalidate_all()
            before = self.env.cr.sql_log_count
            store._omni_inventory_drop_stale()
            return self.env.cr.sql_log_count - before

        for index in range(30):
            product = self._mapped(store, f"Stale Q {index}", f"STQ-{index:03d}", qty=1)
            self.add_queue_row(store, product)
        used_30 = drop_stale_queries()
        self.assertLess(used_30, 15, f"drop_stale used {used_30} queries for 30 rows")
        self.assertEqual(len(self.queue_rows(store)), 30)

        for index in range(30, 120):
            product = self._mapped(store, f"Stale Q {index}", f"STQ-{index:03d}", qty=1)
            self.add_queue_row(store, product)
        used_120 = drop_stale_queries()
        self.assertLessEqual(
            used_120, used_30 + 2, f"drop_stale used {used_120} queries for 120 rows, {used_30} for 30",
        )
        self.assertEqual(len(self.queue_rows(store)), 120)
        self.assertFalse(
            self.env.cache.contains_field(self.env["product.product"]._fields["active"]),
            "no queued product was read through the ORM to decide",
        )

    def test_drop_stale_removes_only_stale_rows(self):
        """Archived products, archived templates and unmapped products leave; the rest stays."""
        store = self.make_eligible(self.store)
        keep = self._mapped(store, "Stale Keep", "STK-01", qty=1)
        archived = self._mapped(store, "Stale Archived", "STK-02", qty=1)
        archived_tmpl = self._mapped(store, "Stale Template", "STK-03", qty=1)
        unmapped = self.create_product("Stale Unmapped")
        for product in (keep, archived, archived_tmpl, unmapped):
            self.add_queue_row(store, product)
        archived.active = False
        archived_tmpl.product_tmpl_id.active = False

        store._omni_inventory_drop_stale()

        self.assertEqual(self.queue_rows(store).product_id, keep)

    def test_failed_backoff_unblocks_healthy(self):
        """Backoff delays grow 1, 2, 4 then 15 minutes and never block the row behind the batch."""
        store = self.make_eligible(self.store)
        old = self.clock_start - timedelta(minutes=10)
        oldest = self._mapped(store, "Old 00", "OLD-00", qty=1, logged_at=old)
        for index in range(1, 50):
            self._mapped(store, f"Old {index:02d}", f"OLD-{index:02d}", qty=1, logged_at=old)
        healthy = self._mapped(store, "Healthy", "HLT-01", qty=1, logged_at=self.clock.now)

        def oldest_always_fails(adapter, codes, index):
            del adapter, index
            return {
                code: ("failed", "server_busy") if code.startswith("OLD-") else ("delivered", "")
                for code in codes
            }

        FakeOmniAdapter.set_inventory_outcome(oldest_always_fails)
        self.run_dispatch()

        row = self.queue_row(store, oldest)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.first_seen, old, "first_seen never moves on a retry")
        self.assertEqual(row.next_attempt_at, self.clock_start + timedelta(minutes=1))
        self.assertFalse(self.queue_row(store, healthy), "the row behind the batch was still sent")

        for minutes, attempts in ((1, 2), (2, 3), (4, 4), (8, 5)):
            self.clock.advance(minutes * 60)
            FakeOmniAdapter.reset()
            FakeOmniAdapter.set_inventory_outcome(oldest_always_fails)
            self.run_dispatch()
            row = self.queue_row(store, oldest)
            self.assertEqual(row.attempts, attempts)
            self.assertEqual(row.first_seen, old)
            self.assertEqual(
                row.next_attempt_at,
                self.clock.now + timedelta(minutes=min(2 ** (attempts - 1), 15)),
            )

        self.clock.advance(15 * 60)
        FakeOmniAdapter.reset()
        FakeOmniAdapter.set_inventory_outcome(oldest_always_fails)
        self.run_dispatch()
        row = self.queue_row(store, oldest)
        self.assertEqual(row.attempts, 6)
        self.assertEqual(row.next_attempt_at, self.clock.now + timedelta(minutes=15))

    @mute_logger("odoo.sql_db")
    def test_payload_error_rolls_back_only_that_product(self):
        """An SQL failure building one payload must leave its own transaction usable."""
        store = self.make_eligible(self.store)
        peer = self._second_store()
        bad = self._mapped(store, "Bad Payload", "BAD", qty=1, logged_at=self.clock.now)
        healthy = self._mapped(store, "Healthy Payload", "OK", qty=1, logged_at=self.clock.now)
        other = self._mapped(peer, "Peer Payload", "PEER", qty=1, logged_at=self.clock.now)
        to_tracked = type(bad)._omni_is_inventory_tracked

        def fail_one(product):
            if product == bad:
                product.env.cr.execute("SELECT 1 / 0")
            return to_tracked(product)

        logger = "odoo.addons.omni_core.models.omni_store_inventory"
        with patch.object(type(bad), "_omni_is_inventory_tracked", fail_one), self.assertLogs(logger, "WARNING"):
            self.run_dispatch()
        row = self.queue_row(store, bad)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.last_error, "DivisionByZero")
        self.assertFalse(self.queue_row(store, healthy))
        self.assertFalse(self.queue_row(peer, other))

    @mute_logger("odoo.sql_db")
    def test_payload_mapping_batch_error_isolates_bad_product(self):
        """A SQL failure in batched mapping lookup falls back per product so healthy rows and peer stores still send."""
        store = self.make_eligible(self.store)
        peer = self._second_store()
        bad = self._mapped(store, "Bad Mapping", "BAD-MAP", qty=1, logged_at=self.clock.now)
        healthy = self._mapped(store, "Healthy Mapping", "OK-MAP", qty=2, logged_at=self.clock.now)
        other = self._mapped(peer, "Peer Mapping", "PEER-MAP", qty=3, logged_at=self.clock.now)
        mapping_cls = type(self.env["omni.external.mapping"])
        orig_search_read = mapping_cls.search_read

        def fail_bad_mapping(records, *args, **kwargs):
            domain = args[0] if args else kwargs.get("domain")
            if ("store_id", "=", store.id) in (domain or ()):
                for leaf in domain or ():
                    if isinstance(leaf, (list, tuple)) and len(leaf) == 3 and leaf[0] == "res_id":
                        targets = leaf[2] if isinstance(leaf[2], (list, tuple, set)) else [leaf[2]]
                        if bad.id in targets:
                            records.env.cr.execute("SELECT 1 / 0")
            return orig_search_read(records, *args, **kwargs)

        logger = "odoo.addons.omni_core.models.omni_store_inventory"
        with patch.object(mapping_cls, "search_read", fail_bad_mapping), self.assertLogs(logger, "WARNING"):
            self.run_dispatch()
        row = self.queue_row(store, bad)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.last_error, "DivisionByZero")
        self.assertFalse(self.queue_row(store, healthy))
        self.assertFalse(self.queue_row(peer, other))
        exported_codes = {code for batch in FakeOmniAdapter.shared_exported_inventory for code in batch}
        self.assertEqual(exported_codes, {"OK-MAP", "PEER-MAP"})

    @mute_logger("odoo.sql_db")
    def test_payload_qty_batch_error_isolates_bad_product(self):
        """A SQL failure in batched qty lookup falls back per product so healthy rows and peer stores still send."""
        store = self.make_eligible(self.store)
        peer = self._second_store()
        bad = self._mapped(store, "Bad Qty", "BAD-QTY", qty=1, logged_at=self.clock.now)
        healthy = self._mapped(store, "Healthy Qty", "OK-QTY", qty=2, logged_at=self.clock.now)
        other = self._mapped(peer, "Peer Qty", "PEER-QTY", qty=3, logged_at=self.clock.now)
        product_cls = type(bad)
        orig_read = product_cls.read

        def fail_bad_qty(records, *args, **kwargs):
            field_names = args[0] if args else kwargs.get("fields")
            if field_names and "free_qty" in field_names and bad.id in records.ids:
                records.env.cr.execute("SELECT 1 / 0")
            return orig_read(records, *args, **kwargs)

        logger = "odoo.addons.omni_core.models.omni_store_inventory"
        with patch.object(product_cls, "read", fail_bad_qty), self.assertLogs(logger, "WARNING"):
            self.run_dispatch()
        row = self.queue_row(store, bad)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.last_error, "DivisionByZero")
        self.assertFalse(self.queue_row(store, healthy))
        self.assertFalse(self.queue_row(peer, other))
        exported_codes = {code for batch in FakeOmniAdapter.shared_exported_inventory for code in batch}
        self.assertEqual(exported_codes, {"OK-QTY", "PEER-QTY"})

    def test_new_stock_does_not_restart_failed_backoff(self):
        """A persistently failing code retries on schedule while new quantities accumulate."""
        store = self.make_eligible(self.store)
        product = self._mapped(store, "Failing Code", "FAIL", qty=1, logged_at=self.clock.now)
        FakeOmniAdapter.set_inventory_outcome(self._outcomes({"FAIL": ("failed", "unexpected_remote_error")}))
        self.run_dispatch()
        row = self.queue_row(store, product)
        next_attempt = row.next_attempt_at
        revision = row.revision

        self.clock.advance(30)
        self.log_change(product, self.clock.now)
        self.run_dispatch()
        row.invalidate_recordset()
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.next_attempt_at, next_attempt)
        self.assertGreater(row.revision, revision)

    def test_legacy_inventory_adapter_outcomes(self):
        """Legacy adapters report only failed items; omitted codes were delivered."""
        class LegacyAdapter(OmniAdapter):  # pylint: disable=abstract-method
            """Adapter with the inventory API used before the dispatcher."""

            def export_inventory(self, data):
                return [("BAD", "error"), ("FAILED", False, "error"), ("OK", True, "")]

        adapter = LegacyAdapter(self.store)
        self.assertEqual(list(adapter.iter_export_inventory(dict.fromkeys(("OK", "BAD", "FAILED", "OMITTED")))), [
            [("OK", "delivered", ""), ("BAD", "failed", "error"),
             ("FAILED", "failed", "error"), ("OMITTED", "delivered", "")],
        ])

    def test_transient_failure_stops_store_for_the_run(self):
        """A request that fails for the whole shop must not fail every later batch in the same run."""
        store = self.make_eligible(self.store)
        old = self.clock_start - timedelta(minutes=10)
        rows = []
        for index in range(INVENTORY_BATCH_SIZE + 20):
            product = self._mapped(store, f"Burn {index:03d}", f"BRN-{index:03d}", qty=1)
            rows.append(self.add_queue_row(
                store, product, first_seen=old + timedelta(seconds=index), pending_since=old,
            ))
        FakeOmniAdapter.reset()
        FakeOmniAdapter.set_inventory_outcome(lambda adapter, codes, index: RuntimeError("ShopeeTokenBusy"))

        self.run_dispatch()

        self.assertEqual(len(FakeOmniAdapter.shared_inventory_calls), 1, "one failing request, then the shop rests")
        self.assertEqual({row.attempts for row in rows[:INVENTORY_BATCH_SIZE]}, {1})
        self.assertEqual({row.attempts for row in rows[INVENTORY_BATCH_SIZE:]}, {0})

    def test_no_adapter_does_not_burn_backlog(self):
        """A shop without an adapter backs off one batch per run, not its whole backlog."""
        store = self.make_eligible(self.store)
        old = self.clock_start - timedelta(minutes=10)
        rows = []
        for index in range(INVENTORY_BATCH_SIZE + 20):
            product = self._mapped(store, f"NoAd {index:03d}", f"NOA-{index:03d}", qty=1)
            rows.append(self.add_queue_row(
                store, product, first_seen=old + timedelta(seconds=index), pending_since=old,
            ))

        def no_adapter(store_self):
            raise OmniError(store_self.env._("No adapter configured for channel '%s'", store_self.channel))

        with patch.object(type(self.env["omni.store"]), "_omni_adapter_class", no_adapter):
            self.run_dispatch()

        self.assertEqual({row.attempts for row in rows[:INVENTORY_BATCH_SIZE]}, {1})
        self.assertEqual({row.attempts for row in rows[INVENTORY_BATCH_SIZE:]}, {0})

    def test_export_button_refuses_ineligible_store(self):
        """The button tells the manager when nothing can be queued; the hourly cron stays silent."""
        store = self.make_eligible(self.store)
        store.write({"inventory_full_sync_requested_at": False})
        store.write({"inventory_export_enabled": False})
        store.write({"inventory_full_sync_requested_at": False})

        with self.assertRaises(UserError):
            store.action_omni_export_inventory()
        self.assertFalse(store.inventory_full_sync_requested_at)
        self.assertFalse(store._omni_export_inventory_cron())

        store.write({"inventory_export_enabled": True})
        store.write({"inventory_full_sync_requested_at": False})
        store.action_omni_export_inventory()
        self.assertTrue(store.inventory_full_sync_requested_at)

    def test_refused_note_counts_listed_codes_and_names_the_rest(self):
        """The note counts the codes it lists and says how many were left out."""
        store = self.make_eligible(self.store)
        codes = [f"MORE-{index:02d}" for index in range(23)]
        for code in codes:
            self._mapped(store, code, code, qty=1, logged_at=self.clock.now)
        FakeOmniAdapter.set_inventory_outcome(
            self._outcomes({code: ("refused", "promotion_reserved_stock") for code in codes})
        )
        self.run_dispatch()

        note = self._refused_activity(store).note
        self.assertIn("20 product code(s) refused", note)
        self.assertIn("3 more not listed", note)
        self.assertEqual(note.count("promotion_reserved_stock"), 20)

    def test_refused_keeps_row_changed_since_read(self):
        """A refusal for a code whose stock changed again meanwhile keeps the new row, and is still noted."""
        store = self.make_eligible(self.store)
        product = self._mapped(store, "Refused Moved", "MOVED-01", qty=1, logged_at=self.clock.now)

        def refuse_after_new_change(adapter, codes, index):
            del adapter, index
            self.env.cr.execute("UPDATE omni_inventory_queue SET revision = revision + 1")
            return {code: ("refused", "promotion_reserved_stock") for code in codes}

        FakeOmniAdapter.set_inventory_outcome(refuse_after_new_change)
        self.run_dispatch()

        self.assertTrue(self.queue_row(store, product), "the newer change is not lost")
        self.assertIn("MOVED-01", self._refused_activity(store).note)

    def test_late_alert_does_not_rewrite_unchanged_note(self):
        """Refreshing the late alert with the same numbers leaves the activity record alone."""
        store = self.make_eligible(self.store)
        product = self._mapped(store, "Late Same", "LATES-01", qty=1)
        self.add_queue_row(
            store, product, first_seen=self.clock_start - timedelta(minutes=10),
            pending_since=self.clock_start, next_attempt_at=self.clock_start + timedelta(hours=1),
        )
        stats = store._omni_inventory_late_stats()
        activity = store._omni_inventory_alert_late(stats)
        self.env.flush_all()
        self.env.cr.execute("UPDATE mail_activity SET write_date = %s WHERE id = %s", (self.clock_start, activity.id))
        activity.invalidate_recordset()

        store._omni_inventory_alert_late(stats)
        self.assertEqual(activity.write_date, self.clock_start, "same text must not be written again")

        self.clock.advance(5 * 60)
        store._omni_inventory_alert_late(store._omni_inventory_late_stats())
        self.assertGreater(activity.write_date, self.clock_start, "a changed text is still written")

    def test_budget_exhausted_keeps_backoff(self):
        """A run that stops on the budget still records the backoff of the failed row."""
        store = self.make_eligible(self.store)
        product = self._mapped(store, "Budget Product", "BUD-01", qty=1, logged_at=self.clock.now)
        FakeOmniAdapter.set_inventory_outcome(self._outcomes({"BUD-01": ("failed", "busy")}))
        # The first request eats more time than the run has, so the loop stops right after applying.
        FakeOmniAdapter.set_inventory_delay(120.0)
        self.budget = timedelta(seconds=60)

        self.run_dispatch()

        row = self.queue_row(store, product)
        self.assertTrue(row)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.next_attempt_at, self.clock.now + timedelta(minutes=1))
        self.assertGreaterEqual(len(self.commit_calls), 1)

    # --- lateness ---------------------------------------------------------------------------

    def test_late_alert_from_log_time(self):
        """A change logged at 10:00 and delivered at 10:08 raises a late activity."""
        store = self.make_eligible(self.store)
        self._mapped(store, "Late Product", "LATE-01", qty=3, logged_at=self.clock_start)
        self.clock.advance(8 * 60)

        self.run_dispatch()

        activity = self._late_activity(store)
        self.assertEqual(len(activity), 1)
        self.assertIn("pushed late", activity.note)
        self.assertFalse(self.queue_rows(store))

    def test_late_alert_pending_not_auto_done(self):
        """The late activity stays open, and a later lateness updates the same activity."""
        store = self.make_eligible(self.store)
        product = self._mapped(store, "Pending Late", "PLATE-01", qty=1, logged_at=self.clock_start)
        FakeOmniAdapter.set_inventory_outcome(self._outcomes({"PLATE-01": ("failed", "busy")}))
        self.clock.advance(9 * 60)

        self.run_dispatch()

        activity = self._late_activity(store)
        self.assertEqual(len(activity), 1)
        self.assertFalse(activity.date_done, "a late activity is never completed by the dispatcher")
        self.assertEqual(activity.user_id, store._omni_alert_user("late"))
        self.assertIn("still waiting", activity.note)
        first_note = activity.note

        FakeOmniAdapter.reset()
        FakeOmniAdapter.set_inventory_outcome(self._outcomes({"PLATE-01": ("failed", "busy")}))
        self.clock.advance(16 * 60)
        self.run_dispatch()

        self.assertEqual(len(self._late_activity(store)), 1)
        activity.invalidate_recordset()
        self.assertNotEqual(activity.note, first_note, "the same activity is refreshed in place")
        self.assertTrue(self.queue_row(store, product))

    def test_late_alert_with_only_deferred_retries(self):
        """A shop whose every row is deferred still gets one late activity, without any request."""
        store = self.make_eligible(self.store)
        other = self._second_store()
        product = self._mapped(store, "Deferred Product", "DEF-01", qty=1, logged_at=self.clock_start)
        other_product = self._mapped(other, "Deferred Other", "DEF-02", qty=1, logged_at=self.clock_start)
        deferred_at = self.clock_start + timedelta(minutes=7)
        for row_store, row_product in ((store, product), (other, other_product)):
            self.add_queue_row(
                row_store, row_product,
                first_seen=self.clock_start,
                pending_since=self.clock_start,
                next_attempt_at=deferred_at,
                attempts=1,
                last_error="Timeout",
            )
        self.env["omni.inventory.change"].search([]).unlink()

        self.clock.advance(6 * 60)
        self.run_dispatch()

        self.assertFalse(FakeOmniAdapter.shared_exported_inventory, "nothing is due yet")
        self.assertEqual(len(self._late_activity(store)), 1)
        self.assertEqual(len(self._late_activity(other)), 1)
        self.assertEqual(self.queue_row(store, product).first_seen, self.clock_start)

        FakeOmniAdapter.reset()
        self.run_dispatch()
        self.assertEqual(len(self._late_activity(store)), 1, "the second pass updates, never adds")
        self.assertEqual(len(self._late_activity(other)), 1)

    def test_late_alert_when_budget_runs_out(self):
        """A store that never gets a turn because the budget is gone is still flagged late."""
        store = self.make_eligible(self.store)
        other = self._second_store()
        self._mapped(store, "Spent Product", "SPENT-01", qty=1, logged_at=self.clock_start)
        self._mapped(other, "Starved Product", "STRV-01", qty=1, logged_at=self.clock_start)
        self.clock.advance(10 * 60)
        self.budget = timedelta(seconds=0)

        self.run_dispatch()

        self.assertEqual(len(self._late_activity(store)), 1)
        self.assertEqual(len(self._late_activity(other)), 1)
        self.assertFalse(FakeOmniAdapter.shared_exported_inventory)

    def test_deferred_store_flagged_late_during_slow_request(self):
        """A store with only deferred rows becomes late during another store's slow request."""
        deferred = self.make_eligible(self.store)
        holding = self._second_store("Holding Store")
        product = self._mapped(deferred, "Deferred Late", "DLATE-01", qty=1)
        self.add_queue_row(
            deferred, product,
            first_seen=self.clock_start,
            pending_since=self.clock_start,
            next_attempt_at=self.clock_start + timedelta(minutes=10),
            attempts=1,
            last_error="Timeout",
        )
        self._mapped(holding, "Holding Product", "HOLD-01", qty=1, logged_at=self.clock.now)
        FakeOmniAdapter.set_inventory_delay(lambda adapter: 19.0 if adapter.store == holding else 0.0)

        self.clock.advance(4 * 60 + 50)
        self.run_dispatch()

        self.assertEqual(
            len(self._late_activity(deferred)), 1,
            "the deferred store is flagged in the same run it crossed five minutes",
        )
        self.assertNotIn("DLATE-01", {
            code for call in FakeOmniAdapter.shared_inventory_calls for code in call
        })

    # --- rotation and load ------------------------------------------------------------------

    def test_slow_requests_rotate(self):
        """A 19-second shop never delays the second shop's push by more than one request."""
        slow = self.make_eligible(self.store)
        fast = self._second_store("Fast Store")
        slow_product = self._mapped(slow, "Slow Product", "SLOW-01", qty=10, logged_at=self.clock.now)
        fast_product = self._mapped(fast, "Fast Product", "FAST-01", qty=0, logged_at=self.clock.now)

        FakeOmniAdapter.set_inventory_delay(lambda adapter: 19.0 if adapter.store == slow else 0.0)
        self.run_dispatch()

        order = [call[0] for call in FakeOmniAdapter.shared_inventory_calls]
        self.assertLessEqual(order.index("FAST-01"), 1, "the second shop sends within one request")
        self.assertFalse(self.queue_row(slow, slow_product))
        self.assertFalse(self.queue_row(fast, fast_product))

    def test_load_500_two_shops(self):
        """500 changes over two shops, the first one slow, are all delivered or flagged late."""
        stores = [self.make_eligible(self.store), self._second_store("Load Store")]
        for index in range(250):
            for store in stores:
                product = self.create_product(f"Load {store.id} {index}")
                self.create_mapping(product, store, f"{store.id}-{index:03d}")
                self.set_qty(product, index, location=self.store_location(store))
                self.log_change(product, self.clock_start)
        FakeOmniAdapter.set_inventory_chunk_size(50)
        FakeOmniAdapter.set_inventory_delay(
            lambda adapter: 19.0 if adapter.store == stores[0] else 0.5
        )

        self.run_dispatch()

        self.assertFalse(self.queue_rows(), "every change was delivered within the budget")
        self.assertGreaterEqual(len(self.commit_calls), 2)
        self.assertLessEqual(self.clock.now - self.clock_start, timedelta(minutes=5))
        self.assertFalse(self._late_activity(stores[0]))

    def test_token_busy_rotates(self):
        """A shop failing on a busy token lock does not stop the other shop's push."""
        busy = self.make_eligible(self.store)
        healthy = self._second_store("Healthy Store")
        busy_product = self._mapped(busy, "Busy Product", "BUSY-01", qty=4, logged_at=self.clock_start)
        self.clock.advance(6 * 60)
        healthy_product = self._mapped(healthy, "Healthy Product", "HLTY-01", qty=1, logged_at=self.clock.now)

        FakeOmniAdapter.set_inventory_outcome(
            lambda adapter, codes, index: RuntimeError("ShopeeTokenBusy") if "BUSY-01" in codes else None
        )
        self.run_dispatch()

        row = self.queue_row(busy, busy_product)
        self.assertTrue(row)
        self.assertEqual(row.last_error, "RuntimeError")
        self.assertFalse(self.queue_row(healthy, healthy_product))
        self.assertEqual(len(self._late_activity(busy)), 1)
        self.assertFalse(self._late_activity(healthy))

    def test_delivered_result_kept_when_later_request_fails(self):
        """A delivered batch is applied before the failing request of the same shop."""
        store = self.make_eligible(self.store)
        first = self._mapped(store, "Kept Product", "KEPT-01", qty=1, logged_at=self.clock.now)
        second = self._mapped(store, "Lost Product", "LOST-01", qty=1, logged_at=self.clock.now)
        FakeOmniAdapter.set_inventory_chunk_size(1)
        FakeOmniAdapter.set_inventory_outcome(
            lambda adapter, codes, index: TimeoutError("boom") if index == 1 else None
        )

        self.run_dispatch()

        self.assertFalse(self.queue_row(store, first), "the finished request is applied first")
        row = self.queue_row(store, second)
        self.assertTrue(row)
        self.assertEqual(row.last_error, "TimeoutError")

    # --- stale rows and eligibility ---------------------------------------------------------

    def test_untracked_batch_does_not_drop_store(self):
        """50 untracked rows ahead of a tracked product still let it be pushed this run."""
        store = self.make_eligible(self.store)
        old = self.clock_start - timedelta(minutes=10)
        for index in range(50):
            product = self.create_product(f"Consumable {index}", is_storable=False)
            self.create_mapping(product, store, f"CONS-{index:02d}")
            self.add_queue_row(store, product, first_seen=old, pending_since=old)
        tracked = self._mapped(store, "Tracked Behind", "TRACK-01", qty=3)
        self.add_queue_row(store, tracked, first_seen=self.clock.now, pending_since=self.clock.now)

        self.run_dispatch()

        self.assertIn("TRACK-01", FakeOmniAdapter.shared_exported_inventory[0])
        self.assertFalse(self.queue_rows(store))

    def test_full_sync_skips_deleted_mapped_product(self):
        """A mapping whose product was deleted must not abort ingest for other mapped products."""
        store = self.make_eligible(self.store)
        ghost = self._mapped(store, "Ghost Product", "GHOST-01", qty=1)
        healthy = self._mapped(store, "Healthy Product", "HLTH-01", qty=2)
        self.env["stock.quant"].search([("product_id", "=", ghost.id)]).unlink()
        ghost.unlink()
        store.write({"inventory_full_sync_requested_at": self.clock.now})
        self.env["omni.store"]._omni_inventory_ingest()
        self.assertTrue(self.queue_row(store, healthy))
        self.run_dispatch()
        self.assertIn("HLTH-01", FakeOmniAdapter.shared_exported_inventory[0])

    def test_no_adapter_store_backoff_without_aborting_peers(self):
        """A store without an adapter backs off instead of aborting rotation for other stores."""
        healthy = self.make_eligible(self.store)
        healthy_product = self._mapped(healthy, "Peer Product", "PEER-01", qty=2, logged_at=self.clock.now)
        broken = self.env["omni.store"].create({
            "name": "Broken Adapter Store",
            "channel": "none",
            "state": "active",
            "company_id": self.company.id,
        })
        self.make_eligible(broken)
        broken_product = self._mapped(broken, "Broken Product", "BRK-01", qty=1, logged_at=self.clock.now)

        def adapter_for_store(store_self):
            if store_self.id == broken.id:
                raise OmniError(
                    store_self.env._("No adapter configured for channel '%s'", store_self.channel),
                )
            return FakeOmniAdapter

        with patch.object(type(self.env["omni.store"]), "_omni_adapter_class", adapter_for_store):
            self.run_dispatch()

        broken_row = self.queue_row(broken, broken_product)
        self.assertTrue(broken_row)
        self.assertEqual(broken_row.last_error, "no_adapter_configured")
        self.assertFalse(self.queue_row(healthy, healthy_product))
        self.assertIn("PEER-01", FakeOmniAdapter.shared_exported_inventory[0])

    def test_delivered_only_late_shows_delay(self):
        """A delivered-only late push must not report zero minutes in the late activity."""
        store = self.make_eligible(self.store)
        old = self.clock_start - timedelta(minutes=8)
        product = self._mapped(store, "Delivered Late", "DLV-01", qty=1)
        self.add_queue_row(store, product, first_seen=old, pending_since=old)
        FakeOmniAdapter.set_inventory_outcome(self._outcomes({"DLV-01": ("delivered", "")}))
        self.run_dispatch()
        activity = self._late_activity(store)
        self.assertEqual(len(activity), 1)
        self.assertIn("8 minute", activity.note)

    def test_unmapped_after_queue_dropped(self):
        """Unmapping, archiving the variant or archiving the template drops the row silently."""
        store = self.make_eligible(self.store)
        old = self.clock_start - timedelta(minutes=30)
        unmapped = self._mapped(store, "Unmapped", "UNM-01", qty=1, logged_at=old)
        archived_variant = self._mapped(store, "Archived Variant", "ARC-01", qty=1, logged_at=old)
        archived_template = self._mapped(store, "Archived Template", "ARC-02", qty=1, logged_at=old)
        for product in (unmapped, archived_variant, archived_template):
            self.add_queue_row(store, product, first_seen=old, pending_since=old)

        self.env["omni.external.mapping"].search([
            ("store_id", "=", store.id),
            ("res_id", "=", unmapped.id),
            ("res_model", "=", "product.product"),
        ]).unlink()
        archived_variant.product_tmpl_id.product_variant_ids.filtered(
            lambda variant: variant.id == archived_variant.id
        ).write({"active": False})
        archived_template.product_tmpl_id.write({"active": False})

        self.run_dispatch()

        self.assertFalse(self.queue_rows(store), "every stale row is dropped")
        self.assertFalse(FakeOmniAdapter.shared_exported_inventory, "the adapter is never called")
        self.assertFalse(self._late_activity(store), "stale rows are not counted as late")

    def test_ineligible_store_not_sent(self):
        """A store turned off or archived after queueing neither sends nor keeps its rows."""
        store = self.make_eligible(self.store)
        product = self._mapped(store, "Ineligible", "INEL-01", qty=1)
        self.add_queue_row(store, product)

        store.write({"inventory_export_enabled": False})
        self.run_dispatch()
        self.assertFalse(FakeOmniAdapter.shared_exported_inventory)
        self.assertFalse(self.queue_rows(store))

        store.write({"inventory_export_enabled": True})
        store.write({"state": "inactive"})
        self.add_queue_row(store, product)
        FakeOmniAdapter.reset()
        self.run_dispatch()
        self.assertFalse(FakeOmniAdapter.shared_exported_inventory)
        self.assertFalse(self.queue_rows(store))

    # --- clean context (F11) ----------------------------------------------------------------

    def test_company_and_clean_context(self):
        """A company-B shop reads company-B stock under a server-chosen, caller-free context."""
        location_b = self.env["stock.location"].create({
            "name": "Company B Dispatch Stock",
            "usage": "internal",
            "company_id": self.company_b.id,
        })
        store_b = self.env["omni.store"].create({
            "name": "Company B Store",
            "channel": "none",
            "state": "active",
            "company_id": self.company_b.id,
        })
        self.make_eligible(store_b, location=location_b)
        product_b = self.create_product("Company B Product", company=self.company_b)
        self.create_mapping(product_b, store_b, "CB-01")
        self.env["stock.quant"]._update_available_quantity(product_b, location_b, 7)
        self.log_change(product_b, self.clock.now)

        caller_env = self.env(context=dict(
            self.env.context,
            lang="vi_VN",
            tz="Asia/Ho_Chi_Minh",
            allowed_company_ids=[self.company.id],
        ))
        caller_env["omni.store"]._omni_inventory_dispatch_cron()

        exported = FakeOmniAdapter.shared_exported_inventory[0]
        self.assertEqual(list(exported), ["CB-01"])
        self.assertEqual(exported["CB-01"][0]["qty"], 7.0)
        seen = FakeOmniAdapter.shared_inventory_contexts[0]
        self.assertEqual(seen["company_id"], self.company_b.id)
        self.assertEqual(seen["context"].get("company_id"), self.company_b.id)
        self.assertEqual(seen["context"].get("allowed_company_ids"), [self.company_b.id])
        self.assertNotEqual(seen["context"].get("lang"), "vi_VN")
        self.assertNotEqual(seen["context"].get("tz"), "Asia/Ho_Chi_Minh")

    # --- the cron context (F4) --------------------------------------------------------------

    def test_commit_keeps_cron_context(self):
        """The commit runs on the cron environment carrying all three cron keys (F4)."""
        store = self.make_eligible(self.store)
        product = self._mapped(store, "Cron Context", "CRON-01", qty=1, logged_at=self.clock.now)

        cron = self.env.ref("omni_core.ir_cron_omni_inventory_dispatch")
        progress = cron._add_progress()[1]
        cron_env = self.env(context=dict(
            self.env.context,
            ir_cron_progress_id=progress.id,
            cron_id=cron.id,
            cron_end_time=float("inf"),
        ))
        commit_contexts = []
        budgets = iter([600.0, 600.0, 600.0, 0.0])

        def fake_commit_progress(cron_self, processed=0, *, remaining=None, deactivate=False):
            del processed, remaining, deactivate
            commit_contexts.append(dict(cron_self.env.context))
            return next(budgets, 0.0)

        with patch.object(type(self.env["ir.cron"]), "_commit_progress", fake_commit_progress):
            cron_env["omni.store"]._omni_inventory_dispatch_cron()

        keys = {"ir_cron_progress_id", "cron_id", "cron_end_time"}
        self.assertTrue(commit_contexts, "the dispatcher must commit through the cron environment")
        for context in commit_contexts:
            self.assertTrue(keys <= set(context), f"missing cron keys: {keys - set(context)}")
        self.assertEqual(commit_contexts[0]["cron_id"], cron.id)
        # The first request was sent, then the finite budget stopped the loop.
        self.assertEqual(len(FakeOmniAdapter.shared_inventory_calls), 1)
        self.assertFalse(self.queue_row(store, product))

        adapter_context = FakeOmniAdapter.shared_inventory_contexts[0]["context"]
        self.assertFalse(keys & set(adapter_context), "the cron keys never reach the adapter")

    def test_limited_budget_blocks_next_request(self):
        """A finite budget returned by the commit stops the dispatcher before the next request."""
        store = self.make_eligible(self.store)
        for index in range(3):
            self._mapped(store, f"Budget {index}", f"BGT-{index}", qty=index, logged_at=self.clock.now)
        FakeOmniAdapter.set_inventory_chunk_size(1)
        self.budget = timedelta(seconds=10)

        self.run_dispatch()

        self.assertLessEqual(len(FakeOmniAdapter.shared_inventory_calls), 1)
        self.assertTrue(self.queue_rows(store))

    def test_failing_listing_rotates_and_does_not_block_siblings(self):
        """A persistently failing listing rotates behind healthy siblings across retries."""
        store = self.make_eligible(self.store)
        prod_two = self._mapped(store, "Two Rotate", "FAIL-1", qty=2, logged_at=self.clock.now)
        self.create_mapping(prod_two, store, "OK-2")
        FakeOmniAdapter.set_inventory_chunk_size(1)
        FakeOmniAdapter.set_inventory_outcome(self._outcomes({
            "FAIL-1": ("failed", "timeout"),
            "FAIL-A": ("failed", "timeout"),
            "FAIL-B": ("failed", "timeout"),
        }))

        spent = [False]

        def one_request_budget(_self_model, processed=0, remaining=0):
            _ = remaining
            if processed:
                spent[0] = True
            return 0.0 if spent[0] else INVENTORY_MIN_BUDGET

        with patch.object(type(self.env["omni.store"]), "_omni_inventory_commit", one_request_budget):
            self.run_dispatch()
            self.assertEqual(FakeOmniAdapter.shared_inventory_calls, [["FAIL-1"]])

            self.clock.advance(61)
            spent[0] = False
            self.run_dispatch()
            self.assertEqual(FakeOmniAdapter.shared_inventory_calls, [["FAIL-1"], ["OK-2"]])

        self.queue_row(store, prod_two).unlink()
        FakeOmniAdapter.reset()
        FakeOmniAdapter.set_inventory_chunk_size(1)
        FakeOmniAdapter.set_inventory_outcome(self._outcomes({
            "FAIL-A": ("failed", "timeout"),
            "FAIL-B": ("failed", "timeout"),
        }))
        prod_three = self._mapped(store, "Three Rotate", "FAIL-A", qty=3, logged_at=self.clock.now)
        self.create_mapping(prod_three, store, "FAIL-B")
        self.create_mapping(prod_three, store, "OK-C")

        with patch.object(type(self.env["omni.store"]), "_omni_inventory_commit", one_request_budget):
            for _ in range(3):
                spent[0] = False
                self.run_dispatch()
                self.clock.advance(121)

        self.assertEqual(
            FakeOmniAdapter.shared_inventory_calls,
            [["FAIL-A"], ["FAIL-B"], ["OK-C"]],
        )

    def test_full_sync_refreshes_done_codes_after_location_change(self):
        """A full sync clears done_codes on waiting rows so already-sent listings get the new location qty."""
        store = self.make_eligible(self.store)
        product = self._mapped(store, "Relocated Product", "LOC-1", qty=5, logged_at=self.clock.now)
        self.create_mapping(product, store, "LOC-2")
        FakeOmniAdapter.set_inventory_chunk_size(1)
        FakeOmniAdapter.set_inventory_outcome(self._outcomes({"LOC-2": ("failed", "timeout")}))

        self.run_dispatch()
        self.assertEqual(FakeOmniAdapter.shared_inventory_calls, [["LOC-1"], ["LOC-2"]])
        self.assertTrue(self.queue_row(store, product))

        new_loc = self.env["stock.location"].create({
            "name": "New Warehouse",
            "usage": "internal",
            "company_id": self.company.id,
        })
        store.location_ids.write({"location_ids": [Command.set(new_loc.ids)]})
        self.set_qty(product, 12, location=new_loc)
        self.env.invalidate_all()

        store.write({"inventory_full_sync_requested_at": self.clock.now})
        self.clock.advance(61)
        FakeOmniAdapter.reset()
        FakeOmniAdapter.set_inventory_chunk_size(1)

        self.run_dispatch()

        self.assertCountEqual(FakeOmniAdapter.shared_inventory_calls, [["LOC-1"], ["LOC-2"]])
        sent_qtys = {
            code: payload[0]["qty"]
            for exported in FakeOmniAdapter.shared_exported_inventory
            for code, payload in exported.items()
        }
        self.assertEqual(sent_qtys, {"LOC-1": 12.0, "LOC-2": 12.0})
        self.assertFalse(self.queue_row(store, product))


@tagged("post_install", "-at_install")
class TestInventoryDispatchProductionHandoff(TestInventoryDispatch):
    """Exercises the production commit/ingest handoff on real dispatcher cursors."""

    patch_commit = False

    def setUp(self):  # pylint: disable=method-required-super
        """Use real cron commits; skip the rollback `ir.cron._commit_progress` mock."""
        InventoryDispatchCase.setUp(self)

    def _committed(self, work):
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        fixtures = work(setup_env)
        self._defer_committed_cleanup(fixtures)
        setup_env.flush_all()
        setup_cr.commit()  # pylint: disable=invalid-commit
        return fixtures

    def _defer_committed_cleanup(self, fixtures):
        def cleanup():
            cr = self.registry.cursor()
            env = self.env(cr=cr)
            try:
                store = env["omni.store"].browse(fixtures["store_id"]).exists()
                inventory_cron_id = store.inventory_cron_id.id if store else None
                receive_cron_id = store.receive_orders_cron_id.id if store else None
                if store:
                    env["omni.inventory.queue"].search([("store_id", "=", store.id)]).unlink()
                    env["omni.inventory.change"].search([
                        ("product_id", "in", fixtures["product_ids"]),
                    ]).unlink()
                    env["stock.quant"].search([
                        ("product_id", "in", fixtures["product_ids"]),
                    ]).unlink()
                    for product in env["product.product"].browse(fixtures["product_ids"]).exists():
                        product.unlink()
                    store.location_ids.unlink()
                    cr.execute(
                        "UPDATE omni_store SET inventory_cron_id = NULL, receive_orders_cron_id = NULL "
                        "WHERE id = %s",
                        (store.id,),
                    )
                    store.invalidate_recordset(["inventory_cron_id", "receive_orders_cron_id"])
                    store.unlink()
                for cron_id in (inventory_cron_id, receive_cron_id):
                    if cron_id:
                        env["ir.cron"].browse(cron_id).exists().unlink()
                if fixtures.get("location_id"):
                    env["stock.location"].browse(fixtures["location_id"]).exists().unlink()
                if fixtures.get("server_action_ids"):
                    env["ir.actions.server"].browse(fixtures["server_action_ids"]).exists().unlink()
                if fixtures.get("progress_ids"):
                    env["ir.cron.progress"].browse(fixtures["progress_ids"]).exists().unlink()
                cr.commit()  # pylint: disable=invalid-commit
            finally:
                cr.close()

        self.addCleanup(cleanup)

    def _fresh(self, work, commit=False):
        cr = self.registry.cursor()
        try:
            result = work(self.env(cr=cr))
            if commit:
                cr.commit()  # pylint: disable=invalid-commit
            return result
        finally:
            cr.close()

    def _run_dispatch_cron(self, env, progress=None, progress_ids=None):
        """Run the dispatcher on a cron environment so real `_commit_progress` works."""
        cron = env.ref("omni_core.ir_cron_omni_inventory_dispatch")
        if progress is None:
            progress = cron._add_progress()[1]
        if progress_ids is not None:
            progress_ids.append(progress.id)
        cron_env = env(context=dict(
            env.context,
            ir_cron_progress_id=progress.id,
            cron_id=cron.id,
            cron_end_time=float("inf"),
        ))
        cron_env["omni.store"]._omni_inventory_dispatch_cron()

    def _between_requests_setup(self, env):
        store = create_store_without_default_products(env, {
            "name": "Between Requests Store",
            "channel": "none",
            "state": "active",
            "company_id": self.company.id,
        })
        location = env["stock.location"].create({
            "name": "Between Requests Stock",
            "usage": "internal",
            "company_id": self.company.id,
        })
        env["omni.store.location"].create({
            "store_id": store.id,
            "external_location_id": "betw-default",
            "name": "Between Default",
            "location_ids": [Command.set(location.ids)],
        })
        store.write({"inventory_export_enabled": True, "inventory_full_sync_requested_at": False})
        server_action_ids = fixture_server_action_ids(store)
        product_a = env["product.product"].create({
            "name": "Between A", "is_storable": True, "company_id": self.company.id,
        })
        product_b = env["product.product"].create({
            "name": "Between B", "is_storable": True, "company_id": self.company.id,
        })
        product_a._omni_create_mapping(store, code="BETW-A")
        product_b._omni_create_mapping(store, code="BETW-B")
        env["stock.quant"]._update_available_quantity(product_a, location, 10)
        env["stock.quant"]._update_available_quantity(product_b, location, 10)
        logged_at = fields.Datetime.now()
        for product_id in (product_a.id, product_b.id):
            env.cr.execute(
                "INSERT INTO omni_inventory_change (product_id, bom_changed, logged_at) "
                "VALUES (%s, FALSE, %s)",
                (product_id, logged_at),
            )
        return {
            "store_id": store.id,
            "product_ids": [product_a.id, product_b.id],
            "product_a_id": product_a.id,
            "product_b_id": product_b.id,
            "location_id": location.id,
            "server_action_ids": server_action_ids,
            "progress_ids": [],
        }

    def _late_cursor_for(self, product_b_id, location_id, delta_qty):
        late_cr = self.registry.cursor()
        self.addCleanup(late_cr.close)
        late_env = self.env(cr=late_cr)
        late_env["stock.quant"]._update_available_quantity(
            late_env["product.product"].browse(product_b_id),
            late_env["stock.location"].browse(location_id),
            delta_qty,
        )
        late_env["omni.inventory.change"]._omni_log([product_b_id])
        late_env.flush_all()
        return late_cr

    def test_change_between_requests_keeps_row(self):
        """A late-committed change between two requests keeps the row for the next pass."""
        fixtures = self._committed(self._between_requests_setup)
        store_id = fixtures["store_id"]
        product_a_id = fixtures["product_a_id"]
        product_b_id = fixtures["product_b_id"]
        self._fresh(lambda env: env["omni.store"].browse(store_id)._omni_inventory_ingest(), commit=True)
        self._fresh(lambda env: env["omni.inventory.queue"].search([
            ("store_id", "=", store_id), ("product_id", "=", product_a_id),
        ]).write({"first_seen": fields.Datetime.now() - timedelta(minutes=1)}), commit=True)

        late_cr = self._late_cursor_for(product_b_id, fixtures["location_id"], -4)
        late_cr.execute(
            "SELECT logged_at FROM omni_inventory_change WHERE product_id = %s ORDER BY id DESC LIMIT 1",
            (product_b_id,),
        )
        self.clock.now = late_cr.fetchone()[0] + timedelta(seconds=1)

        def commit_producer_on_first_request(_adapter, _codes, index):
            if index == 0:
                late_cr.commit()  # pylint: disable=invalid-commit

        FakeOmniAdapter.reset()
        FakeOmniAdapter.set_inventory_chunk_size(1)
        FakeOmniAdapter.set_inventory_outcome(commit_producer_on_first_request)
        progress_ids = fixtures["progress_ids"]
        self._fresh(
            lambda env: self._run_dispatch_cron(env, progress_ids=progress_ids), commit=True,
        )

        self.assertEqual(FakeOmniAdapter.shared_inventory_calls[0], ["BETW-A"])
        row_b = self._fresh(lambda env: env["omni.inventory.queue"].search([
            ("store_id", "=", store_id), ("product_id", "=", product_b_id),
        ], limit=1).read(["priority", "revision"]))
        self.assertEqual(len(row_b), 1)
        self.assertEqual(row_b[0]["priority"], "change")
        self.assertGreaterEqual(row_b[0]["revision"], 1)

        FakeOmniAdapter.reset()
        self.clock.now = fields.Datetime.now() + timedelta(seconds=2)
        self._fresh(
            lambda env: self._run_dispatch_cron(env, progress_ids=progress_ids), commit=True,
        )
        self.assertFalse(self._fresh(lambda env: env["omni.inventory.queue"].search([
            ("store_id", "=", store_id), ("product_id", "=", product_b_id),
        ], limit=1)))
        self.assertEqual(FakeOmniAdapter.shared_exported_inventory[0]["BETW-B"][0]["qty"], 6.0)

    def _stale_sellout_setup(self, env):
        store = create_store_without_default_products(env, {
            "name": "Stale Sellout Store",
            "channel": "none",
            "state": "active",
            "company_id": self.company.id,
        })
        location = env["stock.location"].create({
            "name": "Stale Sellout Stock",
            "usage": "internal",
            "company_id": self.company.id,
        })
        env["omni.store.location"].create({
            "store_id": store.id,
            "external_location_id": "stale-default",
            "name": "Stale Default",
            "location_ids": [Command.set(location.ids)],
        })
        store.write({"inventory_export_enabled": True, "inventory_full_sync_requested_at": False})
        server_action_ids = fixture_server_action_ids(store)
        product = env["product.product"].create({
            "name": "Stale Full", "is_storable": True, "company_id": self.company.id,
        })
        filler = env["product.product"].create({
            "name": "Stale Filler", "is_storable": True, "company_id": self.company.id,
        })
        product._omni_create_mapping(store, code="STALE-01")
        filler._omni_create_mapping(store, code="STALE-02")
        env["stock.quant"]._update_available_quantity(product, location, 10)
        env["stock.quant"]._update_available_quantity(filler, location, 1)
        logged_at = fields.Datetime.now()
        for product_id in (product.id, filler.id):
            env.cr.execute(
                "INSERT INTO omni_inventory_change (product_id, bom_changed, logged_at) "
                "VALUES (%s, FALSE, %s)",
                (product_id, logged_at),
            )
        return {
            "store_id": store.id,
            "product_ids": [product.id, filler.id],
            "product_id": product.id,
            "location_id": location.id,
            "server_action_ids": server_action_ids,
            "progress_ids": [],
        }

    def test_stale_full_sync_corrected(self):
        """A sell-out committed between two requests is corrected on the next pass."""
        fixtures = self._committed(self._stale_sellout_setup)
        store_id = fixtures["store_id"]
        product_id = fixtures["product_id"]
        location_id = fixtures["location_id"]
        self._fresh(lambda env: env["omni.store"].browse(store_id)._omni_inventory_ingest(), commit=True)
        older = fields.Datetime.now() - timedelta(minutes=5)
        self._fresh(lambda env: env["omni.inventory.queue"].search([
            ("store_id", "=", store_id), ("product_id", "!=", product_id),
        ]).write({"pending_since": older, "first_seen": older}), commit=True)

        late_cr = self.registry.cursor()
        self.addCleanup(late_cr.close)
        sold = [False]

        def sell_out_on_first_request(_adapter, _codes, index):
            if index == 0 and not sold[0]:
                late_env = self.env(cr=late_cr)
                late_env["stock.quant"]._update_available_quantity(
                    late_env["product.product"].browse(product_id),
                    late_env["stock.location"].browse(location_id),
                    -10,
                )
                late_env["omni.inventory.change"]._omni_log([product_id])
                late_env.flush_all()
                late_cr.commit()  # pylint: disable=invalid-commit
                sold[0] = True

        FakeOmniAdapter.reset()
        FakeOmniAdapter.set_inventory_chunk_size(1)
        FakeOmniAdapter.set_inventory_outcome(sell_out_on_first_request)
        progress_ids = fixtures["progress_ids"]
        self._fresh(
            lambda env: self._run_dispatch_cron(env, progress_ids=progress_ids), commit=True,
        )

        self._fresh(lambda env: env["omni.store"]._omni_inventory_ingest(), commit=True)
        FakeOmniAdapter.reset()
        self.clock.now = fields.Datetime.now() + timedelta(seconds=2)
        self._fresh(
            lambda env: self._run_dispatch_cron(env, progress_ids=progress_ids), commit=True,
        )

        self.assertFalse(self._fresh(lambda env: env["omni.inventory.queue"].search([
            ("store_id", "=", store_id), ("product_id", "=", product_id),
        ], limit=1)), "the sell-out must drain on the follow-up pass")
        stale_payloads = [
            payload["STALE-01"][0]["qty"]
            for payload in FakeOmniAdapter.shared_exported_inventory
            if "STALE-01" in payload
        ]
        self.assertIn(0.0, stale_payloads, "the corrective pass must push quantity zero")

    def test_real_commit_reaches_cron_progress(self):
        """One dispatcher test runs the real `_commit_progress` path on the cron environment."""

        def setup(env):
            store = create_store_without_default_products(env, {
                "name": "Real Commit Store",
                "channel": "none",
                "state": "active",
                "company_id": self.company.id,
            })
            location = env["stock.location"].create({
                "name": "Real Commit Stock",
                "usage": "internal",
                "company_id": self.company.id,
            })
            env["omni.store.location"].create({
                "store_id": store.id,
                "external_location_id": "rcom-default",
                "name": "Real Commit Default",
                "location_ids": [Command.set(location.ids)],
            })
            store.write({"inventory_export_enabled": True, "inventory_full_sync_requested_at": False})
            product = env["product.product"].create({
                "name": "Real Commit Product", "is_storable": True, "company_id": self.company.id,
            })
            product._omni_create_mapping(store, code="RCOM-01")
            env["stock.quant"]._update_available_quantity(product, location, 2)
            env.cr.execute(
                "INSERT INTO omni_inventory_change (product_id, bom_changed, logged_at) "
                "VALUES (%s, FALSE, %s)",
                (product.id, fields.Datetime.now()),
            )
            return {
                "store_id": store.id,
                "product_ids": [product.id],
                "location_id": location.id,
                "server_action_ids": fixture_server_action_ids(store),
                "progress_ids": [],
            }

        fixtures = self._committed(setup)
        store_id = fixtures["store_id"]
        self._fresh(lambda env: env["omni.store"].browse(store_id)._omni_inventory_ingest(), commit=True)
        progress_ids = fixtures["progress_ids"]

        def dispatch(env):
            self._run_dispatch_cron(env, progress_ids=progress_ids)

        FakeOmniAdapter.reset()
        self._fresh(dispatch, commit=True)

        done = self._fresh(lambda env: env["ir.cron.progress"].browse(progress_ids[0]).done)
        self.assertGreater(done, 0)
        self.assertIn("RCOM-01", FakeOmniAdapter.shared_exported_inventory[0])

    def test_late_commit_during_dispatch(self):
        """A log row committed by a real second cursor during the pass survives for the next one."""

        def setup(env):
            store = create_store_without_default_products(env, {
                "name": "Late Commit Store",
                "channel": "none",
                "state": "active",
                "company_id": self.company.id,
            })
            location = env["stock.location"].create({
                "name": "Late Commit Stock", "usage": "internal", "company_id": self.company.id,
            })
            env["omni.store.location"].create({
                "store_id": store.id,
                "external_location_id": "late-default",
                "name": "Late Default",
                "location_ids": [Command.set(location.ids)],
            })
            store.write({"inventory_export_enabled": True, "inventory_full_sync_requested_at": False})
            product = env["product.product"].create({
                "name": "Late Commit Product", "is_storable": True, "company_id": self.company.id,
            })
            product._omni_create_mapping(store, code="LATE-01")
            env["stock.quant"]._update_available_quantity(product, location, 5)
            return {
                "store_id": store.id,
                "product_ids": [product.id],
                "location_id": location.id,
                "server_action_ids": fixture_server_action_ids(store),
                "progress_ids": [],
            }

        fixtures = self._committed(setup)
        store_id, product_id = fixtures["store_id"], fixtures["product_ids"][0]
        progress_ids = fixtures["progress_ids"]
        late_cr = self.registry.cursor()
        self.addCleanup(late_cr.close)
        late_env = self.env(cr=late_cr)
        late_env["omni.inventory.change"]._omni_log([product_id])
        late_env.flush_all()
        self._fresh(
            lambda env: self._run_dispatch_cron(env, progress_ids=progress_ids), commit=True,
        )
        late_cr.commit()  # pylint: disable=invalid-commit
        self.assertEqual(
            self._fresh(lambda env: env["omni.inventory.change"].search_count([
                ("product_id", "=", product_id),
            ])),
            1,
            "the late-committed row is still there for the next pass",
        )

        self.clock.now = fields.Datetime.now() + timedelta(seconds=1)
        FakeOmniAdapter.reset()
        self._fresh(
            lambda env: self._run_dispatch_cron(env, progress_ids=progress_ids), commit=True,
        )

        self.assertEqual(self._fresh(lambda env: env["omni.inventory.queue"].search_count([
            ("store_id", "=", store_id), ("product_id", "=", product_id),
        ])), 0)
        self.assertIn("LATE-01", FakeOmniAdapter.shared_exported_inventory[0])
