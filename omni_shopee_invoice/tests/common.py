# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=invalid-name,protected-access
"""Shared fixtures for Shopee fee invoices."""

from collections import defaultdict

from odoo.fields import Command
from odoo.tests.common import new_test_user

# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.omni_shopee_payment.models.omni_shopee_escrow import _POST_GRANT
# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.omni_shopee_payment.tests.common import ShopeePaymentCase
# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.queue_job.job import Job

from ..const import FEE_TYPE_KEYS
from .invoice_fixtures import build_invoice_xml, vat
from .itemised_fixtures import build_itemised_xlsx


def mark_fixture_escrows_posted(escrows):
    """Mark synthetic fee fixtures as posted after their journal items are in place."""
    escrows.with_context(omni_escrow_post_grant=_POST_GRANT).write({'state': 'posted'})


def unlink_stores_with_actions(stores):
    """Remove committed test stores *and* the server actions of their crons: ``omni.store.unlink`` of omni_core
    deletes the crons but leaves their ``ir.actions.server`` rows behind (62 of them after a full run, 8 from these
    tests)."""
    actions = (stores.inventory_cron_id | stores.receive_orders_cron_id).sudo().ir_actions_server_id
    stores.unlink()
    actions.sudo().unlink()


BUYER_VAT = '0300000002'
SELLER_VAT = '0100000001'
SHOP_ID = '99000001'
USERNAME = 'demo.shop'


class ShopeeInvoiceCase(ShopeePaymentCase):
    """A VND company with a configured Shopee store and accounting-only users."""

    company_currency_xmlid = 'base.VND'

    @classmethod
    def setUpClass(cls):
        """Add invoice settings to the shared payment fixtures."""
        super().setUpClass()
        cls.company.tax_calculation_rounding_method = 'round_per_line'
        cls.company.partner_id.vat = BUYER_VAT
        cls.shopee_partner.vat = SELLER_VAT
        cls.exp_accounts = {
            fee_type: cls._make_account(f'SPI{index}', f'Shopee {fee_type} expense', 'expense')
            for index, fee_type in enumerate(('commission', 'service', 'transaction', 'ams'), start=1)
        }
        cls.refund_account = cls._make_account('SPRF1', 'Shopee fee refunds', 'income_other')
        cls.counter = cls._make_account('SPCTR1', 'Shopee fee counterpart', 'asset_current', reconcile=True)
        cls.tax_group = cls.env['account.tax.group'].create({
            'name': 'Shopee VAT', 'company_id': cls.company.id, 'country_id': cls.env.ref('base.vn').id,
        })
        tax_model = cls.env['account.tax'].with_context(default_tax_group_id=cls.tax_group.id)
        cls.vat_tax, cls.vat_tax_10 = tax_model.create([
            {'name': f'Shopee Input VAT {rate}%', 'amount': rate, 'amount_type': 'percent',
             'type_tax_use': 'purchase', 'price_include_override': 'tax_excluded'}
            for rate in (8, 10)
        ])
        journals = cls.env['account.journal']
        cls.bill_journal = journals.create({
            'name': 'Shopee Fee Bills', 'type': 'purchase', 'code': 'SPB1', 'company_id': cls.company.id})
        cls.misc_journal = journals.create({
            'name': 'Shopee Fee Adjustments', 'type': 'general', 'code': 'SPM1', 'company_id': cls.company.id})
        cls.shop_id = SHOP_ID
        cls.shopee_store.shopee_shop_id = SHOP_ID
        cls.shopee_store.write({
            'shopee_invoice_journal_id': cls.bill_journal.id,
            'shopee_invoice_misc_journal_id': cls.misc_journal.id,
            **{f'shopee_invoice_account_{fee_type}_id': account.id
               for fee_type, account in cls.exp_accounts.items()},
            'shopee_invoice_tax_ids': [Command.set(cls.vat_tax.ids)],
        })
        cls.manager_ab = new_test_user(
            cls.env, login='si_acc_manager_ab', groups='account.group_account_manager',
            company_id=cls.company_b.id, company_ids=[Command.set((cls.company | cls.company_b).ids)])

    DEFAULT_LINES = (('commission', 1000000), ('service', 300000), ('transaction', 200000))

    @staticmethod
    def split_total(total):
        """``(net, tax)`` with ``net + round_half_up(8% of net) == total``: an XML line worth ``total`` (about 7 %
        of totals have none; pick another amount then)."""
        base = int(round(total / 1.08))
        for net in range(base - 3, base + 4):
            if net + vat(net) == total:
                return net, vat(net)
        return None

    def lines_for(self, rows):
        """XML lines whose totals equal the itemised rows per fee type (positive minus negative)."""
        totals = defaultdict(int)
        for row in rows:
            totals[row[1]] += row[2]
        lines = []
        for fee_type in FEE_TYPE_KEYS:
            if fee_type in totals:
                split = self.split_total(totals[fee_type])
                self.assertTrue(split, f'{fee_type} total {totals[fee_type]} has no 8% split: change the amounts')
                lines.append((fee_type, *split))
        return tuple(lines)

    @staticmethod
    def rows_for(lines):
        """One invented order per typed XML line, worth the line total (tests that do not care about the orders)."""
        rows = []
        for index, line in enumerate(lines):
            key, net = line[0], line[1]
            if key in FEE_TYPE_KEYS:
                rows.append((f'P9NOFEE{index}', key, net + (line[2] if len(line) > 2 else vat(net))))
        return rows

    def make_invoice(self, rows=None, lines=None, itemised=True, user=None, number='1000001', **xml_kwargs):
        """Import an invoice for the test shop as the accountant (the real import path) and, unless
        ``itemised=False``, load its itemised list. Without ``lines`` the XML is derived from ``rows``; without
        ``rows`` the list is derived from the lines (one invented order per line)."""
        xml_kwargs.setdefault('seller_vat', SELLER_VAT)
        xml_kwargs.setdefault('buyer_vat', BUYER_VAT)
        xml_kwargs.setdefault('shop_id', SHOP_ID)
        xml_kwargs.setdefault('username', USERNAME)
        if lines is None:
            lines = self.lines_for(rows) if rows is not None else self.DEFAULT_LINES
        invoice = self.env['omni.shopee.fee.invoice'].with_user(user or self.accountant)._import_xml(
            build_invoice_xml(number=number, lines=lines, **xml_kwargs), 'invoice.xml')
        if itemised:
            self.load_itemised(invoice, self.rows_for(lines) if rows is None else rows, user=user)
        return invoice

    def load_itemised(self, invoice, rows, user=None, **xlsx_kwargs):
        """Import an itemised spreadsheet for this invoice as the given accountant."""
        xlsx_kwargs.setdefault('number', invoice.number)
        xlsx_kwargs.setdefault('series', invoice.series)
        xlsx_kwargs.setdefault('username', invoice.shop_username)
        invoice.with_user(user or self.accountant)._import_itemised(build_itemised_xlsx(rows, **xlsx_kwargs),
                                                                    'bang_ke.xlsx')
        return invoice

    def _fee_test_move(self, amount, account, partner, post=True, currency=None):
        """Create a small journal entry for a synthetic escrow fee or manual offset."""
        currency = currency or self.company.currency_id
        move = self.env['account.move'].create({
            'journal_id': self.misc_journal.id, 'date': '2026-09-15',
            'line_ids': [Command.create({
                'name': 'Synthetic fee', 'account_id': account.id, 'partner_id': partner.id,
                'balance': amount, 'currency_id': currency.id, 'amount_currency': amount,
            }), Command.create({
                'name': 'Synthetic fee counterpart', 'account_id': self.counter.id, 'balance': -amount,
            })],
        })
        if post:
            move.action_post()
        return move.line_ids.filtered(lambda line: line.account_id == account)

    # pylint: disable-next=too-many-arguments
    def make_fee(self, fee_type, amount, *, release='2026-09-15 00:00:00', state='posted',
                 link=True, account=None, partner=None, post=True, escrow=None, currency=None):
        """Build a synthetic escrow fee with a real journal item for candidate tests."""
        if not escrow:
            order_sn = f'TEST-SHOP-FEE-{self.env["omni.shopee.escrow"].search_count([])}'
            escrow = self.env['omni.shopee.escrow'].create({
                'store_id': self.shopee_store.id, 'order_sn': order_sn, 'release_time': release,
                'currency_id': self.company.currency_id.id, 'state': 'ready',
            })
        account = account or self.clearing
        partner = partner or self.shopee_partner
        item = self._fee_test_move(amount, account, partner, post=post, currency=currency) if link else False
        line = self.env['omni.shopee.escrow.line'].create({
            'escrow_id': escrow.id, 'fee_type': fee_type, 'label': fee_type, 'amount': amount,
            'account_id': account.id, 'move_line_id': item and item.id,
        })
        if state == 'posted':
            if escrow.state != 'posted':
                mark_fixture_escrows_posted(escrow)
        else:
            escrow.state = state
        return line

    @staticmethod
    def rows_of(*lines):
        """Build itemised rows from synthetic fee lines."""
        return [(line.escrow_id.order_sn, line.fee_type, int(line.amount)) for line in lines]

    def reconcile_partly(self, fee_line, amount):
        """Match an offset against a clearing line through the accounting ORM."""
        item = fee_line.move_line_id
        offset = self._fee_test_move(-amount, item.account_id, item.partner_id)
        (item | offset).reconcile()

    # pylint: disable-next=too-many-arguments
    def billed_case(self, *, commission=1080000, service=324000, transaction=216000,
                    listed=(1080000, 324000, 216000), refunds=(), number='1000001'):
        """Three fee lines on the books (``commission`` / ``service`` / ``transaction``, one order each), an invoice
        whose itemised list bills ``listed`` for those three orders (plus ``refunds``: ``(fee_index, amount)``
        negative rows of the same orders) and its draft bill. Returns ``(invoice, fees)``."""
        fees = [self.make_fee(fee_type, amount) for fee_type, amount in
                (('commission', commission), ('service', service), ('transaction', transaction))]
        orders = [(fee.escrow_id.order_sn, fee.fee_type) for fee in fees]
        rows = [(order_sn, fee_type, amount) for (order_sn, fee_type), amount in zip(orders, listed)]
        rows += [(orders[index][0], orders[index][1], -amount, '28/09/2026') for index, amount in refunds]
        invoice = self.make_invoice(rows=rows, number=number)
        invoice.with_user(self.accountant).action_create_bill()
        return invoice, fees

    def run_job(self, invoice):
        """Run the stored settlement job as a worker would: the confirming user, no elevation."""
        Job.load(self.env, invoice.settle_job_uuid).perform()
        invoice.invalidate_recordset()
        return invoice

    def settle(self, invoice, **confirm):
        """Confirm as the manager, then run the job the confirmation queued."""
        invoice.with_user(self.manager).action_confirm_settle(**confirm)
        return self.run_job(invoice)

    def make_fees_bulk(self, fee_type, amounts, release='2026-09-15 00:00:00'):
        """Many fee lines in few queries: one entry (a debit per amount, one counter line), one escrow each."""
        base = self.env['omni.shopee.escrow'].search_count([])
        names = [f'TEST-SHOP-BULK-{base}-{index:05d}' for index in range(len(amounts))]
        escrows = self.env['omni.shopee.escrow'].create([{
            'store_id': self.shopee_store.id, 'order_sn': name, 'release_time': release,
            'currency_id': self.company.currency_id.id, 'state': 'ready'} for name in names])
        total = sum(amounts)
        move = self.env['account.move'].create({
            'journal_id': self.misc_journal.id, 'date': release[:10],
            'line_ids': [Command.create({
                'account_id': self.clearing.id, 'partner_id': self.shopee_partner.id, 'name': name,
                'debit': max(amount, 0), 'credit': max(-amount, 0)}) for name, amount in zip(names, amounts)] + [
                Command.create({'account_id': self.counter.id, 'name': 'Synthetic fee counterpart',
                                'debit': max(-total, 0), 'credit': max(total, 0)})]})
        move.action_post()
        items = {item.name: item for item in move.line_ids if item.account_id == self.clearing}
        lines = self.env['omni.shopee.escrow.line'].create([{
            'escrow_id': escrow.id, 'fee_type': fee_type, 'label': fee_type, 'amount': amount,
            'account_id': self.clearing.id, 'move_line_id': items[name].id}
            for escrow, name, amount in zip(escrows, names, amounts)])
        mark_fixture_escrows_posted(escrows)
        return lines
