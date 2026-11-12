# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long

from psycopg2 import IntegrityError

from odoo.exceptions import UserError
from odoo.tools import mute_logger

from .common import ShopeePaymentCase

SN = '26092879W52MN8'


class TestEscrowMoveLineLink(ShopeePaymentCase):

    def _posted(self, order_sn=SN):
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(order)
        escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        return escrow

    def test_every_fee_line_points_to_its_booked_journal_item(self):
        escrow = self._posted()
        move = escrow.payment_id.move_id
        self.assertTrue(escrow.line_ids)
        for line in escrow.line_ids:
            item = line.move_line_id
            self.assertTrue(item, line.label)
            self.assertEqual(item.move_id, move)
            self.assertEqual(item.account_id, line.account_id)
            self.assertEqual(item.partner_id, self.shopee_partner)
            self.assertEqual(item.name, f'{SN} {line.label}')
            self.assertEqual(item.balance, line.amount)
        self.assertEqual(len(set(escrow.line_ids.move_line_id.ids)), len(escrow.line_ids))

    def test_outbound_payment_links_too(self):
        order_sn = '2609261SVU4UBW'
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(order)
        return_so = self.make_return(order, self.fixture_return_sn(order_sn))
        return_so._create_invoices(final=True).action_post()
        escrow = self.sync(order_sn)
        self.assertEqual(escrow.payment_id.payment_type, 'outbound')
        self.assertTrue(escrow.line_ids)
        self.assertTrue(all(line.move_line_id for line in escrow.line_ids))

    def test_a_journal_item_belongs_to_one_fee_line(self):
        escrow = self._posted()
        first, second = escrow.line_ids[:2]
        with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            escrow._sudo_unfrozen().line_ids.filtered(lambda line: line.id == second.id).write(
                {'move_line_id': first.move_line_id.id})

    def test_link_of_a_posted_escrow_follows_the_freeze(self):
        escrow = self._posted()
        with self.assertRaises(UserError):
            escrow.line_ids[0].with_user(self.manager).write({'move_line_id': False})
        escrow._sudo_unfrozen().line_ids[0].write({'move_line_id': False})  # the internal path stays open
        self.assertFalse(escrow.line_ids[0].move_line_id)

    def test_cancel_clears_links_and_retry_links_the_new_payment(self):
        escrow = self._posted()
        old = escrow.line_ids.move_line_id
        escrow.with_user(self.manager).action_cancel_settlement('test')
        self.assertFalse(escrow.line_ids.move_line_id)
        self.assertFalse(old.exists())  # Odoo deletes the draft move of a cancelled payment
        escrow.with_user(self.accountant).action_retry()
        self.assertEqual(escrow.state, 'posted')
        new = escrow.line_ids.move_line_id
        self.assertEqual(len(new), len(escrow.line_ids))
        self.assertEqual(new.move_id, escrow.payment_id.move_id)
