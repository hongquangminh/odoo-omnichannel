# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access,too-many-locals,too-many-branches,too-many-statements
"""Omnichannel extensions for res.partner customer resolution and unmasking."""
from odoo import api, models
from odoo.exceptions import AccessError


class ResPartner(models.Model):
    """Extend res.partner with omnichannel customer unmasking and resolution."""

    _inherit = "res.partner"

    @classmethod
    def _omni_clean_contact_str(cls, val: str | None) -> str | None:
        """Return stripped string if valid and unmasked, otherwise None."""
        if val is None or not isinstance(val, str):
            return None
        stripped = val.strip()
        if not stripped or "*" in stripped:
            return None
        return stripped

    @api.private
    def _omni_create_import_partner(self, store, vals):
        # Sync bots can create sanitized import contacts without general Contact Creation access.
        store = store.with_env(self.env).sudo(False)
        sync_bot = store._omni_is_sync_bot()
        if sync_bot:
            store.check_access("read")
        company = store.company_id
        parent_id = vals.get("parent_id") or False
        if parent_id:
            parent = self.env["res.partner"].sudo(False).browse(parent_id)
            parent.check_access("read")
            parent_company = parent.company_id
            if parent_company and parent_company != company:
                raise AccessError(self.env._("The parent contact and the store must belong to the same company."))
        vals = dict(vals, company_id=company.id, parent_id=parent_id)
        if sync_bot:
            # sudo: sync bot lacks partner create ACL; company scope was verified above and pinned via allowed_company_ids.
            contacts = self.sudo().with_context({}, allowed_company_ids=company.ids)
            return contacts.create(vals).with_env(self.env)
        return self.create(vals)

    @api.model
    def _omni_find_or_create_partner(
        self,
        store,
        customer_data: dict,
        parent_partner=None,
        contact_type: str | None = None,
    ):
        """Find existing partner via external mapping or create a new sanitized partner."""
        if not customer_data:
            if parent_partner:
                return parent_partner
            # Keep placeholders company-scoped too, since they can have customer delivery contacts.
            default_partner = self.search([
                ("name", "=", self.env._("Channel Customer")),
                ("company_id", "=", store.company_id.id),
                ("parent_id", "=", False),
            ], limit=1)
            if not default_partner:
                default_partner = self._omni_create_import_partner(store, {
                    "name": self.env._("Channel Customer"),
                })
            return default_partner

        buyer_code = str(customer_data.get("id") or "").strip() if not parent_partner else ""
        if buyer_code:
            existing = self._omni_from_external(store, buyer_code, raise_error=False)
            if existing:
                return existing

        name_clean = self._omni_clean_contact_str(customer_data.get("name"))
        if name_clean:
            name = name_clean
        elif buyer_code:
            name = buyer_code
        else:
            name = self.env._("Channel Customer")

        vals = {"name": name}
        if parent_partner:
            vals["parent_id"] = parent_partner.id
            if contact_type:
                vals["type"] = contact_type

        phone = self._omni_clean_contact_str(customer_data.get("phone"))
        if phone:
            vals["phone"] = phone

        email = self._omni_clean_contact_str(customer_data.get("email"))
        if email:
            vals["email"] = email

        street = self._omni_clean_contact_str(customer_data.get("street"))
        if street:
            vals["street"] = street

        street2 = self._omni_clean_contact_str(customer_data.get("street2"))
        if street2:
            vals["street2"] = street2

        city = self._omni_clean_contact_str(customer_data.get("city"))
        if city:
            vals["city"] = city

        zip_code = self._omni_clean_contact_str(customer_data.get("zip"))
        if zip_code:
            vals["zip"] = zip_code

        country = None
        country_code = self._omni_clean_contact_str(customer_data.get("country_code"))
        if country_code:
            country = self.env["res.country"].search([("code", "=ilike", country_code)], limit=1)
            if country:
                vals["country_id"] = country.id

        state_name = self._omni_clean_contact_str(customer_data.get("state"))
        if state_name:
            domain = [("name", "=ilike", state_name)]
            if country:
                domain.append(("country_id", "=", country.id))
            state_rec = self.env["res.country.state"].search(domain, limit=1)
            if not state_rec:
                domain_code = [("code", "=ilike", state_name)]
                if country:
                    domain_code.append(("country_id", "=", country.id))
                state_rec = self.env["res.country.state"].search(domain_code, limit=1)
            if state_rec:
                vals["state_id"] = state_rec.id

        if parent_partner:
            existing_child = self.search([
                ("parent_id", "=", parent_partner.id),
                ("company_id", "=", store.company_id.id),
                ("type", "=", contact_type or "contact"),
                ("name", "=", name),
                ("phone", "=", vals.get("phone", False)),
                ("email", "=", vals.get("email", False)),
                ("street", "=", vals.get("street", False)),
                ("street2", "=", vals.get("street2", False)),
                ("city", "=", vals.get("city", False)),
                ("zip", "=", vals.get("zip", False)),
                ("country_id", "=", vals.get("country_id", False)),
                ("state_id", "=", vals.get("state_id", False)),
            ], limit=1)
            if existing_child:
                return existing_child

        partner = self._omni_create_import_partner(store, vals)
        if buyer_code:
            partner._omni_create_mapping(store, code=buyer_code, name=partner.name)

        return partner
