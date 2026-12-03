# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long
"""COD-01: omni_cod_status is written by the order's and the wallet's events only (AC-SA2)."""
import json

from odoo.exceptions import UserError
from odoo.fields import Command
from odoo.tests.common import new_test_user

from ..const import COD_STATUS_KEY, _COD_STATUS_GRANT
from .common import ShopeePaymentCase
from .test_cod_tracking import SN


class TestCodStatusGuard(ShopeePaymentCase):

    def cod_order(self, order_sn=SN, payment_type='cod'):
        order = self.make_order(order_sn, self.invoice_amount(order_sn) if order_sn == SN else 1000)
        order.omni_payment_type = payment_type
        return order

    def salesman(self):
        return new_test_user(
            self.env, login='cod_guard_salesman', groups='sales_team.group_sale_salesman_all_leads',
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)])

    def test_status_cannot_be_written_by_a_user_who_can_edit_the_order(self):  # AC-SA2
        order = self.cod_order()
        user = self.salesman()
        self.assertTrue(order.with_user(user).has_access('write'))
        with self.assertRaises(UserError):
            order.with_user(user).write({'omni_cod_status': 'released'})
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        with self.assertRaises(UserError):
            order.with_user(user).write({'omni_cod_status': False})
        with self.assertRaises(UserError):  # not even together with a legitimate change
            order.with_user(user).write({'note': 'x', 'omni_cod_status': 'failed_loss'})
        self.assertEqual(order.omni_cod_status, 'waiting_release')

    def test_status_is_refused_even_for_superuser_without_the_grant(self):  # AC-SA2
        order = self.cod_order()
        with self.assertRaises(UserError):
            order.sudo().write({'omni_cod_status': 'released'})
        with self.assertRaises(UserError):
            order.sudo().with_context(tracking_disable=True).write({'omni_cod_status': 'released'})
        self.assertEqual(order.omni_cod_status, 'waiting_release')

    def test_a_forged_context_does_not_grant_the_write(self):  # AC-SA2
        order = self.cod_order()
        user = self.salesman()
        # the grant is an object no JSON context can carry
        with self.assertRaises(TypeError):
            json.dumps({COD_STATUS_KEY: _COD_STATUS_GRANT})
        for forged in (True, 1, 'omni_cod_status_write', json.loads(json.dumps({COD_STATUS_KEY: True})), object()):
            with self.subTest(forged=repr(forged)):
                with self.assertRaises(UserError):
                    order.with_user(user).with_context(**{COD_STATUS_KEY: forged}).write(
                        {'omni_cod_status': 'released'})
                with self.assertRaises(UserError):  # a superuser environment is still not enough
                    order.sudo().with_context(**{COD_STATUS_KEY: forged}).write({'omni_cod_status': 'released'})
        # the real object without a superuser environment is no grant either
        with self.assertRaises(UserError):
            order.with_user(user).with_context(**{COD_STATUS_KEY: _COD_STATUS_GRANT}).write(
                {'omni_cod_status': 'released'})
        self.assertEqual(order.omni_cod_status, 'waiting_release')

    def test_status_cannot_be_set_when_creating_an_order(self):  # AC-SA2
        user = self.salesman()
        vals = {'partner_id': self.partner.id, 'company_id': self.company.id, 'omni_payment_type': 'cod',
                'omni_cod_status': 'released'}
        with self.assertRaises(UserError):
            self.env['sale.order'].with_user(user).create(vals)
        with self.assertRaises(UserError):
            self.env['sale.order'].with_user(user).create([{**vals, 'omni_cod_status': False}])
        del vals['omni_cod_status']
        with self.assertRaises(UserError):  # nor through a default of the context
            self.env['sale.order'].with_user(user).with_context(default_omni_cod_status='released').create(vals)
        order = self.env['sale.order'].with_user(user).create(vals)  # the same order is fine without it
        self.assertFalse(order.omni_cod_status)

    def test_status_of_an_escrow_cannot_be_written(self):  # AC-SA2
        order = self.cod_order()
        self.invoice(order)
        escrow = self.sync(SN, released=False)
        for name, value in (('omni_cod_status', 'released'), ('omni_payment_type', 'online')):
            with self.subTest(field=name):
                with self.assertRaises(UserError):
                    escrow.write({name: value})
                with self.assertRaises(UserError):
                    escrow.sudo().write({name: value})
        with self.assertRaises(UserError):
            escrow.with_context(default_omni_cod_status='released').copy()
        self.assertEqual((escrow.omni_payment_type, escrow.omni_cod_status), ('cod', 'waiting_release'))

    def test_internal_paths_still_write_the_status(self):  # AC-SA2
        order = self.cod_order()
        user = self.salesman()
        # events run for a user who may edit the order but is not entitled to set the status
        online = self.cod_order(order_sn='GUARD-ONLINE', payment_type='online')
        online.with_user(user).write({'omni_payment_type': 'cod'})
        self.assertEqual(online.omni_cod_status, 'waiting_release')
        order.with_user(user)._action_cancel()
        self.assertEqual(order.omni_cod_status, 'cancelled')
        # the public method and the internal environment
        order._omni_set_cod_status('failed_loss')
        self.assertEqual(order.omni_cod_status, 'failed_loss')
        order.with_user(user)._omni_set_cod_status('waiting_release')
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        order._omni_cod_status_internal().write({'omni_cod_status': 'released'})
        self.assertEqual(order.omni_cod_status, 'released')
