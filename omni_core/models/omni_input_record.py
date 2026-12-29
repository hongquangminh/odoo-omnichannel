# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Omnichannel raw input records model."""
from datetime import timedelta
import json
from odoo import api, fields, models
from odoo.exceptions import AccessError

# Purge raw_data (which contains buyer PII) 90 days after the last write (write_date).
INPUT_RAW_DATA_RETENTION_DAYS = 90


class OmniInputRecord(models.Model):
    """Raw data snapshot of an external e-commerce order."""

    _name = "omni.input.record"
    _description = "Omnichannel Input Record"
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
    name = fields.Char(
        string="Order Reference",
        required=True,
        index=True,
    )
    raw_data = fields.Json()
    update_required = fields.Boolean(
        default=True,
    )
    skipped = fields.Boolean(
        default=False,
    )
    skip_reason = fields.Char()
    order_id = fields.Many2one(
        "sale.order",
        string="Sale Order",
        check_company=True,
        index=True,
    )
    job_uuid = fields.Char(
        string="Job UUID",
        copy=False,
        index=True,
    )

    _store_name_uniq = models.UniqueIndex("(store_id, name)")

    state = fields.Selection(
        selection=[
            ("draft", "Draft"),
            ("pending", "Pending"),
            ("done", "Done"),
            ("failed", "Failed"),
            ("skipped", "Skipped"),
        ],
        compute="_compute_state_and_last_error",
    )
    last_error = fields.Text(
        compute="_compute_state_and_last_error",
    )

    def _is_matching_job(self, job):
        self.ensure_one()
        if not job or job.model_name != "omni.store" or job.method_name != "_omni_create_order_from_input":
            return False
        if job.records != self.store_id or job.company_id != self.store_id.company_id:
            return False
        return bool(job.args and job.args[0] == self)

    @api.depends("order_id", "skipped", "job_uuid")
    def _compute_state_and_last_error(self):
        uuids = [rec.job_uuid for rec in self if rec.job_uuid]
        jobs_by_uuid = {}
        if uuids:
            # sudo: queue.job is admin-only; read job state/error for display on input records.
            jobs = self.env["queue.job"].sudo().search([("uuid", "in", uuids)])
            jobs_by_uuid = {j.uuid: j for j in jobs}

        for record in self:
            if record.order_id:
                record.state = "done"
                record.last_error = False
            elif record.skipped:
                record.state = "skipped"
                record.last_error = False
            else:
                job = jobs_by_uuid.get(record.job_uuid)
                if record._is_matching_job(job):
                    if job.state == "failed":
                        record.state = "failed"
                        record.last_error = job.exc_message or False
                    elif job.state in ("pending", "enqueued", "started", "wait_dependencies"):
                        record.state = "pending"
                        record.last_error = False
                    else:
                        record.state = "draft"
                        record.last_error = False
                else:
                    record.state = "draft"
                    record.last_error = False

    def _omni_channel_data_fields(self):
        """Fields that decide which order is built, and from what: staff cannot set them by hand."""
        return {"store_id", "name", "raw_data", "update_required", "skipped", "order_id"}

    def _omni_check_channel_data(self, locked):
        """Refuse a direct change of channel data unless a manager or server code makes it."""
        if locked and not self.env.su and not self.env.user.has_group("omni_core.group_omni_manager"):
            raise AccessError(self.env._(
                "Only an Omnichannel Administrator can change imported order data (%(fields)s). "
                "Use Retry to load the order from the channel again.",
                fields=", ".join(sorted(locked)),
            ))

    @api.model_create_multi
    def create(self, vals_list):
        if "default_job_uuid" in self.env.context:
            raise AccessError(self.env._("Field 'job_uuid' cannot be set via context defaults."))
        # A new record needs its store and name; anything else channel-related must come from the channel.
        names = self._omni_channel_data_fields() - {"store_id", "name"}
        # Includes context defaults and the personal defaults every user may save for themselves.
        defaults = self.default_get(list(names))
        for vals in vals_list:
            if "job_uuid" in vals:
                raise AccessError(self.env._("Field 'job_uuid' cannot be set directly."))
            values = {**defaults, **vals}
            locked = {name for name in names - {"update_required"} if values.get(name)}
            if not values.get("update_required", True):
                locked.add("update_required")
            self._omni_check_channel_data(locked)
        if self.env.su:
            # Server code states what the channel sent; the acting user's own defaults must not fill the gaps.
            neutral = {name: name == "update_required" for name in defaults}
            vals_list = [{**neutral, **vals} for vals in vals_list]
        return super().create(vals_list)

    def write(self, vals):
        if "job_uuid" in vals:
            raise AccessError(self.env._("Field 'job_uuid' cannot be modified directly."))
        locked = self._omni_channel_data_fields() & vals.keys()
        if vals.get("update_required"):
            locked.discard("update_required")  # Asking for fresh channel data is always safe.
        self._omni_check_channel_data(locked)
        return super().write(vals)

    @api.private
    def _omni_write_channel_data(self, vals):
        """Store data received from the channel with the caller's own access rights; not callable over RPC."""
        # Skips the staff check in write() on purpose.
        return super().write(vals)  # pylint: disable=super-method-mismatch

    @api.private
    def _omni_link_job(self, job):
        self.ensure_one()
        self.check_access("write")
        uuid_val = job.uuid if hasattr(job, "uuid") else str(job)
        models.Model.write(self, {"job_uuid": uuid_val})

    def _omni_before_gc_raw_data(self, cutoff):
        """Hook run before raw_data is purged, so channel modules can preserve verified metadata (#233)."""
        del cutoff  # Default: nothing to preserve.

    @api.autovacuum
    def _gc_old_raw_data(self):
        """Clear raw_data on completed input records older than the retention window (#233)."""
        cutoff = fields.Datetime.now() - timedelta(days=INPUT_RAW_DATA_RETENTION_DAYS)
        self.env.flush_all()
        self._omni_before_gc_raw_data(cutoff)
        self.env.cr.execute(
            "UPDATE omni_input_record SET raw_data = NULL "
            "WHERE order_id IS NOT NULL AND raw_data IS NOT NULL AND write_date < %s",
            (cutoff,),
        )
        self.invalidate_model(["raw_data"])

    def _to_dict(self) -> dict:
        self.ensure_one()
        if isinstance(self.raw_data, dict):
            return self.raw_data
        if isinstance(self.raw_data, str):
            try:
                return json.loads(self.raw_data)
            except (ValueError, TypeError):
                return {}
        return {}

    def process(self):
        """Enqueue order creation for inputs that still need processing."""
        if self.env.context.get("omni_skip_create_order"):
            return False
        jobs = self.env["queue.job"]
        for record in self.filtered(lambda item: item.state not in ("pending", "done", "skipped")):
            store = record.store_id
            delayable = store.with_company(store.company_id).with_delay(
                channel=f"root.{store.channel}",
                identity_key=f"omni-create-order-{record.id}",
            )
            job = delayable._omni_create_order_from_input(record)
            record._omni_link_job(job)
            jobs |= job.db_record() if hasattr(job, "db_record") else job
        return jobs or False

    def action_retry(self):
        """Load the order from the channel again and retry processing."""
        self.filtered(
            lambda item: not item.update_required and item.state not in ("pending", "done", "skipped")
        ).update_required = True
        return self.process()
