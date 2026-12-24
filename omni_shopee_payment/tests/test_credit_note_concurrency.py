# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,import-error,no-name-in-module
"""Real row contention: removing NOWAIT or its second blocker creates duplicate refunds."""
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user
from odoo.exceptions import AccessError
from odoo.tools import mute_logger

from .common import ShopeePaymentCase
from .test_escrow_concurrency import TestEscrowConcurrency as EscrowFixture


@tagged('post_install', '-at_install')
class TestCreditNoteConcurrency(TransactionCase):
    """Reuse the committed accounting fixture and clean our extra return/refund first."""

    cursor_env = EscrowFixture.cursor_env
    committed_escrow = EscrowFixture.committed_escrow

    @mute_logger('odoo.sql_db')
    def test_two_triggers_create_one_credit_note(self):
        """Both callers enter the real creation method while the first holds the order row."""
        with self.committed_escrow() as escrow_id:
            with self.cursor_env() as env:
                escrow = env['omni.shopee.escrow'].browse(escrow_id)
                origin = escrow.order_id
                origin.action_confirm()
                origin.order_line.qty_delivered = 1
                origin.invoice_ids.journal_id.default_account_id = origin.invoice_ids.invoice_line_ids.account_id
                returned = env['sale.order'].create({
                    'omni_is_return': True, 'omni_return_origin_id': origin.id,
                    'omni_shopee_return_sn': 'S2-CN-CONCURRENT',
                    'order_line': [(0, 0, {
                        'product_id': origin.order_line.product_id.id,
                        'omni_origin_line_id': origin.order_line.id, 'product_uom_qty': -1,
                        'price_unit': 100, 'tax_ids': [(5, 0, 0)],
                    })],
                })
                returned._shopee_set_return_status('REFUND_PAID', 100)
                returned.action_confirm()
                return_id = returned.id
                env.cr.commit()
            try:
                with self.cursor_env() as env_a, self.cursor_env() as env_b:
                    first = env_a['sale.order'].browse(return_id)
                    second = env_b['sale.order'].browse(return_id)
                    refund = first._shopee_create_return_credit_note()
                    self.assertEqual((refund.move_type, refund.state, refund.amount_total),
                                     ('out_refund', 'posted', 100))
                    self.assertFalse(second._shopee_create_return_credit_note())
                    self.assertFalse(second.activity_ids)
                    env_a.cr.commit()
                with self.cursor_env() as env:
                    returned = env['sale.order'].browse(return_id)
                    self.assertFalse(returned._shopee_create_return_credit_note())
                    refunds = returned.invoice_ids.filtered(lambda move: move.move_type == 'out_refund')
                    self.assertEqual(len(refunds), 1)
                    self.assertEqual(refunds.state, 'posted')
            finally:
                with self.cursor_env() as env:
                    returned = env['sale.order'].browse(return_id)
                    refunds = returned.invoice_ids
                    refunds.button_draft()
                    refunds.unlink()
                    returned._action_cancel()
                    returned.omni_return_origin_id._action_cancel()
                    returned.unlink()
                    env.cr.commit()

    @mute_logger('odoo.sql_db', 'odoo.addons.omni_shopee_payment.models.account_move',
                 'odoo.addons.omni_shopee_payment.models.omni_store_payment')
    def test_return_sync_survives_busy_escrow(self):
        """F2: NOWAIT contention during return sync must not roll back the return or its credit note."""
        with self.committed_escrow() as escrow_id:
            return_id = None
            try:
                with self.cursor_env() as env_a, self.cursor_env() as env_b:
                    env_a['omni.shopee.escrow'].browse(escrow_id)._lock_row()
                    escrow = env_b['omni.shopee.escrow'].browse(escrow_id)
                    origin = escrow.order_id
                    origin._omni_create_mapping(origin.omni_store_id, escrow.order_sn)
                    origin.action_confirm()
                    origin.order_line.qty_delivered = 1
                    origin.invoice_ids.journal_id.default_account_id = origin.invoice_ids.invoice_line_ids.account_id
                    returned = env_b['sale.order'].create({
                        'omni_is_return': True, 'omni_return_origin_id': origin.id,
                        'omni_shopee_return_sn': 'S2-F2-BUSY',
                        'order_line': [(0, 0, {
                            'product_id': origin.order_line.product_id.id,
                            'omni_origin_line_id': origin.order_line.id, 'product_uom_qty': -1,
                            'price_unit': 100, 'tax_ids': [(5, 0, 0)],
                        })],
                    })
                    returned._shopee_set_return_status('ACCEPTED')
                    returned.action_confirm()
                    origin.omni_store_id._shopee_update_return_order(
                        returned, {'order_sn': escrow.order_sn}, 'REFUND_PAID', 'RETURN_AND_REFUND', 100)
                    return_id = returned.id
                    env_b.cr.commit()
                with self.cursor_env() as env:
                    returned = env['sale.order'].browse(return_id)
                    self.assertEqual((returned.state, returned.omni_shopee_return_status), ('sale', 'REFUND_PAID'))
                    self.assertTrue(returned.omni_shopee_refund_paid)
                    self.assertEqual((returned.invoice_ids.move_type, returned.invoice_ids.state,
                                      returned.invoice_ids.amount_total), ('out_refund', 'posted', 100))
                    self.assertEqual(env['omni.shopee.escrow'].browse(escrow_id).state, 'ready')
            finally:
                if return_id:
                    with self.cursor_env() as env:
                        returned = env['sale.order'].browse(return_id)
                        returned.invoice_ids.button_draft()
                        returned.invoice_ids.unlink()
                        returned._action_cancel()
                        returned.omni_return_origin_id._action_cancel()
                        returned.unlink()
                        env.cr.commit()


class TestCreditNoteCaller(ShopeePaymentCase):
    """Credit-note records returned to accounting callers retain their original permissions."""

    def test_credit_note_returns_callers_environment(self):
        """Odoo creates invoices under sudo internally; that environment must not escape this method."""
        origin = self.make_order('CN-CALLER', 100000)
        self.invoice(origin)
        returned = self.make_return(origin, 'CN-CALLER-RETURN').with_user(self.accountant)
        refund = returned._shopee_create_return_credit_note()
        self.assertEqual((refund.move_type, refund.state, refund.amount_total), ('out_refund', 'posted', 100000))
        self.assertEqual((refund.env.uid, refund.env.su), (self.accountant.id, False))

    def test_manual_credit_note_requires_accounting_access(self):
        """A salesperson with write access cannot bypass the accounting-only button via RPC."""
        origin = self.make_order('CN-MANUAL-ACCESS', 100000)
        self.invoice(origin)
        returned = self.make_return(origin, 'CN-MANUAL-ACCESS-RETURN')
        seller = new_test_user(self.env, login='cn_seller', groups='sales_team.group_sale_salesman',
                               company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        (origin | returned).user_id = seller
        origin.invoice_ids.invoice_user_id = seller
        returned.with_user(seller).check_access('write')
        with self.assertRaises(AccessError):
            returned.with_user(seller).action_shopee_create_credit_note()
        self.assertFalse(returned.invoice_ids)
        result = returned.with_user(self.accountant).action_shopee_create_credit_note()
        refund = self.env['account.move'].browse(result['res_id'])
        self.assertEqual((refund.move_type, refund.state, refund.amount_total), ('out_refund', 'posted', 100000))
