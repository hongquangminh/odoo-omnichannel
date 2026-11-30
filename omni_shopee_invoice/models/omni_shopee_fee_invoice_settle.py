# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-function-docstring
"""Settlement confirmation, requeue and the job shell. The settlement itself is Task 9."""

import psycopg2.errors

from odoo import api, models
from odoo.exceptions import AccessError, UserError, ValidationError

# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.omni_shopee.exceptions import raise_transient_error

from ..const import ADVISORY_CLASS
from ..settlement_rules import decide_resolution

BUSINESS_ERRORS = (UserError, ValidationError, AccessError)
CONFIRMATION_RESET = {
    'confirmed_resolution': False, 'confirmed_variance': 0.0, 'confirmed_lines_digest': False,
    'confirmed_type_variances': False, 'confirmed_reason': False, 'confirmed_ack': False,
    'settle_job_uuid': False,
}


class ShopeeFeeInvoiceSettle(models.Model):
    """Confirm the settlement of a billed invoice and queue the job that does it."""

    _inherit = 'omni.shopee.fee.invoice'  # pylint: disable=consider-merging-classes-inherited

    @api.model
    def _job_prepare_context_before_enqueue_keys(self):
        # Without company_id the stored job reads env.company when it loads, which fails for a revoked company
        # before the job can run; with it the job loads and _check_job_actor refuses it.
        return tuple(super()._job_prepare_context_before_enqueue_keys()) + ('company_id',)

    def _job_scoped(self):
        """M1: run in the invoice's company whatever the caller's current one is. ``company_id`` is queue_job's own
        key (it fills ``queue.job.company_id`` and cannot be renamed), so it is dropped from the context here
        (L3): core and OCA code read it as a default and must not see it."""
        self.ensure_one()
        context = {key: value for key, value in self.env.context.items() if key != 'company_id'}
        # pylint: disable-next=context-overridden
        return self.with_context(context).with_company(self.company_id)  # replaces the context: a key must go

    def _check_job_actor(self):
        """The user who runs a settlement job (or a cancellation) must still be an accounting manager of the
        invoice's company with access to the invoice. A refusal is an ``AccessError`` outside any ``try``."""
        self._check_manager()
        for invoice in self:
            # Read only the company: a user who lost it cannot read the invoice itself.
            if invoice.sudo().company_id not in self.env.companies:
                raise AccessError(self.env._('The invoice does not belong to an allowed company.'))
        self.check_access('read')
        self.check_access('write')

    # -- locks: advisory -> invoice row -> escrows by id; never wait -----------------------------------
    def _shopee_invoice_advisory_lock(self):
        self.ensure_one()
        self.env.cr.execute('SELECT pg_try_advisory_xact_lock(%s, %s)', [ADVISORY_CLASS, self.store_id.id])
        if not self.env.cr.fetchone()[0]:
            # M3: no fixed delay — the job function's retry pattern drives the retries, so many workers
            # contending for one store do not exhaust the job after 5×30 s.
            raise_transient_error(self.env, self.env._(
                'Another invoice of this store is being settled or cancelled. Try again later.'), seconds=None)

    def _lock_invoice_row(self):
        self.ensure_one()
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(
                    'SELECT id FROM omni_shopee_fee_invoice WHERE id = %s FOR UPDATE NOWAIT', [self.id])
        except psycopg2.errors.LockNotAvailable:
            raise_transient_error(self.env, self.env._(
                'Invoice %(name)s is being processed. Try again later.', name=self.name), seconds=30)
        self.invalidate_recordset()

    def _lock_escrows(self, escrow_ids):
        """All escrows in ONE statement, ascending ``id``, ``NOWAIT``: a conflict with a payment posting or
        cancelling an escrow is a transient error, never a wait, so there is no deadlock."""
        if not escrow_ids:
            return
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(
                    'SELECT id FROM omni_shopee_escrow WHERE id = ANY(%s) ORDER BY id FOR UPDATE NOWAIT',
                    [sorted(set(escrow_ids))])
        except psycopg2.errors.LockNotAvailable:
            self._raise_escrow_busy()
        self.env['omni.shopee.escrow'].invalidate_model()

    def _raise_escrow_busy(self):
        raise_transient_error(self.env, self.env._(
            'An escrow of this invoice is being processed in another transaction. Try again later.'), seconds=None)

    # -- preview, confirmation -------------------------------------------------------------------------
    def _settlement_preview(self):
        self.ensure_one()
        figures = self._settlement_figures()
        currency = self.company_id.currency_id
        blockers = []
        if not figures['count'] or currency.compare_amounts(figures['D'], 0) <= 0:
            blockers.append(self.env._(
                'No fee line of the itemised list is on the books to offset (%(count)s lines, total %(total)s). '
                'For an invoice of a period before escrow was enabled, enter it as an ordinary bill.',
                count=figures['count'], total=currency.format(figures['D'])))
        own = self._own_account_types()
        if own:
            blockers.append(self.env._(
                'Fee types %(types)s are booked on their own account: this invoice cannot be settled.',
                types=', '.join(own)))
        decision = decide_resolution(figures['V'], figures['type_variances'],
                                     self.store_id._shopee_invoice_settings()['tolerance'], currency)
        return dict(figures, decision=decision, blockers=blockers)

    def _validate_resolution(self, decision, resolution, reason, ack):
        self.ensure_one()
        labels = dict(self._fields['confirmed_resolution']._description_selection(self.env))
        if decision['needs_ack'] and not ack:
            raise UserError(self.env._(
                'A fee type differs by more than the rounding tolerance: tick "I reviewed the difference per fee '
                'type" before confirming.'))
        reason = (reason or '').strip() or False
        if decision['mode'] == 'auto':
            if resolution and resolution != decision['resolution']:
                raise UserError(self.env._(
                    'The difference is within the tolerance: it is handled as "%(resolution)s" and cannot be '
                    'changed.', resolution=labels[decision['resolution']]))
            return decision['resolution'], reason
        chosen = resolution or 'carry_over'
        if chosen not in decision['choices']:
            raise UserError(self.env._(
                'The difference is above the tolerance: choose either to leave it open or to post it to the '
                'adjustment account.'))
        if chosen == 'write_off':
            if not reason:
                raise UserError(self.env._('Enter a reason to post the difference to the adjustment account.'))
            if not self.store_id._shopee_payment_settings()['adjustment_account']:
                raise UserError(self.env._('The Shopee adjustment account is not configured.'))
        return chosen, reason

    def _identity_key(self):
        self.ensure_one()
        return f'shopee_invoice_settle:{self.store_id.id}:{self.id}'

    def _settle_job(self):
        """The latest queue job of this invoice. The unstored ``Job`` that ``with_delay`` returns when an
        identical job is pending is not it: the stored row is found by ``identity_key``."""
        self.ensure_one()
        # Queue jobs are not readable by accountants; only the uuid and the state of the job are used.
        return self.env['queue.job'].sudo().search([('identity_key', '=', self._identity_key())],
                                                   order='id desc', limit=1)

    def action_confirm_settle(self, resolution=None, reason=None, ack=False):
        self.ensure_one()
        self._check_manager()
        self._lock_invoice_row()
        if self.state != 'billed':
            raise UserError(self.env._('Invoice %(name)s is not in the "Billed" state.', name=self.name))
        self._invoice_preflight()
        self.action_check_bill()
        if self.bill_problems:
            raise UserError(self.bill_problems)
        preview = self._settlement_preview()
        if preview['blockers']:
            raise UserError('\n'.join(preview['blockers']))
        chosen, why = self._validate_resolution(preview['decision'], resolution, reason, ack)
        self._store_expected(preview)
        self._sudo_internal().write({
            'state': 'settling', 'settle_error': False, 'confirmed_resolution': chosen,
            'confirmed_variance': preview['V'], 'confirmed_lines_digest': preview['digest'],
            'confirmed_type_variances': preview['type_variances'], 'confirmed_reason': why,
            'confirmed_ack': bool(ack)})
        # The job runs as the confirming user, in the invoice's company (no sudo, Q1).
        self.with_context(company_id=self.company_id.id).with_delay(
            identity_key=self._identity_key(),
            description=self.env._('Settle Shopee fee invoice %(name)s', name=self.name),
            max_retries=15,                                  # M3: 14 deferrals, 4×10 + 5×30 + 5×60 = 490 s (~8.2 min)
        )._shopee_invoice_settle()
        self._sudo_internal().write({'settle_job_uuid': self._settle_job().uuid})
        self.message_post(body=self.env._('Settlement confirmed (%(resolution)s). The job is queued.',
                                          resolution=dict(self._fields['confirmed_resolution']
                                                          ._description_selection(self.env))[chosen]))
        return True

    def action_requeue(self):
        """Back to "Billed", only when the job has failed or was cancelled (never while it may still run)."""
        self._check_manager()
        for invoice in self:
            invoice._lock_invoice_row()
            if invoice.state != 'settling':
                raise UserError(self.env._('Invoice %(name)s is not being settled.', name=invoice.name))
            job = invoice._settle_job()
            if job and job.state not in ('failed', 'cancelled'):
                raise UserError(self.env._(
                    'The settlement job is "%(state)s": the invoice goes back to "Billed" only when the job has '
                    'failed or was cancelled.', state=job.state))
            payable = invoice.bill_id.line_ids.filtered(lambda line: line.display_type == 'payment_term')
            if invoice.bill_id.state != 'draft' or payable.matched_debit_ids or payable.matched_credit_ids \
                    or invoice.settlement_ids.filtered(lambda item: not item.cancelled_at):
                raise UserError(self.env._(
                    'Bill %(bill)s is posted, reconciled or already settled: handle it by hand.',
                    bill=invoice.bill_id.display_name))
            invoice._sudo_internal().write(dict(CONFIRMATION_RESET, state='billed'))
            invoice.message_post(body=self.env._('Back to "Billed" (job: %(state)s).',
                                                 state=job.state if job else self.env._('cleaned up')))
        return True

    # -- the job ---------------------------------------------------------------------------------------
    def _shopee_invoice_settle(self):
        """Queue job: settle in ONE transaction. A business error returns the invoice to ``billed`` and writes
        nothing else; a busy lock or a serialization failure is transient (the job retries from scratch)."""
        self.ensure_one()
        self._check_job_actor()                      # outside the try: a lost right fails the job, it never settles
        invoice = self._job_scoped()                 # M1 + L3
        try:
            with invoice.env.cr.savepoint():
                invoice._settle_atomic()
        except (psycopg2.errors.SerializationFailure, psycopg2.errors.DeadlockDetected) as ex:
            raise_transient_error(invoice.env, invoice.env._(
                'Data conflict while settling (%(error)s). Retrying.', error=type(ex).__name__), seconds=30)
        except BUSINESS_ERRORS as ex:
            invoice.env['omni.store']._omni_reraise_if_transient(ex)    # empty recordset: no store read (P6)
            invoice._settle_failed(ex.args[0] if ex.args else str(ex))

    def _settle_failed(self, message):
        self._sudo_internal().write(dict(CONFIRMATION_RESET, state='billed', settle_error=message))
        self.message_post(body=self.env._('The settlement could not be done: %(message)s', message=message))

    def _settle_atomic(self):
        """Locks, checks, same data as confirmed. Task 9 extends this with ``super()``. Returns the figures, or
        ``None`` when there is nothing to do (the job ran twice or the invoice left ``settling``)."""
        self.ensure_one()
        self._shopee_invoice_advisory_lock()
        self._lock_invoice_row()
        if self.state != 'settling':
            return None
        self._check_manager()                                    # the job runs as the confirming user
        self._invoice_preflight()
        # M2: the figures are read before the escrow lock (same as XEDAP). The cursor's REPEATABLE READ snapshot
        # is taken at its first query, so a concurrent job that read before this one committed will see stale
        # figures; writing to a journal item this job updated raises SerializationFailure, so the job retries.
        figures = self._settlement_figures()
        self._lock_escrows(figures['lines'].escrow_id.ids)
        if not self.bill_id.exists():
            raise UserError(self.env._('The bill of the invoice no longer exists.'))
        currency = self.company_id.currency_id
        confirmed = self.confirmed_type_variances or {}
        same_types = set(figures['type_variances']) == set(confirmed) and all(
            not currency.compare_amounts(figures['type_variances'][fee_type], amount)
            for fee_type, amount in confirmed.items())
        if (figures['digest'] != self.confirmed_lines_digest
                or currency.compare_amounts(figures['V'], self.confirmed_variance) or not same_types):
            raise UserError(self.env._('The period data has changed: confirm again.'))
        return figures
