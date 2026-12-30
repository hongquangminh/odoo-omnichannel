# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,import-error,no-name-in-module,too-many-locals
"""Two real transactions contend for one escrow; no timing or fake job context."""
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch

from psycopg2.extensions import TransactionRollbackError

from odoo import SUPERUSER_ID, api
from odoo.sql_db import db_connect
from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

from odoo.addons.omni_core.tests.common import create_store_without_default_products
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


@tagged('post_install', '-at_install')
class TestEscrowConcurrency(TransactionCase):
    """Commit isolated fixture records and remove every committed business record."""

    @contextmanager
    def cursor_env(self):
        """Use independent PostgreSQL transactions as in the import concurrency tests."""
        cr = db_connect(self.env.cr.dbname).cursor()
        try:
            yield api.Environment(cr, SUPERUSER_ID, {})
        finally:
            cr.rollback()
            cr.close()

    @contextmanager
    def committed_escrow(self, with_escrow=True):
        """Set up one mapped order, its invoice, a wallet and, unless told otherwise, a released ready escrow."""
        with self.cursor_env() as env:
            company = env.company
            accounts = env['account.account']
            for code, kind in [('RC', 'asset_receivable'), ('CL', 'liability_payable'),
                               ('OU', 'asset_current'), ('IN', 'income'), ('AD', 'expense')]:
                accounts |= env['account.account'].create({
                    'name': 'Task 6 concurrency ' + code, 'code': 'S2CX' + code,
                    'account_type': kind,
                    'reconcile': kind in ('asset_receivable', 'liability_payable', 'asset_current'),
                    'company_ids': [(6, 0, company.ids)],
                })
            receivable, clearing, outstanding, income, adjustment = accounts
            partner = env['res.partner'].create({
                'name': 'Task 6 concurrency buyer', 'property_account_receivable_id': receivable.id,
                'property_account_payable_id': clearing.id,
            })
            wallet = env['account.journal'].create({'name': 'Task 6 concurrency wallet', 'code': 'S2CW',
                                                    'type': 'bank', 'company_id': company.id})
            (wallet.inbound_payment_method_line_ids | wallet.outbound_payment_method_line_ids).write({
                'payment_account_id': outstanding.id})
            generated_accounts = wallet.default_account_id
            journal = env['account.journal'].create({'name': 'Task 6 concurrency sale', 'code': 'S2CS',
                                                     'type': 'sale', 'company_id': company.id})
            store = create_store_without_default_products(env, {
                'name': 'Task 6 concurrency store', 'channel': 'shopee', 'company_id': company.id,
                'shopee_escrow_start_date': '2026-09-01', 'shopee_wallet_journal_id': wallet.id,
                'shopee_vendor_partner_id': partner.id, 'shopee_fee_clearing_account_id': clearing.id,
                'shopee_adjustment_account_id': adjustment.id,
            })
            product = env['product.product'].create({'name': 'Task 6 concurrency service', 'type': 'service'})
            order = env['sale.order'].create({
                'partner_id': partner.id, 'company_id': company.id, 'omni_store_id': store.id,
                'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100,
                                       'tax_ids': [(5, 0, 0)]})],
            })
            invoice = env['account.move'].create({
                'move_type': 'out_invoice', 'partner_id': partner.id, 'company_id': company.id,
                'journal_id': journal.id, 'invoice_date': '2026-11-10',
                'invoice_line_ids': [(0, 0, {
                    'name': 'Escrow concurrency', 'quantity': 1, 'price_unit': 100,
                    'account_id': income.id, 'tax_ids': [(5, 0, 0)],
                    'sale_line_ids': [(6, 0, order.order_line.ids)],
                })],
            })
            invoice.action_post()
            order._omni_create_mapping(store, 'S2-CONCURRENT')
            escrow = env['omni.shopee.escrow'].create({
                'store_id': store.id, 'order_id': order.id, 'order_sn': 'S2-CONCURRENT', 'state': 'ready',
                'currency_id': company.currency_id.id, 'release_time': '2026-11-10 17:30:00',
                'escrow_amount': 100, 'escrow_amount_after_adjustment': 100,
                'raw_data': {'order_income': {'escrow_amount': 100, 'escrow_amount_after_adjustment': 100}},
            })
            if not with_escrow:
                escrow.with_context(module_uninstall=True).unlink()
                escrow = env['omni.shopee.escrow']
            ids = (escrow.id, store.id, order.id, invoice.id, partner.id, wallet.id, journal.id,
                   (accounts | generated_accounts).ids, product.id)
            env.cr.commit()
        try:
            yield ids[0] if with_escrow else ids[1]
        finally:
            with self.cursor_env() as env:
                (_escrow_id, store_id, order_id, invoice_id, partner_id, wallet_id, journal_id,
                 account_ids, product_id) = ids
                escrow = env['omni.shopee.escrow'].search([('store_id', '=', store_id)])
                payment = escrow.payment_id
                escrow.settlement_id.partial_ids.unlink()
                escrow._sudo_unfrozen().write({'state': 'ready', 'payment_id': False, 'settlement_id': False})
                escrow.settlement_log_ids.unlink()
                escrow.with_context(module_uninstall=True).unlink()
                if payment:
                    payment.action_draft()
                    payment.action_cancel()
                    payment.unlink()
                invoice = env['account.move'].browse(invoice_id)
                invoice.button_draft()
                invoice.unlink()
                env['omni.external.mapping'].search([('store_id', '=', store_id)]).unlink()
                env['queue.job'].search([('identity_key', '=like', f'shopee_escrow:{store_id}:%')]).unlink()
                env['sale.order'].browse(order_id).unlink()
                env['omni.store'].browse(store_id).unlink()
                env['account.journal'].browse([wallet_id, journal_id]).unlink()
                env['product.product'].browse(product_id).unlink()
                env['res.partner'].browse(partner_id).unlink()
                env['account.account'].browse(account_ids).unlink()
                env.cr.commit()

    @mute_logger('odoo.sql_db')
    def test_sync_busy_row_retries_before_replacing_amounts(self):
        """A real contending transaction prevents applying API data before the posting lock."""
        with self.committed_escrow() as escrow_id:
            with self.cursor_env() as env_a, self.cursor_env() as env_b:
                env_b.cr.execute("SET LOCAL lock_timeout = '100ms'")
                first = env_a['omni.shopee.escrow'].browse(escrow_id)
                second = env_b['omni.shopee.escrow'].browse(escrow_id)
                first._lock_row()
                detail = {'order_sn': first.order_sn,
                          'order_income': {'escrow_amount': 999, 'escrow_amount_after_adjustment': 999}}
                job = Job(second.store_id._shopee_sync_escrow, args=(second.order_sn,), channel='root.shopee')
                job.store()
                with patch.object(ShopeeAPIClient, 'get_escrow_detail_full', return_value=detail), \
                     self.assertRaises(RetryableJobError):
                    job.perform()
                second.invalidate_recordset()
                self.assertEqual(second.escrow_amount, 100)
                self.assertEqual(second.raw_data, first.raw_data)

    @mute_logger('odoo.sql_db')
    def test_sync_and_backlog_create_one_payment(self):
        """The second transaction retries while the winner posts; the committed result is unique."""
        with self.committed_escrow() as escrow_id:
            with self.cursor_env() as env_a, self.cursor_env() as env_b:
                first = env_a['omni.shopee.escrow'].browse(escrow_id)
                second = env_b['omni.shopee.escrow'].browse(escrow_id)
                job = Job(second._shopee_post_from_backlog, channel='root.shopee')
                job.store()
                first._try_post()
                self.assertEqual(first.state, 'posted', first.review_reason)
                with self.assertRaises(RetryableJobError):
                    job.perform()
                env_a.cr.commit()
            with self.cursor_env() as env:
                escrow = env['omni.shopee.escrow'].browse(escrow_id)
                escrow._try_post()
                self.assertEqual((escrow.state, env['account.payment'].search_count([
                    ('memo', '=', 'S2-CONCURRENT'), ('journal_id', '=', escrow.payment_id.journal_id.id),
                ])), ('posted', 1))

    def _run_overlapping_syncs(self, store_id):
        """Let a whole second job commit while the first one waits for Shopee, then retry the first."""
        detail = {'order_sn': 'S2-CONCURRENT', 'return_order_sn_list': [],
                  'order_income': {'escrow_amount': 100, 'escrow_amount_after_adjustment': 100}}
        winner_runs = []

        def sync_job(env):
            job = Job(env['omni.store'].browse(store_id)._shopee_sync_escrow, args=('S2-CONCURRENT',),
                      kwargs={'release_time': datetime(2026, 11, 10, 17, 30)}, channel='root.shopee',
                      identity_key=f'shopee_escrow:{store_id}:S2-CONCURRENT')
            job.store()
            return job

        def get_detail(*_args):
            if not winner_runs:
                winner_runs.append(True)
                with self.cursor_env() as env:
                    env.cr.execute("SET LOCAL lock_timeout = '5s'")
                    sync_job(env).perform()
                    env.cr.commit()
            return detail

        currency = {'currency': self.env.company.currency_id.name}
        with patch.object(ShopeeAPIClient, 'get_escrow_detail_full', side_effect=get_detail), \
             patch.object(ShopeeAPIClient, 'get_order_detail', return_value=currency):
            with self.cursor_env() as env:
                # queue_job retries both of these: its own error and PostgreSQL concurrency errors.
                with self.assertRaises((RetryableJobError, TransactionRollbackError)):
                    sync_job(env).perform()
            with self.cursor_env() as env:
                sync_job(env).perform()
                env.cr.commit()

    def _assert_settled_once(self, store_id):
        with self.cursor_env() as env:
            escrow = env['omni.shopee.escrow'].search([('store_id', '=', store_id)])
            self.assertEqual((len(escrow), escrow.state), (1, 'posted'), escrow.review_reason)
            journal = escrow.store_id.shopee_wallet_journal_id
            payments = env['account.payment'].search([('journal_id', '=', journal.id)])
            self.assertEqual(payments, escrow.payment_id)
            self.assertEqual(env['account.move'].search([('journal_id', '=', journal.id)]), payments.move_id)
            self.assertEqual(payments.move_id.state, 'posted')
            self.assertEqual(len(escrow.order_id.invoice_ids), 1)
            self.assertEqual(escrow.order_id.invoice_ids.amount_residual, 0)

    @mute_logger('odoo.sql_db')
    def test_two_sync_jobs_create_one_new_escrow(self):
        """Two jobs for a release with no escrow yet leave one escrow, payment and journal entry."""
        with self.committed_escrow(with_escrow=False) as store_id:
            self._run_overlapping_syncs(store_id)
            self._assert_settled_once(store_id)

    @mute_logger('odoo.sql_db')
    def test_two_sync_jobs_settle_a_waiting_escrow_once(self):
        """Two jobs for an escrow awaiting settlement post it once; the loser retries and ends cleanly."""
        with self.committed_escrow() as escrow_id:
            with self.cursor_env() as env:
                store_id = env['omni.shopee.escrow'].browse(escrow_id).store_id.id
            self._run_overlapping_syncs(store_id)
            self._assert_settled_once(store_id)
