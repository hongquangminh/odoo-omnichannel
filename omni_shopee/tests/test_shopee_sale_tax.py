# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods,too-many-lines
# pylint: disable=too-many-statements,too-many-locals,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring
# pylint: disable=import-error,no-name-in-module
from datetime import date
from unittest import TestCase
from unittest.mock import MagicMock, patch

from freezegun import freeze_time
from lxml.etree import fromstring
from psycopg2.errors import SerializationFailure

from odoo import fields
from odoo.addons.omni_shopee import order_sweep
from odoo.addons.omni_shopee.order_parser import ShopeeOrderParser
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient
from odoo.addons.queue_job.job import Job
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command
from odoo.tests.common import TransactionCase, new_test_user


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

    def test_vat_review_banner_for_accountants(self):
        view = self.env.ref('account.view_move_form')
        message = ('Choose a Price Difference Reason and set the applicable tax on each price adjustment line, '
                   'then select Approve VAT and Post.')
        for group, visible in [('account.group_account_user', True), ('sales_team.group_sale_salesman', False)]:
            with self.subTest(group=group):
                user = new_test_user(self.env, login=group, groups=group)
                arch = self.env['account.move'].with_user(user).get_view(view.id, 'form')['arch']
                banners = fromstring(arch).xpath('/form/div[@role="alert"][normalize-space(.)=$msg]', msg=message)
                self.assertEqual(len(banners), int(visible))
                if visible:
                    self.assertEqual(banners[0].get('invisible'), "state != 'draft' or not omni_tax_review_needed")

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
        line_taxes = other._omni_line_taxes({'sku': 'A'}, {}, product=self.products['A'])
        self.assertEqual(line_taxes, self.products['A'].taxes_id)
        self.assertNotIn(self.tax8, line_taxes)
        self.assertNotIn(self.tax8, other._omni_discount_taxes({'amount': 1000}, {}))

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

    def _escrow_import_fixture(self):
        self.products['A']._omni_create_mapping(self.integration, '9001-0')
        stamp = order_sweep.now_ts() - 3600
        detail = {
            'order_sn': 'TEST-ESCROW-IMPORT',
            'order_status': 'READY_TO_SHIP',
            'create_time': stamp,
            'update_time': stamp,
            'currency': 'VND',
            'payment_method': 'ShopeePay',
            'recipient_address': {'name': 'Synthetic Buyer'},
            'item_list': [{
                'item_id': 9001,
                'item_sku': self.products['A'].default_code,
                'model_id': 0,
                'model_quantity_purchased': 1,
                'model_original_price': 108000,
                'model_discounted_price': 108000,
            }],
            'shipping_carrier': self.carrier.name,
            'estimated_shipping_fee': 25000,
            'total_amount': 110000,
        }
        escrow = {
            'order_sn': detail['order_sn'],
            'order_income': {'voucher_from_seller': 10000, 'buyer_paid_shipping_fee': 12000},
            'buyer_payment_info': {'shipping_fee': 12000},
        }
        return detail, escrow

    def test_webhook_order_refresh_preserves_escrow_before_build(self):
        detail, escrow = self._escrow_import_fixture()
        store = self.integration
        store.import_enabled = True
        sn = detail['order_sn']
        with patch.object(ShopeeAPIClient, '_fetch_order_details', side_effect=lambda _sns: [dict(detail)]), \
                patch.object(ShopeeAPIClient, 'get_escrow_detail_full', return_value=escrow) as fetch:
            store._shopee_process_order_status_webhook(sn, detail['order_status'])
            job = self.env['queue.job'].search([
                ('identity_key', '=', f'omni-import-order-{store.id}-{sn}'),
            ])
            self.assertEqual(len(job), 1)
            record = Job.load(self.env, job.uuid).perform()
            self.assertTrue(record.update_required)
            self.assertFalse(record.order_id)
            self.assertEqual(record.raw_data['order_income'], escrow['order_income'])
            fetch.assert_called_once_with(sn)
            fetch.reset_mock()
            Job.load(self.env, record.job_uuid).perform()

        order = record.order_id
        self.assertTrue(order)
        self.assertFalse(record.update_required)
        with self.subTest('escrow fetched on refresh'):
            fetch.assert_called_once_with(sn)
            self.assertEqual(record.raw_data['buyer_payment_info'], escrow['buyer_payment_info'])
        with self.subTest('seller voucher'):
            voucher = order.order_line.filtered_domain([('omni_tax_alloc_type', '=', 'voucher')])
            self.assertEqual(voucher.mapped('price_unit'), [-10000])
        with self.subTest('buyer-paid shipping'):
            self.assertEqual(order.order_line.filtered('is_delivery').mapped('price_unit'), [12000])
        with self.subTest('tax review'):
            self.assertFalse(order.omni_tax_review_needed)
            self.assertFalse(order.order_line.filtered_domain([('omni_tax_alloc_type', '=', 'price_difference')]))
        self.assertEqual(order.amount_total, 110000)

    def _poll_escrow_import(self, detail):
        store = self.integration
        token = order_sweep.start_token(store._shopee_import_start_run())
        with patch.object(ShopeeAPIClient, '_fetch_order_list',
                          return_value=([detail['order_sn']], '', False)), \
                patch.object(ShopeeAPIClient, '_fetch_order_details', return_value=[dict(detail)]):
            orders, _next_token = store.adapter.receive_orders(token)
        self.assertEqual(len(orders), 1)
        return orders[0]['data']

    def test_polling_fetches_escrow_for_pending_input_with_same_status(self):
        detail, escrow = self._escrow_import_fixture()
        record = self.integration._omni_create_input_record(detail)
        self.assertFalse(record.order_id)
        with patch.object(ShopeeAPIClient, 'get_escrow_detail_full', return_value=escrow) as fetch:
            polled = self._poll_escrow_import(detail)
        fetch.assert_called_once_with(detail['order_sn'])
        self.assertEqual(polled['order_income'], escrow['order_income'])
        self.assertEqual(polled['buyer_payment_info'], escrow['buyer_payment_info'])

    def test_polling_skips_escrow_for_built_order_with_same_status(self):
        detail, escrow = self._escrow_import_fixture()
        record = self.integration._omni_create_input_record({**detail, **escrow})
        record.update_required = False
        self.integration._omni_create_order_from_input(record)
        self.assertTrue(record.order_id)
        with patch.object(ShopeeAPIClient, 'get_escrow_detail_full') as fetch:
            self._poll_escrow_import(detail)
        fetch.assert_not_called()

    def test_ads_voucher_matches_goods_for_cancelled_and_regular_orders(self):
        product = self.env['product.product'].create({'name': 'Synthetic Shopee item', 'type': 'consu'})
        product._omni_create_mapping(self.integration, '901-0')
        for status, paid, refund, escrow_voucher, voucher, ads_voucher, total in (
            ('CANCELLED', 482681, -812420, 0, -136142, -153597, 772420),
            ('COMPLETED', 140257, 0, 61320, -21547, -39773, 201577),
        ):
            with self.subTest(status=status):
                raw_order = {
                    'order_sn': f'SYNTHETIC-ADS-VOUCHER-{status}',
                    'order_status': status,
                    'payment_method': 'ShopeePay',
                    'buyer_username': 'synthetic-voucher-buyer',
                    'recipient_address': {'name': 'Synthetic voucher buyer'},
                    'total_amount': paid,
                    'order_income': {'seller_return_refund': refund, 'voucher_from_shopee': escrow_voucher},
                    'buyer_payment_info': {'shopee_voucher': voucher, 'ads_voucher_discount': ads_voucher},
                    'item_list': [{
                        'item_id': 901, 'item_name': 'Synthetic Shopee item',
                        'model_quantity_purchased': 1, 'model_original_price': total, 'model_discounted_price': total,
                    }],
                }
                record = self.integration._omni_create_input_record(raw_order)
                record.update_required = False
                order = self.integration._omni_create_order_from_input(record)
                if status == 'CANCELLED':
                    self.assertEqual(order.state, 'cancel')
                difference = self.integration.negative_price_difference_product_id
                self.assertFalse(order.order_line.filtered(lambda line, diff=difference: line.product_id == diff))
                self.assertEqual(order.amount_total, total)

    def test_small_difference_line_keeps_the_included_tax_and_total(self):
        order = self.build(lines=[self.line('A', 108000)], shipping=0, total=108001)
        diff = order.order_line.filtered(
            lambda ln: ln.product_id == self.integration.positive_price_difference_product_id
        )
        self.assertEqual(diff.price_unit, 1)
        self.assertEqual(diff.tax_ids, self.tax8)
        self.assertEqual(order.amount_total, 108001)
        self.assertEqual(order.amount_tax, 8000)


class TestShopeeMultiTax(ShopeeSaleTaxCase):
    """Multi-rate VAT: category map, tax date, voucher and shipping split, rounding difference (TAX-01)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.tax10i = cls.make_tax(name='10% (đã gồm thuế)', amount=10)
        cls.kct = cls.make_tax(name='KCT', amount=0)
        cls.zero = cls.make_tax(name='0%', amount=0)
        cls.kkknt = cls.make_tax(name='KKKNT', amount=0)
        cls.root = env['product.category'].create({'name': 'TAX01 root'})
        cls.child = env['product.category'].create({'name': 'TAX01 child', 'parent_id': cls.root.id})
        cls.cat8 = env['product.category'].create({'name': 'TAX01 8'})
        cls.cat10 = env['product.category'].create({'name': 'TAX01 10'})
        cls.catkct = env['product.category'].create({'name': 'TAX01 KCT'})
        service = {'type': 'service', 'taxes_id': [Command.clear()]}
        cls.discount = env['product.product'].create({'name': 'TAX01 discount', 'default_code': 'T1DISC', **service})
        cls.difference = env['product.product'].create({'name': 'TAX01 diff', 'default_code': 'T1DIFF', **service})
        cls.fallback = env['product.product'].create({'name': 'TAX01 fallback', 'default_code': 'T1FB', **service})
        cls.integration.write({
            'shopee_sale_tax_id': cls.tax8.id,
            'shopee_multi_tax': True,
            'discount_product_id': cls.discount.id,
            'positive_price_difference_product_id': cls.difference.id,
            'negative_price_difference_product_id': cls.difference.id,
            'fallback_product_id': cls.fallback.id,
            'shopee_tax_map_ids': [
                Command.create({'categ_id': cls.cat8.id, 'tax_id': cls.tax8.id}),
                Command.create({'categ_id': cls.cat10.id, 'tax_id': cls.tax10i.id}),
                Command.create({'categ_id': cls.catkct.id, 'tax_id': cls.kct.id}),
            ],
        })
        cls.carrier_product = env['product.product'].create({'name': 'TAX01 ship', 'default_code': 'T1SHIP', **service})
        cls.carrier = env['delivery.carrier'].create({
            'name': 'SPX',
            'delivery_type': 'fixed',
            'product_id': cls.carrier_product.id,
        })
        cls.products = {}
        for ref, categ in (('A', cls.cat8), ('B', cls.cat10), ('C', cls.catkct)):
            cls.make_product(ref, categ)

    @classmethod
    def make_product(cls, ref, categ, taxes=None):
        product = cls.env['product.product'].create({
            'name': f'TAX01 {ref}',
            'default_code': f'T1-{ref}',
            'type': 'consu',
            'categ_id': categ.id,
            'taxes_id': [Command.set(taxes.ids)] if taxes else [Command.clear()],
        })
        product._omni_create_mapping(cls.integration, ref)
        cls.products[ref] = product
        return product

    def line(self, ref, price, qty=1, discount=0):
        return {
            'id': ref, 'product_id': ref, 'product_code': ref, 'reference': ref, 'sku': ref, 'name': ref,
            'qty': qty, 'product_uom_qty': qty, 'price_unit': price, 'price_unit_tax_incl': price,
            'taxes': [], 'discount_amount': discount, 'discount': {'discount_amount': discount} if discount else {},
        }

    def voucher(self, amount):
        return {
            'id': 'voucher', 'product_id': 'T1DISC', 'name': 'Shopee Seller Voucher', 'price_unit': -amount,
            'qty': 1.0, 'taxes': [], 'amount': amount,
        }

    def build(self, lines, total, vouchers=(), shipping=0, date_order=None, **status_data):
        seq = len(self.env['sale.order'].search([])) + 1
        contract = {
            'id': f'T1_SO_{seq}', 'ref': f'T1_SO_{seq}', 'currency': 'VND',
            'customer': {'name': 'TAX01 buyer'}, 'lines': lines, 'amount_total': total,
            'discounts': [dict(v) for v in vouchers],
            **status_data,
        }
        if date_order:
            contract['date_order'] = date_order
        if shipping:
            contract['delivery'] = {'carrier': 'SPX', 'amount': shipping}
        mock_adapter = MagicMock()
        mock_adapter.receive_order.return_value = contract
        mock_adapter.parse_order.return_value = contract
        store_cls = type(self.integration)
        with patch.object(store_cls, '_omni_get_adapter', return_value=mock_adapter):
            record = self.integration._omni_create_input_record(contract)
            record.update_required = False
            return self.integration._omni_create_order_from_input(record)

    def vouchers(self, order):
        return order.order_line.filtered(lambda ln: ln.omni_tax_alloc_type == 'voucher')

    def _repair_fixture(self, *, fee=0, voucher=0, total=None, status='COMPLETED'):
        order = self.build(lines=[self.line('A', 108000), self.line('B', 110000)],
                           shipping=22000, total=190000)
        order.action_confirm()
        order.locked = False
        record = self.env['omni.input.record'].search([('order_id', '=', order.id)])
        record.raw_data = {
            'order_sn': record.name, 'order_status': status, 'currency': 'VND', 'payment_method': 'ShopeePay',
            'total_amount': 218000 + fee - voucher if total is None else total,
            'order_income': {'buyer_paid_shipping_fee': fee, 'voucher_from_seller': voucher},
            'buyer_payment_info': {'shipping_fee': fee},
        }
        self.assertTrue(order.omni_tax_review_needed)
        return order, record

    def test_escrow_repair_preview_apply_and_repeat(self):
        self.integration.shopee_multi_tax = False
        order, _record = self._repair_fixture()
        self.env.cr.flush()
        lines = order.order_line
        activities = order.activity_ids
        messages = order.message_ids
        result = order._shopee_repair_escrow()
        self.assertEqual(result['counts'], {'preview': 1})
        values = result['orders'][0]
        self.assertEqual(values['before'], {'voucher': 0, 'shipping': 22000, 'total': 190000, 'review': True})
        self.assertEqual(values['after'], {'voucher': 0, 'shipping': 0, 'total': 218000, 'review': False})
        self.assertEqual(order.order_line, lines)
        self.assertEqual(order.activity_ids, activities)
        self.assertEqual(order.message_ids, messages)
        self.assertTrue(order.omni_tax_review_needed)
        self.assertEqual(order._shopee_repair_escrow(apply=True)['counts'], {'applied': 1})
        self.assertEqual(order.amount_total, 218000)
        self.assertFalse(order.omni_tax_review_needed)
        self.assertEqual(order.omni_tax_difference, 0)
        self.assertFalse(order.activity_ids.filtered(
            lambda act: (act.omni_alert_key or '').startswith('shopee_tax_review'),
        ))
        repair_messages = order.message_ids
        self.assertTrue(repair_messages.filtered(lambda msg: 'Shopee escrow repair' in msg.body))
        self.assertEqual(order._shopee_repair_escrow(apply=True)['counts'], {'not_flagged': 1})
        self.assertEqual(order.message_ids, repair_messages)

    def test_escrow_repair_allocates_voucher_and_shipping_by_vat_rate(self):
        order, _record = self._repair_fixture(fee=9000, voucher=18000)
        self.assertEqual(order._shopee_repair_escrow(apply=True)['counts'], {'applied': 1})
        self.assertEqual(order.amount_total, 209000)
        self.assertEqual(self.vouchers(order).tax_ids, self.tax8 | self.tax10i)
        self.assertEqual(sum(self.vouchers(order).mapped('price_total')), -18000)
        shipping = order.order_line.filtered('is_delivery')
        self.assertEqual(shipping.tax_ids, self.tax8 | self.tax10i)
        self.assertEqual(sum(shipping.mapped('price_total')), 9000)

    def test_escrow_repair_reports_ineligible_orders_in_one_batch(self):
        mismatch, _record = self._repair_fixture(total=218001)
        returned, returned_record = self._repair_fixture()
        returned_record.raw_data = {
            **returned_record.raw_data, 'order_income': {'seller_return_refund': 1000},
        }
        cancelled, _record = self._repair_fixture(status='CANCELLED')
        missing, missing_record = self._repair_fixture()
        missing_record.raw_data = {}
        locked, _record = self._repair_fixture()
        locked.locked = True
        orders = mismatch | returned | cancelled | missing | locked
        before = orders.mapped('amount_total')
        self.assertEqual(orders._shopee_repair_escrow(apply=True)['counts'], {
            'goods_mismatch': 1, 'returned': 1, 'cancelled': 1, 'missing_escrow': 1, 'ineligible_order': 1,
        })
        self.assertEqual(orders.mapped('amount_total'), before)
        self.assertEqual(orders.filtered('omni_tax_review_needed'), orders)

    def test_escrow_repair_draft_preview_apply_and_hold(self):
        order, record = self._repair_fixture(fee=9000, voucher=18000)
        invoice = order._create_invoices()
        invoice_id = invoice.id
        headers = (invoice.invoice_date, invoice.date, invoice.journal_id, invoice.partner_id,
                   invoice.ref, invoice.invoice_origin)
        lines = invoice.invoice_line_ids
        activities = order.activity_ids
        before = order._shopee_escrow_amounts()
        preview = order._shopee_repair_escrow()
        self.assertEqual(preview['counts'], {'preview': 1})
        self.assertEqual(preview['orders'][0]['invoice_before']['total'], 190000)
        self.assertEqual(preview['orders'][0]['invoice_after']['total'], 209000)
        self.assertEqual(order._shopee_escrow_amounts(), before)
        self.assertEqual(invoice.invoice_line_ids, lines)
        self.assertEqual(invoice.amount_total, 190000)
        self.assertEqual(order._shopee_repair_escrow(apply=True)['counts'], {'applied': 1})
        self.assertEqual(order.invoice_ids.ids, [invoice_id])
        self.assertEqual((invoice.invoice_date, invoice.date, invoice.journal_id, invoice.partner_id,
                          invoice.ref, invoice.invoice_origin), headers)
        self.assertEqual(invoice.state, 'draft')
        self.assertEqual(invoice.amount_total, order.amount_total)
        self.assertEqual(invoice.amount_total, 209000)
        self.assertEqual(order.activity_ids, activities)
        self.assertTrue(order.omni_tax_review_needed)
        self.assertEqual(invoice.invoice_line_ids.sale_line_ids, order.order_line.filtered('product_uom_qty'))
        self.assertEqual(order.order_line.mapped('qty_to_invoice'), [0] * len(order.order_line))
        lines = invoice.invoice_line_ids
        self.assertEqual(order._shopee_repair_escrow(apply=True)['counts'], {'already_correct': 1})
        self.assertEqual(invoice.invoice_line_ids, lines)

        state = self.env['omni.order.state'].search([
            ('store_id', '=', self.integration.id), ('code', '=', 'COMPLETED'),
        ])
        self.assertTrue(state)
        state.validate_invoice = True
        self.integration._shopee_process_order_status_webhook(record.name, 'COMPLETED', update_time=1800000000)
        self.assertEqual(order.omni_status_code, 'COMPLETED')
        self.assertEqual(invoice.state, 'draft')
        order.action_omni_retry_status()
        self.assertEqual(invoice.state, 'draft')
        with self.assertRaises(UserError):
            invoice.action_post()
        accountant = new_test_user(self.env, login='escrow-invoice-accountant', groups='account.group_account_user')
        invoice.with_user(accountant).omni_tax_review_resolution = 'discount'
        invoice.with_user(accountant).action_omni_approve_tax_and_post()
        self.assertEqual(invoice.state, 'posted')
        self.assertFalse(order.omni_tax_review_needed)

    def test_escrow_repair_keeps_automated_draft_on_hold(self):
        state = self.env['omni.order.state'].search([
            ('store_id', '=', self.integration.id), ('code', '=', 'COMPLETED'),
        ])
        journal = self.env['account.journal'].search([
            ('type', '=', 'sale'), ('company_id', '=', self.integration.company_id.id),
        ], limit=1)
        state.write({'create_invoice': True, 'validate_invoice': True, 'invoice_journal_id': journal.id})
        for fee, voucher in ((0, 0), (9000, 18000)):
            with self.subTest(fee=fee, voucher=voucher):
                order, record = self._repair_fixture(fee=fee, voucher=voucher)
                self.integration._shopee_process_order_status_webhook(record.name, 'COMPLETED', update_time=1800000000)
                invoice = order.invoice_ids
                self.assertEqual(invoice.state, 'draft')
                diff = order.order_line.filtered_domain([('omni_tax_alloc_type', '=', 'price_difference')])
                self.assertEqual(diff.qty_delivered, 1)
                activities = order.activity_ids
                self.assertTrue(any(key.startswith('shopee_tax_review') for key in activities.mapped('omni_alert_key')))

                self.assertEqual(order._shopee_repair_escrow(apply=True)['counts'], {'applied': 1})
                self.env.flush_all()
                for _retry in range(2):
                    self.assertEqual(order.invoice_status, 'invoiced')
                    self.assertEqual(order.activity_ids, activities)
                    self.assertFalse(order.omni_state_error)
                    self.assertEqual(order.invoice_ids, invoice)
                    self.assertEqual(invoice.state, 'draft')
                    self.assertEqual(invoice.amount_total, 218000 + fee - voucher)
                    order.action_omni_retry_status()
                    self.env.flush_all()
                self.assertEqual(diff.qty_delivered, 0)

    def test_escrow_repair_rejects_changed_draft(self):
        order, _record = self._repair_fixture()
        invoice = order._create_invoices()
        for field, value, reason in (
            ('name', 'TEST-NUMBERED', 'invoice_numbered'),
            ('auto_post', 'at_date', 'invoice_auto_post'),
            ('is_move_sent', True, 'invoice_sent'),
            ('omni_tax_review_resolution', 'discount', 'invoice_resolution'),
            ('invoice_date', False, 'invoice_header'),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, 'restore fixture'):
                with self.env.cr.savepoint():
                    invoice[field] = value
                    self._assert_escrow_repair_skipped(order, reason)
                    self.assertEqual(invoice[field], value)
                    raise RuntimeError('restore fixture')
        self.env['ir.attachment'].create({'name': 'Test.pdf', 'res_model': invoice._name, 'res_id': invoice.id})
        self._assert_escrow_repair_skipped(order, 'invoice_documents')
        self.env['ir.attachment'].search([('res_model', '=', invoice._name), ('res_id', '=', invoice.id)]).unlink()
        invoice.invoice_line_ids[0].name = 'Manual line edit'
        self._assert_escrow_repair_skipped(order, 'invoice_lines_changed')
        self.assertEqual(invoice.invoice_line_ids[0].name, 'Manual line edit')

    def test_escrow_repair_rolls_back_draft_and_order(self):
        order, _record = self._repair_fixture(voucher=18000)
        invoice = order._create_invoices()
        before = invoice.invoice_line_ids
        original = type(order.order_line)._prepare_invoice_line

        def wrong_total(line, **values):
            prepared = original(line, **values)
            return dict(prepared, price_unit=prepared['price_unit'] + 1)

        with patch.object(type(order.order_line), '_prepare_invoice_line', wrong_total):
            self._assert_escrow_repair_skipped(order, 'invoice_amount_or_quantity_mismatch')
        self.assertEqual(invoice.invoice_line_ids, before)
        self.assertEqual(invoice.amount_total, 190000)
        self.assertEqual(invoice.state, 'draft')

    def test_escrow_repair_skips_previously_posted_invoices(self):
        order, _record = self._repair_fixture()
        invoice = order._create_invoices()
        self.assertEqual(invoice.state, 'draft')
        order.omni_tax_review_needed = False
        invoice.action_post()
        order.omni_tax_review_needed = True
        self.assertEqual(order._shopee_repair_escrow(apply=True)['counts'], {'posted_invoice': 1})
        self.assertEqual(invoice.state, 'posted')
        self.assertEqual(order.amount_total, 190000)
        self.assertTrue(order.omni_tax_review_needed)

    def test_escrow_repair_rolls_back_failed_order_and_continues(self):
        broken, _record = self._repair_fixture()
        valid, _record = self._repair_fixture()
        original = type(broken).set_delivery_line

        def fail_after_write(order, carrier, amount):
            result = original(order, carrier, amount)
            if order == broken:
                raise ValueError('Synthetic shipping failure')
            return result

        with patch.object(type(broken), 'set_delivery_line', fail_after_write):
            counts = (broken | valid)._shopee_repair_escrow(apply=True)['counts']
        self.assertEqual(counts, {'error:ValueError': 1, 'applied': 1})
        self.assertEqual(broken.amount_total, 190000)
        self.assertTrue(broken.omni_tax_review_needed)
        self.assertFalse(valid.omni_tax_review_needed)

    def test_escrow_repair_rolls_back_post_build_total_mismatch(self):
        order, _record = self._repair_fixture(voucher=18000)
        lines = order.order_line
        original = type(order).set_delivery_line

        def changed_fee(order, carrier, amount):
            return original(order, carrier, amount + 1)

        with patch.object(type(order), 'set_delivery_line', changed_fee):
            result = order._shopee_repair_escrow(apply=True)
        self.assertEqual(result['counts'], {'amount_mismatch': 1})
        self.assertEqual(order.order_line, lines)
        self.assertEqual(order.amount_total, 190000)
        self.assertTrue(order.omni_tax_review_needed)

    def test_escrow_repair_skips_order_status_webhooks_after_import(self):
        for status, reason in (('CANCELLED', 'cancelled'), ('TO_RETURN', 'returned'), ('IN_CANCEL', 'cancelled')):
            with self.subTest(status=status):
                self.products['A'].is_storable = True
                order, record = self._repair_fixture()
                if status != 'IN_CANCEL':
                    picking = order.picking_ids
                    picking.move_ids.write({'quantity': 1, 'picked': True})
                    picking.button_validate()
                    self.assertEqual(picking.state, 'done')
                self.integration._shopee_process_order_status_webhook(record.name, status, update_time=1800000000)
                self.assertEqual(order.omni_status_code, status)
                self.assertEqual(order.state, 'sale')
                self.assertEqual(record.raw_data['order_status'], 'COMPLETED')
                self._assert_escrow_repair_skipped(order, reason)

    def _assert_escrow_repair_skipped(self, order, reason):
        amounts = order._shopee_escrow_amounts()
        lines = order.order_line.read(['price_unit', 'product_uom_qty', 'tax_ids'])
        self.assertEqual(order._shopee_repair_escrow(apply=True)['counts'], {reason: 1})
        self.assertEqual(order._shopee_escrow_amounts(), amounts)
        self.assertCountEqual(order.order_line.read(['price_unit', 'product_uom_qty', 'tax_ids']), lines)

    def test_escrow_repair_checks_access_and_batch_limits(self):
        order, _record = self._repair_fixture()
        manager = new_test_user(self.env, login='escrow-repair-manager', groups='omni_core.group_omni_manager')
        with self.assertRaises(AccessError):
            order.with_user(manager)._shopee_repair_escrow(apply=True)
        for orders, options in ((order.browse(), {}), (order, {'apply': 1}),
                                (order, {'limit': 0}), (order, {'limit': 101})):
            with self.subTest(ids=orders.ids, options=options), self.assertRaises(ValueError):
                orders._shopee_repair_escrow(**options)

    def test_escrow_repair_respects_order_and_line_locks(self):
        order, _record = self._repair_fixture()
        for records, reason in ((order, 'busy_or_missing'), (order.order_line, 'busy_lines')):
            with self.subTest(reason=reason), patch.object(
                type(records), 'try_lock_for_update', return_value=records.browse(),
            ) as lock:
                self._assert_escrow_repair_skipped(order, reason)
                lock.assert_called_once_with()

    def test_escrow_repair_rejects_unexpected_order_lines_and_review_reason(self):
        order, _record = self._repair_fixture()
        order.omni_tax_review_reason = 'discount'
        self._assert_escrow_repair_skipped(order, 'not_flagged')
        order.omni_tax_review_reason = 'unknown'
        order.order_line.filtered('is_delivery').product_id.type = 'consu'
        self._assert_escrow_repair_skipped(order, 'non_service_adjustment')
        order.order_line.filtered('is_delivery').product_id.type = 'service'
        order.write({'order_line': [Command.create({
            'product_id': self.discount.id, 'price_unit': -1000, 'omni_tax_alloc_type': 'voucher',
        })]})
        self._assert_escrow_repair_skipped(order, 'unexpected_lines')

    def test_escrow_repair_validates_payload_fields(self):
        order, record = self._repair_fixture()
        raw = record.raw_data
        cases = (
            ({'order_sn': 'OTHER-ORDER'}, 'input_reference_mismatch'),
            ({'order_income': {'voucher_from_seller': 0}}, 'missing_escrow'),
            ({'order_income': {'buyer_paid_shipping_fee': 0}}, 'missing_escrow'),
            ({'total_amount': None}, 'invalid_total'),
            ({'currency': 'USD'}, 'invalid_total'),
            ({'total_amount': -1}, 'invalid_amount'),
            ({'order_income': {'buyer_paid_shipping_fee': -1, 'voucher_from_seller': 0}}, 'invalid_amount'),
            ({'order_income': {'buyer_paid_shipping_fee': 0, 'voucher_from_seller': -1}}, 'invalid_amount'),
        )
        for changes, reason in cases:
            with self.subTest(changes=changes):
                record.raw_data = {**raw, **changes}
                self._assert_escrow_repair_skipped(order, reason)

    def test_escrow_repair_rejects_partial_voucher_allocation(self):
        order, _record = self._repair_fixture(voucher=18000)
        with patch.object(type(self.integration), '_omni_create_order_discount_line_vals', return_value=[]):
            self._assert_escrow_repair_skipped(order, 'voucher_allocation')

    def test_escrow_repair_rolls_back_batch_on_propagated_error(self):
        first, _record = self._repair_fixture()
        second, _record = self._repair_fixture()
        original = type(first).set_delivery_line

        def fail_second(order, carrier, amount):
            if order == second:
                self.assertFalse(first.omni_tax_review_needed)
                raise SerializationFailure('Synthetic concurrent update')
            return original(order, carrier, amount)

        # Odoo's assertRaises wraps the call in a savepoint and would mask a missing batch rollback.
        with patch.object(type(first), 'set_delivery_line', fail_second), TestCase.assertRaises(
            self, SerializationFailure,
        ):
            (first | second)._shopee_repair_escrow(apply=True)
        self.assertEqual((first | second).mapped('amount_total'), [190000, 190000])
        self.assertEqual((first | second).mapped('omni_tax_review_needed'), [True, True])

    def goods(self, order, ref):
        return order.order_line.filtered(lambda ln: ln.product_id == self.products[ref])

    # --------------------------------------------------------------------- configuration

    def test_tax_map_constraints(self):
        store = self.integration
        zero_map = store.shopee_tax_map_ids.create({
            'store_id': store.id, 'categ_id': self.root.id, 'tax_id': self.zero.id,
            'date_to': date(2026, 12, 31)})
        self.assertEqual(zero_map.tax_id, self.zero)   # a 0% tax needs neither tax-included nor... a tax account
        bad = {
            'included in the price': self.make_tax(name='10% chưa gồm thuế', price_include_override='tax_excluded',
                                                   amount=10),
            'sales tax': self.make_tax(name='10% mua vào', type_tax_use='purchase', amount=10),
            'account': self.make_tax(name='10% không tài khoản', amount=10, no_tax_account=True),
        }
        for needle, tax in bad.items():
            with self.subTest(needle), self.assertRaisesRegex(ValidationError, needle):
                store.shopee_tax_map_ids.create({'store_id': store.id, 'categ_id': self.root.id, 'tax_id': tax.id,
                                                 'date_from': date(2027, 1, 1)})
        with self.assertRaisesRegex(ValidationError, 'overlap'):
            store.shopee_tax_map_ids.create({
                'store_id': store.id, 'categ_id': self.root.id, 'tax_id': self.tax8.id,
                'date_from': date(2026, 12, 1)})
        with self.assertRaisesRegex(ValidationError, 'later'):
            store.shopee_tax_map_ids.create({
                'store_id': store.id, 'categ_id': self.child.id, 'tax_id': self.tax8.id,
                'date_from': date(2027, 1, 2), 'date_to': date(2027, 1, 1)})
        with self.assertRaisesRegex(ValidationError, 'included in the price'):
            store.shopee_shipping_tax_id = self.make_tax(
                name='10% ship chưa gồm', price_include_override='tax_excluded', amount=10)
        store.shopee_shipping_tax_id = self.kct

    # --------------------------------------------------------------------- tax resolution

    def test_tax_map_category_inheritance_parent_child(self):
        store = self.integration
        store.shopee_tax_map_ids = [Command.create({'categ_id': self.root.id, 'tax_id': self.tax10i.id})]
        in_child = self.make_product('CH', self.child)
        in_root = self.make_product('RT', self.root)
        today = date.today()
        self.assertEqual(store._shopee_resolve_line_tax(in_child, today), (self.tax10i, 'category'))
        self.assertEqual(store._shopee_resolve_line_tax(in_root, today), (self.tax10i, 'category'))
        store.shopee_tax_map_ids = [Command.create({'categ_id': self.child.id, 'tax_id': self.kct.id})]
        self.assertEqual(store._shopee_resolve_line_tax(in_child, today), (self.kct, 'category'))
        self.assertEqual(store._shopee_resolve_line_tax(in_root, today), (self.tax10i, 'category'))

    def test_tax_resolution_priority_order(self):
        store = self.integration
        today = date.today()
        product = self.make_product('PR', self.cat10, taxes=self.tax10i | self.tax10)  # tax10 is tax-excluded
        # the product tax wins over the category map, and only a tax fit for Shopee prices counts
        self.assertEqual(store._shopee_resolve_line_tax(product, today), (self.tax10i, 'product'))
        product.taxes_id = [Command.set(self.tax10.ids)]
        self.assertEqual(store._shopee_resolve_line_tax(product, today), (self.tax10i, 'category'))
        # the fallback product's own taxes are never taken blindly
        self.fallback.taxes_id = [Command.set(self.kct.ids)]
        self.assertEqual(store._shopee_resolve_line_tax(self.fallback, today)[1], 'default')
        orphan = self.make_product('OR', self.env['product.category'].create({'name': 'TAX01 orphan'}))
        self.assertEqual(store._shopee_resolve_line_tax(orphan, today), (self.tax8, 'default'))
        store.shopee_sale_tax_id = False
        self.assertEqual(store._shopee_resolve_line_tax(orphan, today)[0], self.env['account.tax'])

    def test_multi_tax_off_keeps_the_store_default_tax(self):
        self.integration.shopee_multi_tax = False
        order = self.build(
            lines=[self.line('A', 100000), self.line('B', 100000), self.line('C', 100000)],
            vouchers=[self.voucher(9000)], total=291000)
        self.assertEqual(order.order_line.tax_ids, self.tax8)
        voucher = order.order_line.filtered(lambda ln: ln.product_id == self.discount)
        self.assertEqual(len(voucher), 1)
        self.assertEqual(voucher.omni_tax_alloc_type, 'voucher')

    # --------------------------------------------------------------------- voucher split

    def test_mixed_tax_order_voucher_proration_three_groups(self):
        # 8% + 10% + KCT, equal value: 10,000 / 3 leaves 1 dong, which goes to the group with the smallest tax id
        order = self.build(
            lines=[self.line('A', 100000), self.line('B', 100000), self.line('C', 100000)],
            vouchers=[self.voucher(10000)], total=290000)
        by_tax = {ln.tax_ids: ln for ln in self.vouchers(order)}
        self.assertEqual(set(by_tax), {self.tax8, self.tax10i, self.kct})
        smallest = min(by_tax, key=lambda t: t.id)
        for tax, ln in by_tax.items():
            self.assertEqual(ln.price_unit, -3334 if tax == smallest else -3333, tax.name)
            self.assertEqual(ln.omni_tax_alloc_base, 100000)
        self.assertEqual(sum(self.vouchers(order).mapped('price_unit')), -10000)
        self.assertEqual(order.amount_total, 290000)
        self.assertFalse(order.order_line.filtered(lambda ln: ln.omni_tax_alloc_type == 'price_difference'))
        # uneven groups: shares follow S_k / S
        order = self.build(
            lines=[self.line('A', 200000), self.line('B', 100000), self.line('C', 100000)],
            vouchers=[self.voucher(10001)], total=389999)
        shares = {ln.tax_ids: -ln.price_unit for ln in self.vouchers(order)}
        self.assertEqual(shares, {self.tax8: 5001, self.tax10i: 2500, self.kct: 2500})
        self.assertEqual(order.amount_total, 389999)

    def test_single_tax_group_order_keeps_single_discount_line(self):
        self.make_product('B2', self.cat10)
        order = self.build(
            lines=[self.line('B', 100000), self.line('B2', 50000)], vouchers=[self.voucher(9000)], total=141000)
        voucher = self.vouchers(order)
        self.assertEqual(len(voucher), 1)
        self.assertEqual(voucher.price_unit, -9000)
        self.assertEqual(voucher.tax_ids, self.tax10i)   # the tax of the goods, not the store default
        self.assertEqual(voucher.name, 'Shopee Seller Voucher')
        self.assertEqual(order.amount_total, 141000)

    def test_zero_vat_kct_kkknt_stay_three_groups(self):
        store = self.integration
        cats = {}
        for ref, tax in (('Z0', self.zero), ('KC', self.kct), ('KK', self.kkknt)):
            cats[ref] = self.env['product.category'].create({'name': f'TAX01 {ref}'})
            self.make_product(ref, cats[ref])
            store.shopee_tax_map_ids = [Command.create({'categ_id': cats[ref].id, 'tax_id': tax.id})]
        order = self.build(
            lines=[self.line('Z0', 90000), self.line('KC', 90000), self.line('KK', 90000)],
            vouchers=[self.voucher(9000)], total=261000)
        shares = {ln.tax_ids: -ln.price_unit for ln in self.vouchers(order)}
        self.assertEqual(shares, {self.zero: 3000, self.kct: 3000, self.kkknt: 3000})
        self.assertEqual(order.amount_tax, 0)

    def test_split_amount_never_exceeds_a_group_and_ties_go_to_the_smallest_tax_id(self):
        store = self.integration
        vnd = self.env.ref('base.VND')
        shares = store._shopee_split_amount(vnd, 10000, {(5,): 100000.0, (3,): 100000.0, (9,): 100000.0})
        self.assertEqual(shares, {(3,): 3334, (5,): 3333, (9,): 3333})
        shares = store._shopee_split_amount(vnd, 7000, {(1,): 4000.0, (2,): 3000.0})
        self.assertEqual(shares, {(1,): 4000, (2,): 3000})

    def test_split_amount_rounding_boundaries(self):
        split = self.integration._shopee_split_amount
        vnd = self.env.ref('base.VND')
        # four equal groups share 2 dong: every part rounds up to 1, the surplus is taken back from the first groups
        self.assertEqual(split(vnd, 2, {(1,): 100.0, (2,): 100.0, (3,): 100.0, (4,): 100.0}),
                         {(1,): 0, (2,): 0, (3,): 1, (4,): 1})
        # three equal groups share 1 dong: every part rounds down to 0, the dong goes to the smallest tax id
        self.assertEqual(split(vnd, 1, {(3,): 100.0, (1,): 100.0, (2,): 100.0}), {(1,): 1, (2,): 0, (3,): 0})
        # zero voucher, and a group without any value
        self.assertEqual(split(vnd, 0, {(1,): 100.0, (2,): 50.0}), {(1,): 0, (2,): 0})
        self.assertEqual(split(vnd, 50, {(1,): 0.0, (2,): 100.0}), {(1,): 0, (2,): 50})
        self.assertEqual(split(vnd, 1, {(1,): 0.0, (2,): 1.0}), {(1,): 0, (2,): 1})
        # a voucher larger than the goods is allocated up to each group and the rest stays unallocated
        shares = split(vnd, 500, {(1,): 300.0, (2,): 100.0})
        self.assertEqual(shares, {(1,): 300, (2,): 100})
        self.assertEqual(500 - sum(shares.values()), 100)
        # a fee is not bounded by the goods; it only has to stay positive and add up
        self.assertEqual(split(vnd, 30000, {(1,): 100.0, (2,): 100.0}, capped=False), {(1,): 15000, (2,): 15000})
        self.assertEqual(split(vnd, 2, {(1,): 1.0, (2,): 1.0, (3,): 1.0, (4,): 1.0}, capped=False),
                         {(1,): 0, (2,): 0, (3,): 1, (4,): 1})

    def test_split_amount_every_part_in_bounds_and_adding_up(self):
        split = self.integration._shopee_split_amount
        vnd = self.env.ref('base.VND')
        for bases in ({(1,): 7.0, (2,): 3.0, (3,): 3.0, (4,): 1.0}, {(1,): 1.0, (2,): 1.0}, {(1,): 5.0}):
            total = sum(bases.values())
            for amount in range(0, int(total) + 1):
                shares = split(vnd, amount, bases)
                with self.subTest(bases=bases, amount=amount):
                    self.assertEqual(sum(shares.values()), amount)
                    for key, share in shares.items():
                        self.assertTrue(0 <= share <= bases[key], (key, share))

    def test_discount_larger_than_the_goods_is_capped_and_flagged_for_review(self):
        order = self.build(lines=[self.line('A', 100000)], total=100000)
        self.assertFalse(order.omni_tax_review_needed)
        vals = {'name': 'Big voucher', 'price_unit': -1500.0, 'product_uom_qty': 1.0}
        parts = self.integration._shopee_split_discount_vals(order, vals, {(self.tax8.id,): 1000.0})
        self.assertEqual([part['price_unit'] for part in parts], [-1000.0])
        self.assertTrue(order.omni_tax_review_needed)
        self.assertTrue(order.activity_ids)

    # --------------------------------------------------------------------- tax date

    def test_tax_change_8_to_10_between_order_and_delivery(self):
        store = self.integration
        store.shopee_tax_map_ids.filtered(lambda m: m.categ_id == self.cat8).unlink()
        store.shopee_tax_map_ids = [
            Command.create({'categ_id': self.cat8.id, 'tax_id': self.tax8.id, 'date_to': date(2026, 12, 31)}),
            Command.create({'categ_id': self.cat8.id, 'tax_id': self.tax10i.id, 'date_from': date(2027, 1, 1)}),
        ]
        order = self.build(
            lines=[self.line('A', 200000, discount=20000), self.line('C', 100000)],
            vouchers=[self.voucher(10000)], shipping=28000, total=298000,
            date_order='2026-12-30 10:00:00')
        self.assertEqual(self.goods(order, 'A').tax_ids, self.tax8)
        self.assertEqual(self.goods(order, 'A').omni_tax_source, 'category')
        self.assertEqual(order.amount_total, 298000)
        tax_before = order.amount_tax
        self.assertEqual(self.vouchers(order).tax_ids, self.tax8 | self.kct)

        order._shopee_retax(date(2027, 1, 2))      # delivered / invoiced after the rate change

        self.assertEqual(order.date_order.date(), date(2026, 12, 30))
        self.assertEqual(self.goods(order, 'A').tax_ids, self.tax10i)
        discount = order.order_line.filtered(lambda ln: ln.omni_external_id == 'A-discount')
        self.assertEqual(discount.tax_ids, self.tax10i)
        self.assertEqual(self.vouchers(order).tax_ids, self.tax10i | self.kct)
        self.assertEqual(sum(self.vouchers(order).mapped('price_unit')), -10000)
        shipping = order.order_line.filtered('is_delivery')
        self.assertEqual(shipping.tax_ids, self.tax10i | self.kct)
        self.assertEqual(sum(shipping.mapped('price_unit')), 28000)
        self.assertNotIn(self.tax8, order.order_line.tax_ids)
        self.assertEqual(order.amount_total, 298000)
        self.assertNotEqual(order.amount_tax, tax_before)
        self.assertEqual(order.omni_tax_date, date(2027, 1, 2))
        # going back to the old date re-resolves to the old rate: retax follows the date it is given
        order._shopee_retax(date(2026, 12, 30))
        self.assertEqual(self.goods(order, 'A').tax_ids, self.tax8)

    def set_map_tax(self, categ, tax):
        """Point the store's VAT map of ``categ`` to ``tax`` (a rate change that applies from today)."""
        self.integration.shopee_tax_map_ids.filtered(lambda m: m.categ_id == categ).tax_id = tax

    def test_retax_merges_two_voucher_groups_into_one_zeroes_the_extra_line(self):
        order = self.build(
            lines=[self.line('A', 200000), self.line('C', 100000)], vouchers=[self.voucher(10000)], total=290000)
        voucher = self.vouchers(order)
        self.assertEqual(sorted(voucher.mapped('tax_ids').ids), sorted((self.tax8 | self.kct).ids))
        self.assertEqual(len(voucher), 2)
        order.action_confirm()
        self.assertEqual(order.state, 'sale')

        self.set_map_tax(self.catkct, self.tax8)       # both goods now carry the same VAT
        order._shopee_retax(date.today())

        voucher = self.vouchers(order)
        self.assertEqual(len(voucher), 2, 'a confirmed order keeps its lines: the surplus one is zeroed')
        live = voucher.filtered('product_uom_qty')
        spare = voucher - live
        self.assertEqual((live.product_uom_qty, live.price_unit, live.tax_ids), (1.0, -10000, self.tax8))
        self.assertEqual((spare.product_uom_qty, spare.price_unit), (0.0, 0.0))
        self.assertFalse(spare.tax_ids)
        self.assertEqual(live.omni_tax_alloc_base, 300000)
        self.assertEqual(order.amount_total, 290000)
        self.assertEqual(order.order_line.tax_ids, self.tax8)

        invoice = order._create_invoices()             # the zeroed line is not invoiced
        self.assertEqual(invoice.amount_total, 290000)
        self.assertEqual(
            sorted(invoice.invoice_line_ids.filtered(lambda ln: ln.display_type == 'product').mapped('quantity')),
            [1.0, 1.0, 1.0])

    def test_automatic_invoice_after_tax_groups_merge_is_not_upselling(self):
        state = self.env['omni.order.state'].search([
            ('store_id', '=', self.integration.id), ('code', '=', 'COMPLETED'),
        ])
        journal = self.env['account.journal'].search([
            ('type', '=', 'sale'), ('company_id', '=', self.integration.company_id.id),
        ], limit=1)
        state.write({'create_invoice': True, 'validate_invoice': False, 'invoice_journal_id': journal.id})
        for policy in ('order', 'delivery'):
            for voucher, shipping in ((10000, 0), (0, 30000)):
                with self.subTest(policy=policy, voucher=voucher, shipping=shipping):
                    self.set_map_tax(self.catkct, self.kct)
                    total = 300000 + shipping - voucher
                    order = self.build(
                        lines=[self.line('A', 200000), self.line('C', 100000)],
                        vouchers=[self.voucher(voucher)] if voucher else [], shipping=shipping, total=total)
                    order.action_confirm()
                    split = order.order_line.filtered('omni_tax_alloc_type')
                    self.assertEqual(len(split), 2)
                    split.product_id.invoice_policy = policy
                    self.set_map_tax(self.catkct, self.tax8)       # both goods now carry the same VAT

                    for _retry in range(2):
                        self.integration._shopee_process_order_status_webhook(
                            order.omni_external_ref, 'COMPLETED', update_time=1800000000)
                        order.action_omni_retry_status()
                        self.env.flush_all()
                        dropped = split.filtered(lambda ln: not ln.product_uom_qty)
                        self.assertEqual(len(dropped), 1)
                        status = (order.invoice_status, order.omni_state_error, dropped.qty_delivered)
                        self.assertEqual(status, ('invoiced', False, 0))
                        self.assertEqual(len(order.invoice_ids), 1)
                        self.assertEqual(order.invoice_ids.amount_total, total)
                        self.assertNotIn(dropped, order.invoice_ids.invoice_line_ids.sale_line_ids)

    def test_retax_splits_one_voucher_group_into_two_creates_the_extra_line(self):
        self.set_map_tax(self.catkct, self.tax8)       # A and C start in the same tax group
        order = self.build(
            lines=[self.line('A', 200000), self.line('C', 100000)], vouchers=[self.voucher(10000)], total=290000)
        original = self.vouchers(order)
        self.assertEqual((len(original), original.tax_ids, original.price_unit), (1, self.tax8, -10000))
        order.action_confirm()

        self.set_map_tax(self.catkct, self.kct)        # C gets its own VAT again
        order._shopee_retax(date.today())

        voucher = self.vouchers(order)
        self.assertEqual(len(voucher), 2)
        self.assertIn(original, voucher, 'the existing line is reused, not replaced')
        extra = voucher - original
        self.assertEqual(extra.product_id, self.discount)
        self.assertEqual(extra.sequence, original.sequence)
        self.assertEqual(extra.order_id, order)
        self.assertEqual(extra.state, 'sale')
        self.assertEqual(sorted(voucher.tax_ids.ids), sorted((self.tax8 | self.kct).ids))
        self.assertEqual(set(voucher.mapped('product_uom_qty')), {1.0})
        self.assertEqual(sum(voucher.mapped('price_unit')), -10000)
        self.assertEqual({ln.tax_ids: -ln.price_unit for ln in voucher}, {self.tax8: 6667, self.kct: 3333})
        self.assertEqual(order.amount_total, 290000)

    def test_retax_delivery_lines_follow_the_goods_tax_groups_after_confirmation(self):
        order = self.build(
            lines=[self.line('A', 200000), self.line('B', 100000)], shipping=30000, total=330000)
        delivery = order.order_line.filtered('is_delivery')
        self.assertEqual({ln.tax_ids: ln.price_unit for ln in delivery}, {self.tax8: 20000, self.tax10i: 10000})
        order.action_confirm()

        self.set_map_tax(self.cat10, self.tax8)        # two tax groups of goods become one
        order._shopee_retax(date.today())
        delivery = order.order_line.filtered('is_delivery')
        live = delivery.filtered('product_uom_qty')
        self.assertEqual((len(delivery), len(live)), (2, 1))
        self.assertEqual((live.tax_ids, live.price_unit), (self.tax8, 30000))
        self.assertEqual((delivery - live).price_unit, 0.0)
        self.assertFalse((delivery - live).tax_ids)
        self.assertEqual(order.amount_total, 330000)

        self.set_map_tax(self.cat10, self.kct)         # and back to two groups, with other taxes
        order._shopee_retax(date.today())
        delivery = order.order_line.filtered('is_delivery')
        self.assertEqual(set(delivery.mapped('product_uom_qty')), {1.0})
        self.assertEqual({ln.tax_ids: ln.price_unit for ln in delivery}, {self.tax8: 20000, self.kct: 10000})
        self.assertEqual(order.amount_total, 330000)

    def test_retax_delivery_group_count_changes_between_order_and_invoice(self):
        self.set_map_tax(self.catkct, self.tax8)
        order = self.build(
            lines=[self.line('A', 100000), self.line('B', 100000), self.line('C', 100000)],
            shipping=30000, total=330000)
        self.assertEqual(
            {ln.tax_ids: ln.price_unit for ln in order.order_line.filtered('is_delivery')},
            {self.tax8: 20000, self.tax10i: 10000})
        order.action_confirm()
        self.set_map_tax(self.catkct, self.kct)        # a third group appears before the invoice

        invoice = order._create_invoices()

        delivery = order.order_line.filtered('is_delivery')
        self.assertEqual(
            {ln.tax_ids: ln.price_unit for ln in delivery if ln.product_uom_qty},
            {self.tax8: 10000, self.tax10i: 10000, self.kct: 10000})
        self.assertEqual(sum(delivery.mapped('price_unit')), 30000)
        self.assertEqual(invoice.amount_total, 330000)
        invoiced = invoice.invoice_line_ids.filtered(lambda ln: ln.display_type == 'product' and ln.quantity)
        self.assertEqual(len(invoiced.filtered(lambda ln: ln.product_id == self.carrier_product)), 3)

    def test_retax_partial_goods_change_splits_the_voucher_on_the_gross_goods(self):
        store = self.integration
        store.shopee_tax_map_ids.filtered(lambda m: m.categ_id == self.cat8).unlink()
        store.shopee_tax_map_ids = [
            Command.create({'categ_id': self.cat8.id, 'tax_id': self.tax8.id, 'date_to': date(2026, 12, 31)}),
            Command.create({'categ_id': self.cat8.id, 'tax_id': self.tax10i.id, 'date_from': date(2027, 1, 1)}),
        ]
        order = self.build(
            lines=[self.line('A', 200000, discount=20000), self.line('B', 100000), self.line('C', 100000)],
            vouchers=[self.voucher(10000)], total=370000, date_order='2026-12-30 10:00:00')
        # goods after the item discount: 8% 180,000 / 10% 100,000 / KCT 100,000, voucher 10,000
        self.assertEqual({ln.tax_ids: -ln.price_unit for ln in self.vouchers(order)},
                         {self.tax8: 4736, self.tax10i: 2632, self.kct: 2632})
        order.action_confirm()

        order._shopee_retax(date(2027, 1, 2))          # only A moves from 8% to 10%

        live = self.vouchers(order).filtered('product_uom_qty')
        # 10% now holds A and B (180,000 + 100,000), KCT 100,000: shares of the voucher on the goods, not on
        # the goods already reduced by the old voucher lines
        self.assertEqual({ln.tax_ids: -ln.price_unit for ln in live}, {self.tax10i: 7368, self.kct: 2632})
        self.assertEqual({ln.tax_ids: ln.omni_tax_alloc_base for ln in live}, {self.tax10i: 280000, self.kct: 100000})
        self.assertEqual(sum(self.vouchers(order).mapped('price_unit')), -10000)
        self.assertEqual(order.amount_total, 370000)

    def set_rate_change_in_2027(self):
        """Category 8% is taxed 8% up to 2026-12-31 and 10% from 2027-01-01."""
        store = self.integration
        store.shopee_tax_map_ids.filtered(lambda m: m.categ_id == self.cat8).unlink()
        store.shopee_tax_map_ids = [
            Command.create({'categ_id': self.cat8.id, 'tax_id': self.tax8.id, 'date_to': date(2026, 12, 31)}),
            Command.create({'categ_id': self.cat8.id, 'tax_id': self.tax10i.id, 'date_from': date(2027, 1, 1)}),
        ]

    def build_confirmed(self, date_order):
        """A confirmed order that keeps ``date_order``, as the automatic channel confirmation does."""
        order = self.build(
            lines=[self.line('A', 200000), self.line('C', 100000)], vouchers=[self.voucher(10000)],
            total=290000, date_order=date_order)
        order.with_context(omni_preserve_date_order=True).action_confirm()
        return order

    def invoiced_tax_of_a(self, invoice):
        return invoice.invoice_line_ids.filtered(lambda ln: ln.product_id == self.products['A']).tax_ids

    def test_invoice_takes_the_rate_of_the_invoice_date(self):
        self.set_rate_change_in_2027()
        order = self.build_confirmed('2026-12-30 10:00:00')
        with freeze_time('2027-01-03 03:00:00'):
            invoice = order._create_invoices()
        self.assertEqual(invoice.invoice_date, date(2026, 12, 30))
        self.assertEqual(self.invoiced_tax_of_a(invoice), self.tax8)
        self.assertEqual(invoice.amount_total, 290000)

    def test_invoice_dated_at_creation_takes_the_rate_of_that_day(self):
        self.set_rate_change_in_2027()
        order = self.build_confirmed('2026-12-30 10:00:00')
        journal = self.env['account.journal'].create({
            'name': 'Shopee VAT at creation', 'code': 'SPVAC', 'type': 'sale', 'company_id': order.company_id.id,
        })
        order.omni_state_ids = [Command.create({
            'invoice_journal_id': journal.id,
            'store_id': self.integration.id, 'code': 'VAT-CREATION', 'name': 'Invoice at creation',
            'create_invoice': True, 'invoice_date_source': 'invoice_creation_date',
        })]
        with freeze_time('2027-01-03 03:00:00'):
            invoice = order._create_invoices()
        self.assertEqual(invoice.invoice_date, date(2027, 1, 3))
        self.assertEqual(self.invoiced_tax_of_a(invoice), self.tax10i)

    def test_invoice_rate_follows_the_shop_time_zone(self):
        self.set_rate_change_in_2027()
        self.integration.shop_tz = 'Asia/Ho_Chi_Minh'
        order = self.build_confirmed('2026-12-31 18:00:00')     # 2027-01-01 01:00 in the shop
        with freeze_time('2026-12-31 19:00:00'):                # still 2026 for a UTC user
            invoice = order.with_context(tz='UTC')._create_invoices()
        self.assertEqual(invoice.invoice_date, date(2027, 1, 1))
        self.assertEqual(self.invoiced_tax_of_a(invoice), self.tax10i)

    def test_import_takes_the_rate_of_the_order_date(self):
        self.set_rate_change_in_2027()
        with freeze_time('2027-01-03 03:00:00'):
            order = self.build(lines=[self.line('A', 100000)], total=100000, date_order='2026-12-30 10:00:00')
        self.assertEqual(self.goods(order, 'A').tax_ids, self.tax8)

    def test_tax_date_without_usable_order_date_is_today_in_the_shop(self):
        store = self.integration
        store.shop_tz = 'Asia/Ho_Chi_Minh'
        with freeze_time('2026-12-31 18:00:00'):
            for data in ({}, {'date_order': 'not a date'}):
                with self.subTest(data):
                    self.assertEqual(store.with_context(tz='UTC')._shopee_tax_date(data), date(2027, 1, 1))

    def test_batch_invoicing_takes_the_rate_of_each_order(self):
        self.set_rate_change_in_2027()
        old = self.build_confirmed('2026-12-30 10:00:00')
        new = self.build_confirmed('2027-01-02 10:00:00')
        with freeze_time('2027-01-03 03:00:00'):
            (old | new)._create_invoices(grouped=True)         # one invoice per order
        self.assertEqual(
            [(o.invoice_ids.invoice_date, self.invoiced_tax_of_a(o.invoice_ids)) for o in (old, new)],
            [(date(2026, 12, 30), self.tax8), (date(2027, 1, 2), self.tax10i)])

    def test_accountant_without_store_access_can_invoice_with_current_taxes(self):
        accountant = new_test_user(self.env, login='shopee-vat-accountant', groups='account.group_account_user')
        with self.assertRaises(AccessError):
            self.integration.with_user(accountant).read(['channel'])

        order = self.build(
            lines=[self.line('A', 108), self.line('C', 120)],
            vouchers=[self.voucher(11)], shipping=23, total=240)
        order.action_confirm()
        self.assertEqual(order.order_line.tax_ids, self.tax8 | self.kct)
        self.set_map_tax(self.cat8, self.tax10i)
        journal = self.env['account.journal'].create({
            'name': 'Shopee VAT Sales',
            'code': 'SPVAT',
            'type': 'sale',
            'company_id': order.company_id.id,
        })
        order.omni_state_ids = [Command.create({
            'store_id': self.integration.id,
            'code': 'VAT-INVOICE',
            'name': 'Shopee VAT Invoice',
            'create_invoice': True,
            'invoice_journal_id': journal.id,
        })]

        invoice = order.with_user(accountant)._create_invoices()

        self.assertEqual(invoice.invoice_line_ids.tax_ids, self.tax10i | self.kct)
        self.assertEqual(self.goods(order, 'A').tax_ids, self.tax10i)
        self.assertEqual(invoice.amount_total, 240)
        self.assertEqual(invoice.journal_id, journal)
        self.assertEqual(invoice.invoice_date, fields.Date.context_today(order, order.date_order))
        invoice.with_user(accountant).action_post()
        self.assertEqual(invoice.state, 'posted')

    def test_accountant_can_invoice_after_retax_adds_voucher_and_shipping_lines(self):
        accountant = new_test_user(self.env, login='shopee-vat-split-accountant', groups='account.group_account_user')
        self.assertFalse(accountant.has_group('sales_team.group_sale_salesman'))
        self.assertFalse(self.env['sale.order.line'].with_user(accountant).has_access('create'))

        self.set_map_tax(self.catkct, self.tax8)
        order = self.build(
            lines=[self.line('A', 216), self.line('C', 120, discount=12)],
            vouchers=[self.voucher(27)], shipping=33, total=330,
        )
        order.action_confirm()
        original_voucher = self.vouchers(order)
        original_shipping = order.order_line.filtered('is_delivery')
        self.assertEqual(len(original_voucher), 1)
        self.assertEqual(len(original_shipping), 1)
        self.set_map_tax(self.catkct, self.kct)

        invoice = order.with_user(accountant)._create_invoices()
        vouchers = self.vouchers(order)
        shipping = order.order_line.filtered('is_delivery')
        self.assertEqual(len(vouchers - original_voucher), 1)
        self.assertEqual(len(shipping - original_shipping), 1)
        self.assertEqual({line.tax_ids: line.price_unit for line in vouchers}, {self.tax8: -18, self.kct: -9})
        self.assertEqual({line.tax_ids: line.price_unit for line in shipping}, {self.tax8: 22, self.kct: 11})
        item_discount = order.order_line.filtered(lambda line: line.omni_external_id == 'C-discount')
        self.assertEqual(item_discount.tax_ids, self.kct)
        self.assertEqual(invoice.amount_total, 330)
        invoiced = invoice.invoice_line_ids.filtered(lambda line: line.display_type == 'product')
        self.assertEqual(len(invoiced), 7)
        self.assertEqual(invoiced.filtered(lambda line: line.product_id == self.products['A']).tax_ids, self.tax8)
        for invoice_line in invoiced:
            self.assertEqual(invoice_line.tax_ids, invoice_line.sale_line_ids.tax_ids)
        invoice.with_user(accountant).action_post()
        self.assertEqual(invoice.state, 'posted')

    def test_accountant_without_sale_write_can_invoice_when_rates_change_or_not(self):
        accountant = new_test_user(
            self.env, login='shopee-vat-invoice-accountant',
            groups='account.group_account_invoice,account.group_account_user',
        )
        self.assertFalse(accountant.has_group('sales_team.group_sale_salesman'))
        self.assertFalse(self.env['sale.order.line'].with_user(accountant).has_access('unlink'))

        unchanged = self.build(
            lines=[self.line('A', 108), self.line('C', 120)],
            vouchers=[self.voucher(11)], shipping=23, total=240)
        unchanged.action_confirm()
        changed = self.build(
            lines=[self.line('A', 108), self.line('C', 120)],
            vouchers=[self.voucher(11)], shipping=23, total=240)
        changed.action_confirm()

        invoice_unchanged = unchanged.with_user(accountant)._create_invoices()
        self.assertEqual(self.goods(unchanged, 'A').tax_ids, self.tax8)
        self.assertEqual(invoice_unchanged.amount_total, 240)

        self.set_map_tax(self.cat8, self.tax10i)
        invoice_changed = changed.with_user(accountant)._create_invoices()
        self.assertEqual(self.goods(changed, 'A').tax_ids, self.tax10i)
        self.assertEqual(invoice_changed.invoice_line_ids.tax_ids, self.tax10i | self.kct)
        self.assertEqual(invoice_changed.amount_total, 240)

    def test_credit_note_keeps_the_original_taxes(self):
        order = self.build(
            lines=[self.line('A', 100000), self.line('B', 100000), self.line('C', 100000)],
            vouchers=[self.voucher(10000)], total=290000)
        order.action_confirm()
        invoice = order._create_invoices()
        invoice.action_post()
        reversal = self.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=invoice.ids).create({'journal_id': invoice.journal_id.id})
        credit_note = self.env['account.move'].browse(reversal.refund_moves()['res_id'])
        sold = {ln.product_id: ln.tax_ids for ln in invoice.invoice_line_ids.filtered(
            lambda ln: ln.display_type == 'product')}
        refunded = {ln.product_id: ln.tax_ids for ln in credit_note.invoice_line_ids.filtered(
            lambda ln: ln.display_type == 'product')}
        self.assertEqual(refunded, sold)
        self.assertEqual({self.tax8, self.tax10i, self.kct}, set(refunded[self.products[ref]] for ref in 'ABC'))
        self.assertEqual(credit_note.amount_tax, invoice.amount_tax)

    # --------------------------------------------------------------------- shipping fee

    def test_shipping_fee_split_across_tax_groups(self):
        order = self.build(
            lines=[self.line('A', 200000), self.line('B', 100000)], shipping=30000, total=330000)
        ship = order.order_line.filtered('is_delivery')
        shares = {ln.tax_ids: ln.price_unit for ln in ship}
        self.assertEqual(shares, {self.tax8: 20000, self.tax10i: 10000})
        self.assertEqual(order.amount_total, 330000)
        self.assertEqual(set(ship.mapped('omni_tax_alloc_type')), {'shipping'})

    def test_shipping_fee_uses_the_fixed_shipping_tax(self):
        self.integration.shopee_shipping_tax_id = self.tax10i
        order = self.build(
            lines=[self.line('A', 200000), self.line('C', 100000)], shipping=30000, total=330000)
        ship = order.order_line.filtered('is_delivery')
        self.assertEqual(len(ship), 1)
        self.assertEqual((ship.tax_ids, ship.price_unit), (self.tax10i, 30000))
        self.assertEqual(order.amount_total, 330000)

    def test_shipping_fee_follows_the_single_tax_group(self):
        order = self.build(lines=[self.line('B', 100000)], shipping=11000, total=111000)
        ship = order.order_line.filtered('is_delivery')
        self.assertEqual((ship.tax_ids, ship.price_unit), (self.tax10i, 11000))

    # --------------------------------------------------------------------- rounding difference

    def test_rounding_difference_within_tolerance_goes_to_the_biggest_taxed_line(self):
        order = self.build(
            lines=[self.line('A', 100000), self.line('B', 150000), self.line('C', 400000)], total=650005)
        self.assertFalse(order.order_line.filtered(lambda ln: ln.product_id == self.difference))
        self.assertEqual(self.goods(order, 'B').price_unit, 150005)   # C is bigger but exempt from VAT
        self.assertEqual(self.goods(order, 'C').price_unit, 400000)
        self.assertEqual(order.amount_total, 650005)
        self.assertFalse(order.omni_tax_review_needed)

    def test_rounding_difference_without_taxed_group_keeps_the_difference_line(self):
        order = self.build(lines=[self.line('C', 100000)], total=100004)
        diff = order.order_line.filtered(lambda ln: ln.product_id == self.difference)
        self.assertEqual((diff.price_unit, diff.tax_ids), (4, self.kct))
        self.assertFalse(order.omni_tax_review_needed)

    def test_rounding_difference_over_tolerance_is_flagged_for_review(self):
        accountants = self._make_review_accountants()
        order = self.build(lines=[self.line('A', 100000), self.line('B', 100000)], total=200050)
        diff = order.order_line.filtered(lambda ln: ln.product_id == self.difference)
        self.assertEqual((diff.price_unit, diff.tax_ids), (50, self.env['account.tax']))
        self.assertEqual(order.amount_total, 200050)
        self.assertTrue(order.omni_tax_review_needed)
        self._assert_review_activities(order, accountants)
        # the tolerance is per store
        self.integration.price_difference_tolerance = 100
        order = self.build(lines=[self.line('A', 100000), self.line('B', 100000)], total=200050)
        self.assertFalse(order.omni_tax_review_needed)
        self.assertFalse(order.order_line.filtered(lambda ln: ln.product_id == self.difference))

    # --------------------------------------------------------------------- missing difference product

    def clear_difference_products(self):
        self.integration.write({
            'positive_price_difference_product_id': False,
            'negative_price_difference_product_id': False,
            'fallback_product_id': False,
        })

    def assert_unbooked_difference(self, order, total):
        """The order is kept, flagged with an activity, and the difference is not booked on any line."""
        self.assertTrue(order, 'the import must not raise')
        self.assertTrue(order.omni_tax_review_needed)
        self.assertTrue(order.activity_ids)
        self.assertFalse(order.order_line.filtered(lambda ln: ln.omni_tax_alloc_type == 'price_difference'))
        self.assertEqual(order.amount_total, total)

    def test_missing_difference_product_over_tolerance_flags_the_order_and_does_not_raise(self):
        accountants = self._make_review_accountants()
        self.clear_difference_products()
        for delta in (50, -50):
            with self.subTest(delta=delta), self.env.cr.savepoint():
                order = self.build(lines=[self.line('A', 100000), self.line('B', 100000)], total=200000 + delta)
                self.assert_unbooked_difference(order, 200000)
                self._assert_review_activities(order, accountants)
                self.assertIn('no price difference product', order.activity_ids[0].note)

    def test_missing_difference_product_within_tolerance_without_taxed_goods_flags_the_order(self):
        self.clear_difference_products()
        for delta in (4, -4):
            with self.subTest(delta=delta):
                order = self.build(lines=[self.line('C', 100000)], total=100000 + delta)
                self.assert_unbooked_difference(order, 100000)

    def test_missing_difference_product_within_tolerance_with_taxed_goods_needs_no_product(self):
        self.clear_difference_products()
        for delta in (4, -4):
            with self.subTest(delta=delta):
                order = self.build(lines=[self.line('A', 100000), self.line('C', 100000)], total=200000 + delta)
                self.assertFalse(order.omni_tax_review_needed)
                self.assertEqual(order.amount_total, 200000 + delta)

    def test_difference_over_tolerance_is_booked_for_both_signs_when_configured(self):
        for delta in (50, -50):
            with self.subTest(delta=delta):
                order = self.build(lines=[self.line('A', 100000), self.line('B', 100000)], total=200000 + delta)
                diff = order.order_line.filtered(lambda ln: ln.product_id == self.difference)
                self.assertEqual((diff.price_unit, diff.tax_ids), (delta, self.env['account.tax']))
                self.assertTrue(order.omni_tax_review_needed)
                self.assertEqual(order.amount_total, 200000 + delta)

    def _make_review_accountants(self):
        return self.env['res.users'].union(
            new_test_user(
                self.env, login=f'omni-review-accountant-{index}', groups='account.group_account_user',
                company_id=self.env.company.id, company_ids=[Command.set(self.env.company.ids)],
            )
            for index in range(3)
        )

    def _assert_review_activities(self, order, accountants):
        activities = order.sudo().activity_ids.filtered('active')
        self.assertTrue(accountants <= activities.user_id)
        self.assertCountEqual(
            [(activity.user_id.id, activity.omni_alert_key) for activity in activities],
            [(user.id, f'shopee_tax_review:{user.id}') for user in activities.user_id],
        )
        return activities

    def test_flagging_tax_review_again_keeps_the_same_open_activities(self):
        accountants = self._make_review_accountants()
        order = self.build(lines=[self.line('A', 108000)], total=108500)
        activities = self._assert_review_activities(order, accountants)

        self.integration._shopee_flag_tax_review(order, 'Repeated tax difference')

        self.assertEqual(self._assert_review_activities(order, accountants), activities)

    def _enable_invoice_workflow(self):
        state = self.env['omni.order.state'].search([
            ('store_id', '=', self.integration.id), ('code', '=', 'COMPLETED'),
        ])
        state.ensure_one()
        journal = self.env['account.journal'].search([
            ('type', '=', 'sale'), ('company_id', '=', self.env.company.id),
        ], limit=1)
        state.write({
            'invoice_journal_id': journal.id,
            'confirm_order': True,
            'validate_picking': False,
            'create_invoice': True,
            'validate_invoice': True,
        })
        return new_test_user(self.env, login='omni-review-accountant', groups='account.group_account_user')

    def _assert_invoice_held(self, order):
        self.assertTrue(order.omni_tax_review_needed)
        accountant_group = self.env.ref('account.group_account_user')
        self.assertTrue(order.activity_ids.filtered(lambda act: accountant_group in act.user_id.all_group_ids))
        invoice = order.invoice_ids
        self.assertEqual(invoice.state, 'draft')
        with self.assertRaises(UserError):
            invoice.action_post()
        with self.assertRaises(UserError):
            invoice._post(soft=False)
        with self.assertRaises(UserError):
            invoice.action_send_and_print()
        return invoice

    def test_104_04_single_rate_positive_difference_blocks_posting_and_edi(self):
        self._enable_invoice_workflow()
        self.integration.shopee_multi_tax = False
        order = self.build(lines=[self.line('A', 108000)], total=108500, status='COMPLETED')
        invoice = self._assert_invoice_held(order)
        difference = invoice.invoice_line_ids.filtered(lambda line: line.product_id == self.difference)
        self.assertEqual(difference.tax_ids, self.tax8)
        self.assertTrue(difference.tax_ids.price_include)
        self.assertEqual(order.amount_total, 108500)
        self.assertEqual(invoice.amount_total, 108500)

    def test_104_05_mixed_rates_require_an_explicit_tax_choice(self):
        accountant = self._enable_invoice_workflow()
        order = self.build(lines=[self.line('A', 108000), self.line('B', 110000)],
                           total=218500, status='COMPLETED')
        invoice = self._assert_invoice_held(order).with_user(accountant)
        difference = invoice.invoice_line_ids.filtered(lambda line: line.product_id == self.difference)
        self.assertFalse(difference.tax_ids)
        self.assertEqual(order.amount_total, 218500)
        self.assertEqual(invoice.amount_total, 218500)
        invoice.omni_tax_review_resolution = 'discount'
        with self.assertRaises(UserError):
            invoice.action_omni_approve_tax_and_post()
        self.assertTrue(order.omni_tax_review_needed)
        difference.tax_ids = self.tax10i
        invoice.action_omni_approve_tax_and_post()
        self.assertEqual(invoice.state, 'posted')
        self.assertEqual(invoice.amount_total, 218500)

    def test_104_06_small_positive_rounding_auto_posts(self):
        self._enable_invoice_workflow()
        order = self.build(lines=[self.line('A', 108000)], total=108005, status='COMPLETED')
        self.assertFalse(order.omni_tax_review_needed)
        self.assertEqual(self.goods(order, 'A').price_unit, 108005)
        self.assertEqual(order.invoice_ids.state, 'posted')

    def test_104_07_later_return_preserves_posted_original(self):
        self._enable_invoice_workflow()
        order = self.build(lines=[self.line('A', 108000)], total=108000, status='COMPLETED')
        invoice = order.invoice_ids
        original_lines = invoice.invoice_line_ids
        record = self.env['omni.input.record'].search([('order_id', '=', order.id)], limit=1)
        record.raw_data = {'order_income': {'seller_return_refund': -500}, 'total_amount': 107500}
        self.assertEqual(self.integration._omni_create_order_from_input(record), order)
        self.assertEqual(invoice.state, 'posted')
        self.assertEqual(invoice.invoice_line_ids, original_lines)
        self.assertEqual(invoice.amount_total, 108000)

    def test_104_08_accountant_approves_and_posts_with_vietnamese_label_and_audit(self):
        self.env['res.lang']._activate_lang('vi_VN')
        self._enable_invoice_workflow()
        accountants = self._make_review_accountants()
        accountant = accountants[0]
        self.difference.default_code = 'OMNI-DIFF-POS'
        salesperson = new_test_user(self.env, login='omni-review-sales', groups='sales_team.group_sale_manager')
        order = self.build(lines=[self.line('A', 108000)], total=108500, status='COMPLETED')
        invoice = self._assert_invoice_held(order).with_user(accountant)
        activities = self._assert_review_activities(order, accountants)
        legacy = order.activity_schedule(
            'mail.mail_activity_data_todo', user_id=accountants[1].id, omni_alert_key='shopee_tax_review',
        )
        unrelated = order.activity_schedule(
            'mail.mail_activity_data_todo', user_id=accountants[1].id, omni_alert_key='shopeeXtaxXreview:other',
        )
        self.assertNotIn(accountant, legacy.create_uid | legacy.user_id)
        difference = invoice.invoice_line_ids.filtered(lambda line: line.product_id == self.difference)
        self.assertEqual(difference.name, 'Chiết khấu/điều chỉnh giá')
        with self.assertRaises(AccessError):
            order.with_user(salesperson).write({'omni_tax_review_needed': False})
        with self.assertRaises(AccessError):
            invoice.with_user(salesperson).action_omni_approve_tax_and_post()
        with self.assertRaises(UserError):
            invoice.action_omni_approve_tax_and_post()
        invoice.omni_tax_review_resolution = 'discount'
        with patch.object(type(invoice), 'action_post', side_effect=UserError('Forced posting failure')), \
                self.assertRaisesRegex(UserError, 'Forced posting failure'):
            invoice.action_omni_approve_tax_and_post()
        self.assertRecordValues(order, [{
            'omni_tax_review_needed': True,
            'omni_tax_review_reason': 'unknown',
            'omni_tax_review_user_id': False,
            'omni_tax_review_date': False,
        }])
        self.assertEqual(invoice.state, 'draft')
        self.assertEqual(order.sudo().activity_ids.filtered('active'), activities | legacy | unrelated)

        invoice.action_omni_approve_tax_and_post()
        self.assertFalse(order.omni_tax_review_needed)
        self.assertEqual(order.sudo().activity_ids.filtered('active'), unrelated)
        self.assertEqual(order.omni_tax_review_reason, 'discount')
        self.assertEqual(order.omni_tax_review_user_id, accountant)
        self.assertTrue(order.omni_tax_review_date)
        self.assertEqual(invoice.state, 'posted')

    def test_104_negative_difference_reduces_vat_with_the_same_included_rate(self):
        self._enable_invoice_workflow()
        order = self.build(lines=[self.line('A', 108000)], total=107460, status='COMPLETED')
        invoice = self._assert_invoice_held(order)
        difference = invoice.invoice_line_ids.filtered(lambda line: line.product_id == self.difference)
        self.assertEqual(difference.tax_ids, self.tax8)
        self.assertEqual(difference.price_total - difference.price_subtotal, -40)
        self.assertEqual(invoice.amount_tax, 7960)
        self.assertEqual(invoice.amount_total, 107460)

    def test_104_cancelled_order_has_no_difference_line(self):
        self._enable_invoice_workflow()
        order = self.build(lines=[self.line('A', 108000)], total=107500, status='CANCELLED', is_cancelled=True)
        self.assertEqual(order.state, 'cancel')
        self.assertFalse(order.invoice_ids)
        self.assertFalse(order.order_line.filtered(lambda line: line.product_id == self.difference))

    def test_104_partial_return_holds_original_without_adding_difference_line(self):
        self._enable_invoice_workflow()
        self.products['A']._omni_create_mapping(self.integration, '902-0')
        record = self.integration._omni_create_input_record({
            'order_sn': 'SYNTHETIC-PARTIAL-RETURN',
            'order_status': 'COMPLETED',
            'payment_method': 'ShopeePay',
            'buyer_username': 'synthetic-return-buyer',
            'recipient_address': {'name': 'Synthetic return buyer'},
            'total_amount': 106700,
            'order_income': {'seller_return_refund': -1800},
            'buyer_payment_info': {'shopee_voucher': -500, 'ads_voucher_discount': -300},
            'item_list': [{
                'item_id': 902, 'item_name': 'Synthetic return item',
                'model_quantity_purchased': 1, 'model_original_price': 108000,
                'model_discounted_price': 108000,
            }],
        })
        record.update_required = False
        order = self.integration._omni_create_order_from_input(record)
        invoice = self._assert_invoice_held(order)
        self.assertEqual(order.omni_tax_difference, -500)
        self.assertEqual(order.omni_tax_review_reason, 'unknown')
        self.assertFalse(invoice.invoice_line_ids.filtered(lambda line: line.product_id == self.difference))
        self.assertEqual(invoice.amount_total, 108000)
