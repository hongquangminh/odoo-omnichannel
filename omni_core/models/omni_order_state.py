# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,duplicate-code
"""Omnichannel order state configuration model."""
from odoo import api, fields, models
from odoo.exceptions import ValidationError


class OmniOrderState(models.Model):
    """Configuration mapping external order state codes to Odoo workflow execution steps."""

    _name = "omni.order.state"
    _description = "Omnichannel Order State"
    _order = "sequence, id"
    _check_company_auto = True

    store_id = fields.Many2one(
        "omni.store",
        required=True,
        ondelete="cascade",
        check_company=True,
        index=True,
    )
    company_id = fields.Many2one(
        "res.company",
        related="store_id.company_id",
        store=True,
        readonly=True,
        index=True,
    )
    code = fields.Char(
        required=True,
        index=True,
    )
    name = fields.Char(
        string="State Name",
        required=True,
    )
    sequence = fields.Integer(
        default=10,
    )

    confirm_order = fields.Boolean(
        default=False,
    )
    validate_picking = fields.Boolean(
        default=False,
    )
    create_invoice = fields.Boolean(
        default=False,
    )
    validate_invoice = fields.Boolean(
        default=False,
    )
    invoice_cod_orders = fields.Boolean(
        string="Invoice COD Orders",
        default=True,
        help="When disabled, invoicing steps on this state apply only to prepaid (online) orders; "
             "COD and unrecognised-payment orders wait for a later state with this enabled.",
    )
    cancel_order = fields.Boolean(
        default=False,
    )

    invoice_journal_id = fields.Many2one(
        "account.journal",
        check_company=True,
    )
    invoice_date_source = fields.Selection(
        selection=[
            ("order_date", "Order Date"),
            ("invoice_creation_date", "Invoice Creation Date"),
        ],
        default="order_date",
        required=True,
    )

    _store_code_uniq = models.UniqueIndex(
        "(store_id, code)",
        "State code must be unique per store.",
    )

    @api.constrains("create_invoice", "invoice_journal_id", "store_id")
    def _check_invoice_journal(self):
        for rec in self:
            if rec.create_invoice:
                if not rec.invoice_journal_id:
                    raise ValidationError(
                        self.env._("Invoice Journal is required when 'Create Invoice' is enabled.")
                    )
                if rec.store_id and rec.invoice_journal_id.company_id != rec.store_id.company_id:
                    raise ValidationError(
                        self.env._("Invoice Journal company must match Store company.")
                    )

    @api.depends("code", "name")
    def _compute_display_name(self):
        for rec in self:
            label = rec.name or rec.code or ""
            rec.display_name = f"[{rec.code}] {label}".strip()
