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
    inventory_full_sync_requested_at = fields.Datetime(
        string="Full Inventory Sync Requested At",
        readonly=True,
        copy=False,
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

    @api.private
    def _omni_inventory_eligible(self) -> bool:
        """Whether this store takes part in inventory dispatch at all."""
        self.ensure_one()
        return bool(
            self.is_active
            and self.inventory_export_enabled
            and self.location_ids.filtered("location_ids")
        )

    @api.model
    def _omni_inventory_now(self):
        """Current time used by the dispatcher; tests patch it to drive the clock."""
        return fields.Datetime.now()

    @api.model
    def _omni_inventory_ingest(self):
        """Move every logged change into the per-store queue, then drop exactly the rows read."""
        # Everything below is written with raw SQL, so push any pending ORM value to the database
        # first: otherwise a later flush would silently overwrite those statements.
        self.env["omni.store"].flush_model(["inventory_full_sync_requested_at"])
        self.env["omni.inventory.change"].flush_model()
        self.env["omni.inventory.queue"].flush_model()
        # Read the high-water mark first, then only the rows up to it: a row whose small id was
        # committed after this read is never returned, so it also never gets deleted here.
        self.env.cr.execute("SELECT COALESCE(MAX(id), 0) FROM omni_inventory_change")
        max_id = self.env.cr.fetchone()[0]
        rows = []
        if max_id:
            self.env.cr.execute(
                "SELECT id, product_id, bom_changed, logged_at FROM omni_inventory_change "
                "WHERE id <= %s ORDER BY id",
                (max_id,),
            )
            rows = self.env.cr.fetchall()

        logged_at_by_product = {}
        pending_by_product = {}
        bom_changed_ids = set()
        for _row_id, product_id, bom_changed, logged_at in rows:
            previous = logged_at_by_product.get(product_id)
            if previous is None or logged_at < previous:
                logged_at_by_product[product_id] = logged_at
            newest = pending_by_product.get(product_id)
            if newest is None or logged_at > newest:
                pending_by_product[product_id] = logged_at
            if bom_changed:
                bom_changed_ids.add(product_id)

        eligible_stores = self.search([
            ("state", "=", "active"),
            ("inventory_cron_id.active", "=", True),
            ("location_ids.location_ids", "!=", False),
        ]).filtered(lambda store: store._omni_inventory_eligible())
        if logged_at_by_product:
            products = self.env["product.product"].browse(sorted(logged_at_by_product))
            # An expanded product (a parent kit in omni_mrp) has no log row of its own, so it takes
            # the oldest change of the batch as first_seen and the newest as pending_since.
            batch_first_seen = min(logged_at_by_product.values())
            batch_pending_since = max(pending_by_product.values())
            affected_by_company = {}
            for company in eligible_stores.company_id:
                company_env = self.env(context=dict(
                    self.env.context,
                    allowed_company_ids=[company.id],
                    company_id=company.id,
                ))
                affected = company_env["product.product"].browse(products.ids)._omni_inventory_affected_products()
                affected_by_company[company.id] = set(affected.ids) | set(products.ids)

            self._omni_inventory_upsert_changes(eligible_stores, {
                "logged_at_by_product": logged_at_by_product,
                "pending_by_product": pending_by_product,
                "batch_times": (batch_first_seen, batch_pending_since),
                "bom_changed_ids": bom_changed_ids,
                "affected_by_company": affected_by_company,
            })

        # The full sync request is independent of the change log and must be queued even when
        # no stock changed since the last run.
        self._omni_inventory_queue_full_syncs(eligible_stores)

        if rows:
            self.env.cr.execute(
                "DELETE FROM omni_inventory_change WHERE id IN %s",
                (tuple(row[0] for row in rows),),
            )
        self.env["omni.inventory.change"].invalidate_model(flush=False)
        self.env["omni.inventory.queue"].invalidate_model(flush=False)
        self.env["omni.store"].invalidate_model(["inventory_full_sync_requested_at"], flush=False)

    @api.private
    def _omni_inventory_upsert_changes(self, stores, batch):
        """Queue each store's mapped share of the affected products, promoting rows already waiting."""
        batch_first_seen, batch_pending_since = batch["batch_times"]
        logged_at_by_product = batch["logged_at_by_product"]
        pending_by_product = batch["pending_by_product"]
        bom_changed_ids = batch["bom_changed_ids"]
        affected_by_company = batch["affected_by_company"]
        mapping_model = self.env["omni.external.mapping"]
        for store in stores:
            product_ids = affected_by_company.get(store.company_id.id)
            if not product_ids:
                continue
            mapped_ids = mapping_model.search([
                ("store_id", "=", store.id),
                ("res_model", "=", "product.product"),
                ("res_id", "in", sorted(product_ids)),
            ]).mapped("res_id")
            if not mapped_ids:
                continue
            self._omni_inventory_queue_rows(
                store,
                mapped_ids,
                {
                    product_id: (
                        logged_at_by_product.get(product_id, batch_first_seen),
                        pending_by_product.get(product_id, batch_pending_since),
                    )
                    for product_id in mapped_ids
                },
                bom_changed_ids,
            )

    @api.private
    def _omni_inventory_queue_rows(self, store, product_ids, times_by_product, bom_changed_ids):
        """Upsert change rows for one store with the first_seen / pending_since rules of spec 4.2."""
        now = self._omni_inventory_now()
        rows = [
            (
                store.id,
                product_id,
                times_by_product[product_id][0],
                times_by_product[product_id][1],
                product_id in bom_changed_ids,
            )
            for product_id in sorted(set(product_ids))
        ]
        self.env.cr.execute(
            """
            INSERT INTO omni_inventory_queue
                (store_id, product_id, priority, first_seen, pending_since, next_attempt_at, bom_changed)
            SELECT d.store_id, d.product_id, 'change', d.first_seen, d.pending_since, %s, d.bom_changed
            FROM unnest(%s::int[], %s::int[], %s::timestamp[], %s::timestamp[], %s::boolean[])
                 AS d(store_id, product_id, first_seen, pending_since, bom_changed)
            ON CONFLICT (store_id, product_id) DO UPDATE SET
                first_seen = CASE
                    WHEN omni_inventory_queue.priority = 'change'
                    THEN LEAST(omni_inventory_queue.first_seen, EXCLUDED.first_seen)
                    ELSE EXCLUDED.first_seen
                END,
                pending_since = GREATEST(omni_inventory_queue.pending_since, EXCLUDED.pending_since),
                priority = 'change',
                next_attempt_at = EXCLUDED.next_attempt_at,
                bom_changed = omni_inventory_queue.bom_changed OR EXCLUDED.bom_changed
            """,
            (
                now,
                [row[0] for row in rows],
                [row[1] for row in rows],
                [row[2] for row in rows],
                [row[3] for row in rows],
                [row[4] for row in rows],
            ),
        )

    @api.private
    def _omni_inventory_queue_full_syncs(self, stores):
        """Turn a pending full sync request into low-priority rows for every mapped product."""
        mapping_model = self.env["omni.external.mapping"]
        for store in stores:
            requested_at = store.inventory_full_sync_requested_at
            if not requested_at:
                continue
            mapped_ids = sorted(set(mapping_model.search([
                ("store_id", "=", store.id),
                ("res_model", "=", "product.product"),
            ]).mapped("res_id")))
            if mapped_ids:
                self.env.cr.execute(
                    """
                    INSERT INTO omni_inventory_queue
                        (store_id, product_id, priority, first_seen, pending_since, next_attempt_at, bom_changed)
                    SELECT %s, d.product_id, 'full', %s, %s, %s, FALSE
                    FROM unnest(%s::int[]) AS d(product_id)
                    ON CONFLICT (store_id, product_id) DO NOTHING
                    """,
                    (store.id, requested_at, requested_at, self._omni_inventory_now(), mapped_ids),
                )
            # Clear the request only if nobody asked again while this run was reading it.
            self.env.cr.execute(
                "UPDATE omni_store SET inventory_full_sync_requested_at = NULL "
                "WHERE id = %s AND inventory_full_sync_requested_at = %s",
                (store.id, requested_at),
            )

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
                lambda p: p._omni_is_inventory_tracked() and bool(p._omni_to_external(self))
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
                lambda p: p.exists() and p._omni_is_inventory_tracked()
            )
            g = "all"
        else:
            products = self.env["product.product"].browse(product_ids).filtered(
                lambda p: p.exists() and p._omni_is_inventory_tracked() and bool(p._omni_to_external(self))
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
        if not product.exists() or not product._omni_is_inventory_tracked() or not product._omni_to_external(self):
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
            if not code or not product._omni_is_inventory_tracked():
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
