# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,invalid-name,import-error,no-name-in-module,missing-function-docstring
"""Profit and loss report: AC-FIN-01 (revenue and fees), AC-FIN-02 (returns), AC-FIN-03 (COGS), access, volume."""
import importlib.util
import re
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch

from lxml.etree import fromstring

from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import new_test_user
from odoo.fields import Command

from odoo.addons.omni_shopee_payment.tests.escrow_fixtures import ESCROW_FIXTURES
from odoo.addons.omni_shopee_wallet.const import T_ADJ_CENTER, T_ESCROW_ADD, T_FSF, T_RETURN_COMP, T_WD_COMPLETED

from ..models.omni_shopee_pnl_report import WALLET_ROW_OFFSET
from .common import PnlCase

# the two escrow fixtures the payment module ships; read by position, not retyped
SETTLED_SN, OTHER_SN = list(ESCROW_FIXTURES)[:2]


@tagged('post_install', '-at_install')
class TestPnlRevenueAndFees(PnlCase):
    """AC-FIN-01: revenue without VAT and the fees of the settled escrow, once."""

    def test_settled_order_profit(self):
        order, escrow = self.settle_escrow(SETTLED_SN)
        row = self.row(order)
        amount = self.invoice_amount(SETTLED_SN)
        self.assertEqual(row.id, order.id)
        self.assertEqual(row.gross_revenue, amount)
        self.assertEqual(row.net_revenue, amount)
        self.assertEqual(row.total_fees, escrow.fee_total)
        self.assertGreater(row.total_fees, 0)
        self.assertEqual(row.net_profit, row.net_revenue - row.total_fees)
        self.assertFalse(row.unsettled_escrow)
        self.assertEqual(row.escrow_id, escrow)
        self.assertEqual(row.order_sn, SETTLED_SN)
        self.assertEqual(row.store_id, self.shopee_store)
        self.assertEqual(row.period_date, order.invoice_ids.invoice_date)
        self.assertEqual(row.release_time, escrow.release_time)

    def test_tax_included_price_without_discount(self):
        order = self.make_order('FIN-VAT', 110)
        order.order_line.tax_ids = self._included_vat()
        row = self.row(order)
        self.assertEqual(row.gross_revenue, 100)
        self.assertEqual(row.seller_discount, 0)

    def test_only_goods_and_shop_discounts_affect_revenue(self):
        order, escrow = self.settle_escrow(SETTLED_SN)
        tax = self._included_vat()
        order.order_line.write({'price_unit': 110, 'tax_ids': [Command.set(tax.ids)], 'discount': 10})
        voucher, correction, fallback = self.env['product.product'].create([
            {'name': name, 'type': 'service', 'taxes_id': [Command.clear()]}
            for name in ('Shop voucher', 'Order correction', 'Fallback item')
        ])
        self.shopee_store.write({
            'discount_product_id': voucher.id, 'positive_price_difference_product_id': correction.id,
            'fallback_product_id': fallback.id,
        })
        carrier = self.env['delivery.carrier'].create({'name': 'Report carrier', 'product_id': self.product.id})
        order.set_delivery_line(carrier, 50)
        order.write({'order_line': [
            Command.create({'product_id': voucher.id, 'price_unit': -11, 'tax_ids': [Command.set(tax.ids)]}),
            Command.create({'product_id': correction.id, 'price_unit': 23}),
            Command.create({'product_id': fallback.id, 'price_unit': -3}),
            Command.create({'product_id': fallback.id, 'price_unit': 5, 'omni_external_id': 'FIN-ITEM'}),
        ]})
        escrow._sudo_unfrozen().write({'voucher_from_shopee': 17, 'coins': 9, 'line_ids': [
            Command.clear(),
            Command.create({'label': 'Seller shipping', 'fee_type': 'shipping', 'amount': 7}),
            Command.create({'label': 'Marketplace adjustment', 'fee_type': 'adjustment', 'amount': 2}),
        ]})
        row = self.row(order)
        self.assertEqual(row.gross_revenue, 105)
        self.assertEqual(row.seller_discount, 20)
        self.assertEqual(row.net_revenue, 85)
        self.assertEqual(row.fee_shipping, 7)
        self.assertEqual(row.fee_adjustment, 2)
        self.assertEqual(row.total_fees, 9)

    def test_price_difference_marker_survives_shop_setting_change(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        old_diff, new_diff = self.env['product.product'].create([
            {'name': name, 'type': 'service', 'taxes_id': [Command.clear()]}
            for name in ('Old Price Diff', 'New Price Diff')
        ])
        self.shopee_store.positive_price_difference_product_id = old_diff
        order.write({'order_line': [
            Command.create({
                'product_id': old_diff.id, 'price_unit': 25000,
                'tax_ids': [Command.clear()], 'omni_tax_alloc_type': 'price_difference',
            }),
        ]})
        before = self.row(order)
        gross_before, profit_before = before.gross_revenue, before.net_profit

        self.shopee_store.positive_price_difference_product_id = new_diff
        after = self.row(order)
        self.assertEqual(after.gross_revenue, gross_before)
        self.assertEqual(after.net_profit, profit_before)

    def test_voucher_discount_survives_discount_product_change(self):
        voucher = self.env['product.product'].create({
            'name': 'Shop voucher', 'type': 'service', 'taxes_id': [Command.clear()],
        })
        self.shopee_store.discount_product_id = voucher
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'company_id': self.company.id, 'warehouse_id': self.warehouse.id,
            'omni_store_id': self.shopee_store.id, 'pricelist_id': self.company_pricelist.id,
            'order_line': [
                Command.create({
                    'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 100,
                    'tax_ids': [Command.clear()], 'omni_external_id': 'REPORT-ITEM',
                }),
                Command.create({
                    'product_id': voucher.id, 'product_uom_qty': 1, 'price_unit': -20,
                    'tax_ids': [Command.clear()], 'omni_tax_alloc_type': 'voucher',
                    'omni_tax_alloc_base': 100, 'omni_tax_alloc_ref': 'Shop voucher',
                }),
            ],
        })
        order.action_confirm()
        row = self.row(order)
        self.assertEqual((row.gross_revenue, row.seller_discount, row.net_revenue), (100, 20, 80))

        self.shopee_store.discount_product_id = False
        row = self.row(order)
        self.assertEqual((row.gross_revenue, row.seller_discount, row.net_revenue), (100, 20, 80))

    def test_voucher_imported_without_multi_tax_survives_discount_product_change(self):
        voucher = self.env['product.product'].create({
            'name': 'Shop voucher off', 'type': 'service', 'taxes_id': [Command.clear()],
        })
        self.shopee_store.write({'shopee_multi_tax': False, 'discount_product_id': voucher.id})
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'company_id': self.company.id, 'warehouse_id': self.warehouse.id,
            'omni_store_id': self.shopee_store.id, 'pricelist_id': self.company_pricelist.id,
            'order_line': [Command.create({
                'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 100,
                'tax_ids': [Command.clear()], 'omni_external_id': 'REPORT-MULTI-OFF',
            })],
        })
        disc_vals = self.shopee_store._omni_create_order_discount_line_vals(
            order, {'discounts': [{'amount': 20.0, 'name': 'Shop voucher'}]}, [],
        )
        self.assertEqual(disc_vals[0].get('omni_tax_alloc_type'), 'voucher')
        order.write({'order_line': [Command.create({**disc_vals[0], 'tax_ids': [Command.clear()]})]})
        order.action_confirm()
        row = self.row(order)
        self.assertEqual((row.gross_revenue, row.seller_discount, row.net_revenue), (100, 20, 80))

        self.shopee_store.discount_product_id = False
        row = self.row(order)
        self.assertEqual((row.gross_revenue, row.seller_discount, row.net_revenue), (100, 20, 80))

    def test_legacy_item_discount_survives_discount_product_change_after_migration(self):
        discount = self.env['product.product'].create({
            'name': 'Legacy item discount', 'type': 'service', 'taxes_id': [Command.clear()],
        })
        other_product = self.env['product.product'].create({
            'name': 'Legacy item B', 'type': 'consu', 'taxes_id': [Command.clear()],
        })
        self.shopee_store.discount_product_id = discount
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'company_id': self.company.id, 'warehouse_id': self.warehouse.id,
            'omni_store_id': self.shopee_store.id, 'pricelist_id': self.company_pricelist.id,
            'order_line': [
                Command.create({
                    'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 100,
                    'tax_ids': [Command.clear()], 'sequence': 1,
                }),
                Command.create({
                    'product_id': discount.id, 'product_uom_qty': 1, 'price_unit': -20,
                    'name': f'Shopee Discount Product\nDiscount for {self.product.display_name}',
                    'tax_ids': [Command.clear()], 'sequence': 2,
                }),
                Command.create({
                    'product_id': other_product.id, 'product_uom_qty': 1, 'price_unit': 100,
                    'tax_ids': [Command.clear()], 'sequence': 3,
                }),
            ],
        })
        order.action_confirm()
        row = self.row(order)
        self.assertEqual((row.gross_revenue, row.seller_discount, row.net_revenue), (200, 20, 180))

        self.env.flush_all()
        mig_path = (
            Path(__file__).resolve().parents[2]
            / 'omni_shopee' / 'migrations' / '20.0.1.0.12' / 'post-mark-historical-vouchers.py'
        )
        spec = importlib.util.spec_from_file_location('post_mark_historical_vouchers', mig_path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        migration.migrate(self.env.cr, '20.0.1.0.11')
        order.order_line.invalidate_recordset(['omni_tax_alloc_type', 'omni_external_id'])

        self.shopee_store.discount_product_id = False
        row = self.row(order)
        self.assertEqual((row.gross_revenue, row.seller_discount, row.net_revenue), (200, 20, 180))

    def _included_vat(self):
        group = self.env['account.tax.group'].create({'name': 'Report VAT', 'company_id': self.company.id})
        return self.env['account.tax'].create({
            'name': 'Report VAT included', 'amount': 10, 'type_tax_use': 'sale',
            'price_include_override': 'tax_included', 'company_id': self.company.id, 'tax_group_id': group.id,
        })

    def test_fee_columns_add_up(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        row = self.row(order)
        columns = ('fee_commission', 'fee_service', 'fee_transaction', 'fee_ams', 'fee_shipping',
                   'fee_return_shipping', 'fee_other', 'fee_adjustment')
        self.assertEqual(sum(row[column] for column in columns), row.total_fees)

    def test_order_without_settled_escrow_has_no_fees(self):
        order = self.make_order('NOESCROW1', 550000)
        self.invoice(order)
        row = self.row(order)
        self.assertTrue(row.unsettled_escrow)
        self.assertEqual(row.total_fees, 0)
        self.assertEqual(row.net_profit, 550000)

    def test_two_settled_orders_two_rows(self):
        first, _escrow = self.settle_escrow(SETTLED_SN)
        second, _escrow = self.settle_escrow(OTHER_SN)
        self.env.flush_all()
        rows = self.Report.search([('order_id', 'in', (first | second).ids)])
        self.assertEqual(len(rows), 2)
        total = self.Report._read_group([('order_id', 'in', (first | second).ids)], [], ['net_profit:sum'])
        self.assertEqual(total[0][0], sum(rows.mapped('net_profit')))

    def test_default_period_is_invoice_date_and_release_filter_stays(self):
        order, escrow = self.settle_escrow(SETTLED_SN)
        row = self.row(order)
        self.assertEqual(row.period_date, order.invoice_ids.invoice_date)
        found = self.Report.search([('release_time', '=', escrow.release_time), ('order_id', '=', order.id)])
        self.assertEqual(found, row)

    def test_period_falls_back_to_order_date_without_invoice(self):
        order = self.make_order('NOINVOICE1', 110000)
        row = self.row(order)
        self.assertFalse(row.invoice_date)
        self.assertTrue(row.period_date)


@tagged('post_install', '-at_install')
class TestPnlCurrency(PnlCase):
    """Company currency on every row and no raw aggregate across currencies."""

    def _foreign_pricelist(self):
        currency = self.env.ref('base.EUR') if self.company.currency_id.name != 'EUR' else self.env.ref('base.USD')
        currency.active = True
        start = self.shopee_store.shopee_escrow_start_date
        self.env['res.currency.rate'].create([
            {'currency_id': currency.id, 'company_id': self.company.id,
             'name': start.replace(month=month, day=2), 'rate': rate}
            for month, rate in ((1, 0.5), (2, 0.25))
        ])
        return self.env['product.pricelist'].create({
            'name': 'Report foreign pricelist', 'currency_id': currency.id, 'company_id': self.company.id,
        })

    def test_foreign_order_and_return_use_their_own_dates(self):
        pricelist = self._foreign_pricelist()
        order = self.stock_order('FIN-FX', price=100, pricelist=pricelist)
        start = self.shopee_store.shopee_escrow_start_date
        order.date_order = start.replace(month=1, day=3)
        ret = self.partial_return(order, 1)
        ret.date_order = start.replace(month=2, day=3)
        order.order_line.discount = 10
        row = self.row(order)
        self.assertEqual(row.currency_id, self.company.currency_id)
        self.assertEqual(row.gross_revenue, 400)
        self.assertEqual(row.seller_discount, 40)
        self.assertEqual(row.returns, 400)
        self.assertEqual(row.net_cogs, 63000)

    def test_foreign_escrow_and_wallet_use_accounting_dates(self):
        pricelist = self._foreign_pricelist()
        rate_date = self.shopee_store.shopee_escrow_start_date + timedelta(days=1)
        order, escrow = self.settle_escrow(SETTLED_SN, release_time=datetime.combine(rate_date, time(18)))
        currency = pricelist.currency_id
        escrow._sudo_unfrozen().write({'currency_id': currency.id})
        self.env['res.currency.rate'].create({
            'currency_id': currency.id, 'company_id': self.company.id, 'name': rate_date, 'rate': 0.125,
        })
        tx = self.make_tx(T_FSF, -3, order_sn=SETTLED_SN)
        tx.write({'currency_id': currency.id, 'order_id': order.id})
        row = self.row(order)
        self.assertEqual(row.total_fees, escrow.fee_total * 8)
        self.assertEqual(row.wallet_fsf, 24)
        tx.order_id = False
        self.row(order)
        wallet_row = self.Report.search([('source', '=', 'wallet'), ('store_id', '=', self.shopee_store.id)])
        self.assertEqual(wallet_row.currency_id, self.company.currency_id)
        self.assertEqual(wallet_row.wallet_fsf, 24)

    def test_shop_local_day_uses_the_rate_effective_that_day(self):
        currency = self.env.ref('base.EUR') if self.company.currency_id.name != 'EUR' else self.env.ref('base.USD')
        currency.active = True
        day1 = self.shopee_store.shopee_escrow_start_date
        day2 = day1 + timedelta(days=1)
        self.env['res.currency.rate'].create([
            {'currency_id': currency.id, 'company_id': self.company.id, 'name': day1, 'rate': 0.5},
            {'currency_id': currency.id, 'company_id': self.company.id, 'name': day2, 'rate': 0.25},
        ])
        pricelist = self.env['product.pricelist'].create({
            'name': 'Report shop-TZ pricelist', 'currency_id': currency.id, 'company_id': self.company.id,
        })
        # 18:00 UTC on day 1 is 01:00 ICT on day 2 for Asia/Ho_Chi_Minh.
        cutoff = datetime.combine(day1, time(18))
        fx_order = self.make_order('FIN-FX-TZ', 100, pricelist=pricelist)
        fx_order.date_order = cutoff
        ret = self.make_return(fx_order, 'FIN-FX-TZ-RET')
        ret.date_order = cutoff
        fx_row = self.row(fx_order)
        self.assertEqual(fx_row.gross_revenue, 400)
        self.assertEqual(fx_row.returns, 400)
        order, escrow = self.settle_escrow(SETTLED_SN, release_time=cutoff)
        escrow._sudo_unfrozen().write({'currency_id': currency.id})
        tx = self.make_tx(T_FSF, -3, order_sn=SETTLED_SN)
        tx.write({'currency_id': currency.id, 'order_id': order.id, 'local_date': day2})
        row = self.row(order)
        self.assertEqual(row.total_fees, escrow.fee_total * 4)
        self.assertEqual(row.wallet_fsf, 12)

    def test_two_company_currencies_are_not_summed_together(self):
        pricelist = self._foreign_pricelist()
        self.company_b.currency_id = pricelist.currency_id
        first = self.make_order('FIN-COMPANY-A', 50)
        company_b = self.env['sale.order'].with_company(self.company_b)
        second = company_b.create({
            'partner_id': self.partner.id, 'company_id': self.company_b.id, 'omni_store_id': self.foreign_store.id,
            'order_line': [Command.create({'product_id': self.product.id, 'price_unit': 20})],
        })
        second.action_confirm()
        self.assertEqual(self.row(first).currency_id, self.company.currency_id)
        self.assertEqual(self.row(second).currency_id, self.company_b.currency_id)
        domain = [('order_id', 'in', (first | second).ids)]
        amounts = dict(self.Report._read_group(domain, ['currency_id'], ['gross_revenue:sum']))
        self.assertEqual(amounts, {self.company.currency_id: 50, self.company_b.currency_id: 20})
        self.assertEqual(self.Report._read_group(domain, [], ['gross_revenue:sum', 'gross_revenue:sum_currency']),
                         [(False, False)])


@tagged('post_install', '-at_install')
class TestPnlCogs(PnlCase):
    """AC-FIN-03: COGS from the stock valuation of Odoo, never from the Shopee escrow."""

    def test_net_cogs_from_stock_valuation(self):
        order = self.stock_order('COGS1', qty=2, price=110000)
        row = self.row(order)
        self.assertEqual(row.net_cogs, 126000)
        self.assertFalse(row.missing_cogs)
        self.assertEqual(row.gross_profit, 220000 - 126000)

    def test_missing_cogs_flags_zero_cost_line_alongside_valued_line(self):
        zero_product = self.env['product.product'].create({
            'name': 'Report zero-cost item', 'is_storable': True, 'categ_id': self.category.id,
            'standard_price': 0, 'list_price': 110000, 'invoice_policy': 'delivery',
            'company_id': self.company.id, 'taxes_id': [Command.clear()], 'supplier_taxes_id': [Command.clear()],
        })
        self.receive_stock(10, self.stock_product.standard_price)
        self.receive_stock(10, 0, product=zero_product)
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'company_id': self.company.id,
            'warehouse_id': self.warehouse.id, 'omni_store_id': self.shopee_store.id,
            'pricelist_id': self.company_pricelist.id,
            'order_line': [
                Command.create({'product_id': self.stock_product.id, 'product_uom_qty': 1, 'price_unit': 110000,
                                'tax_ids': [Command.clear()]}),
                Command.create({'product_id': zero_product.id, 'product_uom_qty': 1, 'price_unit': 110000,
                                'tax_ids': [Command.clear()]}),
            ],
        })
        order.action_confirm()
        order._omni_create_mapping(self.shopee_store, 'COGS-ZERO')
        self.validate_picking(order.picking_ids)
        row = self.row(order)
        self.assertEqual(row.net_cogs, 63000)
        self.assertTrue(row.missing_cogs)

    def test_missing_cogs_false_when_all_delivered_lines_have_cost(self):
        second_product = self.env['product.product'].create({
            'name': 'Report second costed item', 'is_storable': True, 'categ_id': self.category.id,
            'standard_price': 25000, 'list_price': 110000, 'invoice_policy': 'delivery',
            'company_id': self.company.id, 'taxes_id': [Command.clear()], 'supplier_taxes_id': [Command.clear()],
        })
        self.receive_stock(10, self.stock_product.standard_price)
        self.receive_stock(10, second_product.standard_price, product=second_product)
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'company_id': self.company.id,
            'warehouse_id': self.warehouse.id, 'omni_store_id': self.shopee_store.id,
            'pricelist_id': self.company_pricelist.id,
            'order_line': [
                Command.create({'product_id': self.stock_product.id, 'product_uom_qty': 1, 'price_unit': 110000,
                                'tax_ids': [Command.clear()]}),
                Command.create({'product_id': second_product.id, 'product_uom_qty': 1, 'price_unit': 110000,
                                'tax_ids': [Command.clear()]}),
            ],
        })
        order.action_confirm()
        order._omni_create_mapping(self.shopee_store, 'COGS-ALL-COSTED')
        self.validate_picking(order.picking_ids)
        row = self.row(order)
        self.assertEqual(row.net_cogs, 88000)
        self.assertFalse(row.missing_cogs)

    def test_missing_cogs_is_flagged_not_invented(self):
        order = self.stock_order('COGS2', deliver=False)
        row = self.row(order)
        self.assertEqual(row.net_cogs, 0)
        self.assertTrue(row.missing_cogs)

    def test_shopee_cost_of_goods_sold_is_never_the_cogs(self):
        order, escrow = self.settle_escrow(SETTLED_SN)
        self.assertTrue(escrow.cost_of_goods_sold, 'the escrow carries Shopee\'s goods value')
        row = self.row(order)
        self.assertEqual(row.net_cogs, 0)
        self.assertTrue(row.missing_cogs)

    def test_return_nets_revenue_and_cogs(self):
        order = self.stock_order('COGS3', qty=2, price=110000)
        self.invoice(order)
        ret = self.make_return(order, 'RET-COGS3', status='REFUND_PAID', confirm=True)
        for picking in ret.picking_ids.filtered(lambda p: p.state not in ('done', 'cancel')):
            self.validate_picking(picking)
        row = self.row(order)
        self.assertEqual(row.returns, 220000)
        self.assertEqual(row.net_revenue, 0)
        self.assertEqual(row.net_cogs, 0, 'the goods came back to stock')
        self.assertEqual(self.Report.search_count([('order_id', '=', ret.id)]), 0, 'a return is not a sale')

    def test_partial_return_cogs_is_outgoing_minus_incoming_and_positive(self):
        """stock_move.value is negative going out and positive coming in: Net COGS is the cost still sold."""
        order = self.stock_order('COGS5', qty=3, price=110000)
        out_moves = order.order_line.move_ids.filtered(lambda m: m.is_out)
        self.assertEqual(sum(out_moves.mapped('value')), -3 * 63000, 'the delivery is stored negative')
        self.assertEqual(self.row(order).net_cogs, 3 * 63000)
        ret = self.partial_return(order, 1)
        in_moves = ret.order_line.move_ids.filtered(lambda m: m.is_in)
        self.assertEqual(sum(in_moves.mapped('value')), 63000, 'the receipt is stored positive')
        row = self.row(order)
        self.assertEqual(row.net_cogs, 2 * 63000, 'delivered value minus returned value')
        self.assertGreater(row.net_cogs, 0)
        self.assertFalse(row.missing_cogs)

    def test_failed_cod_loss_is_a_separate_line(self):
        order = self.stock_order('COGS4', qty=1, price=110000)
        order._omni_cod_status_internal().write({'omni_cod_status': 'failed_loss'})
        row = self.row(order)
        self.assertEqual(row.gross_revenue, 0)
        self.assertEqual(row.net_revenue, 0)
        self.assertEqual(row.net_cogs, 0)
        self.assertEqual(row.failed_loss, 63000)
        self.assertEqual(row.net_profit, -63000)

    def test_mto_production_finished_move_does_not_cancel_delivery_cogs(self):
        """Issue #247: the finished move of a manufacturing order carries the sale line; it must not cancel the COGS."""
        if 'mrp.production' not in self.env:
            self.skipTest('mrp is not installed')
        order = self.stock_order('COGS-MTO', deliver=True)
        mo = self.env['mrp.production'].create({
            'product_id': self.stock_product.id, 'product_qty': 2,
            'uom_id': self.stock_product.uom_id.id, 'company_id': self.company.id,
            'picking_type_id': self.warehouse.manu_type_id.id,
        })
        production_location = self.env['stock.location'].search(
            [('usage', '=', 'production'), ('company_id', 'in', (self.company.id, False))], limit=1)
        finished_move = self.env['stock.move'].create({
            'product_id': self.stock_product.id, 'product_uom_qty': 2, 'quantity': 2,
            'uom_id': self.stock_product.uom_id.id, 'company_id': self.company.id,
            'location_id': production_location.id, 'location_dest_id': self.warehouse.lot_stock_id.id,
            'production_id': mo.id, 'sale_line_id': order.order_line[:1].id,
            'value_manual': 126000, 'price_unit': 63000,
        })
        finished_move._action_confirm()
        finished_move.picked = True
        finished_move._action_done()
        self.assertEqual(finished_move.state, 'done')
        self.assertTrue(finished_move.is_in)
        self.assertEqual(finished_move.production_id, mo)
        self.assertEqual(finished_move.sale_line_id, order.order_line[:1])
        self.assertEqual(finished_move.value, 126000)
        row = self.row(order)
        self.assertEqual(row.net_cogs, 126000, 'the finished move must not cancel the delivered cost')
        self.assertFalse(row.missing_cogs)


@tagged('post_install', '-at_install')
class TestPnlWallet(PnlCase):
    """AC-FIN-02: wallet money enters once, and the lines that duplicate the escrow stay out."""

    def test_wallet_dirty_dates_follow_move_company(self):
        companies = self.company | self.company_b
        account = self.env['account.account'].create({
            'name': 'Shared clearing', 'account_type': 'asset_current', 'company_ids': [Command.set(companies.ids)],
            'code_mapping_ids': [Command.create({'company_id': company.id, 'code': 'PNLSHARED'})
                                 for company in companies],
        })
        self.wallet.default_account_id = account
        foreign_journal = self.env['account.journal'].with_company(self.company_b).create({
            'name': 'Other wallet', 'code': 'PNLB', 'type': 'bank', 'default_account_id': account.id,
        })
        journals = self.wallet | foreign_journal
        (journals.inbound_payment_method_line_ids | journals.outbound_payment_method_line_ids).write(
            {'payment_account_id': account.id})
        self.enable_sync()
        # The second store only needs to participate in dirty-date marking.
        with patch.object(type(self.foreign_store), '_shopee_wallet_enable_errors', return_value=[]):
            self.foreign_store.write({
                'shopee_wallet_journal_id': foreign_journal.id, 'shopee_wallet_sync_enabled': True,
            })
        posted_date = self.shopee_store.shopee_wallet_start_date
        new_date = posted_date + timedelta(days=1)
        move = self.env['account.move'].with_company(self.company).create({
            'journal_id': self.wallet.id, 'date': posted_date,
            'line_ids': [Command.create({'account_id': account.id, 'debit': 1}),
                         Command.create({'account_id': self.adjust.id, 'credit': 1})],
        })
        move.action_post()
        move.with_context(skip_readonly_check=True).write({'date': new_date})

        marks = self.env['omni.shopee.wallet.dirty.date'].sudo().search([
            ('store_id', 'in', (self.shopee_store | self.foreign_store).ids),
        ])
        self.assertCountEqual([(mark.store_id, mark.date) for mark in marks], [
            (self.shopee_store, posted_date), (self.shopee_store, posted_date), (self.shopee_store, new_date),
        ])

    def test_fsf_and_compensation_reach_the_order(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        before = self.row(order).net_profit
        for ttype, amount in ((T_FSF, -7300), (T_ADJ_CENTER, 3300), (T_RETURN_COMP, 2000)):
            tx = self.make_tx(ttype, amount, order_sn=SETTLED_SN)
            tx._process_one()
            self.assertEqual(tx.order_id, order)
        row = self.row(order)
        self.assertEqual(row.wallet_fsf, 7300)
        self.assertEqual(row.wallet_compensation, 5300)
        self.assertEqual(row.net_profit, before - 7300 + 5300)

    def test_manual_fee_and_return_compensation_count_once(self):
        order = self.stock_order(SETTLED_SN)
        returned = self.partial_return(order, 1)
        before = self.row(order).net_profit
        self.wallet.outbound_payment_method_line_ids[:1].payment_account_id = self.outstanding
        fee = self.make_tx(T_FSF, -12000, order_sn=SETTLED_SN)
        fee._process_one()
        self.assertEqual(fee.review_kind, 'config')
        fee.with_user(self.accountant).action_mark_manual('Booked by hand')
        self.assertEqual(fee.order_id, order)
        compensation = self.make_tx(T_RETURN_COMP, 2000)
        compensation.order_id = returned
        compensation._to_review('config', 'Check wallet configuration')
        compensation.with_user(self.accountant).action_mark_manual('Booked by hand')

        row = self.row(order)
        self.assertEqual((row.wallet_fsf, row.wallet_compensation), (12000, 2000))
        self.assertEqual(row.net_profit, before - 12000 + 2000)
        self.assertFalse(self.Report.search([('source', '=', 'wallet'), ('store_id', '=', self.shopee_store.id)]))
        self.assertFalse((fee | compensation).booking_ids)

    def test_manual_adjustment_without_order_counts_once(self):
        zero = self.make_tx(T_FSF, 0)
        zero._process_one()
        self.assertEqual(zero.skip_reason, 'no_action')
        tx = self.make_tx(T_ADJ_CENTER, 3300)
        tx._to_review('config', 'Check wallet configuration')
        move = self.env['account.move'].create({
            'journal_id': self.wallet.id, 'date': tx.local_date,
            'line_ids': [Command.create({'account_id': self.wallet.default_account_id.id, 'debit': 3300}),
                         Command.create({'account_id': self.adjust.id, 'credit': 3300})],
        })
        move.action_post()
        tx.with_user(self.accountant).action_mark_manual('Booked by hand', move)
        self.env.flush_all()
        rows = self.Report.search([('source', '=', 'wallet'), ('store_id', '=', self.shopee_store.id)])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.net_profit, 3300)
        self.assertFalse(tx.booking_ids)

    def test_escrow_verified_and_withdrawals_are_ignored(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        before = self.row(order).net_profit
        self.make_tx(T_ESCROW_ADD, 281357, order_sn=SETTLED_SN).order_id = order
        self.make_tx(T_WD_COMPLETED, -110000, order_sn=SETTLED_SN).order_id = order
        row = self.row(order)
        self.assertEqual((row.wallet_fsf, row.wallet_compensation), (0, 0))
        self.assertEqual(row.net_profit, before)

    def test_rows_before_the_opening_date_are_ignored(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        self.make_tx(T_FSF, -7300, order_sn=SETTLED_SN, pre_start=True).order_id = order
        self.assertEqual(self.row(order).wallet_fsf, 0)

    def test_wallet_entry_without_order_still_counts_for_the_store(self):
        tx = self.make_tx(T_FSF, -4300, order_sn='UNKNOWN-ORDER')
        tx._process_one()
        self.assertFalse(tx.order_id)
        self.env.flush_all()
        rows = self.Report.search([('source', '=', 'wallet'), ('store_id', '=', self.shopee_store.id)])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.id, WALLET_ROW_OFFSET + tx.id)
        self.assertEqual(rows.wallet_fsf, 4300)
        self.assertEqual(rows.net_profit, -4300)
        self.assertFalse(rows.order_id)
        with self.assertRaises(Exception):
            rows.action_open_order()

    def test_audit_manual_cod_pnl(self):
        order = self.stock_order(SETTLED_SN, qty=1, price=110000)
        order.omni_payment_type = 'cod'
        self.wallet.outbound_payment_method_line_ids[:1].payment_account_id = self.outstanding
        fee = self.make_tx(T_FSF, -12000, order_sn=SETTLED_SN)
        fee._process_one()
        self.assertEqual(fee.review_kind, 'config')
        fee.with_user(self.accountant).action_mark_manual('Booked by hand')
        self.assertEqual(fee.order_id, order)
        row = self.row(order)
        self.assertEqual((row.net_profit, row.net_revenue, row.wallet_fsf, row.failed_loss), (-75000, 0, 12000, 63000))


@tagged('post_install', '-at_install')
class TestPnlAccess(PnlCase):
    """Read-only access, limited to the companies of the user."""

    def test_accounting_manager_reads_and_cannot_write(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        self.env.flush_all()
        rows = self.Report.with_user(self.manager).search([('order_id', '=', order.id)])
        self.assertEqual(len(rows), 1)
        with self.assertRaises(AccessError):
            rows.with_user(self.manager).write({'order_sn': 'X'})
        with self.assertRaises(AccessError):
            self.Report.with_user(self.manager).create({'order_sn': 'X'})
        with self.assertRaises(AccessError):
            rows.with_user(self.manager).unlink()

    def test_report_group_implied_by_accounting_manager(self):
        group = self.env.ref('omni_shopee_report.group_omni_report_user')
        self.assertIn(group, self.manager.all_group_ids)
        self.assertNotIn(group, self.accountant.all_group_ids)

    def test_user_without_the_group_is_refused(self):
        with self.assertRaises(AccessError):
            self.Report.with_user(self.billing).search([])

    def test_other_company_user_sees_nothing(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        self.env.flush_all()
        self.assertEqual(self.Report.with_user(self.acc_manager_b).search_count([('order_id', '=', order.id)]), 0)

    def test_report_user_reads_store_name_without_store_access(self):
        """The group gives the report only: the store name still shows (many2one names are read without the
        comodel right), and the person gains no access to the stores themselves."""
        order, _escrow = self.settle_escrow(SETTLED_SN)
        user = new_test_user(
            self.env, login='pnl_reader', groups='omni_shopee_report.group_omni_report_user',
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)])
        self.env.flush_all()
        result = self.Report.with_user(user).web_search_read(
            [('order_id', '=', order.id)], {'store_id': {'fields': {'display_name': {}}}, 'order_sn': {}})
        self.assertEqual(result['records'][0]['store_id']['display_name'], self.shopee_store.display_name)
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(user).read(['name'])
        row = self.row(order).with_user(user)
        form = fromstring(row.get_view(view_type='form')['arch'])
        for method in ('action_open_order', 'action_open_escrow'):
            with self.subTest(method=method):
                self.assertFalse(form.xpath('//button[@name=$name]', name=method))
                with self.assertRaises(AccessError):
                    getattr(row, method)()

    def test_accounting_manager_gains_no_store_access(self):
        """account.group_account_manager implies the report group, which must not open the Omnichannel stores."""
        self.assertNotIn(self.env.ref('omni_core.group_omni_user'), self.manager.all_group_ids)
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.manager).read(['name'])


@tagged('post_install', '-at_install')
class TestPnlViews(PnlCase):
    """The shipped views load and the drill-down opens the source records."""

    def test_drill_down(self):
        order, escrow = self.settle_escrow(SETTLED_SN)
        row = self.row(order).with_user(self.manager)
        form = fromstring(row.get_view(view_type='form')['arch'])
        self.assertTrue(form.xpath('//button[@name="action_open_order"]'))
        self.assertTrue(form.xpath('//button[@name="action_open_escrow"]'))
        self.assertEqual(row.action_open_order()['res_id'], order.id)
        self.assertEqual(row.action_open_escrow()['res_id'], escrow.id)

    def test_views_and_search_by_store(self):
        order, _escrow = self.settle_escrow(SETTLED_SN)
        self.env.flush_all()
        report = self.Report.with_user(self.manager)
        for view_type in ('list', 'form', 'pivot', 'graph', 'search'):
            self.assertTrue(report.get_view(view_type=view_type)['arch'])
        groups = report._read_group([('order_id', '=', order.id)], ['store_id'], ['net_profit:sum'])
        self.assertEqual(groups[0][0], self.shopee_store)


@tagged('post_install', '-at_install')
class TestPnlScope(PnlCase):
    """Check Shopee order eligibility and scope detail aggregation to the selected orders."""

    def test_non_shopee_orders_invoices_and_cogs_do_not_leak(self):
        self.Report._create_report_view()
        shopee = self.stock_order('SCOPE-SHOPEE', qty=2, price=110000)
        self.invoice(shopee)
        other = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'warehouse_id': self.warehouse.id,
            'order_line': [Command.create({
                'product_id': self.stock_product.id, 'product_uom_qty': 2, 'price_unit': 999000,
                'tax_ids': [Command.clear()],
            })],
        })
        other.action_confirm()
        self.validate_picking(other.picking_ids)
        self.invoice(other)
        other_return = self.partial_return(other, 1)

        self.env.flush_all()
        self.env.invalidate_all()
        self.assertFalse(self.Report.search([('order_id', '=', other.id)]))
        self.assertFalse(self.Report.search([('order_id', '=', other_return.id)]))
        row = self.row(shopee)
        self.assertEqual(row.gross_revenue, 220000)
        self.assertEqual(row.returns, 0)
        self.assertEqual(row.net_cogs, 126000)
        self.assertEqual(row.invoice_date, shopee.invoice_ids.invoice_date)

    def test_store_and_date_filters_push_down_without_cte_scan(self):
        self.Report._create_report_view()
        self.env.cr.execute(
            "EXPLAIN (COSTS OFF, VERBOSE, FORMAT JSON) SELECT * FROM omni_shopee_pnl_report "
            "WHERE store_id = %s AND date_order >= %s",
            (self.shopee_store.id, '2026-01-01 00:00:00'),
        )

        plans = self._plan_nodes(self.env.cr.fetchone()[0][0]['Plan'])
        for node in plans:
            self.assertNotEqual(node['Node Type'], 'CTE Scan', node.get('CTE Name'))
            self.assertNotEqual(node.get('Parent Relationship'), 'SubPlan', node.get('Subplan Name'))

        # Index, bitmap and sequential scans may express the same restriction in different fields.
        scans = {(node.get('Relation Name'), node.get('Alias')): node for node in plans}
        for relation, alias, predicates in (
            ('sale_order', 'so', (
                f'.omni_store_id = {self.shopee_store.id}', ".date_order >= '2026-01-01 00:00:00'",
            )),
            ('omni_store', 'st', ("'shopee'::text",)),
        ):
            with self.subTest(relation=relation):
                self.assertIn((relation, alias), scans)
                scan = scans[relation, alias]
                conditions = ' '.join(scan.get(key, '') for key in ('Filter', 'Index Cond', 'Recheck Cond'))
                for predicate in predicates:
                    self.assertIn(predicate, conditions, f'{relation} must apply {predicate} at the scan')

        self._assert_per_order_aggregates(plans)

    @staticmethod
    def _plan_nodes(root):
        nodes = [root]
        for node in nodes:
            nodes.extend(node.get('Plans', []))
        return nodes

    def _assert_per_order_aggregates(self, plans):
        # Joining on the order above an aggregate still lets that aggregate process all orders.
        # Require the correlation in its inputs, in each arm when the input combines sales and returns.
        detail_relations = {
            'sale_order_line', 'account_move', 'omni_shopee_escrow', 'omni_shopee_escrow_line',
            'omni_shopee_wallet_transaction', 'stock_move', 'sale_order',
        }
        order_key = r'\b\w+\.(?:order_id|omni_return_origin_id)\b'
        order_ref = r'\bso\.id\b'
        correlation = re.compile(rf'{order_key} = {order_ref}|{order_ref} = {order_key}')
        condition_fields = ('Filter', 'Index Cond', 'Recheck Cond', 'Join Filter', 'Hash Cond', 'Merge Cond')
        checked_relations = set()
        for aggregate in (node for node in plans if node['Node Type'] == 'Aggregate'):
            for source in aggregate.get('Plans', []):
                input_node = source
                while len(input_node.get('Plans', [])) == 1:
                    input_node = input_node['Plans'][0]
                inputs = input_node['Plans'] if input_node['Node Type'] in ('Append', 'Merge Append') else [source]
                for branch in inputs:
                    nodes = self._plan_nodes(branch)
                    relations = detail_relations.intersection(node.get('Relation Name') for node in nodes)
                    if relations:
                        checked_relations.update(relations)
                        with self.subTest(aggregate=aggregate.get('Output'), relations=sorted(relations)):
                            self.assertTrue(
                                any(
                                    correlation.search(node.get(key, '')) for node in nodes for key in condition_fields
                                ),
                                f'{sorted(relations)} must be restricted to the current order below aggregation',
                            )
        self.assertEqual(checked_relations, detail_relations)
