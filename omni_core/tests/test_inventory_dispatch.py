# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,too-many-lines,too-many-public-methods,too-many-locals
# pylint: disable=too-many-arguments,too-many-positional-arguments,duplicate-code
"""Dispatcher tests for spec 5.2.4 and 5.2.5: rotation, backoff, lateness and clean context."""
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.fields import Command
from odoo.tests.common import tagged

from .common import FakeOmniAdapter, InventoryDispatchCase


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
            self._outcomes({"GOOD-01": ("delivered", ""), "BAD-01": ("failed", "server_busy")})
        )

        self.run_dispatch()

        self.assertFalse(self.queue_row(store, good))
        row = self.queue_row(store, bad)
        self.assertTrue(row)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.next_attempt_at, self.clock_start + timedelta(minutes=1))
        self.assertFalse(self._inventory_jobs(), "a retry never becomes a queue job")

        FakeOmniAdapter.reset()
        self.clock.advance(61)
        self.run_dispatch()
        self.assertEqual(FakeOmniAdapter.shared_inventory_calls, [["BAD-01"]])
        self.assertFalse(self.queue_row(store, bad))

    def test_refused_row_deleted_one_activity(self):
        """Two refused runs leave one activity whose note shows the latest codes."""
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
        self.assertIn("REF-02", activity.note)
        self.assertIn("promotion_reserved_stock", activity.note)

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

    # --- a stock change during the pass (F10) -----------------------------------------------

    def test_change_between_requests_keeps_row(self):
        """A late-committed change between two requests keeps the row for the next pass (finding 1)."""

        def setup(env):
            store = env["omni.store"].create({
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
            store.write({"inventory_export_enabled": True})
            store.write({"inventory_full_sync_requested_at": False})
            product_a = env["product.product"].create({
                "name": "Between A",
                "is_storable": True,
                "company_id": self.company.id,
            })
            product_b = env["product.product"].create({
                "name": "Between B",
                "is_storable": True,
                "company_id": self.company.id,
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
            return store.id, product_a.id, product_b.id, location.id

        store_id, product_a_id, product_b_id, location_id = self._committed(setup)
        self._fresh(
            lambda env: env["omni.store"].browse(store_id)._omni_inventory_ingest(),
            commit=True,
        )
        self._fresh(lambda env: env["omni.inventory.queue"].search([
            ("store_id", "=", store_id),
            ("product_id", "=", product_a_id),
        ]).write({"first_seen": fields.Datetime.now() - timedelta(minutes=1)}))

        late_cr = self.registry.cursor()
        self.addCleanup(late_cr.close)
        late_env = self.env(cr=late_cr)
        late_env["stock.quant"]._update_available_quantity(
            late_env["product.product"].browse(product_b_id),
            late_env["stock.location"].browse(location_id),
            -4,
        )
        late_env.flush_all()
        late_cr.execute(
            "SELECT logged_at FROM omni_inventory_change WHERE product_id = %s "
            "ORDER BY id DESC LIMIT 1",
            (product_b_id,),
        )
        change_logged_at = late_cr.fetchone()[0]
        self.clock.now = change_logged_at + timedelta(seconds=1)
        self.run_started_at = self.clock.now

        FakeOmniAdapter.reset()
        FakeOmniAdapter.set_inventory_chunk_size(1)
        store_model = type(self.env["omni.store"])
        real_ingest = store_model._omni_inventory_ingest
        original_export = FakeOmniAdapter.iter_export_inventory

        def late_commit_between_requests(adapter, data):
            # pylint: disable=stop-iteration-return,use-yield-from
            generator = original_export(adapter, data)
            first_batch = next(generator)
            yield first_batch
            late_cr.commit()  # pylint: disable=invalid-commit
            adapter.store.env.cr.commit()  # pylint: disable=invalid-commit
            real_ingest(adapter.store)
            yield from generator

        with patch.object(FakeOmniAdapter, "iter_export_inventory", late_commit_between_requests):
            self._fresh(
                lambda env: env["omni.store"]._omni_inventory_dispatch_cron(),
                commit=True,
            )

        self.assertEqual(FakeOmniAdapter.shared_inventory_calls[0], ["BETW-A"])
        stale_b_qty = [
            payload["BETW-B"][0]["qty"]
            for payload in FakeOmniAdapter.shared_exported_inventory
            if "BETW-B" in payload
        ]
        self.assertEqual(stale_b_qty.count(10.0), 1, "stale quantity for B is pushed once in the first pass")
        row_b = self._fresh(lambda env: env["omni.inventory.queue"].search([
            ("store_id", "=", store_id),
            ("product_id", "=", product_b_id),
        ], limit=1))
        self.assertTrue(row_b, "B must stay queued when a change lands between the two requests")

        FakeOmniAdapter.reset()
        self.clock.now = fields.Datetime.now() + timedelta(seconds=2)
        self.run_started_at = self.clock.now
        self._fresh(
            lambda env: env["omni.store"]._omni_inventory_dispatch_cron(),
            commit=True,
        )
        self.assertFalse(self._fresh(lambda env: env["omni.inventory.queue"].search([
            ("store_id", "=", store_id),
            ("product_id", "=", product_b_id),
        ], limit=1)))
        self.assertEqual(
            FakeOmniAdapter.shared_exported_inventory[0]["BETW-B"][0]["qty"],
            6.0,
            "the second pass must push the committed stock level",
        )
        self.assertFalse(self._fresh(lambda env: env["omni.inventory.queue"].search([
            ("store_id", "=", store_id),
            ("product_id", "=", product_a_id),
        ], limit=1)))

    def test_stale_full_sync_corrected(self):
        """A full sync push keeps the row when revision moves during the request."""
        store = self.make_eligible(self.store)
        product = self._mapped(store, "Stale Full", "STALE-01", qty=10)
        self._mapped(store, "Stale Filler", "STALE-02", qty=1)
        store.write({"inventory_full_sync_requested_at": self.clock.now})
        FakeOmniAdapter.set_inventory_chunk_size(1)

        store_model = type(self.env["omni.store"])
        real_ingest = store_model._omni_inventory_ingest
        location = self.store_location(store)

        def ingest_with_sell_out(model_self):
            if (
                len(FakeOmniAdapter.shared_inventory_calls) >= 1
                and not ingest_with_sell_out.sold_out
            ):
                self.env["stock.quant"]._update_available_quantity(product, location, -10)
                ingest_with_sell_out.sold_out = True
            return real_ingest(model_self)

        ingest_with_sell_out.sold_out = False

        with patch.object(store_model, "_omni_inventory_ingest", ingest_with_sell_out):
            self.run_dispatch()

        row = self.queue_row(store, product)
        last_qty = None
        for payload in reversed(FakeOmniAdapter.shared_exported_inventory):
            if "STALE-01" in payload:
                last_qty = payload["STALE-01"][0]["qty"]
                break
        self.assertIsNotNone(last_qty)
        self.assertTrue(
            last_qty == 0.0 or row,
            "the full-sync row survives a mid-request change or the adapter last pushed zero",
        )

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

    # --- a real second transaction (F10) ----------------------------------------------------

    committed_tables = (
        "omni_inventory_queue",
        "omni_inventory_change",
        "omni_external_mapping",
        "omni_store_location",
        "stock_quant",
        "omni_store",
        "ir_cron",
        "product_product",
    )

    def _committed(self, work):
        """Create fixtures on a committed cursor so a worker cursor can see them.

        Everything committed here outlives the test transaction, so the rows are removed again at
        cleanup: a committed store keeps an active cron that a running server would pick up.
        """
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        marks = {}
        for table in self.committed_tables:
            setup_cr.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}")  # noqa: S608 - fixed names
            marks[table] = setup_cr.fetchone()[0]
        result = work(setup_env)
        setup_env.flush_all()
        setup_cr.commit()  # pylint: disable=invalid-commit
        self._defer_committed_cleanup(marks)
        return result

    def _defer_committed_cleanup(self, marks):
        """Remove every committed fixture this test created, children before parents."""
        def cleanup():
            cr = self.registry.cursor()
            try:
                cr.execute("UPDATE ir_cron SET active = FALSE WHERE id > %s", (marks["ir_cron"],))
                for table in self.committed_tables:
                    if table == "ir_cron":
                        continue
                    cr.execute(f"DELETE FROM {table} WHERE id > %s", (marks[table],))  # noqa: S608
                cr.execute("DELETE FROM ir_cron WHERE id > %s", (marks["ir_cron"],))
                cr.commit()  # pylint: disable=invalid-commit
            finally:
                cr.close()

        self.addCleanup(cleanup)

    def _fresh(self, work, commit=False):
        """Run work on a new cursor that sees every row committed before it started."""
        cr = self.registry.cursor()
        try:
            result = work(self.env(cr=cr))
            if commit:
                cr.commit()  # pylint: disable=invalid-commit
            return result
        finally:
            cr.close()

    def test_real_commit_reaches_cron_progress(self):
        """One dispatcher test runs the real commit path, with only `_commit_progress` patched."""
        store = self.make_eligible(self.store)
        self._mapped(store, "Real Commit", "RCOM-01", qty=2, logged_at=self.clock.now)
        seen = []

        def fake_commit_progress(cron_self, processed=0, *, remaining=None, deactivate=False):
            del deactivate
            seen.append((processed, remaining, set(cron_self.env.context)))
            return 600.0

        with patch.object(type(self.env["ir.cron"]), "_commit_progress", fake_commit_progress):
            self.env["omni.store"]._omni_inventory_dispatch_cron()

        self.assertTrue(seen, "the real `_omni_inventory_commit` must reach `_commit_progress`")
        self.assertTrue(all(processed == 0 for processed, _remaining, _context in seen))
        self.assertIn("RCOM-01", FakeOmniAdapter.shared_exported_inventory[0])

    def test_late_commit_during_dispatch(self):
        """A log row committed by a real second cursor during the pass survives for the next one."""

        def setup(env):
            store = env["omni.store"].create({
                "name": "Late Commit Store",
                "channel": "none",
                "state": "active",
                "company_id": self.company.id,
            })
            location = env["stock.location"].create({
                "name": "Late Commit Stock",
                "usage": "internal",
                "company_id": self.company.id,
            })
            env["omni.store.location"].create({
                "store_id": store.id,
                "external_location_id": "late-default",
                "name": "Late Default",
                "location_ids": [Command.set(location.ids)],
            })
            store.write({"inventory_export_enabled": True})
            store.write({"inventory_full_sync_requested_at": False})
            product = env["product.product"].create({
                "name": "Late Commit Product",
                "is_storable": True,
                "company_id": self.company.id,
            })
            product._omni_create_mapping(store, code="LATE-01")
            env["stock.quant"]._update_available_quantity(product, location, 5)
            return store.id, product.id

        store_id, product_id = self._committed(setup)
        self._fresh(lambda env: env.cr.execute("DELETE FROM omni_inventory_change"), commit=True)

        late_cr = self.registry.cursor()
        self.addCleanup(late_cr.close)
        late_env = self.env(cr=late_cr)
        late_env["omni.inventory.change"]._omni_log([product_id])
        late_env.flush_all()

        # The pass reads a committed snapshot while the second cursor still holds its insert.
        self._fresh(lambda env: env["omni.store"]._omni_inventory_dispatch_cron(), commit=True)

        late_cr.commit()  # pylint: disable=invalid-commit
        self.assertEqual(
            self._fresh(lambda env: env["omni.inventory.change"].search_count([
                ("product_id", "=", product_id),
            ])),
            1,
            "the late-committed row is still there for the next pass",
        )

        # The test transaction is REPEATABLE READ, so the next pass runs on a fresh cursor that
        # sees the committed row, with a clock later than that row's database timestamp.
        self.clock.now = fields.Datetime.now() + timedelta(seconds=1)
        self.run_started_at = self.clock.now
        FakeOmniAdapter.reset()
        self._fresh(lambda env: env["omni.store"]._omni_inventory_dispatch_cron(), commit=True)

        self.assertEqual(
            self._fresh(lambda env: env["omni.inventory.queue"].search_count([
                ("store_id", "=", store_id), ("product_id", "=", product_id),
            ])),
            0,
            "the next pass delivers the row and drops it from the queue",
        )
        self.assertIn("LATE-01", FakeOmniAdapter.shared_exported_inventory[0])
