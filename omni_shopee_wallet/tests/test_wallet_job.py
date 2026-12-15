# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name,import-error
# pylint: disable=no-name-in-module,too-many-locals,too-many-arguments,too-many-positional-arguments
# pylint: disable=too-many-instance-attributes,too-many-public-methods,no-member
"""The wallet job shell: who runs a job, what it posts, and how concurrent runs behave. Real stored jobs only."""
from contextlib import closing, contextmanager
from unittest.mock import patch

import psycopg2.errors

from odoo import SUPERUSER_ID, api
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.modules.registry import Registry
from odoo.sql_db import db_connect
from odoo.tests.common import get_db_name, new_test_user
from odoo.tools import mute_logger

from odoo.addons.queue_job.controllers.main import RunJobController
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job

from ..const import T_ESCROW_ADD, T_FSF, T_RR
from ..wallet_normalizer import normalize_wallet_tx
from .common import RELEASE_TS, ShopeeWalletCase, purge_committed

COMPANY_SQL = (
    "INSERT INTO res_company (active, sequence, name, partner_id, currency_id, fiscalyear_last_day, "
    "fiscalyear_last_month, account_price_include, inventory_period, horizon_days, picking_policy, "
    "sale_invoice_policy, security_lead) VALUES (true, 10, %s, %s, %s, 31, '12', 'tax_included', 'manual', 365, "
    "'direct', 'order', 0) RETURNING id")
OPERATOR_GROUPS = 'omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user'


class CommittedWallet:
    """A VND company with a configured wallet store, committed through the cursor it is built on and removed by
    ``purge_committed``. Not ``res.company.create``: it links the superuser to the new company, a row the test's own
    uncommitted setUp holds, so an independent cursor would wait on it forever; the row is inserted with SQL."""

    def __init__(self, env, tag, number, ids):
        self.plain, self.tag, self.ids = env, tag, ids
        ids.update(users=[], partners=[], journals=[], accounts=[], products=[], jobs=[])
        self.main_id = env.ref('base.main_company').id
        partner = env['res.partner'].create({'name': f'{tag} company'})
        ids['partners'].append(partner.id)
        env.cr.execute(COMPANY_SQL, [f'{tag} company', partner.id, env.ref('base.VND').id])
        self.company_id = ids['company'] = env.cr.fetchone()[0]
        env.cr.execute('UPDATE res_company SET parent_path = %s WHERE id = %s',
                       [f'{self.company_id}/', self.company_id])
        env.invalidate_all()
        self.env = env(context={'allowed_company_ids': [self.company_id]})
        self.company = self.env['res.company'].browse(self.company_id)
        self._configure(number)

    def account(self, code, name, kind, reconcile=False):
        account = self.env['account.account'].create({
            'code': f'{self.tag}{code}', 'name': f'{self.tag} {name}', 'account_type': kind, 'reconcile': reconcile,
            'company_ids': [Command.set([self.company_id])]})
        self.ids['accounts'].append(account.id)
        return account

    def journal(self, code, kind):
        journal = self.env['account.journal'].create({
            'name': f'{self.tag} {code}', 'code': code, 'type': kind, 'company_id': self.company_id})
        self.ids['journals'].append(journal.id)
        self.ids['accounts'].extend(journal.default_account_id.ids)
        return journal

    def partner(self, name, **vals):
        partner = self.plain['res.partner'].create({'name': f'{self.tag} {name}', **vals})
        self.ids['partners'].append(partner.id)
        return partner

    def _configure(self, number):
        self.receivable = self.account('RC', 'receivable', 'asset_receivable', True)
        self.payable = self.account('PY', 'payable', 'liability_payable', True)
        self.income = self.account('IN', 'income', 'income')
        clearing = self.account('CL', 'clearing', 'liability_payable', True)
        adjust = self.account('AD', 'adjustment', 'expense')
        suspense = self.account('SU', 'suspense', 'asset_current', True)
        self.company.transfer_account_id = self.account('LT', 'transfer', 'asset_current', True)
        wallet = self.journal('JW', 'bank')
        (wallet.inbound_payment_method_line_ids | wallet.outbound_payment_method_line_ids).write({
            'payment_account_id': wallet.default_account_id.id})
        bank = self.journal('JB', 'bank')
        self.sale_journal = self.journal('JS', 'sale')
        vendor = self.partner('vendor', is_company=True)
        self.store = self.env['omni.store'].create({
            'name': f'{self.tag} store', 'channel': 'shopee', 'company_id': self.company_id,
            'shopee_shop_id': f'990101{number:04d}', 'shop_tz': 'Asia/Ho_Chi_Minh',
            'shopee_escrow_start_date': '2026-09-01', 'shopee_wallet_journal_id': wallet.id,
            'shopee_vendor_partner_id': vendor.id, 'shopee_fee_clearing_account_id': clearing.id,
            'shopee_adjustment_account_id': adjust.id, 'shopee_wallet_start_date': '2026-09-01',
            'shopee_wallet_suspense_account_id': suspense.id, 'shopee_wallet_bank_journal_id': bank.id,
        })
        self.store._shopee_wallet_state().write({
            'opening_balance': 0.0, 'opening_set': True, 'last_create_time': '2026-09-01 00:00:00'})
        self.ids['store'] = self.store.id

    def user(self, login, groups=OPERATOR_GROUPS, companies=None):
        """A user whose main company is the main one, so revoking the wallet company leaves a valid user."""
        user = new_test_user(
            self.plain, login=f'{self.tag}_{login}', groups=groups, company_id=self.main_id,
            company_ids=[Command.set(companies or [self.main_id, self.company_id])])
        self.ids['users'].append(user.id)
        self.ids['partners'].extend(user.partner_id.ids)
        return user

    def tx(self, ttype, amount, order_sn='', **vals):
        item = normalize_wallet_tx(ShopeeWalletCase.raw_tx(ttype, amount, RELEASE_TS, order_sn))
        return self.env['omni.shopee.wallet.transaction'].create({**self.store._shopee_wallet_tx_vals(item), **vals})

    def enqueue(self, txs, method, user):
        queued = getattr(txs.with_user(user).with_context(
            allowed_company_ids=[self.company_id], company_id=self.company_id).with_delay(), method)()
        self.ids['jobs'].append(queued.uuid)
        return queued.uuid

    def order_flow(self, order_sn, amount=100):
        """A mapped order with a posted invoice, and its released escrow still ``skipped / no_order``."""
        buyer = self.partner('buyer')
        buyer.with_company(self.company).write({
            'property_account_receivable_id': self.receivable.id, 'property_account_payable_id': self.payable.id})
        product = self.env['product.product'].create({'name': f'{self.tag} service', 'type': 'service'})
        self.ids['products'].append(product.id)
        order = self.env['sale.order'].create({
            'partner_id': buyer.id, 'company_id': self.company_id, 'omni_store_id': self.store.id,
            'order_line': [Command.create({
                'product_id': product.id, 'product_uom_qty': 1, 'price_unit': amount, 'tax_ids': [Command.clear()]})],
        })
        order._omni_create_mapping(self.store, order_sn)
        invoice = self.env['account.move'].create({
            'move_type': 'out_invoice', 'partner_id': buyer.id, 'company_id': self.company_id,
            'journal_id': self.sale_journal.id, 'invoice_date': '2026-11-10',
            'invoice_line_ids': [Command.create({
                'name': f'{self.tag} line', 'quantity': 1, 'price_unit': amount, 'account_id': self.income.id,
                'tax_ids': [Command.clear()], 'sale_line_ids': [Command.set(order.order_line.ids)]})],
        })
        invoice.action_post()
        escrow = self.env['omni.shopee.escrow'].create({
            'store_id': self.store.id, 'order_sn': order_sn, 'state': 'skipped', 'skip_reason': 'no_order',
            'currency_id': self.company.currency_id.id, 'release_time': '2026-11-10 17:30:00',
            'escrow_amount': amount, 'escrow_amount_after_adjustment': amount})
        return order, invoice, escrow


class CommittedCase:
    """Cases that commit a fixture through independent cursors, purge it and prove it is gone."""

    @contextmanager
    def cursor_env(self, uid=SUPERUSER_ID):
        """An independent PostgreSQL transaction; ``close()`` rolls back what the block did not commit."""
        with closing(db_connect(self.env.cr.dbname).cursor()) as cr:
            yield api.Environment(cr, uid, {})

    @contextmanager
    def committed(self, tag):
        """Build a committed fixture; whatever happens, purge it with a cursor of its own and prove it is gone."""
        ids = {}
        try:
            yield ids
        finally:
            with self.cursor_env() as env:
                if ids.get('company'):
                    purge_committed(env, ids)
                env.cr.commit()
            with self.cursor_env() as env:
                self.assert_purged(env, ids, tag)

    def assert_purged(self, env, ids, tag):
        """No row of the fixture is left (DoD 5): companies, stores, users, journals, accounts, partners, jobs."""
        company = ids.get('company')
        counts = {}
        for name, sql, params in (
                ('company', 'SELECT count(*) FROM res_company WHERE id = %s', [company]),
                ('store', 'SELECT count(*) FROM omni_store WHERE company_id = %s', [company]),
                ('tx', 'SELECT count(*) FROM omni_shopee_wallet_transaction t JOIN omni_store s ON s.id = t.store_id '
                       'WHERE s.company_id = %s', [company]),
                ('move', 'SELECT count(*) FROM account_move WHERE company_id = %s', [company]),
                ('job', 'SELECT count(*) FROM queue_job WHERE company_id = %s OR uuid = ANY(%s)',
                 [company, ids.get('jobs', [])]),
                ('user', 'SELECT count(*) FROM res_users WHERE id = ANY(%s)', [ids.get('users', [])]),
                ('journal', 'SELECT count(*) FROM account_journal WHERE id = ANY(%s)', [ids.get('journals', [])]),
                ('account', 'SELECT count(*) FROM account_account WHERE id = ANY(%s)', [ids.get('accounts', [])]),
                ('partner', 'SELECT count(*) FROM res_partner WHERE id = ANY(%s)', [ids.get('partners', [])]),
                ('named', 'SELECT count(*) FROM res_partner WHERE name LIKE %s', [f'{tag} %'])):
            env.cr.execute(sql, params)
            counts[name] = env.cr.fetchone()[0]
        self.assertEqual({key: value for key, value in counts.items() if value}, {}, 'leaked fixture rows')


class TestWalletJob(CommittedCase, ShopeeWalletCase):

    @classmethod
    def setUpClass(cls):
        # Independent-cursor cases must see the wallet currency active before the class transaction starts.
        with Registry(get_db_name()).cursor() as cursor:
            cursor.execute("UPDATE res_currency SET active = true WHERE name = 'VND'")
        super().setUpClass()

    # -- helpers ------------------------------------------------------------------------------------
    def enqueue(self, txs, method, user=None):
        """Queue the job as ``user`` (default: the cron operator), in the wallet company; returns the UUID."""
        user = user or self.cron_operator
        delayed = txs.with_user(user).with_context(
            allowed_company_ids=self.company.ids, company_id=self.company.id).with_delay()
        return getattr(delayed, method)().uuid

    def stored_job(self, txs, method, user=None):
        """The job loaded by its stored UUID, as a worker loads it."""
        return Job.load(self.env, self.enqueue(txs, method, user))

    def escrow_record(self, order_sn, **vals):
        return self.env['omni.shopee.escrow'].create({'store_id': self.shopee_store.id, 'order_sn': order_sn, **vals})

    def move_count(self, tx):
        return self.env['account.move'].search_count([('ref', 'like', tx.transaction_id)])

    def spy_on(self, model, method, calls, describe):
        """Patch ``model.method`` so that every call records ``describe(recordset)`` and then runs unchanged."""
        original = getattr(type(self.env[model]), method)

        def wrapper(records, *args, **kwargs):
            calls.append(describe(records))
            return original(records, *args, **kwargs)
        return patch.object(type(self.env[model]), method, autospec=True, side_effect=wrapper)

    @staticmethod
    def who(records):
        return (records.env.uid, records.env.su, records.env.company.id)

    # -- the job runs as the user, never as the superuser --------------------------------------------
    def test_job_runs_as_the_enqueuing_user_not_superuser(self):
        tx = self.make_tx(T_FSF, -1500)
        job = self.stored_job(tx, '_shopee_wallet_process')
        self.assertEqual(job.env.uid, self.cron_operator.id)
        self.assertIs(job.env.su, False)
        seen = []
        with self.spy_on('omni.shopee.wallet.transaction', '_process_one', seen, self.who):
            job.perform()
        self.assertEqual(seen, [(self.cron_operator.id, False, self.company.id)])
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'booked')

    def test_job_scoped_uses_the_transaction_company_when_the_initial_company_differs(self):
        self.cron_operator.write({
            'company_id': self.company_b.id,
            'company_ids': [Command.set([self.company_b.id, self.company.id])],
        })
        tx = self.make_tx(T_FSF, -1500).with_user(self.cron_operator).with_company(self.company_b)
        scoped = tx._job_scoped()
        self.assertEqual(scoped.env.company, self.company)
        self.assertIn(self.company_b, scoped.env.companies)

    def test_entries_and_payments_are_created_and_posted_by_the_real_user(self):
        sn = self.escrow_alias(267123)
        escrow, refund = self.late_refund(sn)
        fsf = self.make_tx(T_FSF, -2500)
        rr = self.make_tx(T_RR, -refund.amount_residual, order_sn=sn)
        job = self.stored_job(fsf | rr, '_shopee_wallet_process')
        posts, creates = [], []
        with self.spy_on('account.move', '_post', posts, self.who), \
                self.spy_on('account.payment', 'create', creates, self.who):
            job.perform()
        operator = self.cron_operator.id
        self.assertGreaterEqual(len(posts), 2)           # the FSF entry, then the credit note payment
        self.assertTrue(creates)
        for call in posts + creates:
            self.assertEqual(call[:2], (operator, False))
        self.assertEqual((fsf.state, rr.state), ('booked', 'booked'))
        entry = fsf.booking_id.move_id
        payment = rr.booking_id.payment_id
        self.assertEqual((entry.create_uid, payment.create_uid), (self.cron_operator, self.cron_operator))
        self.assertEqual((entry.state, payment.state), ('posted', 'paid'))
        self.assertTrue(entry.currency_id.is_zero(sum(entry.line_ids.mapped('balance'))))
        self.assertTrue(refund.currency_id.is_zero(refund.amount_residual))
        self.assertFalse(escrow.post_release_return)

    def test_job_refuses_a_user_without_the_accounting_group(self):
        tx = self.make_tx(T_FSF, -1500)
        uuid = self.enqueue(tx, '_shopee_wallet_process')
        self.cron_operator.write({'group_ids': [Command.unlink(self.env.ref('account.group_account_user').id)]})
        job = Job.load(self.env, uuid)
        with patch.object(type(tx), '_process_one', autospec=True) as handler, self.assertRaises(AccessError):
            job.perform()
        handler.assert_not_called()          # a lost right never reaches the handler
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'new')
        self.assertFalse(self.move_count(tx))
        self.assertFalse(tx.booking_ids)

    # -- a right revoked between enqueue and run (committed, independent cursors) ----------------------
    @mute_logger('odoo.addons.queue_job.controllers.main')
    def revoked_run(self, tag, number, method, handler, ttype, amount, order_sn='', tx_vals=None):
        """The job's user loses the transaction company after the job was enqueued: the committed job fails
        (a lost right never books), and nothing else changes. Returns the transaction's state before and after."""
        with self.committed(tag) as ids:
            with self.cursor_env() as env:
                wallet = CommittedWallet(env, tag, number, ids)
                user = wallet.user('op')
                tx = wallet.tx(ttype, amount, order_sn, **(tx_vals or {}))
                uuid = wallet.enqueue(tx, method, user)
                job = Job.load(env, uuid)
                job.set_enqueued()
                job.store()
                user.write({'company_ids': [Command.set([wallet.main_id])]})      # the right is revoked
                ids.update(tx=tx.id, user=user.id)
                before = (tx.state, tx.review_kind)
                env.cr.commit()
            with self.cursor_env() as env:                                         # the worker, own transaction
                job = RunJobController._acquire_job(env, uuid)
                self.assertTrue(job)
                self.assertEqual(job.env.uid, ids['user'])
                self.assertFalse(job.env.su)
                with patch.object(type(env['omni.shopee.wallet.transaction']), handler, autospec=True) as called, \
                        self.assertRaises(AccessError):
                    RunJobController._runjob(env, job)
                called.assert_not_called()
            with self.cursor_env() as env:
                tx = env['omni.shopee.wallet.transaction'].browse(ids['tx'])
                self.assertEqual(env['queue.job'].search([('uuid', '=', uuid)]).state, 'failed')
                self.assertFalse(tx.booking_ids)
                self.assertFalse(env['account.move'].search_count([('company_id', '=', ids['company'])]))
                return before, (tx.state, tx.review_kind)

    def test_company_revoked_between_enqueue_and_run_fails_the_job_and_books_nothing(self):
        before, after = self.revoked_run('T6R', 31, '_shopee_wallet_process', '_process_one', T_FSF, -1500)
        self.assertEqual((before, after), ((('new', False)), ('new', False)))

    def test_rematch_job_of_a_revoked_company_fails_and_keeps_the_transaction_to_review(self):
        review = {'state': 'to_review', 'review_kind': 'no_escrow'}
        before, after = self.revoked_run('T6M', 32, '_shopee_wallet_rematch', '_rematch_one', T_ESCROW_ADD, 1000,
                                         order_sn='990101REM0001', tx_vals=review)
        self.assertEqual((before, after), (('to_review', 'no_escrow'), ('to_review', 'no_escrow')))

    # -- two real cursors -----------------------------------------------------------------------------
    @mute_logger('odoo.sql_db')
    def test_two_real_cursors_book_one_transaction_once(self):
        for run in range(20):
            with self.subTest(run=run), self.committed('T6D') as ids:
                with self.cursor_env() as env:
                    wallet = CommittedWallet(env, 'T6D', 40, ids)
                    tx = wallet.tx(T_FSF, -1500)
                    uuid = wallet.enqueue(tx, '_shopee_wallet_process', wallet.user('op'))
                    ids['tx'] = tx.id
                    env.cr.commit()
                with self.cursor_env() as env_a, self.cursor_env() as env_b:
                    job_a = Job.load(env_a, uuid)
                    job_a.perform()                              # holds the transaction lock, not committed
                    self.assertEqual(job_a.recordset.state, 'booked')
                    job_b = Job.load(env_b, uuid)                # a fresh snapshot taken before A commits
                    with self.assertRaises(RetryableJobError):
                        job_b.perform()                          # NOWAIT: transient, the queue retries it
                    env_b.cr.rollback()
                    env_a.cr.commit()
                    job_b = Job.load(env_b, uuid)                # reloaded in a new transaction, after A's commit
                    self.assertEqual(job_b.recordset.state, 'booked')
                    job_b.perform()
                    self.assertEqual(job_b.recordset.state, 'booked')
                    env_b.cr.rollback()
                with self.cursor_env() as env:
                    bookings = env['omni.shopee.wallet.booking'].search_count([('wallet_tx_id', '=', ids['tx'])])
                    self.assertEqual(bookings, 1)
                    self.assertEqual(env['account.move'].search_count([('company_id', '=', ids['company'])]), 1)

    @mute_logger('odoo.sql_db')
    def test_order_lock_nowait_branch_when_the_row_is_only_locked(self):
        sn = '990101LOCK0001'
        with self.committed('T6L') as ids:
            with self.cursor_env() as env:
                wallet = CommittedWallet(env, 'T6L', 41, ids)
                tx = wallet.tx(T_ESCROW_ADD, 1000, sn)
                uuid = wallet.enqueue(tx, '_shopee_wallet_process', wallet.user('op'))
                env['omni.shopee.wallet.order.lock'].create({'store_id': wallet.store.id, 'order_sn': sn})
                ids.update(tx=tx.id, store=wallet.store.id)
                env.cr.commit()
            with self.cursor_env() as env_a, self.cursor_env() as env_b:
                # A only locks the row (no UPDATE): B's INSERT ... ON CONFLICT DO NOTHING does not wait and
                # reaches the NOWAIT branch.
                env_a.cr.execute('SELECT id FROM omni_shopee_wallet_order_lock WHERE store_id = %s AND order_sn = %s '
                                 'FOR UPDATE', [ids['store'], sn])
                job = Job.load(env_b, uuid)
                with self.assertRaises(RetryableJobError):
                    job.perform()
                self.assertEqual(env_b['omni.shopee.wallet.transaction'].browse(ids['tx']).state, 'new')
                lock = env_b['omni.shopee.wallet.order.lock']       # no job context: a readable message instead
                with self.assertRaises(UserError):
                    lock._acquire(env_b['omni.store'].browse(ids['store']), sn)

    @mute_logger('odoo.sql_db')
    def test_escrow_posting_and_wallet_processing_of_the_same_order_serialize(self):
        sn = '990101SERI0001'
        for run in range(3):
            with self.subTest(run=run), self.committed('T6S') as ids:
                with self.cursor_env() as env:
                    wallet = CommittedWallet(env, 'T6S', 50, ids)
                    _order, _invoice, escrow = wallet.order_flow(sn)
                    tx = wallet.tx(T_ESCROW_ADD, 100, sn)           # new, and older than the wait window
                    ids.update(tx=tx.id, escrow=escrow.id, order=_order.id)
                    env.cr.commit()
                company = [ids['company']]
                with self.cursor_env() as env_a, self.cursor_env() as env_b:
                    env_a = env_a(context={'allowed_company_ids': company})
                    env_b = env_b(context={'allowed_company_ids': company})
                    tx_a = env_a['omni.shopee.wallet.transaction'].browse(ids['tx'])
                    tx_a.with_company(tx_a.company_id)._process_one()
                    self.assertEqual((tx_a.state, tx_a.booking_id.kind, tx_a.suspense), ('booked', 'suspense', True))
                    self.assertFalse(tx_a.booking_id.cancelled_at)        # A holds the order lock, uncommitted
                    env_b.cr.execute("SET LOCAL lock_timeout = '500ms'")
                    escrow_b = env_b['omni.shopee.escrow'].browse(ids['escrow'])
                    with self.assertRaises(psycopg2.errors.LockNotAvailable):
                        escrow_b._settlement_preflight(True)             # blocked at the lock INSERT, not stale
                    env_a.cr.commit()
                    env_b.cr.rollback()
                    escrow_b = env_b['omni.shopee.escrow'].browse(ids['escrow'])
                    escrow_b.write({'order_id': ids['order']})
                    escrow_b._sync_state_after_apply()                   # the real reopening of a no_order escrow
                    self.assertEqual(escrow_b.state, 'ready')
                    escrow_b._try_post()                                 # the real posting path
                    self.assertEqual(escrow_b.state, 'to_review')
                    self.assertIn('suspense account', escrow_b.review_reason)
                    self.assertIn(tx_a.transaction_id, escrow_b.review_reason)
                    self.assertFalse(escrow_b.payment_id)
                    self.assertFalse(env_b['account.payment'].search_count([('company_id', '=', ids['company'])]))
                    env_b.cr.rollback()

    # -- rematch, payment states, credit notes -------------------------------------------------------
    def test_rematch_through_a_stored_job_as_the_real_user_posts_nothing_as_superuser(self):
        sn = self.escrow_alias(267123)
        _order, escrow = self.settle_escrow(sn)
        tx = self.make_tx(T_ESCROW_ADD, 267123, order_sn=sn)
        tx._wallet_write({'state': 'to_review', 'review_kind': 'no_escrow'})
        payments = self.env['account.payment'].search_count([])
        job = self.stored_job(tx, '_shopee_wallet_rematch')
        matched, chain = [], []
        with self.spy_on('omni.shopee.wallet.transaction', '_match_escrow', matched, self.who), \
                self.spy_on('omni.shopee.wallet.transaction', '_lock_chain', chain, self.who):
            job.perform()
        expected = (self.cron_operator.id, False, self.company.id)
        self.assertEqual((matched, chain), ([expected], [expected]))
        tx.invalidate_recordset()
        self.assertEqual((tx.state, tx.payment_id), ('matched', escrow.payment_id))
        self.assertEqual(self.env['account.payment'].search_count([]), payments)     # matching only

    def test_a_reconciled_payment_still_matches_and_a_cancelled_one_is_refused(self):
        jobs = (
            (267123, '_shopee_wallet_process'),
            (84333, '_shopee_wallet_rematch'),
        )
        for amount, method in jobs:
            sn = self.escrow_alias(amount)
            _order, escrow = self.settle_escrow(sn)
            for state, expected in (
                    ('reconciled', 'matched'), ('in_process', 'amount_mismatch'), ('canceled', 'amount_mismatch')):
                with self.subTest(state=state, method=method):
                    self.env.cr.execute('UPDATE account_payment SET state = %s WHERE id = %s',
                                        [state, escrow.payment_id.id])
                    escrow.payment_id.invalidate_recordset(['state'])
                    tx = self.make_tx(T_ESCROW_ADD, amount, order_sn=sn)
                    if method == '_shopee_wallet_rematch':
                        tx._wallet_write({'state': 'to_review', 'review_kind': 'no_escrow'})
                    self.stored_job(tx, method).perform()
                    tx.invalidate_recordset()
                    if expected == 'matched':
                        self.assertEqual((tx.state, tx.payment_id), ('matched', escrow.payment_id))
                    else:
                        self.assertEqual((tx.state, tx.review_kind), ('to_review', expected))

    def test_credit_note_lookup_does_not_leak_sudo_into_reconcile(self):
        sn = self.escrow_alias(267123)
        _escrow, refund = self.late_refund(sn)
        # The user's main company is another one: the job must still work in the transaction's company.
        self.cron_operator.write({
            'company_id': self.company_b.id, 'company_ids': [Command.set([self.company_b.id, self.company.id])]})
        tx = self.make_tx(T_RR, -refund.amount_residual, order_sn=sn)
        job = self.stored_job(tx, '_shopee_wallet_process')
        reconciled, opened = [], []
        original = type(tx)._open_refunds

        def open_refunds(records, escrow, order=None):
            refunds = original(records, escrow, order=order)
            opened.append(self.who(refunds))  # the lookup goes through a sudo'd order: it must come back as the user
            return refunds
        with self.spy_on('account.move.line', 'reconcile', reconciled, self.who), \
                patch.object(type(tx), '_open_refunds', autospec=True, side_effect=open_refunds):
            job.perform()
        self.assertEqual(tx.state, 'booked')
        self.assertTrue(reconciled)
        self.assertEqual(opened, [(self.cron_operator.id, False, self.company.id)])
        for call in reconciled:
            self.assertEqual(call, (self.cron_operator.id, False, self.company.id))

    def test_rematch_never_books_suspense_with_the_actor_check(self):
        sn = 'NOESC2'
        tx = self.make_tx(T_ESCROW_ADD, 5000, order_sn=sn)
        self.stored_job(tx, '_shopee_wallet_process').perform()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'no_escrow'))
        self.escrow_record(sn, state='skipped', skip_reason='cancelled_empty')
        self.stored_job(tx, '_shopee_wallet_rematch').perform()
        tx.invalidate_recordset()
        self.assertEqual((tx.state, tx.review_kind, tx.suspense), ('to_review', 'no_escrow', False))
        self.assertFalse(tx.booking_ids)
        self.assertFalse(self.move_count(tx))

    # -- cancelling a settlement reopens the wallet transaction matched to its payment -----------------
    def test_cancel_settlement_reopens_the_matched_transaction_and_it_matches_the_new_payment(self):
        sn = self.escrow_alias(267123)
        _order, escrow = self.settle_escrow(sn)
        tx = self.make_tx(T_ESCROW_ADD, 267123, order_sn=sn)
        tx._process_one()
        old = escrow.payment_id
        self.assertEqual((tx.state, tx.payment_id), ('matched', old))
        escrow.with_user(self.manager).action_cancel_settlement('Wrong settlement')
        old.invalidate_recordset()
        self.assertEqual(old.state, 'canceled')
        self.assertEqual((tx.state, tx.escrow_id.id, tx.payment_id.id, tx.review_kind), ('new', False, False, False))
        escrow.with_user(self.manager).action_retry()
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        new = escrow.payment_id
        self.assertNotEqual(new, old)
        tx._process_one()
        self.assertEqual((tx.state, tx.payment_id), ('matched', new))

    def test_cancel_settlement_locks_the_order_before_the_matched_transaction(self):
        sn = self.escrow_alias(267123)
        _order, escrow = self.settle_escrow(sn)
        tx = self.make_tx(T_ESCROW_ADD, 267123, order_sn=sn)
        tx._process_one()
        calls = []
        lock_model = type(self.env['omni.shopee.wallet.order.lock'])
        tx_model = type(self.Tx)
        original_acquire = lock_model._acquire
        original_lock = tx_model._lock_tx

        def acquire(records, *args, **kwargs):
            calls.append('order')
            return original_acquire(records, *args, **kwargs)

        def lock(records, *args, **kwargs):
            calls.append('transaction')
            return original_lock(records, *args, **kwargs)

        with patch.object(lock_model, '_acquire', autospec=True, side_effect=acquire), \
                patch.object(tx_model, '_lock_tx', autospec=True, side_effect=lock):
            escrow.with_user(self.manager).action_cancel_settlement('Wrong settlement')
        self.assertEqual(calls[:2], ['order', 'transaction'])
