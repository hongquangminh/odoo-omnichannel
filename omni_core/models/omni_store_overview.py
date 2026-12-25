# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Store overview counters and sales dashboard reporting."""
from collections import Counter
from datetime import date, datetime, time, timedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import SQL
from odoo.tools.date_utils import to_timezone


class OmniStore(models.Model):
    """Display helpers only: no state, no business rule."""

    _inherit = "omni.store"

    omni_order_7d_count = fields.Integer(
        string="Orders (7 days)", compute="_compute_omni_order_7d_count", groups="sales_team.group_sale_salesman",
    )
    omni_failed_input_count = fields.Integer(
        string="Failed Imports", compute="_compute_omni_failed_input_count", groups="omni_core.group_omni_user",
    )

    @api.model
    def omni_systray_status(self):
        """Return the active stores visible to an omnichannel user, ordered by name."""
        if not self.env.user.has_group("omni_core.group_omni_user"):
            return []
        stores = self.search([("state", "=", "active")], order="name")
        return [store._omni_systray_store_status() for store in stores]

    @api.model
    def omni_sales_dashboard_data(self, store_id=False, date_from=False, date_to=False):
        """Summarize confirmed sales visible to the caller in the current company."""
        user = self.env.user
        if not (user.has_group("omni_core.group_omni_user") and user.has_group("sales_team.group_sale_salesman")):
            raise AccessError(self.env._("The sales dashboard requires Omnichannel and Sales access."))
        company = self.env.company
        stores = self.search_fetch([("company_id", "=", company.id)], ["name"], order="name, id")
        start, end = self._omni_dashboard_dates(date_from, date_to)
        to_utc = to_timezone(None)
        start_dt = to_utc(datetime.combine(start, time.min, self.env.tz))
        domain = [
            ("company_id", "=", company.id), ("state", "in", ("sale", "done")), ("omni_store_id", "!=", False),
            ("date_order", ">=", start_dt),
            ("date_order", "<=", to_utc(datetime.combine(end, time(23, 59, 59), self.env.tz))),
        ]
        if store_id is not False:
            if isinstance(store_id, bool) or not isinstance(store_id, int) or store_id not in stores.ids:
                raise AccessError(self.env._("The selected store is unavailable in this company."))
            store_ids = [store_id]
            domain.append(("omni_store_id", "=", store_id))
        else:
            store_ids = stores.ids
            domain.append(("omni_store_id", "in", stores.ids))
        currency = company.currency_id
        period_format = "%Y-%m-%d" if (end - start).days <= 62 else "%Y-%m"
        return {
            "stores": [{"id": store.id, "name": store.name} for store in stores],
            "currency": {"symbol": currency.symbol, "position": currency.position,
                         "decimal_places": currency.decimal_places},
            "date_from": start.isoformat(), "date_to": end.isoformat(),
            **self._omni_dashboard_metrics(domain, period_format, start_dt, store_ids),
        }

    def _omni_dashboard_dates(self, date_from, date_to):
        """Resolve optional ISO calendar dates to an inclusive interval."""
        def parse(value):
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError
            return parsed

        try:
            end = parse(date_to) if date_to else fields.Date.context_today(self)
            start = parse(date_from) if date_from else end - timedelta(days=29)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValidationError(self.env._("Enter dashboard dates in YYYY-MM-DD format.")) from exc
        if start > end:
            raise ValidationError(self.env._("The start date must be on or before the end date."))
        if (end - start).days > 365:
            start = end - timedelta(days=365)
        return start, end

    def _omni_dashboard_metrics(self, domain, period_format, start_dt, store_ids):
        """Aggregate confirmed orders in SQL/_read_group without loading every order into Python."""
        currency = self.env.company.currency_id
        daily_rows = self.env["sale.order"]._read_group(
            domain, ["omni_store_id", "currency_id", "date_order:day"], ["amount_total:sum", "__count"],
        )
        if not daily_rows:
            return self._omni_dashboard_empty_metrics()
        query = self.env["sale.order"]._search(domain)
        foreign_rates = (
            self._omni_dashboard_foreign_rates(query, currency)
            if any(row[1] and row[1] != currency for row in daily_rows)
            else None
        )
        amount_sql = self._omni_dashboard_amount_sql(query, currency, foreign_rates)
        summary = (
            self._omni_dashboard_sql_summary(query, *amount_sql, period_format, currency)
            if foreign_rates
            else self._omni_dashboard_aggregate_daily(daily_rows, period_format, currency)
        )
        overall_median, value_distribution = self._omni_dashboard_sql_distribution(query, *amount_sql)
        repeat_rate, customer_breakdown = self._omni_dashboard_sql_customers(query, start_dt, store_ids)
        return {
            "kpis": {
                "total_revenue": summary["total_revenue"],
                "order_count": summary["total_orders"],
                "avg_order_value": (
                    summary["total_revenue"] / summary["total_orders"] if summary["total_orders"] else 0.0
                ),
                "median_order_value": overall_median,
                "repeat_purchase_rate": repeat_rate,
            },
            "sales_over_time": summary["sales_over_time"],
            "value_distribution": value_distribution,
            "top_products": self._omni_dashboard_top_products(domain, foreign_rates=foreign_rates),
            "store_breakdown": self._omni_dashboard_sql_store_breakdown(
                query, *amount_sql, summary["store_totals"], currency,
            ),
            "customer_breakdown": customer_breakdown,
            "top_regions": self._omni_dashboard_top_regions(domain, summary["total_orders"]),
            "top_customers": self._omni_dashboard_sql_top_customers(
                query, *amount_sql, summary["total_revenue"], currency,
            ),
        }

    def _omni_dashboard_foreign_rates(self, query, currency):
        """Resolve rates once per distinct foreign currency and order date in the user's timezone."""
        self.env.cr.execute(SQL(
            """
            SELECT DISTINCT sale_order.currency_id,
                   (timezone(%(tz_name)s, timezone('UTC', sale_order.date_order)))::date
              FROM %(from_clause)s
             WHERE %(where_clause)s
               AND sale_order.currency_id IS NOT NULL
               AND sale_order.currency_id != %(company_currency_id)s
            """,
            from_clause=query.from_clause, where_clause=query.where_clause, company_currency_id=currency.id,
            tz_name=str(self.env.tz or "UTC"),
        ))
        pairs = self.env.cr.fetchall()
        if not pairs:
            return None
        currencies = {cur.id: cur for cur in self.env["res.currency"].browse({cid for cid, _ in pairs})}
        cids, dates, rates = [], [], []
        for cid, rate_date in pairs:
            cids.append(cid)
            dates.append(rate_date)
            rates.append(self.env["res.currency"]._get_conversion_rate(
                currencies[cid], currency, self.env.company, rate_date,
            ))
        return cids, dates, rates

    def _omni_dashboard_amount_sql(self, query, currency, foreign_rates):
        """Return (from_sql, amt_sql) converting foreign orders into company currency inside SQL."""
        if not foreign_rates:
            return query.from_clause, SQL("sale_order.amount_total")
        cids, dates, rates = foreign_rates
        from_sql = SQL(
            """
            %(from_clause)s
            LEFT JOIN unnest(%(cids)s::int[], %(dates)s::date[], %(rates)s::double precision[])
                   AS rate_map(currency_id, rate_date, conv_rate)
                   ON rate_map.currency_id = sale_order.currency_id
                  AND rate_map.rate_date =
                      (timezone(%(tz_name)s, timezone('UTC', sale_order.date_order)))::date
            """,
            from_clause=query.from_clause, cids=cids, dates=dates, rates=rates,
            tz_name=str(self.env.tz or "UTC"),
        )
        amt_sql = SQL(
            """
            CASE
                WHEN sale_order.currency_id = %(company_currency_id)s THEN sale_order.amount_total
                ELSE ROUND((sale_order.amount_total * COALESCE(rate_map.conv_rate, 1.0))::numeric,
                           %(decimal_places)s)::double precision
            END
            """,
            company_currency_id=currency.id, decimal_places=currency.decimal_places,
        )
        return from_sql, amt_sql

    def _omni_dashboard_sql_summary(self, query, from_sql, amt_sql, period_format, currency):
        """Roll up converted period series, store totals, and headline totals in SQL."""
        self.env.cr.execute(SQL(
            """
            SELECT sale_order.omni_store_id,
                   to_char(timezone(%(tz_name)s, timezone('UTC', sale_order.date_order)), %(pg_format)s) AS period_key,
                   SUM(%(amt_sql)s) AS revenue,
                   COUNT(*) AS order_count
              FROM %(from_sql)s
             WHERE %(where_clause)s
             GROUP BY sale_order.omni_store_id, period_key
            """,
            tz_name=str(self.env.tz or "UTC"),
            pg_format="YYYY-MM-DD" if period_format == "%Y-%m-%d" else "YYYY-MM",
            amt_sql=amt_sql, from_sql=from_sql, where_clause=query.where_clause,
        ))
        rows = self.env.cr.fetchall()
        stores = {store.id: store for store in self.env["omni.store"].browse({row[0] for row in rows if row[0]})}
        periods, store_totals = Counter(), {}
        for store_id, period_key, rev, count in rows:
            periods[period_key] += float(rev or 0.0)
            entry = store_totals.setdefault(stores[store_id], {"orders": 0, "revenue": 0.0})
            entry["orders"] += int(count or 0)
            entry["revenue"] += float(rev or 0.0)
        return {
            "total_orders": sum(entry["orders"] for entry in store_totals.values()),
            "total_revenue": currency.round(sum(entry["revenue"] for entry in store_totals.values())),
            "store_totals": store_totals,
            "sales_over_time": [{"label": key, "amount": currency.round(periods[key])} for key in sorted(periods)],
        }

    @staticmethod
    def _omni_dashboard_aggregate_daily(daily_rows, period_format, currency):
        """Roll up daily _read_group tuples into period series, store totals, and headline totals."""
        periods, store_totals, total_orders, total_rev = Counter(), {}, 0, 0.0
        for store, _order_currency, day_dt, amount_sum, count in daily_rows:
            amt = amount_sum or 0.0
            total_orders += count
            total_rev += amt
            periods[day_dt.strftime(period_format)] += amt
            entry = store_totals.setdefault(store, {"orders": 0, "revenue": 0.0})
            entry["orders"] += count
            entry["revenue"] += amt
        return {
            "total_orders": total_orders,
            "total_revenue": currency.round(total_rev),
            "store_totals": store_totals,
            "sales_over_time": [{"label": key, "amount": currency.round(periods[key])} for key in sorted(periods)],
        }

    @staticmethod
    def _omni_dashboard_empty_metrics():
        return {
            "kpis": {
                "total_revenue": 0.0, "order_count": 0, "avg_order_value": 0.0,
                "median_order_value": 0.0, "repeat_purchase_rate": 0.0,
            },
            "sales_over_time": [],
            "value_distribution": [],
            "top_products": [],
            "store_breakdown": [],
            "customer_breakdown": {"new_count": 0, "returning_count": 0, "new_pct": 0.0, "returning_pct": 0.0},
            "top_regions": [],
            "top_customers": [],
        }

    def _omni_dashboard_sql_distribution(self, query, from_sql, amt_sql):
        """Compute overall median and nearest-rank terciles in SQL."""
        self.env.cr.execute(SQL(
            """
            WITH base AS (
                SELECT %(amt_sql)s AS amt
                  FROM %(from_sql)s
                 WHERE %(where_clause)s
            ),
            stats AS (
                SELECT COUNT(*) AS cnt,
                       PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amt) AS med
                  FROM base
            ),
            ranked AS (
                SELECT amt, ROW_NUMBER() OVER (ORDER BY amt) AS rn
                  FROM base
            ),
            cutoffs AS (
                SELECT (SELECT amt FROM ranked WHERE rn = ((SELECT cnt FROM stats) - 1) / 3 + 1) AS low_cut,
                       (SELECT amt FROM ranked WHERE rn = (2 * (SELECT cnt FROM stats) - 1) / 3 + 1) AS med_cut
            )
            SELECT s.cnt, s.med,
                   COUNT(*) FILTER (WHERE b.amt <= c.low_cut) AS low_cnt,
                   COUNT(*) FILTER (WHERE b.amt <= c.med_cut) AS med_cnt
              FROM base b
              CROSS JOIN stats s
              CROSS JOIN cutoffs c
             GROUP BY s.cnt, s.med
            """,
            amt_sql=amt_sql, from_sql=from_sql, where_clause=query.where_clause,
        ))
        dist_row = self.env.cr.fetchone()
        if not dist_row or not dist_row[0]:
            return 0.0, []
        low_cnt, med_cnt = int(dist_row[2]), int(dist_row[3])
        return float(dist_row[1] or 0.0), [
            {"label": self.env._("Low"), "count": low_cnt},
            {"label": self.env._("Medium"), "count": med_cnt - low_cnt},
            {"label": self.env._("High"), "count": int(dist_row[0]) - med_cnt},
        ]

    def _omni_dashboard_sql_store_breakdown(self, query, from_sql, amt_sql, store_totals, currency):
        """Compute per-store medians in SQL and combine with pre-aggregated store totals."""
        self.env.cr.execute(SQL(
            """
            SELECT sale_order.omni_store_id,
                   PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY %(amt_sql)s) AS med
              FROM %(from_sql)s
             WHERE %(where_clause)s
             GROUP BY sale_order.omni_store_id
            """,
            amt_sql=amt_sql, from_sql=from_sql, where_clause=query.where_clause,
        ))
        store_medians = {row[0]: float(row[1] or 0.0) for row in self.env.cr.fetchall()}
        return sorted(
            [
                {
                    "store_id": store.id,
                    "store_name": store.name,
                    "orders": entry["orders"],
                    "revenue": currency.round(entry["revenue"]),
                    "avg_order_value": currency.round(entry["revenue"]) / entry["orders"],
                    "median_order_value": store_medians.get(store.id, 0.0),
                }
                for store, entry in store_totals.items()
            ],
            key=lambda row: (-row["revenue"], -row["orders"], row["store_name"], row["store_id"]),
        )

    def _omni_dashboard_sql_customers(self, query, start_dt, store_ids):
        """Compute repeat purchase rate and new vs returning customer counts in SQL."""
        prior_query = self.env["sale.order"]._search([
            ("company_id", "=", self.env.company.id), ("state", "in", ("sale", "done")),
            ("omni_store_id", "in", store_ids), ("date_order", "<", start_dt),
        ])
        self.env.cr.execute(SQL(
            """
            WITH period_customers AS (
                SELECT sale_order.partner_id, COUNT(*) AS cnt
                  FROM %(from_clause)s
                 WHERE %(where_clause)s
                 GROUP BY sale_order.partner_id
            )
            SELECT COUNT(*) AS total_cust,
                   COUNT(*) FILTER (WHERE pc.cnt >= 2) AS repeat_cust,
                   COUNT(*) FILTER (WHERE pc.partner_id IS NOT NULL) AS non_null_cust,
                   COUNT(*) FILTER (
                       WHERE pc.partner_id IS NOT NULL AND EXISTS (
                           SELECT 1
                             FROM %(prior_from)s
                            WHERE %(prior_where)s AND sale_order.partner_id = pc.partner_id
                       )
                   ) AS returning_cust
              FROM period_customers pc
            """,
            from_clause=query.from_clause, where_clause=query.where_clause,
            prior_from=prior_query.from_clause, prior_where=prior_query.where_clause,
        ))
        total_cust, repeat_cust, non_null_cust, returning_cust = (
            int(v or 0) for v in (self.env.cr.fetchone() or (0, 0, 0, 0))
        )
        repeat_rate = round(100 * repeat_cust / total_cust, 1) if total_cust else 0.0
        if not non_null_cust:
            return repeat_rate, {"new_count": 0, "returning_count": 0, "new_pct": 0.0, "returning_pct": 0.0}
        new_cust = non_null_cust - returning_cust
        return repeat_rate, {
            "new_count": new_cust,
            "returning_count": returning_cust,
            "new_pct": round(100 * new_cust / non_null_cust, 1),
            "returning_pct": round(100 * returning_cust / non_null_cust, 1),
        }

    def _omni_dashboard_sql_top_customers(self, query, from_sql, amt_sql, total_revenue, currency):
        """Return up to 10 customers ranked by revenue in SQL."""
        self.env.cr.execute(SQL(
            """
            SELECT sale_order.partner_id,
                   COALESCE(rp.name, '') AS partner_name,
                   COUNT(*) AS order_count,
                   SUM(%(amt_sql)s) AS revenue
              FROM %(from_sql)s
              LEFT JOIN res_partner rp ON rp.id = sale_order.partner_id
             WHERE %(where_clause)s
             GROUP BY sale_order.partner_id, rp.name
             ORDER BY revenue DESC, order_count DESC, partner_name ASC, sale_order.partner_id ASC
             LIMIT 10
            """,
            amt_sql=amt_sql, from_sql=from_sql, where_clause=query.where_clause,
        ))
        return [
            {
                "partner_id": pid,
                "name": name,
                "order_count": int(cnt),
                "revenue": currency.round(float(rev)),
                "avg_order_value": currency.round(float(rev) / int(cnt)),
                "share_pct": round(float(rev) / total_revenue * 100, 2) if total_revenue else 0.0,
            }
            for pid, name, cnt, rev in self.env.cr.fetchall()
        ]

    def _omni_dashboard_top_products_foreign(self, line_domain, currency, foreign_rates):
        """Aggregate product units and company-currency revenue in SQL when foreign currencies exist."""
        self.env["sale.order.line"].flush_model()
        cids, dates, rates = foreign_rates
        line_query = self.env["sale.order.line"]._search(line_domain)
        self.env.cr.execute(SQL(
            """
            SELECT sale_order_line.product_id,
                   SUM(sale_order_line.product_uom_qty) AS units,
                   SUM(
                       CASE
                           WHEN rate_so.currency_id = %(company_currency_id)s THEN sale_order_line.price_total
                           ELSE ROUND((sale_order_line.price_total * COALESCE(rate_map.conv_rate, 1.0))::numeric,
                                      %(decimal_places)s)::double precision
                       END
                   ) AS revenue
              FROM %(from_clause)s
              JOIN sale_order rate_so ON rate_so.id = sale_order_line.order_id
              LEFT JOIN unnest(%(cids)s::int[], %(dates)s::date[], %(rates)s::double precision[])
                     AS rate_map(currency_id, rate_date, conv_rate)
                     ON rate_map.currency_id = rate_so.currency_id
                    AND rate_map.rate_date =
                        (timezone(%(tz_name)s, timezone('UTC', rate_so.date_order)))::date
             WHERE %(where_clause)s
             GROUP BY sale_order_line.product_id
            """,
            company_currency_id=currency.id, decimal_places=currency.decimal_places,
            from_clause=line_query.from_clause, where_clause=line_query.where_clause,
            cids=cids, dates=dates, rates=rates, tz_name=str(self.env.tz or "UTC"),
        ))
        rows = self.env.cr.fetchall()
        products = {prod.id: prod for prod in self.env["product.product"].browse([row[0] for row in rows])}
        return {
            pid: {
                "name": products[pid].name, "reference": products[pid].default_code or "",
                "units": float(qty or 0.0), "revenue": float(rev or 0.0),
            }
            for pid, qty, rev in rows
        }

    def _omni_dashboard_top_products(self, domain, foreign_rates=None):
        """Return up to 10 products ranked by company-currency revenue on confirmed orders."""
        currency = self.env.company.currency_id
        line_domain = [
            ("order_id", "any", domain), ("display_type", "=", False),
            ("product_id", "!=", False), ("is_delivery", "=", False),
        ]
        if foreign_rates:
            by_product = self._omni_dashboard_top_products_foreign(line_domain, currency, foreign_rates)
        else:
            by_product = {
                product.id: {
                    "name": product.name, "reference": product.default_code or "",
                    "units": qty, "revenue": price,
                }
                for product, qty, price in self.env["sale.order.line"]._read_group(
                    line_domain, ["product_id"], ["product_uom_qty:sum", "price_total:sum"],
                )
            }
        if not by_product:
            return []
        product_total = sum(entry["revenue"] for entry in by_product.values())
        ranked = sorted(
            by_product.items(),
            key=lambda item: (-item[1]["revenue"], -item[1]["units"], item[1]["name"], item[0]),
        )[:10]
        return [
            {
                "product_id": pid, "name": entry["name"], "reference": entry["reference"],
                "units_sold": round(entry["units"], 2), "revenue": currency.round(entry["revenue"]),
                "share_pct": round(100 * entry["revenue"] / product_total, 2) if product_total > 0 else 0.0,
            }
            for pid, entry in ranked
        ]

    def _omni_dashboard_top_regions(self, domain, total):
        """Return up to 10 shipping states/regions ranked by order count using a single SQL join (#234)."""
        if not total:
            return []
        self.env["sale.order"].flush_model()
        self.env["res.partner"].flush_model()
        self.env["res.country.state"].flush_model()
        self.env["res.country"].flush_model()
        query = self.env["sale.order"]._search(domain)
        partners = self.env["res.partner"].with_context(active_test=False)
        partners.check_access("read")
        partner_query = partners._search([])
        lang = self.env.lang or "en_US"
        self.env.cr.execute(SQL(
            """
            WITH allowed_partners AS (
                SELECT allowed.id FROM (%(partner_subquery)s) AS allowed
            )
            SELECT region_name, COUNT(*) AS order_count
              FROM (
                SELECT COALESCE(
                    NULLIF(ship_state.name, ''),
                    NULLIF(bill_state.name, ''),
                    NULLIF(COALESCE(ship_country.name->>%(lang)s, ship_country.name->>'en_US'), ''),
                    NULLIF(COALESCE(bill_country.name->>%(lang)s, bill_country.name->>'en_US'), ''),
                    ''
                ) AS region_name
                  FROM %(from_clause)s
                  LEFT JOIN res_partner ship_partner
                         ON ship_partner.id = COALESCE(sale_order.partner_shipping_id, sale_order.partner_id)
                        AND ship_partner.id IN (SELECT id FROM allowed_partners)
                  LEFT JOIN res_partner bill_partner
                         ON bill_partner.id = sale_order.partner_id
                        AND bill_partner.id IN (SELECT id FROM allowed_partners)
                  LEFT JOIN res_country_state ship_state ON ship_state.id = ship_partner.state_id
                  LEFT JOIN res_country_state bill_state ON bill_state.id = bill_partner.state_id
                  LEFT JOIN res_country ship_country ON ship_country.id = ship_partner.country_id
                  LEFT JOIN res_country bill_country ON bill_country.id = bill_partner.country_id
                 WHERE %(where_clause)s
              ) AS region_rows
             GROUP BY region_name
             ORDER BY order_count DESC, (region_name = '') ASC, region_name ASC
             LIMIT 10
            """,
            lang=lang, from_clause=query.from_clause, where_clause=query.where_clause,
            partner_subquery=partner_query.select("res_partner.id"),
        ))
        return [
            {"name": region or False, "order_count": int(count), "share_pct": round(100 * int(count) / total, 1)}
            for region, count in self.env.cr.fetchall()
        ]

    def _omni_systray_store_status(self):
        """Build a display-only status that channel addons can refine."""
        # pylint: disable=no-member
        self.ensure_one()
        if self.omni_failed_input_count:
            level = "danger"
            message = self.env._("%(count)s failed import(s)", count=self.omni_failed_input_count)
        else:
            level = "ok"
            message = self.env._("Healthy")
        last_sync = self.last_order_sync_datetime
        return {
            "id": self.id,
            "name": self.name,
            "channel": self.channel,
            "last_order_sync_datetime": fields.Datetime.to_string(last_sync) if last_sync else False,
            "level": level,
            "message": message,
        }

    @api.model
    def _omni_count_by_store(self, model_name, domain, store_field="store_id"):
        """Return ``{store_id: count}`` for ``domain`` on ``model_name`` with the caller's own access rights."""
        counts = dict.fromkeys(self.ids, 0)
        if not self.ids:
            return counts
        rows = self.env[model_name]._read_group(
            [(store_field, "in", self.ids)] + list(domain), [store_field], ["__count"]
        )
        for store, count in rows:
            counts[store.id] = count
        return counts

    def _omni_open_counter(self, action_xmlid, domain, store_field="store_id"):
        """Open ``action_xmlid`` limited to this store and ``domain`` (the same records the counter counted)."""
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id(action_xmlid)
        action["domain"] = [(store_field, "=", self.id)] + list(domain)
        action["context"] = {}
        return action

    @api.model
    def _omni_recent_orders_domain(self):
        """Select non-cancelled orders placed in the last seven days."""
        return [("date_order", ">=", fields.Datetime.now() - timedelta(days=7)), ("state", "!=", "cancel")]

    @api.depends_context("uid", "company")
    def _compute_omni_order_7d_count(self):
        """Count recent orders visible to the caller for each store."""
        counts = self._omni_count_by_store("sale.order", self._omni_recent_orders_domain(), store_field="omni_store_id")
        for store in self:
            store.omni_order_7d_count = counts.get(store.id, 0)

    def action_omni_open_recent_orders(self):
        """Open the orders included in this store's seven-day count."""
        return self._omni_open_counter(
            "sale.action_orders", self._omni_recent_orders_domain(), store_field="omni_store_id",
        )

    def _omni_failed_input_records(self):
        """Narrow to failed import jobs first so pending backlogs are never loaded."""
        records = self.env["omni.input.record"]
        if not self.ids:
            return records
        # sudo: queue.job is admin-only; narrow failed import candidates by job UUID before reading input records.
        failed_jobs = self.env["queue.job"].sudo().search_read([
            ("state", "=", "failed"),
            ("model_name", "=", "omni.store"),
            ("method_name", "=", "_omni_create_order_from_input"),
            ("company_id", "in", self.mapped("company_id").ids),
        ], ["uuid"])
        uuids = [row["uuid"] for row in failed_jobs if row["uuid"]]
        if not uuids:
            return records
        return records.search([
            ("store_id", "in", self.ids), ("order_id", "=", False), ("skipped", "=", False), ("job_uuid", "in", uuids),
        ]).filtered(lambda rec: rec.state == "failed")

    @api.depends_context("uid", "company")
    def _compute_omni_failed_input_count(self):
        """Count visible failed inputs per store in one pass."""
        counts = Counter(rec.store_id.id for rec in self._omni_failed_input_records())
        for store in self:
            store.omni_failed_input_count = counts.get(store.id, 0)

    def action_omni_open_failed_inputs(self):
        """Open the inputs included in this store's failed import count."""
        self.ensure_one()
        failed = self._omni_failed_input_records()
        return self._omni_open_counter("omni_core.action_omni_input_record", [("id", "in", failed.ids)])
