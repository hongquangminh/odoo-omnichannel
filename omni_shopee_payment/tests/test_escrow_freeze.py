# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long
import json

from odoo.exceptions import AccessError, UserError

from ..const import UNFREEZE_KEY, _UNFREEZE_GRANT
from .common import ShopeePaymentCase


class TestEscrowFreeze(ShopeePaymentCase):

    def setUp(self):
        super().setUp()
        self.posted = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'FRZ1',
            'currency_id': self.env.company.currency_id.id,
        })
        self.posted._apply_escrow_detail(self.fixture('SYN-ORDER-16'))
        self.posted._write_posted_settlement({})
        self.other = self.env['omni.shopee.escrow'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'FRZ2',
            'currency_id': self.env.company.currency_id.id, 'state': 'ready',
        })

    def test_only_settlement_can_move_an_escrow_to_posted(self):
        escrow = self.other.with_user(self.accountant)
        for record in (escrow, escrow.sudo(), escrow.with_context(omni_escrow_post_grant=True)):
            with self.subTest(su=record.env.su), self.assertRaises(AccessError):
                record.write({'state': 'posted'})
        self.assertEqual(escrow.state, 'ready')

    def test_create_cannot_start_in_posted_state(self):
        model = self.other.browse().with_user(self.accountant)
        vals = {'store_id': self.shopee_store.id, 'order_sn': 'NEW-ESCROW'}
        with self.assertRaises(AccessError):
            model.create(dict(vals, state='posted'))
        with self.assertRaises(AccessError):
            model.with_context(default_state='posted').create(vals)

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

    def test_forged_context_through_sudo_is_refused(self):
        # SEC-53: sudo() keeps the caller context, so a client-forged key plus any server-side sudo() must not unlock.
        forged = (True, 1, '1', 'true', UNFREEZE_KEY, {'x': 1}, [1], None, object())
        for value in forged:
            escrow = self.posted.with_user(self.manager).with_context(**{UNFREEZE_KEY: value}).sudo()
            with self.subTest(value=value):
                self.assertFalse(escrow._unfreeze_allowed())
                with self.assertRaises(UserError):
                    escrow.write({'state': 'to_review'})
                with self.assertRaises(UserError):
                    escrow.line_ids[0].write({'amount': 1})
                with self.assertRaises(UserError):
                    escrow.line_ids.create({'escrow_id': escrow.id, 'fee_type': 'other', 'label': 'x', 'amount': 1})
        self.assertEqual(self.posted.state, 'posted')

    def test_forged_context_survives_an_rpc_round_trip_still_refused(self):
        # What a client can send is JSON; whatever it forges, the sentinel is not reproducible from it.
        rpc_context = json.loads(json.dumps({UNFREEZE_KEY: True, 'shopee_escrow_unfreeze': '1'}))
        escrow = self.posted.with_user(self.manager).with_context(**rpc_context)
        with self.assertRaises(UserError):
            escrow.write({'state': 'to_review'})
        with self.assertRaises(UserError):
            escrow.sudo().write({'state': 'to_review'})
        self.assertEqual(self.posted.state, 'posted')

    def test_the_grant_cannot_be_serialized(self):
        with self.assertRaises(TypeError):
            json.dumps({UNFREEZE_KEY: _UNFREEZE_GRANT})

    def test_unfreeze_grant_needs_the_sentinel_and_su(self):
        escrow = self.posted
        self.assertTrue(escrow.sudo().with_context(**{UNFREEZE_KEY: _UNFREEZE_GRANT})._unfreeze_allowed())
        # the sentinel alone, without server-side elevation, is not a grant
        self.assertFalse(escrow.with_user(self.manager).with_context(
            **{UNFREEZE_KEY: _UNFREEZE_GRANT})._unfreeze_allowed())
        # su without the key, or with a forgeable value, is not a grant
        self.assertFalse(escrow.sudo()._unfreeze_allowed())
        self.assertFalse(escrow.sudo().with_context(**{UNFREEZE_KEY: True})._unfreeze_allowed())
        self.assertFalse(escrow.sudo().with_context(**{UNFREEZE_KEY: '1'})._unfreeze_allowed())

    def test_internal_grant_reaches_lines_and_survives_a_forged_caller_context(self):
        # The internal path stays open even when the caller also sent a forged value: the sentinel overwrites it.
        escrow = self.posted.with_user(self.manager).with_context(**{UNFREEZE_KEY: True})._sudo_unfrozen()
        self.assertTrue(escrow._unfreeze_allowed())
        escrow.line_ids[0].write({'amount': 1})
        escrow.write({'state': 'to_review'})
        self.assertEqual(self.posted.state, 'to_review')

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
        free_line = Line.sudo().create(
            {'escrow_id': self.other.id, 'fee_type': 'other', 'label': 'y', 'amount': 1}).sudo(False)
        with self.assertRaises(UserError):  # move into a frozen escrow
            free_line.write({'escrow_id': self.posted.id})

    def test_unlink_with_settlement_history_refused(self):
        self.env['omni.shopee.escrow.settlement'].create({'escrow_id': self.other.id, 'settlement_type': 'payment'})
        with self.assertRaises(UserError):
            self.other.with_user(self.manager).unlink()
