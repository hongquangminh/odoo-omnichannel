# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,duplicate-code
"""Omnichannel external mapping model."""
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


# What an external code points to. Only managers and server code change these on an existing mapping.
MAPPING_TARGET_FIELDS = ("store_id", "res_model", "res_id", "code", "reference", "parent_id")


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
        mappings = super().create(vals_list)
        mappings._omni_refresh_inventory_progress()  # pylint: disable=protected-access,no-member
        return mappings

    def unlink(self):
        released = self._omni_listing_keys()
        result = super().unlink()
        self._omni_record_released_codes(released.values())
        return result

    def write(self, vals):
        if "reference" in vals:
            vals["reference"] = normalize_mapping_reference(vals["reference"])
        locked = [name for name in MAPPING_TARGET_FIELDS if name in vals]
        if locked and not self.env.su and not self.env.user.has_group("omni_core.group_omni_manager"):
            raise AccessError(self.env._(
                "Only an Omnichannel Administrator can change what an external mapping points to (%(fields)s).",
                fields=", ".join(locked),
            ))
        before = self._omni_target_values(locked)
        before_keys = self._omni_listing_keys()
        result = super().write(vals)
        self._omni_release_changed_listing_keys(before_keys)
        self._omni_log_target_changes(before)
        self._omni_resend_moved_listings(before)
        return result

    @api.private
    def _omni_write_from_channel(self, vals):
        """Refresh a mapping from an import with the caller's own access rights; not callable over RPC."""
        before = self._omni_target_values(["res_id"] if "res_id" in vals else [])
        before_keys = self._omni_listing_keys()
        # Skips the staff check in write() on purpose.
        result = super().write(vals)  # pylint: disable=super-method-mismatch
        self._omni_release_changed_listing_keys(before_keys)
        self._omni_log_target_changes(before)
        self._omni_resend_moved_listings(before)
        return result

    def _omni_listing_keys(self):
        """Current ``(store_id, code)`` of each product listing in this recordset."""
        return {
            mapping: (mapping.store_id.id, mapping.code)
            for mapping in self.filtered(lambda mapping: mapping.res_model == "product.product")
        }

    def _omni_record_released_codes(self, keys):
        """Remember listing codes that left a product mapping so a later reuse resends stock."""
        released = [{"store_id": store_id, "code": code} for store_id, code in keys if store_id and code]
        if not released:
            return
        # sudo: mapping users cannot write the released-code table; recreate only needs the code.
        released_model = self.env["omni.inventory.released.code"].sudo()
        existing = {
            (row.store_id.id, row.code)
            for row in released_model.search([
                ("store_id", "in", [vals["store_id"] for vals in released]),
                ("code", "in", [vals["code"] for vals in released]),
            ])
        }
        released_model.create([vals for vals in released if (vals["store_id"], vals["code"]) not in existing])

    def _omni_release_changed_listing_keys(self, before_keys):
        """Record the old store/code when a product listing is renamed or moved to another store."""
        released = []
        renamed = self.browse()
        for mapping, old_key in before_keys.items():
            new_key = (mapping.store_id.id, mapping.code)
            if new_key != old_key:
                released.append(old_key)
                renamed |= mapping
        self._omni_record_released_codes(released)
        if renamed:
            renamed._omni_refresh_inventory_progress()  # pylint: disable=protected-access

    def _omni_resend_moved_listings(self, before):
        """Queue the product of every listing that now points elsewhere, even with no queue row left.

        The channel still shows the previous product's quantity. The change log is used because
        only the dispatcher writes the queue.
        """
        moved = self.filtered(lambda mapping: mapping.res_model == "product.product" and any(
            name not in ("reference", "parent_id") and mapping[name] != old
            for name, old in before.get(mapping, {}).items()
        ))
        # A missing product would make the log lose the whole batch.
        products = self.env["product.product"].browse(set(moved.mapped("res_id"))).exists()
        self.env["omni.inventory.change"]._omni_log(products.ids)  # pylint: disable=protected-access

    def _omni_refresh_inventory_progress(self):
        """Resend a product whose waiting queue row already counts one of these new codes as delivered.

        The code may have been deleted and have carried another product's quantity since. Other new
        mappings wait for the full sync, so a large import never delays real stock changes.
        """
        products = self.filtered(lambda mapping: mapping.res_model == "product.product")
        if not products:
            return
        # sudo: import users cannot read the queue; only the product ids of matching rows are used.
        rows = self.env["omni.inventory.queue"].sudo().search([
            ("store_id", "in", products.store_id.ids),
            ("product_id", "in", products.mapped("res_id")),
        ])
        done = {(row.store_id.id, row.product_id.id, code) for row in rows for code in row.done_codes or ()}
        # sudo: import users cannot read released listing codes; only store and code are used.
        released_rows = self.env["omni.inventory.released.code"].sudo().search([
            ("store_id", "in", products.store_id.ids),
            ("code", "in", products.mapped("code")),
        ])
        released = {(row.store_id.id, row.code) for row in released_rows}
        product_ids = []
        consumed_keys = set()
        for mapping in products:
            if (mapping.store_id.id, mapping.res_id, mapping.code) in done or (
                mapping.store_id.id, mapping.code
            ) in released:
                product_ids.append(mapping.res_id)
                consumed_keys.add((mapping.store_id.id, mapping.code))
        # A missing product would make the log lose the whole batch.
        existing = self.env["product.product"].browse(set(product_ids)).exists()
        self.env["omni.inventory.change"]._omni_log(existing.ids)  # pylint: disable=protected-access
        consumed = released_rows.filtered(lambda row: (row.store_id.id, row.code) in consumed_keys)
        if consumed:
            consumed.unlink()

    def _omni_target_values(self, names):
        """Snapshot ``names`` per mapping before a change; empty when there is nothing to compare."""
        return {mapping: {name: mapping[name] for name in names} for mapping in self} if names else {}

    def _omni_log_target_changes(self, before):
        """Note on the store who changed a mapping, and its old and new values."""
        for mapping, old_values in before.items():
            changes = [
                f"{name}: {old_value} → {new_value}"
                for name, old_value, new_value in (
                    (name, getattr(old, "id", old), getattr(mapping[name], "id", mapping[name]))
                    for name, old in old_values.items()
                ) if old_value != new_value
            ]
            if not changes:
                continue
            body = self.env._(
                "External mapping %(code)s (%(model)s) changed: %(changes)s",
                code=mapping.code, model=mapping.res_model, changes="; ".join(changes),
            )
            for store in old_values.get("store_id", mapping.store_id) | mapping.store_id:
                # sudo: import users only read the store; the note still names the acting user as author.
                store.sudo()._message_log(  # pylint: disable=protected-access
                    body=body, author_id=self.env.user.partner_id.id)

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
