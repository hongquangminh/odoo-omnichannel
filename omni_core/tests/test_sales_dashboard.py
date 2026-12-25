# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Sales dashboard totals, calendar periods and caller visibility."""
from datetime import date, timedelta

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Command
from odoo.tests.common import new_test_user, tagged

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

    def test_foreign_currency_rate_uses_user_timezone_date(self):
        """A foreign-currency order near UTC midnight uses the rate of its local date in env.tz."""
        foreign = self.env.ref("base.EUR")
        foreign.active = True
        pricelist = self.env["product.pricelist"].create({
            "name": "Dashboard TZ EUR", "currency_id": foreign.id, "company_id": self.company.id,
        })
        for rate_day, rate in (("2025-03-01", 2), ("2025-03-02", 4)):
            self.env["res.currency.rate"].create({
                "currency_id": foreign.id, "company_id": self.company.id, "name": rate_day, "rate": rate,
            })
        # 2025-03-02 22:00 UTC is 2025-03-03 05:00 in Asia/Ho_Chi_Minh (UTC+7);
        # Odoo applies the 2025-03-02 rate (4) on 2025-03-03, while 2025-03-02 UTC still uses rate 2.
        self._order(48, "2025-03-02 22:00:00", pricelist_id=pricelist.id)
        data = self.dashboard.with_context(tz="Asia/Ho_Chi_Minh").omni_sales_dashboard_data(
            date_from="2025-03-01", date_to="2025-03-31",
        )
        self.assertEqual(data["sales_over_time"], [{"label": "2025-03-03", "amount": 12}])
        self.assertEqual(data["kpis"]["total_revenue"], 12)
        self.assertEqual(data["top_products"][0]["revenue"], 12)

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
        self.assertEqual(data["top_products"], [])
        self.assertEqual(data["store_breakdown"], [])
        self.assertEqual(data["top_regions"], [])
        self.assertEqual(data["top_customers"], [])
        self.assertEqual(
            data["customer_breakdown"],
            {"new_count": 0, "returning_count": 0, "new_pct": 0.0, "returning_pct": 0.0},
        )
        with self.assertRaises(ValidationError):
            self.dashboard.omni_sales_dashboard_data(date_from="2025-02-30")
        with self.assertRaises(ValidationError):
            self.dashboard.omni_sales_dashboard_data(date_from="2025-03-02", date_to="2025-03-01")
        exact = self.dashboard.omni_sales_dashboard_data(date_from="2025-01-01", date_to="2026-01-01")
        self.assertEqual((exact["date_from"], exact["date_to"]), ("2025-01-01", "2026-01-01"))

    def test_dashboard_date_window_clamped_to_366_days(self):
        """A range longer than 366 inclusive days clamps date_from; KPIs use that window."""
        self._order(10, "2024-06-15 12:00:00")
        self._order(40, "2025-06-15 12:00:00")
        data = self.dashboard.omni_sales_dashboard_data(date_from="2024-01-01", date_to="2026-01-01")
        self.assertEqual(data["date_from"], (date(2026, 1, 1) - timedelta(days=365)).isoformat())
        self.assertEqual(data["date_to"], "2026-01-01")
        self.assertEqual(data["kpis"]["total_revenue"], 40)
        self.assertEqual(data["kpis"]["order_count"], 1)
        self.assertEqual(data["top_products"], [{
            "product_id": self.product.id, "name": self.product.name, "reference": "",
            "units_sold": 1.0, "revenue": 40.0, "share_pct": 100.0,
        }])
        self.assertEqual(data["top_regions"], [{"name": False, "order_count": 1, "share_pct": 100.0}])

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

    def test_top_products_excludes_delivery_and_notes_and_converts_currency(self):
        """Top products aggregate line revenue in company currency and skip delivery/note lines."""
        foreign = self.env.ref("base.EUR")
        foreign.active = True
        self.env["res.currency.rate"].create({
            "currency_id": foreign.id, "company_id": self.company.id, "name": "2025-03-01", "rate": 2,
        })
        pricelist = self.env["product.pricelist"].create({
            "name": "Products EUR", "currency_id": foreign.id, "company_id": self.company.id,
        })
        alpha = self.env["product.product"].create({"name": "Alpha Tee", "default_code": "ALP-01", "type": "service"})
        beta = self.env["product.product"].create({"name": "Beta Mug", "default_code": "BET-02", "type": "service"})
        shipping = self.env["product.product"].create({
            "name": "Express Fee", "default_code": "SHIP", "type": "service",
        })
        self.env["sale.order"].with_company(self.company).create({
            "partner_id": self.customer.id, "user_id": self.user_a.id, "state": "sale",
            "omni_store_id": self.store.id, "date_order": "2025-03-05 10:00:00",
            "order_line": [
                Command.create({"product_id": alpha.id, "product_uom_qty": 2, "price_unit": 30,
                                "tax_ids": [Command.clear()]}),
                Command.create({"product_id": shipping.id, "product_uom_qty": 1, "price_unit": 15, "is_delivery": True,
                                "tax_ids": [Command.clear()]}),
                Command.create({"display_type": "line_note", "name": "Gift wrap"}),
            ],
        })
        self.env["sale.order"].with_company(self.company).create({
            "partner_id": self.customer.id, "user_id": self.user_a.id, "state": "sale",
            "omni_store_id": self.store.id, "date_order": "2025-03-06 10:00:00", "pricelist_id": pricelist.id,
            "order_line": [
                Command.create({"product_id": beta.id, "product_uom_qty": 3, "price_unit": 20,
                                "tax_ids": [Command.clear()]}),
                Command.create({"product_id": alpha.id, "product_uom_qty": 1, "price_unit": 20,
                                "tax_ids": [Command.clear()]}),
            ],
        })
        self.assertEqual(self._march()["top_products"], [
            {
                "product_id": alpha.id, "name": "Alpha Tee", "reference": "ALP-01",
                "units_sold": 3.0, "revenue": 70.0, "share_pct": 70.0,
            },
            {
                "product_id": beta.id, "name": "Beta Mug", "reference": "BET-02",
                "units_sold": 3.0, "revenue": 30.0, "share_pct": 30.0,
            },
        ])

    def test_store_breakdown_and_company_isolation(self):
        """Store breakdown ranks company A stores by revenue and respects store/company filters."""
        foreign = create_store_without_default_products(self.store.with_company(self.company_b).env, {
            "name": "Foreign store", "company_id": self.company_b.id, "channel": "none",
        })
        self._order(500, company_id=self.company_b.id, omni_store_id=foreign.id)
        for amt in (10, 30, 50):
            self._order(amt, omni_store_id=self.store.id)
        self._order(120, omni_store_id=self.other_store.id)
        data = self._march()
        self.assertEqual(data["store_breakdown"], [
            {
                "store_id": self.other_store.id, "store_name": self.other_store.name,
                "orders": 1, "revenue": 120.0, "avg_order_value": 120.0, "median_order_value": 120.0,
            },
            {
                "store_id": self.store.id, "store_name": self.store.name,
                "orders": 3, "revenue": 90.0, "avg_order_value": 30.0, "median_order_value": 30.0,
            },
        ])
        filtered = self._march(store_id=self.store.id)
        self.assertEqual([row["store_id"] for row in filtered["store_breakdown"]], [self.store.id])

    def test_customer_breakdown_history_and_store_filter(self):
        """Returning requires a confirmed omnichannel order strictly before date_from."""
        returning_p, new_repeat_p, other_store_p = self.env["res.partner"].create([
            {"name": "Returning Partner"},
            {"name": "New Repeat Partner"},
            {"name": "Prior Other Store Partner"},
        ])
        self._order(25, "2025-02-20 12:00:00", partner_id=returning_p.id, omni_store_id=self.store.id)
        self._order(25, "2025-02-20 12:00:00", partner_id=new_repeat_p.id, state="cancel", omni_store_id=self.store.id)
        self._order(25, "2025-02-21 12:00:00", partner_id=new_repeat_p.id, state="draft", omni_store_id=self.store.id)
        self._order(25, "2025-02-22 12:00:00", partner_id=other_store_p.id, omni_store_id=self.other_store.id)
        self._order(40, "2025-03-02 12:00:00", partner_id=returning_p.id, omni_store_id=self.store.id)
        self._order(15, "2025-03-03 12:00:00", partner_id=new_repeat_p.id, omni_store_id=self.store.id)
        self._order(20, "2025-03-04 12:00:00", partner_id=new_repeat_p.id, omni_store_id=self.store.id)
        self._order(30, "2025-03-05 12:00:00", partner_id=other_store_p.id, omni_store_id=self.store.id)
        self.assertEqual(
            self._march()["customer_breakdown"],
            {"new_count": 1, "returning_count": 2, "new_pct": 33.3, "returning_pct": 66.7},
        )
        self.assertEqual(
            self._march(store_id=self.store.id)["customer_breakdown"],
            {"new_count": 2, "returning_count": 1, "new_pct": 66.7, "returning_pct": 33.3},
        )

    def test_top_customers_ranking_currency_and_store_filter(self):
        """Top 10 customers rank by converted revenue, aggregate orders, and honor store/state filters."""
        foreign = self.env.ref("base.EUR")
        foreign.active = True
        self.env["res.currency.rate"].create({
            "currency_id": foreign.id, "company_id": self.company.id, "name": "2025-03-01", "rate": 2,
        })
        pricelist = self.env["product.pricelist"].create({
            "name": "Customers EUR", "currency_id": foreign.id, "company_id": self.company.id,
        })
        whale, repeat, euro = self.env["res.partner"].create([
            {"name": "Other Whale"}, {"name": "Repeat Buyer"}, {"name": "Euro Buyer"},
        ])
        ranked = self.env["res.partner"].create([{"name": f"Cust {idx:02d}"} for idx in range(8)])
        self._order(200, partner_id=whale.id, omni_store_id=self.other_store.id)
        self._order(70, partner_id=repeat.id)
        self._order(50, partner_id=repeat.id)
        self._order(999, partner_id=repeat.id, state="draft")
        self._order(80, partner_id=euro.id, pricelist_id=pricelist.id)
        for idx, partner in enumerate(ranked):
            self._order(10 * (idx + 1), partner_id=partner.id)
        self._order(999, partner_id=ranked[0].id, state="cancel")
        rows = self._march()["top_customers"]
        self.assertEqual(len(rows), 10)
        self.assertEqual([row["partner_id"] for row in rows], [
            whale.id, repeat.id, ranked[7].id, ranked[6].id, ranked[5].id, ranked[4].id, ranked[3].id,
            euro.id, ranked[2].id, ranked[1].id,
        ])
        self.assertNotIn(ranked[0].id, [row["partner_id"] for row in rows])
        self.assertEqual(rows[1], {
            "partner_id": repeat.id, "name": "Repeat Buyer", "order_count": 2,
            "revenue": 120.0, "avg_order_value": 60.0, "share_pct": 16.67,
        })
        self.assertEqual(rows[7], {
            "partner_id": euro.id, "name": "Euro Buyer", "order_count": 1,
            "revenue": 40.0, "avg_order_value": 40.0, "share_pct": 5.56,
        })
        filtered = self._march(store_id=self.store.id)["top_customers"]
        self.assertEqual([row["partner_id"] for row in filtered], [
            repeat.id, ranked[7].id, ranked[6].id, ranked[5].id, ranked[4].id, ranked[3].id, euro.id,
            ranked[2].id, ranked[1].id, ranked[0].id,
        ])
        self.assertEqual(filtered[0]["share_pct"], 23.08)

    def test_top_regions_shipping_priority_and_fallback(self):
        """Top regions prefer shipping state, then partner state, then country, then False."""
        us = self.env.ref("base.us")
        ca = self.env["res.country.state"].create({"name": "Region Alpha", "code": "RAL", "country_id": us.id})
        vn = self.env.ref("base.vn")
        vn_state = self.env["res.country.state"].create({"name": "Region Zeta", "code": "RZT", "country_id": vn.id})
        jp = self.env.ref("base.jp")
        bill_with_state = self.env["res.partner"].create({
            "name": "Bill State", "state_id": vn_state.id, "country_id": vn.id,
        })
        ship_with_state = self.env["res.partner"].create({"name": "Ship State", "state_id": ca.id, "country_id": us.id})
        ship_country_only = self.env["res.partner"].create({"name": "Ship Country", "country_id": jp.id})
        bare_partner = self.env["res.partner"].create({"name": "No Location", "state_id": False, "country_id": False})
        self._order(10, partner_id=bill_with_state.id, partner_shipping_id=ship_with_state.id)
        self._order(10, partner_id=bill_with_state.id, partner_shipping_id=ship_with_state.id)
        self._order(10, partner_id=bill_with_state.id, partner_shipping_id=ship_country_only.id)
        self._order(10, partner_id=bare_partner.id, partner_shipping_id=ship_country_only.id)
        self._order(10, partner_id=bare_partner.id, partner_shipping_id=bare_partner.id)
        self.assertEqual(self._march()["top_regions"], [
            {"name": ca.name, "order_count": 2, "share_pct": 40.0},
            {"name": jp.name, "order_count": 1, "share_pct": 20.0},
            {"name": vn_state.name, "order_count": 1, "share_pct": 20.0},
            {"name": False, "order_count": 1, "share_pct": 20.0},
        ])

    def test_top_regions_aggregates_many_buyers_in_single_sql_query(self):
        """GitHub #234: top regions groups by region in SQL without loading every buyer partner."""
        vn = self.env.ref("base.vn")
        state = self.env["res.country.state"].create({"name": "Region SQL", "code": "RSQL", "country_id": vn.id})
        order = None
        for idx in range(5):
            buyer = self.env["res.partner"].create({"name": f"Buyer {idx}", "state_id": state.id, "country_id": vn.id})
            order = self._order(10, partner_id=buyer.id, partner_shipping_id=buyer.id)
        domain = [("omni_store_id", "=", order.omni_store_id.id), ("state", "=", "sale")]
        self.env.flush_all()
        self.env.invalidate_all()
        with self.assertQueryCount(1):
            regions = getattr(self.env["omni.store"], "_omni_dashboard_top_regions")(domain, 5)
        self.assertEqual(regions, [{"name": state.name, "order_count": 5, "share_pct": 100.0}])

    def test_top_regions_respects_res_partner_record_rules(self):
        """Partners hidden by res.partner multi-company rules never leak into top regions."""
        us = self.env.ref("base.us")
        vn = self.env.ref("base.vn")
        jp = self.env.ref("base.jp")
        ca = self.env["res.country.state"].create({"name": "Region Alpha", "code": "RAL", "country_id": us.id})
        vn_state = self.env["res.country.state"].create({"name": "Region Zeta", "code": "RZT", "country_id": vn.id})
        hidden_ship = self.env["res.partner"].create({"name": "Hidden Ship", "state_id": ca.id, "country_id": us.id})
        hidden_bill = self.env["res.partner"].create(
            {"name": "Hidden Bill", "state_id": vn_state.id, "country_id": vn.id})
        visible_bill = self.env["res.partner"].create(
            {"name": "Visible Bill", "state_id": vn_state.id, "country_id": vn.id})
        visible_ship = self.env["res.partner"].create({"name": "Visible Ship", "country_id": jp.id})
        visible_jp_bill = self.env["res.partner"].create({"name": "Visible JP Bill", "country_id": jp.id})
        restricted = new_test_user(
            self.env, login="top_regions_restricted",
            groups="base.group_user,sales_team.group_sale_salesman,omni_core.group_omni_user",
            company_id=self.company.id, company_ids=[Command.set([self.company.id])],
        )
        # Shipping hidden, billing readable -> billing state; both hidden -> False; readable pair -> country.
        self._order(10, partner_id=visible_bill.id, partner_shipping_id=hidden_ship.id, user_id=restricted.id)
        self._order(10, partner_id=hidden_bill.id, partner_shipping_id=hidden_ship.id, user_id=restricted.id)
        self._order(10, partner_id=visible_jp_bill.id, partner_shipping_id=visible_ship.id, user_id=restricted.id)
        (hidden_ship | hidden_bill).write({"company_id": self.company_b.id})
        self.assertFalse(
            self.env["res.partner"].with_user(restricted).search([("id", "in", [hidden_ship.id, hidden_bill.id])]))
        domain = [("omni_store_id", "=", self.store.id), ("state", "=", "sale")]
        restricted_regions = getattr(self.env["omni.store"].with_user(restricted), "_omni_dashboard_top_regions")
        self.assertEqual(restricted_regions(domain, 3), [
            {"name": jp.name, "order_count": 1, "share_pct": 33.3},
            {"name": vn_state.name, "order_count": 1, "share_pct": 33.3},
            {"name": False, "order_count": 1, "share_pct": 33.3},
        ])
        authorized_regions = getattr(self.env["omni.store"], "_omni_dashboard_top_regions")
        self.assertEqual(authorized_regions(domain, 3), [
            {"name": ca.name, "order_count": 2, "share_pct": 66.7},
            {"name": jp.name, "order_count": 1, "share_pct": 33.3},
        ])

    def test_foreign_currency_aggregates_in_sql_without_loading_orders(self):
        """Foreign-currency metrics stay constant-query as order count grows."""
        foreign = self.env.ref("base.EUR")
        foreign.active = True
        self.env["res.currency.rate"].create({
            "currency_id": foreign.id, "company_id": self.company.id, "name": "2025-03-01", "rate": 2,
        })
        pricelist = self.env["product.pricelist"].create({
            "name": "Scale EUR", "currency_id": foreign.id, "company_id": self.company.id,
        })
        self._order(20, "2025-03-05 12:00:00", pricelist_id=pricelist.id)
        self._order(40, "2025-03-05 13:00:00", pricelist_id=pricelist.id)
        self._march()
        self.env.flush_all()
        self.env.invalidate_all()
        before = self.env.cr.sql_log_count
        small = self._march()
        small_queries = self.env.cr.sql_log_count - before

        for idx in range(12):
            self._order(20 + idx * 2, "2025-03-05 14:00:00", pricelist_id=pricelist.id)
        self.env.flush_all()
        self.env.invalidate_all()
        before = self.env.cr.sql_log_count
        large = self._march()
        large_queries = self.env.cr.sql_log_count - before

        self.assertEqual(small["kpis"]["order_count"], 2)
        self.assertEqual(small["kpis"]["total_revenue"], 30.0)
        self.assertEqual(large["kpis"]["order_count"], 14)
        self.assertLessEqual(large_queries, small_queries)
