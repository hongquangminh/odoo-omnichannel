# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Store model, mail activity extension, and checkpoint management."""
import logging

import psycopg2.errors
import requests
from markupsafe import escape

from odoo import api, fields, models
from odoo.addons.base.models.res_partner import _tz_get
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command
from odoo.tools import SQL

from ..exceptions import OmniError, OmniProductNotFound, RetryableJobError


_logger = logging.getLogger(__name__)
_DEFAULT_PRODUCT_CODES = {
    "fallback_product_id": "OMNI_FALLBACK",
    "discount_product_id": "OMNI_DISCOUNT",
    "shipping_product_id": "OMNI_SHIPPING",
}


class MailActivity(models.Model):
    """Extend mail.activity to support omnichannel alert key deduplication."""

    _inherit = "mail.activity"

    omni_alert_key = fields.Char(index=True)

    _omni_unique_alert_key = models.UniqueIndex(
        "(res_model, res_id, omni_alert_key) WHERE active IS TRUE AND omni_alert_key IS NOT NULL"
    )

    def action_feedback(self, feedback=False, attachment_ids=None):
        """Flush archived keyed activities so their keys can be reused immediately."""
        result = super().action_feedback(feedback=feedback, attachment_ids=attachment_ids)
        # Odoo can delete activities whose parent is gone.
        keyed = self.exists().filtered("omni_alert_key")
        if keyed:
            keyed.flush_recordset(["active"])
        return result


class OmniStore(models.Model):
    """Core omnichannel store configuration and operations."""

    _name = "omni.store"
    _description = "Omnichannel Store"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _check_company_auto = True

    name = fields.Char(required=True, tracking=True)
    channel = fields.Selection(
        selection=[("none", "None")],
        default="none",
        required=True,
        tracking=True,
    )
    channel_account_id = fields.Many2one(
        'omni.channel.account',
        index=True,
        ondelete='restrict',
        check_company=True,
        tracking=True,
        domain="[('company_id', '=', company_id), ('channel', '=', channel)]",
        groups='omni_core.group_omni_manager',
    )
    channel_account_display_name = fields.Char(
        string='Channel Account Name', compute='_compute_channel_account_display_name',
    )
    state = fields.Selection(
        selection=[
            ("draft", "Draft"),
            ("active", "Active"),
            ("inactive", "Inactive"),
        ],
        default="draft",
        required=True,
        tracking=True,
    )
    company_id = fields.Many2one(
        "res.company",
        required=True,
        default=lambda self: self.env.company,
        tracking=True,
    )
    warehouse_id = fields.Many2one(
        "stock.warehouse",
        check_company=True,
    )
    team_id = fields.Many2one(
        "crm.team",
        check_company=True,
    )
    user_id = fields.Many2one(
        "res.users",
        string="Salesperson",
        check_company=True,
    )
    fallback_product_id = fields.Many2one(
        "product.product",
        check_company=True,
    )
    discount_product_id = fields.Many2one(
        "product.product",
        check_company=True,
    )
    shipping_product_id = fields.Many2one(
        "product.product",
        check_company=True,
    )
    positive_price_difference_product_id = fields.Many2one(
        "product.product",
        check_company=True,
    )
    negative_price_difference_product_id = fields.Many2one(
        "product.product",
        check_company=True,
    )
    company_currency_id = fields.Many2one(
        related="company_id.currency_id",
    )
    price_difference_tolerance = fields.Monetary(
        currency_field="company_currency_id",
        default=10.0,
        help="Largest gap between the channel order total and the Odoo order total that a channel may treat "
             "as a rounding difference instead of an anomaly.",
    )
    alert_user_ids = fields.Many2many(
        "res.users",
        "omni_store_alert_user_rel",
        "store_id",
        "user_id",
        string="Alert Users",
    )
    shop_tz = fields.Selection(
        string="Store Timezone",
        selection=_tz_get,
        default=lambda self: self.env.user.tz or self.env.company.partner_id.tz or "UTC",
    )
    auto_create_products = fields.Boolean(
        default=True,
    )
    orders_cut_off_datetime = fields.Datetime()
    lang_id = fields.Many2one("res.lang", default=lambda self: self._omni_default_lang())
    last_receive_orders_datetime = fields.Datetime()
    last_order_sync_datetime = fields.Datetime()

    is_active = fields.Boolean(
        compute="_compute_is_active",
        store=True,
    )

    @api.depends("state")
    def _compute_is_active(self):
        for record in self:
            record.is_active = record.state == "active"

    @api.depends('channel_account_id.name')
    def _compute_channel_account_display_name(self):
        for store in self:
            # sudo: non-manager store users lack read access to omni.channel.account; expose only its name.
            store.channel_account_display_name = store.sudo().channel_account_id.name or ''

    @api.constrains('channel_account_id', 'channel', 'company_id')
    def _check_channel_account(self):
        # sudo: read channel_account_id across ACLs to enforce channel/company consistency.
        for store in self.sudo():
            account = store.channel_account_id
            if account and (account.channel != store.channel or account.company_id != store.company_id):
                raise ValidationError(self.env._('The channel account must match the store channel and company.'))

    @api.model_create_multi
    def create(self, vals_list):
        self.check_access("create")
        defaults = self.default_get(["company_id", *_DEFAULT_PRODUCT_CODES])
        store_ids = []
        with self.env.cr.savepoint():
            for original_vals in vals_list:
                vals = dict(original_vals)
                company = self.env["res.company"].browse(vals.get("company_id", defaults.get("company_id")))
                if not self.env.user.tz and "default_shop_tz" not in self.env.context and "shop_tz" not in vals:
                    vals["shop_tz"] = company.partner_id.tz or "UTC"
                codes = self._omni_ensure_default_products(vals, defaults, company)
                # Make this store available to the next row of the same batch.
                store = super().create([vals])
                store_ids.append(store.id)
                if codes:
                    store.with_company(store.company_id)._omni_alert_default_products(codes)
        return self.browse(store_ids)

    def _omni_ensure_default_products(self, vals, defaults, company):
        created_codes = []
        if not company:
            return created_codes

        missing = [
            (field, code) for field, code in _DEFAULT_PRODUCT_CODES.items()
            if not vals.get(field, defaults.get(field))
        ]
        if not missing:
            return created_codes

        # sudo: provision company-scoped default service products/taxes even if store manager lacks product/tax ACLs.
        products = self.env["product.product"].sudo().with_company(company).with_context(active_test=True)
        # sudo: read company's default sale tax scoped via with_company(company).
        tax = company.sudo().with_company(company).account_sale_tax_id
        # sudo: inspect active stores in the same company to reuse existing default products.
        active_stores = self.sudo().with_company(company).search([
            ("company_id", "=", company.id),
            ("state", "=", "active"),
        ], order="id")
        products_by_code = {
            prod.default_code: prod for prod in products.search([
                ("company_id", "=", company.id),
                ("default_code", "in", [code for _, code in missing]),
            ])
        }
        for field, code in missing:
            product = next(
                (
                    s[field] for s in active_stores
                    if s[field] and s[field].active and s[field].company_id.id in (company.id, False)
                ),
                products.browse(),
            )
            if not product:
                product = products_by_code.get(code) or products.browse()
            if not product:
                try:
                    with self.env.cr.savepoint():
                        product = products.create({
                            "name": code,
                            "default_code": code,
                            "company_id": company.id,
                            "type": "service",
                            "active": True,
                            "sale_ok": True,
                            "purchase_ok": False,
                            "taxes_id": [Command.set(tax.ids)],
                        })
                        # The stored template code is computed from the new variant.
                        self.env.flush_all()
                except psycopg2.errors.UniqueViolation as ex:
                    if ex.diag.constraint_name == "product_template_omni_default_product_code_uniq":
                        raise UserError(self.env._(
                            "Default products for this company are being set up by another request right now. "
                            "Please try again."
                        )) from ex
                    raise
                created_codes.append(code)
            vals[field] = product.id
        return created_codes

    def _omni_alert_default_products(self, codes):
        self.ensure_one()
        # sudo: read company's default sale tax for the onboarding alert note, scoped to self.company_id.
        tax = self.company_id.sudo().with_company(self.company_id).account_sale_tax_id
        if tax:
            note = self.env._(
                "Created %(products)s with sales tax %(tax)s. Review their sales tax and revenue accounts.",
                products=", ".join(codes), tax=tax.name,
            )
        else:
            note = self.env._(
                "Created %(products)s without sales tax. Set the company's default sales tax "
                "(account_sale_tax_id) and review the sales taxes and revenue accounts on these products.",
                products=", ".join(codes),
            )
        self._omni_alert(
            summary=self.env._("Review default product tax & revenue account"),
            note=escape(note),
            key="omni_default_products_created",
        )

    def write(self, vals):
        if 'company_id' in vals:
            self.check_access('write')
            if any(store.company_id.id != vals['company_id'] for store in self):
                raise UserError(self.env._('The company of an existing store cannot be changed.'))
        return super().write(vals)

    def _reset_channel_account_authorization(self):
        """Connector hook to clear authorization derived from an account."""

    def action_omni_activate(self):
        """Activate the store. Restricted to Omnichannel Managers."""
        self.ensure_one()
        self.check_access("write")
        if not self.env.user.has_group("omni_core.group_omni_manager"):
            raise AccessError(self.env._("Only Omnichannel Managers can activate a store."))
        self.write({"state": "active"})

    def action_omni_deactivate(self):
        """Deactivate the store. Restricted to Omnichannel Managers."""
        self.ensure_one()
        self.check_access("write")
        if not self.env.user.has_group("omni_core.group_omni_manager"):
            raise AccessError(self.env._("Only Omnichannel Managers can deactivate a store."))
        self.write({"state": "inactive"})

    def _omni_get_lang(self):
        self.ensure_one()
        return self.lang_id or self._omni_default_lang()

    def _omni_default_lang(self):
        if self.env.user.lang:
            lang = self.env["res.lang"].search(
                [("code", "=", self.env.user.lang), ("active", "=", True)],
                limit=1,
            )
            if lang:
                return lang
        lang = self.env["res.lang"].search(
            [("code", "=", "en_US"), ("active", "=", True)],
            limit=1,
        )
        if lang:
            return lang
        return self.env["res.lang"].search([("active", "=", True)], limit=1)

    def _omni_adapter_class(self):
        self.ensure_one()
        raise OmniError(self.env._("No adapter configured for channel '%s'", self.channel))

    def _omni_get_adapter(self):
        self.ensure_one()
        adapter_cls = self._omni_adapter_class()  # pylint: disable=assignment-from-no-return
        return adapter_cls(self)  # pylint: disable=not-callable

    @api.private
    def _omni_alert_user(self, key: str):
        del key
        self.ensure_one()
        return self.alert_user_ids.filtered("active")[:1] or self.user_id.filtered("active") or self.env.user

    @api.private
    def _omni_alert(self, summary: str, note: str, key: str):
        self.ensure_one()
        self.check_access("read")
        # sudo: check open alert activities by key across alert assignees; read access on store is verified above.
        existing = self.env["mail.activity"].sudo().search([
            ("res_model", "=", self._name),
            ("res_id", "=", self.id),
            ("omni_alert_key", "=", key),
        ], limit=1)
        if existing:
            return None

        user = self._omni_alert_user(key)
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                # sudo: background sync/store setup may lack mail.activity write access on omni.store.
                act = self.sudo().activity_schedule(
                    act_type_xmlid="mail.mail_activity_data_warning",
                    summary=summary,
                    note=note,
                    user_id=user.id,
                    omni_alert_key=key,
                )
                self.env.flush_all()
                return act
        except psycopg2.errors.UniqueViolation as ex:
            if ex.diag.constraint_name == "mail_activity_omni_unique_alert_key":
                return None
            raise

    @api.private
    def _omni_close_alert(self, key: str, feedback=None):
        """Close any open alert activity for this store matching ``key``."""
        self.ensure_one()
        self.check_access("read")
        # sudo: close open alert activity created by _omni_alert; read access on store is verified above.
        activities = self.env["mail.activity"].sudo().search([
            ("res_model", "=", self._name),
            ("res_id", "=", self.id),
            ("omni_alert_key", "=", key),
        ])
        if activities:
            activities.action_feedback(feedback=feedback)

    @api.model
    def _omni_cron_commit_progress(self, processed=1, *, remaining=0):
        """Commit cron progress when invoked by ir.cron; no-op on direct test calls."""
        if not self.env.context.get("cron_id"):
            return True
        return bool(self.env["ir.cron"]._commit_progress(processed, remaining=remaining))

    def _omni_sort_stores_by_last_cron(self, sync_states):
        """Order stores: never-run first, then oldest ``last_cron_at``, tie-break by id."""
        last_by_store = {state.store_id.id: state.last_cron_at for state in sync_states if state.last_cron_at}
        return self.sorted(key=lambda store: (
            store.id in last_by_store, last_by_store.get(store.id) or fields.Datetime.to_datetime('1970-01-01'),
            store.id))

    def _omni_stamp_sync_state_cron(self, state):
        """Stamp ``last_cron_at`` unless the sync-state row is locked or changed concurrently."""
        # Flush earlier work before handling errors from the stamp itself.
        stamp = self.env.cr.savepoint()
        try:
            with stamp:
                self.env.cr.execute(
                    SQL("SELECT id FROM %s WHERE id = %s FOR UPDATE NOWAIT", SQL.identifier(state._table), state.id)
                )
                state.last_cron_at = fields.Datetime.now()
        except (psycopg2.errors.LockNotAvailable, psycopg2.errors.SerializationFailure):
            return False
        return True

    @api.private
    def _omni_adapter_settings(self) -> dict:
        self.ensure_one()
        self.check_access("read")
        return {}

    @api.private
    def _omni_checkpoint_fields(self) -> set[str]:
        return {"last_receive_orders_datetime", "last_order_sync_datetime"}

    @api.private
    def _omni_write_checkpoint(self, vals: dict):
        self.ensure_one()
        self.check_access("read")
        allowed = self._omni_checkpoint_fields()
        disallowed = set(vals.keys()) - allowed
        if disallowed:
            raise AccessError(
                self.env._("Cannot modify non-checkpoint field(s): %s", ", ".join(sorted(disallowed)))
            )
        # sudo: technical write limited to allowlisted checkpoint fields after caller validation.
        return self.sudo().write(vals)

    @api.model
    @api.private
    def _omni_is_sync_bot(self):
        """Allow the built-in sync user and the configured Shopee service account."""
        if self.env.uid == self.env.ref("omni_core.user_omni_sync").id:
            return True
        # sudo: read system parameter omni_core.shopee_sync_user_id (admin-only ir.config_parameter).
        shopee_uid = self.env["ir.config_parameter"].sudo().get_int("omni_core.shopee_sync_user_id")
        return shopee_uid == self.env.uid

    @api.model
    def _omni_cron_user_is_safe(self, scheduled_actions):
        """Reject superuser cron execution before any store lookup or queued work."""
        if self.env.su:
            _logger.error(
                "Scheduled Actions %s stopped: env.su=True (uid=%s). Assign user_id to a regular "
                "non-superuser with omni_core.group_omni_user, sales_team.group_sale_salesman and "
                "account.group_account_user, allowed companies and access to all relevant orders.",
                scheduled_actions, self.env.uid,
            )
            return False
        return True

    def _omni_reraise_if_transient(self, ex: Exception) -> None:
        if isinstance(ex, RetryableJobError):
            raise ex
        if isinstance(
            ex,
            (
                psycopg2.errors.SerializationFailure,
                psycopg2.errors.LockNotAvailable,
                psycopg2.errors.DeadlockDetected,
            ),
        ):
            raise ex
        if isinstance(ex, (requests.ConnectionError, requests.Timeout)):
            if self.env.context.get("job_uuid"):
                raise RetryableJobError(str(ex)) from ex
            raise ex

    def _omni_create_order_from_input(self, record):
        """Create or update sale.order from input record. Minimal stub for Task 2."""
        del record
        self.ensure_one()
        raise NotImplementedError

    def _omni_unwrap_order_data(self, order: dict) -> dict:
        """Extract unwrapped order dictionary from raw channel payload."""
        if isinstance(order, dict):
            data = order.get("data")
            if isinstance(data, dict):
                return data
        return order

    def _omni_create_input_record(self, order: dict):
        """Create or retrieve raw input record for this store and trigger processing."""
        self.ensure_one()
        name = str(order.get("id") or order.get("order_sn") or order.get("name") or order.get("code") or "")
        if not name:
            raise ValueError(
                self.env._(
                    "Order dictionary must contain an order identifier (e.g. 'id', 'order_sn', 'name', or 'code')"
                )
            )

        existing = self.env["omni.input.record"].search([
            ("store_id", "=", self.id),
            ("name", "=", name),
        ], limit=1)
        if existing:
            return existing

        raw_data = self._omni_unwrap_order_data(order)
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                record = self.env["omni.input.record"].create({
                    "store_id": self.id,
                    "name": name,
                    "raw_data": raw_data,
                    "update_required": True,
                })
                self.env.flush_all()
        except psycopg2.errors.UniqueViolation as ex:
            if ex.diag.constraint_name == "omni_input_record_store_name_uniq":
                msg = self.env._(
                    "Input record for store %(store)s and order %(name)s was created concurrently; "
                    "retry in a moment.",
                    store=self.name,
                    name=name,
                )
                if self.env.context.get("job_uuid"):
                    raise RetryableJobError(msg) from ex
                raise OmniError(msg) from ex
            raise

        record.process()
        return record

    def _omni_reference_conflict_message(self, model: str, reference: str, res_id: int) -> str:
        """Hook for channels to format the reference conflict error message."""
        del model, res_id
        return self.env._(
            "Product with SKU '%(reference)s' is already mapped to another external listing.",
            reference=reference,
        )

    def _omni_check_reference_conflict(self, model: str, reference: str, res_id: int) -> None:
        """Reject a product SKU mapped to a different Odoo variant on this store."""
        self.ensure_one()
        if model != "product.product" or not reference or not str(reference).strip():
            return
        # sudo: check all mappings on this store regardless of record rules to prevent duplicate SKU binding.
        if self.env["omni.external.mapping"].sudo().search_count([
            ("store_id", "=", self.id),
            ("res_model", "=", model),
            ("reference", "=", reference),
            ("res_id", "!=", res_id),
        ], limit=1):
            raise OmniProductNotFound(self._omni_reference_conflict_message(model, reference, res_id))

    def _omni_find_product(self, code: str, sku: str | None = None):
        """Find product by external code mapping, or match uniquely by SKU and create mapping."""
        self.ensure_one()
        product = self.env["product.product"]._omni_from_external(self, code)
        if product:
            return product

        product = self._omni_find_product_by_sku(sku)
        if product:
            product._omni_create_mapping(self, code=code, reference=sku)
        return product

    def _omni_find_product_lookup(self, code: str, sku: str | None = None):
        """Resolve a mapped code or a unique SKU without binding the code to the product."""
        self.ensure_one()
        return self.env["product.product"]._omni_from_external(self, code) or self._omni_find_product_by_sku(sku)

    def _omni_find_product_by_sku(self, sku):
        if sku and str(sku).strip():
            products = self.env["product.product"].search([
                ("default_code", "=", sku),
                ("company_id", "in", [self.company_id.id, False]),
            ], limit=2)  # Two matches already make the SKU ambiguous.
            if len(products) == 1:
                return products
        return None
