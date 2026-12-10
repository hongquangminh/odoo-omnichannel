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
        this.charts = [];
        onWillStart(() => Promise.all([loadJS("/web/static/lib/Chart/Chart.js"), this.refresh()]));
        onWillUnmount(() => this.destroyCharts());
        useEffect(() => {
            const salesCanvas = this.salesCanvas();
            const distributionCanvas = this.distributionCanvas();
            const report = this.state.report;
            if (!salesCanvas || !distributionCanvas || !report?.kpis.order_count || this.state.loading || this.state.error) {
                return;
            }
            this.charts.push(this.drawChart(salesCanvas, "line", report.sales_over_time, "amount", _t("Sales Revenue")));
            this.charts.push(this.drawChart(
                distributionCanvas, "pie", report.value_distribution, "count", _t("Number of Orders")
            ));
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
