# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Sales dashboard totals, calendar periods and caller visibility."""
from datetime import timedelta

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Command
from odoo.tests.common import tagged

from .common import OmniCase, create_store_without_default_products


@tagged("post_install", "-at_install")
class TestSalesDashboard(OmniCase):
    """Exercise the public dashboard method with real orders and an own-orders salesperson."""

    company_currency_xmlid = "base.USD"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.sales_group = cls.env.ref("sales_team.group_sale_salesman")
        cls.user_a.write({
            "company_ids": [Command.link(cls.company_b.id)],
            "group_ids": [Command.link(cls.sales_group.id)],
        })
        cls.dashboard = cls.store.with_user(cls.user_a).with_context(
            allowed_company_ids=[cls.company.id, cls.company_b.id], tz="UTC", lang="en_US",
        )
        cls.other_store = create_store_without_default_products(cls.env, {
            "name": "Second dashboard store", "company_id": cls.company.id, "channel": "none",
        })
        cls.product = cls.env["product.product"].create({"name": "Dashboard service", "type": "service"})
        cls.customer = cls.env["res.partner"].create({"name": "Dashboard customer"})

    def _order(self, amount, date_order="2025-03-01 12:00:00", **values):
        """Set a known order date and untaxed line price, independently of confirmation time."""
        company = self.env["res.company"].browse(values.get("company_id", self.company.id))
        return self.env["sale.order"].with_company(company).create({
            "partner_id": self.customer.id,
            "user_id": self.user_a.id,
            "state": "sale",
            "omni_store_id": self.store.id,
            "date_order": date_order,
            "order_line": [Command.create({
                "product_id": self.product.id, "product_uom_qty": 1, "price_unit": amount,
                "tax_ids": [Command.clear()],
            })],
            **values,
        })

    def _march(self, **filters):
        return self.dashboard.omni_sales_dashboard_data(date_from="2025-03-01", date_to="2025-03-31", **filters)

    def test_filtered_totals_and_customers(self):
        """Only confirmed, readable omnichannel orders in the inclusive period contribute."""
        self._order(10, "2025-03-01 00:00:00")
        self._order(30, "2025-03-31 23:59:59", omni_store_id=self.other_store.id)
        self._order(80, partner_id=self.user_a.partner_id.id)
        for state in ("draft", "sent", "cancel"):
            self._order(7, state=state)
        self._order(7, omni_store_id=False)
        self._order(7, user_id=self.manager_a.id)
        self._order(7, "2025-02-28 23:59:59")
        self._order(7, "2025-04-01 00:00:00")
        data = self._march()
        self.assertEqual(data["kpis"], {
            "total_revenue": 120, "order_count": 3, "avg_order_value": 40,
            "median_order_value": 30, "repeat_purchase_rate": 50,
        })
        self.assertEqual(data["sales_over_time"], [
            {"label": "2025-03-01", "amount": 90}, {"label": "2025-03-31", "amount": 30},
        ])
        self.assertEqual(data["value_distribution"], [
            {"label": "Low", "count": 1}, {"label": "Medium", "count": 1}, {"label": "High", "count": 1},
        ])
        self.assertEqual(self._march(store_id=self.store.id)["kpis"], {
            "total_revenue": 90, "order_count": 2, "avg_order_value": 45,
            "median_order_value": 45, "repeat_purchase_rate": 0,
        })

    def test_local_calendar_and_bucket_boundary(self):
        """The 62-day cutoff and month boundaries use the same timezone as the filters."""
        self._order(30, "2025-02-28 18:00:00")
        self._order(10, "2025-01-31 17:00:00")
        self._order(90, "2025-01-31 16:59:59")
        report = self.dashboard.with_context(tz="Asia/Ho_Chi_Minh").omni_sales_dashboard_data
        daily = report(date_from="2025-02-01", date_to="2025-04-04")
        self.assertEqual(daily["sales_over_time"], [
            {"label": "2025-02-01", "amount": 10}, {"label": "2025-03-01", "amount": 30},
        ])
        monthly = report(date_from="2025-02-01", date_to="2025-04-05")
        self.assertEqual(monthly["sales_over_time"], [
            {"label": "2025-02", "amount": 10}, {"label": "2025-03", "amount": 30},
        ])

    def test_company_isolation(self):
        """Enabling both companies still limits the selector and all totals to company A."""
        foreign = create_store_without_default_products(self.store.with_company(self.company_b).env, {
            "name": "Foreign dashboard store", "company_id": self.company_b.id, "channel": "none",
        })
        self._order(40, company_id=self.company_b.id, omni_store_id=foreign.id)
        self._order(10)
        data = self._march()
        self.assertIn({"id": self.store.id, "name": self.store.name}, data["stores"])
        self.assertNotIn(foreign.id, [store["id"] for store in data["stores"]])
        self.assertEqual(data["kpis"]["total_revenue"], 10)
        with self.assertRaises(AccessError):
            self._march(store_id=foreign.id)

    def test_historical_currency_rates(self):
        """Two foreign-currency sales use their respective order-date rates in every metric."""
        foreign = self.env.ref("base.EUR")
        foreign.active = True
        pricelist = self.env["product.pricelist"].create({
            "name": "Dashboard EUR", "currency_id": foreign.id, "company_id": self.company.id,
        })
        for rate_day, order_day, rate in (("2025-03-01", "2025-03-01", 2), ("2025-03-02", "2025-03-03", 4)):
            self.env["res.currency.rate"].create({
                "currency_id": foreign.id, "company_id": self.company.id, "name": rate_day, "rate": rate,
            })
            self._order(48, order_day + " 12:00:00", pricelist_id=pricelist.id)
        data = self._march()
        self.assertEqual(data["currency"], {"symbol": "$", "position": "before", "decimal_places": 2})
        self.assertEqual(data["kpis"], {
            "total_revenue": 36, "order_count": 2, "avg_order_value": 18,
            "median_order_value": 18, "repeat_purchase_rate": 100,
        })
        self.assertEqual(data["sales_over_time"], [
            {"label": "2025-03-01", "amount": 24}, {"label": "2025-03-03", "amount": 12},
        ])

    def test_hidden_store_and_tied_order_values(self):
        """A hidden store contributes to neither the selector nor any aggregate."""
        self._order(90, omni_store_id=self.other_store.id)
        self.env["ir.access"].create({
            "name": "Hide second dashboard store",
            "model_id": self.env.ref("omni_core.model_omni_store").id,
            "operation": "crud",
            "domain": repr([("id", "!=", self.other_store.id)]),
        })
        for partner in (self.customer, self.customer, self.user_a.partner_id, self.manager_a.partner_id):
            self._order(10, partner_id=partner.id)
        data = self._march()
        self.assertNotIn(self.other_store.id, [store["id"] for store in data["stores"]])
        self.assertEqual(data["kpis"]["total_revenue"], 40)
        self.assertEqual(data["kpis"]["repeat_purchase_rate"], 33.3)
        self.assertEqual(data["value_distribution"], [
            {"label": "Low", "count": 4}, {"label": "Medium", "count": 0}, {"label": "High", "count": 0},
        ])
        with self.assertRaises(AccessError):
            self._march(store_id=self.other_store.id)

    def test_empty_defaults_and_invalid_filters(self):
        """An empty report spans 30 calendar dates and invalid filters fail explicitly."""
        data = self.dashboard.omni_sales_dashboard_data()
        today = fields.Date.context_today(self.dashboard)
        self.assertEqual(data["date_from"], (today - timedelta(days=29)).isoformat())
        self.assertEqual(data["date_to"], today.isoformat())
        self.assertEqual(data["kpis"], dict.fromkeys([
            "total_revenue", "order_count", "avg_order_value", "median_order_value", "repeat_purchase_rate",
        ], 0))
        self.assertEqual(data["sales_over_time"], [])
        self.assertEqual(data["value_distribution"], [])
        with self.assertRaises(ValidationError):
            self.dashboard.omni_sales_dashboard_data(date_from="2025-02-30")
        with self.assertRaises(ValidationError):
            self.dashboard.omni_sales_dashboard_data(date_from="2025-03-02", date_to="2025-03-01")

    def test_access_requires_both_groups(self):
        """A salesperson alone and an omnichannel user alone are each denied."""
        self.user_b.group_ids = [Command.set(self.sales_group.ids)]
        for user in (self.user_b, self.manager_a):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.store.with_user(user).omni_sales_dashboard_data()

    def test_analytics_menu(self):
        """The Analytics entry opens the sales client action for the salesperson group."""
        action = self.env.ref("omni_core.action_omni_sales_dashboard")
        menu = self.env.ref("omni_core.menu_omni_analytics")
        self.assertEqual(action.name, "Sales Overview Dashboard")
        self.assertEqual(action.tag, "omni_core.sales_dashboard")
        self.assertEqual(menu.action, action)
        self.assertEqual(menu.name, "Analytics")
        self.assertEqual(menu.parent_id, self.env.ref("omni_core.menu_omni_root"))
        self.assertEqual(menu.sequence, 5)
        self.assertEqual(menu.group_ids, self.sales_group)
