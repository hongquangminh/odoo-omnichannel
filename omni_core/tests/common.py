# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access
"""Shared test fixtures and OmniCase base class for omnichannel test suites."""
import contextlib
from datetime import datetime, timedelta
from unittest.mock import patch

from lxml import etree

from odoo.exceptions import AccessError
from odoo.fields import Command
from odoo.tests.common import TransactionCase

from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module

from ..adapter import OmniAdapter


def create_store_without_default_products(env, values):
    """Keep unrelated fixtures independent of the product and accounting activity setup."""
    stores = env["omni.store"]
    with patch.object(type(stores), "_omni_ensure_default_products", return_value=[]):
        return stores.create(values)


def fixture_server_action_ids(store):
    """Export and import cron server actions created with a store fixture."""
    ids = []
    for cron in (store.inventory_cron_id, store.receive_orders_cron_id):
        action = cron.ir_actions_server_id if cron else False
        if action:
            ids.append(action.id)
    return ids


def manager_form_pages(env):
    """Return the store form tabs an Omnichannel manager sees, as ``{name: label}`` in the env language."""
    manager = env["res.users"].create({
        "name": "I18N Overview Manager", "login": "i18n_overview_manager",
        "group_ids": [Command.set([
            env.ref("base.group_user").id, env.ref("omni_core.group_omni_manager").id])],
    })
    arch = env["omni.store"].with_user(manager).get_view(view_type="form")["arch"]
    root = etree.fromstring(arch)  # pylint: disable=c-extension-no-member
    return {page.get("name"): page.get("string") for page in root.xpath("//notebook/page")}


class FakeClock:
    """Deterministic clock the dispatcher reads; the fake adapter moves it instead of sleeping."""

    def __init__(self, start):
        self.now = start

    def advance(self, seconds):
        """Move the clock forward by ``seconds``."""
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


class FakeOmniAdapter(OmniAdapter):  # pylint: disable=abstract-method
    """Fake adapter with shared in-memory orders, locations and per-request inventory outcomes."""

    shared_orders = []
    shared_pages = []
    shared_run_end = None
    shared_run_is_held = False
    receive_orders_side_effect = None
    shared_locations = []
    shared_exported_inventory = []
    shared_inventory_calls = []
    shared_inventory_contexts = []
    shared_inventory_outcome = None
    shared_inventory_chunk_size = None
    shared_inventory_delay = 0.0
    shared_inventory_clock = None

    @classmethod
    def reset(cls):
        """Reset all shared fake adapter state between tests."""
        cls.shared_orders.clear()
        cls.shared_pages.clear()
        cls.shared_run_end = None
        cls.shared_run_is_held = False
        cls.receive_orders_side_effect = None
        cls.shared_locations.clear()
        cls.shared_exported_inventory.clear()
        cls.shared_inventory_calls.clear()
        cls.shared_inventory_contexts.clear()
        cls.shared_inventory_outcome = None
        cls.shared_inventory_chunk_size = None
        cls.shared_inventory_delay = 0.0
        cls.shared_inventory_clock = None

    @classmethod
    def set_pages(cls, pages):
        """Configure prepared sequence of (orders, next_page_token) pages."""
        cls.shared_pages = list(pages)

    @classmethod
    def set_run_end(cls, dt):
        """Configure adapter target run end datetime."""
        cls.shared_run_end = dt

    @classmethod
    def set_held(cls, held=True):
        """Configure adapter hold state."""
        cls.shared_run_is_held = held

    @classmethod
    def set_locations(cls, locations):
        """Configure prepared locations returned by get_locations()."""
        cls.shared_locations = list(locations)

    @classmethod
    def set_inventory_outcome(cls, outcome):
        """Configure ``outcome(adapter, codes, request_index) -> dict | Exception``."""
        cls.shared_inventory_outcome = outcome

    @classmethod
    def set_inventory_chunk_size(cls, size):
        """Configure how many codes one fake request carries; None puts them all in one."""
        cls.shared_inventory_chunk_size = size

    @classmethod
    def set_inventory_delay(cls, delay, clock=None):
        """Make a fake request cost ``delay`` seconds on ``clock``: a number or ``fn(adapter)``."""
        cls.shared_inventory_delay = delay
        if clock is not None:
            cls.shared_inventory_clock = clock

    @property
    def orders(self):
        """Shared order fixtures for test assertions."""
        return self.shared_orders

    @orders.setter
    def orders(self, value):
        self.shared_orders.clear()
        self.shared_orders.extend(value)

    def receive_orders(self, page_token=None):
        side_effect = type(self).receive_orders_side_effect
        if side_effect is not None:
            if callable(side_effect):
                return side_effect(page_token=page_token)
            if hasattr(side_effect, "__iter__"):
                return next(iter(side_effect))
        if self.shared_pages:
            return self.shared_pages.pop(0)
        return (list(self.shared_orders), None)

    def receive_order(self, code):
        for o in self.shared_orders:
            if str(o.get("order_sn")) == str(code) or str(o.get("code")) == str(code) or str(o.get("id")) == str(code):
                return o
        return None

    def parse_order(self, raw: dict) -> dict:
        return raw

    def run_end_datetime(self):
        return self.shared_run_end

    def run_is_held(self) -> bool:
        return bool(self.shared_run_is_held)

    def get_locations(self) -> list[dict]:
        return list(type(self).shared_locations)

    def iter_export_inventory(self, data: dict):
        """Yield one outcome batch per fake request, advancing the fake clock instead of sleeping."""
        cls = type(self)
        cls.shared_exported_inventory.append(dict(data))
        cls.shared_inventory_contexts.append({
            "context": dict(self.env.context),
            "company_id": self.env.company.id,
            "user_id": self.env.uid,
            "store_id": self.store.id,
        })
        codes = list(data)
        chunk_size = cls.shared_inventory_chunk_size or max(len(codes), 1)
        index = 0
        for start in range(0, len(codes), chunk_size):
            chunk = codes[start:start + chunk_size]
            cls.shared_inventory_calls.append(list(chunk))
            delay = cls.shared_inventory_delay
            if callable(delay):
                delay = delay(self)  # pylint: disable=not-callable
            if delay and cls.shared_inventory_clock is not None:
                cls.shared_inventory_clock.advance(delay)
            outcome = cls.shared_inventory_outcome
            result = outcome(self, chunk, index) if outcome else None
            index += 1
            if isinstance(result, BaseException):
                yield [(code, "failed", type(result).__name__) for code in codes[start:]]
                return True
            outcomes = result or {}
            yield [(code, *outcomes.get(code, ("delivered", ""))) for code in chunk]
        return False


class OmniCase(TransactionCase):
    """Shared base test case for Omnichannel test suites."""

    company_currency_xmlid = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        if cls.company_currency_xmlid is not None:
            currency = cls.env.ref(cls.company_currency_xmlid)
            currency.active = True
            cls.company.currency_id = currency
        cls.company_b = cls.env["res.company"].create({"name": "Company B"})

        cls.user_a = cls.env["res.users"].create({
            "name": "User A",
            "login": "user_a",
            "email": "user_a@example.com",
            "company_id": cls.company.id,
            "company_ids": [Command.set([cls.company.id])],
            "group_ids": [Command.set([
                cls.env.ref("base.group_user").id,
                cls.env.ref("omni_core.group_omni_user").id,
            ])],
        })

        cls.manager_a = cls.env["res.users"].create({
            "name": "Manager A",
            "login": "manager_a",
            "email": "manager_a@example.com",
            "company_id": cls.company.id,
            "company_ids": [Command.set([cls.company.id])],
            "group_ids": [Command.set([
                cls.env.ref("base.group_user").id,
                cls.env.ref("omni_core.group_omni_manager").id,
            ])],
        })

        cls.user_b = cls.env["res.users"].create({
            "name": "User B",
            "login": "user_b",
            "email": "user_b@example.com",
            "company_id": cls.company_b.id,
            "company_ids": [Command.set([cls.company_b.id])],
            "group_ids": [Command.set([
                cls.env.ref("base.group_user").id,
                cls.env.ref("omni_core.group_omni_user").id,
            ])],
        })

        cls.manager_b = cls.env["res.users"].create({
            "name": "Manager B",
            "login": "manager_b",
            "email": "manager_b@example.com",
            "company_id": cls.company_b.id,
            "company_ids": [Command.set([cls.company_b.id])],
            "group_ids": [Command.set([
                cls.env.ref("base.group_user").id,
                cls.env.ref("omni_core.group_omni_manager").id,
            ])],
        })

        cls.store = cls.env["omni.store"].create({
            "name": "Test Store A",
            "channel": "none",
            "state": "active",
            "company_id": cls.company.id,
        })

        FakeOmniAdapter.reset()
        cls.fake_adapter = FakeOmniAdapter(cls.store)

    def setUp(self):
        super().setUp()
        FakeOmniAdapter.reset()
        self.fake_adapter = FakeOmniAdapter(self.store)
        self.fake_adapter_patcher = patch.object(
            type(self.env["omni.store"]),
            "_omni_adapter_class",
            return_value=FakeOmniAdapter,
        )
        self.fake_adapter_patcher.start()
        self.addCleanup(self.fake_adapter_patcher.stop)

    def perform_jobs(self, method_name=None, catch_exceptions=False):
        """Execute pending jobs using Job.load(...).perform()."""
        domain = [("state", "=", "pending")]
        if method_name:
            domain.append(("method_name", "=", method_name))
        results = []
        for _ in range(20):
            jobs = self.env["queue.job"].search(domain, order="id")
            if not jobs:
                break
            for job_record in jobs:
                try:
                    with self.env.cr.savepoint():
                        res = Job.load(self.env, job_record.uuid).perform()
                    job_record.state = "done"
                    results.append(res)
                except Exception as ex:  # pylint: disable=broad-exception-caught
                    job_record.write({
                        "state": "failed",
                        "exc_message": str(ex),
                    })
                    if not catch_exceptions:
                        raise
            if method_name:
                break
        return results

    def assert_company_isolated(self, record, user=None):
        """Verify record cannot be read across company boundaries."""
        user = user or self.user_b
        user_env = self.env(
            user=user,
            context=dict(self.env.context, allowed_company_ids=[user.company_id.id]),
        )
        results = user_env[record._name].search([("id", "=", record.id)])
        self.assertNotIn(
            record.id,
            results.ids,
            f"User {user.name} should not find {record} in search across companies",
        )
        with self.assertRaises(AccessError):
            user_env[record._name].browse(record.id).read()


class InventoryDispatchCase(OmniCase):
    """Base case driving the one-minute dispatcher on a fake clock, without committing."""

    clock_start = datetime(2026, 11, 17, 10, 0)
    budget_seconds = 600.0
    # A test that must run the real `_omni_inventory_commit` sets this to False.
    patch_commit = True
    # Set to None in a subclass that must exercise the store's real adapter with only the
    # network layer mocked.
    adapter_class = FakeOmniAdapter

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.stock_location = cls.env["stock.location"].search([
            ("usage", "=", "internal"),
            ("company_id", "in", [cls.company.id, False]),
        ], limit=1)
        if not cls.stock_location:
            cls.stock_location = cls.env["stock.location"].create({
                "name": "Dispatcher Stock",
                "usage": "internal",
                "company_id": cls.company.id,
            })

    def setUp(self):
        super().setUp()
        self.clock = FakeClock(self.clock_start)
        self.budget = timedelta(seconds=self.budget_seconds)
        self.run_started_at = self.clock_start
        self.commit_calls = []
        for attribute, method in (
            ("_omni_inventory_now", self._fake_now),
            ("_omni_inventory_commit", self._fake_commit),
        ):
            if attribute == "_omni_inventory_commit" and not self.patch_commit:
                continue
            patcher = patch.object(type(self.env["omni.store"]), attribute, method)
            patcher.start()
            self.addCleanup(patcher.stop)
        if self.adapter_class is not None:
            adapter_patcher = patch.object(
                type(self.env["omni.store"]), "_omni_adapter_class",
                return_value=self.adapter_class,
            )
            adapter_patcher.start()
            self.addCleanup(adapter_patcher.stop)
        FakeOmniAdapter.set_inventory_delay(0.0, self.clock)
        self.env["omni.inventory.change"].search([]).unlink()
        self.env["omni.inventory.queue"].search([]).unlink()

    def _fake_now(self, *args, **kwargs):
        del args, kwargs
        return self.clock.now

    def _fake_commit(self, processed=0, *, remaining=None):
        """Stand-in for `ir.cron._commit_progress`: never commits, returns this run's budget left."""
        self.commit_calls.append((processed, remaining))
        return max((self.run_started_at + self.budget - self.clock.now).total_seconds(), 0.0)

    # --- fixtures -------------------------------------------------------------------------

    def create_product(self, name, is_storable=True, company=None):
        """Create a product for dispatcher fixtures."""
        return self.env["product.product"].create({
            "name": name,
            "is_storable": is_storable,
            "company_id": (company or self.company).id,
        })

    def create_mapping(self, product, store, code):
        """Map a product to an external code on a store."""
        product.with_company(store.company_id)._omni_create_mapping(store, code=code)
        return product

    def create_store_location(self, store, location=None, external_id="default"):
        """Map one external location of a store to an internal stock location."""
        return self.env["omni.store.location"].create({
            "store_id": store.id,
            "external_location_id": external_id,
            "name": external_id,
            "location_ids": [Command.set((location or self.stock_location).ids)],
        })

    def make_eligible(self, store, location=None):
        """Give a store a location mapping and turn its inventory export on."""
        self.create_store_location(store, location=location)
        store.write({"inventory_export_enabled": True})
        return store

    def store_location(self, store):
        """The internal stock location behind this store's single external location."""
        return store.location_ids.location_ids[:1]

    def set_qty(self, product, qty, location=None, log=False):
        """Set the on-hand quantity of a product, by default without a change-log row.

        Fixtures must not write the log: its `now()` is the wall clock, which would race the fake
        clock and leave rows the dispatcher keeps re-sending. Tests that need a logged change call
        `log_change` explicitly.
        """
        if not qty:
            return
        with self._quiet_change_log(not log):
            self.env["stock.quant"]._update_available_quantity(
                product, location or self.stock_location, qty,
            )

    @contextlib.contextmanager
    def _quiet_change_log(self, quiet=True):
        """Silence the stock-quant hook so only explicit `log_change` rows exist."""
        if not quiet:
            yield
            return
        patcher = patch.object(
            type(self.env["omni.inventory.change"]), "_omni_log", lambda *args, **kwargs: None,
        )
        with patcher:
            yield

    def log_change(self, product, logged_at, bom_changed=False):
        """Append a change-log row with an explicit timestamp, as a stock transaction would."""
        self.env.cr.execute(
            "INSERT INTO omni_inventory_change (product_id, bom_changed, logged_at) VALUES (%s, %s, %s)",
            (product.id, bom_changed, logged_at),
        )
        self.env["omni.inventory.change"].invalidate_model()

    def queue_rows(self, store=None):
        """Queue rows of one store, or of every store."""
        domain = [("store_id", "=", store.id)] if store else []
        return self.env["omni.inventory.queue"].search(domain)

    def queue_row(self, store, product):
        """The single queue row of a store and product, or an empty recordset."""
        return self.env["omni.inventory.queue"].search([
            ("store_id", "=", store.id),
            ("product_id", "=", product.id),
        ], limit=1)

    def add_queue_row(self, store, product, **vals):
        """Create a queue row directly, for fixtures that must start from a given state."""
        values = {
            "store_id": store.id,
            "product_id": product.id,
            "priority": "change",
            "first_seen": self.clock.now,
            "pending_since": self.clock.now,
            "next_attempt_at": self.clock.now,
        }
        values.update(vals)
        return self.env["omni.inventory.queue"].create(values)

    def run_dispatch(self):
        """Run one dispatcher pass over every eligible store, with a fresh time budget."""
        self.run_started_at = self.clock.now
        return self.env["omni.store"]._omni_inventory_dispatch_cron()

    def queue_full_syncs(self, stores):
        """Turn pending full-sync requests into queue rows."""
        return self.env["omni.store"]._omni_inventory_queue_full_syncs(stores)

    def ingest_inventory(self):
        """Ingest one bounded batch of logged inventory changes."""
        return self.env["omni.store"]._omni_inventory_ingest()

    def inventory_payload(self, store, rows):
        """Build the batched inventory payload for these queue rows."""
        return store._omni_inventory_payload(rows)
