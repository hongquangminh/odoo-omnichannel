# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,invalid-name,missing-function-docstring,duplicate-code
"""Net-price assertions for Shopee returns."""
import importlib.util
from datetime import date
from pathlib import Path
from unittest.mock import patch

from odoo import fields
from odoo.fields import Command
from odoo.tests import tagged

from odoo.tools import mute_logger

from .common import ShopeeReturnCase


@tagged("post_install", "-at_install")
class TestReturnNetPrice(ShopeeReturnCase):
    """Use whole-dong currency rounding for the original five acceptance cases."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        vnd = env.ref('base.VND')
        vnd.active = True
        cls.pricelist = env['product.pricelist'].create({'name': 'Shopee net price VND', 'currency_id': vnd.id})
        cls.discount_product = env['product.product'].create({
            'name': 'Shopee Discount Product', 'type': 'service', 'taxes_id': [(5, 0, 0)]})
        cls.shopee_store.discount_product_id = cls.discount_product
        vat_account = cls._make_account('SPVAT1', 'Thuế GTGT đầu ra', 'liability_current')
        country = cls.company.account_fiscal_country_id
        group = env['account.tax.group'].create({
            'name': 'VAT', 'company_id': cls.company.id, 'country_id': country.id})
        cls.tax8 = env['account.tax'].create({
            'name': 'Shopee return 8% (đã gồm thuế)', 'amount': 8, 'amount_type': 'percent',
            'type_tax_use': 'sale', 'price_include_override': 'tax_included',
            'country_id': country.id, 'tax_group_id': group.id})
        (cls.tax8.invoice_repartition_line_ids | cls.tax8.refund_repartition_line_ids).filtered(
            lambda r: r.repartition_type == 'tax').account_id = vat_account

    def _product(self, code, item):
        product = self.env['product.product'].create({
            'name': f'Product {code}', 'default_code': code, 'type': 'consu', 'taxes_id': [(5, 0, 0)]})
        self._create_product_mapping(product, item)
        return product

    def _origin(self, order_sn, lines, voucher, tax=None):
        """``lines``: (product, qty, price, item discount) in Shopee order; then the order-level shop voucher."""
        vals = []
        tax_ids = [(6, 0, tax.ids)] if tax else [(5, 0, 0)]
        for product, qty, price, discount in lines:
            vals.append((0, 0, {'product_id': product.id, 'product_uom_qty': qty, 'price_unit': price,
                                'tax_ids': tax_ids}))
            if discount:
                vals.append((0, 0, {'product_id': self.discount_product.id, 'product_uom_qty': 1,
                                    'price_unit': -discount, 'tax_ids': tax_ids,
                                    'name': f'Shopee Discount Product\nDiscount for {product.display_name}'}))
        if voucher:
            vals.append((0, 0, {'product_id': self.discount_product.id, 'product_uom_qty': 1,
                                'price_unit': -voucher, 'tax_ids': tax_ids}))
        order = self._create_order({
            'partner_id': self.partner.id, 'omni_store_id': self.shopee_store.id, 'pricelist_id': self.pricelist.id,
            'order_line': vals})
        order.action_confirm()
        for line in order.order_line:
            line.qty_delivered = line.product_uom_qty
        self._create_order_mapping(order, order_sn)
        return order

    @staticmethod
    def _detail(order_sn, items, **extra):
        detail = {'order_sn': order_sn, 'status': 'ACCEPTED', 'return_solution': 0, 'return_refund_type': 'RRBOC',
                  'reverse_logistics_status': 'LOGISTICS_DELIVERY_DONE',
                  'item': [{'item_id': item, 'model_id': model, 'amount': qty} for item, model, qty in items]}
        detail.update(extra)
        return detail

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_imported_item_discounts_and_free_gift_keep_their_own_value(self, mock_detail):
        paid = self._product('PAID', '701-0')
        retained = self._product('RETAINED', '702-0')
        gift = self._product('GIFT', '703-0')
        origin = self._origin('B8-ORDER', [(paid, 2, 100, 40), (retained, 1, 90, 10), (gift, 1, 50, 50)],
                              voucher=30, tax=self.tax8)
        for line, item in zip(origin.order_line, ['701-0', '701-0-discount', '702-0', '702-0-discount',
                                                  '703-0', '703-0-discount']):
            # The import names discounts with Shopee's listing title, which can differ from Odoo's product name.
            line.write({'omni_external_id': item, 'name': 'Discount: Listing' if item.endswith('-discount')
                        else 'Listing'})
        mock_detail.return_value = self._detail('B8-ORDER', [('701', '0', 1), ('703', '0', 1)])
        return_so = self.shopee_store._shopee_process_return('B8-RETURN')
        self.assertEqual({line.product_id: line.price_unit for line in return_so.order_line}, {paid: 70, gift: 0})
        self.assertEqual(return_so.amount_total, -70)

    def test_credit_note_keeps_the_posted_invoice_tax_after_year_end(self):
        product = self._product('YEAR-END', '704-0')
        product.invoice_policy = 'order'
        origin = self._origin('B8-VAT-ORDER', [(product, 2, 108, 0)], voucher=0, tax=self.tax8)
        year = fields.Date.today().year
        invoice = origin._create_invoices()
        invoice.write({'journal_id': self.sale_journal.id, 'invoice_date': date(year, 12, 30)})
        invoice.action_post()
        return_so = self.make_return(origin, {origin.order_line: 1}, confirm=True)
        return_so.order_line.tax_ids = [Command.clear()]
        refund = return_so._create_invoices(final=True)
        refund.invoice_date = date(year + 1, 1, 2)
        refund.action_post()
        self.assertEqual(refund.omni_return_origin_invoice_id, invoice)
        self.assertEqual(refund.invoice_line_ids.tax_ids, self.tax8)
        self.assertEqual(refund.amount_tax, 8)
        self.assertEqual(refund.amount_total, 108)

    def test_item_discount_survives_discount_product_change(self):
        product = self._product('REFUND-ITEM', 'REFUND-ITEM')
        origin = self._create_order({
            'partner_id': self.partner.id, 'omni_store_id': self.shopee_store.id, 'pricelist_id': self.pricelist.id,
            'order_line': [
                Command.create({
                    'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100,
                    'tax_ids': [Command.clear()], 'omni_external_id': 'REFUND-ITEM',
                }),
                Command.create({
                    'product_id': self.discount_product.id, 'product_uom_qty': 1, 'price_unit': -20,
                    'tax_ids': [Command.clear()], 'omni_external_id': 'REFUND-ITEM-discount',
                }),
            ],
        })
        origin.action_confirm()
        goods_line = origin.order_line.filtered(lambda line: line.product_id == product)
        self.assertEqual(self.shopee_store._shopee_return_net_unit_prices(origin)[goods_line], 80)

        self.shopee_store.discount_product_id = False
        self.assertEqual(self.shopee_store._shopee_return_net_unit_prices(origin)[goods_line], 80)

    def test_voucher_imported_without_multi_tax_survives_discount_product_change(self):
        self.shopee_store.shopee_multi_tax = False
        product = self._product('VOUCHER-ITEM', 'VOUCHER-ITEM')
        origin = self._create_order({
            'partner_id': self.partner.id, 'omni_store_id': self.shopee_store.id, 'pricelist_id': self.pricelist.id,
            'order_line': [Command.create({
                'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100,
                'tax_ids': [Command.clear()], 'omni_external_id': 'VOUCHER-ITEM',
            })],
        })
        disc_vals = self.shopee_store._omni_create_order_discount_line_vals(
            origin, {'discounts': [{'amount': 20.0, 'name': 'Shop voucher'}]}, [],
        )
        self.assertEqual(len(disc_vals), 1)
        self.assertEqual(disc_vals[0].get('omni_tax_alloc_type'), 'voucher')
        origin.write({'order_line': [Command.create({**disc_vals[0], 'tax_ids': [Command.clear()]})]})
        origin.action_confirm()
        goods_line = origin.order_line.filtered(lambda line: line.product_id == product)
        self.assertEqual(self.shopee_store._shopee_return_net_unit_prices(origin)[goods_line], 80)

        self.shopee_store.discount_product_id = False
        self.assertEqual(self.shopee_store._shopee_return_net_unit_prices(origin)[goods_line], 80)

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_case4_voucher_share_of_two_units_comes_back(self, mock_detail):
        product = self._product('99010102', '99010102-0')
        self._origin('SYN-CASE-4-ORDER', [(product, 3, 224000, 0)], voucher=33000)
        mock_detail.return_value = self._detail('SYN-CASE-4-ORDER', [('99010102', '0', 2)])
        return_so = self.shopee_store._shopee_process_return('SYN-CASE-4-RET')
        self.assertEqual(return_so.order_line.price_unit, 213000)
        self.assertEqual(return_so.amount_total, -426000)
        self.assertEqual(return_so.omni_shopee_return_refund_type, 'RRBOC')
        self.assertEqual(return_so.omni_shopee_reverse_logistics_status, 'LOGISTICS_DELIVERY_DONE')

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_case4_with_vat_keeps_the_tax_and_the_net_price(self, mock_detail):
        product = self._product('99010102', '99010102-0')
        self._origin('SYN-CASE-4V-ORDER', [(product, 3, 224000, 0)], voucher=33000, tax=self.tax8)
        mock_detail.return_value = self._detail('SYN-CASE-4V-ORDER', [('99010102', '0', 2)])
        return_so = self.shopee_store._shopee_process_return('SYN-CASE-4V-RET')
        self.assertEqual(return_so.order_line.tax_ids, self.tax8)
        self.assertEqual(return_so.order_line.price_unit, 213000)
        self.assertEqual(return_so.amount_total, -426000)
        self.assertEqual(return_so.amount_tax, -31556)   # 426,000 x 8/108 = 31,555.56

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_case5_item_discounts_and_voucher_share(self, mock_detail):
        first_product = self._product('99010101', '99010101-0')
        second_product = self._product('99010102', '99010102-0')
        third_product = self._product('99010103', '99010103-0')
        self._origin('SYN-CASE-5-ORDER', [(first_product, 1, 307000, 5700), (second_product, 1, 226000, 4200),
                                          (third_product, 1, 226000, 4200)], voucher=31000)
        mock_detail.return_value = self._detail('SYN-CASE-5-ORDER', [('99010101', '0', 1), ('99010103', '0', 1)])
        return_so = self.shopee_store._shopee_process_return('SYN-CASE-5-RET')
        prices = {line.product_id: line.price_unit for line in return_so.order_line}
        # voucher split 12,539 / 9,231 / 9,230 (rounded per line, remainder on the last line); Shopee's own split is
        # 12,539 / 9,230 / 9,231, so the third product comes out 1 dong above Shopee's 212,569 (within the tolerance)
        self.assertEqual(prices, {first_product: 288761, third_product: 212570})
        self.assertEqual(return_so.amount_total, -501331)
        self.assertNotIn(second_product, return_so.order_line.product_id)

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    @mute_logger('odoo.addons.omni_shopee_return.models.sale_order_line_return')
    def test_draft_return_is_repriced_and_tracks_logistics_on_update(self, mock_detail):
        product = self._product('99010102', '99010102-0')
        origin = self._origin('UPD-1', [(product, 3, 224000, 0)], voucher=33000)
        return_so = self._create_order({
            'omni_is_return': True, 'omni_return_origin_id': origin.id, 'partner_id': origin.partner_id.id,
            'omni_shopee_return_sn': 'UPD-R1',
            'order_line': [(0, 0, {'omni_origin_line_id': origin.order_line[0].id, 'product_id': product.id,
                                   'product_uom_qty': -2, 'price_unit': 224000, 'tax_ids': [(5, 0, 0)]})]})
        return_so._shopee_set_return_status('ACCEPTED')
        mock_detail.return_value = self._detail('UPD-1', [('99010102', '0', 2)], return_refund_type='RRAOC',
                                                reverse_logistics_status='LOGISTICS_REQUEST_CANCELED')
        self.assertEqual(self.shopee_store._shopee_process_return('UPD-R1'), return_so)
        self.assertEqual(return_so.order_line.price_unit, 213000)
        self.assertEqual(return_so.omni_shopee_return_refund_type, 'RRAOC')
        self.assertEqual(return_so.omni_shopee_reverse_logistics_status, 'LOGISTICS_REQUEST_CANCELED')
        return_so.action_confirm()
        return_so.order_line.price_unit = 1
        self.shopee_store._shopee_process_return('UPD-R1')
        self.assertEqual(return_so.order_line.price_unit, 1, 'a confirmed return is never repriced')

    def test_price_correction_line_kept_out_of_voucher_split(self):
        p1 = self._product('DIFF-1', 'DIFF-1-0')
        p2 = self._product('DIFF-2', 'DIFF-2-0')
        pos_diff = self.env['product.product'].create({
            'name': 'Positive Price Diff',
            'type': 'service',
            'taxes_id': [(5, 0, 0)],
        })
        self.shopee_store.positive_price_difference_product_id = pos_diff
        origin = self._origin(
            'TEST-DIFF-SO',
            [(p1, 1, 100000, 0), (p2, 1, 100000, 0), (pos_diff, 1, 5000, 0)],
            voucher=20000,
        )
        p1_line = origin.order_line.filtered(lambda line: line.product_id == p1)
        p2_line = origin.order_line.filtered(lambda line: line.product_id == p2)
        diff_line = origin.order_line.filtered(lambda line: line.product_id == pos_diff)
        prices = self.shopee_store._shopee_return_net_unit_prices(origin)
        self.assertEqual(len(prices), 2)
        self.assertNotIn(diff_line, prices)
        self.assertEqual(prices[p1_line], 90000)
        self.assertEqual(prices[p2_line], 90000)

    def test_price_difference_marker_kept_out_after_shop_setting_change(self):
        p1 = self._product('DIFFM-1', 'DIFFM-1-0')
        old_diff, new_diff = self.env['product.product'].create([
            {'name': name, 'type': 'service', 'taxes_id': [(5, 0, 0)]}
            for name in ('Old Marked Diff', 'New Marked Diff')
        ])
        self.shopee_store.positive_price_difference_product_id = old_diff
        origin = self._origin('TEST-DIFFM-SO', [(p1, 1, 100000, 0), (old_diff, 1, 5000, 0)], voucher=10000)
        p1_line = origin.order_line.filtered(lambda line: line.product_id == p1)
        diff_line = origin.order_line.filtered(lambda line: line.product_id == old_diff)
        diff_line.omni_tax_alloc_type = 'price_difference'

        self.shopee_store.positive_price_difference_product_id = new_diff
        prices = self.shopee_store._shopee_return_net_unit_prices(origin)
        self.assertEqual(list(prices), [p1_line])
        self.assertEqual(prices[p1_line], 90000)

    def _migrate_discounts(self, origin):
        self.env.flush_all()
        mig_path = (
            Path(__file__).resolve().parents[2]
            / 'omni_shopee' / 'migrations' / '20.0.1.0.12' / 'post-mark-historical-vouchers.py'
        )
        spec = importlib.util.spec_from_file_location('post_mark_historical_vouchers', mig_path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        migration.migrate(self.env.cr, '20.0.1.0.11')
        origin.order_line.invalidate_recordset(['omni_tax_alloc_type', 'omni_external_id'])

    def test_migration_keeps_order_voucher_when_its_name_contains_the_last_item(self):
        product_a = self._product('VCH-A', '811-0')
        product_b = self._product('VCH-B', '812-0')
        origin = self._origin('MIG-VCH-2P', [(product_a, 1, 100, 0), (product_b, 1, 100, 0)], voucher=20)
        first, last, voucher = origin.order_line
        last.write({'name': 'Voucher', 'omni_external_id': '812-0'})
        voucher.name = 'Shopee Seller Voucher'
        self._migrate_discounts(origin)

        self.assertFalse(voucher.omni_external_id)
        self.assertEqual(voucher.omni_tax_alloc_type, 'voucher')
        self.shopee_store.discount_product_id = False
        prices = self.shopee_store._shopee_return_net_unit_prices(origin)
        self.assertEqual((prices[first], prices[last]), (90, 90))

    def test_migration_preserves_multiline_item_discounts_without_skus(self):
        product_a = self._product('MUG', '821-0')
        product_b = self._product('CUP', '822-0')
        product_a.write({'name': 'Mug\nSet', 'default_code': False})
        product_b.default_code = False
        origin = self._origin('MIG-MULTILINE', [(product_a, 1, 100, 20), (product_b, 1, 100, 10)], voucher=0)
        first, discount_a, last, discount_b = origin.order_line
        last.name = 'Cup\nSet'
        discount_b.name = f'Discount: {last.name}'
        self._migrate_discounts(origin)

        self.assertEqual(discount_a.omni_external_id, f'legacy-line-{first.id}-discount')
        self.assertEqual(discount_b.omni_external_id, f'legacy-line-{last.id}-discount')
        self.shopee_store.discount_product_id = False
        prices = self.shopee_store._shopee_return_net_unit_prices(origin)
        self.assertEqual((prices[first], prices[last]), (80, 90))

    def test_voucher_migration_preserves_legacy_item_discount_return_price(self):
        product_a = self._product('LEG-A', '801-0')
        product_b = self._product('LEG-B', '802-0')
        origin = self._origin('MIG-LEG-2P', [(product_a, 1, 100, 20), (product_b, 1, 100, 0)], voucher=0)
        line_a = origin.order_line.filtered(lambda line: line.product_id == product_a)
        line_b = origin.order_line.filtered(lambda line: line.product_id == product_b)
        legacy_disc = origin.order_line.filtered(lambda line: line.product_id == self.discount_product)

        self._migrate_discounts(origin)

        self.assertFalse(legacy_disc.omni_tax_alloc_type)
        self.assertEqual(legacy_disc.omni_external_id, f'legacy-line-{line_a.id}-discount')
        prices = self.shopee_store._shopee_return_net_unit_prices(origin)
        self.assertEqual(prices[line_a], 80)
        self.assertEqual(prices[line_b], 100)

        # Changing discount_product_id later still preserves the legacy item discount attribution.
        self.shopee_store.discount_product_id = False
        prices_after = self.shopee_store._shopee_return_net_unit_prices(origin)
        self.assertEqual(prices_after[line_a], 80)
        self.assertEqual(prices_after[line_b], 100)
