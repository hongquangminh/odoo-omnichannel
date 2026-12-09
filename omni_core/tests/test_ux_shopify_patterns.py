# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Tests for UX patterns ported from the Shopify reference inspection."""
from lxml import etree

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
