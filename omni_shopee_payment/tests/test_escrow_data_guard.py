# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Escrow figures and states follow Shopee and the settlement: accounting users cannot edit them directly."""
from odoo.exceptions import AccessError, UserError
from odoo.tests.common import new_test_user

from .common import ShopeePaymentCase

SN = 'SYN-ORDER-16'
MANUAL_FIELDS = {'review_reason', 'post_release_return'}


class TestEscrowDataGuard(ShopeePaymentCase):
    """An unposted escrow is not frozen yet, and still belongs to the sync."""

    def _personal_defaults(self, user, model, values):
        """Save default values as the user, the way any user can from the client."""
        for name, value in values.items():
            self.env['ir.default'].with_user(user).set(model, name, value, user_id=True)
        self.env.flush_all()

    def test_accounting_users_cannot_write_synced_data(self):
        """Every amount, link and state is refused, for managers too."""
        escrow = self.sync(SN, released=False)
        before = escrow.read(['state', 'escrow_amount', 'fee_total', 'order_sn', 'release_time'])
        values = (
            {'escrow_amount': 1}, {'escrow_amount_after_adjustment': 1}, {'seller_return_refund': -1},
            {'post_release_adjustment': -1}, {'raw_data': {}}, {'release_time': '2026-01-01 00:00:00'},
            {'state': 'ready'}, {'state': 'skipped', 'skip_reason': 'manual'}, {'skip_reason': 'no_order'},
            {'ready_since': '2026-01-01 00:00:00'}, {'last_escrow_sync_at': '2026-01-01 00:00:00'},
            {'no_order_checked_at': '2026-01-01 00:00:00'}, {'fee_total': 1}, {'company_id': self.company_b.id},
            {'currency_id': self.env.ref('base.EUR').id}, {'order_id': False}, {'order_sn': 'OTHER'},
            {'store_id': self.foreign_store.id}, {'return_order_sn_list': 'X'}, {'settlement_type': 'payment'},
            {'difference': 1}, {'receivable_at_check': 1}, {'payment_id': False}, {'settlement_id': False},
            {'line_ids': [(5, 0, 0)]},
            {'line_ids': [(1, escrow.line_ids[0].id, {'amount': 1})]},
        )
        for user in (self.accountant, self.manager):
            for vals in values:
                with self.subTest(user=user.login, vals=vals), self.assertRaises(AccessError):
                    escrow.with_user(user).write(vals)
        self.assertEqual(escrow.read(list(before[0].keys() - {'id'})), before)

    def test_every_stored_field_is_protected_or_known_as_manual(self):
        """A new stored field must be protected, or listed here as editable by accountants."""
        escrow = self.sync(SN, released=False).with_user(self.accountant)
        skipped = {'id', 'create_uid', 'create_date', 'write_uid', 'write_date'}.union(
            self.env['mail.activity.mixin']._fields, self.env['mail.thread']._fields)
        editable = set()
        for name, field in escrow._fields.items():
            if not field.store or name in skipped or field.type == 'one2many':
                continue
            try:
                with self.env.cr.savepoint():
                    escrow.write({name: [] if field.type == 'many2many' else False})
            except UserError:
                continue
            editable.add(name)
        self.assertEqual(editable, MANUAL_FIELDS)

    def test_manual_skip_is_reopened_by_managers_only(self):
        """Writing the state directly must not replace the manager's Reopen."""
        escrow = self.sync(SN, released=False)
        escrow.with_user(self.accountant).action_mark_manual('Handled outside')
        with self.assertRaises(AccessError):
            escrow.with_user(self.accountant).write({'state': 'ready', 'skip_reason': False})
        with self.assertRaises(AccessError):
            escrow.with_user(self.accountant).action_reopen()
        self.assertEqual((escrow.state, escrow.skip_reason), ('skipped', 'manual'))
        escrow.with_user(self.manager).action_reopen()
        self.assertEqual((escrow.state, escrow.skip_reason), ('pending', False))

    def test_fee_lines_follow_the_escrow(self):
        """Fee lines of an unposted escrow cannot be added, changed or removed."""
        escrow = self.sync(SN, released=False)
        total = escrow.fee_total
        vals = {'escrow_id': escrow.id, 'fee_type': 'other', 'label': 'x', 'amount': 1}
        for user in (self.accountant, self.manager):
            line = escrow.line_ids[0].with_user(user)
            with self.subTest(user=user.login):
                with self.assertRaises(AccessError):
                    line.browse().create(vals)
                for change in ({'amount': 1}, {'account_id': False}, {'label': 'x'}):
                    with self.assertRaises(AccessError):
                        line.write(change)
                with self.assertRaises(AccessError):
                    line.unlink()
        self.assertEqual(escrow.fee_total, total)

    def test_accounting_users_cannot_create_escrows(self):
        """Escrows come from Shopee only, whatever the way the values are given."""
        vals = {'store_id': self.shopee_store.id, 'order_sn': 'FORGED'}
        for user in (self.accountant, self.manager):
            escrows = self.env['omni.shopee.escrow'].with_user(user)
            with self.subTest(user=user.login):
                with self.assertRaises(AccessError):
                    escrows.create(vals)
                with self.assertRaises(AccessError):
                    escrows.with_context(default_escrow_amount=1).create(vals)

    def test_a_forged_grant_is_refused(self):
        """A client can send any JSON value in the context, never the server-side grant."""
        escrow = self.sync(SN, released=False).with_user(self.manager)
        for value in (True, 1, '1', {'x': 1}, [1]):
            forged = escrow.with_context(shopee_escrow_data_write=value)
            with self.subTest(value=value):
                with self.assertRaises(AccessError):
                    forged.write({'escrow_amount': 1})
                with self.assertRaises(AccessError):
                    forged.line_ids[0].write({'amount': 1})

    def test_sync_ignores_context_and_personal_defaults(self):
        """A user who runs the sync cannot slip in figures through default values."""
        operator = new_test_user(
            self.env, login='escrow_guard_operator',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        self._personal_defaults(operator, 'omni.shopee.escrow', {
            'state': 'to_review', 'skip_reason': 'manual', 'difference': 5, 'receivable_at_check': 7,
            'settlement_type': 'payment',
        })
        other_item = self.invoice(self.make_order('OTHER-ORDER', 100)).line_ids[0]
        self._personal_defaults(operator, 'omni.shopee.escrow.line', {'move_line_id': other_item.id})
        store = self.shopee_store.with_user(operator).with_context(
            default_state='to_review', default_difference=9, default_release_time='2026-01-01 00:00:00')
        self.make_order(SN, self.invoice_amount(SN))
        with self.mock_shopee(SN):
            escrow = store._shopee_sync_escrow(SN)  # pylint: disable=protected-access
        self.assertFalse(escrow.env.su)
        self.assertEqual(
            (escrow.state, escrow.skip_reason, escrow.difference, escrow.receivable_at_check,
             escrow.settlement_type, escrow.release_time),
            ('pending', False, 0.0, 0.0, False, False))
        self.assertTrue(escrow.line_ids)
        self.assertFalse(escrow.line_ids.move_line_id)
        with self.assertRaises(AccessError):  # the record the sync returns carries no grant
            escrow.write({'escrow_amount': 1})

    def test_reason_wizard_belongs_to_its_creator(self):
        """Another accounting user cannot read, change or confirm an open reason window."""
        escrow = self.sync(SN, released=False)
        wizard = self.env['omni.shopee.escrow.reason.wizard'].with_user(self.accountant).create({
            'escrow_id': escrow.id, 'action': 'manual', 'reason': 'Handled outside'})
        self.env.flush_all()
        self.env.invalidate_all()
        other = wizard.with_user(self.manager)
        self.assertFalse(other.search([('id', '=', wizard.id)]))
        with self.assertRaises(AccessError):
            other.read(['reason'])
        with self.assertRaises(AccessError):
            other.write({'action': 'cancel'})
        with self.assertRaises(AccessError):
            other.action_confirm()
        with self.assertRaises(AccessError):
            other.unlink()
        self.assertEqual(escrow.state, 'pending')
        wizard.action_confirm()
        self.assertEqual((escrow.state, escrow.skip_reason), ('skipped', 'manual'))
