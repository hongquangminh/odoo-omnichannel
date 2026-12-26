# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long

from unittest import TestCase
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError

from .common import ShopeePaymentCase

SN = 'SYN-ORDER-16'


class TestEscrowCancel(ShopeePaymentCase):
    """Preserve settlement cancellation and manual-action source cases."""

    def _posted(self, amount=None):
        order = self.make_order(SN, amount or self.invoice_amount(SN))
        invoice = self.invoice(order)
        return order, invoice, self.sync(SN)

    def test_cancel_payment_then_sync_creates_nothing(self):
        _order, invoice, escrow = self._posted()
        payment = escrow.payment_id
        escrow.with_user(self.manager).action_cancel_settlement('sai số liệu')
        self.assertEqual(escrow.state, 'to_review')
        self.assertEqual(payment.state, 'canceled')
        self.assertFalse(escrow.payment_id)
        self.assertEqual(invoice.amount_residual, 412000)
        log = escrow.settlement_log_ids
        self.assertEqual((log.cancelled_by, log.cancel_reason), (self.manager, 'sai số liệu'))
        # discovery sync + backlog must not recreate a payment
        self.sync(SN)
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_escrow_backlog()
        self.assertEqual(escrow.state, 'to_review')
        self.assertEqual(self.env['account.payment'].search_count(
            [('memo', '=', SN), ('journal_id', '=', self.wallet.id), ('state', '!=', 'canceled')]), 0)
        # only "Thử lại" settles again
        escrow.with_user(self.accountant).action_retry()
        self.assertEqual(escrow.state, 'posted')
        self.assertEqual(len(escrow.settlement_log_ids), 2)

    def test_pre_existing_partial_payment_kept(self):
        order = self.make_order(SN, self.invoice_amount(SN) + 100000)
        invoice = self.invoice(order)
        manual = self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=invoice.ids).create({'amount': 100000})._create_payments()
        manual_partials = invoice.line_ids.matched_credit_ids
        escrow = self.sync(SN)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        escrow.with_user(self.manager).action_cancel_settlement('test')
        self.assertTrue(manual_partials.exists())
        self.assertEqual(invoice.amount_residual, self.invoice_amount(SN))
        self.assertNotEqual(manual.state, 'canceled')
        self.assertTrue(manual.move_id.line_ids.matched_debit_ids | manual.move_id.line_ids.matched_credit_ids)

    def test_foreign_partial_on_payment_refuses(self):
        _order, _invoice, escrow = self._posted()
        # simulates a phase C wallet → bank match on the payment's outstanding line
        liquidity = escrow.payment_id.move_id.line_ids.filtered(lambda line: line.account_id == self.outstanding)
        other = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': self.wallet.id, 'line_ids': [
                (0, 0, {'account_id': self.outstanding.id, 'credit': liquidity.debit}),
                (0, 0, {'account_id': self.wallet.default_account_id.id, 'debit': liquidity.debit}),
            ]})
        other.action_post()
        (liquidity | other.line_ids.filtered(lambda line: line.account_id == self.outstanding)).reconcile()
        with self.assertRaises(UserError):
            escrow.with_user(self.manager).action_cancel_settlement('x')
        self.assertEqual(escrow.state, 'posted')

    def test_removed_partial_refuses(self):
        _order, _invoice, escrow = self._posted()
        escrow.settlement_id.partial_ids[:1].unlink()
        with self.assertRaises(UserError):
            escrow.with_user(self.manager).action_cancel_settlement('x')

    def test_accountant_cannot_cancel(self):
        _order, _invoice, escrow = self._posted()
        with self.assertRaises(AccessError):
            escrow.with_user(self.accountant).action_cancel_settlement('x')

    def test_cancel_reconcile_settlement(self):
        order = self.make_order('ZERO2', 100000)
        invoice = self.invoice(order)
        return_so = self.make_return(order, 'RZERO2')
        return_so._create_invoices(final=True).action_post()
        escrow = self.sync('ZERO2', detail={'order_sn': 'ZERO2', 'return_order_sn_list': ['RZERO2'], 'order_income': {
            'original_cost_of_goods_sold': 100000, 'seller_return_refund': -100000,
            'escrow_amount': 0, 'escrow_amount_after_adjustment': 0}})
        self.assertEqual(escrow.settlement_type, 'reconcile')
        escrow.with_user(self.manager).action_cancel_settlement('x')
        self.assertEqual(invoice.amount_residual, 100000)
        self.assertEqual(escrow.state, 'to_review')

    def test_mark_manual_and_reopen(self):
        self.make_order(SN, 1)
        escrow = self.sync(SN)  # unbalanced → to_review
        escrow.with_user(self.accountant).action_mark_manual('đã làm tay')
        self.assertEqual((escrow.state, escrow.skip_reason), ('skipped', 'manual'))
        self.sync(SN)
        self.assertEqual(escrow.skip_reason, 'manual')
        with self.assertRaises(AccessError):
            escrow.with_user(self.accountant).action_reopen()
        escrow.with_user(self.manager).action_reopen()
        self.assertEqual(escrow.state, 'ready')

    def test_mark_manual_rechecks_state_under_lock(self):
        escrow = self.sync('TEST-MANUAL-RACE', detail={
            'order_sn': 'TEST-MANUAL-RACE', 'order_income': {'escrow_amount': 10, 'escrow_amount_after_adjustment': 10},
        }, released=False)
        lock_row = type(escrow)._lock_row

        def finish_settlement(record):
            lock_row(record)
            record._write_posted_settlement({})

        with patch.object(type(escrow), '_lock_row', autospec=True, side_effect=finish_settlement):
            with TestCase.assertRaises(self, UserError):
                escrow.action_mark_manual('Handled externally')
        self.assertEqual(escrow.state, 'posted')
        self.assertFalse(escrow.skip_reason)

    def test_reason_wizard_cancel(self):
        _order, _invoice, escrow = self._posted()
        wizard = self.env['omni.shopee.escrow.reason.wizard'].with_user(self.manager).create({
            'escrow_id': escrow.id,
            'action': 'cancel',
            'reason': 'lý do wizard',
        })
        res = wizard.action_confirm()
        self.assertEqual(res, {'type': 'ir.actions.act_window_close'})
        self.assertEqual(escrow.state, 'to_review')
        self.assertEqual(escrow.settlement_log_ids.cancel_reason, 'lý do wizard')

    def test_reason_wizard_manual(self):
        self.make_order(SN, 1)
        escrow = self.sync(SN)
        wizard = self.env['omni.shopee.escrow.reason.wizard'].with_user(self.accountant).create({
            'escrow_id': escrow.id,
            'action': 'manual',
            'reason': 'lý do tay',
        })
        res = wizard.action_confirm()
        self.assertEqual(res, {'type': 'ir.actions.act_window_close'})
        self.assertEqual((escrow.state, escrow.skip_reason), ('skipped', 'manual'))

    def test_accountant_retry_balanced_review_and_manual_wizard(self):
        """Accounting-only users can settle a corrected review and mark another manually."""
        self.assertFalse(self.accountant.has_group('omni_core.group_omni_user'))
        self.assertFalse(self.accountant.has_group('account.group_account_manager'))
        order = self.make_order(SN, 1)
        self.invoice(order)
        escrow = self.sync(SN)
        self.assertEqual(escrow.state, 'to_review')
        self.env['account.move'].create({
            'move_type': 'out_invoice', 'partner_id': self.partner.id,
            'journal_id': self.sale_journal.id, 'invoice_date': '2026-10-01',
            'invoice_line_ids': [(0, 0, {
                'name': 'Correction', 'account_id': self.income_account.id,
                'quantity': 1, 'price_unit': self.invoice_amount(SN) - 1, 'tax_ids': [(5, 0, 0)],
                'sale_line_ids': [(6, 0, order.order_line.ids)],
            })],
        }).action_post()
        escrow.with_user(self.accountant).action_retry()
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertTrue(escrow.payment_id)
        manual = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'MANUAL-WIZARD', 'state': 'to_review'})
        action = manual.with_user(self.accountant).with_context(reason_action='manual').action_open_reason_wizard()
        wizard = self.env[action['res_model']].with_user(self.accountant).with_context(**action['context']).create({
            'reason': 'Đã xử lý ngoài luồng'})
        wizard.action_confirm()
        self.assertEqual((manual.state, manual.skip_reason), ('skipped', 'manual'))
        self.assertEqual(manual.review_reason, 'Đã xử lý ngoài luồng')
