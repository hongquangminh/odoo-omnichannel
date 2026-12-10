# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,duplicate-code
"""Omnichannel external mapping model."""
from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError


def normalize_mapping_reference(reference):
    """Normalize empty or whitespace-only reference to False, keep exact value otherwise."""
    if isinstance(reference, str):
        return reference if reference.strip() else False
    if reference is not None and not reference:
        return False
    return reference


class OmniExternalMapping(models.Model):
    """External code and reference mapping for Odoo models across e-commerce channels."""

    _name = "omni.external.mapping"
    _description = "Omnichannel External Mapping"
    _order = "id desc"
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
    res_model = fields.Char(
        string="Resource Model",
        required=True,
        index=True,
    )
    res_id = fields.Integer(
        string="Resource ID",
        required=True,
        index=True,
    )
    code = fields.Char(
        string="External Code",
        required=True,
        index=True,
    )
    name = fields.Char(
        string="External Name",
    )
    reference = fields.Char(
        string="External Reference",
        index=True,
    )
    parent_id = fields.Many2one(
        "omni.external.mapping",
        string="Parent Mapping",
        ondelete="cascade",
        check_company=True,
        index=True,
    )

    _code_uniq = models.UniqueIndex(
        "(store_id, res_model, code)",
        "An external code can only be mapped once per store and model.",
    )
    _res_uniq = models.UniqueIndex(
        "(store_id, res_model, res_id) WHERE res_model NOT IN ('product.product', 'product.template')",
        "An Odoo record can only be mapped once per store.",
    )

    @api.constrains("store_id", "res_model", "res_id", "reference")
    def _check_product_reference(self):
        mappings = self.filtered(lambda mapping: mapping.res_model == "product.product" and mapping.reference)
        # Serialize SKU claims at the store row even under PostgreSQL repeatable read.
        for store_id in sorted(mappings.store_id.ids):
            self.env.cr.execute(
                "UPDATE omni_store SET write_date = write_date WHERE id = %s", (store_id,), log_exceptions=False,
            )
        for mapping in mappings:
            mapping.store_id._omni_check_reference_conflict(  # pylint: disable=protected-access
                mapping.res_model, mapping.reference, mapping.res_id,
            )

    @api.constrains("store_id", "res_model", "res_id")
    def _check_resource_company(self):
        for rec in self:
            if not rec.store_id or not rec.res_model or not rec.res_id:
                continue
            model = self.env.get(rec.res_model)
            if model is None:
                continue
            target = model.browse(rec.res_id)
            if not target.exists():
                continue
            if "company_id" in target._fields:
                target_company = target.company_id
                if target_company and target_company != rec.store_id.company_id:
                    raise ValidationError(
                        self.env._(
                            "Cannot map %(model)s record belonging to company %(rec_comp)s "
                            "to store %(store)s belonging to company %(store_comp)s.",
                            model=rec.res_model,
                            rec_comp=target_company.name,
                            store=rec.store_id.name,
                            store_comp=rec.store_id.company_id.name,
                        )
                    )

    @api.constrains("store_id", "res_model", "parent_id")
    def _check_parent_mapping(self):
        for rec in self:
            if not rec.parent_id:
                continue
            if rec.parent_id.store_id != rec.store_id:
                raise ValidationError(self.env._("Parent mapping must belong to the same store."))
            if rec.res_model == "product.product" and rec.parent_id.res_model != "product.template":
                raise ValidationError(
                    self.env._("Parent mapping for product.product must map a product.template.")
                )

    @api.depends("code", "name")
    def _compute_display_name(self):
        for rec in self:
            label = rec.name or rec.code or ""
            rec.display_name = f"[{rec.code}] {label}".strip()

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if "reference" in vals:
                vals["reference"] = normalize_mapping_reference(vals["reference"])
        return super().create(vals_list)

    def write(self, vals):
        if "reference" in vals:
            vals["reference"] = normalize_mapping_reference(vals["reference"])
        return super().write(vals)

    def action_open_odoo_record(self):
        """Open the linked form with the caller's access rights."""
        self.ensure_one()
        if self.res_model not in self.env or not self.res_id:
            raise UserError(self.env._("The linked Odoo record could not be found."))
        record = self.env[self.res_model].browse(self.res_id).exists()
        if not record:
            raise UserError(self.env._("The linked Odoo record no longer exists."))
        record.check_access("read")
        return {
            "type": "ir.actions.act_window",
            "res_model": self.res_model,
            "res_id": record.id,
            "view_mode": "form",
            "target": "current",
        }

    @property
    def template_id(self):
        """Return mapped product.template record if res_model is product.template."""
        if self.res_model == "product.template":
            return self.env["product.template"].browse(self.res_id)
        return self.env["product.template"]

    @property
    def product_id(self):
        """Return mapped product.product record if res_model is product.product."""
        if self.res_model == "product.product":
            return self.env["product.product"].browse(self.res_id)
        return self.env["product.product"]
