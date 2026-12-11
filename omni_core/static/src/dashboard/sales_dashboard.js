import { Component, onWillStart, onWillUnmount, proxy, signal, useEffect, useProps } from "@odoo/owl";
import { loadJS } from "@web/core/assets";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { formatFloat } from "@web/core/utils/numbers";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";

export class SalesDashboard extends Component {
    static template = "omni_core.SalesDashboard";
    props = useProps(standardActionServiceProps);

    setup() {
        this.orm = useService("orm");
        this.state = proxy({ store: "", date_from: "", date_to: "", report: null, loading: false, error: false });
        this.salesCanvas = signal.ref();
        this.distributionCanvas = signal.ref();
        this.customersCanvas = signal.ref();
        this.topCustomersCanvas = signal.ref();
        this.charts = [];
        onWillStart(() => Promise.all([loadJS("/web/static/lib/Chart/Chart.js"), this.refresh()]));
        onWillUnmount(() => this.destroyCharts());
        useEffect(() => {
            const salesCanvas = this.salesCanvas();
            const distributionCanvas = this.distributionCanvas();
            const customersCanvas = this.customersCanvas();
            const topCustomersCanvas = this.topCustomersCanvas();
            const report = this.state.report;
            if (!report || this.state.loading || this.state.error) {
                return;
            }
            if (salesCanvas && report.kpis.order_count) {
                this.charts.push(this.drawChart(salesCanvas, "line", report.sales_over_time, "amount", _t("Sales Revenue")));
            }
            if (distributionCanvas && report.kpis.order_count) {
                this.charts.push(this.drawChart(
                    distributionCanvas, "pie", report.value_distribution, "count", _t("Number of Orders")
                ));
            }
            const cb = report.customer_breakdown;
            if (customersCanvas && cb && cb.new_count + cb.returning_count > 0) {
                this.charts.push(this.drawCustomersChart(customersCanvas, cb));
            }
            if (topCustomersCanvas && report.top_customers?.length) {
                this.charts.push(this.drawTopCustomersChart(topCustomersCanvas, report.top_customers));
            }
            return () => this.destroyCharts();
        });
    }

    async refresh() {
        const state = this.state;
        if (state.loading) {
            return;
        }
        state.loading = true;
        state.error = false;
        try {
            const report = await this.orm.call("omni.store", "omni_sales_dashboard_data", [], {
                store_id: Number(state.store) || false,
                date_from: state.date_from || false,
                date_to: state.date_to || false,
            });
            state.date_from = report.date_from;
            state.date_to = report.date_to;
            state.report = report;
        } catch {
            state.error = true;
        } finally {
            state.loading = false;
        }
    }

    money(value) {
        const currency = this.state.report.currency;
        const amount = formatFloat(value, { digits: [0, currency.decimal_places] });
        return currency.position === "before" ? `${currency.symbol}\u00a0${amount}` : `${amount}\u00a0${currency.symbol}`;
    }

    qty(value) {
        return Number.isInteger(value) ? String(value) : formatFloat(value, { digits: [0, 2] });
    }

    drawCustomersChart(canvas, cb) {
        return new Chart(canvas, {
            type: "bar",
            data: {
                labels: [_t("New Customers"), _t("Returning Customers")],
                datasets: [{
                    label: _t("Customers"),
                    data: [cb.new_pct, cb.returning_pct],
                    backgroundColor: ["#7cc4b5", "#55769a"],
                }],
            },
            options: {
                indexAxis: "y",
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        callbacks: {
                            label: (ctx) => `${ctx.parsed.x}% (${ctx.dataIndex === 0 ? cb.new_count : cb.returning_count})`,
                        },
                    },
                },
                scales: {
                    x: { beginAtZero: true, max: 100, ticks: { callback: (value) => `${value}%` } },
                },
            },
        });
    }

    drawTopCustomersChart(canvas, rows) {
        return new Chart(canvas, {
            type: "bar",
            data: {
                labels: rows.map((row) => row.name),
                datasets: [{
                    label: _t("Revenue"),
                    data: rows.map((row) => row.revenue),
                    backgroundColor: "#38887f",
                    borderRadius: 4,
                    maxBarThickness: 28,
                }],
            },
            options: {
                indexAxis: "y",
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        callbacks: {
                            label: (ctx) => {
                                const row = rows[ctx.dataIndex];
                                return _t(
                                    "%(revenue)s (%(orders)s orders, %(share)s%%)",
                                    {
                                        revenue: this.money(row.revenue),
                                        orders: row.order_count,
                                        share: row.share_pct,
                                    },
                                );
                            },
                        },
                    },
                },
                scales: {
                    x: { beginAtZero: true, ticks: { callback: (value) => this.money(value) } },
                    y: { grid: { display: false } },
                },
            },
        });
    }

    drawChart(canvas, type, rows, key, label) {
        const isPie = type === "pie";
        return new Chart(canvas, {
            type,
            data: {
                labels: rows.map((row) => row.label),
                datasets: [{
                    label,
                    data: rows.map((row) => row[key]),
                    borderColor: "#28766f",
                    backgroundColor: isPie ? ["#55769a", "#cc9541", "#38887f"] : "#38887f",
                }],
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: { legend: { display: isPie, position: "bottom" } },
                scales: isPie ? {} : { y: { beginAtZero: true, ticks: { callback: (value) => this.money(value) } } },
            },
        });
    }

    destroyCharts() {
        for (const chart of this.charts) {
            chart.destroy();
        }
        this.charts = [];
    }
}

registry.category("actions").add("omni_core.sales_dashboard", SalesDashboard);
