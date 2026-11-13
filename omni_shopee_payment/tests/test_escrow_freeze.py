# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long
from odoo.exceptions import UserError

from ..const import UNFREEZE_KEY
from .common import ShopeePaymentCase


class TestEscrowFreeze(ShopeePaymentCase):

    def setUp(self):
        super().setUp()
        self.posted = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'FRZ1',
            'currency_id': self.env.company.currency_id.id,
        })
        self.posted._apply_escrow_detail(self.fixture('26092879W52MN8'))
        self.posted.write({'state': 'posted'})  # superuser in setUp, before freezing matters
        self.other = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'FRZ2',
            'currency_id': self.env.company.currency_id.id, 'state': 'ready',
        })

    def test_frozen_fields_refused_for_accountant_and_manager(self):
        for user in (self.accountant, self.manager):
            escrow = self.posted.with_user(user)
            for vals in ({'escrow_amount': 1}, {'raw_data': {}}, {'state': 'ready'},
                         {'difference': 5}, {'release_time': '2026-01-01 00:00:00'}):
                with self.subTest(user=user.login, vals=vals), self.assertRaises(UserError):
                    escrow.write(vals)

    def test_forged_context_without_sudo_is_refused(self):
        escrow = self.posted.with_user(self.manager).with_context(**{UNFREEZE_KEY: True})
        with self.assertRaises(UserError):
            escrow.write({'state': 'to_review'})

    def test_allowed_fields_on_frozen(self):
        self.posted.with_user(self.accountant).write({'post_release_return': True, 'review_reason': 'x'})
        self.assertTrue(self.posted.post_release_return)

    def test_sudo_unfrozen_path(self):
        self.posted._sudo_unfrozen().write({'state': 'to_review'})
        self.assertEqual(self.posted.state, 'to_review')

    def test_lines_of_frozen_escrow_are_protected(self):
        Line = self.env['omni.shopee.escrow.line'].with_user(self.accountant)
        line = self.posted.line_ids[0].with_user(self.accountant)
        with self.assertRaises(UserError):
            line.write({'amount': 1})
        with self.assertRaises(UserError):
            line.unlink()
        with self.assertRaises(UserError):
            Line.create({'escrow_id': self.posted.id, 'fee_type': 'other', 'label': 'x', 'amount': 1})
        with self.assertRaises(UserError):  # move out of a frozen escrow
            line.write({'escrow_id': self.other.id})
        free_line = Line.create({'escrow_id': self.other.id, 'fee_type': 'other', 'label': 'y', 'amount': 1})
        with self.assertRaises(UserError):  # move into a frozen escrow
            free_line.write({'escrow_id': self.posted.id})

    def test_unlink_with_settlement_history_refused(self):
        self.env['omni.shopee.escrow.settlement'].create({'escrow_id': self.other.id, 'settlement_type': 'payment'})
        with self.assertRaises(UserError):
            self.other.with_user(self.manager).unlink()
