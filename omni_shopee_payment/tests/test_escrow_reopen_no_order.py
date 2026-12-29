# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Recovery of local orders arriving after escrow discovery."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import psycopg2

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import mute_logger

from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient  # pylint: disable=import-error,no-name-in-module
from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module
from odoo.addons.queue_job.job import Job  # pylint: disable=import-error,no-name-in-module

from .common import RELEASE_TS, ShopeePaymentCase
from .test_escrow_concurrency import TestEscrowConcurrency as EscrowFixture


RELEASED = datetime.fromtimestamp(RELEASE_TS, tz=timezone.utc).replace(tzinfo=None)


class TestEscrowReopenNoOrder(ShopeePaymentCase):
    """Exercise the real queue and order mapping without calling Shopee."""

    # pylint: disable=protected-access

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.operator = new_test_user(
            cls.env, login='escrow_reopen_operator',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=cls.company.id, company_ids=[(6, 0, cls.company.ids)])
        cls.shopee_store.user_id = cls.operator

    def candidate(self, sn, **values):
        """An old skipped escrow with no order."""
        if 'escrow_amount_after_adjustment' in values:
            amount = values['escrow_amount_after_adjustment']
            values['escrow_amount'] = amount
            values['raw_data'] = {'order_income': {'escrow_amount': amount, 'escrow_amount_after_adjustment': amount}}
        return self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': sn, 'state': 'skipped', 'skip_reason': 'no_order',
            'currency_id': self.company.currency_id.id, 'release_time': RELEASED,
            'ready_since': RELEASED + timedelta(days=1), **values,
        })

    def evidence(self, sn, order, raw):
        """Persist the local order importer evidence."""
        return self.env['omni.input.record'].create({
            'store_id': self.shopee_store.id, 'name': sn, 'order_id': order.id, 'raw_data': raw})

    def reopen(self):
        """Run recovery as the ordinary cron operator."""
        self.shopee_store.with_user(self.operator)._shopee_escrow_reopen_no_order()

    def jobs(self, escrow):
        """Jobs sharing the escrow posting identity."""
        return self.env['queue.job'].sudo().search([('identity_key', '=', f'shopee_escrow_post:{escrow.id}')])

    def test_late_mapping_queues_once_and_resets_wait(self):
        """Recover old escrow in the hourly cron and post after invoicing."""
        escrow = self.candidate('REOPEN-LATE', escrow_amount_after_adjustment=100)
        self.reopen()
        self.assertEqual(escrow.state, 'skipped')
        order = self.make_order(escrow.order_sn, 100)
        order.user_id = self.operator
        store = self.shopee_store.with_user(self.operator)
        self.shopee_store.state = 'active'
        now = RELEASED + timedelta(days=14)
        with patch.object(fields.Datetime, 'now', return_value=now), \
                patch.object(type(store), '_shopee_escrow_discovery', return_value=False):
            store._cron_shopee_escrow()
        self.assertEqual((escrow.state, escrow.order_id, escrow.ready_since), ('ready', order, now))
        job = self.jobs(escrow)
        self.assertEqual(len(job), 1)
        self.assertEqual((job.records.env.uid, job.records.env.su), (self.operator.id, False))
        with patch.object(fields.Datetime, 'now', return_value=now + timedelta(days=6)):
            self.reopen()
            escrow._try_post()
            self.assertEqual((escrow.state, escrow.ready_since), ('ready', now))
        self.invoice(order)
        escrow._try_post()
        self.assertEqual(escrow.state, 'posted')
        self.assertTrue(escrow.payment_id)

    def test_enqueue_error_rolls_back_one_candidate(self):
        """Discard both escrow and job changes on an enqueue failure."""
        first = self.candidate('REOPEN-ROLLBACK')
        second = self.candidate('REOPEN-CONTINUE')
        for escrow in first | second:
            self.make_order(escrow.order_sn, 100).user_id = self.operator
        enqueue = type(self.shopee_store)._shopee_enqueue_post

        def fail_after_enqueue(store, escrow):
            enqueue(store, escrow)
            if escrow == first:
                raise psycopg2.errors.SerializationFailure()  # pylint: disable=no-member

        with patch.object(type(self.shopee_store), '_shopee_enqueue_post', fail_after_enqueue):
            self.reopen()
        self.assertEqual((first.state, first.order_id, first.no_order_checked_at),
                         ('skipped', self.env['sale.order'], False))
        self.assertFalse(self.jobs(first))
        self.assertEqual(second.state, 'ready')
        self.assertEqual(len(self.jobs(second)), 1)

    def test_cutover_uses_raw_creation_and_cross_checks_input(self):
        """Apply the inclusive cutoff using matching input evidence."""
        cutoff = fields.Datetime.to_datetime(self.shopee_store.shopee_escrow_start_date)
        self.shopee_store.orders_cut_off_datetime = cutoff
        boundary = self.shopee_store._shopee_cutoff_ts(cutoff)
        cases = {}
        for label in ('before', 'equal', 'after', 'legacy', 'missing', 'mismatch', 'blank', 'invalid'):
            escrow = self.candidate(f'REOPEN-CUTOFF-{label}')
            order = self.make_order(escrow.order_sn, 100)
            cases[label] = escrow
            if label == 'missing':
                continue
            timestamp = {'before': boundary - 1, 'after': boundary + 1, 'blank': False,
                         'invalid': str(boundary)}.get(label, boundary)
            evidence_order = self.make_order('REOPEN-WRONG-INPUT', 100) if label == 'mismatch' else order
            self.evidence(escrow.order_sn, evidence_order, {'data': {'create_time': timestamp}})
        self.env['omni.shopee.order.skipped'].create({
            'store_id': self.shopee_store.id, 'order_sn': cases['legacy'].order_sn,
            'reason': 'before_cutover', 'state': 'cutover_legacy',
        })
        self.reopen()
        self.assertEqual({name for name, escrow in cases.items() if escrow.state == 'ready'}, {'equal', 'after'})
        for name in set(cases) - {'equal', 'after'}:
            self.assertFalse(cases[name].order_id)

    def test_gc_keeps_verified_create_time_before_reopen(self):
        """Reopen from the stamped create_time after retention purges raw_data (#233)."""
        cutoff = fields.Datetime.to_datetime(self.shopee_store.shopee_escrow_start_date)
        self.shopee_store.orders_cut_off_datetime = cutoff
        boundary = self.shopee_store._shopee_cutoff_ts(cutoff)
        cases = {}
        for label, raw in (
            ('before', {'data': {'create_time': boundary - 1}}),
            ('equal', {'data': {'create_time': boundary}}),
            ('after', {'data': {'create_time': boundary + 1}}),
            ('int4_max', {'data': {'create_time': 2147483647}}),
            ('overflow', {'data': {'create_time': 2147483648}}),
            ('missing', {'data': {'order_sn': 'REOPEN-GC-MISSING'}}),
            ('invalid', {'data': {'create_time': str(boundary)}}),
            ('blank', {'data': {'create_time': False}}),
        ):
            escrow = self.candidate(f'REOPEN-GC-{label}')
            order = self.make_order(escrow.order_sn, 100)
            cases[label] = (escrow, self.evidence(escrow.order_sn, order, raw))
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE omni_input_record SET write_date = NOW() AT TIME ZONE 'UTC' - INTERVAL '100 days' "
            "WHERE id IN %s",
            (tuple(record.id for _escrow, record in cases.values()),),
        )
        self.env.invalidate_all()
        with self.assertLogs('odoo.addons.omni_shopee_payment.models.omni_store_payment', level='WARNING') as logs:
            self.env['omni.input.record']._gc_old_raw_data()
        self.assertTrue(any('exceeds int4 range' in entry for entry in logs.output))
        self.assertFalse(any(record.raw_data for _escrow, record in cases.values()))
        self.assertEqual(cases['int4_max'][1].shopee_create_time, 2147483647)
        self.assertEqual(cases['overflow'][1].shopee_create_time, 0)
        self.reopen()
        self.assertEqual({label for label, (escrow, _record) in cases.items() if escrow.state == 'ready'},
                         {'equal', 'after', 'int4_max'})

    def test_operator_cannot_change_stamped_create_time(self):
        """The creation time that decides an escrow reopen comes from Shopee data, not from staff edits."""
        record = self.evidence('REOPEN-STAMP', self.make_order('REOPEN-STAMP', 100), {'order_sn': 'REOPEN-STAMP'})
        self.env.flush_all()
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            record.with_user(self.operator).write({'shopee_create_time': 1})
        self.assertFalse(record.shopee_create_time)

    def test_gc_then_polling_still_reopens_from_stamped_create_time(self):
        """Minimal #319 polling payload written after #233 GC must not block reopen from shopee_create_time."""
        cutoff = fields.Datetime.to_datetime(self.shopee_store.shopee_escrow_start_date)
        self.shopee_store.orders_cut_off_datetime = cutoff
        boundary = self.shopee_store._shopee_cutoff_ts(cutoff)
        cases = {}
        for label, created_ts in (
            ('before', boundary - 1), ('equal', boundary), ('after', boundary + 1), ('missing', None),
        ):
            escrow = self.candidate(f'REOPEN-POLL-{label}')
            data = {'order_sn': escrow.order_sn, 'order_status': 'READY_TO_SHIP'}
            if created_ts is not None:
                data['create_time'] = created_ts
            record = self.evidence(escrow.order_sn, self.make_order(escrow.order_sn, 100), {'data': data})
            cases[label] = (escrow, record, created_ts)
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE omni_input_record SET write_date = NOW() AT TIME ZONE 'UTC' - INTERVAL '100 days' "
            "WHERE id IN %s",
            (tuple(item[1].id for item in cases.values()),),
        )
        self.env.invalidate_all()
        self.env['omni.input.record']._gc_old_raw_data()
        for escrow, record, created_ts in cases.values():
            self.assertFalse(record.raw_data)
            self.assertEqual(record.shopee_create_time, created_ts or 0)
            poll_data = {'order_sn': escrow.order_sn, 'order_status': 'COMPLETED', 'update_time': boundary + 100}
            if created_ts is not None:
                poll_data['create_time'] = created_ts
            self.shopee_store.with_context(test_queue_job_no_delay=False)._omni_create_input_record(
                {'id': escrow.order_sn, 'data': poll_data})
        poll_jobs = self.env['queue.job'].sudo().search([
            ('identity_key', '=like', f'shopee_poll_status:{self.shopee_store.id}:%'),
            ('state', '=', 'pending'),
        ])
        self.assertEqual(len(poll_jobs), 2)
        for job in poll_jobs:
            Job.load(self.env, job.uuid).perform()
            job.button_done()
        for label in ('equal', 'after'):
            self.assertEqual(cases[label][1].raw_data.get('order_status'), 'COMPLETED')
            self.assertNotIn('create_time', cases[label][1].raw_data)
        for label in ('before', 'missing'):
            # Simulate a minimal status-only payload even on pre-cutoff / missing-evidence rows.
            self.assertFalse(cases[label][1].raw_data)
            cases[label][1].raw_data = {'order_status': 'COMPLETED', 'update_time': boundary + 100}
        self.reopen()
        self.assertEqual({label for label, item in cases.items() if item[0].state == 'ready'}, {'equal', 'after'})
        for label in ('before', 'missing'):
            self.assertEqual(cases[label][0].state, 'skipped')
            self.assertFalse(cases[label][0].order_id)

    def test_mapping_scope_missing_deleted_duplicate_and_return(self):
        """Refuse inconsistent mappings and isolate storefronts."""
        # pylint: disable=too-many-locals
        mapping = self.env['omni.external.mapping']
        other_store = self.shopee_store.copy({'name': 'Other reopen store', 'shopee_shop_id': 'reopen-other'})
        local = self.candidate('REOPEN-SHARED')
        other = self.candidate(local.order_sn, store_id=other_store.id)
        good = self.make_order(local.order_sn, 100)
        other_order = self.draft_orders(1)
        other_order.omni_store_id = other_store
        other_order._omni_create_mapping(other_store, local.order_sn)
        wrong_store = self.candidate('REOPEN-WRONG-STORE')
        wrong_company = self.candidate('REOPEN-WRONG-COMPANY')
        foreign = self.env['sale.order'].with_company(self.company_b).create({
            'partner_id': self.partner.id, 'company_id': self.company_b.id, 'omni_store_id': self.foreign_store.id,
        })
        deleted = self.candidate('REOPEN-DELETED')
        missing = self.candidate('REOPEN-NO-MAPPING')
        returned = self.candidate('REOPEN-RETURN')
        return_order = self.make_return(good, 'REOPEN-RETURN-SN', confirm=False)
        duplicate = self.candidate('REOPEN-DUPLICATE')
        for escrow, res_id in ((wrong_store, other_order.id),
                               (deleted, max(good.id, foreign.id) + 100), (returned, return_order.id),
                               (duplicate, self.draft_orders(1).id)):
            mapping.create({'store_id': self.shopee_store.id, 'res_model': 'sale.order',
                            'code': escrow.order_sn, 'res_id': res_id})
        cross_company = mapping.create({
            'store_id': self.shopee_store.id, 'res_model': 'sale.order',
            'code': wrong_company.order_sn, 'res_id': self.draft_orders(1).id,
        })
        # Simulate a stale mapping written before the company validation.
        self.env.cr.execute('UPDATE omni_external_mapping SET res_id = %s WHERE id = %s',
                            [foreign.id, cross_company.id])
        cross_company.invalidate_recordset(['res_id'], flush=False)
        # Model uniqueness normally forbids this. Simulate the lookup of a legacy duplicate.
        duplicate_rows = mapping.search([('code', 'in', [duplicate.order_sn, local.order_sn])])
        mapping_type = type(mapping)
        grouped = mapping_type.grouped

        def ambiguous(records, key):
            result = grouped(records, key)
            if records._name == mapping._name and duplicate.order_sn in result:
                result[duplicate.order_sn] = duplicate_rows
            return result

        with patch.object(mapping_type, 'grouped', ambiguous):
            self.reopen()
        self.assertEqual((local.order_id, local.state), (good, 'ready'))
        rejected = wrong_store | wrong_company | deleted | missing | returned | duplicate | other
        self.assertEqual(set(rejected.mapped('state')), {'skipped'})
        self.assertFalse(rejected.order_id)

    def test_settlement_markers_currency_and_unreleased(self):
        """Preserve settlement history and defer unpaid releases."""
        order = self.make_order('REOPEN-MARKER-ORDER', 100)
        invoice = self.invoice(order)
        posted = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'REOPEN-MARKER-ORDER',
            'order_id': order.id, 'state': 'ready', 'currency_id': self.company.currency_id.id,
            'release_time': RELEASED, 'escrow_amount': 100, 'escrow_amount_after_adjustment': 100,
            'raw_data': {'order_income': {'escrow_amount': 100, 'escrow_amount_after_adjustment': 100}},
        })
        posted._try_post()
        self.assertTrue(posted.payment_id)
        by_type = self.candidate('REOPEN-WITH-TYPE', settlement_type='reconcile')
        by_id = self.candidate('REOPEN-WITH-ID', settlement_id=posted.settlement_id.id)
        by_payment = self.candidate('REOPEN-WITH-PAYMENT', payment_id=posted.payment_id.id)
        by_history = self.candidate('REOPEN-WITH-HISTORY')
        self.env['omni.shopee.escrow.settlement'].sudo().create({
            'escrow_id': by_history.id, 'settlement_type': 'reconcile', 'move_ids': [(6, 0, invoice.ids)],
        })
        no_currency = self.candidate('REOPEN-NO-CURRENCY', currency_id=False)
        pending = self.candidate('REOPEN-PENDING', release_time=False)
        frozen = by_type | by_id | by_payment | by_history
        for escrow in frozen | no_currency | pending:
            self.make_order(escrow.order_sn, 100)
        pending_order = self.env['sale.order']._omni_from_external(self.shopee_store, pending.order_sn)
        self.reopen()
        self.assertEqual(set((frozen | no_currency).mapped('state')), {'skipped'})
        self.assertFalse(frozen.order_id or no_currency.order_id or any(frozen.mapped('no_order_checked_at')))
        self.assertEqual((pending.state, pending.order_id, pending.ready_since), ('pending', pending_order, False))
        self.assertFalse(self.jobs(pending))

    def draft_orders(self, count):
        """Create independent orders so mapping constraints remain active."""
        return self.env['sale.order'].create([{
            'partner_id': self.partner.id, 'company_id': self.company.id,
            'omni_store_id': self.shopee_store.id, 'warehouse_id': self.warehouse.id,
        } for _index in range(count)])

    def test_batch_limit_rotation_disable_and_cap(self):
        """Unresolved rows yield their place to untouched candidates."""
        escrow_model = self.env['omni.shopee.escrow']
        vals = {'store_id': self.shopee_store.id, 'state': 'skipped', 'skip_reason': 'no_order',
                'currency_id': self.company.currency_id.id}
        held = escrow_model.create([dict(vals, order_sn=f'REOPEN-HELD-{i}') for i in range(101)])
        eligible = escrow_model.create([dict(vals, order_sn=f'REOPEN-BATCH-{i}') for i in range(126)])
        self.env['omni.external.mapping'].create([
            {'store_id': self.shopee_store.id, 'res_model': 'sale.order', 'code': escrow.order_sn, 'res_id': order.id}
            for escrow, order in zip(eligible, self.draft_orders(len(eligible)))
        ])
        config = self.env['ir.config_parameter']
        key = 'omni_shopee_payment.reopen_batch_size'
        config.set_int(key, 0)
        self.reopen()
        self.assertFalse(any((held | eligible).mapped('no_order_checked_at')))
        config.set_int(key, False)
        self.reopen()
        self.assertEqual(len(held.filtered('no_order_checked_at')), 100)
        self.assertFalse(eligible.order_id)
        self.reopen()
        self.assertEqual(len(eligible.filtered('order_id')), 25)
        config.set_int(key, 101)
        self.reopen()
        self.assertEqual(len(eligible.filtered('order_id')), 125)
        self.assertEqual(len(held.filtered('no_order_checked_at')), 101)

    def test_timeout_starts_on_reopen_and_sync_refreshes_old_clock(self):
        """Both recovery entry points reset the timer exactly once."""
        escrow = self.candidate('REOPEN-TIMEOUT')
        self.make_order(escrow.order_sn, 100)
        now = RELEASED + timedelta(days=14)
        with patch.object(fields.Datetime, 'now', return_value=now):
            self.reopen()
        with patch.object(fields.Datetime, 'now', return_value=now + timedelta(days=7)):
            escrow._try_post()
            self.assertEqual(escrow.state, 'ready')
        with patch.object(fields.Datetime, 'now', return_value=now + timedelta(days=7, seconds=1)):
            escrow._try_post()
            self.assertEqual(escrow.state, 'to_review')

        sn = 'REOPEN-FROM-SYNC'
        synced = self.candidate(sn)
        self.make_order(sn, 100)
        with patch.object(fields.Datetime, 'now', return_value=now):
            self.sync(sn, detail={'order_sn': sn, 'order_income': {
                'escrow_amount': 100, 'escrow_amount_after_adjustment': 100,
            }})
        self.assertEqual((synced.state, synced.ready_since), ('ready', now))

    def test_narrow_evidence_read_and_no_sudo_escrow_write(self):
        """Input lookup works even when the cron user cannot read it."""
        cutoff = fields.Datetime.to_datetime(self.shopee_store.shopee_escrow_start_date)
        self.shopee_store.orders_cut_off_datetime = cutoff
        escrow = self.candidate('REOPEN-ACL')
        order = self.make_order(escrow.order_sn, 100)
        self.evidence(escrow.order_sn, order, {'create_time': self.shopee_store._shopee_cutoff_ts(cutoff)})
        self.env['ir.access'].create({
            'name': 'Hide fixture input from cron user',
            'model_id': self.env['ir.model']._get_id('omni.input.record'),
            'operation': 'r', 'domain': "[('id', '=', 0)]",
        })
        self.assertFalse(self.env['omni.input.record'].with_user(self.operator).search([
            ('name', '=', escrow.order_sn),
        ]))
        write = type(escrow).write
        writes = []

        def record_actor(records, values):
            writes.append((records.env.uid, records.env.su))
            return write(records, values)

        with patch.object(type(escrow), 'write', record_actor):
            self.reopen()
        self.assertTrue(writes)
        self.assertEqual(set(writes), {(self.operator.id, False)})
        self.assertEqual(escrow.order_id, order)

    def test_reopened_cancelled_and_zero_escrows_follow_posting_rules(self):
        """Reuse the posting branches after reopening."""
        cases = []
        for tag, amount, cancelled, invoiced, fee, expected in (
            ('cancel-invoiced', 100, True, True, 0, 'to_review'),
            ('cancel-empty', 0, True, False, 0, 'skipped'),
            ('cancel-nonzero', 100, True, False, 0, 'to_review'),
            ('zero-fee', 0, False, True, 100, 'to_review'),
            ('zero-no-fee', 0, False, True, 0, 'posted'),
        ):
            with self.subTest(tag=tag):
                escrow = self.candidate(f'REOPEN-{tag}', escrow_amount_after_adjustment=amount)
                order = self.make_order(escrow.order_sn, 100)
                if invoiced:
                    self.invoice(order)
                if tag == 'zero-no-fee':
                    returned = self.make_return(order, 'REOPEN-ZERO-RETURN')
                    refund = returned._create_invoices(final=True)
                    refund.action_post()
                    escrow.return_order_sn_list = 'REOPEN-ZERO-RETURN'
                if cancelled:
                    order._action_cancel()
                if fee:
                    escrow.line_ids = [(0, 0, {'fee_type': 'commission', 'label': 'Commission', 'amount': fee})]
                cases.append((escrow, expected))
        self.reopen()
        for escrow, expected in cases:
            with self.subTest(sn=escrow.order_sn):
                self.assertEqual(escrow.state, 'ready')
                escrow._try_post()
                self.assertEqual(escrow.state, expected, escrow.review_reason)
                self.assertFalse(escrow.payment_id)
        self.assertEqual(cases[1][0].skip_reason, 'cancelled_empty')
        self.assertEqual(cases[-1][0].settlement_type, 'reconcile')
        self.reopen()
        self.assertEqual([escrow.state for escrow, _expected in cases], [expected for _escrow, expected in cases])


@tagged('post_install', '-at_install')
class TestEscrowReopenConcurrency(TransactionCase):
    """Use two PostgreSQL transactions with real row locks and real queue jobs."""

    # pylint: disable=protected-access

    @mute_logger('odoo.sql_db')
    def test_cron_skips_locked_rows_and_sync_retries_until_the_winner_commits(self):
        """Concurrent workers share posting locks."""
        # pylint: disable=too-many-locals
        with self.committed_escrow() as escrow_id:
            operator_id = self.prepare_candidate(escrow_id)
            identity = f'shopee_escrow_post:{escrow_id}'
            try:
                with self.cursor_env() as locker, self.cursor_env() as worker:
                    first = locker['omni.shopee.escrow'].browse(escrow_id)
                    first._lock_row()
                    escrow = worker['omni.shopee.escrow'].browse(escrow_id)
                    store = escrow.store_id
                    operator = worker['res.users'].browse(operator_id)
                    other_order = worker['sale.order'].create({
                        'partner_id': store.shopee_vendor_partner_id.id,
                        'company_id': store.company_id.id, 'omni_store_id': store.id,
                    })
                    other_order._omni_create_mapping(store, 'REOPEN-UNLOCKED')
                    other = worker['omni.shopee.escrow'].create({
                        'store_id': store.id, 'order_sn': 'REOPEN-UNLOCKED',
                        'state': 'skipped', 'skip_reason': 'no_order', 'currency_id': escrow.currency_id.id,
                    })
                    store.with_user(operator)._shopee_escrow_reopen_no_order()
                    self.assertEqual((escrow.state, escrow.no_order_checked_at), ('skipped', False))
                    self.assertEqual((other.state, other.order_id), ('pending', other_order))

                with self.cursor_env() as winner, self.cursor_env() as contender:
                    escrow = winner['omni.shopee.escrow'].browse(escrow_id)
                    rival = contender['omni.shopee.escrow'].browse(escrow_id)
                    operator = winner['res.users'].browse(operator_id)
                    store = escrow.store_id.with_user(operator)
                    store._shopee_escrow_reopen_no_order()
                    self.assertEqual(escrow.state, 'ready')
                    rival.store_id.with_user(operator_id)._shopee_escrow_reopen_no_order()
                    self.assertEqual(rival.state, 'skipped')
                    self.assertFalse(contender['queue.job'].search([('identity_key', '=', identity)]))
                    detail = {'order_sn': rival.order_sn,
                              'order_income': {'escrow_amount': 100, 'escrow_amount_after_adjustment': 100}}
                    job = Job(rival.store_id._shopee_sync_escrow, args=(rival.order_sn,), channel='root.shopee')
                    job.store()
                    with (
                        patch.object(ShopeeAPIClient, 'get_escrow_detail_full', return_value=detail),
                        self.assertRaises(RetryableJobError),
                    ):
                        job.perform()
                    winner.cr.commit()

                with self.cursor_env() as env:
                    escrow = env['omni.shopee.escrow'].browse(escrow_id)
                    jobs = env['queue.job'].search([('identity_key', '=', identity)])
                    self.assertEqual(len(jobs), 1)
                    escrow._shopee_post_from_backlog()
                    with patch.object(ShopeeAPIClient, 'get_escrow_detail_full',
                                      side_effect=AssertionError('Already posted escrows need no API')):
                        escrow.store_id._shopee_sync_escrow(escrow.order_sn)
                    self.assertEqual(escrow.state, 'posted', escrow.review_reason)
                    self.assertEqual(len(escrow.settlement_log_ids), 1)
                    self.assertEqual(env['account.payment'].search_count([
                        ('memo', '=', escrow.order_sn), ('journal_id', '=', escrow.payment_id.journal_id.id)
                    ]), 1)
            finally:
                with self.cursor_env() as env:
                    env['queue.job'].search([('identity_key', '=', identity)]).unlink()
                    env['res.users'].browse(operator_id).unlink()
                    env.cr.commit()

    cursor_env = EscrowFixture.cursor_env
    committed_escrow = EscrowFixture.committed_escrow

    def prepare_candidate(self, escrow_id):
        """Commit a mapped but skipped escrow and a regular service user."""
        with self.cursor_env() as env:
            escrow = env['omni.shopee.escrow'].browse(escrow_id)
            escrow.order_id._omni_create_mapping(escrow.store_id, escrow.order_sn)
            escrow.write({'state': 'skipped', 'skip_reason': 'no_order', 'order_id': False})
            operator = new_test_user(
                env, login='escrow_reopen_concurrency',
                groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
                company_id=env.company.id, company_ids=[(6, 0, env.company.ids)])
            operator_id = operator.id
            env.cr.commit()
            return operator_id
