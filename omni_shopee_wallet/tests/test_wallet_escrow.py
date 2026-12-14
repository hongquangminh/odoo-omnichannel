# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name
"""Escrow wallet transactions: matching the settled escrow payment, waiting, suspense and review."""
import time
from datetime import timedelta
from unittest.mock import patch

from odoo import fields

from ..const import T_ESCROW_ADD, T_ESCROW_MINUS, T_FSF
from .common import ShopeeWalletCase

SUSPENSE_MESSAGE = 'suspense account'


class TestWalletEscrow(ShopeeWalletCase):

    def fresh(self, ttype, amount, order_sn):
        """A transaction created now: still inside the wait window."""
        return self.make_tx(ttype, amount, ts=int(time.time()), order_sn=order_sn)

    def age(self, tx):
        tx.write({'create_time': fields.Datetime.now() - timedelta(days=10)})
        return tx

    def escrow_record(self, order_sn, **vals):
        return self.env['omni.shopee.escrow'].create({'store_id': self.shopee_store.id, 'order_sn': order_sn, **vals})

    def lock_of(self, order_sn):
        return self.env['omni.shopee.wallet.order.lock'].search(
            [('store_id', '=', self.shopee_store.id), ('order_sn', '=', order_sn)])

    def test_add_matches_posted_escrow(self):
        sn = self.escrow_alias(267123)
        _order, escrow = self.settle_escrow(sn)
        tx = self.make_tx(T_ESCROW_ADD, 267123, order_sn=sn)
        tx._process_one()
        self.assertEqual((tx.state, tx.escrow_id, tx.payment_id), ('matched', escrow, escrow.payment_id))
        self.assertFalse(tx.booking_id)
        tx._process_one()  # rerun: no-op
        self.assertEqual(tx.state, 'matched')

    def test_second_escrow_add_same_payment_goes_to_review(self):
        sn = self.escrow_alias(267123)
        _order, escrow = self.settle_escrow(sn)
        first = self.make_tx(T_ESCROW_ADD, 267123, order_sn=sn)
        first._process_one()
        self.assertEqual((first.state, first.payment_id), ('matched', escrow.payment_id))
        second = self.make_tx(T_ESCROW_ADD, 267123, order_sn=sn)
        second._process_one()
        self.assertEqual((second.state, second.review_kind), ('to_review', 'amount_mismatch'))
        self.assertIn('already matched', second.review_reason)
        self.assertNotEqual(second.state, 'matched')

    def test_amount_must_match_exactly(self):  # K2
        sn = self.escrow_alias(267123)
        self.settle_escrow(sn)
        tx = self.make_tx(T_ESCROW_ADD, 267124, order_sn=sn)
        tx._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'amount_mismatch'))

    def test_minus_matches_outbound_payment(self):
        order = self.make_order('NEG1', 10000)
        self.invoice(order)
        escrow = self.sync('NEG1', detail={'order_sn': 'NEG1', 'return_order_sn_list': [], 'order_income': {
            'original_cost_of_goods_sold': 10000, 'cost_of_goods_sold': 10000, 'commission_fee': 15000,
            'escrow_amount': -5000, 'escrow_amount_after_adjustment': -5000}})
        self.assertEqual((escrow.state, escrow.payment_id.payment_type), ('posted', 'outbound'), escrow.review_reason)
        tx = self.make_tx(T_ESCROW_MINUS, -5000, order_sn='NEG1')
        tx._process_one()
        self.assertEqual(tx.state, 'matched')

    def test_no_escrow_waits_then_reviews(self):
        tx = self.fresh(T_ESCROW_ADD, 1000, 'NOESC1')
        tx._process_one()
        self.assertEqual(tx.state, 'new')
        self.age(tx)._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'no_escrow'))

    def test_cancelled_empty_books_suspense_at_once(self):
        escrow = self.escrow_record('CXL1', state='skipped', skip_reason='cancelled_empty')
        tx = self.fresh(T_ESCROW_MINUS, -41300, 'CXL1')
        tx._process_one()
        self.assertEqual((tx.state, tx.suspense, tx.booking_id.kind), ('booked', True, 'suspense'))
        move = tx.booking_id.move_id
        self.assertEqual(move.state, 'posted')
        self.assertEqual(move.date, tx.local_date)
        wallet_line = move.line_ids.filtered(lambda line: line.account_id == self.wallet.default_account_id)
        self.assertEqual(wallet_line.balance, -41300)
        self.assertEqual(move.line_ids.filtered(lambda line: line.account_id == self.suspense).balance, 41300)
        self.assertEqual(self.lock_of('CXL1').suspense_tx_id, tx)
        self.assertEqual(tx.escrow_id, escrow)

    def test_no_order_waits_then_suspense(self):
        self.escrow_record('NOORD1', state='skipped', skip_reason='no_order')
        tx = self.fresh(T_ESCROW_ADD, 5000, 'NOORD1')
        tx._process_one()
        self.assertEqual(tx.state, 'new')  # the escrow may still be reopened when the order is imported
        self.age(tx)._process_one()
        self.assertEqual((tx.state, tx.suspense), ('booked', True))

    def test_manual_and_review_escrows_go_to_review_at_once(self):
        self.escrow_record('MAN1', state='skipped', skip_reason='manual')
        self.escrow_record('REV1', state='to_review', review_reason='mismatch')
        for order_sn in ('MAN1', 'REV1'):
            tx = self.fresh(T_ESCROW_ADD, 100, order_sn)
            tx._process_one()
            self.assertEqual((tx.state, tx.review_kind, tx.booking_id.id), ('to_review', 'escrow_review', False))

    def test_zero_escrow_settlement_is_a_mismatch(self):
        escrow = self.escrow_record('ZERO1')
        escrow._write_posted_settlement({'settlement_type': 'reconcile'})
        tx = self.make_tx(T_ESCROW_ADD, 100, order_sn='ZERO1')
        tx._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'amount_mismatch'))

    def test_preflight_blocks_after_suspense(self):
        sn = self.escrow_alias(267123)
        escrow = self.sync(sn)  # no order yet: skipped/no_order
        self.assertEqual((escrow.state, escrow.skip_reason), ('skipped', 'no_order'))
        tx = self.age(self.fresh(T_ESCROW_ADD, 267123, sn))
        tx._process_one()
        self.assertEqual(tx.state, 'booked')
        order = self.make_order(sn, self.invoice_amount(sn))
        self.invoice(order)
        self.sync(sn)  # the escrow is reopened and tries to post
        self.assertEqual(escrow.state, 'to_review')
        self.assertIn(SUSPENSE_MESSAGE, escrow.review_reason)
        self.assertIn(tx.transaction_id, escrow.review_reason)
        self.assertFalse(escrow.payment_id)
        escrow.action_retry()
        self.assertFalse(escrow.payment_id)

    def test_unknown_type_and_zero_amount(self):
        unknown = self.make_tx('ADS_TOPUP_DEDUCT', -100)
        unknown._process_one()
        self.assertEqual((unknown.state, unknown.review_kind), ('to_review', 'unknown_type'))
        zero = self.make_tx(T_FSF, 0)
        zero._process_one()
        self.assertEqual((zero.state, zero.skip_reason), ('skipped', 'no_action'))

    def test_nothing_runs_before_opening(self):
        tx = self.make_tx(T_FSF, -1)
        self.wallet_state.opening_set = False
        tx._process_one()
        self.assertEqual(tx.state, 'new')

    def test_lock_order_escrow_order_tx(self):
        sn = self.escrow_alias(267123)
        _order, escrow = self.settle_escrow(sn)
        tx = self.make_tx(T_ESCROW_ADD, 267123, order_sn=sn)
        calls = []
        Escrow, Lock, Tx = type(escrow), type(self.env['omni.shopee.wallet.order.lock']), type(tx)
        originals = (Escrow._lock_row, Lock._acquire, Tx._lock_tx)

        def spy(name, original):
            def wrapper(rec, *args, **kwargs):
                calls.append(name)
                return original(rec, *args, **kwargs)
            return wrapper

        with patch.object(Escrow, '_lock_row', spy('escrow', originals[0])), \
                patch.object(Lock, '_acquire', spy('order', originals[1])), \
                patch.object(Tx, '_lock_tx', spy('tx', originals[2])):
            tx._process_one()
        self.assertEqual(calls, ['escrow', 'order', 'tx'])
