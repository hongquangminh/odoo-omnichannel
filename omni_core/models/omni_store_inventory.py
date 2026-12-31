# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,consider-merging-classes-inherited
# pylint: disable=too-many-locals
"""Omnichannel store inventory export, location mappings, and the one-minute dispatcher."""
from collections import defaultdict
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

INVENTORY_BATCH_SIZE = 50
INVENTORY_INGEST_BATCH_SIZE = 5000
INVENTORY_DISPATCH_CURSOR_PARAM = "omni_core.inventory_dispatch_last_store_id"
INVENTORY_MIN_BUDGET = 30.0
INVENTORY_LATE_MINUTES = 5
INVENTORY_BACKOFF_MAX_MINUTES = 15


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
                    # sudo: ir.cron is admin-only; toggle the store's owned inventory cron after store write access.
                    store.inventory_cron_id.sudo().write({"active": bool(inventory_export_enabled)})
            if inventory_export_enabled:
                # Re-enabling export only schedules a full sync; the dispatcher does the sending.
                self.write({"inventory_full_sync_requested_at": self._omni_inventory_now()})
        if "name" in vals:
            for store in self:
                if store.inventory_cron_id:
                    # sudo: ir.cron is admin-only; keep the store's owned cron name in sync.
                    store.inventory_cron_id.sudo().write({
                        "name": store._omni_get_inventory_cron_name()
                    })
        return res

    def unlink(self):
        # sudo: ir.cron is admin-only; remove the store's owned inventory cron on store deletion.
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
        # sudo: ir.cron is admin-only; create the store's owned inventory export cron.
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
        """Hourly per-store entrypoint: only asks for a full sync, the dispatcher pushes it."""
        self.ensure_one()
        if not self.inventory_export_enabled:
            return False
        self.write({"inventory_full_sync_requested_at": self._omni_inventory_now()})
        return True

    def action_omni_export_inventory(self):
        """Manual trigger that only queues a full sync for the one-minute dispatcher."""
        self.ensure_one()
        self.check_access('write')
        if not self._omni_inventory_eligible():
            raise UserError(self.env._(
                "Inventory export cannot start: the store must be active, have inventory export "
                "enabled and at least one external location mapped to a stock location."
            ))
        self.write({"inventory_full_sync_requested_at": self._omni_inventory_now()})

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
                "WHERE id <= %s ORDER BY id LIMIT %s",
                (max_id, INVENTORY_INGEST_BATCH_SIZE),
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
        stores = stores.filtered(lambda store: affected_by_company.get(store.company_id.id))
        if not stores:
            return
        affected_by_store = {store.id: affected_by_company[store.company_id.id] for store in stores}
        product_ids = set().union(*affected_by_store.values())
        mappings = self.env["omni.external.mapping"].search_read([
            ("store_id", "in", stores.ids),
            ("res_model", "=", "product.product"),
            ("res_id", "in", sorted(product_ids)),
        ], ["store_id", "res_id"], load="")
        mapped_by_store = defaultdict(set)
        for mapping in mappings:
            store_id = mapping["store_id"]
            product_id = mapping["res_id"]
            if product_id in affected_by_store[store_id]:
                mapped_by_store[store_id].add(product_id)

        for store in stores:
            mapped_ids = mapped_by_store.get(store.id)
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
                (store_id, product_id, priority, first_seen, pending_since, next_attempt_at,
                 bom_changed, revision, attempts)
            SELECT d.store_id, d.product_id, 'change', d.first_seen, d.pending_since, %s, d.bom_changed, 0, 0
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
                next_attempt_at = GREATEST(omni_inventory_queue.next_attempt_at, EXCLUDED.next_attempt_at),
                bom_changed = COALESCE(omni_inventory_queue.bom_changed, FALSE) OR EXCLUDED.bom_changed,
                revision = COALESCE(omni_inventory_queue.revision, 0) + 1,
                done_codes = NULL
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
        self.env.flush_all()
        now = self._omni_inventory_now()
        for store in stores:
            requested_at = store.inventory_full_sync_requested_at
            if not requested_at:
                continue
            self.env.cr.execute(
                """
                INSERT INTO omni_inventory_queue
                    (store_id, product_id, priority, first_seen, pending_since,
                     next_attempt_at, bom_changed, revision, attempts)
                SELECT DISTINCT %s, p.id, 'full', %s, %s, %s, FALSE, 0, 0
                FROM omni_external_mapping m
                JOIN product_product p ON p.id = m.res_id
                WHERE m.res_model = 'product.product'
                  AND m.store_id = %s
                  AND p.active = TRUE
                ON CONFLICT (store_id, product_id) DO UPDATE SET
                    revision = COALESCE(omni_inventory_queue.revision, 0) + 1,
                    done_codes = NULL
                """,
                (store.id, requested_at, requested_at, now, store.id),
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
        location_model = self.env["omni.store.location"]
        items = [
            (str(item.get("id") or item.get("external_location_id") or ""), item)
            for item in (locations_data or [])
        ]
        loc_ids = [loc_id for loc_id, _ in items if loc_id]
        existing_by_ext = {}
        if loc_ids:
            for loc in location_model.search([
                ("store_id", "=", self.id),
                ("external_location_id", "in", loc_ids),
            ]):
                existing_by_ext.setdefault(loc.external_location_id, loc)
        created_locations = location_model
        for loc_id, item in items:
            if not loc_id:
                continue
            loc_name = str(item.get("name") or loc_id)
            existing = existing_by_ext.get(loc_id)
            if existing:
                existing.write({"name": loc_name})
                created_locations |= existing
            else:
                new_loc = location_model.create({
                    "store_id": self.id,
                    "external_location_id": loc_id,
                    "name": loc_name,
                })
                existing_by_ext[loc_id] = new_loc
                created_locations |= new_loc
        return created_locations
