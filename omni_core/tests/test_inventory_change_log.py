# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-lines
"""Tests for the append-only stock change log, the quant hook and the per-store queue."""
import threading
import time
from datetime import datetime
from unittest.mock import patch

import psycopg2.errors
from odoo.exceptions import AccessError
from odoo.fields import Command
from odoo.orm.registry import Registry
from odoo.tests.common import DummyRLock, tagged
from odoo.tools import mute_logger

from .common import InventoryDispatchCase, OmniCase, create_store_without_default_products, fixture_server_action_ids

TIMEOUT = 30
COMMITTED_TABLES = (
    "omni_inventory_queue",
    "omni_inventory_change",
    "omni_external_mapping",
    "omni_store_location",
    "stock_quant",
    "omni_store",
    "ir_cron",
    "product_product",
)


@tagged("post_install", "-at_install")
class TestInventoryChangeLog(OmniCase):
    """Stock change log hook, queue ingestion and their concurrency behaviour."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env["stock.warehouse"].search(
            [("company_id", "=", cls.company.id)], limit=1,
        )
        cls.stock_location = cls.warehouse.lot_stock_id or cls.env["stock.location"].create({
            "name": "Inventory Change Stock",
            "usage": "internal",
            "company_id": cls.company.id,
        })
        cls.customer_location = cls.env.ref("stock.stock_location_customers")
        cls.supplier_location = cls.env.ref("stock.stock_location_suppliers")
        cls.company_b_location = cls.env["stock.location"].create({
            "name": "Company B Stock",
            "usage": "internal",
            "company_id": cls.company_b.id,
        })

    def setUp(self):
        super().setUp()
        # Created per test: the quant fixtures of one test must never reach another.
        self.other_location = self.env["stock.location"].create({
            "name": "Inventory Change Secondary",
            "usage": "internal",
            "company_id": self.company.id,
        })
        self.env["omni.inventory.change"].search([]).unlink()
        self.env["omni.inventory.queue"].search([]).unlink()

    # --- helpers ---------------------------------------------------------------------------

    def _create_product(self, name, is_storable=True, default_code=None, company=None):
        return self.env["product.product"].create({
            "name": name,
            "is_storable": is_storable,
            "default_code": default_code,
            "company_id": (company or self.company).id,
        })

    def _create_mapped_product(self, store, name, code, is_storable=True):
        product = self._create_product(
            name, is_storable=is_storable, default_code=code,
            company=store.company_id,
        )
        InventoryDispatchCase.create_mapping(self, product, store, code)
        return product

    def create_store_location(self, store, location=None, external_id="default"):
        """Delegate to ``InventoryDispatchCase`` so ``make_eligible`` can run on this case."""
        return InventoryDispatchCase.create_store_location(
            self, store, location=location, external_id=external_id,
        )

    def _create_store_location(self, store, location=None, external_id="default"):
        return self.create_store_location(store, location=location, external_id=external_id)

    def _make_eligible(self, store, location=None):
        InventoryDispatchCase.make_eligible(self, store, location=location)
        # Turning export on now also asks for a full sync (spec 4.2). These tests assert how the
        # change log reaches the queue, so drop that unrelated request before they run.
        store.write({"inventory_full_sync_requested_at": False})
        return store

    def _logs(self, product):
        self.env["omni.inventory.change"].invalidate_model(flush=False)
        return self.env["omni.inventory.change"].search([("product_id", "=", product.id)])

    def _queue_row(self, store, product):
        return self.env["omni.inventory.queue"].search([
            ("store_id", "=", store.id),
            ("product_id", "=", product.id),
        ], limit=1)

    def _set_qty(self, product, qty, location=None):
        self.env["stock.quant"]._update_available_quantity(
            product, location or self.stock_location, qty,
        )

    def _stock_move(self, product, qty, source=None, dest=None):
        """Run a complete stock move so the quant hook sees both ends."""
        move = self.env["stock.move"].create({
            "product_id": product.id,
            "product_uom_qty": qty,
            "uom_id": product.uom_id.id,
            "location_id": (source or self.supplier_location).id,
            "location_dest_id": (dest or self.stock_location).id,
            "company_id": self.company.id,
        })
        move._action_confirm()
        move.quantity = qty
        move.picked = True
        move._action_done()
        return move

    def _internal_picking(self, product, qty, user=None):
        """Internal transfer between the two internal locations, validated normally."""
        picking = self.env["stock.picking"].create({
            "picking_type_id": self.warehouse.int_type_id.id,
            "location_id": self.other_location.id,
            "location_dest_id": self.stock_location.id,
            "move_ids": [Command.create({
                "product_id": product.id,
                "product_uom_qty": qty,
                "uom_id": product.uom_id.id,
                "location_id": self.other_location.id,
                "location_dest_id": self.stock_location.id,
            })],
        })
        picking.action_confirm()
        if user:
            picking = picking.with_user(user)
        for move in picking.move_ids:
            move.quantity = qty
            move.picked = True
        picking.button_validate()
        return picking

    def _stock_user(self, login):
        return self.env["res.users"].create({
            "name": login,
            "login": login,
            "email": f"{login}@example.com",
            "company_id": self.company.id,
            "company_ids": [Command.set([self.company.id])],
            "group_ids": [Command.set([
                self.env.ref("base.group_user").id,
                self.env.ref("stock.group_stock_user").id,
            ])],
        })

    def _log_at(self, product, logged_at, bom_changed=False):
        """Insert a log row with an explicit timestamp, as a stock transaction would."""
        self.env.cr.execute(
            "INSERT INTO omni_inventory_change (product_id, bom_changed, logged_at) VALUES (%s, %s, %s)",
            (product.id, bom_changed, logged_at),
        )
        self.env["omni.inventory.change"].invalidate_model()

    def _setup_committed(self, work):
        """Create fixtures on a separate committed cursor so worker cursors can see them."""
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        marks = {}
        for table in COMMITTED_TABLES:
            setup_cr.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}")  # noqa: S608 - fixed names
            marks[table] = setup_cr.fetchone()[0]
        result = work(setup_env)
        setup_env.flush_all()
        setup_cr.commit()
        self._defer_committed_cleanup(marks)
        return result

    def _defer_committed_cleanup(self, marks):
        """Remove every committed fixture this test created, children before parents."""
        def cleanup():
            cr = self.registry.cursor()
            try:
                # A store owns two crons; stop them first so the cron list never outlives its store
                # rows, and so the running server cannot pick one up for a deleted store.
                cr.execute(
                    "UPDATE ir_cron SET active = FALSE WHERE id > %s", (marks["ir_cron"],),
                )
                for table in COMMITTED_TABLES:
                    if table == "ir_cron":
                        continue
                    cr.execute(f"DELETE FROM {table} WHERE id > %s", (marks[table],))  # noqa: S608
                cr.execute("DELETE FROM ir_cron WHERE id > %s", (marks["ir_cron"],))
                cr.commit()  # pylint: disable=invalid-commit
            finally:
                cr.close()

        self.addCleanup(cleanup)

    def _committed_orm_fixture(self, work):
        """Committed fixtures with targeted ORM cleanup for store, location and cron actions."""
        setup_cr = self.registry.cursor()
        self.addCleanup(setup_cr.close)
        setup_env = self.env(cr=setup_cr)
        fixtures = work(setup_env)

        def cleanup():
            cr = self.registry.cursor()
            env = self.env(cr=cr)
            try:
                store = env["omni.store"].browse(fixtures["store_id"]).exists()
                inventory_cron_id = store.inventory_cron_id.id if store else None
                receive_cron_id = store.receive_orders_cron_id.id if store else None
                env["omni.inventory.change"].search([
                    ("product_id", "=", fixtures["product_id"]),
                ]).unlink()
                product = env["product.product"].browse(fixtures["product_id"]).exists()
                if product:
                    product.unlink()
                if fixtures.get("product_tmpl_id"):
                    env["product.template"].browse(fixtures["product_tmpl_id"]).exists().unlink()
                if store:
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
                for server_action_id in fixtures.get("server_action_ids", ()):
                    env["ir.actions.server"].browse(server_action_id).exists().unlink()
                cr.commit()  # pylint: disable=invalid-commit
            finally:
                cr.close()

        self.addCleanup(cleanup)
        setup_env.flush_all()
        setup_cr.commit()  # pylint: disable=invalid-commit
        return fixtures

    def _clear_log(self):
        """Drop every log row, including rows committed outside the test transaction."""
        self.env.cr.execute("DELETE FROM omni_inventory_change")
        self.env["omni.inventory.change"].invalidate_model(flush=False)

    def _fresh(self, work, commit=False):
        """Run work on a new cursor, which sees every row committed before it started."""
        cr = self.registry.cursor()
        try:
            result = work(self.env(cr=cr))
            if commit:
                cr.commit()  # pylint: disable=invalid-commit
            return result
        finally:
            cr.close()

    # --- spec 5.2.3: hook logs each source ------------------------------------------------

    def test_hook_logs_each_source(self):
        """Out, in, inventory, reserve, unreserve, cancel and a first-time quant all log their product."""
        product = self._create_product("Hook Product")

        # first quant creation
        self._set_qty(product, 10)
        self.assertTrue(self._logs(product), "first quant creation must be logged")

        # outgoing delivery
        self.env["omni.inventory.change"].search([]).unlink()
        self._stock_move(product, 2, source=self.stock_location, dest=self.customer_location)
        logged = self._logs(product)
        self.assertTrue(logged, "delivery must be logged")
        self.assertEqual(set(logged.mapped("product_id").ids), {product.id})

        # incoming receipt
        self.env["omni.inventory.change"].search([]).unlink()
        self._stock_move(product, 3, source=self.supplier_location, dest=self.stock_location)
        self.assertTrue(self._logs(product), "receipt must be logged")

        # inventory adjustment through the quant inventory mode
        self.env["omni.inventory.change"].search([]).unlink()
        quant = self.env["stock.quant"]._gather(product, self.stock_location)
        quant.with_context(inventory_mode=True).inventory_quantity = 20
        quant.with_context(inventory_mode=True).action_apply_inventory()
        self.assertTrue(self._logs(product), "inventory adjustment must be logged")

        # reservation and reservation release go through reserved_quantity
        self.env["omni.inventory.change"].search([]).unlink()
        self.env["stock.quant"]._update_reserved_quantity(
            product, self.stock_location, 4, strict=True,
        )
        self.assertTrue(self._logs(product), "reservation must be logged")

        self.env["omni.inventory.change"].search([]).unlink()
        self.env["stock.quant"]._update_reserved_quantity(
            product, self.stock_location, -4, strict=True,
        )
        self.assertTrue(self._logs(product), "reservation release must be logged")

        # cancel of a move whose quantity is reserved releases that reservation
        self._set_qty(product, 1, location=self.other_location)
        picking = self.env["stock.picking"].create({
            "picking_type_id": self.warehouse.out_type_id.id,
            "location_id": self.stock_location.id,
            "location_dest_id": self.customer_location.id,
            "move_ids": [Command.create({
                "product_id": product.id,
                "product_uom_qty": 1,
                "uom_id": product.uom_id.id,
                "location_id": self.stock_location.id,
                "location_dest_id": self.customer_location.id,
            })],
        })
        picking.action_confirm()
        picking.action_assign()
        self.assertEqual(picking.state, "assigned")
        self.env["omni.inventory.change"].search([]).unlink()
        picking.move_ids._action_cancel()
        self.assertTrue(self._logs(product), "cancelling a reserved move must be logged")

    def test_hook_logs_only_changed_product(self):
        """Each logged row carries the product whose quant changed, not its neighbours."""
        product_a = self._create_product("Hook A")
        product_b = self._create_product("Hook B")
        self.env["omni.inventory.change"].search([]).unlink()

        self._set_qty(product_a, 5)

        self.assertEqual(set(self._logs(product_a).mapped("product_id").ids), {product_a.id})
        self.assertFalse(self._logs(product_b))

    def test_log_failure_does_not_break_validation(self):
        """A failing log insert leaves the picking done and raises nothing to the caller."""
        product = self._create_product("Log Failure Product")
        self._set_qty(product, 10, location=self.other_location)

        real_execute = self.env.cr.execute

        def failing_execute(query, params=None, **kwargs):
            text = query if isinstance(query, str) else str(query)
            if "INSERT INTO omni_inventory_change" in text:
                raise psycopg2.errors.UndefinedTable("simulated log failure")
            return real_execute(query, params, **kwargs)

        with mute_logger("odoo.addons.omni_core.models.omni_inventory_change"):
            with patch.object(self.env.cr, "execute", side_effect=failing_execute):
                picking = self._internal_picking(product, 2)

        self.assertEqual(picking.state, "done")
        self.assertEqual(
            self.env["stock.quant"]._get_available_quantity(product, self.stock_location), 2,
        )

    def test_stock_user_validates_without_store_access(self):
        """A stock-only user validates a picking and the hook still logs, without omni.store access."""
        stock_user = self._stock_user("stock_only_change_log")
        product = self._create_product("Stock User Product")
        self._set_qty(product, 10, location=self.other_location)

        picking = self._internal_picking(product, 1, user=stock_user)

        self.assertEqual(picking.state, "done")
        self.assertTrue(self._logs(product))
        with self.assertRaises(AccessError):
            self.env(user=stock_user)["omni.store"].search([])

    def test_log_model_has_no_access_for_stock_groups(self):
        """The change log is readable only by system users, so stock users gain no new right."""
        stock_user = self._stock_user("stock_no_log")
        stock_env = self.env(user=stock_user)
        with self.assertRaises(AccessError):
            stock_env["omni.inventory.change"].search([])

    # --- concurrency (spec 5.2.3) ---------------------------------------------------------

    def _run_concurrently(self, workers):
        """Run each worker on its own cursor in a thread and return the elapsed seconds per worker."""
        elapsed = {}
        errors = {}
        barrier = threading.Barrier(len(workers))

        def run(name, worker):
            cr = self.registry.cursor()
            started = None
            try:
                env = self.env(cr=cr)
                barrier.wait(timeout=TIMEOUT)
                started = time.monotonic()
                worker(env)
                cr.commit()  # pylint: disable=invalid-commit
            except Exception as ex:  # pylint: disable=broad-exception-caught
                errors[name] = ex
            finally:
                if started is not None:
                    elapsed[name] = time.monotonic() - started
                cr.close()

        threads = []
        with patch.object(Registry, "_lock", DummyRLock()):
            for name, worker in workers.items():
                thread = threading.Thread(target=run, args=(name, worker), daemon=True)
                thread.start()
                threads.append(thread)
            for thread in threads:
                thread.join(timeout=TIMEOUT)
        for thread in threads:
            self.assertFalse(thread.is_alive(), "a concurrent transaction hung")
        self.assertFalse(errors, f"concurrent transactions failed: {errors}")
        return elapsed

    def test_concurrent_logs_do_not_wait(self):
        """Two real cursors logging the same product on two quants never block on each other."""

        def setup(env):
            product = env["product.product"].create({
                "name": "Concurrent Product", "is_storable": True, "company_id": self.company.id,
            })
            locations = tuple(
                env["stock.location"].create({
                    "name": name, "usage": "internal", "company_id": self.company.id,
                }).id
                for name in ("Concurrent First", "Concurrent Second")
            )
            for location_id in locations:
                env["stock.quant"]._update_available_quantity(
                    product, env["stock.location"].browse(location_id), 5,
                )
            return (product.id, *locations)

        product_id, first_location_id, second_location_id = self._setup_committed(setup)
        self._clear_log()

        def make_worker(location_id):
            def worker(env):
                env["stock.quant"]._update_available_quantity(
                    env["product.product"].browse(product_id),
                    env["stock.location"].browse(location_id), 1,
                )
                env.flush_all()
            return worker

        elapsed = self._run_concurrently({
            "a": make_worker(first_location_id),
            "b": make_worker(second_location_id),
        })
        for name, seconds in elapsed.items():
            self.assertLess(seconds, 2.0, f"transaction {name} waited on the log: {seconds}s")

    def test_concurrent_logs_reverse_order_do_not_wait(self):
        """Two products logged in opposite order in two transactions never deadlock."""

        def setup(env):
            return tuple(
                env["product.product"].create({
                    "name": name, "is_storable": True, "company_id": self.company.id,
                }).id
                for name in ("Reverse B", "Reverse C")
            )

        ids = self._setup_committed(setup)
        self._clear_log()

        def make_worker(order):
            def worker(env):
                change_model = env["omni.inventory.change"]
                for index in order:
                    change_model._omni_log([ids[index]])
                env.flush_all()
            return worker

        elapsed = self._run_concurrently({"a": make_worker((0, 1)), "b": make_worker((1, 0))})
        for name, seconds in elapsed.items():
            self.assertLess(seconds, 2.0, f"transaction {name} waited on the log: {seconds}s")

    def test_ingest_delete_does_not_wait_for_open_log(self):
        """Deleting logged rows never blocks a stock transaction still writing the log."""

        def setup(env):
            product = env["product.product"].create({
                "name": "Delete Race Product", "is_storable": True, "company_id": self.company.id,
            })
            location = env["stock.location"].create({
                "name": "Delete Race Stock", "usage": "internal", "company_id": self.company.id,
            })
            env["stock.quant"]._update_available_quantity(product, location, 5)
            return product.id

        product_id = self._setup_committed(setup)
        self._clear_log()

        producer_cr = self.registry.cursor()
        self.addCleanup(producer_cr.close)
        producer_env = self.env(cr=producer_cr)
        producer_env["omni.inventory.change"]._omni_log([product_id])
        producer_env.flush_all()

        # Ingest runs on a fresh cursor while the producer still holds its uncommitted insert.
        def ingest(env):
            start = time.monotonic()
            env["omni.store"]._omni_inventory_ingest()
            return time.monotonic() - start

        elapsed = self._fresh(ingest, commit=True)
        self.assertLess(elapsed, 2.0, f"ingest waited on the open log transaction: {elapsed}s")

        producer_cr.commit()
        self.assertTrue(
            self._fresh(lambda env: env["omni.inventory.change"].search_count([
                ("product_id", "=", product_id),
            ])),
            "a row committed after the ingest read must survive",
        )

    def test_ingest_late_commit_row_survives(self):
        """A row committed after ingest read the log still waits for the next run."""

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
            store.write({"inventory_export_enabled": True})
            product = env["product.product"].create({
                "name": "Late Commit Product", "is_storable": True, "company_id": self.company.id,
            })
            product._omni_create_mapping(store, code="LATE-01")
            return {
                "store_id": store.id,
                "product_id": product.id,
                "product_tmpl_id": product.product_tmpl_id.id,
                "location_id": location.id,
                "server_action_ids": fixture_server_action_ids(store),
            }

        fixtures = self._committed_orm_fixture(setup)
        store_id, product_id = fixtures["store_id"], fixtures["product_id"]
        self._clear_log()

        late_cr = self.registry.cursor()
        self.addCleanup(late_cr.close)
        late_env = self.env(cr=late_cr)
        late_env["omni.inventory.change"]._omni_log([product_id])
        late_env.flush_all()

        self._fresh(lambda env: env["omni.store"]._omni_inventory_ingest(), commit=True)
        self.assertEqual(
            self._fresh(lambda env: env["omni.inventory.change"].search_count([
                ("product_id", "=", product_id),
            ])),
            0,
            "an uncommitted row is invisible to the ingest, so it is not read and not deleted",
        )

        late_cr.commit()
        self.assertEqual(
            self._fresh(lambda env: env["omni.inventory.change"].search_count([
                ("product_id", "=", product_id),
            ])),
            1,
            "the late-committed row survives for the next run",
        )

        self._fresh(lambda env: env["omni.store"]._omni_inventory_ingest(), commit=True)
        self.assertFalse(self._fresh(lambda env: env["omni.inventory.change"].search_count([
            ("product_id", "=", product_id),
        ])), "the next run consumes it")
        self.assertEqual(self._fresh(lambda env: env["omni.inventory.queue"].search_count([
            ("store_id", "=", store_id), ("product_id", "=", product_id),
        ])), 1)

    # --- ingest queue rules (spec 4.2) ----------------------------------------------------

    def test_ingest_keeps_first_seen_and_promotes_full(self):
        """A waiting full row becomes a change row with logged_at as first_seen, then keeps it."""
        store = self._make_eligible(self.store)
        product = self._create_mapped_product(store, "Ingest Product", "ING-01")
        first = datetime(2026, 11, 17, 10, 0)
        second = datetime(2026, 11, 17, 10, 5)

        self.env["omni.inventory.queue"].create({
            "store_id": store.id,
            "product_id": product.id,
            "priority": "full",
            "first_seen": datetime(2026, 11, 17, 9, 0),
            "pending_since": datetime(2026, 11, 17, 9, 0),
            "next_attempt_at": datetime(2026, 11, 17, 9, 0),
        })
        self._log_at(product, first)
        self.env["omni.store"]._omni_inventory_ingest()

        row = self._queue_row(store, product)
        self.assertEqual(row.priority, "change")
        self.assertEqual(row.first_seen, first, "a promoted full row takes the logged_at time")
        self.assertEqual(row.pending_since, first)

        self._log_at(product, second)
        with patch.object(type(self.env["omni.store"]), "_omni_inventory_now", return_value=second):
            self.env["omni.store"]._omni_inventory_ingest()

        row.invalidate_recordset()
        self.assertEqual(row.first_seen, first, "a second change keeps first_seen")
        self.assertEqual(row.pending_since, second, "a second change advances pending_since")
        self.assertEqual(row.priority, "change")

    def test_ingest_skips_ineligible_store_and_unmapped(self):
        """Ineligible stores and unmapped products never reach the queue."""
        mapped = self._create_mapped_product(self.store, "Eligible Product", "ELIG-01")
        unmapped = self._create_product("Unmapped Product")

        # store is active but inventory export is off and it has no location mapping
        self._log_at(mapped, datetime(2026, 11, 17, 10, 0))
        self._log_at(unmapped, datetime(2026, 11, 17, 10, 0))
        self.env["omni.store"]._omni_inventory_ingest()

        self.assertFalse(self.env["omni.inventory.queue"].search([]))
        self.assertFalse(self.env["omni.inventory.change"].search([]), "read rows are always dropped")

        self._make_eligible(self.store)
        self._log_at(mapped, datetime(2026, 11, 17, 10, 1))
        self._log_at(unmapped, datetime(2026, 11, 17, 10, 1))
        self.env["omni.store"]._omni_inventory_ingest()

        rows = self.env["omni.inventory.queue"].search([])
        self.assertEqual(rows.mapped("product_id").ids, mapped.ids)

    def test_ingest_full_sync_request_clears_only_when_unchanged(self):
        """A full sync request queues every mapped product and is cleared once consumed."""
        store = self._make_eligible(self.store)
        product = self._create_mapped_product(store, "Full Sync Product", "FULL-01")
        requested_at = datetime(2026, 11, 17, 10, 0)
        store.write({"inventory_full_sync_requested_at": requested_at})

        self.env["omni.store"]._omni_inventory_ingest()

        row = self._queue_row(store, product)
        self.assertEqual(row.priority, "full")
        self.assertEqual(row.first_seen, requested_at)
        self.assertEqual(row.pending_since, requested_at)
        self.assertFalse(store.inventory_full_sync_requested_at)

    def test_ingest_full_sync_request_kept_when_re_requested(self):
        """A second request stored during the run is not cleared by the first one."""
        store = self._make_eligible(self.store)
        product = self._create_mapped_product(store, "Re-Request Product", "FULL-02")
        first = datetime(2026, 11, 17, 10, 0)
        second = datetime(2026, 11, 17, 10, 2)
        store.write({"inventory_full_sync_requested_at": first})

        original = type(self.env["omni.store"])._omni_inventory_queue_full_syncs

        def queue_then_rerequest(self_store, stores):
            original(self_store, stores)
            self.cr.execute(
                "UPDATE omni_store SET inventory_full_sync_requested_at = %s WHERE id = %s",
                (second, store.id),
            )

        with patch.object(
            type(self.env["omni.store"]), "_omni_inventory_queue_full_syncs", queue_then_rerequest,
        ):
            self.env["omni.store"]._omni_inventory_ingest()

        store.invalidate_recordset(["inventory_full_sync_requested_at"])
        self.assertEqual(
            store.inventory_full_sync_requested_at, second,
            "the request stored mid-run must survive the run that read the previous value",
        )
        self.assertEqual(self._queue_row(store, product).priority, "full")

    def test_ingest_expands_affected_products_per_company(self):
        """A hook that expands products adds the parent kit to the same company's store."""
        store = self._make_eligible(self.store)
        product = self._create_mapped_product(store, "Expand Product", "EXP-01")
        parent = self._create_mapped_product(store, "Expand Parent", "EXP-02")

        def expand(products):
            return products | self.env["product.product"].browse(parent.id)

        self._log_at(product, datetime(2026, 11, 17, 10, 0))
        with patch.object(
            type(self.env["product.product"]), "_omni_inventory_affected_products", expand,
        ):
            self.env["omni.store"]._omni_inventory_ingest()

        self.assertEqual(
            set(self.env["omni.inventory.queue"].search([]).mapped("product_id").ids),
            {product.id, parent.id},
        )

    def test_ingest_expansion_runs_under_explicit_company(self):
        """Expansion runs once per eligible store company, under that company's context."""
        store_b = self.env["omni.store"].create({
            "name": "Company B Store",
            "channel": "none",
            "state": "active",
            "company_id": self.company_b.id,
        })
        self._make_eligible(self.store)
        self._make_eligible(store_b, location=self.company_b_location)
        product = self._create_mapped_product(self.store, "Scoped Product", "SCOPE-01")
        product_b = self._create_mapped_product(store_b, "Scoped Product B", "SCOPE-02")
        seen = []

        def expand(products):
            seen.append((products.env.company.id, products.env.context.get("company_id")))
            return products

        self._log_at(product, datetime(2026, 11, 17, 10, 0))
        with patch.object(
            type(self.env["product.product"]), "_omni_inventory_affected_products", expand,
        ):
            self.env["omni.store"]._omni_inventory_ingest()

        self.assertEqual(
            sorted(seen),
            sorted([
                (self.company.id, self.company.id),
                (self.company_b.id, self.company_b.id),
            ]),
            "each expansion runs under one company, both in env.company and in the context",
        )
        self.assertTrue(self._queue_row(self.store, product))
        self.assertFalse(self._queue_row(store_b, product_b))

    def test_ingest_logs_nothing_when_log_empty(self):
        """An empty log leaves the queue untouched."""
        store = self._make_eligible(self.store)
        self._create_mapped_product(store, "Empty Log Product", "EMPTY-01")

        self.env["omni.store"]._omni_inventory_ingest()

        self.assertFalse(self.env["omni.inventory.queue"].search([]))


@tagged("post_install", "-at_install")
class TestInventoryQueueAccess(OmniCase):
    """Read-only manager ACL and the company rule on the queue."""

    def _queue_row(self):
        return self.env["omni.inventory.queue"].create({
            "store_id": self.store.id,
            "product_id": self.env["product.product"].create({"name": "Queue ACL Product"}).id,
            "priority": "change",
            "first_seen": datetime(2026, 11, 17, 10, 0),
            "pending_since": datetime(2026, 11, 17, 10, 0),
            "next_attempt_at": datetime(2026, 11, 17, 10, 0),
        })

    def test_queue_manager_read_only(self):
        """A manager reads the queue but cannot create, write or delete rows through the ORM."""
        row = self._queue_row()
        manager_env = self.env(user=self.manager_a)
        self.assertTrue(manager_env["omni.inventory.queue"].search([("id", "=", row.id)]))
        with self.assertRaises(AccessError):
            row.with_user(self.manager_a).write({"attempts": 3})
        with self.assertRaises(AccessError):
            row.with_user(self.manager_a).unlink()

    def test_queue_omni_user_has_no_access(self):
        """A plain omnichannel user gets no queue access at all."""
        row = self._queue_row()
        with self.assertRaises(AccessError):
            self.env(user=self.user_a)["omni.inventory.queue"].search([("id", "=", row.id)])

    def test_queue_company_rule(self):
        """A manager allowed only in another company cannot read a row of this company."""
        row = self._queue_row()
        manager_b_env = self.env(
            user=self.manager_b,
            context=dict(self.env.context, allowed_company_ids=[self.company_b.id]),
        )
        self.assertFalse(manager_b_env["omni.inventory.queue"].search([("id", "=", row.id)]))

    def test_released_code_company_rule(self):
        """A system user allowed only in another company cannot read a released listing code."""
        row = self.env["omni.inventory.released.code"].create({
            "store_id": self.store.id,
            "code": "REL-1",
        })
        system_b = self.env["res.users"].create({
            "name": "System B",
            "login": "system_b_released",
            "email": "system_b_released@example.com",
            "company_id": self.company_b.id,
            "company_ids": [Command.set([self.company_b.id])],
            "group_ids": [Command.set([
                self.env.ref("base.group_user").id,
                self.env.ref("base.group_system").id,
            ])],
        })
        system_b_env = self.env(
            user=system_b,
            context=dict(self.env.context, allowed_company_ids=[self.company_b.id]),
        )
        self.assertFalse(system_b_env["omni.inventory.released.code"].search([("id", "=", row.id)]))
