# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Return data received from Shopee decides credit notes: sales staff cannot enter or change it."""
from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import new_test_user

from .common import ShopeeReturnCase

SYNCED = {
    'omni_shopee_return_sn': 'FORGED-SN',
    'omni_shopee_return_solution': 'REFUND_ONLY',
    'omni_shopee_return_refund_type': 'RRAOC',
    'omni_shopee_reverse_logistics_status': 'LOGISTICS_REQUEST_CANCELED',
    'omni_shopee_refund_amount': 5,
    'omni_shopee_refund_amount_missing': True,
    'omni_shopee_return_quantity_hold': True,
}


@tagged('post_install', '-at_install')
class TestReturnDataGuard(ShopeeReturnCase):
    """Every Shopee return field is written by the synchronization only."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.operator = new_test_user(
            cls.env, login='return_guard_operator',
            groups='omni_core.group_omni_user,sales_team.group_sale_manager,account.group_account_user',
            company_id=cls.company.id, company_ids=[(6, 0, cls.company.ids)])

    def _return(self):
        origin, _invoice = self.make_origin([(100000, 1)], invoice=False)
        returned = self.make_return(origin, {origin.order_line: 1}, confirm=False)
        returned.write({'omni_shopee_return_sn': 'GUARD-1', 'omni_shopee_refund_amount': 100000})
        return returned

    def _personal_defaults(self, values):
        """Save default values as the user, the way any user can from the client."""
        for name, value in values.items():
            self.env['ir.default'].with_user(self.operator).set('sale.order', name, value, user_id=True)
        self.env.flush_all()

    def test_staff_cannot_write_synced_return_data(self):
        """Direct writes are refused, a forged grant included; ordinary edits stay open."""
        returned = self._return()
        before = returned.read(list(SYNCED))
        staff = returned.with_user(self.operator)
        for name, value in SYNCED.items():
            with self.subTest(field=name):
                with self.assertRaises(AccessError):
                    staff.write({name: value})
                with self.assertRaises(AccessError):
                    staff.with_context(shopee_return_data_grant=True).write({name: value})
                with self.assertRaises(AccessError):
                    staff.with_context(**{f'default_{name}': value}).write({'client_order_ref': 'TEST'})
        self.assertEqual(returned.read(list(SYNCED)), before)
        staff.write({'client_order_ref': 'TEST'})
        self.assertEqual(returned.client_order_ref, 'TEST')

    def test_staff_cannot_create_with_synced_return_data(self):
        """Neither values nor context defaults can supply Shopee data on a new order."""
        orders = self.env['sale.order'].with_user(self.operator)
        values = {'partner_id': self.partner.id, 'company_id': self.company.id}
        for name, value in SYNCED.items():
            with self.subTest(field=name):
                with self.assertRaises(AccessError):
                    orders.create({**values, name: value})
                with self.assertRaises(AccessError):
                    orders.with_context(**{f'default_{name}': value}).create(values)

    def test_personal_defaults_are_ignored(self):
        """A saved default never reaches a new order, the refund evidence included."""
        evidence = {'omni_shopee_refund_paid': True, 'omni_shopee_return_status': 'REFUND_PAID',
                    'omni_shopee_paid_amount': 5}
        self._personal_defaults({**SYNCED, **evidence})
        order = self.env['sale.order'].with_user(self.operator).create({
            'partner_id': self.partner.id, 'company_id': self.company.id})
        for name in (*SYNCED, *evidence):
            with self.subTest(field=name):
                self.assertFalse(order[name])

    def test_staff_can_still_enter_a_manual_return(self):
        """A return outside Shopee keeps working by hand."""
        origin, _invoice = self.make_origin([(100000, 1)], deliver=False, invoice=False)
        origin.user_id = self.operator
        returned = self.env['sale.order'].with_user(self.operator).create({
            'omni_is_return': True, 'omni_return_origin_id': origin.id})
        self.assertTrue(returned.omni_is_return)
        self.assertFalse(returned.omni_shopee_return_sn)

    def test_sync_run_by_staff_still_creates_and_updates(self):
        """The synchronization keeps the rights of its user and stores what Shopee sent."""
        origin, _invoice = self.make_origin([(100000, 1)], deliver=False, invoice=False)
        self._create_order_mapping(origin, 'GUARD-ORIGIN')
        self._create_product_mapping(self.product, 'guard-0')
        self._personal_defaults({'omni_shopee_reverse_logistics_status': 'FORGED'})
        store = self.shopee_store.with_user(self.operator)
        detail = {
            'return_sn': 'GUARD-SYNC', 'order_sn': 'GUARD-ORIGIN', 'status': 'PROCESSING',
            'return_solution': 'RETURN_AND_REFUND', 'refund_amount': 100000, 'return_refund_type': 'RRBOC',
            'item': [{'item_id': 'guard', 'model_id': 0, 'amount': 1}],
        }
        returned = store._shopee_process_return('GUARD-SYNC', detail=detail)  # pylint: disable=protected-access
        self.assertFalse(returned.env.su)
        self.assertEqual(
            (returned.omni_shopee_return_sn, returned.omni_shopee_return_refund_type,
             returned.omni_shopee_refund_amount, returned.omni_shopee_reverse_logistics_status),
            ('GUARD-SYNC', 'RRBOC', 100000, False))
        with self.assertRaises(AccessError):  # the record the sync returns carries no grant
            returned.write({'omni_shopee_refund_amount': 1})
        store._shopee_process_return('GUARD-SYNC', detail={  # pylint: disable=protected-access
            **detail, 'refund_amount': 90000, 'reverse_logistics_status': 'LOGISTICS_DELIVERY_DONE'})
        self.assertEqual(
            (returned.omni_shopee_refund_amount, returned.omni_shopee_reverse_logistics_status),
            (90000, 'LOGISTICS_DELIVERY_DONE'))
