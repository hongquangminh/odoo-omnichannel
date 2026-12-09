# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Helpers for the Overview kanban: per-store counters and the action that opens the matching records."""
from collections import Counter
from datetime import timedelta

from odoo import api, fields, models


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
        """Check the computed import state only for visible records with a candidate job."""
        records = self.env["omni.input.record"]
        if not self.ids:
            return records
        return records.search([
            ("store_id", "in", self.ids), ("order_id", "=", False), ("skipped", "=", False), ("job_uuid", "!=", False),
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
