# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code
# pylint: disable=import-error,no-name-in-module
# pylint: disable=missing-class-docstring,too-many-locals
# pylint: disable=prefer-env-translation,translation-not-lazy,abstract-method,too-many-branches,try-except-raise
"""Runs that hold the resume date because of dense windows (spec 2026-10-14, 3.1a and 3.1b).

Read-only for users: state, results and progress change only through the server methods below.
"""
from datetime import datetime, timezone
import logging

import psycopg2.errors

from odoo import api, fields, models
from odoo.exceptions import AccessError
from odoo.addons.queue_job.exception import RetryableJobError

from .. import const
from ..exceptions import format_safe_error

_logger = logging.getLogger(__name__)

MEMBER_OUTCOMES = ('imported', 'skipped_9_1', 'not_synced_status', 'error')
BLOCKING_OUTCOMES = ('missing_detail', 'error')
SOURCE_FLAGS = ('from_history', 'from_cursor', 'from_pasted')


def _epoch(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)


def _check_manager(env):
    if not env.su and not env.user.has_group('omni_core.group_omni_manager'):
        raise AccessError(env._('Only integration administrators may recover dense windows.'))


class OmniShopeeImportHold(models.Model):
    _name = 'omni.shopee.import.hold'
    _description = 'Shopee: held order import'
    _order = 'id desc'
    _rec_name = 'run_id'
    _check_company_auto = True

    store_id = fields.Many2one(
        'omni.store',
        required=True,
        ondelete='cascade',
        readonly=True,
        index=True,
        check_company=True,
    )
    company_id = fields.Many2one(
        'res.company',
        related='store_id.company_id',
        store=True,
        readonly=True,
        index=True,
    )
    run_id = fields.Char(string='Run Identifier', required=True, readonly=True)
    t0 = fields.Integer(string='Run Start (epoch)', readonly=True)
    time_from = fields.Integer(string='Run Checkpoint (epoch)', readonly=True)
    t0_datetime = fields.Datetime(string='Run Start', compute='_compute_datetimes')
    time_from_datetime = fields.Datetime(string='Run Checkpoint', compute='_compute_datetimes')
    state = fields.Selection([
        ('scanning', 'Scanning'),
        ('held', 'Checkpoint Held'),
        ('resolved', 'Resolved'),
        ('abandoned', 'Discarded (incomplete run)'),
    ], default='scanning', required=True, readonly=True)
    line_ids = fields.One2many('omni.shopee.import.hold.line', 'hold_id', string='Dense Window', readonly=True)
    release_checks = fields.Integer(readonly=True, copy=False)

    _run_uniq = models.Constraint('UNIQUE(store_id, run_id)', 'Each run can have only one held-checkpoint record.')

    @api.depends('t0', 'time_from')
    def _compute_datetimes(self):
        for rec in self:
            rec.t0_datetime = _epoch(rec.t0) if rec.t0 else False
            rec.time_from_datetime = _epoch(rec.time_from) if rec.time_from else False

    def _shopee_for_run(self, integration, state):
        # sudo: import hold rows are read-only for users; technical lookup/create for the sync run.
        hold = self.sudo().search([('store_id', '=', integration.id), ('run_id', '=', state.run_id)], limit=1)
        # sudo: import hold rows are read-only for users; create run hold record from sync worker.
        return hold or self.sudo().create({
            'store_id': integration.id,
            'run_id': state.run_id,
            't0': state.t0,
            'time_from': state.time_from,
        })

    def _shopee_add_line(self, lo, hi, status):
        """One line per dense stretch of one status. Consecutive windows share one second (order_sweep), so the
        same dense second can overflow in two or three narrowed windows: a window that overlaps an open line of
        the same status widens it (union) instead of recording the second again. Lines are only added while
        the run scans, before any recovery reads lo/hi.
        """
        self.ensure_one()
        # sudo: hold lines are read-only for users; technical create/update during dense-window scan.
        line_model = self.env['omni.shopee.import.hold.line'].sudo()
        line = line_model.search([
            ('hold_id', '=', self.id),
            ('order_status', '=', status),
            ('state', '=', 'open'),
            ('lo', '<=', hi),
            ('hi', '>=', lo),
        ], limit=1)
        if line:
            line.write({'lo': min(line.lo, lo), 'hi': max(line.hi, hi)})
            return line
        return line_model.create({'hold_id': self.id, 'lo': lo, 'hi': hi, 'order_status': status})

    def _shopee_mark_held(self):
        self.ensure_one()
        # sudo: hold rows are read-only for users; technical state transition from sync worker.
        self.sudo().state = 'held'
        store = self.store_id
        store._shopee_import_log(
            'run.held',
            f'run {self.run_id}: {len(self.line_ids)} dense window(s) '
            f'{[(line.lo, line.hi, line.order_status) for line in self.line_ids]}; resume date held',
            level='error',
        )
        error = self._shopee_auto_recovery()
        if error:
            store._shopee_notify(
                const.HOLD_ACTIVITY_TYPE, const.HOLD_ACTIVITY_SUMMARY,
                self.env._(
                    'Order import %(run)s encountered %(count)s windows with over 100 orders of the same status '
                    'in 1-2 seconds. The import checkpoint is held and scheduled imports are paused (webhooks '
                    'still run). Automatic recovery could not start (%(error)s): open "Recover Dense Windows" on '
                    'the store and click "Start".',
                    run=self.run_id,
                    count=len(self.line_ids),
                    error=error,
                ),
            )
        else:
            store._shopee_notify(
                const.HOLD_ACTIVITY_TYPE, const.HOLD_ACTIVITY_SUMMARY,
                self.env._(
                    'Order import %(run)s encountered %(count)s windows with over 100 orders of the same status '
                    'in 1-2 seconds. The import checkpoint is held and scheduled imports are paused (webhooks '
                    'still run). Recovery started automatically: once completeness is proven, the checkpoint is '
                    'released and this activity closes. If there is a "%(tech)s" activity, or the checkpoint is '
                    'still held after a few hours, open "Recover Dense Windows" on the store.',
                    run=self.run_id,
                    count=len(self.line_ids),
                    tech=const.HOLD_TECH_ACTIVITY_SUMMARY,
                ),
            )

    def _shopee_auto_recovery(self):
        """Spec rev.9 (9.5c): the hold starts the recovery of the lines that never had a pass, once, with system
        rights (nobody is in front of a job). The start is a savepoint: a failure leaves the hold ``held`` and
        returns its text (the to-do then asks for the button); it is never retried by itself. Concurrency errors
        still reach the job runner, which retries the page with a fresh snapshot (the hold is marked again, the
        lines that already started are skipped).
        """
        self.ensure_one()
        # sudo: hold lines are read-only for users; inspect open lines for auto-recovery.
        lines = self.sudo().line_ids.filtered(lambda line: line.state == 'open' and not line.recovery_pass_id)
        if not lines:
            return False
        store = self.store_id
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                lines._shopee_recovery_start()
        except (
            psycopg2.errors.SerializationFailure,
            psycopg2.errors.DeadlockDetected,
            psycopg2.errors.LockNotAvailable,
            RetryableJobError,
        ):
            raise
        except Exception as ex:  # pylint: disable=broad-exception-caught
            # the hold stays and the to-do asks for the button
            store._omni_reraise_if_transient(ex)
            if isinstance(ex, RetryableJobError):
                raise
            _logger.warning(
                '%s: automatic recovery of hold %s did not start: %s',
                self.store_id.name,
                self.run_id,
                format_safe_error(ex),
                exc_info=True,
            )
            return format_safe_error(ex)[:250]
        return False

    def _shopee_scope(self):
        # sudo: read store history scope fields for hold evaluation regardless of store ACL.
        store = self.store_id.sudo()
        return store.shopee_orders_since, store.shopee_order_history_floor

    def _shopee_reopen_stale(self):
        """Resolved lines whose pinned scope (L, API floor) differs from the configuration now: their proof does
        not cover what the current L covers (an X created in [L0, L1) is not in it). They go back to open.
        """
        self.ensure_one()
        scope = self._shopee_scope()
        # sudo: hold lines are read-only for users; reopen stale resolved lines on scope change.
        stale = self.sudo().line_ids.filtered(
            lambda line: line.state == 'resolved' and (line.pin_orders_since, line.pin_history_floor) != scope
        )
        stale.write({
            'state': 'open',
            'method': False,
            'resolved_at': False,
            'blocking_reason': self.env._(
                '"Shop First Order Date" or the API limit changed after this line was resolved; run recovery '
                'again.'
            ),
        })
        return bool(stale)

    def _shopee_try_release(self):
        """Spec 3.1a step 5: once every line is resolved under the current scope, move the resume date to
        t0 held back by ORDER_LIST_RUN_END_MARGIN, like a run that ends without a hold (never back): an order
        updated in the last minutes before t0 may not have been listed yet when the windows were read. Never
        earlier than the end of the resolved windows, or the next run would meet the same dense second again.
        The first statement writes this hold's row: two transactions that resolve different lines at the same time write
        the same row, so the second one fails with a serialisation error and its job is retried on a fresh
        snapshot that sees the other line (it would otherwise see it as open and nobody would release the
        hold).
        """
        self.ensure_one()
        return self.store_id.sudo(False)._shopee_release_hold(self.id)


class OmniShopeeImportHoldCandidate(models.Model):
    _name = 'omni.shopee.import.hold.candidate'
    _description = 'Shopee: dense-window candidate'
    _order = 'id'
    _check_company_auto = True

    line_id = fields.Many2one(
        'omni.shopee.import.hold.line',
        required=True,
        ondelete='cascade',
        readonly=True,
        index=True,
    )
    hold_id = fields.Many2one(related='line_id.hold_id', store=True, readonly=True, index=True)
    store_id = fields.Many2one(
        related='line_id.store_id', store=True, readonly=True, index=True, check_company=True
    )
    company_id = fields.Many2one(related='line_id.company_id', store=True, readonly=True, index=True)
    pass_id = fields.Char(required=True, readonly=True)
    order_sn = fields.Char(string='Order Number', required=True, readonly=True)
    from_history = fields.Boolean(string='From History Scan', readonly=True)
    from_cursor = fields.Boolean(readonly=True)
    from_pasted = fields.Boolean(string='From Pasted List', readonly=True)
    outcome = fields.Selection([
        ('imported', 'Imported'),
        ('skipped_9_1', 'Skipped (9.1)'),
        ('newer', 'Changed After Run'),
        ('not_member', 'Outside Window'),
        ('not_synced_status', 'Non-importable Status'),
        ('missing_detail', 'Missing Details'),
        ('error', 'Error'),
    ], string='Result', readonly=True, help='Empty = unresolved.')
    update_time = fields.Integer(readonly=True)
    message = fields.Char(string='Notes', readonly=True)

    _pass_order_uniq = models.Constraint('UNIQUE(line_id, pass_id, order_sn)', 'Duplicate candidate.')
