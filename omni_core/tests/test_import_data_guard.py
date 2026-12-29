# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Imported order data can only be changed by server code and Omnichannel Administrators."""
from lxml import etree

from odoo.exceptions import AccessError
from odoo.fields import Command
from odoo.tests.common import tagged

from .common import OmniCase, create_store_without_default_products


@tagged("post_install", "-at_install")
class TestImportDataGuard(OmniCase):
    """Staff keep importing and retrying orders but cannot edit what the channel sent."""

    def test_staff_cannot_change_channel_order_data(self):
        """Staff calls cannot replace what the channel sent; managers still can."""
        record = self.env["omni.input.record"].create({
            "store_id": self.store.id, "name": "ORD_LOCKED", "raw_data": {"total": 100}, "update_required": False,
        })
        other_store = create_store_without_default_products(self.env, {
            "name": "Other Store", "channel": "none", "company_id": self.company.id,
        })
        order = self.env["sale.order"].create({
            "partner_id": self.user_a.partner_id.id, "company_id": self.company.id,
        })
        self.env.flush_all()
        for vals in (
            {"raw_data": {"total": 1}},
            {"order_id": order.id},
            {"skipped": True},
            {"name": "ORD_RENAMED"},
            {"store_id": other_store.id},
            {"update_required": False},
        ):
            with self.subTest(vals=vals), self.assertRaises(AccessError), self.env.cr.savepoint():
                record.with_user(self.user_a).write(vals)
        self.assertEqual(record.raw_data, {"total": 100})

        record.with_user(self.user_a).write({"update_required": True, "skip_reason": "Asked the shop"})
        self.assertTrue(record.update_required)
        record.with_user(self.manager_a).write({"skipped": True})
        self.assertEqual(record.state, "skipped")

    def test_staff_cannot_create_forged_channel_order_data(self):
        """Creating a record, directly or through context defaults, cannot carry order data either."""
        order = self.env["sale.order"].create({
            "partner_id": self.user_a.partner_id.id, "company_id": self.company.id,
        })
        self.env.flush_all()
        inputs = self.env["omni.input.record"].with_user(self.user_a)
        for vals in (
            {"raw_data": {"total": 1}}, {"order_id": order.id}, {"skipped": True}, {"update_required": False},
        ):
            context = {f"default_{field}": value for field, value in vals.items()}
            with self.subTest(vals=vals), self.assertRaises(AccessError), self.env.cr.savepoint():
                inputs.create({"store_id": self.store.id, "name": "ORD_FORGED", **vals})
            with self.subTest(context=context), self.assertRaises(AccessError), self.env.cr.savepoint():
                inputs.with_context(**context).create({"store_id": self.store.id, "name": "ORD_FORGED"})

    def _personal_defaults(self, values):
        """Save default values as the staff user, the way any user can from the client."""
        defaults = self.env["ir.default"].with_user(self.user_a)
        for name, value in values.items():
            defaults.set("omni.input.record", name, value, user_id=True)
        return defaults.search([("user_id", "=", self.user_a.id)])

    def test_staff_cannot_forge_order_data_with_personal_defaults(self):
        """A personal default is refused like a value passed directly."""
        order = self.env["sale.order"].create({
            "partner_id": self.user_a.partner_id.id, "company_id": self.company.id,
        })
        inputs = self.env["omni.input.record"].with_user(self.user_a)
        for vals in (
            {"raw_data": {"total": 1}}, {"order_id": order.id}, {"skipped": True}, {"update_required": False},
        ):
            saved = self._personal_defaults(vals)
            self.env.flush_all()
            with self.subTest(vals=vals), self.assertRaises(AccessError), self.env.cr.savepoint():
                inputs.create({"store_id": self.store.id, "name": "ORD_DEFAULTS"})
            saved.unlink()
        record = inputs.create({"store_id": self.store.id, "name": "ORD_DEFAULTS"})
        self.assertEqual((record.raw_data, record.update_required), (False, True))

    def test_import_ignores_personal_defaults_and_needs_create_right(self):
        """An import run by staff keeps only channel data, and still needs their create right."""
        order = self.env["sale.order"].create({
            "partner_id": self.user_a.partner_id.id, "company_id": self.company.id,
        })
        self._personal_defaults({"order_id": order.id, "skipped": True})
        store = self.store.with_user(self.user_a)
        record = store._omni_create_input_record(  # pylint: disable=protected-access
            {"id": "ORD_CLEAN", "data": {"total": 100}})
        self.assertEqual(
            (record.raw_data, record.order_id.id, record.skipped, record.update_required),
            ({"total": 100}, False, False, True))

        self.env.ref("omni_core.access_omni_input_record_user").operation = "ru"
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            store._omni_create_input_record({"id": "ORD_DENIED"})  # pylint: disable=protected-access

    def test_staff_form_locks_import_decisions(self):
        """Staff see the skip and reload switches read-only; managers can still change them."""
        for user, locked in ((self.user_a, True), (self.manager_a, False)):
            with self.subTest(user=user.login):
                form = etree.fromstring(  # pylint: disable=c-extension-no-member
                    self.env["omni.input.record"].with_user(user).get_view(view_type="form")["arch"])
                for name in ("skipped", "update_required"):
                    nodes = form.xpath(f"//field[@name='{name}']")
                    self.assertEqual(len(nodes), 1)
                    self.assertEqual(bool(nodes[0].get("readonly")), locked)

    def test_staff_import_and_retry_use_channel_data(self):
        """A staff import still builds the order, and a retry reloads it instead of trusting stored data."""
        staff = self.env["res.users"].create({
            "name": "Shopee import test bot", "login": "import-guard-test-bot",
            "company_id": self.company.id, "company_ids": [Command.set(self.company.ids)],
            "group_ids": [Command.set(self.env.ref("omni_core.user_omni_sync").group_ids.ids)],
        })
        self.env["ir.config_parameter"].set_int("omni_core.shopee_sync_user_id", staff.id)
        self.env["product.product"].create({
            "name": "Import guard product", "default_code": "SKU-PROD-1", "type": "consu",
            "company_id": self.company.id, "taxes_id": [Command.clear()],
        })
        self.assertFalse(staff.has_group("omni_core.group_omni_manager"))

        def contract(code, price):
            return {"id": code, "ref": code, "amount_total": price, "lines": [
                {"id": f"{code}-l1", "sku": "SKU-PROD-1", "qty": 1.0, "price_unit": price}]}

        self.fake_adapter.orders = [contract("ORD_STAFF_NEW", 100.0), contract("ORD_STAFF_RETRY", 100.0)]
        store = self.store.with_user(staff)
        imported = store._omni_create_input_record(  # pylint: disable=protected-access
            contract("ORD_STAFF_NEW", 100.0))
        self.assertEqual((imported.env.uid, imported.env.su), (staff.id, False))
        stale = self.env["omni.input.record"].create({
            "store_id": self.store.id, "name": "ORD_STAFF_RETRY",
            "raw_data": contract("ORD_STAFF_RETRY", 1.0), "update_required": False,
        }).with_user(staff)
        self.assertTrue(stale.action_retry())
        self.perform_jobs()
        for record in (imported, stale):
            with self.subTest(order=record.name):
                self.assertEqual(record.state, "done")
                self.assertEqual(record.sudo().order_id.amount_total, 100.0)
                self.assertEqual(record.sudo().order_id.create_uid, staff)
