# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,too-many-locals,consider-merging-classes-inherited
"""Paged order import, resume date calculation, run guard, and cron management."""
from datetime import datetime, timedelta
import logging
from dateutil import parser
import pytz

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from ..exceptions import OmniError

_logger = logging.getLogger(__name__)

RECEIVE_ORDERS_MAX_PAGES = 10_000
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
                    store.receive_orders_cron_id.sudo().write({"active": bool(import_enabled)})
        if "name" in vals:
            for store in self:
                if store.receive_orders_cron_id:
                    store.receive_orders_cron_id.sudo().write({
                        "name": store._omni_get_cron_name()
                    })
        return res

    def unlink(self):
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
        cron = self.env["ir.cron"].sudo().create({
            "name": self._omni_get_cron_name(),
            "model_id": self.env["ir.model"]._get_id("omni.store"),
            "interval_number": 5,
            "interval_type": "minutes",
            "active": active,
            "code": f"model.browse({self.id})._omni_receive_orders_start()",
            "user_id": self.env.ref("base.user_root").id,
        })
        self._omni_link_cron(cron)
        return cron

    def _omni_receive_orders_run_in_progress(self) -> bool:
        """True while an import run of this store is queued or one of its pages is running."""
        self.ensure_one()
        first_key = f"omni-receive-orders-{self.id}"
        page_keys = f"omni-receive-orders-{self.id}-page-%"
        recent = fields.Datetime.now() - timedelta(minutes=RECEIVE_ORDERS_STALE_JOB_MINUTES)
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

    def _omni_receive_orders_start(self):
        """Entrypoint for scheduled import run."""
        self.ensure_one()
        if not self.is_order_import_enabled:
            return False
        if self._omni_receive_orders_run_in_progress():
            return True
        job = self.with_company(self.company_id).with_delay(
            channel=f"root.{self.channel}",
            identity_key=f"omni-receive-orders-{self.id}",
        )._omni_receive_orders_page()
        return job.db_record() if hasattr(job, "db_record") else job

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
        """Parse string or datetime to naive UTC datetime."""
        if not val:
            return None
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

    def _omni_max_updated_at(self, current_max, updated_at_list):
        candidates = [x for x in [current_max, *updated_at_list] if x is not None]
        if not candidates:
            return None
        try:
            return max(candidates, key=lambda x: self._omni_parse_datetime(x) or datetime.min)
        except (TypeError, ValueError):
            return max(candidates)

    def _omni_resume_date_after_run(self, adapter, max_updated_at) -> datetime | None:
        """Compute resume date for the next run after a complete one, or None if no forward progress."""
        current = self.last_receive_orders_datetime
        if max_updated_at is not None:
            cand_dt = self._omni_parse_datetime(max_updated_at)
            if cand_dt:
                cand_dt = cand_dt - timedelta(seconds=1)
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

    def action_omni_import_orders_now(self):
        """Queue an asynchronous order import run for this store."""
        self.ensure_one()
        self.check_access("read")
        if not self.is_order_import_enabled:
            raise UserError(
                self.env._('Chức năng nhập đơn chưa được bật cho cửa hàng "%s".', self.name)
            )
        self._omni_receive_orders_start()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": self.env._("Nhập đơn ngay"),
                "message": self.env._('Đã xếp hàng nhập đơn cho cửa hàng "%s".', self.name),
                "type": "success",
                "sticky": False,
            },
        }

    def _omni_fetch_order_page(self, adapter, page_token) -> tuple[list[dict], object]:
        """Retrieve and normalise a single page response into (orders, next_token)."""
        self.ensure_one()
        res = adapter.receive_orders(page_token=page_token)
        if isinstance(res, tuple):
            orders, next_page_token = res
        else:
            orders, next_page_token = res, None
        return orders, next_page_token

    def _omni_record_input_orders(self, orders: list[dict]) -> None:
        """Filter incoming orders and persist eligible input records."""
        self.ensure_one()
        filtered_orders = self._omni_filter_received_orders(orders)
        for order in filtered_orders:
            self._omni_create_input_record(order)

    def _omni_decide_page_transition(
        self, adapter, current_token, next_token, page_no: int
    ) -> tuple[str, object]:
        """Determine next state: ('continue', next_token), ('finish', None), or ('stop_hold', reason)."""
        self.ensure_one()
        if next_token is None:
            return "finish", None

        if next_token == current_token:
            if not bool(adapter.run_is_held()):
                _logger.error(
                    "%s: import run stopped at page %s (token_repeat); resume date kept.",
                    self.name,
                    page_no,
                )
            return "stop_hold", "token_repeat"

        if page_no >= RECEIVE_ORDERS_MAX_PAGES:
            _logger.error(
                "%s: import run stopped at page %s (page_limit); resume date kept.",
                self.name,
                page_no,
            )
            return "stop_hold", "page_limit"

        return "continue", next_token

    def _omni_receive_orders_page(
        self,
        page_token=None,
        page_no=0,
        max_updated_at=None,
        update_dt=True,
    ) -> None:
        """Fetch and process a page of orders in the background."""
        self.ensure_one()
        adapter = self._omni_get_adapter()
        current_page_no = page_no if page_no > 0 else 1

        orders, candidate_next_token = self._omni_fetch_order_page(adapter, page_token)
        self._omni_record_input_orders(orders)
        self._omni_write_checkpoint({"last_order_sync_datetime": fields.Datetime.now()})

        updated_at_list = [
            self._omni_extract_order_updated_at(o)
            for o in orders
            if self._omni_extract_order_updated_at(o) is not None
        ]
        running_max = self._omni_max_updated_at(max_updated_at, updated_at_list)

        action, param = self._omni_decide_page_transition(
            adapter, page_token, candidate_next_token, current_page_no
        )

        if action == "continue":
            next_page_no = current_page_no + 1
            self.with_company(self.company_id).with_delay(
                channel=f"root.{self.channel}",
                identity_key=f"omni-receive-orders-{self.id}-page-{next_page_no}",
            )._omni_receive_orders_page(
                page_token=param,
                page_no=next_page_no,
                max_updated_at=running_max,
                update_dt=update_dt,
            )
        elif action == "finish":
            if update_dt and not bool(adapter.run_is_held()):
                new_resume_date = self._omni_resume_date_after_run(adapter, running_max)
                if new_resume_date:
                    self._omni_write_checkpoint({"last_receive_orders_datetime": new_resume_date})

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
        """Check eligibility and enqueue single order import if eligible."""
        self.ensure_one()
        if not self.is_order_import_enabled:
            return self.env["omni.input.record"]

        existing = self.env["omni.input.record"].search([
            ("store_id", "=", self.id),
            ("name", "=", str(code)),
        ], limit=1)
        if existing:
            return existing

        if not self._omni_is_importable_status(status):
            return self.env["omni.input.record"]

        if date_order and self.orders_cut_off_datetime:
            order_dt = self._omni_parse_datetime(date_order)
            if order_dt and order_dt < self.orders_cut_off_datetime:
                return self.env["omni.input.record"]

        self.with_company(self.company_id).with_delay(
            channel=f"root.{self.channel}",
            identity_key=f"omni-import-order-{self.id}-{code}",
        )._omni_import_order(code)
        return self.env["omni.input.record"]
