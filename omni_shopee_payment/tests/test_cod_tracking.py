# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long,c-extension-no-member
"""COD-01: where the cash on delivery of an order stands (AC-03, AC-04, AC-05)."""
from lxml import etree

from .common import ShopeePaymentCase

SN = '26092879W52MN8'


class TestCodTracking(ShopeePaymentCase):

    def cod_order(self, order_sn=SN, payment_type='cod'):
        order = self.make_order(order_sn, self.invoice_amount(order_sn) if order_sn == SN else 1000)
        order.omni_payment_type = payment_type
        return order

    def test_cod_order_waits_for_release(self):  # AC-03
        order = self.cod_order()
        self.assertEqual(order.omni_cod_status, 'waiting_release')

    def test_non_cod_orders_have_no_status(self):  # AC-03
        for payment_type in ('online', 'unknown', False):
            with self.subTest(payment_type=payment_type):
                order = self.cod_order(order_sn=f'NOCOD-{payment_type}', payment_type=payment_type)
                self.assertFalse(order.omni_cod_status)

    def test_status_follows_the_order_state(self):  # AC-03
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'company_id': self.company.id, 'omni_store_id': self.shopee_store.id,
            'omni_payment_type': 'cod'})
        self.assertFalse(order.omni_cod_status, 'a quotation has no cash to wait for')
        order.order_line = [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 10})]
        order.action_confirm()
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        order._action_cancel()
        self.assertEqual(order.omni_cod_status, 'cancelled')

    def test_released_once_the_escrow_is_settled(self):  # AC-05
        order = self.cod_order()
        self.invoice(order)
        escrow = self.sync(SN)
        self.assertEqual(escrow.state, 'posted')
        self.assertEqual(order.omni_cod_status, 'released')
        self.assertEqual((escrow.omni_payment_type, escrow.omni_cod_status), ('cod', 'released'))

    def test_pending_escrow_keeps_waiting(self):  # AC-05
        order = self.cod_order()
        self.invoice(order)
        escrow = self.sync(SN, released=False)
        self.assertNotEqual(escrow.state, 'posted')
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        self.assertEqual(escrow.omni_cod_status, 'waiting_release')
        self.assertEqual(
            self.env['omni.shopee.escrow'].search([
                ('omni_cod_status', '=', 'waiting_release'), ('id', '=', escrow.id)]),
            escrow)

    def test_cancelled_settlement_returns_to_waiting(self):  # AC-05
        order = self.cod_order()
        self.invoice(order)
        escrow = self.sync(SN)
        escrow.with_user(self.manager).action_cancel_settlement('wrong figures')
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        escrow.with_user(self.accountant).action_retry()
        self.assertEqual(order.omni_cod_status, 'released')

    def test_escrow_linked_after_the_fact(self):  # AC-03
        """The escrow arrives before the order is mapped: it settles when the order shows up."""
        self.sync(SN)
        self.assertFalse(self.escrow(SN).order_id)
        order = self.cod_order()
        self.invoice(order)
        escrow = self.sync(SN)
        self.assertEqual(escrow.order_id, order)
        self.assertEqual(escrow.state, 'posted')
        self.assertEqual(order.omni_cod_status, 'released')
        self.assertEqual(escrow.omni_payment_type, 'cod')

    def test_status_written_without_write_access_to_sales(self):  # AC-03
        order = self.cod_order()
        self.invoice(order)
        escrow = self.sync(SN, released=False)
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        # the settlement is written as the accountant: the status moves without relying on his rights on orders
        self.sync(SN)
        self.assertEqual(escrow.with_user(self.accountant).state, 'posted')
        self.assertEqual(order.omni_cod_status, 'released')

    def test_set_status_is_public_and_only_for_cod(self):  # AC-SA2
        cod = self.cod_order()
        online = self.cod_order(order_sn='ONLINE-1', payment_type='online')
        result = (cod | online)._omni_set_cod_status('failed_loss', reason='Failed delivery')
        self.assertEqual(result, cod)
        self.assertEqual(cod.omni_cod_status, 'failed_loss')
        self.assertFalse(online.omni_cod_status)
        self.assertIn('Failed delivery', cod.message_ids.mapped('body')[0])
        with self.assertRaises(ValueError):
            cod._omni_set_cod_status('bogus')

    def test_failed_loss_is_not_undone_by_events(self):  # AC-06
        order = self.cod_order()
        order._omni_set_cod_status('failed_loss')
        self.invoice(order)
        self.sync(SN)
        self.assertEqual(order.omni_cod_status, 'failed_loss')

    def test_reclassifying_updates_the_status(self):  # AC-03
        order = self.cod_order(payment_type='online')
        self.assertFalse(order.omni_cod_status)
        order.omni_payment_type = 'cod'
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        order.omni_payment_type = 'online'
        self.assertFalse(order.omni_cod_status)

    def test_copy_does_not_carry_payment_data(self):
        order = self.cod_order()
        copy = order.copy()
        self.assertFalse(copy.omni_cod_status)
        self.assertFalse(copy.omni_payment_type)

    def test_views_filters_and_grouping(self):  # AC-04
        order = self.cod_order()
        waiting = self.cod_order(order_sn='COD-WAIT-2')
        waiting._omni_set_cod_status('failed_loss')
        online = self.cod_order(order_sn='ONLINE-2', payment_type='online')
        sale_order = self.env['sale.order'].with_user(self.manager)
        domain = [('id', 'in', (order | waiting | online).ids)]
        self.assertEqual(sale_order.search(domain + [('omni_payment_type', '=', 'cod')]), order | waiting)
        self.assertEqual(sale_order.search(domain + [('omni_cod_status', '=', 'waiting_release')]), order)
        self.assertEqual(sale_order.search(domain + [('omni_cod_status', '=', 'failed_loss')]), waiting)
        groups = dict(sale_order._read_group(domain, ['omni_cod_status'], ['__count']))
        self.assertEqual(groups, {'waiting_release': 1, 'failed_loss': 1, False: 1})
        views = sale_order.get_views([(False, 'list'), (False, 'form')])['views']
        for view_type in ('list', 'form'):
            names = set(etree.fromstring(views[view_type]['arch']).xpath('//field/@name'))
            self.assertTrue({'omni_payment_type', 'omni_cod_status'} <= names, view_type)
        search = etree.fromstring(sale_order.get_views([(False, 'search')])['views']['search']['arch'])
        for filter_name in ('omni_payment_cod', 'omni_payment_online', 'omni_cod_waiting', 'omni_cod_failed'):
            self.assertTrue(search.xpath(f'//filter[@name="{filter_name}"]'), filter_name)
        for group_name in ('omni_group_payment_type', 'omni_group_cod_status'):
            self.assertTrue(search.xpath(f'//filter[@name="{group_name}"]'), group_name)

    def test_escrow_views_for_an_accountant(self):  # AC-04
        order = self.cod_order()
        self.invoice(order)
        escrow = self.sync(SN, released=False)
        escrows = self.env['omni.shopee.escrow'].with_user(self.accountant)
        self.assertEqual(escrows.search([('id', '=', escrow.id), ('omni_payment_type', '=', 'cod')]), escrow)
        views = escrows.get_views([(False, 'list'), (False, 'form'), (False, 'search')])['views']
        for view_type in ('list', 'form'):
            names = set(etree.fromstring(views[view_type]['arch']).xpath('//field/@name'))
            self.assertTrue({'omni_payment_type', 'omni_cod_status'} <= names, view_type)
        search = etree.fromstring(views['search']['arch'])
        for filter_name in ('omni_payment_cod', 'omni_payment_online', 'omni_cod_waiting', 'group_payment_type'):
            self.assertTrue(search.xpath(f'//filter[@name="{filter_name}"]'), filter_name)
        self.assertEqual(escrow.with_user(self.accountant).read(['omni_cod_status'])[0]['omni_cod_status'],
                         'waiting_release')
