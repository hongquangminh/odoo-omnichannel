# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-function-docstring,protected-access,import-error,no-name-in-module
"""Cross-module test (spec 8.1): the wallet's credit-note close and the fee invoice settle meet on one account."""

import unittest

from odoo.modules.registry import Registry
from odoo.tests import tagged
from odoo.tests.common import get_db_name

from odoo.addons.omni_shopee_wallet.const import T_RR
from odoo.addons.omni_shopee_wallet.tests.common import ShopeeWalletCase

from .common import ShopeeInvoiceCase

RETURN_SHIPPING = 31650  # a synthetic return shipping fee, not a figure of any real shop


@tagged('post_install', '-at_install')
class TestRefundPairsWithPhase8(ShopeeInvoiceCase, ShopeeWalletCase):
    """The wallet closes a credit note with a difference, booking -(fees - return shipping) on the adjustment
    account; the fee invoice's refund entry books +fees there: what is left is the return shipping."""

    @classmethod
    def setUpClass(cls):
        if 'omni.shopee.wallet.transaction' not in Registry(get_db_name()):
            raise unittest.SkipTest('omni_shopee_wallet is not installed in the test database')
        super().setUpClass()

    def _adjust_balance(self):
        self.env['account.move.line'].flush_model()
        return sum(self.env['account.move.line'].search([('account_id', '=', self.adjust.id),
                                                         ('parent_state', '=', 'posted')]).mapped('balance'))

    def test_the_adjustment_account_keeps_only_the_return_shipping(self):
        order_sn = self.escrow_alias(267123)
        order, escrow = self.settle_escrow(order_sn)
        fees = escrow.line_ids.filtered(lambda line: line.fee_type in ('commission', 'service', 'transaction'))
        fee_total = int(sum(fees.mapped('amount')))
        return_so = self.make_return(order, 'RW1', status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(return_so)
        refund = return_so.invoice_ids.filtered(lambda move: move.move_type == 'out_refund')
        self.assertEqual(refund.amount_residual, escrow.escrow_amount + fee_total,
                         'fixture: the credit note is the escrow amount plus the three invoiced fees')
        before = self._adjust_balance()
        # Shopee takes back the escrow amount plus the return shipping
        tx = self.make_tx(T_RR, -(escrow.escrow_amount + RETURN_SHIPPING), order_sn=order_sn)
        tx._process_one()
        tx.with_user(self.manager).action_close_credit_note_with_difference()
        self.assertTrue(refund.currency_id.is_zero(refund.amount_residual))
        self.assertEqual(self._adjust_balance() - before, RETURN_SHIPPING - fee_total)   # wallet: Credit (fees - ship)
        # the month's invoice: three other orders carry the XML lines; the order is billed and given back in full
        others = [self.make_fee('commission', 1080000), self.make_fee('service', 324000),
                  self.make_fee('transaction', 216000)]
        rows = self.rows_of(*others, *fees) + [
            (fee.escrow_id.order_sn, fee.fee_type, -int(fee.amount), '28/09/2026') for fee in fees]
        invoice = self.make_invoice(rows=rows)                     # G_T 1,080,000 / 324,000 / 216,000
        invoice.with_user(self.accountant).action_create_bill()
        self.settle(invoice)
        self.assertEqual((invoice.state, invoice.settlement_ids.variance_total), ('settled', 0))
        self.assertEqual(invoice.settlement_ids.refund_total, fee_total)
        self.assertEqual(self._adjust_balance() - before, RETURN_SHIPPING)          # wallet + invoice: the ship
