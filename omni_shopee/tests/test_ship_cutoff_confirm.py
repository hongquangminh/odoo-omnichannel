# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from odoo.exceptions import AccessError, UserError
from odoo.tests.common import new_test_user

from .ship_cutoff_common import ShipCutoffCase


class TestShipCutoffConfirm(ShipCutoffCase):

    def setUp(self):
        super().setUp()
        self.accountant = new_test_user(self.env, login='kt_confirm',
                                        groups='base.group_user,account.group_account_user')

    def messages(self, row, needle):
        return self.env['mail.message'].search([
            ('model', '=', row._name), ('res_id', '=', row.id), ('body', 'ilike', needle)])

    def test_confirm_batch(self):
        rows = (self.make_row('C1', 'auto_legacy') | self.make_row('C2', 'pending_review', 'unknown_ship_time'))
        rows.with_user(self.accountant)._shopee_confirm_legacy('PXK-2026-1130-01')
        self.assertRecordValues(rows, [
            {'state': 'confirmed_legacy', 'legacy_confirmed_by': self.accountant.id,
             'legacy_evidence': 'PXK-2026-1130-01'}] * 2)
        self.assertTrue(all(rows.mapped('legacy_confirmed_at')))
        for row in rows:
            message = self.messages(row, 'PXK-2026-1130-01')
            self.assertTrue(message)
            self.assertEqual(message.author_id, self.accountant.partner_id)

    def test_confirm_needs_evidence_and_an_accountant(self):
        row = self.make_row('C3', 'auto_legacy')
        with self.assertRaises(UserError):
            row.with_user(self.accountant)._shopee_confirm_legacy('   ')
        sales = new_test_user(self.env, login='sales_confirm',
                              groups='base.group_user,sales_team.group_sale_salesman')
        with self.assertRaises(AccessError):
            row.with_user(sales)._shopee_confirm_legacy('PXK')
        self.assertEqual(row.state, 'auto_legacy')

    def test_confirm_refused_on_import_requested(self):
        row = self.make_row('C4', 'import_requested')
        with self.assertRaises(UserError):
            row.with_user(self.accountant)._shopee_confirm_legacy('PXK')

    def test_confirmed_auto_row_survives_a_later_pickup_change(self):
        self.integration._omni_filter_received_orders([self.order('C5', 'SHIPPED', pickup=self.before)])
        row = self.row('C5')
        self.assertEqual(row.state, 'auto_legacy')
        row.with_user(self.accountant)._shopee_confirm_legacy('PXK-C5')
        kept = self.integration._omni_filter_received_orders([self.order('C5', 'SHIPPED', pickup=self.after)])
        self.assertEqual(kept, [])
        self.assertEqual(row.state, 'confirmed_legacy')
        self.assertFalse(self.input_file('C5'))

    def test_unconfirm_reopens_and_the_filter_decides_again(self):
        row = self.make_row('C6', 'auto_legacy')
        row.with_user(self.accountant)._shopee_confirm_legacy('PXK-C6')
        with self.assertRaises(UserError):
            (row | self.make_row('C7', 'auto_legacy')).with_user(self.accountant)._shopee_unconfirm_legacy('x')
        row.with_user(self.accountant)._shopee_unconfirm_legacy('Nhầm chứng từ')
        self.assertRecordValues(row, [{'state': 'pending_review', 'legacy_confirmed_by': False,
                                       'legacy_confirmed_at': False, 'legacy_evidence': False}])
        self.assertTrue(self.messages(row, 'Nhầm chứng từ'))
        self.integration._omni_filter_received_orders([self.order('C6', 'SHIPPED', pickup=self.before)])
        self.assertEqual(row.state, 'auto_legacy')

    def test_wizard(self):
        rows = self.make_row('W1', 'auto_legacy') | self.make_row('W2', 'pending_review')
        action = rows.with_user(self.accountant).action_open_confirm_wizard()
        self.assertEqual(action['res_model'], 'omni.shopee.order.skipped.confirm')
        wizard = self.env['omni.shopee.order.skipped.confirm'].with_user(self.accountant).with_context(
            **action['context']
        ).create({'note': 'PXK-W'})
        self.assertEqual(wizard.skipped_ids, rows)
        self.assertEqual(wizard.mode, 'confirm')
        wizard.action_apply()
        self.assertEqual(set(rows.mapped('state')), {'confirmed_legacy'})
        action = rows.with_user(self.accountant).action_open_unconfirm_wizard()
        self.env['omni.shopee.order.skipped.confirm'].with_user(self.accountant).with_context(
            **action['context']
        ).create({'note': 'Huỷ'}).action_apply()
        self.assertEqual(set(rows.mapped('state')), {'pending_review'})
