# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Link stock, receivables, Shopee escrow, wallet matching and profit and loss."""
from odoo.fields import Command
from odoo.tools import mute_logger

from odoo.addons.omni_shopee_payment.const import FROZEN_FIELDS  # pylint: disable=import-error,no-name-in-module
from odoo.addons.omni_shopee_payment.tests.common import RELEASE_TS  # pylint: disable=import-error,no-name-in-module
from odoo.addons.omni_shopee_return.tests.common import ReturnCase  # pylint: disable=import-error,no-name-in-module
# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.omni_shopee_wallet.const import ALERT_COD_FAILED_DELIVERY, T_ESCROW_ADD, T_ESCROW_MINUS, T_FSF, T_RR

from .common import PnlCase


class TestShopeeFullFlow(PnlCase):
    """Use real stock and accounting with synthetic Shopee responses."""

    company_currency_xmlid = 'base.VND'

    def _deliver_sale(self, order_sn, price, quantity, unit_cost, *, shop_voucher=0):
        self.shopee_store.shopee_payment_tolerance = 1
        self.receive_stock(quantity, unit_cost)
        lines = [Command.create({
            'product_id': self.stock_product.id, 'product_uom_qty': quantity, 'price_unit': price,
            'tax_ids': [Command.clear()],
        })]
        if shop_voucher:
            voucher = self.env['product.product'].create({'name': 'Shop voucher', 'type': 'service'})
            self.shopee_store.discount_product_id = voucher
            lines.append(Command.create({
                'product_id': voucher.id, 'product_uom_qty': 1, 'price_unit': -shop_voucher,
                'tax_ids': [Command.clear()], 'omni_tax_alloc_type': 'voucher',
            }))
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'company_id': self.company.id, 'warehouse_id': self.warehouse.id,
            'omni_store_id': self.shopee_store.id, 'pricelist_id': self.company_pricelist.id, 'order_line': lines,
        })
        order._omni_create_mapping(self.shopee_store, order_sn)  # pylint: disable=protected-access
        order.action_confirm()
        self.validate_picking(order.picking_ids)
        return order

    def _sell(self, order_sn, price, *, shop_voucher=0):
        order = self._deliver_sale(order_sn, price, 2, 60000, shop_voucher=shop_voucher)
        invoice = self.invoice(order)
        self.assertEqual((invoice.state, invoice.amount_total), ('posted', 200000))
        self._assert_stock(0, 0)
        return order, invoice

    def _receive_return(self, order, return_sn, quantity, buyer_refund):
        line = order.order_line.filtered(lambda item: item.product_id == self.stock_product)
        net_prices = self.shopee_store._shopee_return_net_unit_prices(order)  # pylint: disable=protected-access
        # The common report helper assumes a single line. Reuse the underlying return fixture
        # so only the purchased product comes back and the voucher share stays in its net price.
        returned = ReturnCase.make_return(self, order, {line: quantity})
        returned.order_line.price_unit = net_prices[line]
        returned.write({
            'omni_shopee_return_sn': return_sn, 'omni_shopee_return_solution': 'RETURN_AND_REFUND',
            'omni_shopee_return_refund_type': 'RRBOC',
            'omni_shopee_reverse_logistics_status': 'LOGISTICS_DELIVERY_DONE',
            'omni_shopee_refund_amount': buyer_refund,
        })
        returned._shopee_set_return_status('ACCEPTED')  # pylint: disable=protected-access
        returned.action_confirm()
        self.validate_picking(returned.picking_ids)
        self.assertFalse(self._credit_notes(returned))
        return returned

    def _sync_escrow(self, order_sn, payout, income, returned=None):
        return self.sync(order_sn, detail={
            'order_sn': order_sn,
            'return_order_sn_list': [returned.omni_shopee_return_sn] if returned else [],
            'order_income': {**income, 'escrow_amount': payout, 'escrow_amount_after_adjustment': payout},
        })

    def _assert_stock(self, quantity, value):
        product = self.stock_product
        product.invalidate_recordset(['qty_available', 'total_value'])
        self.assertEqual((product.qty_available, product.total_value), (quantity, value))

    @staticmethod
    def _credit_notes(order):
        return order.invoice_ids.filtered(lambda move: move.move_type == 'out_refund')

    def _assert_posted_refund(self, returned, amount):
        notes = self._credit_notes(returned)
        self.assertEqual(len(notes), 1)
        self.assertEqual((notes.state, notes.amount_total, notes.amount_residual), ('posted', amount, 0))
        return notes

    def _assert_closed_receivables(self, moves):
        lines = moves.line_ids.filtered(lambda line: line.account_id.account_type == 'asset_receivable')
        self.assertTrue(lines)
        for line in lines:
            self.assertEqual((line.reconciled, line.amount_residual, line.amount_residual_currency), (True, 0, 0))

    def _assert_settled_wallet(self, order_sn, escrow, amount):
        direction = 'inbound' if amount > 0 else 'outbound'
        transaction_type = T_ESCROW_ADD if amount > 0 else T_ESCROW_MINUS
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual((escrow.escrow_amount, escrow.difference), (amount, 0))
        self.assertEqual((escrow.payment_id.payment_type, escrow.payment_id.amount), (direction, abs(amount)))
        self.assertEqual(escrow.payment_id.move_id.state, 'posted')
        transaction = self.make_tx(transaction_type, amount, order_sn=order_sn)
        transaction._process_one()  # pylint: disable=protected-access
        self.assertEqual(transaction.state, 'matched', transaction.review_reason)
        self.assertEqual((transaction.amount, transaction.escrow_id, transaction.payment_id),
                         (amount, escrow, escrow.payment_id))

    def _assert_pnl(self, order, expected):
        row = self.row(order)
        for field, amount in expected.items():
            with self.subTest(field=field):
                self.assertEqual(row[field], amount)

    def test_kb5_sale_with_shop_and_platform_vouchers(self):
        """The marketplace voucher leaves the seller's receivable intact."""
        order_sn = 'SYN-E2E-KB5'
        order, invoice = self._sell(order_sn, 110000, shop_voucher=20000)
        escrow = self._sync_escrow(order_sn, 170000, {
            'original_cost_of_goods_sold': 220000, 'voucher_from_seller': 20000,
            'voucher_from_shopee': 30000, 'buyer_total_amount': 170000,
            'commission_fee': 16000, 'service_fee': 6000, 'seller_transaction_fee': 8000,
        })
        self.assertFalse(self._credit_notes(order))
        self._assert_settled_wallet(order_sn, escrow, 170000)
        self._assert_closed_receivables(invoice | escrow.payment_id.move_id)
        self._assert_stock(0, 0)
        self._assert_pnl(order, {
            'gross_revenue': 220000, 'seller_discount': 20000, 'returns': 0, 'net_revenue': 200000,
            'total_fees': 30000, 'net_cogs': 120000, 'net_profit': 50000,
        })

    def test_kb1a_partial_return_with_balanced_escrow(self):
        """An escrow balanced against the seller's net price permits the credit note."""
        order_sn = 'SYN-E2E-KB1A'
        order, invoice = self._sell(order_sn, 110000, shop_voucher=20000)
        returned = self._receive_return(order, 'SYN-RETURN-KB1A', 1, 60000)
        escrow = self._sync_escrow(order_sn, 80000, {
            'original_cost_of_goods_sold': 220000, 'voucher_from_seller': 10000, 'seller_return_refund': -100000,
            'commission_fee': 12000, 'service_fee': 3000, 'seller_transaction_fee': 5000,
        }, returned)
        refund = self._assert_posted_refund(returned, 100000)
        self._assert_settled_wallet(order_sn, escrow, 80000)
        self._assert_closed_receivables(invoice | refund | escrow.payment_id.move_id)
        self._assert_stock(1, 60000)
        self._assert_pnl(order, {
            'gross_revenue': 220000, 'seller_discount': 20000, 'returns': 100000, 'net_revenue': 100000,
            'total_fees': 20000, 'net_cogs': 60000, 'net_profit': 20000,
        })

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_kb1b_partial_return_with_unbalanced_escrow(self):
        """The amount mismatch blocks automatic posting and repeated attempts share one to-do."""
        order_sn = 'SYN-E2E-KB1B'
        order, invoice = self._sell(order_sn, 110000, shop_voucher=20000)
        returned = self._receive_return(order, 'SYN-RETURN-KB1B', 1, 60000)
        escrow = self._sync_escrow(order_sn, 120000, {
            'original_cost_of_goods_sold': 220000, 'voucher_from_seller': 10000, 'seller_return_refund': -60000,
            'commission_fee': 12000, 'service_fee': 3000, 'seller_transaction_fee': 5000,
        }, returned)
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                self.assertFalse(self._credit_notes(returned))
                self.assertEqual(len(returned.activity_ids.filtered(
                    lambda activity: activity.omni_alert_key == 'shopee_credit_note_creation_error')), 1)
                self.assertEqual(escrow.state, 'ready', escrow.review_reason)
                self.assertFalse(escrow.payment_id)
                self.assertFalse(escrow.settlement_log_ids)
            if not attempt:
                returned._shopee_credit_note_safely()  # pylint: disable=protected-access
        self.assertEqual(invoice.amount_residual, 200000)
        self._assert_stock(1, 60000)

    def test_kb2_full_return_with_outbound_escrow(self):
        """A full return restores stock while the reverse shipping fee goes out through the wallet."""
        order_sn = 'SYN-E2E-KB2'
        order, invoice = self._sell(order_sn, 100000)
        returned = self._receive_return(order, 'SYN-RETURN-KB2', 2, 200000)
        escrow = self._sync_escrow(order_sn, -15000, {
            'original_cost_of_goods_sold': 200000, 'seller_return_refund': -200000, 'reverse_shipping_fee': 15000,
        }, returned)
        refund = self._assert_posted_refund(returned, 200000)
        self._assert_settled_wallet(order_sn, escrow, -15000)
        self._assert_closed_receivables(invoice | refund | escrow.payment_id.move_id)
        self._assert_stock(2, 120000)
        self._assert_pnl(order, {
            'gross_revenue': 200000, 'seller_discount': 0, 'returns': 200000, 'net_revenue': 0,
            'total_fees': 15000, 'net_cogs': 0, 'net_profit': -15000,
        })

    def _late_refund_after_payout(self, order_sn):
        # A refund without a receipt can auto-post only for products invoiced on ordered quantities.
        self.stock_product.invoice_policy = 'order'
        order = self._deliver_sale(order_sn, 150000, 1, 80000)
        invoice = self.invoice(order)
        self.assertEqual((invoice.state, invoice.amount_total), ('posted', 150000))
        income = {'original_cost_of_goods_sold': 150000, 'commission_fee': 20000}
        escrow = self._sync_escrow(order_sn, 130000, income)
        self._assert_settled_wallet(order_sn, escrow, 130000)
        self._assert_closed_receivables(invoice | escrow.payment_id.move_id)
        self.assertFalse(escrow.post_release_return)
        before = self._escrow_booking(escrow)

        returned = ReturnCase.make_return(self, order, {order.order_line: 1})
        returned.write({
            'omni_shopee_return_sn': f'{order_sn}-RETURN',
            'omni_shopee_return_solution': 'REFUND_ONLY',
            'omni_shopee_return_refund_type': 'RRAOC',
            'omni_shopee_reverse_logistics_status': 'LOGISTICS_NOT_STARTED',
            'omni_shopee_refund_amount': 150000,
        })
        returned._shopee_set_return_status('ACCEPTED')  # pylint: disable=protected-access
        returned.action_confirm()
        self.assertFalse(returned.picking_ids.filtered(lambda picking: picking.state == 'done'))
        self.assertFalse(self._credit_notes(returned))

        self.sync(order_sn, detail={
            'order_sn': order_sn,
            'return_order_sn_list': [returned.omni_shopee_return_sn],
            'order_income': {
                **income, 'escrow_amount': 130000, 'escrow_amount_after_adjustment': -20000,
                'order_adjustment': [{
                    'date': RELEASE_TS + 86400, 'amount': -150000, 'currency': 'VND',
                    'adjustment_reason': 'Trả hàng/ Hoàn tiền',
                }],
            },
        })
        refund = self._credit_notes(returned)
        self.assertEqual(len(refund), 1)
        self.assertEqual((refund.state, refund.amount_total, refund.amount_residual), ('posted', 150000, 150000))
        self.assertTrue(escrow.post_release_return)
        self.assertEqual(self._escrow_booking(escrow), before)
        return order, escrow, refund, before

    @staticmethod
    def _escrow_booking(escrow):
        """Snapshot the frozen escrow and its posted payment lines."""
        return (
            escrow.read(sorted(FROZEN_FIELDS)),
            escrow.payment_id.move_id.line_ids.read(['balance', 'amount_currency', 'account_id']),
        )

    def test_kb3a_late_refund_with_matching_wallet_deduction(self):
        """A full wallet deduction closes the late credit note without rebooking the payout."""
        order_sn = 'SYN-E2E-KB3A'
        order, escrow, refund, before = self._late_refund_after_payout(order_sn)

        tx = self.make_tx(T_RR, -150000, ts=RELEASE_TS + 86400, order_sn=order_sn)
        tx._process_one()  # pylint: disable=protected-access
        self.assertEqual((tx.state, tx.booking_id.kind), ('booked', 'credit_note'), tx.review_reason)
        payment = tx.booking_id.payment_id
        self.assertEqual((tx.escrow_id, payment.amount), (escrow, 150000))
        self.assertEqual(refund.amount_residual, 0)
        self._assert_closed_receivables(refund | payment.move_id)
        self.assertFalse(escrow.post_release_return)
        self.assertEqual(self._escrow_booking(escrow), before)
        self._assert_stock(0, 0)
        self._assert_pnl(order, {
            'gross_revenue': 150000, 'returns': 150000, 'net_revenue': 0,
            'total_fees': 20000, 'net_cogs': 80000, 'net_profit': -100000,
        })

    def test_kb3b_late_refund_with_wallet_deduction_difference(self):
        """Only the accountant's explicit write-off closes a mismatched refund."""
        order_sn = 'SYN-E2E-KB3B'
        _order, escrow, refund, before = self._late_refund_after_payout(order_sn)

        tx = self.make_tx(T_RR, -130000, ts=RELEASE_TS + 86400, order_sn=order_sn)
        tx._process_one()  # pylint: disable=protected-access
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'credit_note'), tx.review_reason)
        self.assertFalse(tx.booking_id or tx.payment_id or tx.move_id)
        self.assertEqual(refund.amount_residual, 150000)
        self.assertTrue(escrow.post_release_return)

        tx.with_user(self.manager).action_close_credit_note_with_difference()
        self.assertEqual((tx.state, tx.booking_id.kind), ('booked', 'credit_note_diff'))
        payment = tx.booking_id.payment_id
        self.assertEqual((tx.escrow_id, payment.amount), (escrow, 130000))
        write_off = payment.move_id.line_ids.filtered(lambda line: line.account_id == self.adjust)
        self.assertEqual((write_off.balance, write_off.amount_currency), (-20000, -20000))
        self.assertEqual(refund.amount_residual, 0)
        self._assert_closed_receivables(refund | payment.move_id)
        self.assertFalse(escrow.post_release_return)
        self.assertEqual(self._escrow_booking(escrow), before)
        self._assert_stock(0, 0)

    def test_kb4_cod_failed_delivery_before_and_after_stock_return(self):
        """The FSF confirms a failed COD and the original shipment can be returned to stock."""
        order_sn = 'SYN-E2E-KB4'
        order = self._deliver_sale(order_sn, 120000, 1, 70000)
        order.omni_payment_type = 'cod'
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        self._assert_stock(0, 0)

        self.shopee_store.alert_user_ids = [Command.set(self.accountant.ids)]
        tx = self.make_tx(T_FSF, -25000, order_sn=order_sn)
        tx._process_one()  # pylint: disable=protected-access
        self.assertEqual((tx.state, tx.order_id, tx.move_id.state), ('booked', order, 'posted'), tx.review_reason)
        self.assertEqual(order.omni_cod_status, 'failed_loss')
        # The accounting activity is assigned to the configured accountant.
        activity_domain = [
            ('res_model', '=', 'omni.shopee.wallet.transaction'), ('res_id', '=', tx.id),
            ('omni_alert_key', '=', ALERT_COD_FAILED_DELIVERY),
        ]
        activities = self.env['mail.activity'].with_user(self.accountant)
        alert = activities.search(activity_domain)
        self.assertEqual(len(alert), 1)
        tx._process_one()  # pylint: disable=protected-access
        self.assertEqual(activities.search(activity_domain), alert)

        self.assertFalse(order.invoice_ids)
        self.assertFalse(self.escrow(order_sn))
        pnl = {'gross_revenue': 0, 'returns': 0, 'net_revenue': 0, 'net_cogs': 0, 'wallet_fsf': 25000}
        self._assert_pnl(order, {**pnl, 'failed_loss': 70000, 'net_profit': -95000})

        delivery = order.picking_ids
        receipt = delivery.browse(delivery.action_return()['res_id'])
        receipt.action_return_all()
        self.validate_picking(receipt)
        self._assert_stock(1, 70000)
        self.assertFalse(order.invoice_ids)
        self.assertFalse(self.escrow(order_sn))
        self._assert_pnl(order, {**pnl, 'failed_loss': 0, 'net_profit': -25000})
