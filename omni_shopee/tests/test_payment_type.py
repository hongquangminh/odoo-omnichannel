# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring
"""COD-01: Shopee payment labels are classified as cod / online / unknown, on the parser and on the imported order."""
from odoo.tests.common import BaseCase, TransactionCase

from odoo.addons.omni_shopee.order_parser import ShopeeOrderParser, payment_type_of


def raw_order(order_sn, payment_method='Cash on Delivery', currency='VND'):
    raw = {
        'order_sn': order_sn, 'order_status': 'READY_TO_SHIP', 'create_time': 1700000000, 'update_time': 1700000100,
        'total_amount': 100.0, 'currency': currency,
        'recipient_address': {'name': 'Buyer', 'full_address': 'Addr', 'phone': '0901', 'city': 'Hanoi'},
        'item_list': [{'item_id': 1, 'item_name': 'Item', 'model_sku': 'COD-SKU', 'model_quantity_purchased': 1,
                       'model_discounted_price': 100.0}],
    }
    if payment_method is not None:
        raw['payment_method'] = payment_method
    return raw


class TestPaymentTypeOf(BaseCase):

    def test_cod_labels_ignore_case_and_whitespace(self):
        for label in ('Cash on Delivery', 'COD', 'cod', '  Cash   On Delivery ', 'CASH ON DELIVERY',
                      'Thanh toán khi nhận hàng', 'THANH TOÁN KHI NHẬN HÀNG'):
            with self.subTest(label=label):
                self.assertEqual(payment_type_of(label), 'cod')

    def test_composed_and_decomposed_vietnamese_are_the_same(self):
        import unicodedata  # pylint: disable=import-outside-toplevel
        decomposed = unicodedata.normalize('NFD', 'Thanh toán khi nhận hàng')
        self.assertNotEqual(decomposed, 'Thanh toán khi nhận hàng')
        self.assertEqual(payment_type_of(decomposed), 'cod')

    def test_other_labels_are_online(self):
        for label in ('ShopeePay', 'SPayLater', 'Credit / Debit Card', 'ATM / Internet Banking', 'Bank transfer',
                      'Apple Pay', 'Pay via QR', 'ShopeePay Linked Bank Account', 'Domestic NAPAS Card',
                      'Bank App', 'Payment waived', 'Thanh toán được miễn'):
            with self.subTest(label=label):
                self.assertEqual(payment_type_of(label), 'online')

    def test_empty_and_fallback_labels_are_unknown(self):
        for label in (None, False, '', '   ', 'Shopee', 'shopee', ' SHOPEE '):
            with self.subTest(label=label):
                self.assertEqual(payment_type_of(label), 'unknown')

    def test_a_label_only_containing_cod_is_not_cod(self):
        for label in ('Pre-COD deposit', 'New Mystery Wallet'):
            with self.subTest(label=label):
                result = payment_type_of(label)
                self.assertEqual(result, 'unknown')
                self.assertNotIn(result, ('cod', 'online'))


class TestParserPaymentType(BaseCase):

    def parse(self, **kwargs):
        with self.assertNoLogs('odoo.addons.omni_shopee.order_parser', level='ERROR'):
            return ShopeeOrderParser(raw_order('PT-1', **kwargs), {'currency': 'VND'}).parse()

    def test_cod_keeps_the_raw_label(self):
        data = self.parse(payment_method='Cash on Delivery')
        self.assertEqual((data['payment_method'], data['payment_type']), ('Cash on Delivery', 'cod'))

    def test_online(self):
        data = self.parse(payment_method='ShopeePay')
        self.assertEqual((data['payment_method'], data['payment_type']), ('ShopeePay', 'online'))

    def test_missing_label_falls_back_to_shopee_and_unknown(self):
        with self.assertLogs('odoo.addons.omni_shopee.order_parser', level='WARNING'):
            data = ShopeeOrderParser(raw_order('PT-2', payment_method=None), {'currency': 'VND'}).parse()
        self.assertEqual((data['payment_method'], data['payment_type']), ('Shopee', 'unknown'))

    def test_unrecognised_label_is_unknown_and_logs_order_and_label_only(self):
        with self.assertLogs('odoo.addons.omni_shopee.order_parser', level='WARNING') as logs:
            data = ShopeeOrderParser(
                raw_order('PT-UNK-LABEL', payment_method='New Mystery Wallet'), {'currency': 'VND'}
            ).parse()
        self.assertEqual((data['payment_method'], data['payment_type']), ('New Mystery Wallet', 'unknown'))
        messages = [r.getMessage() for r in logs.records if 'payment_method' in r.getMessage()]
        self.assertEqual(len(messages), 1)
        message = messages[0]
        self.assertIn('PT-UNK-LABEL', message)
        self.assertIn(repr('New Mystery Wallet'), message)
        for buyer_detail in ('Buyer', 'Addr', '0901'):
            self.assertNotIn(buyer_detail, message)


class TestImportedPaymentType(TransactionCase):
    """AC-01, AC-02: the classification reaches the sale order, the raw label stays."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.store = cls.env['omni.store'].create({
            'name': 'Payment type store', 'channel': 'shopee', 'state': 'active', 'shopee_shop_id': 'pt-1'})
        cls.store.fallback_product_id = cls.env['product.product'].create({
            'name': 'Payment type fallback', 'type': 'consu'})

    def imported(self, order_sn, **kwargs):
        raw = raw_order(order_sn, currency=self.store.company_id.currency_id.name, **kwargs)
        record = self.store._omni_create_input_record({'id': order_sn, 'data': raw})
        record.update_required = False
        return self.store._omni_create_order_from_input(record)

    def test_cod_order(self):
        for label in ('Cash on Delivery', 'COD'):
            with self.subTest(label=label):
                order = self.imported(f'PT-COD-{label}', payment_method=label)
                self.assertEqual((order.omni_payment_type, order.omni_payment_method), ('cod', label))

    def test_online_order(self):
        for label in ('ShopeePay', 'Credit / Debit Card'):
            with self.subTest(label=label):
                order = self.imported(f'PT-ON-{label}', payment_method=label)
                self.assertEqual((order.omni_payment_type, order.omni_payment_method), ('online', label))

    def test_missing_label_is_unknown_not_unclassified(self):
        with self.assertLogs('odoo.addons.omni_shopee.order_parser', level='WARNING'):
            order = self.imported('PT-UNK', payment_method=None)
        self.assertEqual(order.omni_payment_method, 'Shopee')
        self.assertEqual(order.omni_payment_type, 'unknown')
        # AC-SA1: "unknown" is explicit, an order outside the import has no classification at all
        plain = self.env['sale.order'].create({'partner_id': self.env.user.partner_id.id})
        self.assertIs(plain.omni_payment_type, False)
