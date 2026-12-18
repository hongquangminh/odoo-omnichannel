# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,too-many-locals,too-many-branches,too-many-statements
"""Omnichannel mapping mixin and model extensions."""
from __future__ import annotations

import psycopg2.errors
from odoo import api, models
from odoo.exceptions import ValidationError

from ..exceptions import OmniError, OmniNotMapped, RetryableJobError


class OmniMappingMixin(models.AbstractModel):
    """Mixin providing external e-commerce mapping operations for Odoo models."""

    _name = "omni.mapping.mixin"
    _description = "Omnichannel Mapping Mixin"

    def _omni_to_external(self, store) -> str | bool:
        """Find the external code mapped to this record for the given store."""
        self.ensure_one()
        mapping = self.env["omni.external.mapping"].search([
            ("store_id", "=", store.id),
            ("res_model", "=", self._name),
            ("res_id", "=", self.id),
        ], limit=1)
        return mapping.code if mapping else False

    def _omni_to_externals(self, store) -> list[str]:
        """Find all external codes mapped to this record for the given store."""
        self.ensure_one()
        return self.env["omni.external.mapping"].search([
            ("store_id", "=", store.id),
            ("res_model", "=", self._name),
            ("res_id", "=", self.id),
        ], order="id").mapped("code")

    @api.model
    def _omni_from_external(self, store, code: str, raise_error: bool = False):
        """Find the Odoo record mapped to the given external code on the store."""
        mapping = self.env["omni.external.mapping"].search([
            ("store_id", "=", store.id),
            ("res_model", "=", self._name),
            ("code", "=", str(code)),
        ], limit=1)
        if mapping:
            record = self.browse(mapping.res_id)
            if record.exists():
                return record
        if raise_error:
            raise OmniNotMapped(
                self.env._(
                    "No %(model)s mapping found for external code %(code)s on store %(store)s.",
                    model=self._name,
                    code=code,
                    store=store.name,
                )
            )
        return self.browse()

    def _omni_create_mapping(
        self,
        store,
        code: str,
        name: str | None = None,
        reference: str | None = None,
        parent: models.Model | None = None,
    ):
        """Upsert external mapping for this record on the specified store."""
        self.ensure_one()
        code_str = str(code)
        name_str = name or getattr(self, "display_name", None) or getattr(self, "name", None) or ""

        # Validate company consistency if resource has company_id
        if "company_id" in self._fields and self.company_id and self.company_id != store.company_id:
            raise ValidationError(
                self.env._(
                    "Cannot map %(model)s record belonging to company %(rec_comp)s "
                    "to store %(store)s belonging to company %(store_comp)s.",
                    model=self._name,
                    rec_comp=self.company_id.name,
                    store=store.name,
                    store_comp=store.company_id.name,
                )
            )

        ref_str = False
        if isinstance(reference, str):
            ref_str = reference if reference.strip() else False
        elif reference:
            ref_str = str(reference)

        parent_id_val = False
        if parent:
            if not isinstance(parent, models.Model) or parent._name != "omni.external.mapping":
                raise ValidationError(self.env._("Parent mapping must be an omni.external.mapping record."))
            if parent.store_id != store:
                raise ValidationError(self.env._("Parent mapping must belong to the same store."))
            if self._name == "product.product" and parent.res_model != "product.template":
                raise ValidationError(
                    self.env._("Parent mapping for product.product must map a product.template.")
                )
            parent_id_val = parent.id

        if self._name not in ("product.product", "product.template"):
            existing_by_res = self.env["omni.external.mapping"].search([
                ("store_id", "=", store.id),
                ("res_model", "=", self._name),
                ("res_id", "=", self.id),
            ], limit=1)
            if existing_by_res and existing_by_res.code != code_str:
                msg = self.env._(
                    "Record %(record)s already mapped to external code %(existing)s on store %(store)s, "
                    "cannot map to %(code)s.",
                    record=getattr(self, "display_name", self.name),
                    existing=existing_by_res.code,
                    store=store.name,
                    code=code_str,
                )
                raise OmniError(msg)

        existing_by_code = self.env["omni.external.mapping"].search([
            ("store_id", "=", store.id),
            ("res_model", "=", self._name),
            ("code", "=", code_str),
        ], limit=1)
        rebind_orphan = False
        if existing_by_code and existing_by_code.res_id != self.id:
            # sudo: check target record existence across record rules so restricted rows are not treated as deleted.
            if self.env[self._name].sudo().browse(existing_by_code.res_id).exists():
                msg = self.env._(
                    "External code %(code)s on store %(store)s is already mapped to another record, "
                    "cannot map to %(record)s.",
                    code=code_str,
                    store=store.name,
                    record=getattr(self, "display_name", self.name),
                )
                raise OmniError(msg)
            rebind_orphan = True

        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                if existing_by_code:
                    write_vals = {}
                    if rebind_orphan:
                        write_vals["res_id"] = self.id
                    if name_str and existing_by_code.name != name_str:
                        write_vals["name"] = name_str
                    if ref_str != existing_by_code.reference:
                        write_vals["reference"] = ref_str
                    if parent_id_val and existing_by_code.parent_id.id != parent_id_val:
                        write_vals["parent_id"] = parent_id_val
                    if write_vals:
                        existing_by_code.write(write_vals)
                    mapping = existing_by_code
                else:
                    mapping = self.env["omni.external.mapping"].create({
                        "store_id": store.id,
                        "res_model": self._name,
                        "res_id": self.id,
                        "code": code_str,
                        "name": name_str,
                        "reference": ref_str,
                        "parent_id": parent_id_val,
                    })
                self.env.flush_all()
        except (psycopg2.errors.SerializationFailure, psycopg2.errors.UniqueViolation) as ex:
            constraint = ex.diag.constraint_name
            serialization = isinstance(ex, psycopg2.errors.SerializationFailure)
            if not serialization and constraint not in (
                "omni_external_mapping_code_uniq",
                "omni_external_mapping_res_uniq",
            ):
                raise
            if self.env.context.get("job_uuid"):
                msg = self.env._(
                    "Concurrent mapping conflict for %(model)s (code: %(code)s, reference: %(ref)s) "
                    "on store %(store)s; retrying.",
                    model=self._name,
                    code=code_str,
                    ref=ref_str,
                    store=store.name,
                )
                raise RetryableJobError(msg) from ex
            if serialization:
                raise
            msg = self.env._(
                "Mapping unique constraint violated for %(model)s (code: %(code)s, reference: %(ref)s) "
                "on store %(store)s.",
                model=self._name,
                code=code_str,
                ref=ref_str,
                store=store.name,
            )
            raise OmniError(msg) from ex

        return mapping


class ProductTemplate(models.Model):
    """Inherit product.template with omnichannel mapping mixin."""

    _name = "product.template"
    _inherit = ["product.template", "omni.mapping.mixin"]


class ProductProduct(models.Model):
    """Inherit product.product with omnichannel mapping mixin."""

    _name = "product.product"
    _inherit = ["product.product", "omni.mapping.mixin"]


class ProductAttribute(models.Model):
    """Inherit product.attribute with omnichannel mapping mixin."""

    _name = "product.attribute"
    _inherit = ["product.attribute", "omni.mapping.mixin"]


class ProductAttributeValue(models.Model):
    """Inherit product.attribute.value with omnichannel mapping mixin."""

    _name = "product.attribute.value"
    _inherit = ["product.attribute.value", "omni.mapping.mixin"]


class ResPartner(models.Model):
    """Inherit res.partner with omnichannel mapping mixin."""

    _name = "res.partner"
    _inherit = ["res.partner", "omni.mapping.mixin"]


class SaleOrder(models.Model):
    """Inherit sale.order with omnichannel mapping mixin."""

    _name = "sale.order"
    _inherit = ["sale.order", "omni.mapping.mixin"]
