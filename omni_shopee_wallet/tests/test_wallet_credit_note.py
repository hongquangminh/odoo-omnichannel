# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name
"""Return adjustments (RR) that close the open credit note of an order, or wait and go to review."""
import time
from datetime import timedelta

from odoo import fields

from ..const import T_RR
from .common import ShopeeWalletCase


class TestWalletCreditNote(ShopeeWalletCase):

    def setUp(self):
        super().setUp()
        self.sn = self.escrow_alias(267123)

    @staticmethod
    def flag_activities(escrow):
        return escrow.activity_ids.filtered(lambda a: 'Return after escrow' in (a.summary or ''))

    def test_auto_close_when_equal(self):
        escrow, refund = self.late_refund(self.sn)
        tx = self.make_tx(T_RR, -refund.amount_residual, order_sn=self.sn)
        tx._process_one()
        self.assertEqual((tx.state, tx.booking_id.kind), ('booked', 'credit_note'))
        payment = tx.booking_id.payment_id
        self.assertEqual((payment.payment_type, payment.amount, payment.date),
                         ('outbound', refund.amount_total, tx.local_date))
        self.assertTrue(refund.currency_id.is_zero(refund.amount_residual))
        self.assertEqual(tx.reconciled_move_ids, refund)
        self.assertTrue(tx.booking_id.partial_ids)
        self.assertEqual(len(tx.booking_id.partial_snapshot), len(tx.booking_id.partial_ids))
        self.assertFalse(escrow.post_release_return)
        self.assertFalse(self.flag_activities(escrow))
        self.sync(self.sn)  # a re-sync of the posted escrow must not re-flag
        self.assertFalse(escrow.post_release_return)
        tx._process_one()
        self.assertEqual(self.env['account.payment'].search_count(
            [('memo', '=', self.sn), ('payment_type', '=', 'outbound'), ('state', '!=', 'canceled')]), 1)

    def test_one_unit_difference_goes_to_review(self):
        _escrow, refund = self.late_refund(self.sn)
        tx = self.make_tx(T_RR, -(refund.amount_residual - 1), order_sn=self.sn)
        tx._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'credit_note'))
        self.assertFalse(tx.booking_ids)
        self.assertFalse(refund.currency_id.is_zero(refund.amount_residual))

    def test_no_credit_note_waits_then_reviews(self):
        self.settle_escrow(self.sn)
        tx = self.make_tx(T_RR, -1000, ts=int(time.time()), order_sn=self.sn)
        tx._process_one()
        self.assertEqual(tx.state, 'new')
        tx.write({'create_time': fields.Datetime.now() - timedelta(days=10)})
        tx._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'credit_note'))
