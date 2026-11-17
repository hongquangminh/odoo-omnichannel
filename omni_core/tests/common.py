# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access
"""Shared test fixtures and OmniCase base class for omnichannel test suites."""
from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.fields import Command
from odoo.tests.common import TransactionCase

from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module

from ..adapter import OmniAdapter


class FakeOmniAdapter(OmniAdapter):  # pylint: disable=abstract-method
    """Fake adapter for tests with shared in-memory order list and pagination."""

    shared_orders = []
    shared_pages = []
    shared_run_end = None
    shared_run_is_held = False
    receive_orders_side_effect = None
    shared_locations = []
    shared_exported_inventory = []
    shared_export_inventory_errors = []
    export_inventory_side_effect = None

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
        cls.shared_export_inventory_errors.clear()
        cls.export_inventory_side_effect = None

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
    def set_export_errors(cls, errors):
        """Configure prepared per-code error tuples returned by export_inventory()."""
        cls.shared_export_inventory_errors = list(errors)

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

    def export_inventory(self, data: dict) -> list[tuple]:
        type(self).shared_exported_inventory.append(dict(data))
        side_effect = type(self).export_inventory_side_effect
        if side_effect is not None:
            if isinstance(side_effect, BaseException):
                raise side_effect
            if isinstance(side_effect, type) and issubclass(side_effect, BaseException):
                raise side_effect()
            if callable(side_effect):
                return side_effect(data)  # pylint: disable=not-callable
            return side_effect
        return list(type(self).shared_export_inventory_errors)


class OmniCase(TransactionCase):
    """Shared base test case for Omnichannel test suites."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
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
