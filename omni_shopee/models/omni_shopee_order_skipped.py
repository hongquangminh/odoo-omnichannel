# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member
# pylint: disable=import-error,no-name-in-module
# pylint: disable=missing-class-docstring,missing-function-docstring
# pylint: disable=abstract-method,prefer-env-translation,translation-not-lazy
# pylint: disable=try-except-raise
"""Orders not imported because of the ship cut-off (spec 9.1)."""
from datetime import datetime, timedelta, timezone
import logging

import psycopg2.errors

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.queue_job.exception import RetryableJobError

from .. import ship_cutoff
from ..exceptions import format_safe_error

_logger = logging.getLogger(__name__)

REASONS = [
    ('shipped_before_cutoff', 'Handed to Carrier Before Cutoff'),
    ('unknown_ship_time', 'Shipped, Pickup Time Unknown'),
    ('multi_package', 'Multiple Packages'),
    ('before_cutover', 'Created Before Order Cutoff'),
    ('unknown_create_time', 'Order Creation Time Unknown'),
]
STATES = [
    ('pending_review', 'Awaiting Review'),
    ('auto_legacy', 'Legacy System (Automatic)'),
    ('confirmed_legacy', 'Legacy System (Accountant Confirmed)'),
    ('cutover_legacy', 'Legacy System (Order Cutoff)'),
    ('import_requested', 'Import into Odoo Requested'),
]
MAX_BULK_ACTION = 50
IMPORT_STATUSES = [
    ('waiting', 'Waiting for Data'),
    ('fetch_failed', 'Data Fetch Error'),
    ('failed_create_order', 'Sale Order Creation Error'),
    ('failed_pipeline', 'Order Processing Error'),
    ('in_progress', 'Processing'),
    ('imported', 'Imported'),
]
REOPEN_STATES = ('pending_review', 'auto_legacy')
ACCOUNTANT_GROUP = 'account.group_account_user'
REVIEW_OVERDUE_DAYS = 7


class OmniShopeeOrderSkipped(models.Model):
    _name = 'omni.shopee.order.skipped'
    _description = 'Shopee Orders Skipped at Migration'
    _inherit = ['mail.thread']
    _order = 'first_seen desc, id desc'
    _rec_name = 'order_sn'
    _check_company_auto = True

    _store_order_uniq = models.Constraint(
        'unique(store_id, order_sn)',
        'Each Shopee order can appear only once in the skipped-order list.',
    )

    store_id = fields.Many2one(
        comodel_name='omni.store', required=True, index=True, ondelete='cascade',
        readonly=True, check_company=True)
    company_id = fields.Many2one(
        'res.company', related='store_id.company_id', store=True, readonly=True, index=True)
    order_sn = fields.Char(string='Shopee Order Number', required=True, index=True, readonly=True)
    reason = fields.Selection(REASONS, required=True, readonly=True)
    order_status = fields.Char(string='Shopee Status', readonly=True)
    pickup_done_time = fields.Datetime(string='Pickup Time', readonly=True)
    first_seen = fields.Datetime(required=True, default=fields.Datetime.now, readonly=True)
    last_seen = fields.Datetime(readonly=True)
    state = fields.Selection(STATES, string='Decision', required=True, tracking=True, readonly=True)
    legacy_confirmed_by = fields.Many2one('res.users', string='Confirmed by Accountant', readonly=True)
    legacy_confirmed_at = fields.Datetime(string='Confirmed at', readonly=True)
    legacy_evidence = fields.Text(string='Review Evidence', readonly=True)
    import_requested_by = fields.Many2one('res.users', readonly=True)
    import_requested_at = fields.Datetime(string='Import Requested at', readonly=True)
    import_fetch_error = fields.Text(string='Data Fetch Error', readonly=True)
    input_record_id = fields.Many2one(
        comodel_name='omni.input.record', compute='_compute_input_record_id')
    input_file_id = fields.Many2one(
        comodel_name='omni.input.record', compute='_compute_input_record_id')
    import_status = fields.Selection(
        IMPORT_STATUSES, string='Import Progress', compute='_compute_import_status')
    input_record_last_error = fields.Text(
        string='Input File Processing Error', compute='_compute_import_status',
        help="Detailed error from the input file's sale order creation job.")
    order_state_error = fields.Text(
        string='Order Status Processing Error', compute='_compute_import_status',
        help='Detailed error from sale order status processing.')
    is_review_overdue = fields.Boolean(string='Awaiting Review for Over 7 Days', compute='_compute_is_review_overdue')

    def write(self, vals):
        if not self.env.su:
            raise AccessError(self.env._('The skipped-order list cannot be edited directly.'))
        return super().write(vals)

    @api.private
    def _shopee_lookup_input_records(self):
        """Checked private helper: return map (store_id, order_sn) -> input_record_id."""
        self.sudo(False).check_access('read')
        # sudo: read linked omni.input.record rows after verifying caller read access on skipped orders.
        records = self.env['omni.input.record'].sudo().search([
            ('store_id', 'in', self.store_id.ids),
            ('name', 'in', self.mapped('order_sn')),
        ])
        return {(r.store_id.id, r.name): r.id for r in records}

    @api.private
    def _compute_input_record_id(self):
        self.sudo(False).check_access('read')
        by_key = self._shopee_lookup_input_records()
        for rec in self:
            rec_id = by_key.get((rec.store_id.id, rec.order_sn), False)
            rec.input_record_id = rec_id
            rec.input_file_id = rec_id

    @api.private
    def _shopee_lookup_import_status_data(self):
        """Checked private helper: return map row_id -> (status, last_error, state_error)."""
        self.sudo(False).check_access('read')
        result = {}
        for rec in self:
            if rec.state != 'import_requested':
                result[rec.id] = (False, False, False)
                continue
            # sudo: non-manager users may lack omni.input.record read ACL; read status for display.
            input_rec = rec.input_record_id.sudo()
            order = input_rec.order_id if input_rec else False
            last_error = (input_rec and input_rec.last_error) or False
            state_error = (order and order.omni_state_error) or False

            if not input_rec:
                status = 'fetch_failed' if rec.import_fetch_error else 'waiting'
            elif order and order.omni_state_error:
                status = 'failed_pipeline'
            elif not order and input_rec.state == 'failed':
                status = 'failed_create_order'
            elif order and input_rec.state == 'done':
                status = 'imported'
            else:
                status = 'in_progress'
            result[rec.id] = (status, last_error, state_error)
        return result

    @api.private
    def _compute_import_status(self):
        self.sudo(False).check_access('read')
        status_data = self._shopee_lookup_import_status_data()
        for rec in self:
            status, last_error, state_error = status_data.get(rec.id, (False, False, False))
            rec.import_status = status
            rec.input_record_last_error = last_error
            rec.order_state_error = state_error

    def _compute_is_review_overdue(self):
        limit = fields.Datetime.now() - timedelta(days=REVIEW_OVERDUE_DAYS)
        for rec in self:
            rec.is_review_overdue = bool(rec.state == 'pending_review' and rec.first_seen and rec.first_seen < limit)

    def _shopee_check_operational(self):
        """Operational actions: Omni User or Omni Manager."""
        if not (self.env.user.has_group('omni_core.group_omni_user')
                or self.env.user.has_group('omni_core.group_omni_manager')):
            raise AccessError(self.env._('Only Omni users or administrators may perform this action.'))
        self.sudo(False).check_access('read')

    def _shopee_check_accountant(self):
        """Accounting decisions: Accountant or Omni Manager."""
        if not (self.env.user.has_group(ACCOUNTANT_GROUP)
                or self.env.user.has_group('omni_core.group_omni_manager')):
            raise AccessError(self.env._('Only accountants or administrators may perform this action.'))
        self.sudo(False).check_access('read')

    def action_open_confirm_wizard(self):
        return self._shopee_confirm_wizard_action('confirm')

    def action_open_unconfirm_wizard(self):
        return self._shopee_confirm_wizard_action('unconfirm')

    def _shopee_confirm_wizard_action(self, mode):
        self._shopee_check_accountant()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'omni.shopee.order.skipped.confirm',
            'views': [(False, 'form')],
            'target': 'new',
            'context': {
                'default_mode': mode,
                'default_skipped_ids': self.ids,
            },
        }

    def _shopee_confirm_legacy(self, evidence):
        """KT checked legacy system: lock the row."""
        self._shopee_check_accountant()
        evidence = (evidence or '').strip()
        if not evidence:
            raise UserError(self.env._(
                'Enter review evidence (for example, a delivery or revenue document number from the'
                ' legacy system).'
            ))
        wrong = self.filtered(lambda r: r.state not in REOPEN_STATES)
        if wrong:
            raise UserError(self.env._(
                'Only orders awaiting review or automatically assigned to the legacy system can be '
                'confirmed: %s'
            ) % ', '.join(wrong.mapped('order_sn')))
        # sudo: skipped orders are read-only for users; technical write after manager/state validation.
        self.sudo().write({'state': 'confirmed_legacy', 'legacy_confirmed_by': self.env.uid,
                           'legacy_confirmed_at': fields.Datetime.now(), 'legacy_evidence': evidence})
        # sudo: post audit trail message on read-only skipped order rows as the acting user.
        for rec in self.sudo():
            rec.message_post(body=self.env._('Confirmed as belonging to the legacy system. Evidence: %s') % evidence,
                             author_id=self.env.user.partner_id.id)

    def _shopee_unconfirm_legacy(self, reason):
        """Undo confirmation."""
        self._shopee_check_accountant()
        reason = (reason or '').strip()
        if not reason:
            raise UserError(self.env._('Enter a reason for undoing the confirmation.'))
        wrong = self.filtered(lambda r: r.state != 'confirmed_legacy')
        if wrong:
            raise UserError(self.env._('Only orders confirmed as belonging to the legacy system can be unconfirmed: %s')
                            % ', '.join(wrong.mapped('order_sn')))
        # sudo: skipped orders are read-only for users; technical write after manager/state validation.
        self.sudo().write({'state': 'pending_review', 'legacy_confirmed_by': False, 'legacy_confirmed_at': False,
                           'legacy_evidence': False})
        # sudo: post audit trail message on read-only skipped order rows as the acting user.
        for rec in self.sudo():
            rec.message_post(body=self.env._('Legacy-system confirmation undone. Reason: %s') % reason,
                             author_id=self.env.user.partner_id.id)

    def _shopee_check_bulk_limit(self):
        if len(self) > MAX_BULK_ACTION:
            raise UserError(self.env._(
                'At most %(limit)s skipped orders can be processed at once; %(count)s are selected.',
                limit=MAX_BULK_ACTION,
                count=len(self),
            ))

    def action_import_order(self):
        """Operational: import this skipped order into Odoo."""
        self._shopee_check_operational()
        self._shopee_check_bulk_limit()
        locked = self.filtered(lambda r: r.state == 'confirmed_legacy')
        if locked:
            raise UserError(self.env._(
                'Order %s was confirmed by an accountant as belonging to the legacy system; undo '
                'the confirmation before importing.'
            ) % ', '.join(locked.mapped('order_sn')))
        for rec in self.filtered(lambda r: r.state in REOPEN_STATES):
            rec._shopee_request_import(user=self.env.user)
            rec.sudo(False)._shopee_fetch_order()
        return True

    @api.private
    def _shopee_fetch_order(self):
        self.ensure_one()
        self.sudo(False).check_access('read')
        self.store_id.sudo(False).check_access('read')
        error = False
        try:
            with self.env.cr.savepoint():
                input_record = self.store_id.sudo(False)._omni_import_order(self.order_sn)
            if not input_record:
                error = self.env._('Shopee did not return data for order %s.') % self.order_sn
        except (
            RetryableJobError,
            psycopg2.errors.SerializationFailure,
            psycopg2.errors.DeadlockDetected,
            psycopg2.errors.LockNotAvailable,
        ):
            raise
        except Exception as ex:  # shown on the row, "Thử lại" runs it again  # pylint: disable=broad-exception-caught
            if self.env.context.get('job_uuid'):
                self.store_id.sudo(False)._omni_reraise_if_transient(ex)
            _logger.warning(
                'Shopee "%s": import of skipped order %s failed: %s',
                self.store_id.sudo(False).name,
                self.order_sn,
                format_safe_error(ex),
                exc_info=True,
            )
            error = format_safe_error(ex)
        # sudo: skipped orders are read-only for users; technical write to store import fetch error.
        self.sudo().write({'import_fetch_error': error and f'{fields.Datetime.now()} UTC: {error}'})

    def action_retry_import(self):
        """Re-run the step that failed."""
        self._shopee_check_operational()
        self._shopee_check_bulk_limit()
        retried, failed, skipped = 0, 0, 0
        for rec in self:
            status = rec.import_status
            if status == 'fetch_failed':
                rec.sudo(False)._shopee_fetch_order()
                succeeded = not rec.import_fetch_error
            elif status == 'failed_create_order' and rec.input_record_id:
                succeeded = bool(rec.input_record_id.sudo(False).action_retry())
            elif status == 'failed_pipeline' and rec.input_record_id and rec.input_record_id.order_id:
                succeeded = bool(rec.input_record_id.order_id.sudo(False).action_omni_retry_status())
            else:
                skipped += 1
                continue
            retried += int(succeeded)
            failed += int(not succeeded)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': self.env._('Retry Skipped Shopee Orders'),
                'message': self.env._(
                    '%(retried)s order(s) retried; %(failed)s failed; %(skipped)s skipped.',
                    retried=retried, failed=failed, skipped=skipped,
                ),
                'type': 'warning' if (failed or not retried) else 'success',
                'sticky': bool(failed),
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }

    @api.model
    def _shopee_seen_vals(self, detail):
        pickup = ship_cutoff.as_epoch(detail.get('pickup_done_time'))
        return {
            'last_seen': fields.Datetime.now(),
            'order_status': detail.get('order_status') or False,
            'pickup_done_time': datetime.fromtimestamp(pickup, tz=timezone.utc).replace(tzinfo=None)
            if pickup else False,
        }

    @api.private
    def _shopee_touch(self, detail):
        """Refresh what Shopee says now; the conclusion (state) is left alone."""
        self.sudo(False).check_access('read')
        # sudo: skipped orders are read-only for users; technical write after read access check.
        self.sudo().write(self._shopee_seen_vals(detail))

    @api.private
    def _shopee_request_import(self, detail=None, user=False):
        """The order is to be imported."""
        self.sudo(False).check_access('read')
        vals = self._shopee_seen_vals(detail) if detail else {}
        vals.update(state='import_requested', import_requested_by=user.id if user else False,
                    import_requested_at=fields.Datetime.now(), import_fetch_error=False)
        # sudo: skipped orders are read-only for users; technical write to mark import requested.
        self.sudo().write(vals)

    @api.model
    @api.private
    def _shopee_record_skip(self, store, order_sn, detail, decision, row=None):
        """Insert or update the row of an order the filter skips."""
        store.sudo(False).check_access('read')
        if row:
            row.sudo(False).check_access('read')
            vals = self._shopee_seen_vals(detail) if detail else {'last_seen': fields.Datetime.now()}
            if row.state in REOPEN_STATES or decision.reason == 'before_cutover':
                vals.update(reason=decision.reason, state=decision.state)
            # sudo: skipped orders are read-only for users; technical update from cutover gate.
            row.sudo().write(vals)
            return row
        vals = self._shopee_seen_vals(detail)
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                # sudo: skipped orders are read-only for users; technical create from cutover gate.
                created = self.sudo().with_context(mail_create_nolog=True).create(dict(
                    vals, store_id=store.id, order_sn=order_sn, reason=decision.reason,
                    state=decision.state, first_seen=vals['last_seen']))
                self.env.flush_all()
                return created
        except psycopg2.errors.UniqueViolation as ex:
            cname = ex.diag.constraint_name or ''
            if cname and 'store' not in cname and 'order' not in cname:
                raise
        # sudo: skipped orders are read-only for users; re-read concurrently inserted row after UniqueViolation.
        row = self.sudo().search([('store_id', '=', store.id), ('order_sn', '=', order_sn)], limit=1)
        if not row:
            _logger.info('Shopee "%s": skipped row of order %s written concurrently, retrying',
                         store.name, order_sn)
            if self.env.context.get('job_uuid'):
                raise RetryableJobError(self.env._(
                    'Shopee order %s was just added to the skipped-order list by another task; try again later.',
                    order_sn))
            raise UserError(self.env._(
                'Shopee order %s was just added to the skipped-order list by another task; try again later.', order_sn))
        return self._shopee_record_skip(store, order_sn, detail, decision, row=row)
