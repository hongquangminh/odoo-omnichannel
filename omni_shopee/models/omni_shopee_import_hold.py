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
import uuid

import psycopg2.errors

from odoo import api, fields, models
from odoo.exceptions import AccessError
from odoo.addons.queue_job.exception import RetryableJobError

from .. import const, order_sweep
from ..exceptions import DenseWindowError, ShopeeAPIError, ShopeeAuthError, reraise_if_transient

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
        hold = self.sudo().search([('store_id', '=', integration.id), ('run_id', '=', state.run_id)], limit=1)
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
                ex,
                exc_info=True,
            )
            return str(ex)[:250] or ex.__class__.__name__
        return False

    def _shopee_scope(self):
        store = self.store_id.sudo()
        return store.shopee_orders_since, store.shopee_order_history_floor

    def _shopee_reopen_stale(self):
        """Resolved lines whose pinned scope (L, API floor) differs from the configuration now: their proof does
        not cover what the current L covers (an X created in [L0, L1) is not in it). They go back to open.
        """
        self.ensure_one()
        scope = self._shopee_scope()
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


class OmniShopeeImportHoldLine(models.Model):
    _name = 'omni.shopee.import.hold.line'
    _description = 'Shopee: order import dense window'
    _order = 'hi desc, order_status'
    _check_company_auto = True

    hold_id = fields.Many2one(
        'omni.shopee.import.hold',
        required=True,
        ondelete='cascade',
        readonly=True,
        index=True,
    )
    store_id = fields.Many2one(
        related='hold_id.store_id', store=True, readonly=True, index=True, check_company=True
    )
    company_id = fields.Many2one(related='hold_id.company_id', store=True, readonly=True, index=True)
    lo = fields.Integer(string='From (epoch)', required=True, readonly=True)
    hi = fields.Integer(string='To (epoch)', required=True, readonly=True)
    order_status = fields.Char(string='Shopee Status', required=True, readonly=True)
    state = fields.Selection([
        ('open', 'Unresolved'),
        ('resolved', 'Resolved'),
    ], default='open', required=True, readonly=True)
    method = fields.Selection([('auto', 'Automatic (Completeness Proven)')], readonly=True)
    orders_since = fields.Date(string='L Date Used', readonly=True)
    order_count = fields.Integer(string='Orders in Window', readonly=True)
    outcome_summary = fields.Char(string='Result', readonly=True)
    blocking_reason = fields.Text(string='Unresolved Reason', readonly=True, groups='omni_core.group_omni_manager')
    resolved_at = fields.Datetime(string='Resolved at', readonly=True)

    recovery_pass_id = fields.Char(readonly=True, copy=False, groups='omni_core.group_omni_manager')
    recovery_chain_id = fields.Char(readonly=True, copy=False, groups='omni_core.group_omni_manager')
    recovery_seq = fields.Integer(readonly=True, copy=False, groups='omni_core.group_omni_manager')
    recovery_waiting = fields.Boolean(readonly=True, copy=False, groups='omni_core.group_omni_manager')
    pin_orders_since = fields.Date(
        string='Recovery L', readonly=True, groups='omni_core.group_omni_manager',
    )
    pin_history_floor = fields.Date(
        string='Recovery API Limit', readonly=True, groups='omni_core.group_omni_manager',
    )
    recovery_phase = fields.Selection([
        ('cursor', 'Secondary Source: Cursor'),
        ('classify', 'Classify Candidates'),
        ('history', 'History Scan'),
        ('done', 'Done'),
    ], string='Recovery Step', readonly=True)
    recovery_cursor_walk = fields.Integer(readonly=True, groups='omni_core.group_omni_manager')
    recovery_cursor = fields.Char(readonly=True, groups='omni_core.group_omni_manager')
    recovery_cursor_pages = fields.Integer(readonly=True, groups='omni_core.group_omni_manager')
    recovery_scan_state = fields.Char(readonly=True, copy=False, groups='omni_core.group_omni_manager')
    recovery_list_calls = fields.Integer(string='List Calls Made', readonly=True)
    count_not_member = fields.Integer(string='Candidates Outside Window', readonly=True)
    count_newer = fields.Integer(string='Candidates Changed After Run', readonly=True)
    recovery_pasted_sns = fields.Text(readonly=True, groups='omni_core.group_omni_manager')
    history_error = fields.Char(string='History Scan Error', readonly=True, groups='omni_core.group_omni_manager')
    cursor_error = fields.Char(
        string='Secondary Source Error (cursor)', readonly=True, groups='omni_core.group_omni_manager',
    )
    candidate_ids = fields.One2many(
        'omni.shopee.import.hold.candidate', 'line_id', readonly=True, groups='omni_core.group_omni_manager',
    )

    _window_uniq = models.Constraint('UNIQUE(hold_id, lo, hi, order_status)', 'Duplicate dense window.')

    _RECOVERY_LIST_CALLS = const.RECOVERY_LIST_CALLS_PER_JOB
    _RECOVERY_HISTORY_LIST_CALLS = const.RECOVERY_HISTORY_LIST_CALLS_PER_JOB
    _RECOVERY_DETAILS = const.RECOVERY_DETAILS_PER_JOB
    _RECOVERY_IMPORTS = const.RECOVERY_IMPORTS_PER_JOB

    def _shopee_scope(self):
        return self.hold_id._shopee_scope()

    def _shopee_current_candidates(self):
        return self.env['omni.shopee.import.hold.candidate'].sudo().search([
            ('line_id', '=', self.id),
            ('pass_id', '=', self.recovery_pass_id),
        ])

    def _shopee_pending(self):
        return self._shopee_current_candidates().filtered(lambda c: not c.outcome)

    def _shopee_recovery_start(self, pasted_sns=()):
        """Start a new pass, or resume the current one when the scope did not change (blocked candidates are tried
        again, a history scan stopped by a dense window is retried from its checkpoint, pasted codes join the
        pass). Always a new chain: a job of an older chain is refused. Only the first line is enqueued; the
        others wait for it (one active chain per shop).
        """
        _check_manager(self.env)
        self.check_access('read')            # the company rule, before anything runs with sudo
        lines = self.sudo().filtered(lambda line: line.state == 'open' and line.hold_id.state == 'held')
        for index, line in enumerate(lines):
            scope = line._shopee_scope()
            same_pass = bool(line.recovery_pass_id) and (line.pin_orders_since, line.pin_history_floor) == scope
            vals = {
                'recovery_chain_id': uuid.uuid4().hex,
                'recovery_seq': 1,
                'blocking_reason': False,
                'recovery_waiting': index > 0,
            }
            if same_pass:
                line._shopee_current_candidates().filtered(
                    lambda c: c.outcome in BLOCKING_OUTCOMES
                ).write({'outcome': False})
                phase = line.recovery_phase
                if phase == 'done' and line.recovery_scan_state:
                    phase = 'history'            # stopped by an error (dense window): retry that window
                vals.update({'history_error': False, 'cursor_error': False, 'recovery_phase': phase})
                if line.cursor_error:                  # the secondary source failed: walk it again from the start
                    vals.update({
                        'recovery_phase': 'cursor',
                        'recovery_cursor_walk': 0,
                        'recovery_cursor': False,
                        'recovery_cursor_pages': 0,
                    })
            else:
                line.candidate_ids.unlink()
                provable = bool(scope[0] and scope[1] and scope[1] <= scope[0])
                # L after the window: no order of the window can exist before L, so there is no history to scan
                scan_from = order_sweep.shop_day_start_ts(scope[0], line.store_id.shop_tz) if provable else None
                start = order_sweep.first_state(uuid.uuid4().hex, scan_from, line.hi) \
                    if provable and scan_from <= line.hi else None
                vals.update({
                    'recovery_pass_id': uuid.uuid4().hex,
                    'pin_orders_since': scope[0],
                    'pin_history_floor': scope[1],
                    'recovery_phase': 'cursor',
                    'recovery_cursor_walk': 0,
                    'recovery_cursor': False,
                    'recovery_cursor_pages': 0,
                    'recovery_scan_state': order_sweep.encode(start) if start else False,
                    'recovery_list_calls': 0,
                    'count_not_member': 0,
                    'count_newer': 0,
                    'history_error': False,
                    'cursor_error': False,
                })
            line.write(vals)
            line._shopee_add_pending(pasted_sns, 'from_pasted')
            if same_pass and line.recovery_phase in ('history', 'done') and line._shopee_pending():
                line.recovery_phase = 'classify'
        if lines:
            lines[0]._shopee_recovery_enqueue()

    def _shopee_recovery_next(self):
        """The line that ends its chain starts the next waiting line of the hold."""
        nxt = self.hold_id.line_ids.filtered(lambda line: line.state == 'open' and line.recovery_waiting)[:1]
        if nxt:
            nxt.recovery_waiting = False
            nxt._shopee_recovery_enqueue()

    def _shopee_recovery_enqueue(self):
        self.ensure_one()
        self.store_id.sudo(False).with_company(self.company_id).with_delay(
            priority=8,
            eta=const.RECOVERY_JOB_PAUSE_SECONDS,
            channel=f"root.{self.store_id.channel}",
            identity_key=f"omni-shopee-recovery-{self.id}-{self.recovery_chain_id}-{self.recovery_seq}",
            description=f'{self.store_id.name}: Shopee dense window recovery '
                        f'{self.lo}..{self.hi} {self.order_status}',
        )._shopee_recovery_step(self.id, self.recovery_chain_id, self.recovery_seq)

    def _shopee_recovery_step(self, chain_id, seq):
        """One bounded piece of a recovery pass (job). Refused unless it is the step the line expects."""
        self.ensure_one()
        return self.store_id._shopee_recovery_step(self.id, chain_id, seq)

    def _shopee_add_pending(self, order_sns, flag):
        """Candidate rows without outcome (no detail call): one row per order_sn and pass, source flag set."""
        self.ensure_one()
        sns = list(dict.fromkeys(sn for sn in order_sns if sn))
        if not sns:
            return
        candidate_model = self.env['omni.shopee.import.hold.candidate'].sudo()
        existing = {
            c.order_sn: c
            for c in candidate_model.search([
                ('line_id', '=', self.id),
                ('pass_id', '=', self.recovery_pass_id),
                ('order_sn', 'in', sns),
            ])
        }
        for sn in sns:
            if sn in existing:
                existing[sn].write({flag: True})
            else:
                candidate_model.create({
                    'line_id': self.id,
                    'pass_id': self.recovery_pass_id,
                    'order_sn': sn,
                    flag: True,
                })

    def _shopee_recovery_cursor(self):
        """Secondary source (spec 3.1a (b)): three cursor walks of [lo - 1, hi + 1], resumable. The only cursor
        use left; never trusted as complete. A walk ends when Shopee says it is over, when the cursor repeats, or
        after RECOVERY_CURSOR_MAX_PAGES pages (a cursor cycling A -> B -> A).
        """
        adapter = self.store_id.adapter
        walk, cursor, pages = self.recovery_cursor_walk, self.recovery_cursor or '', self.recovery_cursor_pages
        calls, found, error = 0, [], False
        try:
            while walk < 3 and calls < self._RECOVERY_LIST_CALLS:
                page, next_cursor, more = adapter._fetch_order_list(
                    self.lo - 1, self.hi + 1, cursor=cursor, order_status=self.order_status
                )
                calls += 1
                pages += 1
                found += page
                if more and next_cursor and next_cursor != cursor and pages < const.RECOVERY_CURSOR_MAX_PAGES:
                    cursor = next_cursor
                else:
                    walk, cursor, pages = walk + 1, '', 0
        except (ShopeeAPIError, ShopeeAuthError) as ex:
            error = self._shopee_permanent_error(ex)      # never trusted as complete anyway: the scan goes on
        self._shopee_add_pending(found, 'from_cursor')
        vals = {
            'recovery_cursor_walk': walk,
            'recovery_cursor': cursor or False,
            'recovery_cursor_pages': pages,
            'recovery_list_calls': self.recovery_list_calls + calls,
        }
        if error:
            vals['cursor_error'] = error
        if walk >= 3 or error:
            vals['recovery_phase'] = 'classify'
        return vals

    def _shopee_permanent_error(self, ex):
        """The text to record for a permanent Shopee error; a transient one keeps the queue retry semantics."""
        reraise_if_transient(self.env, ex)
        return str(ex)[:250]

    def _shopee_recovery_classify_step(self):
        pending = self._shopee_pending()[:self._RECOVERY_DETAILS]
        self._shopee_classify(
            {c.order_sn: {f for f in SOURCE_FLAGS if c[f]} for c in pending},
            {'imports': self._RECOVERY_IMPORTS},
        )
        if self._shopee_pending():
            return {}
        return {'recovery_phase': 'history' if self.recovery_scan_state and not self.history_error else 'done'}

    def _shopee_recovery_history(self):
        """A few sweep calls, then their candidates are classified at once. A window that cannot be split is not
        a dead end: the checkpoint stays on it (``recovery_scan_state``), the error is recorded, and "Tiếp tục"
        retries that window.
        """
        adapter = self.store_id.adapter
        _kind, state = order_sweep.decode(self.recovery_scan_state)
        found, calls, error = {}, 0, False
        try:
            while state is not None and calls < self._RECOVERY_HISTORY_LIST_CALLS:
                sns, state = adapter.sweep_order_sns_step(state, 'create_time', self.order_status)
                calls += 1
                found.update(dict.fromkeys(sns or ()))
        except (DenseWindowError, ShopeeAPIError, ShopeeAuthError) as ex:
            error = self._shopee_permanent_error(ex)      # ``state`` still points at the window that failed
        self._shopee_classify({sn: {'from_history'} for sn in found}, {'imports': self._RECOVERY_IMPORTS})
        vals = {
            'recovery_list_calls': self.recovery_list_calls + calls,
            'recovery_scan_state': order_sweep.encode(state) if state is not None else False,
        }
        if error:
            vals['history_error'] = error
        if self._shopee_pending():
            vals['recovery_phase'] = 'classify'          # members beyond this job's import budget
        elif error or state is None:
            vals['recovery_phase'] = 'done'
        return vals

    def _shopee_classify(self, sources, budget):
        """Details of the candidates, then one outcome each. ``budget['imports']`` limits the members imported by
        this job (each costs an escrow call): a member beyond it stays pending for the next job. History
        candidates outside the window are only counted (there can be hundreds of thousands); every other
        candidate gets a stored row.
        """
        if not sources:
            return
        store = self.store_id
        adapter = store.adapter
        candidate_model = self.env['omni.shopee.import.hold.candidate'].sudo()
        sns = list(sources)
        existing = {
            c.order_sn: c
            for c in candidate_model.search([
                ('line_id', '=', self.id),
                ('pass_id', '=', self.recovery_pass_id),
                ('order_sn', 'in', sns),
            ])
        }
        details = {d['order_sn']: d for d in adapter._fetch_order_details(sns) if d.get('order_sn')}
        missing = [sn for sn in sns if sn not in details]
        if missing:
            details.update({d['order_sn']: d for d in adapter._fetch_order_details(missing) if d.get('order_sn')})
        t0 = self.hold_id.t0
        not_member = newer = 0
        for sn in sns:
            flags = dict.fromkeys(sources[sn], True)
            row = existing.get(sn)
            if row:
                row.write(flags)
                if row.outcome and row.outcome not in BLOCKING_OUTCOMES:
                    continue        # already processed in this pass: only the source flag changes
            detail = details.get(sn)
            if detail is None:
                outcome, update_time, message = (
                    'missing_detail', 0, self.env._('Shopee did not return details after two calls')
                )
            elif not detail.get('update_time'):
                outcome, update_time, message = 'error', 0, self.env._(
                    'Detail is missing update_time: cannot determine whether the order belongs to the window'
                )
            else:
                update_time = int(detail['update_time'])
                outcome, message = self._shopee_membership(detail, update_time, t0)
                if outcome is None:                       # a member of the line: import it
                    if budget['imports'] <= 0:
                        outcome, message = False, False   # pending: the next job has a new budget
                    else:
                        budget['imports'] -= 1
                        outcome, message = self._shopee_import(store, adapter, detail, t0)
            if not row and outcome in ('not_member', 'newer') and set(sources[sn]) == {'from_history'}:
                not_member += outcome == 'not_member'
                newer += outcome == 'newer'
                continue
            vals = dict(flags, outcome=outcome, update_time=update_time, message=message)
            if row:
                row.write(vals)
            else:
                candidate_model.create(dict(vals, line_id=self.id, pass_id=self.recovery_pass_id, order_sn=sn))
        if not_member or newer:
            self.write({
                'count_not_member': self.count_not_member + not_member,
                'count_newer': self.count_newer + newer,
            })

    def _shopee_membership(self, detail, update_time, t0):
        """(outcome, message) of a candidate that needs no import, or (None, False) for a member to import."""
        if update_time > t0:
            return 'newer', False
        if not self.lo <= update_time <= self.hi:
            return 'not_member', False
        if detail.get('order_status') not in const.ORDER_STATUSES_TO_SYNC:
            return 'not_synced_status', False
        return None, False

    @api.private
    def _shopee_has_skipped_order(self, store, sn):
        store.sudo(False).check_access('read')
        return bool(self.env['omni.shopee.order.skipped'].sudo().search_count([
            ('store_id', '=', store.id), ('order_sn', '=', sn)
        ]))

    @api.private
    def _shopee_import(self, store, adapter, detail, t0):
        self.sudo(False).check_access('read')
        store.sudo(False).check_access('read')
        sn = detail['order_sn']
        try:
            with self.env.cr.savepoint():
                order_data = adapter.order_data_from_detail(dict(detail), t0)      # one get_escrow_detail call
                kept = store._omni_filter_received_orders([order_data])
                if not kept:
                    skipped = self._shopee_has_skipped_order(store, sn)
                    return ('skipped_9_1', False) if skipped else (
                        'error', self.env._('Filtered but no skipped-order record exists'))
                store._omni_create_input_record(order_data)
        except (
            psycopg2.errors.SerializationFailure,
            psycopg2.errors.DeadlockDetected,
            psycopg2.errors.LockNotAvailable,
        ):
            raise  # queue_job must retry the transaction with a fresh snapshot
        except Exception as ex:  # pylint: disable=broad-exception-caught
            # one order must not stop the others; transient ones retry
            store._omni_reraise_if_transient(ex)
            return 'error', str(ex)[:250]

        record = self.env['omni.input.record'].sudo().search([
            ('store_id', '=', store.id),
            ('name', '=', sn),
        ], limit=1)
        if not record:
            return 'error', self.env._('Cannot find the input file after import')
        stored = record._to_dict().get('order_status')
        if stored != detail.get('order_status'):
            return 'error', self.env._(
                'The input file still has status %(old)s; Shopee has %(new)s',
                old=stored,
                new=detail.get('order_status'),
            )
        return 'imported', False

    def _shopee_recovery_evaluate(self):
        self.ensure_one()
        line = self.sudo()
        if line.recovery_phase != 'done' or line.state != 'open':
            return
        reasons = []
        l_date, floor = line.pin_orders_since, line.pin_history_floor
        if not l_date:
            reasons.append(self.env._('"Shop First Order Date" is not set.'))
        if not floor or (l_date and floor > l_date):
            reasons.append(self.env._(
                "There is no evidence that Shopee returns complete history from the shop's first "
                'order date.'
            ))
        if line.history_error:
            reasons.append(self.env._('Incomplete history scan: %s') % line.history_error)
        if line.cursor_error:
            reasons.append(self.env._('Secondary source (cursor) error: %s; click "Continue" to scan again.') %
                           line.cursor_error)
        if line.recovery_scan_state:
            reasons.append(self.env._('The history scan is incomplete; click "Continue" to retry the stopped window.'))
        if (l_date, floor) != line._shopee_scope():
            reasons.append(self.env._(
                'Settings changed after this recovery attempt started; click "Continue" to start a '
                'new attempt.'
            ))
        current = line._shopee_current_candidates()
        if current.filtered(lambda c: not c.outcome):
            reasons.append(self.env._('Some candidates are not classified yet.'))
        bad = current.filtered(lambda c: c.outcome in BLOCKING_OUTCOMES)
        if bad:
            reasons.append(self.env._('Could not process: %s') % ', '.join(
                f'{c.order_sn} ({c.outcome}{": " + c.message if c.message else ""})' for c in bad[:20]
            ))
        orphans = current.filtered(lambda c: c.outcome in MEMBER_OUTCOMES and not c.from_history)
        if orphans:
            reasons.append(self.env._(
                'Orders in the window found only via the secondary source, contradicting the history'
                ' scan: %s'
            ) % ', '.join(orphans[:20].mapped('order_sn')))
        members = current.filtered(lambda c: c.outcome in MEMBER_OUTCOMES)
        summary = self.env._(
            '%(members)s orders in the window, %(not_member)s outside the window, %(newer)s changed after the run',
            members=len(members),
            not_member=line.count_not_member + len(current.filtered(lambda c: c.outcome == 'not_member')),
            newer=line.count_newer + len(current.filtered(lambda c: c.outcome == 'newer')),
        )
        if reasons:
            line.write({
                'blocking_reason': '\n'.join(reasons),
                'outcome_summary': summary,
                'order_count': len(members),
            })
            line.store_id._shopee_notify(
                const.HOLD_TECH_ACTIVITY_TYPE, const.HOLD_TECH_ACTIVITY_SUMMARY,
                self.env._(
                    'Dense window %(lo)s..%(hi)s (%(status)s) has not been proven complete. Open "Recover Dense '
                    'Windows" for details.',
                    lo=line.lo,
                    hi=line.hi,
                    status=line.order_status,
                ),
            )
            return
        line.write({
            'state': 'resolved',
            'method': 'auto',
            'orders_since': l_date,
            'blocking_reason': False,
            'outcome_summary': summary,
            'order_count': len(members),
            'resolved_at': fields.Datetime.now(),
        })
        line.hold_id._shopee_try_release()
