# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,too-many-locals,duplicate-code
"""Omnichannel import run model."""
from datetime import timedelta
import logging
import psycopg2

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

IMPORT_RUN_MAX_HOURS = 6  # A single import run should not exceed 6 hours to prevent runaway jobs or stale lockups.
IMPORT_RUN_RETENTION_DAYS = 30  # Keep finished (stopped/done) import runs for 30 days before autovacuum removes them.


class OmniImportRun(models.Model):
    """Execution state of an order import run."""

    _name = "omni.import.run"
    _description = "Omnichannel Import Run"
    _order = "id desc"
    _check_company_auto = True

    store_id = fields.Many2one(
        "omni.store",
        required=True,
        ondelete="cascade",
        index=True,
        check_company=True,
    )
    company_id = fields.Many2one(
        "res.company",
        related="store_id.company_id",
        store=True,
        readonly=True,
        index=True,
    )
    triggered_by_id = fields.Many2one("res.users", readonly=True, copy=False)
    state = fields.Selection(
        selection=[
            ("running", "Running"),
            ("done", "Done"),
            ("stopped", "Stopped"),
        ],
        default="running",
        required=True,
        index=True,
    )
    stop_reason = fields.Selection(
        selection=[
            ("held", "Held"),
            ("no_progress", "No Progress"),
            ("too_long", "Too Long"),
            ("superseded", "Superseded"),
        ],
        readonly=True,
    )
    seq = fields.Integer(
        string="Next Expected Page",
        default=1,
        required=True,
    )
    cursor = fields.Char(
        copy=False,
    )
    newest_change = fields.Datetime(
        copy=False,
    )
    started_at = fields.Datetime(
        readonly=True,
    )
    ended_at = fields.Datetime(
        readonly=True,
    )
    orders_seen = fields.Integer(
        default=0,
    )

    def _omni_import_run_page(self, seq=1):
        """Execute a single page of an import run."""
        self.ensure_one()
        store = self.store_id.with_context(**self.env.context)
        store.sudo(False).check_access("read")

        # 1. Claim: serialize page execution with row lock
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute(
                    "SELECT id FROM omni_import_run WHERE id=%s FOR UPDATE NOWAIT",
                    (self.id,),
                    log_exceptions=False,
                )
        except psycopg2.errors.LockNotAvailable as ex:
            raise UserError(
                self.env._(
                    'Order import "%(run)s" (store "%(store)s"): page %(seq)s is being processed by another '
                    'worker.',
                    run=self.id,
                    store=store.name,
                    seq=seq,
                )
            ) from ex

        self.invalidate_recordset(["state", "seq", "cursor", "newest_change", "orders_seen"])
        if self.state != "running" or self.seq != seq:
            raise UserError(
                self.env._(
                    'Order import "%(run)s" (store "%(store)s"): skipping page %(seq)s because the state is '
                    'invalid or the page does not match (expected page %(expected)s, state %(state)s).',
                    run=self.id,
                    store=store.name,
                    seq=seq,
                    expected=self.seq,
                    state=self.state,
                )
            )

        # 2. Fetch
        adapter = store._omni_get_adapter()
        res = adapter.receive_orders(page_token=self.cursor or None)
        if isinstance(res, tuple):
            orders, candidate_next_cursor = res
        else:
            orders, candidate_next_cursor = res, None

        # 3. Record
        filtered_orders = store._omni_filter_received_orders(orders)
        for order in filtered_orders:
            store._omni_create_input_record(order)

        # 4. Note
        new_seen = (self.orders_seen or 0) + len(orders)
        valid_dates = [self.newest_change] if self.newest_change else []
        for o in orders:
            raw_dt = store._omni_extract_order_updated_at(o)
            parsed_dt = store._omni_parse_datetime(raw_dt)
            if parsed_dt:
                valid_dates.append(parsed_dt)
        new_newest_change = max(valid_dates) if valid_dates else False

        # 5. Decide
        # 5.1. Adapter run is held
        if adapter.run_is_held():
            _logger.info(
                'Order import %s (store "%s") paused at page %s: the adapter is holding the checkpoint.',
                self.id,
                store.name,
                seq,
            )
            self._omni_import_run_stop("held", newest_change=new_newest_change, orders_seen=new_seen)
            return

        # 5.2. Next cursor is falsy: finish
        if not candidate_next_cursor:
            self._omni_import_run_finish(adapter, newest_change=new_newest_change, orders_seen=new_seen)
            return

        # 5.3. No progress
        if not store._omni_import_cursor_moved(self.cursor, candidate_next_cursor):
            _logger.error(
                'Order import %s (store "%s") stopped at page %s: the cursor did not advance (old: %s, new: %s).',
                self.id,
                store.name,
                seq,
                self.cursor,
                candidate_next_cursor,
            )
            self._omni_import_run_stop("no_progress", newest_change=new_newest_change, orders_seen=new_seen)
            return

        # 5.4. Too long
        now = fields.Datetime.now()
        if self.started_at and (now - self.started_at) > timedelta(hours=IMPORT_RUN_MAX_HOURS):
            _logger.error(
                'Order import %s (store "%s") stopped at page %s: runtime exceeded the %s-hour limit.',
                self.id,
                store.name,
                seq,
                IMPORT_RUN_MAX_HOURS,
            )
            self._omni_import_run_stop("too_long", newest_change=new_newest_change, orders_seen=new_seen)
            return

        # 5.5. Continue
        next_seq = seq + 1
        self._omni_import_run_continue(
            candidate_next_cursor,
            next_seq,
            newest_change=new_newest_change,
            orders_seen=new_seen,
        )
        self.sudo(False).with_company(store.company_id).with_delay(
            channel=f"root.{store.channel}",
            identity_key=f"omni-receive-orders-{store.id}-page-{next_seq}",
        )._omni_import_run_page(next_seq)

    @api.private
    def _omni_import_run_continue(self, next_cursor, next_seq, newest_change=None, orders_seen=None):
        self.ensure_one()
        self.store_id.sudo(False).check_access("read")
        vals = {
            "cursor": next_cursor,
            "seq": next_seq,
        }
        if newest_change is not None:
            vals["newest_change"] = newest_change
        if orders_seen is not None:
            vals["orders_seen"] = orders_seen
        # sudo: technical write to read-only import run progress from background sync workers.
        return self.sudo().write(vals)

    @api.private
    def _omni_import_run_stop(self, stop_reason, newest_change=None, orders_seen=None):
        self.ensure_one()
        store = self.store_id
        store.sudo(False).check_access("read")
        now = fields.Datetime.now()
        vals = {
            "state": "stopped",
            "stop_reason": stop_reason,
            "ended_at": now,
        }
        if newest_change is not None:
            vals["newest_change"] = newest_change
        if orders_seen is not None:
            vals["orders_seen"] = orders_seen
        # sudo: technical write to mark read-only import run stopped from background sync workers.
        res = self.sudo().write(vals)
        return res

    @api.autovacuum
    def _gc_stopped_import_runs(self):
        """Remove stopped and done import runs older than the retention window (#233)."""
        cutoff = fields.Datetime.now() - timedelta(days=IMPORT_RUN_RETENTION_DAYS)
        # sudo: autovacuum runs as technical cleanup across all companies.
        stale = self.sudo().search([
            ("state", "in", ("stopped", "done")),
            "|",
            ("ended_at", "<", cutoff),
            "&", ("ended_at", "=", False), ("write_date", "<", cutoff),
        ])
        if stale:
            stale.unlink()

    @api.private
    def _omni_import_run_finish(self, adapter, newest_change=None, orders_seen=None):
        self.ensure_one()
        store = self.store_id
        store.sudo(False).check_access("read")
        now = fields.Datetime.now()
        vals = {
            "state": "done",
            "ended_at": now,
        }
        if newest_change is not None:
            vals["newest_change"] = newest_change
        if orders_seen is not None:
            vals["orders_seen"] = orders_seen
        # sudo: technical write to finalize read-only import run from background sync workers.
        res = self.sudo().write(vals)

        checkpoint_vals = {"last_order_sync_datetime": now}
        if not bool(adapter.run_is_held()):
            new_resume_date = store._omni_import_resume_after(self, adapter)
            if new_resume_date:
                checkpoint_vals["last_receive_orders_datetime"] = new_resume_date
        store._omni_write_checkpoint(checkpoint_vals)
        return res
