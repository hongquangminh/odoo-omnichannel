# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,consider-merging-classes-inherited
"""Paged order import, resume date calculation, run guard, and cron management."""
from datetime import datetime, timedelta
import logging
from dateutil import parser
import psycopg2
import pytz

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command

from ..exceptions import OmniError

_logger = logging.getLogger(__name__)

RECEIVE_ORDERS_STALE_JOB_MINUTES = 30


class OmniStore(models.Model):
    """Extend omni.store with paged order import, cron lifecycle, and guards."""

    _inherit = "omni.store"

    receive_orders_cron_id = fields.Many2one(
        "ir.cron",
        readonly=True,
        copy=False,
        ondelete="restrict",
    )
    import_enabled = fields.Boolean(
        string="Import Orders Enabled",
        related="receive_orders_cron_id.active",
        readonly=False,
    )
    is_order_import_enabled = fields.Boolean(
        string="Order Import Enabled",
        compute="_compute_is_order_import_enabled",
    )
    import_run_ids = fields.One2many(
        "omni.import.run",
        "store_id",
        string="Import Runs",
    )
    import_run_count = fields.Integer(
        compute="_compute_import_run_count",
    )

    @api.depends("import_run_ids")
    def _compute_import_run_count(self):
        if not self.ids:
            self.import_run_count = 0
            return
        counts = dict(self.env["omni.import.run"]._read_group(
            [("store_id", "in", self.ids)], ["store_id"], ["__count"],
        ))
        for store in self:
            store.import_run_count = counts.get(store, 0)

    def action_view_import_runs(self):
        """Open the list/form view of import runs for this store."""
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id("omni_core.action_omni_import_run")
        action["domain"] = [("store_id", "=", self.id)]
        action["context"] = {"default_store_id": self.id}
        return action

    @api.depends("is_active", "import_enabled")
    def _compute_is_order_import_enabled(self):
        for store in self:
            store.is_order_import_enabled = bool(store.is_active and store.import_enabled)

    @api.model_create_multi
    def create(self, vals_list):
        if "default_receive_orders_cron_id" in self.env.context:
            raise AccessError(self.env._("Field 'receive_orders_cron_id' cannot be set via context defaults."))
        import_enabled_flags = []
        for vals in vals_list:
            if "receive_orders_cron_id" in vals:
                raise AccessError(self.env._("Field 'receive_orders_cron_id' cannot be modified directly."))
            import_enabled_flags.append(vals.pop("import_enabled", None))
            vals["receive_orders_cron_id"] = False
        stores = super().create(vals_list)
        for store, enabled in zip(stores, import_enabled_flags):
            store._omni_create_receive_orders_cron(
                active=bool(enabled) if enabled is not None else False
            )
        return stores

    def write(self, vals):
        if "receive_orders_cron_id" in vals:
            raise AccessError(self.env._("Field 'receive_orders_cron_id' cannot be modified directly."))
        import_enabled = vals.pop("import_enabled", None)
        res = super().write(vals)
        if import_enabled is not None:
            for store in self:
                if not store.receive_orders_cron_id:
                    store._omni_create_receive_orders_cron(active=bool(import_enabled))
                else:
                    # sudo: ir.cron is admin-only; toggle the store's owned order import cron.
                    store.receive_orders_cron_id.sudo().write({"active": bool(import_enabled)})
        if "name" in vals:
            for store in self:
                if store.receive_orders_cron_id:
                    # sudo: ir.cron is admin-only; keep the store's owned cron name in sync.
                    store.receive_orders_cron_id.sudo().write({
                        "name": store._omni_get_cron_name()
                    })
        return res

    def unlink(self):
        # sudo: ir.cron is admin-only; remove the store's owned order import cron on store deletion.
        crons = self.mapped("receive_orders_cron_id").sudo()
        res = super().unlink()
        crons.unlink()
        return res

    def _omni_get_cron_name(self) -> str:
        self.ensure_one()
        return f"Omnichannel Store {self.name}: Import Orders"

    @api.private
    def _omni_link_cron(self, cron):
        self.ensure_one()
        self.check_access("write")
        models.Model.write(self, {"receive_orders_cron_id": cron.id})

    def _omni_create_receive_orders_cron(self, active=False):
        self.ensure_one()
        # sudo: ir.cron is admin-only; create the store's owned order import cron.
        cron = self.env["ir.cron"].sudo().create({
            "name": self._omni_get_cron_name(),
            "model_id": self.env["ir.model"]._get_id("omni.store"),
            "interval_number": 5,
            "interval_type": "minutes",
            "active": active,
            "code": f"model.browse({self.id})._omni_receive_orders_start()",
            "user_id": self.env.ref("omni_core.user_omni_sync").id,
            # Odoo otherwise requires write access on the server action's model.
            "group_ids": [Command.set([self.env.ref("omni_core.group_omni_user").id])],
        })
        self._omni_link_cron(cron)
        return cron

    def _omni_receive_orders_run_in_progress(self) -> bool:
        """True while an import run of this store is queued or one of its pages is running."""
        self.ensure_one()
        first_key = f"omni-receive-orders-{self.id}"
        page_keys = f"omni-receive-orders-{self.id}-page-%"
        recent = fields.Datetime.now() - timedelta(minutes=RECEIVE_ORDERS_STALE_JOB_MINUTES)
        # sudo: queue.job is admin-only; check whether an import job is already in flight for this store.
        return bool(self.env["queue.job"].sudo().search_count([
            "|",
            ("identity_key", "=", first_key),
            ("identity_key", "=like", page_keys),
            "|",
            ("state", "in", ("wait_dependencies", "pending", "enqueued")),
            "&",
            ("state", "=", "started"),
            ("date_started", ">=", recent),
        ], limit=1))

    def _omni_receive_orders_start(self, *, sync_user=None):
        """Start a scheduled or manual import run."""
        self.ensure_one()
        if not self.is_order_import_enabled:
            return False
        if self._omni_receive_orders_run_in_progress():
            return True
        run = self._omni_import_open_run(triggered_by_id=self.env.uid if sync_user else False)
        if not run:
            return True
        if sync_user:
            run = run.with_user(sync_user)
        job = run.with_company(self.company_id).with_delay(
            channel=f"root.{self.channel}",
            identity_key=f"omni-receive-orders-{self.id}",
        )._omni_import_run_page(1)
        return job.db_record() if hasattr(job, "db_record") else job

    @api.private
    def _omni_import_open_run(self, *, triggered_by_id=False):
        """Open a new import run, superseding any currently running runs."""
        self.ensure_one()
        self.sudo(False).check_access("read")
        # 1. Lock store row to serialize simultaneous starts
        self.env.cr.execute(
            "SELECT id FROM omni_store WHERE id=%s FOR UPDATE",
            (self.id,),
            log_exceptions=False,
        )
        self.env.cr.execute(
            "UPDATE omni_store SET write_date = now() WHERE id=%s",
            (self.id,),
            log_exceptions=False,
        )

        # Re-check after the store lock so a concurrent starter cannot supersede a live job.
        if self._omni_receive_orders_run_in_progress():
            return False

        # sudo: omni.import.run is read-only for users; technical write to create/close store runs.
        run_model = self.env["omni.import.run"].sudo()
        running_runs = run_model.search([
            ("store_id", "=", self.id),
            ("state", "=", "running"),
        ])
        if running_runs:
            # 2. Lock running runs with FOR UPDATE NOWAIT
            try:
                with self.env.cr.savepoint():
                    self.env.cr.execute(
                        "SELECT id FROM omni_import_run WHERE id IN %s FOR UPDATE NOWAIT",
                        (tuple(running_runs.ids),),
                        log_exceptions=False,
                    )
            except psycopg2.errors.LockNotAvailable:
                # A running run is locked by an active page job; do NOT supersede it.
                return False

            # Supersede unlocked running runs through the checked end-of-run helper
            for old_run in running_runs:
                old_run._omni_import_run_stop("superseded")

        # 3. Re-check under lock that no running run remains
        remaining_count = run_model.search_count([
            ("store_id", "=", self.id),
            ("state", "=", "running"),
        ])
        if remaining_count:
            return False

        now = fields.Datetime.now()
        run = run_model.create({
            "store_id": self.id,
            "triggered_by_id": triggered_by_id,
            "state": "running",
            "seq": 1,
            "cursor": False,
            "started_at": now,
            "orders_seen": 0,
        })
        first_cursor = self._omni_import_first_cursor(run)
        if first_cursor:
            run.write({"cursor": first_cursor})
        return run.with_env(self.env)

    def _omni_import_first_cursor(self, run) -> str | bool:
        """Hook for channels to determine initial cursor. Core returns False."""
        del run
        self.ensure_one()
        return False

    def _omni_import_cursor_moved(self, old, new) -> bool:
        """Hook to determine if the cursor has progressed. Core default: new != old."""
        self.ensure_one()
        return bool(new != old)

    def _omni_import_resume_after(self, run, adapter) -> datetime | None:
        """Compute resume date for the store after a successful run, or None if no forward progress."""
        self.ensure_one()
        current = self.last_receive_orders_datetime
        if run.newest_change:
            cand_dt = run.newest_change - timedelta(seconds=1)
            if not current or cand_dt > current:
                return cand_dt

        run_end = adapter.run_end_datetime()
        if isinstance(run_end, datetime):
            end_dt = self._omni_parse_datetime(run_end)
            if end_dt:
                end_dt = end_dt - timedelta(seconds=1)
                if not current or end_dt > current:
                    return end_dt

        return None

    def _omni_filter_received_orders(self, orders: list[dict]) -> list[dict]:
        """Hook for channels to filter incoming orders. Core returns all."""
        self.ensure_one()
        return orders

    def _omni_is_importable_status(self, status: str) -> bool:
        """Hook for channels to determine if status is importable."""
        del status
        self.ensure_one()
        return True

    def _omni_parse_datetime(self, val) -> datetime | None:
        """Parse string, numeric timestamp, or datetime to naive UTC datetime."""
        if not val:
            return None
        if isinstance(val, (int, float)):
            return datetime.fromtimestamp(val, tz=pytz.utc).replace(tzinfo=None)
        if isinstance(val, str):
            try:
                val = parser.isoparse(val)
            except (ValueError, TypeError):
                val = parser.parse(val)
        if isinstance(val, datetime):
            if val.tzinfo:
                val = val.astimezone(pytz.utc).replace(tzinfo=None)
            return val
        return None

    def _omni_extract_order_updated_at(self, order: dict):
        if not isinstance(order, dict):
            return None
        return order.get("updated_at") or order.get("update_time")

    def action_omni_import_orders_now(self):
        """Queue an asynchronous order import run for this store."""
        self.ensure_one()
        self.check_access("read")
        if not self.env.su and not self.env.user.has_group("omni_core.group_omni_user"):
            raise AccessError(self.env._("Only Omnichannel users can start a manual order import."))
        # Cron configuration is private to administrators.
        sync_user = self.receive_orders_cron_id.sudo().user_id
        if not sync_user:
            raise UserError(
                self.env._('Store "%s": configure a synchronization user on the order import scheduled action.',
                           self.name)
            )
        if not self.is_order_import_enabled:
            raise UserError(
                self.env._('Order import is not enabled for store "%s".', self.name)
            )
        # Do not carry caller-supplied context into the sync user's jobs.
        store = self.with_context({}, allowed_company_ids=[self.company_id.id])
        job = store._omni_receive_orders_start(sync_user=sync_user)
        if job is True:
            raise UserError(
                self.env._('Store "%s": an order import is already running in the background; wait for it to '
                           'finish.', self.name)
            )
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": self.env._('Import Orders Now'),
                "message": self.env._('Order import queued for store "%s".', self.name),
                "type": "success",
                "sticky": False,
            },
        }

    def _omni_import_order(self, code: str, raise_error=False):
        """Import a single order by external code."""
        self.ensure_one()
        store = self.with_company(self.company_id)
        adapter = store._omni_get_adapter()
        order = adapter.receive_order(code)
        if not order:
            if raise_error:
                raise OmniError(
                    store.env._(
                        "Order '%(code)s' not found on channel %(channel)s",
                        code=code,
                        channel=store.channel,
                    )
                )
            return self.env["omni.input.record"]

        filtered = store._omni_filter_received_orders([order])
        if not filtered:
            return self.env["omni.input.record"]

        return store._omni_create_input_record(filtered[0])

    def _omni_import_order_if_eligible(
        self, code: str, status: str, date_order: datetime | None = None
    ):
        """Return (outcome, input record, reason), enqueueing eligible imports."""
        self.ensure_one()
        existing = self.env["omni.input.record"].search([
            ("store_id", "=", self.id),
            ("name", "=", str(code)),
        ], limit=1)
        if existing:
            return "existing", existing, ""

        if not self.is_order_import_enabled:
            return "rejected", self.env["omni.input.record"], "import_disabled"

        if not self._omni_is_importable_status(status):
            return "rejected", self.env["omni.input.record"], "status_not_importable"

        if date_order and self.orders_cut_off_datetime:
            order_dt = self._omni_parse_datetime(date_order)
            if order_dt and order_dt < self.orders_cut_off_datetime:
                return "rejected", self.env["omni.input.record"], "before_cut_off"

        self.with_company(self.company_id).with_delay(
            channel=f"root.{self.channel}",
            identity_key=f"omni-import-order-{self.id}-{code}",
        )._omni_import_order(code)
        return "queued", self.env["omni.input.record"], ""
