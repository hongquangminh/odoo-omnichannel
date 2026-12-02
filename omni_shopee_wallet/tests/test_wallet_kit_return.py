# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,import-error,no-name-in-module
"""A return of a combo (kit): the credit note belongs to the return module, the wallet only waits for it and pays it."""

import time
import unittest
from datetime import timedelta

from odoo import SUPERUSER_ID, api, fields
from odoo.modules.registry import Registry
from odoo.tests import tagged
from odoo.tests.common import get_db_name

from odoo.addons.omni_shopee_return_mrp.tests.common import KitReturnCase

from ..const import T_RR
from .common import ShopeeWalletCase


@tagged('post_install', '-at_install')
class TestWalletKitReturn(ShopeeWalletCase, KitReturnCase):
    """Slice 2 holds the credit note of a kit return until every component is back; the wallet never creates it."""

    @classmethod
    def setUpClass(cls):
        with Registry(get_db_name()).cursor() as cr:
            installed = api.Environment(cr, SUPERUSER_ID, {})['ir.module.module'].search_count([
                ('name', '=', 'omni_shopee_return_mrp'), ('state', '=', 'installed')])
        if not installed:
            raise unittest.SkipTest('omni_shopee_return_mrp is not installed in the test database')
        super().setUpClass()

    def _settled_kit_order(self):
        """A delivered, invoiced combo order whose escrow is posted: the wallet line of a later return has its order."""
        order_sn = self.escrow_alias(267123)
        for product, quantity in ((self.comp_b, 10), (self.comp_c, 20)):
            self.receive_stock(product, quantity, product.standard_price)
        order = self.make_order(order_sn, self.invoice_amount(order_sn), product=self.combo_a)
        self.validate_picking(order.picking_ids)
        self.invoice(order)
        escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        return order_sn, order, escrow

    def _credit_notes(self, order):
        moves = order.invoice_ids | order.omni_return_order_ids.invoice_ids
        return moves.filtered(lambda move: move.move_type == 'out_refund' and move.state != 'cancel')

    def _return_missing_the_components_of_c(self, order):
        """Shopee paid the refund; the warehouse received the Kit Component B only (the combo is 1 B + 2 C)."""
        return_so = self.make_return(order, 'RW1')
        self.shopee_store._shopee_after_return_sync(return_so)
        self.receive(return_so, {self.comp_b: 1})
        return_so._shopee_credit_note_safely()
        self.assertEqual({product: quantity for _line, product, quantity in return_so._omni_kit_missing()},
                         {self.comp_c: 2})
        return return_so

    def test_a_return_of_a_combo_missing_components_has_no_credit_note_and_the_wallet_line_waits_then_reviews(self):
        order_sn, order, _escrow = self._settled_kit_order()
        return_so = self._return_missing_the_components_of_c(order)
        self.assertFalse(self._credit_notes(order), 'the return module holds the credit note')
        paid = [('memo', '=', order_sn), ('payment_type', '=', 'outbound')]
        payments = self.env['account.payment'].search_count(paid)
        # Shopee already took the refund from the wallet
        tx = self.make_tx(T_RR, -self.invoice_amount(order_sn), ts=int(time.time()), order_sn=order_sn)
        tx._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('new', False))             # inside the wait window: it waits
        self.assertFalse(tx.booking_ids)
        tx.write({'create_time': fields.Datetime.now() - timedelta(days=10)})
        tx._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'credit_note'))   # window over: an accountant looks
        self.assertIn('no open credit note', tx.review_reason)
        self.assertFalse(tx.booking_ids)
        # the wallet created neither the credit note nor a payment of its own
        self.assertFalse(self._credit_notes(order))
        self.assertEqual(self.env['account.payment'].search_count(paid), payments)
        self.assertTrue(return_so._omni_kit_missing())

    def test_once_every_component_is_received_the_credit_note_is_created_and_the_wallet_pays_it(self):
        order_sn, order, _escrow = self._settled_kit_order()
        return_so = self._return_missing_the_components_of_c(order)
        tx = self.make_tx(T_RR, -self.invoice_amount(order_sn), ts=int(time.time()), order_sn=order_sn)
        tx._process_one()
        self.assertEqual(tx.state, 'new')
        self.assertFalse(self._credit_notes(order))
        self.receive(return_so, {self.comp_c: 2})                                 # the last components arrive
        refund = self._credit_notes(order)
        self.assertEqual(len(refund), 1, 'the return module creates the credit note once the kit is complete')
        self.assertEqual((refund.state, refund.amount_total), ('posted', self.invoice_amount(order_sn)))
        self.assertFalse(refund.currency_id.is_zero(refund.amount_residual))      # nobody paid it yet
        tx._process_one()
        self.assertEqual((tx.state, tx.booking_id.kind), ('booked', 'credit_note'))
        self.assertEqual(self._credit_notes(order), refund)                       # the wallet created no second one
        self.assertTrue(refund.currency_id.is_zero(refund.amount_residual))
        self.assertEqual(tx.reconciled_move_ids, refund)
        payment = tx.booking_id.payment_id
        self.assertEqual((payment.payment_type, payment.amount), ('outbound', refund.amount_total))
        tx._process_one()                                                         # a replay changes nothing
        self.assertEqual((tx.state, len(tx.booking_ids), self._credit_notes(order)), ('booked', 1, refund))
