# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Snapshot kit recipe at procurement and count delivered kits from stored units."""

import math

from odoo import fields, models
from odoo.exceptions import AccessError
from odoo.tools import float_round


class SaleOrderLine(models.Model):
    """Store immutable kit component recipes and compute historical delivered kit counts."""

    _inherit = "sale.order.line"

    omni_kit_recipe = fields.Json(
        string="Kit Recipe Snapshot", readonly=True, copy=False,
    )
    omni_kit_recipe_mixed = fields.Boolean(
        string="Mixed Kit Recipe", readonly=True, copy=False,
    )

    def _prepare_create_values(self, vals_list):
        # Checked after ORM defaults (ir.default, context) are resolved, so no default can carry evidence.
        vals_list = super()._prepare_create_values(vals_list)
        self._omni_check_recipe_evidence(*vals_list)
        return vals_list

    def write(self, vals):
        self._omni_check_recipe_evidence(vals)
        return super().write(vals)

    def _omni_check_recipe_evidence(self, *vals_list):
        """Only server-side procurement (sudo) may set the recipe evidence; env.su cannot be faked over RPC."""
        if self.env.su:
            return
        fields_ = ("omni_kit_recipe", "omni_kit_recipe_mixed")
        if any(name in vals for vals in vals_list for name in fields_):
            raise AccessError(self.env._("The kit recipe of a sales order line is set by procurement only."))

    def _action_launch_stock_rule(self, *, previous_product_uom_qty=False):
        batch = {}
        res = super(
            SaleOrderLine,
            self.with_context(omni_kit_procurement_recorder=batch.__setitem__),
        )._action_launch_stock_rule(previous_product_uom_qty=previous_product_uom_qty)
        for line_id, (product_qty, procurement_uom, before) in batch.items():
            self.browse(line_id)._omni_record_kit_recipe_snapshot(
                product_qty, procurement_uom, before,
            )
        return res

    def _create_procurements(self, product_qty, procurement_uom, values):
        recorder = self.env.context.get("omni_kit_procurement_recorder")
        if callable(recorder) and self.product_uom_qty > 0 and product_qty > 0:
            recorder(self.id, (product_qty, procurement_uom, self._omni_kit_demand_snapshot()))
        return super()._create_procurements(product_qty, procurement_uom, values)

    def _omni_kit_demand_snapshot(self):
        """Snapshot customer-bound demand by product, including stocked units after the first recipe."""
        self.ensure_one()
        stored = (self.omni_kit_recipe or {}).get("components", {})
        uom_model = self.env["uom.uom"]
        demand = {}
        # A stocked kit adds the parent product to the delta, which cannot match its component recipe.
        moves = self.move_ids.filtered(
            lambda m: m.state != "cancel"
            and (m.bom_line_id or stored)
            and m.location_dest_id.usage == "customer"
            and not m.origin_returned_move_id
        )
        for move in moves:
            pid = move.product_id.id
            if pid not in demand:
                stored_entry = stored.get(str(pid))
                target_uom = uom_model.browse(stored_entry["uom_id"]) if stored_entry else move.uom_id
                demand[pid] = [target_uom, 0.0]
            target_uom = demand[pid][0]
            demand[pid][1] += move.uom_id._compute_quantity(
                move.product_uom_qty, target_uom, round=False,
            )
        return {pid: (pair[0], pair[1]) for pid, pair in demand.items()}

    def _omni_kit_demand_delta(self, before):
        """Return positive customer-bound demand added since before."""
        delta = {}
        for pid, (uom, after_qty) in self._omni_kit_demand_snapshot().items():
            before_qty = 0.0
            if pid in before:
                before_uom, raw_before = before[pid]
                before_qty = before_uom._compute_quantity(raw_before, uom, round=False)
            diff = after_qty - before_qty
            if uom.compare(diff, 0.0) > 0:
                delta[pid] = (uom, diff)
        return delta

    def _omni_record_kit_recipe_snapshot(self, product_qty, procurement_uom, before):
        """Record first kit recipe or flag omni_kit_recipe_mixed when later demand differs."""
        self.ensure_one()
        delta = self._omni_kit_demand_delta(before)
        if not delta:
            return
        kit_uom = (
            self.env["uom.uom"].browse(self.omni_kit_recipe["kit_uom_id"])
            if self.omni_kit_recipe
            else self.product_uom_id
        )
        kit_qty = procurement_uom._compute_quantity(product_qty, kit_uom, round=False)
        if kit_uom.compare(kit_qty, 0.0) <= 0:
            return
        if not self.omni_kit_recipe:
            # sudo: the guard in write() reserves the recipe evidence for this server-side procurement path.
            self.sudo().omni_kit_recipe = {
                "kit_uom_id": kit_uom.id,
                "kit_qty": kit_qty,
                "components": {
                    str(pid): {"uom_id": uom.id, "qty": qty / kit_qty}
                    for pid, (uom, qty) in delta.items()
                },
            }
            return
        new_recipe = {pid: qty / kit_qty for pid, (_uom, qty) in delta.items()}
        total_kit_qty = self.product_uom_id._compute_quantity(self.product_uom_qty, kit_uom, round=False)
        prev_kit_qty = total_kit_qty - kit_qty if total_kit_qty > kit_qty else 0.0
        if not self._omni_kit_matches_additional_procurement(new_recipe, kit_qty, prev_kit_qty):
            self.sudo().omni_kit_recipe_mixed = True  # sudo: see the guard in write()
        elif not self.omni_kit_recipe_mixed:
            self._omni_record_kit_increase(prev_kit_qty, kit_qty, delta)

    def _omni_record_kit_increase(self, prev_kit_qty, kit_qty, delta):
        """Keep the original recipe for BoM checks and each separately rounded demand for delivery."""
        snapshot = self.omni_kit_recipe
        increases = snapshot.get("increases", [])
        recorded = snapshot.get("kit_qty", 0) + sum(batch["kit_qty"] for batch in increases)
        # Do not invent missing batches for legacy orders or after a quantity reduction.
        if not recorded or not math.isclose(recorded, prev_kit_qty):
            return
        batch = {
            "kit_qty": kit_qty,
            "demand": {str(pid): qty for pid, (_uom, qty) in delta.items()},
        }
        # sudo: only procurement may append to the protected recipe evidence.
        self.sudo().omni_kit_recipe = {**snapshot, "increases": [*increases, batch]}

    def _omni_kit_current_recipe(self, kit_qty=1) -> dict[int, float]:
        """Compute per-kit component quantities the current BoM would procure for kit_qty."""
        self.ensure_one()
        if not kit_qty or kit_qty <= 0:
            return {}
        company = self.company_id or self.order_id.company_id
        bom = self.env["mrp.bom"].with_company(company).with_context(
            company_id=company.id,
        )._bom_find(
            self.product_id, company_id=company.id, bom_type="phantom",
        )[self.product_id]
        if not bom:
            return {}
        kit_uom = (
            self.env["uom.uom"].browse(self.omni_kit_recipe["kit_uom_id"])
            if self.omni_kit_recipe
            else self.product_uom_id
        )
        product_qty, procurement_uom = kit_uom._adjust_uom_quantities(
            kit_qty, self.product_id.uom_id,
        )
        order_qty = procurement_uom._compute_quantity(product_qty, bom.uom_id, round=False)
        _dummy, bom_sub_lines = bom.explode(
            self.product_id,
            order_qty / bom.product_qty,
            never_attribute_values=self.product_no_variant_attribute_value_ids,
        )
        return self._omni_aggregate_bom_sub_lines(bom_sub_lines, kit_qty)

    def _omni_aggregate_bom_sub_lines(self, bom_sub_lines, kit_qty):
        """Aggregate exploded BoM lines into stored component UoMs per 1 kit_uom."""
        stored_components = (self.omni_kit_recipe or {}).get("components", {})
        uom_model = self.env["uom.uom"]
        recipe = {}
        rule = self.env["stock.rule"]
        for bom_line, bom_line_data in bom_sub_lines:
            component_qty, proc_uom = bom_line.uom_id._adjust_uom_quantities(
                bom_line_data["qty"], bom_line.product_id.uom_id,
            )
            # Same eligibility native procurement applies: services and zero quantities create no move.
            if rule._skip_procurement(rule.Procurement(
                bom_line.product_id, component_qty, proc_uom, False, False, False, False, {},
            )):
                continue
            stored = stored_components.get(str(bom_line.product_id.id))
            if stored:
                component_qty = proc_uom._compute_quantity(
                    component_qty, uom_model.browse(stored["uom_id"]), round=False,
                )
            pid = bom_line.product_id.id
            recipe[pid] = recipe.get(pid, 0.0) + (component_qty / kit_qty)
        return recipe

    def _omni_kit_delivered_count(self) -> float:
        """Return floored minimum delivered kit ratio in the stored kit UoM."""
        self.ensure_one()
        if not self.omni_kit_recipe:
            return self.qty_delivered
        components = self.omni_kit_recipe.get("components", {})
        if not components:
            return self.qty_delivered
        done_moves = self.move_ids.filtered(
            lambda m: m.state == "done"
            and m.location_dest_id.usage == "customer"
            and not m.origin_returned_move_id
        )
        uom_model = self.env["uom.uom"]
        ratios = []
        for pid_str, comp_data in components.items():
            needed = comp_data["qty"]
            comp_uom = uom_model.browse(comp_data["uom_id"])
            if needed <= 0:
                continue
            pid = int(pid_str)
            out_done = sum(
                m.uom_id._compute_quantity(m.quantity, comp_uom, round=False)
                for m in done_moves
                if m.product_id.id == pid
            )
            ratios.append(self._omni_kit_component_count(pid_str, out_done, needed))
        if not ratios:
            return 0.0
        min_ratio = min(ratios)
        if min_ratio <= 0:
            return 0.0
        return float_round(min_ratio, precision_rounding=1.0, rounding_method="DOWN")

    def _omni_kit_component_count(self, pid_str, delivered, per_kit):
        """Consume component demand in procurement order, even when Odoo merged the moves."""
        snapshot = self.omni_kit_recipe
        increases = snapshot.get("increases")
        if not increases:
            return delivered / per_kit
        count = snapshot["kit_qty"]
        demand = count * per_kit
        if delivered < demand:
            return delivered / per_kit
        for batch in increases:
            # A small increment can round to zero in the component's stock UoM.
            qty = batch["demand"].get(pid_str, 0.0)
            if delivered < demand + qty:
                return count + (delivered - demand) * batch["kit_qty"] / qty
            count += batch["kit_qty"]
            demand += qty
        # Odoo may skip a procurement if earlier rounding already covers the increase.
        # Only after every recorded batch is complete can that surplus cover extra kits.
        kit_uom = self.env["uom.uom"].browse(snapshot["kit_uom_id"])
        ordered = self.product_uom_id._compute_quantity(self.product_uom_qty, kit_uom, round=False)
        covered = count + (delivered - demand) / per_kit
        if ordered > count:
            return min(ordered, max(covered, delivered / per_kit))
        return covered

    def _omni_kit_snapshot_qty(self, fallback_qty: float = 0.0) -> float:
        """Return the kit quantity at which omni_kit_recipe was recorded (fallback for legacy snapshots)."""
        self.ensure_one()
        if not self.omni_kit_recipe:
            return 0.0
        recorded = self.omni_kit_recipe.get("kit_qty")
        if recorded and recorded > 0:
            return recorded
        if fallback_qty and fallback_qty > 0:
            return fallback_qty
        kit_uom = self.env["uom.uom"].browse(self.omni_kit_recipe["kit_uom_id"])
        return self.product_uom_id._compute_quantity(self.product_uom_qty, kit_uom, round=False)

    def _omni_kit_bom_matches_snapshot(self, fallback_qty: float = 0.0) -> bool:
        """Compare the current BoM exploded at the snapshot quantity against omni_kit_recipe."""
        self.ensure_one()
        snapshot_qty = self._omni_kit_snapshot_qty(fallback_qty=fallback_qty)
        if snapshot_qty <= 0:
            return False
        return self._omni_kit_recipe_matches(self._omni_kit_current_recipe(kit_qty=snapshot_qty))

    def _omni_kit_matches_additional_procurement(self, new_recipe: dict, kit_qty: float, prev_kit_qty: float) -> bool:
        """Verify an additional procurement came from the same unchanged BoM as the snapshot."""
        self.ensure_one()
        if self._omni_kit_recipe_matches(new_recipe):
            return True
        if not self._omni_kit_bom_matches_snapshot(fallback_qty=prev_kit_qty):
            return False
        current_delta = self._omni_kit_current_recipe(kit_qty=kit_qty)
        return set(new_recipe.keys()) == set(current_delta.keys()) and all(
            math.isclose(new_recipe[pid], current_delta[pid], rel_tol=1e-9, abs_tol=0.0)
            for pid in new_recipe
        )

    def _omni_kit_recipe_matches(self, recipe: dict) -> bool:
        """Compare component set and quantities against the stored snapshot using stored UoMs."""
        self.ensure_one()
        if not self.omni_kit_recipe:
            return False
        stored = self.omni_kit_recipe.get("components", {})
        if set(recipe.keys()) != {int(pid) for pid in stored}:
            return False
        for pid_str, comp_data in stored.items():
            # Relative: ratios can be far below UoM rounding (1e-10); UoM conversion noise is ~1e-16.
            if not math.isclose(comp_data["qty"], recipe[int(pid_str)], rel_tol=1e-9, abs_tol=0.0):
                return False
        return True
