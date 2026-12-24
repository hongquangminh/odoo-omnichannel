# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long

from datetime import timedelta
from unittest.mock import patch

from odoo import fields

from .common import ShopeePaymentCase

SN = 'SYN-ORDER-16'


class TestEscrowTryPost(ShopeePaymentCase):

    def _post_stub(self):
        return patch.object(type(self.env['omni.shopee.escrow']), '_post_settlement', autospec=True,
                            side_effect=lambda rec, lines: rec._write_posted_settlement({}))

    def test_no_order_skipped(self):
        escrow = self.sync(SN)
        self.assertEqual((escrow.state, escrow.skip_reason), ('skipped', 'no_order'))

    def test_waits_for_invoice_then_times_out_in_backlog(self):
        self.make_order(SN, self.invoice_amount(SN))
        escrow = self.sync(SN)
        self.assertEqual(escrow.state, 'ready')
        escrow.ready_since = fields.Datetime.now() - timedelta(days=8)
        escrow._try_post()
        self.assertEqual(escrow.state, 'to_review')
        self.assertIn('invoice', escrow.review_reason)

    def test_balanced_goes_to_post(self):
        order = self.make_order(SN, self.invoice_amount(SN))
        self.invoice(order)
        with self._post_stub():
            escrow = self.sync(SN)
        self.assertEqual(escrow.state, 'posted')
        self.assertEqual(escrow.difference, 0)
        self.assertEqual(escrow.receivable_at_check, 412000)

    def test_difference_above_tolerance(self):
        order = self.make_order(SN, self.invoice_amount(SN) + 5)
        self.invoice(order)
        escrow = self.sync(SN)
        self.assertEqual(escrow.state, 'to_review')
        self.assertEqual(escrow.difference, 5)

    def test_tax_on_invoice_goes_to_review(self):
        group = self.env['account.tax.group'].create({'name': 'VAT test', 'company_id': self.company.id})
        tax = self.env['account.tax'].create({'name': 'VAT 10', 'amount': 10, 'type_tax_use': 'sale',
                                              'tax_group_id': group.id})
        order = self.make_order(SN, self.invoice_amount(SN))
        order.order_line.tax_ids = tax
        self.invoice(order)
        escrow = self.sync(SN)
        self.assertEqual(escrow.state, 'to_review')

    def test_two_invoices_summed(self):
        order = self.make_order(SN, 313000)
        order.order_line = [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 1,
                                    'price_unit': 99000, 'tax_ids': [(5, 0, 0)]})]
        line2 = order.order_line[-1]
        line2.qty_delivered = 1
        inv1 = order._create_invoices()
        inv1.invoice_line_ids.filtered(lambda line: line.price_unit == 99000).unlink()
        inv1.write({'journal_id': self.sale_journal.id, 'invoice_date': fields.Date.today()})
        inv1.action_post()
        self.invoice(order)
        with self._post_stub():
            escrow = self.sync(SN)
        self.assertEqual(escrow.receivable_at_check, 412000)
        self.assertEqual(escrow.state, 'posted')

    def test_unknown_fee_goes_to_review(self):
        order = self.make_order(SN, self.invoice_amount(SN))
        self.invoice(order)
        detail = self.fixture(SN)
        detail['order_income']['brand_new_fee'] = 1000
        detail['order_income']['escrow_amount'] -= 1000
        detail['order_income']['escrow_amount_after_adjustment'] -= 1000
        escrow = self.sync(SN, detail=detail)
        self.assertEqual(escrow.state, 'to_review')
        self.assertEqual(escrow.difference, 1000)

    def test_cancelled_order_with_invoice_to_review(self):
        order = self.make_order(SN, self.invoice_amount(SN))
        self.invoice(order)
        order._action_cancel()  # keeps the posted invoice; the test is about the escrow branch
        escrow = self.sync(SN)
        self.assertEqual(escrow.state, 'to_review')

    def test_cancelled_empty_skipped(self):
        order = self.make_order(SN, 1)
        order._action_cancel()
        detail = {'order_sn': SN, 'order_income': {}, 'return_order_sn_list': []}
        escrow = self.sync(SN, detail=detail)
        self.assertEqual((escrow.state, escrow.skip_reason), ('skipped', 'cancelled_empty'))

    def test_shopee_vnd_but_order_in_company_currency_to_review(self):
        if self.env.company.currency_id == self.vnd:
            self.skipTest('company currency is VND')
        order = self.make_order(SN, self.invoice_amount(SN))  # SO / invoice in USD
        self.invoice(order)
        escrow = self.sync(SN, shopee_currency='VND')
        self.assertEqual(escrow.state, 'to_review')
        self.assertIn('VND', escrow.review_reason)
        self.assertFalse(escrow.payment_id)

    def test_unknown_shopee_currency_to_review(self):
        order = self.make_order(SN, self.invoice_amount(SN))
        self.invoice(order)
        escrow = self.sync(SN, shopee_currency='XXX')
        self.assertEqual(escrow.state, 'to_review')
        self.assertIn('currency', escrow.review_reason)

    def test_foreign_currency_credit_note_blocks_settlement(self):
        order_sn = 'TEST-CREDIT-CURRENCY'
        order = self.make_order(order_sn, 100)
        invoice = self.invoice(order)
        refund_currency = self.vnd if invoice.currency_id != self.vnd else self.env.ref('base.USD')
        refund_currency.active = True
        refund = invoice._reverse_moves(default_values_list=[{
            'currency_id': refund_currency.id, 'invoice_date': invoice.invoice_date,
        }])
        refund.invoice_line_ids.write({'price_unit': 25, 'sale_line_ids': [(6, 0, order.order_line.ids)]})
        refund.action_post()
        self.assertEqual(refund.currency_id, refund_currency)
        self.assertEqual(refund.amount_residual, 25)

        detail = {'order_sn': order_sn, 'order_income': {'escrow_amount': 75, 'escrow_amount_after_adjustment': 75}}
        with self._post_stub() as post:
            escrow = self.sync(order_sn, detail=detail)
        post.assert_not_called()
        self.assertEqual(escrow.state, 'to_review')
        self.assertIn('currency', escrow.review_reason)
        self.assertEqual(escrow.receivable_at_check, 0)

    def test_to_review_not_picked_by_try_post(self):
        self.make_order(SN, 1)
        escrow = self.sync(SN, released=False)
        escrow.write({'state': 'to_review'})
        escrow._try_post()
        self.assertEqual(escrow.state, 'to_review')

    def test_zero_escrow_with_fees_to_review(self):
        order = self.make_order(SN, 37700)
        self.invoice(order)
        detail = {'order_sn': SN, 'return_order_sn_list': [],
                  'order_income': {'original_cost_of_goods_sold': 37700, 'commission_fee': 37700,
                                    'escrow_amount': 0, 'escrow_amount_after_adjustment': 0}}
        escrow = self.sync(SN, detail=detail)
        self.assertEqual(escrow.state, 'to_review')
        self.assertIn('zero', escrow.review_reason)

    def test_pending_return_missing_in_odoo_to_review(self):
        order = self.make_order(SN, self.invoice_amount(SN))
        self.invoice(order)
        detail = self.fixture(SN)
        detail['order_income']['seller_return_refund'] = -50000
        detail['return_order_sn_list'] = ['RET_NONEXISTENT_99']
        escrow = self.sync(SN, detail=detail)
        self.assertEqual(escrow.state, 'to_review')
        self.assertIn('RET_NONEXISTENT_99', escrow.review_reason)

    def test_pending_return_waits_for_credit_note_then_times_out(self):
        order = self.make_order(SN, self.invoice_amount(SN))
        self.invoice(order)
        # a draft return cannot get its credit note: the escrow waits for it, then times out
        self.make_return(order, 'RET_PENDING_01', status='PROCESSING', confirm=False)
        detail = self.fixture(SN)
        detail['order_income']['seller_return_refund'] = -50000
        detail['return_order_sn_list'] = ['RET_PENDING_01']
        escrow = self.sync(SN, detail=detail)
        self.assertEqual(escrow.state, 'ready')
        escrow.ready_since = fields.Datetime.now() - timedelta(days=8)
        escrow._try_post()
        self.assertEqual(escrow.state, 'to_review')
        self.assertIn('credit note', escrow.review_reason)
