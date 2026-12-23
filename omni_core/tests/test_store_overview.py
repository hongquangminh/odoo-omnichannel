# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,missing-class-docstring,missing-function-docstring,invalid-name
# pylint: disable=c-extension-no-member,expression-not-assigned,import-error,no-name-in-module
"""The Omnichannel menu tree and the Overview kanban (display only, no business rule)."""
from lxml import etree

from odoo.exceptions import AccessError
from odoo.tests.common import tagged

from .common import OmniCase


@tagged("post_install", "-at_install")
class TestStoreOverview(OmniCase):
    """Menu order, the Overview entry point and the helpers behind the kanban counters."""

    def test_01_root_children_are_in_section_order(self):
        """Analytics follows Overview; External Records and Mappings sit between Operations and Exceptions."""
        root = self.env.ref("omni_core.menu_omni_root")
        expected = [
            "omni_core.menu_omni_overview", "omni_core.menu_omni_analytics",
            "omni_core.menu_omni_operations", "omni_core.menu_omni_external_records",
            "omni_core.menu_omni_mappings", "omni_core.menu_omni_exceptions",
            "omni_core.menu_omni_finance", "omni_core.menu_omni_config", "omni_core.menu_omni_technical",
        ]
        children = root.child_id.sorted(lambda menu: (menu.sequence, menu.id))
        self.assertEqual(children.ids, [self.env.ref(xmlid).id for xmlid in expected])

    def test_02_no_two_siblings_share_a_sequence(self):
        """Sequences are unique inside every parent of the Omnichannel tree."""
        root = self.env.ref("omni_core.menu_omni_root")
        pending = root
        while pending:
            for parent in pending:
                sequences = parent.child_id.mapped("sequence")
                self.assertEqual(len(sequences), len(set(sequences)), parent.complete_name)
            pending = pending.child_id

    def test_03_overview_opens_the_kanban_first(self):
        """The first menu opens the Stores kanban; the Configuration entry stays a plain list."""
        overview = self.env.ref("omni_core.menu_omni_overview")
        self.assertEqual(overview.action.view_mode.split(",")[0], "kanban")
        help_text = self.env.ref("omni_core.action_omni_overview").help
        self.assertIn("No stores are visible", help_text)
        self.assertIn("An Omnichannel manager can create and connect a store in Configuration → Stores.", help_text)
        self.assertEqual(self.env.ref("omni_core.action_omni_store").view_mode, "list,form")

    def test_04_technical_menu_is_for_managers_in_debug_mode_only(self):
        """Technical shows for a manager who also has technical features and queue-job rights, in debug mode only."""
        technical = self.env.ref("omni_core.menu_omni_technical")
        overview = self.env.ref("omni_core.menu_omni_overview")
        menus = self.env["ir.ui.menu"]
        extra = self.env.ref("base.group_no_one") | self.env.ref("queue_job.group_queue_job_manager")
        for group in extra:
            (self.manager_a | self.user_a).write({"group_ids": [(4, group.id)]})
        self.assertIn(technical.id, menus.with_user(self.manager_a)._visible_menu_ids(True))
        self.assertNotIn(technical.id, menus.with_user(self.manager_a)._visible_menu_ids(False))
        self.assertNotIn(technical.id, menus.with_user(self.user_a)._visible_menu_ids(True))
        self.assertIn(overview.id, menus.with_user(self.user_a)._visible_menu_ids(False))

    def test_05_kanban_has_the_slots_the_modules_fill(self):
        """The kanban offers the badge and counter slots and shows the last sync."""
        arch = etree.fromstring(self.env["omni.store"].with_user(self.manager_a).get_view(view_type="kanban")["arch"])
        self.assertTrue(arch.xpath("//div[@name='omni_badges']"))
        self.assertTrue(arch.xpath("//div[@name='omni_counters']"))
        self.assertTrue(arch.xpath("//field[@name='last_order_sync_datetime']"))

    def test_06_count_by_store_returns_zero_for_a_store_without_records(self):
        """Every store has an entry, also when nothing matches; no store reads another store's records."""
        other = self.env["omni.store"].create({"name": "Overview Other", "channel": "none",
                                               "company_id": self.company.id})
        counts = (self.store | other)._omni_count_by_store("omni.input.record", [])
        self.assertEqual(counts, {self.store.id: 0, other.id: 0})
        self.assertEqual(self.env["omni.store"]._omni_count_by_store("omni.input.record", []), {})

    def test_07_open_counter_limits_the_action_to_the_store(self):
        """The action a counter opens shows the same records the counter counted, nothing else."""
        action = self.store._omni_open_counter("omni_core.action_omni_input_record", [("name", "=", "x")])
        self.assertEqual(action["domain"], [("store_id", "=", self.store.id), ("name", "=", "x")])
        self.assertEqual(action["res_model"], "omni.input.record")
        self.assertEqual(action["context"], {})

    def test_channel_account_menu_and_store_button(self):
        menu = self.env.ref("omni_core.menu_omni_channel_account")
        stores_menu = self.env.ref("omni_core.menu_omni_store")
        self.assertEqual(menu.parent_id, stores_menu.parent_id)
        self.assertEqual(menu.sequence, 15)
        menus = self.env["ir.ui.menu"]
        self.assertIn(menu.id, menus.with_user(self.manager_a)._visible_menu_ids(False))
        self.assertNotIn(menu.id, menus.with_user(self.user_a)._visible_menu_ids(True))

        accounts = self.env["omni.channel.account"].with_user(self.manager_a)
        account = accounts.create({"name": "Overview Account"})
        self.store.channel_account_id = account
        with self.assertRaises(AccessError):
            account.with_user(self.user_a).read(["name"])
        self.assertEqual(self.store.with_user(self.user_a).channel_account_display_name, account.name)
        arch = etree.fromstring(accounts.get_view(view_type="form")["arch"])
        button = arch.xpath("//button[field[@name='store_count']]")
        self.assertEqual(len(button), 1)
        action = self.env["ir.actions.act_window"].browse(int(button[0].get("name")))
        self.assertEqual(action.res_model, "omni.store")
        self.assertEqual(action.domain, "[('channel_account_id', '=', active_id)]")
        self.assertEqual(account.store_count, 1)

    def test_08_store_form_deactivate_confirm_and_inventory_button(self):
        """Deactivate requires confirmation and Export Inventory lives on the Inventory page."""
        arch = etree.fromstring(self.env["omni.store"].with_user(self.manager_a).get_view(view_type="form")["arch"])
        deactivate = arch.xpath("//header//button[@name='action_omni_deactivate']")
        self.assertEqual(len(deactivate), 1)
        confirm = (deactivate[0].get("confirm") or "").lower()
        self.assertIn("order import", confirm)
        self.assertIn("inventory export", confirm)
        self.assertFalse(arch.xpath("//header//button[@name='action_omni_export_inventory']"))
        export_btn = arch.xpath("//page[@name='inventory']//button[@name='action_omni_export_inventory']")
        self.assertEqual(len(export_btn), 1)
        self.assertEqual(export_btn[0].get("invisible"), "state != 'active' or not inventory_export_enabled")
        user_arch = etree.fromstring(self.env["omni.store"].with_user(self.user_a).get_view(view_type="form")["arch"])
        self.assertFalse(user_arch.xpath("//button[@name='action_omni_export_inventory']"))

    def test_09_failed_input_records_skips_pending_backlog(self):
        """Counting failed imports queries failed jobs first and ignores pending backlogs."""
        pending = [
            self.store._omni_create_input_record({"id": f"PEND-{i}", "order_sn": f"PEND-{i}", "data": {}})
            for i in range(5)
        ]
        self.env.flush_all()
        before = self.env.cr.sql_log_count
        self.assertFalse(self.store._omni_failed_input_records())
        zero_failed_queries = self.env.cr.sql_log_count - before
        self.assertLessEqual(zero_failed_queries, 2)

        failed_rec = pending[0]
        job = self.env["queue.job"].sudo().search([("uuid", "=", failed_rec.job_uuid)])
        job.write({"state": "failed", "exc_message": "boom"})
        self.env.flush_all()
        self.env.invalidate_all()
        before = self.env.cr.sql_log_count
        self.assertEqual(self.store._omni_failed_input_records(), failed_rec)
        small_queries = self.env.cr.sql_log_count - before

        for i in range(5, 25):
            self.store._omni_create_input_record({"id": f"PEND-{i}", "order_sn": f"PEND-{i}", "data": {}})
        self.env.flush_all()
        self.env.invalidate_all()
        before = self.env.cr.sql_log_count
        found = self.store._omni_failed_input_records()
        large_queries = self.env.cr.sql_log_count - before
        self.assertEqual(found, failed_rec)
        self.assertEqual(small_queries, large_queries)
