# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Tests for UX patterns ported from the Shopify reference inspection."""
from datetime import timedelta

from lxml import etree

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests.common import new_test_user, tagged
from odoo.tools.safe_eval import safe_eval

from .common import OmniCase


@tagged("post_install", "-at_install")
class TestUxPackage1To4(OmniCase):
    """Copy widgets, empty-state help texts, state legends, and Input Record default filter."""

    def test_01_sale_order_external_ref_copy_and_search(self):
        """Verify external reference field, copy widget, and search filter on sale.order."""
        sales_user = new_test_user(
            self.env,
            login="ux_sales_omni",
            groups="omni_core.group_omni_user,sales_team.group_sale_salesman",
            company_id=self.company.id,
            company_ids=[Command.set(self.company.ids)],
        )
        form = etree.fromstring(self.env["sale.order"].with_user(sales_user).get_view(view_type="form")["arch"])
        store_field = form.xpath("//field[@name='omni_store_id']")
        ref_field = form.xpath("//field[@name='omni_external_ref']")
        self.assertEqual(len(store_field), 1)
        self.assertEqual(len(ref_field), 1)
        self.assertEqual(ref_field[0].get("widget"), "CopyClipboardChar")

        search = etree.fromstring(self.env["sale.order"].with_user(sales_user).get_view(view_type="search")["arch"])
        self.assertEqual(len(search.xpath("//field[@name='omni_external_ref']")), 1)

    def test_picking_external_ref_copy(self):
        """A transfer displays its sale order's reference only when one is available."""
        order = self.env["sale.order"].create({"partner_id": self.env.user.partner_id.id})
        pickings = self.env["stock.picking"]
        picking = pickings.create({
            "picking_type_id": self.env.ref("stock.picking_type_out").id,
            "location_id": self.env.ref("stock.stock_location_stock").id,
            "location_dest_id": self.env.ref("stock.stock_location_customers").id,
            "sale_id": order.id,
        })
        self.assertFalse(picking.omni_external_ref)
        order.omni_external_ref = "UX-PICKING-REF"
        self.assertEqual(picking.omni_external_ref, order.omni_external_ref)

        form = pickings.get_view(self.env.ref("stock.view_picking_form").id, "form")
        ref_fields = etree.fromstring(form["arch"]).xpath("//field[@name='omni_external_ref']")
        self.assertEqual(len(ref_fields), 1)
        self.assertEqual(ref_fields[0].get("widget"), "CopyClipboardChar")
        self.assertEqual(ref_fields[0].get("invisible"), "not omni_external_ref")

    def test_02_input_record_default_filter_and_legend(self):
        """Verify Input Record default To Process filter and form state legend."""
        action = self.env.ref("omni_core.action_omni_input_record")
        self.assertEqual(safe_eval(action.context), {"search_default_to_process": 1})
        self.assertIn("Clear the To Process filter", action.help or "")

        search = etree.fromstring(
            self.env["omni.input.record"].with_user(self.user_a).get_view(view_type="search")["arch"]
        )
        to_process = search.xpath("//filter[@name='to_process']")
        self.assertEqual(len(to_process), 1)
        domain = safe_eval(to_process[0].get("domain"))
        self.assertEqual(domain, [("order_id", "=", False), ("skipped", "=", False)])

        form = etree.fromstring(
            self.env["omni.input.record"].with_user(self.user_a).get_view(view_type="form")["arch"]
        )
        self.assertEqual(len(form.xpath("//div[@name='state_legend']")), 1)

        order = self.env["sale.order"].create({
            "partner_id": self.env.user.partner_id.id,
            "company_id": self.company.id,
        })
        plain = self.env["omni.input.record"].create({
            "store_id": self.store.id,
            "name": "UX_PLAIN_1",
        })
        ordered = self.env["omni.input.record"].create({
            "store_id": self.store.id,
            "name": "UX_ORDERED_1",
            "order_id": order.id,
        })
        skipped = self.env["omni.input.record"].create({
            "store_id": self.store.id,
            "name": "UX_SKIPPED_1",
            "skipped": True,
        })
        matched = self.env["omni.input.record"].search([("store_id", "=", self.store.id)] + domain)
        self.assertIn(plain, matched)
        self.assertNotIn(ordered, matched)
        self.assertNotIn(skipped, matched)

    def test_03_empty_state_help_texts(self):
        """Verify empty-state help text on channel account and store actions."""
        for xmlid, expected in (
            ("omni_core.action_omni_channel_account", "No channel accounts yet"),
            ("omni_core.action_channel_account_stores", "No stores linked to this channel account"),
            ("omni_core.action_omni_store", "authorize the shop"),
        ):
            action = self.env.ref(xmlid)
            self.assertIn(expected, action.help or "", xmlid)


@tagged("post_install", "-at_install")
class TestUxPackage5To6(OmniCase):
    """Check the imported data button and the store card counters against the records they open."""

    @classmethod
    def setUpClass(cls):
        """Set up sales-only and omnichannel+sales users scoped to cls.company."""
        super().setUpClass()
        cls.sales_user = new_test_user(
            cls.env,
            login="ux_sales_only",
            groups="sales_team.group_sale_salesman",
            company_id=cls.company.id,
            company_ids=[Command.set(cls.company.ids)],
        )
        cls.omni_sales_user = new_test_user(
            cls.env,
            login="ux_omni_sales",
            groups="omni_core.group_omni_user,sales_team.group_sale_salesman",
            company_id=cls.company.id,
            company_ids=[Command.set(cls.company.ids)],
        )
        cls.other_store = cls.env["omni.store"].create({"name": "Other UX Store", "company_id": cls.company.id})

    def _create_order(self, store, **values):
        """Assign the order to the salesperson who opens the store card."""
        vals = {
            "partner_id": self.omni_sales_user.partner_id.id,
            "user_id": self.omni_sales_user.id,
            "company_id": store.company_id.id,
            "omni_store_id": store.id,
        }
        vals.update(values)
        return self.env["sale.order"].create(vals)

    def test_imported_data_action(self):
        """Open the linked snapshot with a clean context and enforce input record access."""
        order = self._create_order(self.store).with_user(self.omni_sales_user)
        with self.assertRaisesRegex(UserError, "No imported channel data is linked to this order"):
            order.action_omni_view_input_record()
        record = self.store._omni_create_input_record({"id": "UX_LINKED"})  # pylint: disable=protected-access
        record.order_id = order.id
        action = order.action_omni_view_input_record()
        self.assertEqual(action["res_model"], "omni.input.record")
        self.assertEqual(action["res_id"], record.id)
        self.assertEqual(action["view_mode"], "form")
        self.assertEqual(action["views"], [(False, "form")])
        self.assertEqual(action["context"], {})
        with self.assertRaises(AccessError):
            order.with_user(self.sales_user).action_omni_view_input_record()

    def test_imported_data_button_visibility(self):
        """Only omnichannel salespeople see the button on channel orders."""
        button = "//div[@name='button_box']/button[@name='action_omni_view_input_record']"
        orders = self.env["sale.order"]
        form = orders.with_user(self.omni_sales_user).get_view(view_type="form")
        self.assertEqual([node.get("invisible") for node in etree.fromstring(form["arch"]).xpath(button)],
                         ["not omni_store_id"])
        sales_form = orders.with_user(self.sales_user).get_view(view_type="form")
        self.assertFalse(etree.fromstring(sales_form["arch"]).xpath(button))

    def test_recent_orders_counter(self):
        """The count and action share the same seven-day window, cancellation rule and store."""
        now = fields.Datetime.now()
        recent = self._create_order(self.store, date_order=now - timedelta(days=2))
        self._create_order(self.store, date_order=now - timedelta(days=8))
        self._create_order(self.store, state="cancel")
        self._create_order(self.other_store)

        store = self.store.with_user(self.omni_sales_user)
        self.assertEqual(store.omni_order_7d_count, 1)
        action = store.action_omni_open_recent_orders()
        self.assertEqual(action["res_model"], "sale.order")
        self.assertEqual(action["domain"][0], ("omni_store_id", "=", store.id))
        self.assertEqual(action["domain"][1][0], "date_order")
        self.assertEqual(action["domain"][2], ("state", "!=", "cancel"))
        self.assertEqual(store.env["sale.order"].search(action["domain"]).ids, recent.ids)

    def test_failed_inputs_counter(self):
        """Only failed imports from the selected store contribute to its badge and drill-down."""
        pending, failed, done, skipped = [
            self.store._omni_create_input_record({"id": name})  # pylint: disable=protected-access
            for name in ("UX_PENDING", "UX_FAILED", "UX_DONE", "UX_SKIPPED")
        ]
        other = self.other_store._omni_create_input_record({"id": "UX_OTHER"})  # pylint: disable=protected-access
        self.env["queue.job"].search([("uuid", "in", (failed | done | skipped | other).mapped("job_uuid"))]).write({
            "state": "failed",
        })
        done.order_id = self._create_order(self.store)
        skipped.skipped = True
        states = [rec.state for rec in (pending, failed, done, skipped)]
        self.assertEqual(states, ["pending", "failed", "done", "skipped"])

        stores = (self.store | self.other_store).with_user(self.user_a)
        self.assertEqual(stores.mapped("omni_failed_input_count"), [1, 1])
        action = stores[0].action_omni_open_failed_inputs()
        self.assertEqual(action["res_model"], "omni.input.record")
        self.assertEqual(action["domain"], [("store_id", "=", self.store.id), ("id", "in", failed.ids)])
        self.assertEqual(action["context"], {})

    def test_kanban_counter_actions(self):
        """The store card exposes both counters and hides the failure badge at zero."""
        view = self.store.with_user(self.omni_sales_user).get_view(view_type="kanban")
        counters = etree.fromstring(view["arch"]).xpath("//div[@name='omni_counters']")[0]
        recent = counters.xpath(".//a[@name='action_omni_open_recent_orders']/field/@name")
        self.assertEqual(recent, ["omni_order_7d_count"])
        failed = counters.xpath(".//a[@name='action_omni_open_failed_inputs'][field[@name='omni_failed_input_count']]")
        self.assertEqual([link.get("t-if") for link in failed], ["record.omni_failed_input_count.raw_value"])

    def test_kanban_dashboard_actions(self):
        """The dashboard opens the store and runs, and keeps the form's quick-action safeguards."""
        arch = etree.fromstring(self.env.ref("omni_core.view_omni_store_kanban").arch)
        self.assertEqual(arch.xpath("normalize-space(//a[@type='open'])"), "Configure")
        runs = arch.xpath("//div[@name='omni_counters']/a[@name='action_view_import_runs'][@type='object']")
        self.assertEqual([link.get("groups") for link in runs], ["omni_core.group_omni_user"])
        self.assertEqual(runs[0].xpath("field/@name"), ["import_run_count"])

        for action, group, condition in (
            ("action_omni_import_orders_now", "omni_core.group_omni_user", "not is_order_import_enabled"),
            ("action_omni_activate", "omni_core.group_omni_manager", "state == 'active'"),
            ("action_omni_deactivate", "omni_core.group_omni_manager", "state != 'active'"),
        ):
            with self.subTest(action=action):
                buttons = arch.xpath("//footer//button[@type='object'][@name=$action]", action=action)
                self.assertEqual([(b.get("groups"), b.get("invisible")) for b in buttons], [(group, condition)])
        self.assertEqual(arch.xpath("//footer//button[@name='action_omni_deactivate']/@confirm"), [
            "Deactivate this store? Scheduled order imports and inventory exports will stop until it is reactivated."
        ])

    def test_kanban_dashboard_permissions(self):
        """Only managers see state changes, and only salespeople receive the order summary."""
        for user, has_sales, is_manager in (
            (self.user_a, False, False), (self.omni_sales_user, True, False), (self.manager_a, False, True),
        ):
            with self.subTest(user=user.login):
                arch = etree.fromstring(self.store.with_user(user).get_view(view_type="kanban")["arch"])
                self.assertEqual(bool(arch.xpath("//*[@t-if='record.omni_order_7d_count.raw_value == 0']")), has_sales)
                self.assertTrue(arch.xpath("//footer//button[@name='action_omni_import_orders_now']"))
                for action in ("action_omni_activate", "action_omni_deactivate"):
                    self.assertEqual(bool(arch.xpath("//footer//button[@name=$action]", action=action)), is_manager)


@tagged("post_install", "-at_install")
class TestUxItem7Systray(OmniCase):
    """Check store visibility and the public status payload used by the systray."""

    def test_systray_requires_omnichannel_group(self):
        """An internal user without omnichannel access receives an empty menu."""
        user = new_test_user(self.env, login="ux_systray_internal", groups="base.group_user")
        self.assertEqual(self.env["omni.store"].with_user(user).omni_systray_status(), [])

    def test_systray_active_store_payload(self):
        """Only active stores in the user's company appear, with display fields only."""
        inactive, other_company = self.env["omni.store"].create([
            {"name": "Inactive store", "state": "inactive", "company_id": self.company.id},
            {"name": "Other company store", "state": "active", "company_id": self.company_b.id},
        ])
        synced = fields.Datetime.now()
        self.store.last_order_sync_datetime = synced
        statuses = self.env["omni.store"].with_user(self.user_a).omni_systray_status()
        by_id = {status["id"]: status for status in statuses}
        self.assertNotIn(inactive.id, by_id)
        self.assertNotIn(other_company.id, by_id)
        self.assertEqual(by_id[self.store.id], {
            "id": self.store.id,
            "name": self.store.name,
            "channel": self.store.channel,
            "last_order_sync_datetime": fields.Datetime.to_string(synced),
            "level": "ok",
            "message": "Healthy",
        })

    def test_systray_failed_import(self):
        """A failed input raises the store status to danger and reports its count."""
        record = self.store._omni_create_input_record({"id": "UX_SYSTRAY_FAILED"})  # pylint: disable=protected-access
        self.env["queue.job"].search([("uuid", "=", record.job_uuid)]).write({"state": "failed"})
        statuses = self.env["omni.store"].with_user(self.user_a).omni_systray_status()
        status = next(item for item in statuses if item["id"] == self.store.id)
        self.assertEqual((status["level"], status["message"]), ("danger", "1 failed import(s)"))
        self.assertIs(status["last_order_sync_datetime"], False)
