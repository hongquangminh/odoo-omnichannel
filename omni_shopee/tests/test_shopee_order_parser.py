# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
import copy
from odoo.exceptions import ValidationError
from odoo.tests.common import BaseCase

from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.order_parser import ShopeeOrderParser, get_streets_from_full_address


class TestShopeeOrderParser(BaseCase):

    def setUp(self):
        super().setUp()
        self.settings = {'currency': 'VND'}
        self.sample_order = {
            'order_sn': '230917TEST001',
            'order_status': 'READY_TO_SHIP',
            'create_time': 1726567200,  # 2024-09-17 10:00:00 UTC
            'update_time': 1726568000,
            'total_amount': 440000.0,
            'currency': 'VND',
            'payment_method': 'Cash on Delivery',
            'buyer_user_id': 12345678,
            'buyer_username': 'test_buyer_shopee',
            'recipient_address': {
                'name': 'Nguyen Van A',
                'phone': '0901234567',
                'region': 'VN',
                'state': 'Thành phố Hồ Chí Minh',
                'city': 'Quận 1',
                'zipcode': '700000',
                'full_address': 'Số 123 Đường Lê Lợi, Phường Bến Nghé, Quận 1, Thành phố Hồ Chí Minh',
            },
            'item_list': [
                {
                    'item_id': 999111,
                    'item_name': 'Mũ bảo hiểm xe đạp cao cấp',
                    'item_sku': 'HELMET-01',
                    'model_id': 0,
                    'model_name': '',
                    'model_sku': '',
                    'model_quantity_purchased': 2,
                    'model_original_price': 200000.0,
                    'model_discounted_price': 180000.0,
                },
                {
                    'item_id': 999222,
                    'item_name': 'Găng tay xe đạp thể thao',
                    'item_sku': 'GLOVE-BASE',
                    'model_id': 888111,
                    'model_name': 'Size L - Đen',
                    'model_sku': 'GLOVE-L-BLK',
                    'model_quantity_purchased': 1,
                    'model_original_price': 90000.0,
                    'model_discounted_price': 90000.0,
                },
            ],
            'shipping_carrier': 'Shopee Xpress',
            'estimated_shipping_fee': 30000.0,
            'actual_shipping_fee': 30000.0,
            'actual_shipping_fee_confirmed': True,
            'order_income': {
                'buyer_paid_shipping_fee': 20000.0,
                'voucher_from_seller': 15000.0,
                'voucher_from_shopee': 10000.0,
                'coins': 5000.0,
            },
        }

    def test_address_splitting(self):
        addr = self.sample_order['recipient_address']
        street, _street2 = get_streets_from_full_address(addr)
        self.assertTrue(street)
        self.assertNotIn('Quận 1', street)
        self.assertNotIn('Thành phố Hồ Chí Minh', street)
        self.assertIn('Số 123 Đường Lê Lợi', street)

    def test_address_splitting_none(self):
        street, street2 = get_streets_from_full_address(None)
        self.assertEqual(street, '')
        self.assertFalse(street2)

    def test_parse_rejects_nonpositive_quantity(self):
        for qty in (0, -1):
            self.sample_order['item_list'][0]['model_quantity_purchased'] = qty
            with self.subTest(qty=qty), self.assertRaises(ValidationError):
                ShopeeOrderParser(self.sample_order, self.settings).parse()

    def test_invalid_numeric_inputs_are_not_order_values(self):
        item = self.sample_order['item_list'][0]
        for value in (True, 'NaN', 'Infinity', 'not-a-price', 10 ** 400):
            item['model_quantity_purchased'] = value
            with self.subTest(quantity=value), self.assertRaises(ValidationError):
                ShopeeOrderParser(self.sample_order, self.settings).parse()
            item['model_quantity_purchased'] = 2
            for fields, key in ((item, 'model_original_price'), (self.sample_order, 'total_amount')):
                original = fields[key]
                fields[key] = value
                with self.subTest(field=key, value=value):
                    with self.assertRaises(ValueError) as error:
                        ShopeeOrderParser(self.sample_order, self.settings).parse()
                    self.assertNotIn(str(value), str(error.exception))
                fields[key] = original

    def test_parse_defaults_absent_quantity(self):
        item = self.sample_order['item_list'][0]
        del item['model_quantity_purchased']
        for fields in ({}, {'model_quantity_purchased': None}):
            item.update(fields)
            with self.subTest(fields=fields):
                line = ShopeeOrderParser(self.sample_order, self.settings).parse()['lines'][0]
                self.assertEqual(line['qty'], 1.0)

    def test_parse_header_and_mandatory_keys(self):
        parser = ShopeeOrderParser(self.sample_order, self.settings)
        data = parser.parse()

        self.assertEqual(data['id'], '230917TEST001')
        self.assertEqual(data['ref'], '230917TEST001')
        self.assertEqual(data['amount_total'], 455000.0)  # buyer paid 440000 + Shopee voucher 10000 + coins 5000
        self.assertEqual(data['currency'], 'VND')
        self.assertEqual(data['payment_method'], 'Cash on Delivery')
        self.assertEqual(data['payment_methods'], ['Cash on Delivery'])
        self.assertEqual(data['status'], 'READY_TO_SHIP')
        self.assertEqual(data['status_time'], '2024-09-17 10:13:20')
        self.assertFalse(data['is_cancelled'])

    def test_amount_total_adds_back_shopee_funded_subsidies(self):
        """The lines keep Shopee vouchers and coins as revenue; the total the order-total correction
        compares them with must too, or it books the subsidy back as a negative difference line."""
        order = copy.deepcopy(self.sample_order)
        order['total_amount'] = 656557.0
        order['order_income'] = {'voucher_from_seller': 0.0, 'voucher_from_shopee': 115863.0, 'coins': 300.0}
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['amount_total'], 772720.0)

    def test_amount_total_adds_back_payment_promotion_once(self):
        """Order 261001FPN7TNV8: a bank promotion lowers what the buyer pays, the seller still gets it in
        the escrow. Shopee reports it in both payment_promotion and credit_card_promotion: counted once."""
        order = copy.deepcopy(self.sample_order)
        order['total_amount'] = 847060.0
        order['order_income'] = {'voucher_from_seller': 80000.0, 'voucher_from_shopee': 268440.0,
                                 'payment_promotion': 3000.0, 'credit_card_promotion': 3000.0}
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['amount_total'], 1118500.0)

    def test_amount_total_adds_back_external_party_voucher(self):
        """Order 2609263E979KM2: a third-party voucher is paid back to the seller like a Shopee voucher."""
        order = copy.deepcopy(self.sample_order)
        order['total_amount'] = 847060.0
        order['order_income'] = {'voucher_from_seller': 80000.0, 'voucher_from_external_party': 50000.0}
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['amount_total'], 897060.0)

    def test_amount_total_takes_off_shopeevip_fee(self):
        """ShopeeVIP is a fee the buyer pays with the order to Shopee, not to the seller."""
        order = copy.deepcopy(self.sample_order)
        order['total_amount'] = 351350.0
        order['order_income'] = {'voucher_from_shopee': 146650.0}
        order['buyer_payment_info'] = {'shopeevip_subtotal': 79000.0}
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['amount_total'], 419000.0)

    def test_amount_total_with_every_adjustment_matches_lines(self):
        """Order 26092797HYU2C9: the lines hold 3 732 000; the buyer paid 3 487 726 because of ShopeeVIP
        (charge 19 000), a Shopee voucher (120 000), coins (45 274) and a card promotion (98 000)."""
        order = copy.deepcopy(self.sample_order)
        order['total_amount'] = 3487726.0
        order['order_income'] = {
            'voucher_from_seller': 0.0,
            'voucher_from_shopee': 120000.0,
            'coins': 45274.0,
            'credit_card_promotion': 98000.0,
            'buyer_paid_shipping_fee': 0.0,
        }
        order['buyer_payment_info'] = {'shopeevip_subtotal': 19000.0}
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['amount_total'], 3732000.0)

    def test_amount_total_uses_credit_card_promotion_alone(self):
        order = copy.deepcopy(self.sample_order)
        order['total_amount'] = 100000.0
        order['order_income'] = {'credit_card_promotion': 12000.0}
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['amount_total'], 112000.0)

    def test_amount_total_takes_off_product_insurance(self):
        """Buyer pays an insurance premium with the order to a third party; the seller never gets it."""
        order = copy.deepcopy(self.sample_order)
        order['total_amount'] = 425109.0
        order['item_list'] = [dict(order['item_list'][1], model_original_price=489000.0,
                                   model_discounted_price=488500.0)]
        order['order_income'] = {'voucher_from_shopee': 68390.0, 'buyer_paid_shipping_fee': 0.0}
        order['buyer_payment_info'] = {'insurance_premium': 4999.0}
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['amount_total'], 488500.0)

    def test_returned_order_reads_amounts_from_buyer_payment_info(self):
        """On a return Shopee wipes order_income; buyer_payment_info still holds the voucher and coins."""
        order = copy.deepcopy(self.sample_order)
        order['total_amount'] = 200000.0
        order['order_income'] = {'seller_return_refund': 250000.0}  # marks as returned
        order['buyer_payment_info'] = {'shopee_voucher': -30000.0, 'shopee_coins_redeemed': -5000.0,
                                       'credit_card_promotion': -10000.0, 'seller_voucher': -20000.0,
                                       'shipping_fee': 25000.0}
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['amount_total'], 245000.0)  # 200000 + 30000 + 5000 + 10000
        self.assertEqual(data['delivery']['amount'], 25000.0)
        self.assertEqual(data['discounts'][0]['amount'], 20000.0)

    def test_order_not_returned_keeps_the_escrow_income(self):
        order = copy.deepcopy(self.sample_order)
        order['order_income'] = {'voucher_from_seller': 15000.0, 'voucher_from_shopee': 10000.0, 'coins': 5000.0}
        order['buyer_payment_info'] = {'seller_voucher': -999.0}  # ignored when not returned
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['discounts'][0]['amount'], 15000.0)

    def test_bundle_deal_item_takes_its_price_from_the_escrow(self):
        order = copy.deepcopy(self.sample_order)
        order['item_list'] = [{
            'item_id': 1001, 'model_id': 2001, 'item_name': 'Bundle A',
            'model_quantity_purchased': 2, 'model_original_price': 100000.0,
            'model_discounted_price': 0, 'promotion_type': 'bundle_deal', 'promotion_id': 777,
        }]
        order['order_income'] = {'items': [{
            'item_id': 1001, 'model_id': 2001, 'activity_id': 777, 'discounted_price': 150000.0,
        }]}
        data = ShopeeOrderParser(order, self.settings).parse()
        line = data['lines'][0]
        self.assertEqual(line['price_unit'], 100000.0)
        self.assertEqual(line['discount_amount'], 50000.0)

    def test_bundle_deal_matches_the_escrow_item_of_its_promotion(self):
        order = copy.deepcopy(self.sample_order)
        order['item_list'] = [
            {'item_id': 1001, 'model_id': 0, 'item_name': 'Item', 'model_quantity_purchased': 1,
             'model_original_price': 100000.0, 'model_discounted_price': 0,
             'promotion_type': 'bundle_deal', 'promotion_id': 10},
            {'item_id': 1001, 'model_id': 0, 'item_name': 'Item', 'model_quantity_purchased': 1,
             'model_original_price': 100000.0, 'model_discounted_price': 0,
             'promotion_type': 'bundle_deal', 'promotion_id': 20},
        ]
        order['order_income'] = {'items': [
            {'item_id': 1001, 'model_id': 0, 'activity_id': 20, 'discounted_price': 60000.0},
            {'item_id': 1001, 'model_id': 0, 'activity_id': 10, 'discounted_price': 80000.0},
        ]}
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['lines'][0]['discount_amount'], 20000.0)
        self.assertEqual(data['lines'][1]['discount_amount'], 40000.0)

    def test_bundle_deal_without_escrow_keeps_the_original_price(self):
        order = copy.deepcopy(self.sample_order)
        order['item_list'] = [{
            'item_id': 1001, 'model_id': 0, 'item_name': 'Item', 'model_quantity_purchased': 1,
            'model_original_price': 100000.0, 'model_discounted_price': 0,
            'promotion_type': 'bundle_deal', 'promotion_id': 10,
        }]
        order['order_income'] = {}
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['lines'][0]['discount_amount'], 0.0)

    def test_amount_total_matches_lines_and_delivery(self):
        parser = ShopeeOrderParser(self.sample_order, self.settings)
        data = parser.parse()
        expected = (2 * 180000.0) + (1 * 90000.0) + 20000.0 - 15000.0
        self.assertEqual(data['amount_total'], expected)

    def test_amount_total_without_income_is_the_buyer_total(self):
        order = copy.deepcopy(self.sample_order)
        order['order_income'] = {}
        data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['amount_total'], 440000.0)

    def test_parse_customer_contacts(self):
        parser = ShopeeOrderParser(self.sample_order, self.settings)
        data = parser.parse()

        customer = data['customer']
        self.assertEqual(customer['name'], 'test_buyer_shopee')
        self.assertEqual(customer['id'], '12345678')

        shipping = data['shipping']
        self.assertEqual(shipping['name'], 'Nguyen Van A')
        self.assertEqual(shipping['phone'], '0901234567')
        self.assertEqual(shipping['country_code'], 'VN')
        self.assertEqual(shipping['city'], 'Quận 1')
        self.assertEqual(shipping['state'], 'Thành phố Hồ Chí Minh')

    def test_parse_lines_items_and_line_discounts(self):
        parser = ShopeeOrderParser(self.sample_order, self.settings)
        data = parser.parse()

        item_lines = data['lines']
        self.assertEqual(len(item_lines), 2)

        line1 = item_lines[0]
        self.assertEqual(line1['id'], '999111-0')
        self.assertEqual(line1['product_code'], '999111-0')
        self.assertEqual(line1['sku'], 'HELMET-01')
        self.assertEqual(line1['qty'], 2.0)
        self.assertEqual(line1['price_unit'], 200000.0)
        self.assertEqual(line1['discount_amount'], 40000.0)

        line2 = item_lines[1]
        self.assertEqual(line2['id'], '999222-888111')
        self.assertEqual(line2['product_code'], '999222-888111')
        self.assertEqual(line2['sku'], 'GLOVE-L-BLK')
        self.assertEqual(line2['qty'], 1.0)
        self.assertEqual(line2['price_unit'], 90000.0)
        self.assertEqual(line2['discount_amount'], 0.0)

    def test_only_seller_voucher_is_a_discount_line(self):
        """Shopee vouchers and coins are paid back to the seller in the escrow: not discounts."""
        data = ShopeeOrderParser(self.sample_order, self.settings).parse()

        self.assertEqual(len(data.get('discounts') or []), 1)
        self.assertEqual(data['discounts'][0]['name'], 'Shopee Seller Voucher')
        self.assertEqual(data['discounts'][0]['amount'], 15000.0)
        self.assertFalse([line for line in data['lines'] if line.get('id', '').endswith(('-voucher-shopee', '-coins'))])

    def test_invoice_total_matches_escrow_identity(self):
        """Order total = cost_of_goods_sold − voucher_from_seller + buyer_paid_shipping_fee."""
        data = ShopeeOrderParser(self.sample_order, self.settings).parse()
        lines_total = sum(
            line['price_unit'] * line['qty'] - line.get('discount_amount', 0.0)
            for line in data['lines']
        ) - sum(d['amount'] for d in (data.get('discounts') or []))
        self.assertEqual(lines_total, 360000.0 + 90000.0 - 15000.0)
        self.assertEqual(data['delivery']['amount'], 20000.0)

    def test_parse_delivery_carrier_and_fees(self):
        parser = ShopeeOrderParser(self.sample_order, self.settings)
        data = parser.parse()

        delivery = data['delivery']
        self.assertEqual(delivery['carrier'], 'Shopee Xpress')
        self.assertEqual(delivery['amount'], 20000.0)

    def test_parse_cancellation(self):
        cancelled_order = dict(self.sample_order, order_status='CANCELLED')
        parser = ShopeeOrderParser(cancelled_order, self.settings)
        data = parser.parse()
        self.assertTrue(data['is_cancelled'])

        # IN_CANCEL is only a buyer request; the seller may still reject it.
        in_cancel_order = dict(self.sample_order, order_status='IN_CANCEL')
        parser_ic = ShopeeOrderParser(in_cancel_order, self.settings)
        self.assertFalse(parser_ic.parse()['is_cancelled'])

    def test_parse_fulfillment_flags(self):
        with self.assertLogs('odoo.addons.omni_shopee.order_parser', level='WARNING') as cm:
            parser_fbm = ShopeeOrderParser(
                {'order_sn': '240921FBM1', 'fulfillment_flag': 'fulfilled_by_local_seller'}
            )
            vals_fbm = parser_fbm.parse()
            self.assertEqual(vals_fbm['shopee_fulfillment_type'], 'fbm')

            parser_fbs = ShopeeOrderParser(
                {'order_sn': '240921FBS1', 'fulfillment_flag': 'fulfilled_by_shopee'}
            )
            vals_fbs = parser_fbs.parse()
            self.assertEqual(vals_fbs['shopee_fulfillment_type'], 'fbs')

            parser_cb = ShopeeOrderParser(
                {'order_sn': '240921CB1', 'fulfillment_flag': 'fulfilled_by_cb_seller'}
            )
            vals_cb = parser_cb.parse()
            self.assertEqual(vals_cb['shopee_fulfillment_type'], 'hybrid')

            parser_default = ShopeeOrderParser({'order_sn': '240921DEF1'})
            vals_default = parser_default.parse()
            self.assertEqual(vals_default['shopee_fulfillment_type'], 'fbm')
        self.assertTrue(any('has no payment_method' in m for m in cm.output))

    def test_parse_split_package_rejection(self):
        multi_pkg_order = {
            'order_sn': '240921SPLIT1',
            'package_list': [
                {'package_number': 'PKG1'},
                {'package_number': 'PKG2'},
            ],
        }
        parser = ShopeeOrderParser(multi_pkg_order)
        with self.assertLogs('odoo.addons.omni_shopee.order_parser', level='WARNING') as cm:
            with self.assertRaises(ValidationError) as ex_cm:
                parser.parse()
        self.assertIn('multiple packages', str(ex_cm.exception))
        self.assertTrue(any('Phase 3 only supports single-package fulfillment' in m for m in cm.output))

    def test_payment_method_requested_and_fallback(self):
        self.assertIn('payment_method', const.ORDER_OPTIONAL_FIELDS.split(','))
        order = dict(self.sample_order)
        order.pop('payment_method')
        with self.assertLogs('odoo.addons.omni_shopee.order_parser', level='WARNING'):
            data = ShopeeOrderParser(order, self.settings).parse()
        self.assertEqual(data['payment_method'], 'Shopee')

    def _parse(self, raw):
        return ShopeeOrderParser(raw, self.settings).parse()

    def test_gift_line_with_zero_discounted_price_is_fully_discounted(self):
        """F7: model_discounted_price=0 is a free gift, not 'no discount'."""
        raw = copy.deepcopy(self.sample_order)
        raw['item_list'] = [{
            'item_id': 24823777223, 'model_id': 0, 'item_name': 'Gift',
            'item_sku': 'GIFT', 'model_quantity_purchased': 1,
            'model_original_price': 129000, 'model_discounted_price': 0,
        }]
        line = self._parse(raw)['lines'][0]
        self.assertEqual(line['discount_amount'], 129000.0)

    def test_fully_masked_recipient_falls_back(self):
        """F8: Shopee masks recipient data as '****'."""
        raw = copy.deepcopy(self.sample_order)
        raw['buyer_username'] = 'buyer01'
        raw['recipient_address'] = {
            'name': '****', 'phone': '****', 'full_address': '****', 'city': '****',
            'state': '****', 'zipcode': '****', 'region': '****',
        }
        parsed = self._parse(raw)
        self.assertEqual(parsed['shipping']['name'], 'buyer01')
        self.assertEqual(parsed['shipping']['country_code'], 'VN')
        self.assertEqual(parsed['shipping']['phone'], '')
        self.assertNotIn('****', parsed['shipping']['street'] or '')

    def test_partially_masked_address_is_kept(self):
        """Review Focus 4."""
        raw = copy.deepcopy(self.sample_order)
        raw['recipient_address'] = dict(raw.get('recipient_address') or {},
                                        full_address='Phường 1, ****', city='Hồ Chí Minh')
        parsed = self._parse(raw)
        self.assertEqual(parsed['shipping']['city'], 'Hồ Chí Minh')
        self.assertIn('Phường 1', (parsed['shipping']['street'] or '') + (parsed['shipping']['street2'] or ''))
