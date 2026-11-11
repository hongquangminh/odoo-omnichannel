# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
# pylint: disable=too-many-locals,too-many-branches,consider-merging-classes-inherited
"""Omnichannel store inventory export, location mappings, and cron lifecycle."""
import hashlib
import logging

from odoo import api, fields, models
from odoo.exceptions import AccessError

from ..exceptions import OmniError

_logger = logging.getLogger(__name__)


class OmniStore(models.Model):
    """Extend omni.store with inventory synchronization, location mappings, and jobs."""

    _inherit = "omni.store"

    location_ids = fields.One2many(
        "omni.store.location",
        "store_id",
        string="Locations",
    )
    inventory_cron_id = fields.Many2one(
        "ir.cron",
        readonly=True,
        copy=False,
        ondelete="restrict",
    )
    inventory_export_enabled = fields.Boolean(
        string="Inventory Export Enabled",
        related="inventory_cron_id.active",
        readonly=False,
    )
    inventory_qty_field = fields.Selection(
        selection=[
            ("free_qty", "Free Quantity"),
            ("qty_available", "On Hand Quantity"),
            ("virtual_available", "Forecasted Quantity"),
        ],
        string="Inventory Quantity Field",
        default="free_qty",
        required=True,
    )

    @api.model_create_multi
    def create(self, vals_list):
        if "default_inventory_cron_id" in self.env.context:
            raise AccessError(self.env._("Field 'inventory_cron_id' cannot be set via context defaults."))
        export_enabled_flags = []
        for vals in vals_list:
            if "inventory_cron_id" in vals:
                raise AccessError(self.env._("Field 'inventory_cron_id' cannot be modified directly."))
            export_enabled_flags.append(vals.pop("inventory_export_enabled", None))
            vals["inventory_cron_id"] = False
        stores = super().create(vals_list)
        for store, enabled in zip(stores, export_enabled_flags):
            store._omni_create_inventory_cron(
                active=bool(enabled) if enabled is not None else False
            )
        return stores

    def write(self, vals):
        if "inventory_cron_id" in vals:
            raise AccessError(self.env._("Field 'inventory_cron_id' cannot be modified directly."))
        inventory_export_enabled = vals.pop("inventory_export_enabled", None)
        res = super().write(vals)
        if inventory_export_enabled is not None:
            for store in self:
                if not store.inventory_cron_id:
                    store._omni_create_inventory_cron(active=bool(inventory_export_enabled))
                else:
                    store.inventory_cron_id.sudo().write({"active": bool(inventory_export_enabled)})
        if "name" in vals:
            for store in self:
                if store.inventory_cron_id:
                    store.inventory_cron_id.sudo().write({
                        "name": store._omni_get_inventory_cron_name()
                    })
        return res

    def unlink(self):
        crons = self.mapped("inventory_cron_id").sudo()
        res = super().unlink()
        crons.unlink()
        return res

    def _omni_get_inventory_cron_name(self) -> str:
        self.ensure_one()
        return f"Omnichannel Store {self.name}: Export Inventory"

    @api.private
    def _omni_link_inventory_cron(self, cron):
        self.ensure_one()
        self.check_access("write")
        models.Model.write(self, {"inventory_cron_id": cron.id})

    def _omni_create_inventory_cron(self, active=False):
        self.ensure_one()
        cron = self.env["ir.cron"].sudo().create({
            "name": self._omni_get_inventory_cron_name(),
            "model_id": self.env["ir.model"]._get_id("omni.store"),
            "interval_number": 1,
            "interval_type": "hours",
            "active": active,
            "code": f"model.browse({self.id})._omni_export_inventory_cron()",
            "user_id": self.env.ref("base.user_root").id,
        })
        self._omni_link_inventory_cron(cron)
        return cron

    def _omni_export_inventory_cron(self):
        """Entrypoint for scheduled inventory export run."""
        self.ensure_one()
        if not self.inventory_export_enabled:
            return False
        self._omni_export_inventory(products=None)
        return True

    def action_omni_export_inventory(self):
        """Manual trigger to export inventory for all mapped storable products."""
        self.ensure_one()
        self.check_access('write')
        self._omni_export_inventory(products=None)

    def action_omni_import_locations(self):
        """Fetch stock locations from external channel and synchronize omni.store.location records."""
        self.ensure_one()
        self.check_access('write')
        adapter = self._omni_get_adapter()
        locations_data = adapter.get_locations()
        created_locations = self.env["omni.store.location"]
        for item in locations_data or []:
            loc_id = str(item.get("id") or item.get("external_location_id") or "")
            if not loc_id:
                continue
            loc_name = str(item.get("name") or loc_id)
            existing = self.env["omni.store.location"].search([
                ("store_id", "=", self.id),
                ("external_location_id", "=", loc_id),
            ], limit=1)
            if existing:
                existing.write({"name": loc_name})
                created_locations |= existing
            else:
                created_locations |= self.env["omni.store.location"].create({
                    "store_id": self.id,
                    "external_location_id": loc_id,
                    "name": loc_name,
                })
        return created_locations

    def _omni_export_inventory(self, products=None):
        """Enqueue parent inventory export job for all mapped storable products or a given recordset."""
        self.ensure_one()
        store_locs = self.location_ids.filtered(lambda loc: loc.location_ids)
        if not store_locs:
            raise OmniError(
                self.env._("No stock locations mapped for store '%(store)s'.", store=self.name)
            )

        if products is not None:
            storable_mapped = products.filtered(
                lambda p: p.is_storable and bool(p._omni_to_external(self))
            )
            if not storable_mapped:
                return None
            sorted_ids = sorted(storable_mapped.ids)
            g = hashlib.sha1(",".join(str(i) for i in sorted_ids).encode()).hexdigest()
            identity_key = f"omni-export-inventory-{self.id}-{g}"
            product_ids = sorted_ids
        else:
            identity_key = f"omni-export-inventory-{self.id}"
            product_ids = None

        self.with_company(self.company_id).with_delay(
            channel=f"root.{self.channel}",
            identity_key=identity_key,
        )._omni_export_inventory_job(product_ids=product_ids)
        return None

    def _omni_export_inventory_job(self, product_ids: list[int] | None = None):
        """Process parent export job by resolving products and dispatching 50-item chunk sub-jobs."""
        self.ensure_one()
        store_locs = self.location_ids.filtered(lambda loc: loc.location_ids)
        if not store_locs:
            raise OmniError(
                self.env._("No stock locations mapped for store '%(store)s'.", store=self.name)
            )

        if product_ids is None:
            mappings = self.env["omni.external.mapping"].search([
                ("store_id", "=", self.id),
                ("res_model", "=", "product.product"),
            ])
            products = self.env["product.product"].browse(mappings.mapped("res_id")).filtered(
                lambda p: p.exists() and p.is_storable
            )
            g = "all"
        else:
            products = self.env["product.product"].browse(product_ids).filtered(
                lambda p: p.exists() and p.is_storable and bool(p._omni_to_external(self))
            )
            sorted_ids = sorted(products.ids)
            g = hashlib.sha1(",".join(str(i) for i in sorted_ids).encode()).hexdigest()

        if not products:
            return

        products_list = list(products)
        chunks = [products_list[i:i + 50] for i in range(0, len(products_list), 50)]
        for n, chunk in enumerate(chunks):
            chunk_ids = [p.id for p in chunk]
            self.with_company(self.company_id).with_delay(
                channel=f"root.{self.channel}",
                identity_key=f"omni-export-inventory-{self.id}-{g}-chunk-{n}",
            )._omni_export_inventory_chunk_job(chunk_ids)

    def _omni_export_inventory_chunk_job(self, product_ids: list[int]):
        """Background sub-job executing inventory export for a single chunk of products."""
        self.ensure_one()
        products = self.env["product.product"].browse(product_ids)
        self._omni_export_inventory_chunk(products, is_retry=False)

    def _omni_export_inventory_retry_job(self, product_id: int):
        """Isolated retry job for a single product that failed during batch export."""
        self.ensure_one()
        product = self.env["product.product"].browse(product_id)
        if not product.exists() or not product.is_storable or not product._omni_to_external(self):
            return
        self._omni_export_inventory_chunk(product, is_retry=True)

    def _omni_export_inventory_chunk(self, products, is_retry=False):
        """Build inventory payload and invoke adapter export_inventory, splitting per-code errors."""
        self.ensure_one()
        store_locs = self.location_ids.filtered(lambda loc: loc.location_ids)
        if not store_locs:
            raise OmniError(
                self.env._("No stock locations mapped for store '%(store)s'.", store=self.name)
            )

        qty_field = self.inventory_qty_field or "free_qty"
        data = {}
        for product in products:
            code = product._omni_to_external(self)
            if not code or not product.is_storable:
                continue
            loc_data = []
            for loc in store_locs:
                qty = product.with_context(location=loc.location_ids.ids)[qty_field]
                loc_data.append({
                    "qty": float(qty),
                    "external_location_id": loc.external_location_id,
                })
            data[code] = loc_data

        if not data:
            return

        adapter = self._omni_get_adapter()
        try:
            results = adapter.export_inventory(data)
        except Exception as ex:
            self._omni_reraise_if_transient(ex)
            raise

        if not results:
            return

        for item in results:
            if isinstance(item, (list, tuple)):
                if len(item) == 2:
                    code, err = item[0], item[1]
                elif len(item) >= 3:
                    code, success, err = item[0], item[1], item[2]
                    if success and not err:
                        continue
                else:
                    code, err = item[0], "Export error"
            else:
                continue

            if is_retry:
                raise OmniError(
                    self.env._(
                        "Export inventory failed for external code %(code)s: %(err)s",
                        code=code,
                        err=err,
                    )
                )

            # Mã lỗi tách job riêng
            prod = self.env["product.product"]._omni_from_external(self, code)
            if prod:
                self.with_company(self.company_id).with_delay(
                    channel=f"root.{self.channel}",
                    identity_key=f"omni-export-inventory-{self.id}-{prod.id}",
                )._omni_export_inventory_retry_job(product_id=prod.id)
