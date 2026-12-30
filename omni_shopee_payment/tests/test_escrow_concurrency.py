# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,import-error,no-name-in-module,too-many-locals
"""Two real transactions contend for one escrow; no timing or fake job context."""
from contextlib import contextmanager
from unittest.mock import patch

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
    def committed_escrow(self):
        """Set up just one invoice, a configured wallet and a released ready escrow."""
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
            escrow = env['omni.shopee.escrow'].create({
                'store_id': store.id, 'order_id': order.id, 'order_sn': 'S2-CONCURRENT', 'state': 'ready',
                'currency_id': company.currency_id.id, 'release_time': '2026-11-10 17:30:00',
                'escrow_amount': 100, 'escrow_amount_after_adjustment': 100,
                'raw_data': {'order_income': {'escrow_amount': 100, 'escrow_amount_after_adjustment': 100}},
            })
            ids = (escrow.id, store.id, order.id, invoice.id, partner.id, wallet.id, journal.id,
                   (accounts | generated_accounts).ids, product.id)
            env.cr.commit()
        try:
            yield ids[0]
        finally:
            with self.cursor_env() as env:
                (escrow_id, store_id, order_id, invoice_id, partner_id, wallet_id, journal_id,
                 account_ids, product_id) = ids
                escrow = env['omni.shopee.escrow'].browse(escrow_id)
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
