# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Store overview counters and sales dashboard reporting."""
from collections import Counter
from datetime import date, datetime, time, timedelta
from statistics import median
from bisect import bisect_right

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
        if any(row[1] and row[1] != currency for row in daily_rows):
            return self._omni_dashboard_metrics_foreign(domain, period_format, start_dt, store_ids)

        summary = self._omni_dashboard_aggregate_daily(daily_rows, period_format, currency)
        query = self.env["sale.order"]._search(domain)
        overall_median, value_distribution = self._omni_dashboard_sql_distribution(query)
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
            "top_products": self._omni_dashboard_top_products(domain, has_foreign=False),
            "store_breakdown": self._omni_dashboard_sql_store_breakdown(query, summary["store_totals"], currency),
            "customer_breakdown": customer_breakdown,
            "top_regions": self._omni_dashboard_top_regions(domain, summary["total_orders"]),
            "top_customers": self._omni_dashboard_sql_top_customers(query, summary["total_revenue"], currency),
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

    def _omni_dashboard_sql_distribution(self, query):
        """Compute overall median and nearest-rank terciles in SQL."""
        self.env.cr.execute(SQL(
            """
            WITH base AS (
                SELECT sale_order.amount_total AS amt
                  FROM %(from_clause)s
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
            from_clause=query.from_clause, where_clause=query.where_clause,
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

    def _omni_dashboard_sql_store_breakdown(self, query, store_totals, currency):
        """Compute per-store medians in SQL and combine with pre-aggregated store totals."""
        self.env.cr.execute(SQL(
            """
            SELECT sale_order.omni_store_id,
                   PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY sale_order.amount_total) AS med
              FROM %(from_clause)s
             WHERE %(where_clause)s
             GROUP BY sale_order.omni_store_id
            """,
            from_clause=query.from_clause, where_clause=query.where_clause,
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
            ),
            prior_customers AS (
                SELECT DISTINCT sale_order.partner_id
                  FROM %(prior_from)s
                 WHERE %(prior_where)s
            )
            SELECT COUNT(*) AS total_cust,
                   COUNT(*) FILTER (WHERE pc.cnt >= 2) AS repeat_cust,
                   COUNT(*) FILTER (WHERE pc.partner_id IS NOT NULL) AS non_null_cust,
                   COUNT(*) FILTER (WHERE pr.partner_id IS NOT NULL) AS returning_cust
              FROM period_customers pc
              LEFT JOIN prior_customers pr ON pr.partner_id = pc.partner_id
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

    def _omni_dashboard_sql_top_customers(self, query, total_revenue, currency):
        """Return up to 10 customers ranked by revenue in SQL."""
        self.env.cr.execute(SQL(
            """
            SELECT sale_order.partner_id,
                   COALESCE(rp.name, '') AS partner_name,
                   COUNT(*) AS order_count,
                   SUM(sale_order.amount_total) AS revenue
              FROM %(from_clause)s
              LEFT JOIN res_partner rp ON rp.id = sale_order.partner_id
             WHERE %(where_clause)s
             GROUP BY sale_order.partner_id, rp.name
             ORDER BY revenue DESC, order_count DESC, partner_name ASC, sale_order.partner_id ASC
             LIMIT 10
            """,
            from_clause=query.from_clause, where_clause=query.where_clause,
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

    def _omni_dashboard_metrics_foreign(self, domain, period_format, start_dt, store_ids):
        """Fallback path when foreign-currency orders require per-order-date currency conversion."""
        orders = self.env["sale.order"].search_fetch(
            domain, ["amount_total", "currency_id", "date_order", "partner_id", "partner_shipping_id", "omni_store_id"],
            order="id",
        )
        currency = self.env.company.currency_id
        amounts = []
        by_customer = {}
        periods = Counter()
        by_store = {}
        for order in orders:
            amt = order.amount_total
            if order.currency_id != currency:
                amt = order.currency_id._convert(amt, currency, self.env.company, order.date_order.date())
            amounts.append(amt)
            by_customer.setdefault(order.partner_id.id, {
                "partner_id": order.partner_id.id, "name": order.partner_id.name or "",
                "order_count": 0, "revenue": 0.0,
            })
            by_customer[order.partner_id.id]["order_count"] += 1
            by_customer[order.partner_id.id]["revenue"] += amt
            periods[fields.Datetime.context_timestamp(self, order.date_order).strftime(period_format)] += amt
            by_store.setdefault(order.omni_store_id, []).append(amt)
        amounts.sort()
        return {
            "kpis": self._omni_dashboard_kpis(amounts, by_customer, currency),
            "sales_over_time": [{"label": key, "amount": currency.round(periods[key])} for key in sorted(periods)],
            "value_distribution": self._omni_dashboard_distribution(amounts),
            "top_products": self._omni_dashboard_top_products(domain, has_foreign=True),
            "store_breakdown": self._omni_dashboard_store_breakdown(by_store, currency),
            "customer_breakdown": self._omni_dashboard_customer_breakdown(by_customer.keys(), start_dt, store_ids),
            "top_regions": self._omni_dashboard_top_regions(domain, len(orders)),
            "top_customers": self._omni_dashboard_top_customers(by_customer, currency.round(sum(amounts)), currency),
        }

    def _omni_dashboard_kpis(self, amounts, by_customer, currency):
        """Compute headline KPIs from sorted company-currency order values and per-customer totals."""
        total = currency.round(sum(amounts))
        return {
            "total_revenue": total, "order_count": len(amounts),
            "avg_order_value": total / len(amounts) if amounts else 0.0,
            "median_order_value": median(amounts) if amounts else 0.0,
            "repeat_purchase_rate": round(
                100 * sum(row["order_count"] >= 2 for row in by_customer.values()) / len(by_customer), 1,
            ) if by_customer else 0.0,
        }

    def _omni_dashboard_top_customers(self, by_customer, total_revenue, currency):
        """Return up to 10 customers ranked by company-currency revenue on confirmed orders."""
        if not by_customer:
            return []
        ranked = sorted(
            by_customer.items(),
            key=lambda item: (-item[1]["revenue"], -item[1]["order_count"], item[1]["name"], item[0]),
        )[:10]
        return [
            {
                "partner_id": pid, "name": entry["name"], "order_count": entry["order_count"],
                "revenue": currency.round(entry["revenue"]),
                "avg_order_value": currency.round(entry["revenue"] / entry["order_count"]),
                "share_pct": round(entry["revenue"] / total_revenue * 100, 2) if total_revenue else 0.0,
            }
            for pid, entry in ranked
        ]

    def _omni_dashboard_top_products(self, domain, has_foreign=False):
        """Return up to 10 products ranked by company-currency revenue on confirmed orders."""
        currency = self.env.company.currency_id
        line_domain = [
            ("order_id", "any", domain), ("display_type", "=", False),
            ("product_id", "!=", False), ("is_delivery", "=", False),
        ]
        by_product = {}
        if has_foreign:
            for product, order, qty, price in self.env["sale.order.line"]._read_group(
                line_domain, ["product_id", "order_id"], ["product_uom_qty:sum", "price_total:sum"],
            ):
                rev = (
                    order.currency_id._convert(price, currency, self.env.company, order.date_order.date())
                    if order.currency_id != currency else price
                )
                entry = by_product.setdefault(
                    product.id,
                    {"name": product.name, "reference": product.default_code or "", "units": 0.0, "revenue": 0.0},
                )
                entry["units"] += qty
                entry["revenue"] += rev
        else:
            for product, qty, price in self.env["sale.order.line"]._read_group(
                line_domain, ["product_id"], ["product_uom_qty:sum", "price_total:sum"],
            ):
                by_product[product.id] = {
                    "name": product.name, "reference": product.default_code or "",
                    "units": qty, "revenue": price,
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

    def _omni_dashboard_store_breakdown(self, by_store, currency):
        """Summarize confirmed revenue, order count, average, and median per store."""
        rows = []
        for store, store_amounts in by_store.items():
            ordered = sorted(store_amounts)
            count = len(ordered)
            rev = currency.round(sum(ordered))
            rows.append({
                "store_id": store.id, "store_name": store.name, "orders": count,
                "revenue": rev, "avg_order_value": rev / count, "median_order_value": median(ordered),
            })
        return sorted(rows, key=lambda row: (-row["revenue"], -row["orders"], row["store_name"], row["store_id"]))

    def _omni_dashboard_customer_breakdown(self, partner_ids, start_dt, store_ids):
        """Split period customers into new vs returning based on prior confirmed orders."""
        ids = [pid for pid in partner_ids if pid]
        if not ids:
            return {"new_count": 0, "returning_count": 0, "new_pct": 0.0, "returning_pct": 0.0}
        prior_rows = self.env["sale.order"]._read_group(
            [
                ("company_id", "=", self.env.company.id), ("state", "in", ("sale", "done")),
                ("omni_store_id", "in", store_ids), ("partner_id", "in", ids), ("date_order", "<", start_dt),
            ],
            ["partner_id"], ["__count"],
        )
        returning_count = len({partner.id for partner, _ in prior_rows if partner})
        total = len(ids)
        new_count = total - returning_count
        return {
            "new_count": new_count, "returning_count": returning_count,
            "new_pct": round(100 * new_count / total, 1),
            "returning_pct": round(100 * returning_count / total, 1),
        }

    def _omni_dashboard_top_regions(self, domain, total):
        """Return up to 10 shipping states/regions ranked by order count."""
        if not total:
            return []
        rows = self.env["sale.order"]._read_group(
            domain, ["partner_shipping_id", "partner_id"], ["__count"],
        )
        counts = Counter()
        for shipping, partner, count in rows:
            shipping = shipping or partner
            region = (
                shipping.state_id.name or partner.state_id.name
                or shipping.country_id.name or partner.country_id.name or ""
            )
            counts[region] += count
        ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0] or "\uffff"))[:10]
        return [
            {"name": region or False, "order_count": count, "share_pct": round(100 * count / total, 1)}
            for region, count in ranked
        ]

    def _omni_dashboard_distribution(self, amounts):
        """Split sorted order values at the nearest-rank terciles, keeping tied values together."""
        if not amounts:
            return []
        count = len(amounts)
        low = bisect_right(amounts, amounts[(count - 1) // 3])
        medium = bisect_right(amounts, amounts[(2 * count - 1) // 3])
        return [
            {"label": self.env._("Low"), "count": low},
            {"label": self.env._("Medium"), "count": medium - low},
            {"label": self.env._("High"), "count": count - medium},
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
