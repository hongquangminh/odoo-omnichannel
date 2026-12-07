# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,too-many-public-methods
# pylint: disable=import-error,no-name-in-module,too-many-locals,too-many-statements,no-member,keyword-arg-before-vararg
"""Settlement confirmation, requeue and the job shell (real queue jobs, no fabricated job_uuid)."""

from contextlib import closing, contextmanager
from unittest.mock import patch

import psycopg2.errors

from odoo import SUPERUSER_ID, api
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.sql_db import db_connect
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger

from odoo.addons.queue_job.controllers.main import RunJobController
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job

from odoo.addons.omni_core.tests.common import create_store_without_default_products

from ..const import ADVISORY_CLASS
from .common import BUYER_VAT, ShopeeInvoiceCase, unlink_stores_with_actions


class TestInvoiceConfirm(ShopeeInvoiceCase):

    def _confirm(self, invoice, **kwargs):
        return invoice.with_user(self.manager).action_confirm_settle(**kwargs)

    def _key(self, invoice):
        return f'shopee_invoice_settle:{self.shopee_store.id}:{invoice.id}'

    def _jobs(self, invoice):
        return self.env['queue.job'].sudo().search([('identity_key', '=', self._key(invoice))])

    def _stored_job(self, invoice):
        """The job ``action_confirm_settle`` queued, loaded by its stored UUID (as a worker would)."""
        self.assertTrue(invoice.settle_job_uuid)
        return Job.load(self.env, invoice.settle_job_uuid)

    def _entries(self):
        return self.env['account.move'].search_count([])

    # -- preview and confirmation ----------------------------------------------------------------------
    def test_preview_shows_the_figures_and_the_decision(self):
        invoice, _fees = self.billed_case()
        preview = invoice._settlement_preview()
        self.assertEqual((preview['D'], preview['G'], preview['R'], preview['V'], preview['count']),
                         (1620000, 1620000, 0, 0, 3))
        self.assertEqual(preview['decision']['resolution'], 'none')
        self.assertEqual(preview['blockers'], [])

    def test_refunds_enter_v_but_not_the_decision(self):
        # commission listed 1,180,000 with 100,000 given back: G_T 1,080,000, B_T 1,180,000, R 100,000
        invoice, _fees = self.billed_case(commission=1180000, listed=(1180000, 324000, 216000), refunds=((0, 100000),))
        preview = invoice._settlement_preview()
        self.assertEqual((preview['G'], preview['R'], preview['D'], preview['V']), (1620000, 100000, 1720000, 0))
        self.assertEqual(preview['decision']['resolution'], 'none')

    def test_confirm_snapshots_enqueues_one_job_and_sets_settling(self):
        invoice, _fees = self.billed_case()
        digest = invoice._settlement_figures()['digest']
        self._confirm(invoice)
        self.assertEqual(invoice.state, 'settling')
        self.assertEqual((invoice.confirmed_resolution, invoice.confirmed_variance), ('none', 0))
        self.assertEqual(invoice.confirmed_lines_digest, digest)
        self.assertEqual(invoice.confirmed_type_variances, {'commission': 0, 'service': 0, 'transaction': 0})
        self.assertEqual(invoice.expected_total, 1620000)                       # the expected amounts are snapshotted
        jobs = self._jobs(invoice)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs.state, 'pending')
        self.assertEqual(invoice.settle_job_uuid, jobs.uuid)
        self.assertEqual(jobs.user_id, self.manager)                            # the job runs as the confirming user

    def test_double_confirmation_makes_one_job(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        with self.assertRaises(UserError):
            self._confirm(invoice)
        self.assertEqual(len(self._jobs(invoice)), 1)

    def test_only_a_manager_confirms(self):
        invoice, _fees = self.billed_case()
        with self.assertRaises(AccessError):
            invoice.with_user(self.accountant).action_confirm_settle()
        self.assertEqual(invoice.state, 'billed')

    def test_confirmation_is_blocked_with_a_named_reason(self):
        invoice, _fees = self.billed_case()
        line = invoice.bill_id.invoice_line_ids.filtered(lambda item: item.display_type == 'product')[0]
        line.price_unit += 7                                   # the draft bill was edited
        with self.assertRaises(UserError) as bill_problem:
            self._confirm(invoice)
        self.assertIn('Untaxed', str(bill_problem.exception))
        line.price_unit -= 7
        with patch.object(type(self.shopee_store), '_shopee_invoice_currency_name', return_value='USD'), \
                self.assertRaises(UserError):
            self._confirm(invoice)
        self.assertEqual(invoice.state, 'billed')

    def test_no_candidates_is_refused(self):
        invoice = self.make_invoice()                      # the list names invented orders: nothing on the books
        invoice.with_user(self.accountant).action_create_bill()
        with self.assertRaises(UserError) as ctx:
            self._confirm(invoice)
        self.assertIn('No fee line', str(ctx.exception))

    def test_a_non_positive_d_is_refused(self):
        # a refund inside the escrow larger than the fee leaves D <= 0
        fee = self.make_fee('commission', 1000, state='ready')
        self.make_fee('commission', -5000, escrow=fee.escrow_id)
        invoice = self.make_invoice(rows=[(fee.escrow_id.order_sn, 'commission', 1080000)])
        invoice.with_user(self.accountant).action_create_bill()
        self.assertEqual(invoice._settlement_figures()['D'], -4000)
        with self.assertRaises(UserError) as ctx:
            self._confirm(invoice)
        self.assertIn('No fee line', str(ctx.exception))

    def test_a_fee_type_on_its_own_account_blocks(self):
        invoice, _fees = self.billed_case()
        self.shopee_store.shopee_fee_account_transaction_id = self.adjust
        with self.assertRaises(UserError):
            self._confirm(invoice)

    def test_resolution_rules(self):
        invoice, _fees = self.billed_case(transaction=100000)       # V = +116,000 (> tolerance): the manager chooses
        with self.assertRaises(UserError):
            self._confirm(invoice, resolution='rounding', ack=True)           # not allowed above the tolerance
        with self.assertRaises(UserError):
            self._confirm(invoice, resolution='write_off', ack=True)          # reason missing
        with self.assertRaises(UserError):
            self._confirm(invoice, resolution='write_off', reason='x', ack=False)   # a type is off by > tolerance
        self.shopee_store.shopee_adjustment_account_id = False
        with self.assertRaises(UserError):
            self._confirm(invoice, resolution='write_off', reason='Shopee undercharged', ack=True)
        self.shopee_store.shopee_adjustment_account_id = self.adjust
        self._confirm(invoice, ack=True)                                      # carry_over is the default
        self.assertEqual((invoice.state, invoice.confirmed_resolution, invoice.confirmed_variance),
                         ('settling', 'carry_over', 116000))

    def test_write_off_keeps_the_reason(self):
        invoice, _fees = self.billed_case(transaction=100000)
        self._confirm(invoice, resolution='write_off', reason='Shopee undercharged', ack=True)
        self.assertEqual((invoice.confirmed_resolution, invoice.confirmed_reason, invoice.confirmed_ack),
                         ('write_off', 'Shopee undercharged', True))

    def test_small_variance_is_rounded_automatically_but_acknowledgement_is_still_required(self):
        invoice, _fees = self.billed_case(commission=1080000 + 1000, service=324000 - 995)
        # V = Σ V_T = −1,000 + 995 + 0 = −5: the total is small, two types are not
        with self.assertRaises(UserError):
            self._confirm(invoice)
        self._confirm(invoice, ack=True)
        self.assertEqual((invoice.confirmed_resolution, invoice.confirmed_variance), ('rounding', -5))

    def test_the_job_function_is_registered(self):
        record = self.env.ref('omni_shopee_invoice.job_function_shopee_invoice_settle')
        self.assertEqual(record.method, '_shopee_invoice_settle')
        self.assertEqual(record.model_id.model, 'omni.shopee.fee.invoice')
        self.assertEqual(record.channel_id, self.env.ref('omni_shopee.channel_shopee'))

    # -- requeue ---------------------------------------------------------------------------------------
    def test_requeue_only_when_the_job_has_failed_or_was_cancelled(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        with self.assertRaises(UserError):
            invoice.with_user(self.manager).action_requeue()                  # job still pending
        for state in ('started', 'enqueued'):
            self.env.cr.execute("UPDATE queue_job SET state = %s WHERE identity_key = %s", [state, self._key(invoice)])
            self.env['queue.job'].invalidate_model()
            with self.subTest(state=state), self.assertRaises(UserError):
                invoice.with_user(self.manager).action_requeue()
        with self.assertRaises(AccessError):
            invoice.with_user(self.accountant).action_requeue()
        self.env.cr.execute("UPDATE queue_job SET state = 'failed' WHERE identity_key = %s", [self._key(invoice)])
        self.env['queue.job'].invalidate_model()
        invoice.with_user(self.manager).action_requeue()
        self.assertEqual((invoice.state, invoice.confirmed_resolution, invoice.settle_job_uuid),
                         ('billed', False, False))
        self._confirm(invoice)                                                # a new confirmation makes a new job
        self.assertEqual(len(self._jobs(invoice)), 2)

    def test_requeue_when_the_cancelled_job_was_cleaned_up(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        self.env.cr.execute("UPDATE queue_job SET state = 'cancelled' WHERE identity_key = %s", [self._key(invoice)])
        self.env['queue.job'].invalidate_model()
        self._jobs(invoice).unlink()
        invoice.with_user(self.manager).action_requeue()
        self.assertEqual(invoice.state, 'billed')

    # -- job front half --------------------------------------------------------------------------------
    def test_a_job_delivered_twice_or_after_the_invoice_left_settling_does_nothing(self):
        invoice, _fees = self.billed_case()
        self.assertIsNone(invoice.with_user(self.manager)._settle_atomic())   # still billed
        self._confirm(invoice)
        invoice._sudo_internal().write({'state': 'settled'})
        self.assertIsNone(invoice.with_user(self.manager)._settle_atomic())
        self.assertEqual(invoice.state, 'settled')

    def test_changed_candidates_send_the_invoice_back_even_when_the_total_is_unchanged(self):
        invoice, fees = self.billed_case()
        self._confirm(invoice)
        self.reconcile_partly(fees[0], 1080000)                                # taken by hand: out of the set
        escrow = fees[0].escrow_id
        escrow._sudo_unfrozen().state = 'ready'                                # the settled escrow is frozen: open it
        self.make_fee('commission', 1080000, escrow=escrow)                    # same order, same total, other item
        self.assertEqual(invoice._settlement_figures()['D'], 1620000)
        invoice.with_user(self.manager)._shopee_invoice_settle()
        self.assertEqual(invoice.state, 'billed')
        self.assertIn('The period data has changed', invoice.settle_error)
        self.assertFalse(invoice.confirmed_lines_digest)

    def test_changed_configuration_between_confirmation_and_job(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        self.company.tax_calculation_rounding_method = 'round_globally'
        invoice.with_user(self.manager)._shopee_invoice_settle()
        self.assertEqual(invoice.state, 'billed')
        self.assertIn('round_per_line', invoice.settle_error)

    def test_a_changed_company_tax_id_blocks_the_confirmation_and_the_job(self):
        invoice, _fees = self.billed_case()
        self.company.partner_id.vat = '0300000077'
        with self.assertRaises(UserError) as ctx:
            self._confirm(invoice)
        self.assertIn('Buyer tax ID', str(ctx.exception))
        self.company.partner_id.vat = BUYER_VAT
        self._confirm(invoice)
        self.company.partner_id.vat = '0300000077'
        invoice.with_user(self.manager)._shopee_invoice_settle()
        self.assertEqual(invoice.state, 'billed')
        self.assertIn('Buyer tax ID', invoice.settle_error)

    def test_items_changed_between_confirmation_and_job(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        self.env.cr.execute('UPDATE omni_shopee_fee_invoice_item SET billed_amount = billed_amount + 1 WHERE id = %s',
                            [invoice.item_ids[0].id])
        self.env.invalidate_all()
        invoice.with_user(self.manager)._shopee_invoice_settle()
        self.assertEqual(invoice.state, 'billed')
        self.assertIn('changed outside the import flow', invoice.settle_error)

    def test_a_manual_call_outside_a_job_gives_a_message_not_a_retry(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        with patch.object(type(invoice), '_settle_atomic', side_effect=psycopg2.errors.SerializationFailure()), \
                self.assertRaises(UserError):
            invoice.with_user(self.manager)._shopee_invoice_settle()
        self.assertEqual(invoice.state, 'settling')

    def test_the_job_runs_only_for_a_manager(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        self.env.flush_all()
        self.env.cr.precommit.run()                                            # tracking = precommit hook
        invoice.invalidate_recordset()
        history = (invoice.message_ids.ids, len(invoice.settlement_ids))
        # The user who confirmed loses the manager group (keeps the accounting group and the company).
        self.manager.write({'group_ids': [Command.unlink(self.env.ref('account.group_account_manager').id)]})
        job = self._stored_job(invoice)
        self.assertEqual(job.env.uid, self.manager.id)                         # not the accountant, not a given env
        # assertRaises rolls its block back, so "nothing was written" is also checked at the source: the failure
        # handler (which would flip the invoice to ``billed``) must not even be reached.
        with patch.object(type(invoice), '_settle_failed', autospec=True) as handler, \
                self.assertRaises(AccessError):
            job.perform()
        handler.assert_not_called()
        invoice.invalidate_recordset()
        self.assertEqual(invoice.state, 'settling')
        self.assertFalse(invoice.settle_error)
        self.assertEqual(invoice.bill_id.state, 'draft')
        self.env.flush_all()
        self.env.cr.precommit.run()
        invoice.invalidate_recordset()
        self.assertEqual((invoice.message_ids.ids, len(invoice.settlement_ids)), history)

    # -- locks, with the real stored job -----------------------------------------------------------------
    def test_a_busy_advisory_lock_is_transient_in_a_job_and_a_message_in_the_ui(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        job = self._stored_job(invoice)
        other = db_connect(self.env.cr.dbname).cursor()
        try:
            other.execute('SELECT pg_advisory_xact_lock(%s, %s)', [ADVISORY_CLASS, self.shopee_store.id])
            with self.assertRaises(RetryableJobError):
                job.perform()
            self.assertEqual(invoice.state, 'settling')                        # nothing changed, the job retries
            with self.assertRaises(UserError):
                invoice.with_user(self.manager)._shopee_invoice_advisory_lock()
        finally:
            other.rollback()
            other.close()

    def test_locks_are_taken_in_order_and_escrows_by_id_in_one_statement(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        statements = []
        real_execute = self.env.cr.execute

        def spy(query, params=None, *args, **kwargs):
            text = str(query)
            if 'pg_try_advisory_xact_lock' in text or 'FOR UPDATE NOWAIT' in text:
                statements.append((text, params))
            return real_execute(query, params, *args, **kwargs)

        with patch.object(self.env.cr, 'execute', side_effect=spy):
            invoice.with_user(self.manager)._settle_atomic()
        kinds = ['advisory' if 'advisory' in text else ('invoice' if 'omni_shopee_fee_invoice' in text else 'escrow')
                 for text, _params in statements]
        self.assertEqual(kinds[:3], ['advisory', 'invoice', 'escrow'])
        self.assertEqual(kinds.count('escrow'), 1)
        escrow_ids = statements[kinds.index('escrow')][1][0]
        self.assertEqual(escrow_ids, sorted(escrow_ids))
        self.assertEqual(len(escrow_ids), 3)

    def test_a_row_lock_that_cannot_be_taken_is_transient(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        job = self._stored_job(invoice)
        real_execute = self.env.cr.execute

        def fail_on_escrows(query, params=None, *args, **kwargs):
            if 'FOR UPDATE NOWAIT' in str(query) and 'omni_shopee_escrow' in str(query):
                raise psycopg2.errors.LockNotAvailable()
            return real_execute(query, params, *args, **kwargs)

        with patch.object(self.env.cr, 'execute', side_effect=fail_on_escrows), \
                self.assertRaises(RetryableJobError) as busy:
            job.perform()
        self.assertIsNone(busy.exception.seconds)                           # the retry pattern sets the delay
        self.assertEqual(invoice.state, 'settling')

    def test_a_serialization_failure_is_transient(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        job = self._stored_job(invoice)
        with patch.object(type(invoice), '_settle_atomic', side_effect=psycopg2.errors.SerializationFailure()), \
                self.assertRaises(RetryableJobError):
            job.perform()
        self.assertEqual(invoice.state, 'settling')

    # -- the job as the confirming manager (an accounting manager without the Omnichannel group) -----------
    def test_confirm_queues_job_with_real_user_and_invoice_description(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        queued = self._jobs(invoice)
        self.assertEqual(queued.user_id, self.manager)
        self.assertEqual(queued.identity_key, f'shopee_invoice_settle:{self.shopee_store.id}:{invoice.id}')
        self.assertIn(invoice.name, queued.name)
        self.assertNotIn(self.shopee_store.name, queued.name)
        self.assertEqual(queued.company_id, self.company)
        self.assertEqual(queued.channel, 'root.shopee')
        job = self._stored_job(invoice)
        self.assertEqual(job.env.uid, self.manager.id)
        self.assertFalse(job.env.su)
        self.assertEqual(job.company_id, self.company.id)
        self.assertEqual(job.env.company, self.company)

    def test_business_error_returns_to_billed_for_manager_without_store_read(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        self.company.tax_calculation_rounding_method = 'round_globally'
        job = self._stored_job(invoice)
        entries = self._entries()
        job.perform()
        invoice.invalidate_recordset()
        self.assertEqual(invoice.state, 'billed')
        self.assertIn('round_per_line', invoice.settle_error)
        self.assertEqual(self._entries(), entries)

    def test_transient_error_keeps_settling_for_manager_without_store_read(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        job = self._stored_job(invoice)
        with patch.object(type(invoice), '_settle_atomic', side_effect=psycopg2.errors.SerializationFailure()), \
                self.assertRaises(RetryableJobError):
            job.perform()
        invoice.invalidate_recordset()
        self.assertEqual(invoice.state, 'settling')
        self.assertFalse(invoice.settle_error)

    def test_transient_classifier_gets_empty_store_recordset(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        self.company.tax_calculation_rounding_method = 'round_globally'
        job = self._stored_job(invoice)
        with patch.object(type(self.env['omni.store']), '_omni_reraise_if_transient', autospec=True) as classify:
            job.perform()
        classify.assert_called_once()
        store_arg = classify.call_args.args[0]
        self.assertEqual(store_arg._name, 'omni.store')
        self.assertFalse(store_arg)                                    # empty: the manager cannot read the store
        invoice.invalidate_recordset()
        self.assertEqual(invoice.state, 'billed')

    def test_rerunning_a_job_after_the_invoice_left_settling_changes_nothing(self):
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        uuid = invoice.settle_job_uuid
        self.env.cr.execute("UPDATE queue_job SET state = 'failed' WHERE uuid = %s", [uuid])
        self.env['queue.job'].invalidate_model()
        invoice.with_user(self.manager).action_requeue()
        entries = self._entries()
        for state in ('billed', 'settled'):
            with self.subTest(state=state):
                if state == 'settled':
                    invoice._sudo_internal().write({'state': 'settled'})
                Job.load(self.env, uuid).perform()
                invoice.invalidate_recordset()
                self.assertEqual(invoice.state, state)
                self.assertFalse(invoice.settle_error)
                self.assertEqual(self._entries(), entries)

    def test_a_busy_store_lock_retries_on_the_function_pattern_not_a_fixed_delay(self):
        """M3: the settle job function carries the retry pattern, and the transient errors of the job leave the
        delay to it (an explicit ``seconds`` would override the pattern)."""
        invoice, _fees = self.billed_case()
        self._confirm(invoice)
        job = self._stored_job(invoice)
        self.assertEqual((job.max_retries, job.job_config.retry_pattern), (15, {1: 10, 5: 30, 10: 60}))
        other = db_connect(self.env.cr.dbname).cursor()                       # the store is busy in another session
        try:
            other.execute('SELECT pg_advisory_xact_lock(%s, %s)', [ADVISORY_CLASS, self.shopee_store.id])
            with self.assertRaises(RetryableJobError) as busy:
                job.perform()
        finally:
            other.rollback()
            other.close()
        self.assertIsNone(busy.exception.seconds)
        delays = []
        for retry in (1, 4, 5, 9, 10, 14):
            job.retry = retry
            delays.append(job._get_retry_seconds(busy.exception.seconds))
        self.assertEqual(delays, [10, 10, 30, 30, 60, 60])

    # -- a committed job whose user lost the company (independent cursors, cleaned in ``finally``) -----------
    @contextmanager
    def _cursor_env(self):
        with closing(db_connect(self.env.cr.dbname).cursor()) as cr:         # close() rolls back what is uncommitted
            yield api.Environment(cr, SUPERUSER_ID, {})

    @mute_logger('odoo.addons.queue_job.controllers.main')
    def test_lost_company_access_makes_the_committed_job_fail_and_recoverable(self):
        """The job's user loses the invoice company after the confirmation: the committed job fails (a lost right
        never settles), the invoice stays ``settling`` and nothing else changes; another manager of the company
        requeues it. Only what the failure path needs is committed, and all of it is removed in ``finally``."""
        ids = {}
        try:
            with self._cursor_env() as env:
                company = env.ref('base.main_company')
                # Not ``res.company.create``: it links the superuser to the new company, a row the test's own
                # (uncommitted) setUp already holds, so the independent cursor would wait on it forever.
                other_partner = env['res.partner'].create({'name': 'Task 8 lost company other'})
                env.cr.execute(
                    "INSERT INTO res_company (active, sequence, name, partner_id, currency_id, fiscalyear_last_day, "
                    "fiscalyear_last_month, account_price_include, inventory_period, horizon_days, picking_policy, "
                    "sale_invoice_policy, security_lead) VALUES (true, 10, %s, %s, %s, 31, '12', "
                    "'tax_included', 'manual', 365, 'direct', 'order', 0) RETURNING id",
                    ['Task 8 lost company other', other_partner.id, company.currency_id.id])
                other_id = env.cr.fetchone()[0]
                env.invalidate_all()
                other = env['res.company'].browse(other_id)
                ids.update(other=other.id, other_partner=other_partner.id)
                group = 'account.group_account_manager'
                lost = new_test_user(env, login='t8_lost_manager', groups=group, company_id=other.id,
                                     company_ids=[Command.set((company | other).ids)])
                keeper = new_test_user(env, login='t8_keeper_manager', groups=group, company_id=company.id,
                                       company_ids=[Command.set(company.ids)])
                ids.update(users=(lost | keeper).ids, lost=lost.id, keeper=keeper.id)
                journal = env['account.journal'].create({
                    'name': 'Task 8 lost company misc', 'code': 'T8LC', 'type': 'general', 'company_id': company.id})
                bill = env['account.move'].create({'move_type': 'entry', 'journal_id': journal.id,
                                                   'company_id': company.id})
                store = create_store_without_default_products(env, {
                    'name': 'Task 8 lost company store', 'channel': 'shopee', 'company_id': company.id,
                })
                ids.update(journal=journal.id, bill=bill.id, store=store.id)
                invoice = env['omni.shopee.fee.invoice']._sudo_internal().create({
                    'store_id': store.id, 'form_code': '1', 'series': 'C26TAC', 'number': '9000001',
                    'invoice_date': '2026-10-01', 'seller_vat': '0312345678', 'bill_id': bill.id,
                    'state': 'settling'})
                ids.update(invoice=invoice.id)
                queued = invoice.with_user(lost).with_context(allowed_company_ids=[company.id],
                                                              company_id=company.id).with_delay(
                    identity_key=f'shopee_invoice_settle:{store.id}:{invoice.id}',
                    description='Settle Shopee fee invoice 9000001')._shopee_invoice_settle()
                uuid = queued.uuid
                invoice._sudo_internal().write({'settle_job_uuid': uuid})
                invoice.flush_recordset()
                messages = invoice.message_ids.ids
                job = Job.load(env, uuid)
                job.set_enqueued()
                job.store()
                lost.write({'company_ids': [Command.set(other.ids)]})            # the right is revoked
                env.cr.commit()

            with self._cursor_env() as env:                                      # the worker, own transaction
                job = RunJobController._acquire_job(env, uuid)
                self.assertTrue(job)
                self.assertEqual(job.env.uid, ids['lost'])
                self.assertFalse(job.env.su)
                with patch.object(type(env['omni.shopee.fee.invoice']), '_settle_failed', autospec=True) as handler, \
                        self.assertRaises(AccessError):
                    RunJobController._runjob(env, job)
                handler.assert_not_called()                                      # a lost right never reaches it

            with self._cursor_env() as env:
                invoice = env['omni.shopee.fee.invoice'].browse(ids['invoice'])
                self.assertEqual(env['queue.job'].search([('uuid', '=', uuid)]).state, 'failed')
                self.assertEqual(invoice.state, 'settling')
                self.assertFalse(invoice.settle_error)
                self.assertEqual(invoice.bill_id.state, 'draft')
                self.assertFalse(invoice.settlement_ids)
                self.assertEqual(invoice.message_ids.ids, messages)
                # Recovery: a manager who still has the company requeues it.
                invoice.with_user(ids['keeper']).action_requeue()
                self.assertEqual(invoice.state, 'billed')
                self.assertFalse(invoice.settle_job_uuid)
                env.cr.commit()
        finally:
            with self._cursor_env() as env:
                if ids.get('invoice'):
                    env['queue.job'].search([('identity_key', 'like', f"%:{ids['invoice']}")]).unlink()
                    leftover = env['omni.shopee.fee.invoice'].browse(ids['invoice'])._sudo_internal()
                    leftover.write({'bill_id': False, 'state': 'draft'})        # the delete guard wants a clean draft
                    leftover.unlink()
                env['account.move'].browse(ids.get('bill', [])).unlink()
                unlink_stores_with_actions(env['omni.store'].browse(ids.get('store', [])))
                env['account.journal'].browse(ids.get('journal', [])).unlink()
                env['res.users'].browse(ids.get('users', [])).unlink()
                if ids.get('other'):
                    env.cr.execute('DELETE FROM res_company WHERE id = %s', [ids['other']])
                env['res.partner'].browse(ids.get('other_partner', [])).unlink()
                env.cr.commit()
