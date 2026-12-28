# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,consider-merging-classes-inherited
# pylint: disable=assignment-from-no-return
"""Status-driven order processing and workflow execution extensions for sale.order."""
import logging

from odoo import fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.fields import Command
from odoo.tools import SQL

from ..exceptions import format_safe_error

_logger = logging.getLogger(__name__)


class SaleOrderState(models.Model):
    """Extend sale.order with omnichannel status tracking and step execution."""

    _inherit = "sale.order"

    omni_status_code = fields.Char(
        string="Omnichannel Status Code",
        copy=False,
    )
    omni_status_time = fields.Datetime(
        string="Omnichannel Status Time",
        copy=False,
    )
    omni_status_applied_code = fields.Char(
        string="Omnichannel Status Applied Code",
        copy=False,
    )
    omni_state_ids = fields.Many2many(
        "omni.order.state",
        "sale_order_omni_order_state_rel",
        "order_id",
        "state_id",
        string="Omnichannel Applied States",
        check_company=True,
        copy=False,
    )

    def _prepare_confirmation_values(self):
        """Preserve imported order date during automatic omnichannel confirmation."""
        vals = super()._prepare_confirmation_values()
        if self.env.context.get("omni_preserve_date_order") and len(self) == 1 and self.date_order:
            vals["date_order"] = self.date_order
        return vals

    def _omni_handle_channel_status(self, code: str) -> bool | None:
        """Channel-specific hook for fixed statuses (e.g. Shopee IN_CANCEL, CANCELLED)."""
        del code

    def _omni_after_status_applied(self, code: str) -> None:
        """Hook called immediately after status steps have completed successfully."""
        del code

    def _omni_invoice_states(self):
        """Order states that drive invoicing: COD orders only use states with ``invoice_cod_orders``."""
        self.ensure_one()
        if self.omni_payment_type == "online":
            return self.omni_state_ids
        return self.omni_state_ids.filtered("invoice_cod_orders")

    def _omni_invoice_date_source(self) -> str:
        """Determine invoice date source from the order status configured to create invoices."""
        self.ensure_one()
        # sudo: sales/invoicing users may lack read access to omni.order.state config rows.
        sources = self.sudo()._omni_invoice_states().filtered("create_invoice").mapped("invoice_date_source")
        return next((s for s in sources if s), "order_date")

    def _omni_invoice_journal(self):
        """Retrieve the invoice journal configured on the status that creates invoices."""
        self.ensure_one()
        # sudo: sales/invoicing users may lack read access to omni.order.state config rows.
        journals = self.sudo()._omni_invoice_states().filtered("create_invoice").mapped("invoice_journal_id")
        return journals[:1] or False

    def _omni_invoice_date(self):
        """Date the invoice of this omnichannel order gets, in the shop time zone."""
        self.ensure_one()
        # sudo: sales/invoicing users may lack read access to omni.store timezone config.
        tz_self = self.with_context(tz=self.sudo().omni_store_id.shop_tz or "UTC")
        if self._omni_invoice_date_source() == "invoice_creation_date":
            return fields.Date.context_today(tz_self)
        return fields.Date.context_today(tz_self, self.date_order)

    def _prepare_invoice(self):
        """Prepare invoice dictionary with resolved date and journal for omnichannel orders."""
        invoice_vals = super()._prepare_invoice()
        # sudo: sales/invoicing users may lack read access to omni.store config.
        if self.sudo().omni_store_id:
            invoice_vals["invoice_date"] = self._omni_invoice_date()
            journal = self._omni_invoice_journal()
            if journal:
                invoice_vals["journal_id"] = journal.id
        return invoice_vals

    def _omni_set_status_result(self, code: str, status_time=None) -> tuple[bool, bool]:
        """Return (success, accepted), keeping events ordered under the order row lock."""
        self.ensure_one()
        dt = fields.Datetime.to_datetime(status_time) if status_time else False
        self.env.cr.execute(SQL("SELECT id FROM sale_order WHERE id = %s FOR NO KEY UPDATE", self.id))
        self.invalidate_recordset(["omni_status_code", "omni_status_time", "omni_state_error"])
        previous_time = self.omni_status_time
        if previous_time and (not dt or dt < previous_time):
            return True, False
        if dt == previous_time:
            if code == self.omni_status_code:
                if self.omni_state_error:
                    return self._omni_apply_status(), True
                return True, True
            if previous_time:
                return True, False
        self.write({"omni_status_code": code, "omni_status_time": dt})
        return self._omni_apply_status(), True

    def _omni_set_status(self, code: str, status_time=None) -> bool:
        """Apply events in timestamp order, keeping the first status at a given timestamp."""
        return self._omni_set_status_result(code, status_time)[0]

    def action_omni_retry_status(self) -> bool:
        """Action button to retry applying the current omnichannel status."""
        self.ensure_one()
        return self._omni_apply_status()

    def _omni_apply_channel_status(self, code: str) -> tuple[bool, bool]:
        """Execute channel status hook and handle custom channel resolution."""
        try:
            with self.env.cr.savepoint():
                channel_res = self._omni_handle_channel_status(code)
        except Exception as ex:  # pylint: disable=broad-exception-caught
            return True, self._omni_handle_step_exception(ex)

        if channel_res is None:
            return False, False

        if channel_res:
            had_error = bool(self.omni_state_error)
            self.write({
                "omni_status_applied_code": code,
                "omni_state_error": False,
            })
            if had_error and self.omni_store_id:
                self.omni_store_id._omni_close_alert(f"order-status-{self.id}")
            self._omni_after_status_applied(code)
            return True, True

        if not self.omni_state_error:
            self.write({"omni_state_error": self.env._("Channel status %s handling failed.", code)})
        if self.omni_store_id:
            self.omni_store_id._omni_alert(
                summary=f"Order status processing error: {self.name}",
                note=self.omni_state_error or f"Channel status {code} failed",
                key=f"order-status-{self.id}",
            )
        return True, False

    def _omni_execute_workflow_steps(self) -> bool:
        """Execute missing workflow steps across accumulated omnichannel states."""
        try:
            if any(s.cancel_order for s in self.omni_state_ids):
                with self.env.cr.savepoint():
                    self._omni_step_cancel_order()
                return True

            if any(s.confirm_order for s in self.omni_state_ids) and self.state in ("draft", "sent"):
                with self.env.cr.savepoint():
                    self._omni_step_confirm_order()

            if any(s.validate_picking for s in self.omni_state_ids):
                pickings = self.picking_ids.filtered(
                    lambda p: p.state not in ("done", "cancel") and p.picking_type_code != "incoming"
                )
                if pickings:
                    with self.env.cr.savepoint():
                        self._omni_step_validate_picking(pickings)

            if any(s.create_invoice for s in self._omni_invoice_states()):
                with self.env.cr.savepoint():
                    self._omni_step_create_invoice()

            if any(s.validate_invoice for s in self._omni_invoice_states()):
                draft_invoices = self.invoice_ids.filtered(lambda inv: inv.state == "draft")
                if draft_invoices:
                    with self.env.cr.savepoint():
                        self._omni_step_validate_invoice(draft_invoices)
        except Exception as ex:  # pylint: disable=broad-exception-caught
            return self._omni_handle_step_exception(ex)

        return True

    def _omni_apply_status(self) -> bool:
        """Apply omni_status_code across configured workflow steps in separate savepoints."""
        self.ensure_one()
        code = self.omni_status_code
        if not code:
            return True

        handled, success = self._omni_apply_channel_status(code)
        if handled:
            return success

        if not self.omni_store_id:
            return True

        state = self.env["omni.order.state"].search([
            ("store_id", "=", self.omni_store_id.id),
            ("code", "=", code),
        ], limit=1)
        if not state:
            return True

        if state not in self.omni_state_ids:
            self.write({"omni_state_ids": [Command.link(state.id)]})

        if not self._omni_execute_workflow_steps():
            return False

        had_error = bool(self.omni_state_error)
        self.write({
            "omni_status_applied_code": code,
            "omni_state_error": False,
        })
        if had_error and self.omni_store_id:
            self.omni_store_id._omni_close_alert(f"order-status-{self.id}")
        self._omni_after_status_applied(code)
        return True

    def _omni_step_cancel_order(self):
        """Execute order cancellation or alert when delivery is already completed."""
        self.ensure_one()
        if self.state == "cancel":
            return
        if any(p.state == "done" for p in self.picking_ids):
            if self.omni_store_id:
                self.omni_store_id._omni_alert(
                    summary=f"Cannot cancel order with completed delivery: {self.name}",
                    note=f"Order {self.name} received cancellation status, but picking is already done.",
                    key=f"order-status-{self.id}",
                )
            return
        if self.locked:
            self.write({"locked": False})
        self.with_context(disable_cancel_warning=True)._action_cancel()

    def _omni_step_confirm_order(self):
        """Execute order confirmation preserving historical date_order."""
        self.ensure_one()
        orig_date = self.date_order
        self.with_context(omni_preserve_date_order=True).action_confirm()
        if orig_date and self.date_order != orig_date:
            self.write({"date_order": orig_date})

    def _omni_step_validate_picking(self, pickings):
        """Validate the selected delivery transfers, including internal pick/pack steps."""
        self.ensure_one()
        for picking in pickings:
            for move in picking.move_ids.filtered(lambda m: m.state not in ("done", "cancel")):
                if move.product_uom_qty and not move.quantity:
                    move.quantity = move.product_uom_qty
            res = picking.with_context(skip_sanity_check=True).button_validate()
            if isinstance(res, dict) and res.get("type") == "ir.actions.act_window":
                raise UserError(
                    self.env._("Picking %(name)s requires manual validation.", name=picking.display_name)
                )
            if picking.state != "done":
                raise UserError(
                    self.env._("Picking %(name)s could not be validated automatically.", name=picking.display_name)
                )

    def _omni_step_create_invoice(self):
        """Create final invoice for the sales order remaining balance."""
        self.ensure_one()
        for line in self.order_line:
            if line.qty_delivered_method == "manual" and not line.qty_delivered:
                line.write({"qty_delivered": line.product_uom_qty})
        if self.invoice_status == "invoiced":
            return
        if self.invoice_status not in ("to invoice", "upselling"):
            raise UserError(self.env._("Nothing can be invoiced yet for order %s.", self.name))
        self._create_invoices(final=True)
        if not self.invoice_ids.filtered(lambda inv: inv.state != "cancel"):
            raise UserError(self.env._("Failed to create invoice for order %s.", self.name))

    def _omni_step_validate_invoice(self, draft_invoices):
        """Validate and post draft invoices."""
        self.ensure_one()
        draft_invoices.with_company(self.company_id).action_post()
        unposted = draft_invoices.filtered(lambda inv: inv.state != "posted")
        if unposted:
            raise UserError(
                self.env._("Invoice %(name)s could not be posted.", name=unposted[0].display_name)
            )

    def _omni_handle_step_exception(self, ex: Exception) -> bool:
        """Handle exception in a workflow step, reraising transient errors or recording failure."""
        self.ensure_one()
        if self.omni_store_id:
            self.omni_store_id._omni_reraise_if_transient(ex)
        error_msg = format_safe_error(ex)
        if not isinstance(ex, (UserError, ValidationError)):
            _logger.warning(
                "Order %s status step failed [%s]",
                self.name,
                type(ex).__name__,
                exc_info=True,
            )
        self.write({"omni_state_error": error_msg})
        if self.omni_store_id:
            self.omni_store_id._omni_alert(
                summary=f"Order status processing error: {self.name}",
                note=error_msg,
                key=f"order-status-{self.id}",
            )
        return False
