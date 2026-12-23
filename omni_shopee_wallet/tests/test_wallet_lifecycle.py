# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,missing-class-docstring,missing-function-docstring
"""Document guards and booking cancellation for Task 7."""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError

from ..const import T_ESCROW_ADD, T_ESCROW_MINUS, T_RR, T_WD_CREATED, WALLET_PAYMENT_STATES
from .common import ShopeeWalletCase


class TestWalletLifecycle(ShopeeWalletCase):

    @property
    def sn(self):
        return self.escrow_alias(278080)

    def suspense_tx(self, order_sn='990101CXL00001'):
        self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': order_sn,
            'state': 'skipped', 'skip_reason': 'cancelled_empty',
        })
        tx = self.make_tx(T_ESCROW_MINUS, -41300, order_sn=order_sn)
        tx._process_one()
        self.assertEqual(tx.state, 'booked')
        return tx

    def test_cancel_settlement_reopens_matched_tx(self):
        _order, escrow = self.settle_escrow(self.sn)
        old_payment = escrow.payment_id
        tx = self.make_tx(T_ESCROW_ADD, 278080, order_sn=self.sn)
        tx._process_one()
        self.assertEqual(tx.state, 'matched')
        escrow.with_user(self.manager).action_cancel_settlement('incorrect reconciliation')
        self.assertEqual((tx.state, tx.payment_id.id, tx.escrow_id.id), ('new', False, False))
        self.assertEqual(old_payment.state, 'canceled')
        escrow.action_retry()
        self.assertEqual(escrow.state, 'posted')
        tx._process_one()
        self.assertEqual((tx.state, tx.payment_id), ('matched', escrow.payment_id))
        self.assertNotEqual(tx.payment_id, old_payment)

    def test_matched_payment_cannot_be_reset_directly(self):
        _order, escrow = self.settle_escrow(self.sn)
        tx = self.make_tx(T_ESCROW_ADD, 278080, order_sn=self.sn)
        tx._process_one()
        with self.assertRaises(UserError):
            escrow.payment_id.action_draft()

    def test_reset_opening_refuses_manually_booked_transaction(self):
        tx = self.make_tx(T_ESCROW_ADD, 50, balance=50)
        tx._to_review('no_escrow', 'Missing escrow')
        move = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.wallet.id, 'date': tx.local_date,
            'line_ids': [
                fields.Command.create({
                    'account_id': self.wallet.default_account_id.id, 'balance': tx.amount, 'name': 'manual'}),
                fields.Command.create({
                    'account_id': self.adjust.id, 'balance': -tx.amount, 'name': 'manual'}),
            ],
        })
        move.action_post()
        tx.with_user(self.accountant).action_mark_manual('Booked in the wallet journal', move)
        self.assertEqual((tx.state, tx.skip_reason, tx.manual_move_id), ('skipped', 'manual', move))
        self.assertFalse(tx.booking_ids)

        state = self.wallet_state
        with self.assertRaises(UserError):
            state.with_user(self.manager).action_reset_opening()

        self.assertTrue(state.opening_set)
        self.assertTrue(tx.exists())
        self.assertEqual((tx.manual_move_id, move.state), (move, 'posted'))

    def test_reset_to_draft_cancel_and_reverse_refused(self):
        move = self.suspense_tx().booking_id.move_id
        with self.assertRaises(UserError):
            move.button_draft()
        with self.assertRaises(UserError):
            move.button_cancel()
        reversal = self.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=move.ids).create({
                'journal_id': move.journal_id.id, 'reason': 'test',
            })
        with self.assertRaises(UserError):
            reversal.reverse_moves()
        self.assertEqual(move.state, 'posted')

    def test_context_key_alone_cannot_cancel_a_booked_document(self):
        move = self.suspense_tx().booking_id.move_id
        with self.assertRaises(UserError):
            move.with_user(self.manager).with_context(shopee_wallet_unfreeze=True).button_draft()
        self.assertEqual(move.state, 'posted')

    def test_cancel_booking_requires_manager_and_reason(self):
        tx = self.suspense_tx()
        with patch.object(type(tx), '_wallet_action_scope', autospec=True,
                          side_effect=AssertionError('manager check bypassed')):
            with self.assertRaises(AccessError):
                tx.with_user(self.accountant).action_cancel_booking('test')
        with self.assertRaises(UserError):
            tx.with_user(self.manager).action_cancel_booking('  ')

    def test_cancel_suspense_then_phase7_posts(self):
        escrow = self.sync(self.sn)
        tx = self.make_tx(T_ESCROW_ADD, 278080, order_sn=self.sn)
        tx.write({'create_time': fields.Datetime.now() - timedelta(days=10)})
        tx._process_one()
        booking = tx.booking_id
        self.assertEqual(booking.kind, 'suspense')
        tx.with_user(self.manager).action_cancel_booking('order now exists')
        self.assertEqual((tx.state, tx.review_kind, tx.suspense, tx.booking_id.id),
                         ('to_review', 'other', False, False))
        self.assertTrue(booking.cancelled_at)
        self.assertEqual(booking.move_id.state, 'cancel')
        self.assertIn(booking, tx.booking_ids)
        lock = self.env['omni.shopee.wallet.order.lock'].search([('order_sn', '=', self.sn)])
        self.assertFalse(lock.suspense_tx_id)
        order = self.make_order(self.sn, self.invoice_amount(self.sn))
        self.invoice(order)
        self.sync(self.sn)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        tx.with_user(self.accountant).action_retry()
        self.assertEqual(tx.state, 'matched')

    def test_cancel_credit_note_booking_reopens_and_reflags(self):
        order, escrow = self.settle_escrow(self.sn)
        return_so = self.make_return(order, '990101RET00001', status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(return_so)
        refund = return_so.invoice_ids.filtered(lambda move: move.move_type == 'out_refund')
        tx = self.make_tx(T_RR, -refund.amount_residual, order_sn=self.sn)
        tx._process_one()
        payment = tx.booking_id.payment_id
        self.assertFalse(escrow.post_release_return)
        tx.with_user(self.manager).action_cancel_booking('mistake')
        self.assertEqual(payment.state, 'canceled')
        self.assertFalse(refund.currency_id.is_zero(refund.amount_residual))
        self.assertTrue(escrow.post_release_return)
        self.assertFalse(tx.reconciled_move_ids)
        tx.with_user(self.accountant).action_retry()
        self.assertEqual(tx.state, 'booked')
        self.assertEqual(len(tx.booking_ids), 2)

    def test_cancel_refused_when_suspense_line_reconciled_elsewhere(self):
        tx = self.suspense_tx()
        move = tx.booking_id.move_id
        clearing = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.env['account.journal'].search([
                ('type', '=', 'general'), ('company_id', '=', self.env.company.id)], limit=1).id,
            'line_ids': [
                fields.Command.create({'account_id': self.suspense.id, 'balance': -41300, 'name': 'clear'}),
                fields.Command.create({'account_id': self.adjust.id, 'balance': 41300, 'name': 'clear'}),
            ],
        })
        clearing.action_post()
        (move | clearing).line_ids.filtered(lambda line: line.account_id == self.suspense).reconcile()
        with self.assertRaises(UserError) as caught:
            tx.with_user(self.manager).action_cancel_booking('test')
        self.assertIn(clearing.name, str(caught.exception))
        self.assertEqual(tx.state, 'booked')

    def test_cancel_refused_when_transfer_matched_with_bank(self):
        tx = self.make_tx(T_WD_CREATED, -500000, withdrawal_id='990101000000009001')
        tx._process_one()
        bank_entry = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.bank.id,
            'line_ids': [
                fields.Command.create({
                    'account_id': self.bank.default_account_id.id, 'balance': 500000, 'name': 'bank receipt'}),
                fields.Command.create({'account_id': self.transfer.id, 'balance': -500000, 'name': 'bank receipt'}),
            ],
        })
        bank_entry.action_post()
        (tx.booking_id.move_id | bank_entry).line_ids.filtered(
            lambda line: line.account_id == self.transfer).reconcile()
        with self.assertRaises(UserError):
            tx.with_user(self.manager).action_cancel_booking('test')

    def test_cancel_refused_after_partial_removed_by_hand(self):
        order, _escrow = self.settle_escrow(self.sn)
        return_so = self.make_return(order, '990101RET00002', status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(return_so)
        refund = return_so.invoice_ids.filtered(lambda move: move.move_type == 'out_refund')
        tx = self.make_tx(T_RR, -refund.amount_residual, order_sn=self.sn)
        tx._process_one()
        refund.line_ids.filtered(lambda line: line.account_id.account_type == 'asset_receivable') \
            .remove_move_reconcile()
        with self.assertRaisesRegex(UserError, 'removed by hand'):
            tx.with_user(self.manager).action_cancel_booking('test')

    def assert_state_writes_refused(self, records, states):
        for state in states:
            for user, context in ((self.accountant, {}), (self.manager, {'shopee_wallet_unfreeze': True})):
                with self.assertRaises(UserError, msg=f'{records} {state} {user.login}'):
                    records.with_user(user).with_context(**context).write({'state': state})

    def test_direct_state_write_on_booked_entry_refused(self):
        move = self.suspense_tx().booking_id.move_id
        self.assert_state_writes_refused(move, ('draft', 'cancel'))
        self.assertEqual(move.state, 'posted')

    def test_direct_state_write_on_matched_payment_refused(self):
        _order, escrow = self.settle_escrow(self.sn)
        tx = self.make_tx(T_ESCROW_ADD, 278080, order_sn=self.sn)
        tx._process_one()
        payment = escrow.payment_id
        self.assert_state_writes_refused(payment.move_id, ('draft', 'cancel'))
        self.assert_state_writes_refused(payment, ('draft', 'canceled', 'rejected'))
        self.assertEqual(payment.move_id.state, 'posted')
        self.assertIn(payment.state, WALLET_PAYMENT_STATES)

    def test_direct_state_write_on_booked_payment_refused(self):
        order, _escrow = self.settle_escrow(self.sn)
        return_so = self.make_return(order, '990101RET00003', status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(return_so)
        refund = return_so.invoice_ids.filtered(lambda move: move.move_type == 'out_refund')
        tx = self.make_tx(T_RR, -refund.amount_residual, order_sn=self.sn)
        tx._process_one()
        payment = tx.booking_id.payment_id
        self.assert_state_writes_refused(payment.move_id, ('draft', 'cancel'))
        self.assert_state_writes_refused(payment, ('draft', 'canceled'))
        self.assertEqual(payment.move_id.state, 'posted')

    def test_two_suspense_bookings_cancel_one_keeps_phase7_blocked(self):
        escrow = self.sync(self.sn)
        first = self.make_tx(T_ESCROW_ADD, 278080, order_sn=self.sn)
        first.write({'create_time': fields.Datetime.now() - timedelta(days=10)})
        first._process_one()
        second = self.make_tx('ADS_TOPUP_DEDUCT', -5000, order_sn=self.sn)
        second._process_one()
        second.with_user(self.accountant).action_book_suspense()
        lock = self.env['omni.shopee.wallet.order.lock'].search([('order_sn', '=', self.sn)])
        self.assertEqual(lock.suspense_tx_id, second)
        second.with_user(self.manager).action_cancel_booking('wrong type')
        self.assertEqual(lock.suspense_tx_id, first)
        order = self.make_order(self.sn, self.invoice_amount(self.sn))
        self.invoice(order)
        self.sync(self.sn)
        self.assertEqual(escrow.state, 'to_review')
        first.with_user(self.manager).action_cancel_booking('order now exists')
        escrow.action_retry()
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)

    def test_suspense_cancel_older_keeps_pointer_on_newer(self):
        escrow = self.sync(self.sn)
        first = self.make_tx(T_ESCROW_ADD, 278080, order_sn=self.sn)
        first.write({'create_time': fields.Datetime.now() - timedelta(days=10)})
        first._process_one()
        second = self.make_tx('ADS_TOPUP_DEDUCT', -5000, order_sn=self.sn)
        second._process_one()
        second.with_user(self.accountant).action_book_suspense()
        first.with_user(self.manager).action_cancel_booking('test')
        lock = self.env['omni.shopee.wallet.order.lock'].search([('order_sn', '=', self.sn)])
        self.assertEqual(lock.suspense_tx_id, second)
        self.assertIn('suspense account', escrow._settlement_preflight(True) or '')
