# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,no-member,import-error,no-name-in-module,too-many-public-methods

from datetime import date, timedelta
from unittest.mock import patch

from freezegun import freeze_time
import psycopg2

from odoo.addons.queue_job.exception import RetryableJobError

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests.common import new_test_user
from odoo.tools import html2plaintext, mute_logger

from ..const import RRAOC_ESCROW_WAIT_ALERT_KEY
from .common import ShopeePaymentCase

SN = 'RET-ORDER-1'


class TestReturnCreditNote(ShopeePaymentCase):

    def _origin(self, invoice=True):
        order = self.make_order(SN, 100000)
        inv = self.invoice(order) if invoice else None
        return order, inv

    def _deliver(self, picking):
        """Validate an outgoing transfer; ``vxd_stock_base`` (when installed) requires it packed first."""
        if hasattr(picking, 'action_confirm_packing'):
            picking.action_mark_printed()
            picking.action_confirm_packing()
            picking.action_confirm_delivery()
        else:
            picking.button_validate()
        self.assertEqual(picking.state, 'done')

    def _refunds(self, return_so):
        return return_so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund' and m.state == 'posted')

    def test_salesperson_cannot_set_refund_evidence(self):
        seller = new_test_user(self.env, login='refund_guard_seller', groups='sales_team.group_sale_salesman')
        orders = self.env['sale.order'].with_user(seller)
        values = {'partner_id': seller.partner_id.id, 'user_id': seller.id}
        origin = orders.create(values)
        returned = orders.create({
            **values, 'omni_is_return': True, 'omni_return_origin_id': origin.id,
        })
        returned.sudo().omni_shopee_return_sn = 'TEST-GUARD'
        returned.write({'client_order_ref': 'TEST'})
        for field, value in [('omni_shopee_refund_paid', True), ('omni_shopee_return_status', 'REFUND_PAID'),
                             ('omni_shopee_paid_amount', 100000)]:
            with self.subTest(field=field):
                with self.assertRaises(AccessError):
                    orders.create([values, {**values, field: value}])
                with self.assertRaises(AccessError):
                    returned.write({field: value})
                defaults = {f'default_{field}': value}
                with self.assertRaises(AccessError):
                    orders.with_context(**defaults).create(values)
                with self.assertRaises(AccessError):
                    returned.with_context(**defaults).write({'client_order_ref': 'TEST'})
                # Sudo alone, even with a client-supplied flag, cannot authorize an evidence write.
                with self.assertRaises(AccessError):
                    returned.sudo().with_context(shopee_refund_evidence_grant=True).write({field: value})
                self.assertFalse(returned._shopee_refund_settled())

    def test_status_trigger_creates_final_refund(self):
        origin, invoice = self._origin()
        return_so = self.make_return(origin, 'R1', status='PROCESSING')
        return_so._shopee_set_return_status('REFUND_PAID', 100000)
        self.shopee_store._shopee_after_return_sync(return_so)
        refund = self._refunds(return_so)
        self.assertEqual(len(refund), 1)
        self.assertEqual(refund.amount_total, 100000)
        self.assertEqual(refund.omni_return_origin_invoice_id, invoice)  # negative-return foundation link

    def test_not_before_final_status(self):
        origin, _invoice = self._origin()
        return_so = self.make_return(origin, 'R2', status='PROCESSING')
        self.shopee_store._shopee_after_return_sync(return_so)
        self.assertFalse(self._refunds(return_so))

    def test_origin_invoice_posted_last(self):
        origin, _ = self._origin(invoice=False)
        return_so = self.make_return(origin, 'R3', status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(return_so)
        self.assertFalse(self._refunds(return_so))  # no origin invoice yet
        self.invoice(origin)  # trigger (c)
        self.assertEqual(len(self._refunds(return_so)), 1)

    def test_credit_note_waits_for_tax_review_then_posts_against_the_original(self):
        accountant, other_accountant = [
            new_test_user(
                self.env, login=login, groups='account.group_account_user', company_id=self.env.company.id,
            )
            for login in ('sp_review_refund', 'sp_review_refund_other')
        ]
        origin, _ = self._origin(invoice=False)
        self.assertIsNone(self.shopee_store._omni_prepare_price_difference_vals(
            origin, -500, {'is_returned': True}))
        invoice = origin._create_invoices()
        return_so = self.make_return(origin, 'R-TAX', status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(return_so)
        self.assertFalse(return_so.invoice_ids)
        self.assertEqual(invoice.state, 'draft')
        activities = origin.sudo().activity_ids.filtered(lambda activity: activity.active)
        self.assertTrue((accountant | other_accountant) <= activities.user_id)

        invoice = invoice.with_user(accountant)
        invoice.omni_tax_review_resolution = 'unknown'
        invoice.action_omni_approve_tax_and_post()

        self.assertEqual(invoice.state, 'posted')
        refund = self._refunds(return_so)
        self.assertEqual(len(refund), 1)
        self.assertEqual(refund.omni_return_origin_invoice_id, invoice)
        self.assertFalse(origin.omni_tax_review_needed)
        self.assertFalse(activities.exists().filtered('active'))

    def test_backlog_creates_missed_note_once(self):
        origin, _invoice = self._origin()
        return_so = self.make_return(origin, 'R4', status='REFUND_PAID')
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.shopee_store._shopee_after_return_sync(return_so)
        self.assertEqual(len(return_so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund')), 1)

    def test_old_settled_return_gets_no_credit_note_from_backlog(self):
        origin, _invoice = self._origin()
        return_so = self.make_return(origin, 'R_OLD', status='REFUND_PAID')
        old_date = fields.Datetime.now() - timedelta(days=100)
        self.env.cr.execute("UPDATE sale_order SET create_date = %s WHERE id = %s", [old_date, return_so.id])
        return_so.invalidate_recordset(['create_date'])
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertEqual(len(return_so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund')), 0)

    def test_flag_off_and_manual_button(self):
        self.shopee_store.shopee_auto_credit_note = False
        origin, _invoice = self._origin()
        return_so = self.make_return(origin, 'R5', status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(return_so)
        self.assertFalse(self._refunds(return_so))
        return_so.action_shopee_create_credit_note()
        self.assertEqual(len(self._refunds(return_so)), 1)

    def test_manual_button_names_blocker(self):
        origin, _invoice = self._origin()
        return_so = self.make_return(origin, 'R6', status='PROCESSING')
        with self.assertRaisesRegex(UserError, 'status'):
            return_so.action_shopee_create_credit_note()

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_business_error_isolated_in_invoice_posting(self):
        origin, _ = self._origin(invoice=False)
        return_so = self.make_return(origin, 'R7', status='REFUND_PAID')
        Order = type(self.env['sale.order'])
        with patch.object(Order, '_shopee_create_return_credit_note', side_effect=UserError('cấu hình thuế')):
            invoice = self.invoice(origin)
        self.assertEqual(invoice.state, 'posted')
        self.assertTrue(return_so.activity_ids)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_a_lasting_failure_keeps_one_activity(self):
        """Every trigger retries a failed credit note (backlog cron, escrow sync, origin invoice): the operator gets one
        to-do for it, not one per attempt."""
        origin, _invoice = self._origin()
        return_so = self.make_return(origin, 'R-DUP', status='REFUND_PAID')
        Order = type(self.env['sale.order'])
        with patch.object(Order, '_shopee_create_return_credit_note', side_effect=UserError('cấu hình thuế')):
            for _attempt in range(3):
                self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        failures = return_so.activity_ids.filtered(
            lambda a: 'Shopee Return Credit Note Creation Error' in (a.summary or ''))
        self.assertEqual(len(failures), 1)

    def _failures(self, return_so):
        return return_so.activity_ids.filtered(
            lambda a: 'Shopee Return Credit Note Creation Error' in (a.summary or ''))

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_a_new_failure_reason_replaces_the_stale_one(self):
        """The accountant fixed the tax setup, the retry now fails on something else: the one open to-do must say so,
        or the operator keeps fixing the first problem."""
        origin, _invoice = self._origin()
        return_so = self.make_return(origin, 'R-REASON', status='REFUND_PAID')
        Order = type(self.env['sale.order'])
        with patch.object(Order, '_shopee_create_return_credit_note', side_effect=UserError('cấu hình thuế')):
            self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        todo = self._failures(return_so)
        user = todo.user_id
        self.assertIn('cấu hình thuế', todo.note)
        with patch.object(Order, '_shopee_create_return_credit_note', side_effect=UserError('thiếu tài khoản')):
            self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        todo = self._failures(return_so)
        self.assertEqual(len(todo), 1)
        self.assertIn('thiếu tài khoản', todo.note)
        self.assertNotIn('cấu hình thuế', todo.note)
        self.assertEqual(todo.user_id, user)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_the_same_failure_reason_leaves_the_activity_alone(self):
        origin, _invoice = self._origin()
        return_so = self.make_return(origin, 'R-SAME', status='REFUND_PAID')
        Order = type(self.env['sale.order'])
        with patch.object(Order, '_shopee_create_return_credit_note', side_effect=UserError('cấu hình thuế')):
            self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
            Activity = type(self.env['mail.activity'])
            with patch.object(Activity, 'write', autospec=True, side_effect=Activity.write) as write:
                self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        write.assert_not_called()
        self.assertEqual(len(self._failures(return_so)), 1)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_a_reason_that_looks_like_html_is_kept_whole_and_written_once(self):
        """A reason is plain text: one naming ``<Account>`` must not lose it to the HTML sanitizer, nor differ from the
        stored note on every retry and be written again each time."""
        origin, _invoice = self._origin()
        return_so = self.make_return(origin, 'R-HTML', status='REFUND_PAID')
        Order = type(self.env['sale.order'])
        reason = 'Thiếu <Account> & thuế\ndòng 2'
        with patch.object(Order, '_shopee_create_return_credit_note', side_effect=UserError(reason)):
            self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
            self.assertEqual(html2plaintext(self._failures(return_so).note), reason)
            Activity = type(self.env['mail.activity'])
            with patch.object(Activity, 'write', autospec=True, side_effect=Activity.write) as write:
                self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        write.assert_not_called()

    def test_credit_note_is_dated_by_the_shop_day(self):
        """01:30 on 1 Nov in the shop (Asia/Ho_Chi_Minh) is still 31 Oct in UTC: the credit note belongs to November,
        whoever runs the job."""
        origin, _invoice = self._origin()
        return_so = self.make_return(origin, 'R-DATE', status='REFUND_PAID')
        with freeze_time('2026-10-31 18:30:00'):
            self.shopee_store.with_context(tz='UTC')._shopee_after_return_sync(return_so.with_context(tz='UTC'))
        self.assertEqual(self._refunds(return_so).invoice_date, date(2026, 11, 1))

    def test_transient_error_propagates(self):
        origin, _ = self._origin(invoice=False)
        self.make_return(origin, 'R8', status='REFUND_PAID')
        Order = type(self.env['sale.order'])
        with patch.object(Order, '_shopee_create_return_credit_note',
                          side_effect=psycopg2.errors.SerializationFailure('x')), \
             self.assertRaises(psycopg2.errors.SerializationFailure):
            self.invoice(origin)

    def test_receipt_trigger_for_storable_return(self):
        product = self.env['product.product'].create({
            'categ_id': self.category.id, 'name': 'Bike', 'is_storable': True,
            'invoice_policy': 'delivery', 'taxes_id': [(5, 0, 0)]})
        warehouse = self.env['stock.warehouse'].search([('company_id', '=', self.env.company.id)], limit=1)
        self.env['stock.quant']._update_available_quantity(product, warehouse.lot_stock_id, 5)
        order = self.make_order('RET-STOCK', 100, product=product)
        delivery = order.picking_ids
        delivery.move_ids.quantity = 1
        self._deliver(delivery)
        self.assertEqual(order.order_line.qty_delivered, 1)
        self.invoice(order)
        return_so = self.make_return(order, 'R9', status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(return_so)
        self.assertFalse(self._refunds(return_so), 'not before the receipt is done')
        self.assertEqual(return_so.order_line.qty_to_invoice, 0)
        receipt = return_so.picking_ids
        self.assertTrue(receipt.move_ids.to_refund)
        receipt.move_ids.quantity = 1
        receipt.button_validate()  # trigger (b)
        self.assertEqual(return_so.order_line.qty_delivered, -1)
        self.assertEqual(len(self._refunds(return_so)), 1)

    def test_warehouse_receipt_waits_silently_for_accounting_backlog(self):
        product = self.env['product.product'].create({
            'categ_id': self.category.id, 'name': 'Warehouse return', 'is_storable': True,
            'invoice_policy': 'delivery', 'taxes_id': [(5, 0, 0)]})
        self.env['stock.quant']._update_available_quantity(product, self.warehouse.lot_stock_id, 1)
        origin = self.make_order('WAREHOUSE-RETURN', 100, product=product)
        origin.picking_ids.move_ids.quantity = 1
        self._deliver(origin.picking_ids)
        self.invoice(origin)
        returned = self.make_return(origin, 'WAREHOUSE-REFUND', status='REFUND_PAID')
        warehouse_user = new_test_user(
            self.env, login='sp_warehouse_only', groups='stock.group_stock_user',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        self.assertFalse(warehouse_user.has_group('account.group_account_invoice'))
        receipt = returned.picking_ids
        receipt.move_ids.quantity = 1
        before_activities = returned.activity_ids
        with patch.object(type(returned), '_shopee_credit_note_safely', autospec=True) as credit_note:
            receipt.with_user(warehouse_user).button_validate()
            credit_note.assert_not_called()
        self.assertEqual(receipt.state, 'done')
        self.assertEqual(returned.order_line.qty_delivered, -1)
        self.assertFalse(returned.invoice_ids)
        self.assertEqual(returned.activity_ids, before_activities)
        cron_user = new_test_user(
            self.env, login='sp_warehouse_recovery',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        (origin | returned).user_id = cron_user
        self.shopee_store.with_user(cron_user).with_context(
            queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertEqual(len(self._refunds(returned)), 1)
        self.assertEqual(self._refunds(returned).amount_total, 100)

    def test_receipt_survives_credit_note_failure_and_backlog_recovers(self):
        """The receipt stays done even when credit-note recovery encounters a retryable error."""
        product = self.env['product.product'].create({
            'categ_id': self.category.id, 'name': 'Receipt isolation', 'is_storable': True,
            'invoice_policy': 'delivery', 'taxes_id': [(5, 0, 0)]})
        self.env['stock.quant']._update_available_quantity(product, self.warehouse.lot_stock_id, 1)
        origin = self.make_order('RECEIPT-ISOLATION', 100, product=product)
        origin.picking_ids.move_ids.quantity = 1
        self._deliver(origin.picking_ids)
        self.invoice(origin)
        returned = self.make_return(origin, 'RECEIPT-ISOLATION-R', status='REFUND_PAID')
        receipt = returned.picking_ids
        receipt.move_ids.quantity = 1

        def fail(order):
            order.client_order_ref = 'must roll back'
            raise RetryableJobError('private failure details')

        with patch.object(type(returned), '_shopee_create_return_credit_note', autospec=True, side_effect=fail), \
             self.assertLogs('odoo.addons.omni_shopee_payment.models.stock_picking', level='WARNING') as logged:
            receipt.button_validate()
        self.assertEqual(receipt.state, 'done')
        self.assertEqual(returned.order_line.qty_delivered, -1)
        self.assertFalse(returned.client_order_ref)
        self.assertFalse(self._refunds(returned))
        self.assertNotIn('private failure details', ' '.join(logged.output))
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertEqual(len(self._refunds(returned)), 1)
        self.assertEqual(self._refunds(returned).amount_total, 100)

    def test_post_release_recheck_keeps_credit_notes_older_than_backlog_window(self):
        """Stage D must discover old unflagged late refunds, including notes posted while locked."""
        origin, escrow, refund = self._late_refund_flagged()
        escrow.post_release_return = False
        self._flag_activities(escrow).unlink()
        old = fields.Datetime.now() - timedelta(days=120)
        self.env.cr.execute('UPDATE account_move SET create_date = %s, date = %s WHERE id = %s',
                            [old, old.date(), refund.id])
        refund.invalidate_recordset(['create_date', 'date'])
        self.assertIn(origin, self.shopee_store._shopee_open_refund_origins())
        self.shopee_store._shopee_post_release_recheck()
        self.assertTrue(escrow.post_release_return)
        self.assertEqual(len(self._flag_activities(escrow)), 1)

    def test_escrow_waits_then_posts_after_note(self):
        order = self.make_order('SYN-ORDER-09', self.invoice_amount('SYN-ORDER-09'))
        self.invoice(order)
        return_so = self.make_return(order, self.fixture_return_sn('SYN-ORDER-09'), status='PROCESSING',
                                     confirm=False)
        escrow = self.sync('SYN-ORDER-09')
        self.assertEqual(escrow.state, 'ready')  # the return is not confirmed: no credit note yet
        return_so.action_confirm()
        self.shopee_store._shopee_after_return_sync(return_so)  # still PROCESSING: the escrow proves the refund
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)

    def test_refund_drafted_before_settlement_posted_after_is_flagged(self):
        order_sn = 'SYN-ORDER-16'
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(order)
        return_so = self.make_return(order, 'RDRAFT', status='PROCESSING')
        draft_refund = return_so._create_invoices(final=True)  # draft, created BEFORE the settlement
        escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'posted')  # no refunded return listed by Shopee: not blocking
        draft_refund.action_post()  # only the posting: trigger (e) must do the rest
        self.assertTrue(escrow.post_release_return)
        self.assertTrue(escrow.activity_ids.filtered(lambda a: 'Return after escrow' in a.summary))

    def test_manual_credit_note_on_origin_is_flagged(self):
        order_sn = 'SYN-ORDER-16'
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        invoice = self.invoice(order)
        escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'posted')
        reversal = self.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=invoice.ids).create({
                'journal_id': invoice.journal_id.id, 'reason': 'manual'})
        refund = self.env['account.move'].browse(reversal.refund_moves()['res_id'])
        refund.action_post()
        self.assertTrue(escrow.post_release_return)

    def test_credit_note_reconciled_by_hand_before_settlement_is_covered(self):
        """A partial-return credit note applied to the invoice by hand before the release was part
        of the receivable check: it is not a post-release return."""
        order_sn = 'MANREC1'
        order = self.make_order(order_sn, 100000)
        invoice = self.invoice(order)
        return_so = self.make_return(order, 'RMANREC1', status='REFUND_PAID')
        return_so.order_line.price_unit = 40000  # partial refund
        refund = return_so._create_invoices(final=True)
        refund.action_post()
        (invoice | refund).line_ids.filtered(
            lambda line: line.account_id.account_type == 'asset_receivable').reconcile()  # "outstanding credits"
        self.assertEqual(invoice.amount_residual, 60000)
        detail = {'order_sn': order_sn, 'return_order_sn_list': ['RMANREC1'],
                  'order_income': {'original_cost_of_goods_sold': 100000, 'seller_return_refund': -40000,
                                   'escrow_amount': 60000, 'escrow_amount_after_adjustment': 60000}}
        escrow = self.sync(order_sn, detail=detail)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(escrow.settlement_type, 'payment')
        self.shopee_store._shopee_after_return_sync(return_so)
        self.assertFalse(escrow.post_release_return)
        self.assertFalse(escrow.activity_ids.filtered(lambda a: 'Return after escrow' in (a.summary or '')))

    def test_refund_post_by_user_without_escrow_access(self):
        order_sn = 'SYN-ORDER-16'
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(order)
        return_so = self.make_return(order, 'RINV', status='PROCESSING')
        draft_refund = return_so._create_invoices(final=True)
        escrow = self.sync(order_sn)
        billing = new_test_user(self.env, login='sp_billing', groups='account.group_account_invoice')
        draft_refund.with_user(billing).action_post()
        self.assertEqual(draft_refund.state, 'posted')
        self.assertTrue(escrow.post_release_return)

    def test_origin_invoice_posted_by_billing_user(self):
        """Trigger (c) by a Billing user (no shopee.escrow access) keeps the auto credit note."""
        origin, _ = self._origin(invoice=False)
        return_so = self.make_return(origin, 'RBILL', status='REFUND_PAID')
        invoice = origin._create_invoices()
        billing = new_test_user(self.env, login='sp_billing_c', groups='account.group_account_invoice')
        invoice.with_user(billing).action_post()
        self.assertEqual(invoice.state, 'posted')
        self.assertEqual(len(self._refunds(return_so)), 1)
        self.assertFalse(return_so.activity_ids.filtered(
            lambda a: 'Shopee Return Credit Note Creation Error' in (a.summary or '')))

    def test_lock_busy_skips_silently(self):
        origin, _invoice = self._origin()
        return_so = self.make_return(origin, 'RLOCK', status='REFUND_PAID')
        Order = type(self.env['sale.order'])
        with patch.object(Order, '_shopee_lock_order', autospec=True, return_value=False):
            self.shopee_store._shopee_after_return_sync(return_so)
        self.assertFalse(self._refunds(return_so))
        self.assertFalse(return_so.activity_ids)
        # Backlog finishes the skipped attempt.
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertEqual(len(self._refunds(return_so)), 1)

    def test_post_release_return_flagged(self):
        order_sn = 'SYN-ORDER-16'
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(order)
        escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'posted')
        return_so = self.make_return(order, 'RLATE', status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(return_so)
        self.assertTrue(escrow.post_release_return)
        self.assertTrue(escrow.activity_ids)
        self.assertEqual(escrow.state, 'posted')

    # -- C10: locked, open-only, two-way post-release check ----------------------------------
    def _late_refund_flagged(self, order_sn='SYN-ORDER-16', return_sn='RLATE'):
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(order)
        escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'posted')
        return_so = self.make_return(order, return_sn, status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(return_so)
        self.assertTrue(escrow.post_release_return)
        return order, escrow, self._refunds(return_so)

    def _pay(self, refund):
        return self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=refund.ids).create(
            {'journal_id': self.wallet.id})._create_payments()

    @staticmethod
    def _flag_activities(escrow):
        return escrow.activity_ids.filtered(lambda a: 'Return after escrow' in (a.summary or ''))

    def test_post_release_return_activity_closed_by_other_user(self):
        user_a, user_b = [
            new_test_user(
                self.env, login=login, groups='account.group_account_user',
                company_id=self.company.id, company_ids=[(6, 0, self.company.ids)],
            )
            for login in ('sp_prr_user_a', 'sp_prr_user_b')
        ]
        self.shopee_store.alert_user_ids = user_a
        _order, escrow, refund = self._late_refund_flagged()
        escrow.with_user(user_a)._check_post_release_return()
        activities = self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'omni.shopee.escrow'), ('res_id', '=', escrow.id),
            ('omni_alert_key', '=', 'shopee_post_release_return'),
        ])
        self.assertEqual(activities.user_id, user_a)
        self.env['account.payment.register'].with_user(user_b).with_context(
            active_model='account.move', active_ids=refund.ids).create(
            {'journal_id': self.wallet.id})._create_payments()
        try:
            escrow.with_user(user_b)._check_post_release_return()
        except AccessError:
            self.fail('User B could not close the post-release return activity')
        self.assertFalse(escrow.post_release_return)
        self.assertFalse(self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'omni.shopee.escrow'), ('res_id', '=', escrow.id),
            ('omni_alert_key', '=', 'shopee_post_release_return'),
        ]))

    def test_late_refund_notice_dedupes_and_closes_after_language_is_disabled(self):
        self.env['res.lang']._activate_lang('vi_VN')
        _order, escrow, refund = self._late_refund_flagged()
        activity = escrow.activity_ids
        activity.summary = 'Changed translation of settled escrow notice'
        self.env['res.lang'].with_context(lang='en_US').search([('code', '=', 'vi_VN')]).active = False
        escrow.with_context(lang='en_US')._check_post_release_return()
        self.assertEqual(escrow.activity_ids, activity)
        self._pay(refund)
        escrow.with_context(lang='en_US')._check_post_release_return()
        self.assertFalse(escrow.activity_ids)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_credit_note_failure_dedupes_after_language_is_disabled(self):
        self.env['res.lang']._activate_lang('vi_VN')
        origin, _invoice = self._origin()
        order = self.make_return(origin, 'STABLE-CREDIT', status='REFUND_PAID')
        with patch.object(type(order), '_shopee_create_return_credit_note', side_effect=UserError('first reason')):
            order.with_context(lang='vi_VN')._shopee_credit_note_safely()
        activity = order.activity_ids
        activity.summary = 'Changed translation of credit note failure'
        self.env['res.lang'].with_context(lang='en_US').search([('code', '=', 'vi_VN')]).active = False
        with patch.object(type(order), '_shopee_create_return_credit_note', side_effect=UserError('new reason')):
            order.with_context(lang='en_US')._shopee_credit_note_safely()
        self.assertEqual(order.activity_ids, activity)
        self.assertIn('new reason', str(activity.note))

    def test_flag_cleared_when_late_refund_paid_and_resync_keeps_it(self):
        _order, escrow, refund = self._late_refund_flagged()
        self._pay(refund)
        escrow._check_post_release_return()
        self.assertFalse(escrow.post_release_return)
        self.assertFalse(self._flag_activities(escrow))
        self.sync('SYN-ORDER-16')  # a posted escrow re-synced runs the check again (sale_integration.py:100)
        self.assertFalse(escrow.post_release_return)
        self.assertFalse(self._flag_activities(escrow))

    def test_unreconcile_reflags_with_one_activity(self):
        _order, escrow, refund = self._late_refund_flagged()
        self._pay(refund)
        escrow._check_post_release_return()
        refund.line_ids.filtered(lambda line: line.account_id.account_type == 'asset_receivable') \
            .remove_move_reconcile()
        escrow._check_post_release_return()
        escrow._check_post_release_return()
        self.assertTrue(escrow.post_release_return)
        self.assertEqual(len(self._flag_activities(escrow)), 1)

    def test_two_late_refunds_one_closed_keeps_flag(self):
        order, escrow, refund = self._late_refund_flagged()
        invoice = order.invoice_ids.filtered(lambda m: m.move_type == 'out_invoice')
        reversal = self.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=invoice.ids).create(
            {'journal_id': invoice.journal_id.id, 'reason': 'second late refund'})
        self.env['account.move'].browse(reversal.refund_moves()['res_id']).action_post()
        self._pay(refund)
        escrow._check_post_release_return()
        self.assertTrue(escrow.post_release_return)
        self.assertEqual(len(self._flag_activities(escrow)), 1)

    def test_check_locks_the_escrow(self):
        _order, escrow, _refund = self._late_refund_flagged()
        Escrow = type(escrow)
        with patch.object(Escrow, '_lock_row', autospec=True, side_effect=UserError('busy')) as lock:
            with self.assertRaises(UserError):
                escrow._check_post_release_return()
        lock.assert_called()

    # -- C10 follow-up: a credit note posted while its escrow was locked -----------------------
    def _manual_refund_while_escrow_locked(self):
        order_sn = 'SYN-ORDER-16'
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        invoice = self.invoice(order)
        escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'posted')
        reversal = self.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=invoice.ids).create({
                'journal_id': invoice.journal_id.id, 'reason': 'manual while locked'})
        refund = self.env['account.move'].browse(reversal.refund_moves()['res_id'])
        with patch.object(type(escrow), '_lock_row', autospec=True, side_effect=UserError('busy')):
            refund.action_post()  # trigger (e) isolates the busy lock: the credit note still posts
        self.assertEqual(refund.state, 'posted')
        self.assertFalse(escrow.post_release_return)
        return escrow, refund

    @mute_logger('odoo.addons.omni_shopee_payment.models.account_move')
    def test_recheck_flags_late_refund_missed_while_locked(self):
        escrow, _refund = self._manual_refund_while_escrow_locked()
        self.shopee_store._shopee_post_release_recheck()
        self.assertTrue(escrow.post_release_return)
        self.shopee_store._shopee_post_release_recheck()
        self.assertEqual(len(self._flag_activities(escrow)), 1)

    def test_recheck_clears_flag_when_credit_note_closed_by_hand(self):  # MR !158 review
        _order, escrow, refund = self._late_refund_flagged()
        self._pay(refund)  # reconciled by hand: no trigger re-runs the check
        self.assertTrue(escrow.post_release_return)
        self.shopee_store._shopee_post_release_recheck()
        self.assertFalse(escrow.post_release_return)
        self.assertFalse(self._flag_activities(escrow))

    def test_recheck_keeps_flag_while_credit_note_open(self):  # MR !158 review
        _order, escrow, _refund = self._late_refund_flagged()
        self.shopee_store._shopee_post_release_recheck()
        self.assertTrue(escrow.post_release_return)
        self.assertEqual(len(self._flag_activities(escrow)), 1)

    @mute_logger('odoo.addons.omni_shopee_payment.models.account_move')
    def test_recheck_still_locked_waits_for_next_run(self):
        escrow, _refund = self._manual_refund_while_escrow_locked()
        with patch.object(type(escrow), '_lock_row', autospec=True, side_effect=UserError('busy')):
            self.shopee_store._shopee_post_release_recheck()  # no exception: retried by the next cron run
        self.assertFalse(escrow.post_release_return)
        self.shopee_store._shopee_post_release_recheck()
        self.assertTrue(escrow.post_release_return)

    def test_recheck_reads_only_the_credit_notes_of_its_store(self):
        origin, _invoice = self._origin()
        ours = self.make_return(origin, 'R-OURS', status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(ours)
        other = self.make_order('OTHER-STORE-1', 50000)
        other.omni_store_id = False                 # an order of another channel
        self.invoice(other)
        theirs = self.make_return(other, 'R-THEIRS', status='REFUND_PAID')
        theirs._shopee_create_return_credit_note(manual=True)
        self.assertTrue(self._refunds(ours) and self._refunds(theirs))
        self.assertEqual(self.shopee_store._shopee_open_refund_origins(), origin)

    def test_queued_backlog_posting_retries_a_locked_escrow(self):
        order = self.make_order('SYN-ORDER-16', self.invoice_amount('SYN-ORDER-16'))
        escrow = self.sync('SYN-ORDER-16')
        self.invoice(order)
        self.assertEqual(escrow.state, 'ready')

        cr = self.env.cr
        real_execute = cr.execute

        def busy(query, params=None, *args, **kwargs):  # pylint: disable=keyword-arg-before-vararg
            if 'FROM omni_shopee_escrow' in str(query) and 'FOR UPDATE NOWAIT' in str(query):
                raise psycopg2.errors.LockNotAvailable('could not obtain lock')
            return real_execute(query, params, *args, **kwargs)

        with patch.object(cr, 'execute', side_effect=busy), self.assertRaises(RetryableJobError):
            self.perform_job(escrow._shopee_post_from_backlog)
        self.assertEqual(escrow.state, 'ready')

    def test_queued_backlog_posting_lets_concurrency_errors_through(self):
        order = self.make_order('SYN-ORDER-16', self.invoice_amount('SYN-ORDER-16'))
        escrow = self.sync('SYN-ORDER-16')
        self.invoice(order)
        self.assertEqual(escrow.state, 'ready')

        for error in (psycopg2.errors.SerializationFailure('could not serialize'),
                      psycopg2.errors.DeadlockDetected('deadlock')):
            with self.subTest(error=error):
                with patch.object(type(escrow), '_try_post', side_effect=error):
                    with self.assertRaises(type(error)):
                        escrow._shopee_post_from_backlog()

    def test_backlog_stages_enqueue_and_post_nothing_in_the_cron(self):
        order = self.make_order('SYN-ORDER-16', self.invoice_amount('SYN-ORDER-16'))
        escrow = self.sync('SYN-ORDER-16')
        self.invoice(order)
        self.assertEqual(escrow.state, 'ready')

        origin, _ = self._origin(invoice=True)
        return_so = self.make_return(origin, 'R-CRON', status='REFUND_PAID')
        self.assertFalse(self._refunds(return_so))

        self.shopee_store._shopee_escrow_backlog()
        self.shopee_store._shopee_return_credit_note_backlog()

        self.assertEqual(escrow.state, 'ready')
        self.assertFalse(self._refunds(return_so))
        self.assertEqual(self.env['queue.job'].search_count([('identity_key', 'in', [
            f'shopee_escrow_post:{escrow.id}', f'shopee_credit_note:{return_so.id}'])]), 2)

    # -- GitHub #223: check the escrow balance before issuing automatic credit notes ----------
    def _invoiced_return_200k(self, return_sn):
        origin = self.make_order(f'{return_sn}-ORDER', 200000)
        self.invoice(origin)
        return self.make_return(origin, return_sn, status='REFUND_PAID')

    def _sync_refund_escrow(self, return_so, seller_refund):
        return_sn = return_so.omni_shopee_return_sn
        order_sn = f'{return_sn}-ORDER'
        return self.sync(order_sn, detail={
            'order_sn': order_sn,
            'return_order_sn_list': [return_sn],
            'order_income': {
                'original_cost_of_goods_sold': 200000,
                'seller_return_refund': -seller_refund,
                'escrow_amount': 200000 - seller_refund,
                'escrow_amount_after_adjustment': 200000 - seller_refund,
            },
        })

    def _refund_mismatch_alerts(self, return_so):
        return return_so.activity_ids.filtered(lambda a: a.omni_alert_key == 'shopee_credit_note_creation_error')

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_partial_refund_mismatch_blocks_credit_note_without_duplicates(self):
        return_so = self._invoiced_return_200k('R-PARTIAL-223')
        self._sync_refund_escrow(return_so, seller_refund=120000)
        return_so._shopee_credit_note_safely()
        self.assertFalse(return_so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund'))
        alerts = self._refund_mismatch_alerts(return_so)
        self.assertEqual(len(alerts), 1)
        self.assertIn('80000', alerts.note)
        return_so.action_shopee_create_credit_note()
        self.assertEqual(len(self._refunds(return_so)), 1)

    def test_shopee_promotion_does_not_block_a_balanced_escrow(self):
        return_so = self._invoiced_return_200k('R-PROMO-223')
        return_so._shopee_set_return_status('REFUND_PAID', 120000)
        escrow = self._sync_refund_escrow(return_so, seller_refund=200000)
        refund = self._refunds(return_so)
        self.assertEqual(len(refund), 1)
        self.assertEqual(refund.amount_total, 200000)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertFalse(self._refund_mismatch_alerts(return_so))

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_refund_amount_mismatch_waits_for_accountant_without_escrow(self):
        return_so = self._invoiced_return_200k('R-NO-ESCROW-223')
        return_so._shopee_set_return_status('REFUND_PAID', 120000)
        for _attempt in range(2):
            return_so._shopee_credit_note_safely()
        self.assertFalse(return_so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund'))
        self.assertEqual(len(self._refund_mismatch_alerts(return_so)), 1)
        return_so.action_shopee_create_credit_note()
        return_so._shopee_credit_note_safely()
        self.assertEqual(len(self._refunds(return_so)), 1)
        self.assertFalse(self._refund_mismatch_alerts(return_so))

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_balanced_escrow_releases_mismatch_hold(self):
        return_so = self._invoiced_return_200k('R-LATE-223')
        return_so._shopee_set_return_status('REFUND_PAID', 120000)
        return_so._shopee_credit_note_safely()
        self.assertFalse(self._refunds(return_so))
        escrow = self._sync_refund_escrow(return_so, seller_refund=200000)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(self._refunds(return_so).amount_total, 200000)
        self.assertFalse(self._refund_mismatch_alerts(return_so))

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_paid_requires_current_refund_amount(self):
        for index, (previous, current) in enumerate([
            ({}, {}), ({}, {'refund_amount': None}), ({}, {'refund_amount': 0}),
            ({'refund_amount': 30000}, {'refund_amount': 0}),
            ({'refund_amount': 100000}, {}), ({'refund_amount': 100000}, {'refund_amount': None}),
        ]):
            with self.subTest(previous=previous, current=current):
                sn = f'CURRENT-{index}'
                origin = self.make_order(sn, 100000)
                self.invoice(origin)
                returned = self.make_return(origin, f'R-{sn}', status='ACCEPTED')
                detail = {'order_sn': sn, 'return_sn': f'R-{sn}', 'return_solution': 'REFUND_ONLY'}
                process = self.shopee_store._shopee_process_return
                process(f'R-{sn}', detail=dict(detail, status='ACCEPTED', **previous))
                process(f'R-{sn}', detail=dict(detail, status='REFUND_PAID', **current))
                returned._shopee_credit_note_safely()
                self.assertFalse(returned.invoice_ids)
                self.assertTrue(returned.omni_shopee_refund_paid)
                self.assertEqual(len(self._refund_mismatch_alerts(returned)), 1)
                process(f'R-{sn}', detail=dict(detail, status='REFUND_PAID', refund_amount=100000))
                returned._shopee_credit_note_safely()
                self.assertEqual(self._refunds(returned).amount_total, 100000)
                self.assertFalse(self._refund_mismatch_alerts(returned))

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_missing_paid_amount_waits_for_accountant(self):
        returned = self._invoiced_return_200k('R-MANUAL')
        returned._shopee_set_return_status('REFUND_PAID')
        returned._shopee_credit_note_safely()
        self.assertFalse(returned.invoice_ids)
        accountant = new_test_user(self.env, login='refund_reviewer', groups='account.group_account_user')
        returned.with_user(accountant).action_shopee_create_credit_note()
        returned._shopee_credit_note_safely()
        self.assertEqual(self._refunds(returned).amount_total, 200000)
        self.assertFalse(self._refund_mismatch_alerts(returned))

    def test_matching_refund_without_escrow_creates_credit_note(self):
        return_so = self._invoiced_return_200k('R-MATCH-223')
        return_so._shopee_credit_note_safely()
        self.assertEqual(len(self._refunds(return_so)), 1)
        self.assertFalse(self._refund_mismatch_alerts(return_so))

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_unset_refund_amount_creates_credit_note(self):
        return_so = self._invoiced_return_200k('R-UNSET-223')
        return_so._shopee_set_return_status('REFUND_PAID')
        return_so._shopee_credit_note_safely()
        self.assertFalse(return_so.invoice_ids)
        self._sync_refund_escrow(return_so, seller_refund=200000)
        refund = self._refunds(return_so)
        self.assertEqual(len(refund), 1)
        self.assertEqual(refund.amount_total, 200000)

    def test_disabled_auto_credit_note_takes_precedence_over_refund_mismatch(self):
        self.shopee_store.shopee_auto_credit_note = False
        return_so = self._invoiced_return_200k('R-PREC-OFF-223')
        self._sync_refund_escrow(return_so, seller_refund=120000)
        self.assertFalse(self._refund_mismatch_alerts(return_so))
        self.assertFalse(return_so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund'))

    def test_existing_credit_note_takes_precedence_over_refund_mismatch(self):
        return_so = self._invoiced_return_200k('R-PREC-NOTE-223')
        return_so._shopee_create_return_credit_note(manual=True)
        self.assertEqual(len(self._refunds(return_so)), 1)
        self._sync_refund_escrow(return_so, seller_refund=120000)
        self.assertFalse(self._refund_mismatch_alerts(return_so))
        self.assertEqual(len(self._refunds(return_so)), 1)


class TestRraocWithoutSettlingEscrow(ShopeePaymentCase):
    """RRAOC returns do not wait forever when the origin order's escrow will never settle."""

    def setUp(self):
        super().setUp()
        self.shopee_store.alert_user_ids = self.accountant

    def _rraoc_return(self, order_sn, return_sn, amount=313000):
        origin = self.make_order(order_sn, amount)
        returned = self.make_return(origin, return_sn, status='ACCEPTED')
        returned.write({'omni_shopee_return_refund_type': 'RRAOC', 'omni_shopee_return_solution': 'REFUND_ONLY'})
        returned._shopee_set_return_status('REFUND_PAID', amount)
        return origin, returned

    def _rraoc_detail(self, order_sn, return_sn):
        return {
            'order_sn': order_sn,
            'return_order_sn_list': [return_sn],
            'order_income': {
                'escrow_amount': 213821, 'escrow_amount_after_adjustment': 213821,
                'original_cost_of_goods_sold': 313000, 'seller_return_refund': 0,
                'commission_fee': 50000, 'service_fee': 30000, 'seller_transaction_fee': 19179,
                'order_adjustment': [],
            },
        }

    def _refunds(self, return_so):
        return return_so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund' and m.state == 'posted')

    def _backdate_return(self, returned, days):
        created = fields.Datetime.now() - timedelta(days=days)
        self.env.cr.execute('UPDATE sale_order SET create_date = %s WHERE id = %s', [created, returned.id])
        returned.invalidate_recordset(['create_date'])

    def _wait_alerts(self, returned):
        return returned.activity_ids.filtered(lambda activity: activity.omni_alert_key == RRAOC_ESCROW_WAIT_ALERT_KEY)

    def test_overdue_alert_once_until_manual_credit_note(self):
        store = self.shopee_store.with_context(queue_job__no_delay=True)
        store.shopee_escrow_wait_days = 3
        store.alert_user_ids = self.accountant
        origin, returned = self._rraoc_return('RRAOC-WAIT', 'RET-WAIT')
        origin.omni_external_ref = 'RRAOC-WAIT'
        self.invoice(origin)
        store._shopee_return_credit_note_backlog()
        self.assertFalse(self._wait_alerts(returned))
        self.assertFalse(returned.invoice_ids)

        self._backdate_return(returned, 4)
        store._shopee_return_credit_note_backlog()
        alert = self._wait_alerts(returned)
        self.assertEqual(len(alert), 1)
        self.assertEqual(alert.user_id, self.accountant)
        self.assertEqual(alert.activity_type_id, self.env.ref('mail.mail_activity_data_todo'))
        self.assertIn(origin.omni_external_ref, html2plaintext(alert.note))
        store._shopee_return_credit_note_backlog()
        self.assertEqual(self._wait_alerts(returned), alert)
        self.assertFalse(returned.invoice_ids)

        returned.with_user(self.accountant).action_shopee_create_credit_note()
        self.assertEqual(self._refunds(returned).mapped('amount_total'), [313000])
        self.assertFalse(self._wait_alerts(returned))

    def test_overdue_alert_requires_posted_invoice_and_auto_credit_notes(self):
        origin, returned = self._rraoc_return('RRAOC-DRAFT', 'RET-DRAFT')
        invoice = origin._create_invoices()
        self._backdate_return(returned, self.shopee_store.shopee_escrow_wait_days + 1)
        self.shopee_store._shopee_return_credit_note_backlog()
        self.assertFalse(self._wait_alerts(returned))

        self.shopee_store.shopee_auto_credit_note = False
        invoice.action_post()
        self.shopee_store._shopee_return_credit_note_backlog()
        self.assertFalse(self._wait_alerts(returned))
        self.assertFalse(returned.invoice_ids)

    def test_posting_linked_credit_note_closes_wait_alert(self):
        origin, returned = self._rraoc_return('RRAOC-POST', 'RET-POST')
        self.invoice(origin)
        self._backdate_return(returned, self.shopee_store.shopee_escrow_wait_days + 1)
        self.shopee_store._shopee_return_credit_note_backlog()
        draft = returned._create_invoices(final=True)
        self.assertEqual(len(self._wait_alerts(returned)), 1)
        draft.action_post()
        self.assertEqual(self._refunds(returned), draft)
        self.assertFalse(self._wait_alerts(returned))

    def _overdue_return(self, key, days):
        origin, returned = self._rraoc_return(f'RRAOC-{key}', f'RET-{key}')
        self.invoice(origin)
        self._backdate_return(returned, days)
        return returned

    def test_overdue_alert_beyond_credit_note_backlog_window(self):
        for wait_days, age in ((7, 91), (100, 101)):
            with self.subTest(wait_days=wait_days):
                self.shopee_store.shopee_escrow_wait_days = wait_days
                returned = self._overdue_return(f'AGE-{age}', age)
                self.shopee_store._shopee_return_credit_note_backlog()
                self.assertEqual(len(self._wait_alerts(returned)), 1)
                self.assertFalse(returned.invoice_ids)

    def test_overdue_alert_batches_skip_alerted_and_ineligible_returns(self):
        origin, waiting = self._rraoc_return('RRAOC-BLOCKED', 'RET-BLOCKED')  # origin not invoiced: not eligible
        self._backdate_return(waiting, 30)
        returns = [self._overdue_return(f'BATCH-{age}', age) for age in (20, 19, 18)]
        cron = 'odoo.addons.omni_shopee_payment.models.omni_store_payment_cron'
        with patch(f'{cron}.RRAOC_ESCROW_WAIT_ALERT_BATCH', 1, create=True):
            for run in (1, 2, 3):
                self.shopee_store._shopee_return_credit_note_backlog()
                self.assertEqual([len(self._wait_alerts(returned)) for returned in returns],
                                 [int(run == number) for number in (1, 2, 3)])
                self._wait_alerts(returns[run - 1]).action_feedback()  # Done must not hold the next batch
        self.assertFalse(self._wait_alerts(waiting))

    def test_overdue_alert_marked_done_is_not_created_again(self):
        returned = self._overdue_return('DONE', 8)
        self.shopee_store._shopee_return_credit_note_backlog()
        self._wait_alerts(returned).action_feedback()
        for _run in range(2):
            self.shopee_store._shopee_return_credit_note_backlog()
        self.assertFalse(self._wait_alerts(returned))

    def test_overdue_alert_goes_to_the_next_user_able_to_create_the_credit_note(self):
        other = self.env['res.company'].create({'name': 'Other Company'})
        outsider = new_test_user(self.env, login='wait_outsider', groups='account.group_account_user',
                                 company_id=other.id, company_ids=[(6, 0, other.ids)])
        clerk = new_test_user(self.env, login='wait_clerk', groups='sales_team.group_sale_manager')
        self.shopee_store.alert_user_ids = outsider | clerk | self.accountant
        self.assertEqual(self.shopee_store.alert_user_ids[:2], outsider | clerk)
        returned = self._overdue_return('WHO', 8)
        self.shopee_store._shopee_return_credit_note_backlog()
        self.assertEqual(self._wait_alerts(returned).user_id, self.accountant)

    def test_overdue_alert_without_valid_recipient_is_logged_and_retried(self):
        accountants = self.env.ref('account.group_account_user').all_user_ids
        accountants.filtered(lambda user: user != self.env.user).active = False
        self.env.user.group_ids -= self.env.ref('account.group_account_manager')
        self.env.user.group_ids -= self.env.ref('account.group_account_user')
        self.assertFalse(self.env.user.has_group('account.group_account_user'))
        self.shopee_store.alert_user_ids = False
        returned = self._overdue_return('NOBODY', 8)
        with self.assertLogs('odoo.addons.omni_shopee_payment.models.omni_store_payment', 'WARNING') as logs:
            self.shopee_store._shopee_return_credit_note_backlog()
        self.assertIn('no valid recipient', logs.output[0])
        self.assertFalse(self._wait_alerts(returned))

        manager = new_test_user(self.env, login='wait_manager', groups='account.group_account_manager,'
                                'account.group_account_user', company_id=returned.company_id.id)
        self.shopee_store._shopee_return_credit_note_backlog()
        self.assertEqual(self._wait_alerts(returned).user_id, manager)

    def test_paid_rraoc_creates_credit_note_when_escrow_sync_disabled(self):
        self.shopee_store.shopee_escrow_sync_enabled = False
        origin, returned = self._rraoc_return('RRAOC-OFF-1', 'RRAOC-OFF-RET-1')
        self.invoice(origin)
        self.assertEqual(self._refunds(returned).mapped('amount_total'), [313000])

    def test_paid_rraoc_creates_credit_note_when_escrow_marked_manual(self):
        # Invoice posted after marking escrow Handled Manually
        origin, returned = self._rraoc_return('RRAOC-MAN-1', 'RRAOC-MAN-RET-1')
        detail = self._rraoc_detail('RRAOC-MAN-1', 'RRAOC-MAN-RET-1')
        escrow = self.sync('RRAOC-MAN-1', detail=detail)
        escrow.with_user(self.accountant).action_mark_manual('handled outside')
        self.invoice(origin)
        self.assertEqual(self._refunds(returned).mapped('amount_total'), [313000])

        # Invoice posted before marking manual, then resync triggers the credit note
        origin2, returned2 = self._rraoc_return('RRAOC-MAN-2', 'RRAOC-MAN-RET-2')
        detail2 = self._rraoc_detail('RRAOC-MAN-2', 'RRAOC-MAN-RET-2')
        escrow2 = self.sync('RRAOC-MAN-2', detail=detail2)
        self.invoice(origin2)
        self.assertFalse(returned2.invoice_ids)
        escrow2.with_user(self.accountant).action_mark_manual('handled outside')
        self.sync('RRAOC-MAN-2', detail=detail2)
        self.assertEqual(self._refunds(returned2).mapped('amount_total'), [313000])

    def test_paid_rraoc_waits_for_release_for_order_before_escrow_start_date(self):
        origin, returned = self._rraoc_return('RRAOC-OLD-1', 'RRAOC-OLD-RET-1')
        origin.date_order = '2026-08-15 10:00:00'
        self.invoice(origin)
        self.assertFalse(returned.invoice_ids)
        self.assertFalse(returned._shopee_credit_note_blocker(manual=True))

        self._backdate_return(returned, self.shopee_store.shopee_escrow_wait_days + 1)
        self.shopee_store._shopee_return_credit_note_backlog()
        self.assertEqual(len(self._wait_alerts(returned)), 1)
        detail = self._rraoc_detail('RRAOC-OLD-1', 'RRAOC-OLD-RET-1')
        escrow = self.sync('RRAOC-OLD-1', detail=detail)
        self.assertGreaterEqual(escrow.release_time,
                                self.shopee_store._shopee_day_start_utc(self.shopee_store.shopee_escrow_start_date))
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(escrow.difference, 0)
        self.assertEqual(self._refunds(returned).mapped('amount_total'), [313000])
        self.assertFalse(self._wait_alerts(returned))

    def test_paid_rraoc_waits_for_release_when_accounting_settings_incomplete(self):
        self.shopee_store.shopee_wallet_journal_id = False
        self.assertTrue(self.shopee_store._shopee_payment_config_missing())
        origin, returned = self._rraoc_return('RRAOC-CONFIG-1', 'RRAOC-CONFIG-RET-1')
        origin.date_order = '2026-09-15 10:00:00'
        self.invoice(origin)
        self.assertFalse(returned.invoice_ids)

        self.shopee_store.shopee_wallet_journal_id = self.wallet
        detail = self._rraoc_detail('RRAOC-CONFIG-1', 'RRAOC-CONFIG-RET-1')
        escrow = self.sync('RRAOC-CONFIG-1', detail=detail)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(escrow.difference, 0)
        self.assertEqual(self._refunds(returned).mapped('amount_total'), [313000])
