# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods,too-many-lines
# pylint: disable=too-many-statements,too-many-locals,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring
# pylint: disable=import-error,no-name-in-module
from unittest.mock import MagicMock, patch

from odoo.addons.omni_shopee.order_parser import ShopeeOrderParser
from odoo.exceptions import ValidationError
from odoo.fields import Command
from odoo.tests.common import TransactionCase


class ShopeeSaleTaxCase(TransactionCase):
    """Shared fixture: a shop, an 8% tax-included sale tax with a tax account, and a 10% tax-excluded one."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        vnd = env.ref('base.VND')
        vnd.active = True
        cls.vnd_pricelist = env['product.pricelist'].create({
            'name': 'Shopee VAT VND',
            'currency_id': vnd.id,
            'company_id': env.company.id,
        })
        cls.vat_account = env['account.account'].create({
            'code': 'SPVAT1',
            'name': 'Thuế GTGT đầu ra',
            'account_type': 'liability_current',
            'company_ids': [env.company.id],
        })
        cls.tax8 = cls.make_tax(name='8% (đã gồm thuế)')
        cls.tax10 = cls.make_tax(name='10% (chưa gồm thuế)', amount=10, price_include_override='tax_excluded')
        cls.integration = env['omni.store'].create({
            'name': 'Shopee VAT',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': 'shop_vat_01',
        })

    @classmethod
    def make_tax(cls, **vals):
        no_tax_account = vals.pop('no_tax_account', False)
        company = cls.env['res.company'].browse(vals.get('company_id')) or cls.env.company
        account = cls.vat_account
        if vals.get('company_id'):
            account = cls.env['account.account'].create({
                'code': f'SPVAT-{vals["company_id"]}',
                'name': 'Thuế GTGT công ty khác',
                'account_type': 'liability_current',
                'company_ids': [vals['company_id']],
            })
        country = company.account_fiscal_country_id or cls.env.ref('base.vn')
        group = cls.env['account.tax.group'].search([('company_id', '=', company.id)], limit=1) or \
            cls.env['account.tax.group'].create({'name': 'VAT', 'company_id': company.id, 'country_id': country.id})
        tax_name = vals.pop('name', None) or '8% (đã gồm thuế)'
        tax_vals = {
            'name': tax_name,
            'amount': 8,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'country_id': country.id,
            'company_id': company.id,
            'tax_group_id': group.id,
            'price_include_override': 'tax_included',
            **vals,
        }
        tax = cls.env['account.tax'].create(tax_vals)
        if not no_tax_account:
            lines = tax.invoice_repartition_line_ids | tax.refund_repartition_line_ids
            lines.filtered(lambda r: r.repartition_type == 'tax').account_id = account
        return tax


class TestShopeeSaleTaxConfig(ShopeeSaleTaxCase):

    def test_tax_included_sale_tax_is_accepted(self):
        self.integration.shopee_sale_tax_id = self.tax8
        self.assertEqual(self.integration.shopee_sale_tax_id, self.tax8)

    def test_wrong_taxes_are_refused(self):
        other_company = self.env['res.company'].create({'name': 'Other VAT co'})
        vn = self.env.ref('base.vn')
        other_group = self.env['account.tax.group'].create({
            'name': 'Other VAT', 'company_id': other_company.id, 'country_id': vn.id})
        cases = {
            'included in the price': self.make_tax(name='8% Giá chưa gồm thuế', price_include_override='tax_excluded'),
            'sales tax': self.make_tax(name='8% Thuế mua vào', type_tax_use='purchase'),
            'percentage-based': self.make_tax(name='8đ Thuế cố định', amount_type='fixed'),
            'company': self.make_tax(name='8% Công ty khác', company_id=other_company.id, country_id=vn.id,
                                     tax_group_id=other_group.id),
        }
        for needle, tax in cases.items():
            with self.subTest(needle), self.assertRaisesRegex(ValidationError, needle):
                self.integration.shopee_sale_tax_id = tax

    def test_tax_without_tax_account_is_refused(self):
        with self.assertRaisesRegex(ValidationError, 'account'):
            self.integration.shopee_sale_tax_id = self.make_tax(name='8% Không tài khoản thuế', no_tax_account=True)


class TestShopeeSaleTaxOrderBuild(ShopeeSaleTaxCase):

    def setUp(self):
        super().setUp()
        env = self.env
        self.integration.shopee_sale_tax_id = self.tax8
        service = {'type': 'service', 'taxes_id': [Command.clear()]}
        self.products = {
            ref: env['product.product'].create({
                'name': f'Shopee VAT {ref}',
                'default_code': f'SPVAT-{ref}',
                'type': 'consu',
                'taxes_id': [Command.set(self.tax10.ids)],
            }) for ref in ('A', 'B')
        }
        self.products['A']._omni_create_mapping(self.integration, 'A')
        self.products['B']._omni_create_mapping(self.integration, 'B')

        self.products['SHOPEE_DISCOUNT'] = env['product.product'].create({
            'name': 'Shopee VAT discount',
            'default_code': 'SHOPEE_DISCOUNT',
            **service,
        })
        difference = env['product.product'].create({
            'name': 'Shopee VAT difference',
            'default_code': 'DIFF',
            **service,
        })
        self.integration.write({
            'discount_product_id': self.products['SHOPEE_DISCOUNT'].id,
            'positive_price_difference_product_id': difference.id,
            'negative_price_difference_product_id': difference.id,
        })
        carrier_product = env['product.product'].create({
            'name': 'Shopee VAT shipping',
            'default_code': 'SHIP',
            'type': 'service',
            'taxes_id': [Command.set(self.tax10.ids)],
        })
        self.carrier = env['delivery.carrier'].create({
            'name': 'SPX',
            'delivery_type': 'fixed',
            'product_id': carrier_product.id,
        })

    def factory(self, integration=None):
        return integration or self.integration

    def line(self, ref, price, qty=1, discount=0):
        data = {
            'id': ref,
            'product_id': ref,
            'product_code': ref,
            'reference': ref,
            'sku': ref,
            'name': ref,
            'qty': qty,
            'product_uom_qty': qty,
            'price_unit': price,
            'price_unit_tax_incl': price,
            'taxes': [],
            'discount_amount': discount,
            'discount': {'discount_amount': discount} if discount else {},
        }
        return data

    def voucher(self, amount):
        return {
            'id': 'voucher',
            'product_id': 'SHOPEE_DISCOUNT',
            'product_code': 'SHOPEE_DISCOUNT',
            'reference': 'SHOPEE_DISCOUNT',
            'sku': 'SHOPEE_DISCOUNT',
            'name': 'Shopee Seller Voucher',
            'price_unit': -amount,
            'price_unit_tax_incl': -amount,
            'qty': 1.0,
            'product_uom_qty': 1.0,
            'taxes': [],
            'discount': {},
        }

    def build(self, lines, shipping, total):
        seq = len(self.env['sale.order'].search([])) + 1
        contract = {
            'id': f'VAT_SO_{seq}',
            'ref': f'VAT_SO_{seq}',
            'currency': 'VND',
            'customer': {'name': 'Shopee VAT buyer'},
            'lines': lines,
            'amount_total': total,
        }
        if shipping:
            contract['delivery'] = {'carrier': 'SPX', 'amount': shipping}

        mock_adapter = MagicMock()
        mock_adapter.receive_order.return_value = contract
        mock_adapter.parse_order.return_value = contract
        with patch.object(type(self.integration), '_omni_get_adapter', return_value=mock_adapter):
            record = self.integration._omni_create_input_record(contract)
            record.update_required = False
            order = self.integration._omni_create_order_from_input(record)
            return order

    def test_product_line_carries_the_shop_tax(self):
        order = self.build(lines=[self.line('A', 108000)], shipping=0, total=108000)
        product_line = order.order_line.filtered(lambda ln: ln.product_id == self.products['A'])
        self.assertEqual(product_line.tax_ids, self.tax8)
        self.assertEqual(order.amount_total, 108000)
        self.assertEqual(order.amount_tax, 8000)

    def test_discount_voucher_and_shipping_lines_carry_the_shop_tax(self):
        # A 219,000 with a 20,000 item discount; B 2 x 108,000; seller voucher 10,000; shipping 32,400
        order = self.build(
            lines=[
                self.line('A', 219000, discount=20000),
                self.line('B', 108000, qty=2),
                self.voucher(10000),
            ],
            shipping=32400,
            total=437400,
        )
        lines = order.order_line.filtered(lambda ln: not ln.display_type)
        self.assertEqual(lines.tax_ids, self.tax8)                 # every line, shipping included
        ship = lines.filtered('is_delivery')
        self.assertEqual(ship.price_unit, 32400)                   # carrier product tax (10%) replaced, price kept
        self.assertEqual(order.amount_total, 437400)
        self.assertEqual(order.amount_tax, 32400)                  # = 437,400 x 8/108, and = sum of line taxes
        self.assertEqual(order.amount_tax, sum(lines.mapped('price_tax')))

    def test_external_taxes_are_kept(self):
        factory = self.factory()
        self.assertEqual(factory.get_taxes_from_external_list(self.products['A'], []), self.tax8)
        with patch.object(type(self.integration), 'try_get_odoo_tax', return_value=self.tax10):
            self.assertEqual(factory.get_taxes_from_external_list(self.products['A'], ['EXT']), self.tax10)

    def test_empty_field_keeps_the_old_behaviour(self):
        self.integration.write({'shopee_sale_tax_id': False})
        order = self.build(lines=[self.line('A', 108000)], shipping=0, total=108000)
        self.assertFalse(order.order_line.tax_ids)

    def test_other_connectors_are_untouched(self):
        other = self.env['omni.store'].create({
            'name': 'Not Shopee',
            'channel': 'none',
            'shopee_sale_tax_id': self.tax8.id,
        })
        factory = self.factory(other)
        self.assertFalse(factory.get_taxes_from_external_list(self.products['A'], []))

    def test_e2e_real_parser_seller_voucher_carries_tax(self):
        """End-to-end: real ShopeeOrderParser.parse() with voucher_from_seller > 0
        through _omni_create_order_from_input asserts amount_total unchanged,
        amount_tax == round(total * 8/108), and every non-diff line carries tax8.
        """
        p_a = self.env['product.product'].create({
            'name': 'Shopee Real A',
            'default_code': 'REAL-A',
            'type': 'consu',
            'taxes_id': [Command.set(self.tax10.ids)],
        })
        p_b = self.env['product.product'].create({
            'name': 'Shopee Real B',
            'default_code': 'REAL-B',
            'type': 'consu',
            'taxes_id': [Command.set(self.tax10.ids)],
        })
        p_a._omni_create_mapping(self.integration, '1001-0')
        p_b._omni_create_mapping(self.integration, '1002-0')

        raw_order = {
            'order_sn': '240921VATVOUCHER1',
            'order_status': 'PROCESSED',
            'payment_method': 'ShopeePay',
            'recipient_address': {
                'name': 'Shopee VAT buyer',
                'full_address': '123 Le Loi, Ben Nghe, Quan 1, TP HCM',
            },
            'item_list': [
                {
                    'item_id': 1001,
                    'item_name': 'Shopee Real A',
                    'item_sku': 'REAL-A',
                    'model_id': 0,
                    'model_name': '',
                    'model_sku': '',
                    'model_quantity_purchased': 1,
                    'model_original_price': 219000.0,
                    'model_discounted_price': 199000.0,
                },
                {
                    'item_id': 1002,
                    'item_name': 'Shopee Real B',
                    'item_sku': 'REAL-B',
                    'model_id': 0,
                    'model_name': '',
                    'model_sku': '',
                    'model_quantity_purchased': 2,
                    'model_original_price': 108000.0,
                    'model_discounted_price': 108000.0,
                },
            ],
            'shipping_carrier': 'SPX',
            'estimated_shipping_fee': 32400.0,
            'actual_shipping_fee': 32400.0,
            'order_income': {
                'buyer_paid_shipping_fee': 32400.0,
                'voucher_from_seller': 10000.0,
                'buyer_total_amount': 437400.0,
            },
            'total_amount': 437400.0,
        }
        contract = ShopeeOrderParser(raw_order, self.integration._omni_adapter_settings()).parse()
        self.assertTrue(contract.get('discounts'))
        self.assertEqual(contract['discounts'][0]['amount'], 10000.0)

        mock_adapter = MagicMock()
        mock_adapter.receive_order.return_value = contract
        mock_adapter.parse_order.return_value = contract
        with patch.object(type(self.integration), '_omni_get_adapter', return_value=mock_adapter):
            record = self.integration._omni_create_input_record(contract)
            record.update_required = False
            order = self.integration._omni_create_order_from_input(record)

        self.assertEqual(order.amount_total, 437400.0)
        expected_tax = order.currency_id.round(437400.0 * 8 / 108)
        self.assertEqual(order.amount_tax, expected_tax)
        diff_prod = (
            self.integration.positive_price_difference_product_id
            | self.integration.negative_price_difference_product_id
        )
        non_diff_lines = order.order_line.filtered(lambda ln: not ln.display_type and ln.product_id not in diff_prod)
        for line in non_diff_lines:
            self.assertEqual(line.tax_ids, self.tax8, f"Line {line.name} ({line.product_id.name}) missing shop tax")

    def test_price_difference_line_has_no_tax_and_the_total_matches(self):
        order = self.build(lines=[self.line('A', 108000)], shipping=0, total=108001)
        diff = order.order_line.filtered(
            lambda ln: ln.product_id == self.integration.positive_price_difference_product_id
        )
        self.assertEqual(diff.price_unit, 1)
        self.assertFalse(diff.tax_ids)
        self.assertEqual(order.amount_total, 108001)
        self.assertEqual(order.amount_tax, 8000)
