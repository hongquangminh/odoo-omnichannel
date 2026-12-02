# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Helpers for the Overview kanban: per-store counters and the action that opens the matching records."""
from odoo import api, models


class OmniStore(models.Model):
    """Display helpers only: no state, no business rule."""

    _inherit = "omni.store"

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
