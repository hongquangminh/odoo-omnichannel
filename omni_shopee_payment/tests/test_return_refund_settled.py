# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,import-error,no-name-in-module,too-many-public-methods

"""Escrow settlement for five return scenarios.

Shopee's return API keeps ``status = ACCEPTED`` long after the refund is done, so the refund is read from the
escrow instead: ``seller_return_refund`` (refund before completion, RRBOC) or a negative adjustment dated after
the release (refund after completion, RRAOC). Prices on the return orders below are the net prices the return
import now computes (item discount and shop voucher share deducted)."""
from copy import deepcopy
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger

from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeResponseFormatError
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient

from .common import RELEASE_TS, ShopeePaymentCase
from ..const import FROZEN_FIELDS

BEFORE_RELEASE = RELEASE_TS - 3 * 3600
AFTER_RELEASE = RELEASE_TS + 9 * 86400


class TestReturnRefundSettled(ShopeePaymentCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.discount_product = cls.env['product.product'].create({
            'name': 'Shopee Discount Product', 'categ_id': cls.category.id,
            'type': 'service', 'invoice_policy': 'order',
            'taxes_id': [(5, 0, 0)]})
        cls.vat_account = cls.env['account.account'].create({
            'code': 'SPVAT1', 'name': 'Thuế GTGT đầu ra', 'account_type': 'liability_current'})
        # a fresh database has no chart of accounts: give the country and the tax group the computes would not find
        country = cls.env.company.account_fiscal_country_id or cls.env.ref('base.vn')
        group = cls.env['account.tax.group'].search([
                ('company_id', '=', cls.env.company.id), ('country_id', '=', country.id)], limit=1) or \
            cls.env['account.tax.group'].create({
                'name': 'VAT', 'company_id': cls.env.company.id, 'country_id': country.id})
        cls.tax8 = cls.env['account.tax'].create({
            'name': 'Shopee payment 8% (đã gồm thuế)', 'amount': 8, 'amount_type': 'percent',
            'type_tax_use': 'sale', 'price_include_override': 'tax_included',
            'country_id': country.id, 'tax_group_id': group.id})
        (cls.tax8.invoice_repartition_line_ids | cls.tax8.refund_repartition_line_ids).filtered(
            lambda r: r.repartition_type == 'tax').account_id = cls.vat_account

    def make_origin(self, order_sn, lines, tax=None):
        """Invoice (price, qty[, allocation]) lines; qty=None marks a discount product."""
        partner = self.env['res.partner'].create({
            'name': f'Buyer {order_sn}', 'property_account_receivable_id': self.receivable.id,
            'property_account_payable_id': self.payable.id})
        order = self.env['sale.order'].create({
            'partner_id': partner.id, 'omni_store_id': self.shopee_store.id,
            'company_id': self.company.id, 'warehouse_id': self.warehouse.id,
            'pricelist_id': self.company_pricelist.id,
            'order_line': [(0, 0, {
                'product_id': (self.product if qty else self.discount_product).id,
                'product_uom_qty': qty or 1, 'price_unit': price,
                'is_delivery': kind == ['shipping'],
                'omni_tax_alloc_type': kind[0] if kind else False,
                'tax_ids': [(6, 0, tax.ids)] if tax else [(5, 0, 0)],
            }) for price, qty, *kind in lines],
        })
        order.action_confirm()
        for line in order.order_line:
            line.qty_delivered = line.product_uom_qty
        order._omni_create_mapping(self.shopee_store, order_sn)
        self.invoice(order)
        return order

    # Source fixture keeps all return dimensions explicit.
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def make_net_return(self, origin, return_sn, returned, solution='RETURN_AND_REFUND', refund_type='RRBOC',
                        logistics='LOGISTICS_DELIVERY_DONE', status='ACCEPTED', confirm=True, tax=None):
        """``returned``: [(origin line index, qty, net unit price)]."""
        lines = origin.order_line.sorted(lambda line: (line.sequence, line.id))
        return_so = self.env['sale.order'].create({
            'omni_is_return': True, 'omni_return_origin_id': origin.id, 'partner_id': origin.partner_id.id,
            'pricelist_id': origin.pricelist_id.id, 'omni_shopee_return_sn': return_sn,
            'omni_shopee_return_solution': solution,
            'omni_shopee_return_refund_type': refund_type, 'omni_shopee_reverse_logistics_status': logistics,
            'order_line': [(0, 0, {
                'omni_origin_line_id': lines[index].id, 'product_id': lines[index].product_id.id,
                'product_uom_qty': -qty, 'price_unit': price,
                'tax_ids': [(6, 0, tax.ids)] if tax else [(5, 0, 0)],
            }) for index, qty, price in returned],
        })
        return_so._shopee_set_return_status(status, abs(return_so.amount_total))
        if confirm:
            return_so.action_confirm()
        return return_so

    def detail(self, order_sn, return_sn, adjustments=(), **income):
        income.setdefault('escrow_amount_after_adjustment', income.get('escrow_amount', 0))
        income['order_adjustment'] = [{'date': date, 'amount': amount, 'currency': self.company.currency_id.name,
                                       'adjustment_reason': reason}
                                      for date, amount, reason in adjustments]
        sns = list(return_sn) if isinstance(return_sn, (list, tuple)) else ([return_sn] if return_sn else [])
        return {'order_sn': order_sn, 'return_order_sn_list': sns, 'order_income': income}

    @staticmethod
    def refunds(return_so):
        return return_so.invoice_ids.filtered(lambda m: m.move_type == 'out_refund' and m.state == 'posted')

    def assert_posted(self, escrow, amount, payment_type='inbound'):
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(escrow.settlement_type, 'payment')
        self.assertEqual(escrow.payment_id.payment_type, payment_type)
        self.assertAlmostEqual(escrow.payment_id.amount, amount)
        self.assertFalse(escrow.difference)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_conflicting_adjustments_cannot_authorize_full_credit(self):
        for index, paid in enumerate(({}, {'refund_amount': 0}, {'refund_amount': 40000})):
            with self.subTest(paid=paid):
                sn = f'ADJ-CREDIT-{index}'
                rs = f'R-{sn}'
                origin = self.make_origin(sn, [(100000, 2)])
                returned = self.make_net_return(origin, rs, [(0, 1, 100000)], solution='REFUND_ONLY')
                self.shopee_store._shopee_process_return(rs, detail={
                    'order_sn': sn, 'return_sn': rs, 'return_solution': 'REFUND_ONLY', 'status': 'REFUND_PAID', **paid,
                })
                self.assertFalse(returned.invoice_ids)
                detail = self.detail(
                    sn, rs, original_cost_of_goods_sold=200000, cost_of_goods_sold=100000,
                    seller_return_refund=-100000, escrow_amount=100000, escrow_amount_after_adjustment=70000,
                    total_adjustment_amount=-30000, adjustments=[(BEFORE_RELEASE, -10000, 'Adjustment')])
                self.sync(sn, detail=detail)
                returned._shopee_credit_note_safely()
                self.assertFalse(returned.invoice_ids)
                detail['order_income']['order_adjustment'][0]['amount'] = -30000
                self.sync(sn, detail=detail)
                self.assertEqual(self.refunds(returned).amount_total, 100000)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_unexplained_change_does_not_release_credit(self):
        origin = self.make_origin('NO-ITEMS', [(100000, 2)])
        returned = self.make_net_return(origin, 'R-NO-ITEMS', [(0, 1, 100000)], solution='REFUND_ONLY')
        returned._shopee_set_return_status('REFUND_PAID')
        detail = self.detail('NO-ITEMS', 'R-NO-ITEMS', seller_return_refund=-100000, escrow_amount=100000,
                             escrow_amount_after_adjustment=70000)
        income = detail['order_income']
        for entries in (None, [], [{'amount': -30000}], [{'date': BEFORE_RELEASE}]):
            with self.subTest(entries=entries):
                income['order_adjustment'] = entries
                self.sync('NO-ITEMS', detail=detail)
                self.assertFalse(returned.invoice_ids)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_full_credit_requires_explicit_zero_balances(self):
        origin = self.make_origin('ZERO', [(100000, 1)])
        returned = self.make_net_return(origin, 'R-ZERO', [(0, 1, 100000)], solution='REFUND_ONLY')
        returned._shopee_set_return_status('REFUND_PAID', 40000)
        detail = self.detail('ZERO', 'R-ZERO', escrow_amount=0, seller_return_refund=-100000)
        for field in ('escrow_amount_after_adjustment', 'escrow_amount'):
            with self.subTest(field=field):
                detail['order_income'].pop(field)
                if field == 'escrow_amount_after_adjustment':
                    with self.assertRaises(ShopeeResponseFormatError):
                        self.sync('ZERO', detail=detail)
                else:
                    self.sync('ZERO', detail=detail)
                self.assertFalse(returned.invoice_ids)
                detail['order_income'][field] = None
                if field == 'escrow_amount_after_adjustment':
                    with self.assertRaises(ShopeeResponseFormatError):
                        self.sync('ZERO', detail=detail)
                else:
                    self.sync('ZERO', detail=detail)
                self.assertFalse(returned.invoice_ids)
                detail['order_income'][field] = 0
        self.sync('ZERO', detail=detail)
        self.assertEqual(self.refunds(returned).amount_total, 100000)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_token_seller_deduction_cannot_release_full_credit(self):
        origin = self.make_origin('SHORT', [(100000, 2)])
        returned = self.make_net_return(origin, 'R-SHORT', [(0, 1, 100000)], solution='REFUND_ONLY')
        returned._shopee_set_return_status('REFUND_PAID', 40000)
        detail = self.detail('SHORT', 'R-SHORT', original_cost_of_goods_sold=200000, cost_of_goods_sold=100000,
                             seller_return_refund=-1, escrow_amount=100000)
        self.sync('SHORT', detail=detail)
        self.assertFalse(returned.invoice_ids)
        returned.with_user(self.accountant).action_shopee_create_credit_note()
        self.assertEqual(self.refunds(returned).amount_total, 100000)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_manual_invoice_reversal_blocks_duplicate_in_both_orders(self):
        for escrow_first in (False, True):
            with self.subTest(escrow_first=escrow_first):
                sn = f'REVERSAL-{escrow_first}'
                rs = f'R-{sn}'
                origin = self.make_origin(sn, [(100000, 1)])
                returned = self.make_net_return(origin, rs, [(0, 1, 100000)], solution='REFUND_ONLY')
                process = self.shopee_store._shopee_process_return
                paid = {'order_sn': sn, 'return_sn': rs, 'return_solution': 'REFUND_ONLY', 'status': 'REFUND_PAID'}
                process(rs, detail=dict(paid, refund_amount=40000))
                invoice = origin.invoice_ids
                reversal = invoice._reverse_moves()
                reversal.invoice_line_ids.write({'price_unit': 40000, 'sale_line_ids': [(5, 0, 0)]})
                reversal.action_post()
                self.assertFalse(returned.invoice_ids)
                snapshot = reversal.line_ids.read(['balance', 'account_id', 'amount_currency'])
                detail = self.detail(sn, rs, escrow_amount=0, seller_return_refund=-100000)
                if escrow_first:
                    self.sync(sn, detail=detail)
                process(rs, detail=dict(paid, refund_amount=100000))
                self.assertFalse(returned.invoice_ids)
                self.sync(sn, detail=detail)
                returned._shopee_credit_note_safely()
                self.assertFalse(returned.invoice_ids)
                self.assertEqual((reversal.state, reversal.amount_total), ('posted', 40000))
                self.assertEqual(reversal.line_ids.read(['balance', 'account_id', 'amount_currency']), snapshot)
                self.assertEqual(len(returned.activity_ids.filtered(
                    lambda activity: activity.omni_alert_key == 'shopee_credit_note_creation_error')), 1)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_draft_reversal_blocks_until_cancelled(self):
        origin = self.make_origin('DRAFT-REV', [(100000, 1)])
        reversal = origin.invoice_ids._reverse_moves()
        returned = self.make_net_return(origin, 'R-DRAFT-REV', [(0, 1, 100000)], solution='REFUND_ONLY')
        returned._shopee_set_return_status('REFUND_PAID', 100000)
        returned._shopee_credit_note_safely()
        self.assertFalse(returned.invoice_ids)
        reversal.button_cancel()
        returned._shopee_credit_note_safely()
        self.assertEqual(self.refunds(returned).amount_total, 100000)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_mismatched_seller_evidence(self):
        for case in ('currency', 'excess'):
            with self.subTest(case=case):
                origin = self.make_origin(case, [(100000, 2)])
                returned = self.make_net_return(origin, f'R-{case}', [(0, 1, 100000)], solution='REFUND_ONLY')
                returned._shopee_set_return_status('REFUND_PAID', 40000)
                detail = self.detail(case, f'R-{case}', original_cost_of_goods_sold=200000, cost_of_goods_sold=100000,
                                     seller_return_refund=-160000, escrow_amount=100000)
                income = detail['order_income']
                if case == 'currency':
                    income.update(seller_return_refund=-100000, escrow_amount_after_adjustment=70000,
                                  order_adjustment=[{'date': BEFORE_RELEASE, 'amount': -30000,
                                                     'currency': self._foreign_currency()}])
                self.sync(case, detail=detail)
                returned._shopee_credit_note_safely()
                self.assertFalse(returned.invoice_ids)
                income['seller_return_refund'] = -100000
                for entry in income['order_adjustment']:
                    entry['currency'] = origin.currency_id.name
                self.sync(case, detail=detail)
                self.assertEqual(self.refunds(returned).amount_total, 100000)

    def _foreign_currency(self):
        return 'VND' if self.company.currency_id.name != 'VND' else 'USD'

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_foreign_late_recovery_never_credits(self):
        origin = self.make_origin('FX', [(100000, 1)])
        escrow = self.sync('FX', detail=self.detail('FX', None, escrow_amount=100000))
        self.assert_posted(escrow, 100000)
        snapshot = deepcopy(escrow.read(sorted(FROZEN_FIELDS)))
        returned = self.make_net_return(origin, 'R-FX', [(0, 1, 100000)], solution='REFUND_ONLY')
        detail = self.detail('FX', 'R-FX', escrow_amount=100000, escrow_amount_after_adjustment=0,
                             adjustments=[(AFTER_RELEASE, -100000, 'Refund')])
        entry = detail['order_income']['order_adjustment'][0]
        entry['currency'] = self._foreign_currency()
        self.sync('FX', detail=detail)
        self.assertFalse(returned.invoice_ids)
        entry['currency'] = origin.currency_id.name
        self.sync('FX', detail=detail)
        self.assertEqual(self.refunds(returned).amount_total, 100000)
        self.assertEqual(escrow.read(sorted(FROZEN_FIELDS)), snapshot)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_late_credit_requires_consistent_full_recovery(self):
        origin = self.make_origin('LATE-SHORT', [(100000, 1)])
        escrow = self.sync('LATE-SHORT', detail=self.detail('LATE-SHORT', None, escrow_amount=100000))
        self.assert_posted(escrow, 100000)
        snapshot = deepcopy(escrow.read(sorted(FROZEN_FIELDS)))
        returned = self.make_net_return(origin, 'R-LATE-SHORT', [(0, 1, 100000)], solution='REFUND_ONLY')
        for after, deduction in [(99999, -1), (70000, -10000), (70000, -30000), (None, -100000), (0, -100000)]:
            with self.subTest(after=after, deduction=deduction):
                detail = self.detail('LATE-SHORT', 'R-LATE-SHORT', escrow_amount=100000,
                                     escrow_amount_after_adjustment=after, total_adjustment_amount=deduction,
                                     adjustments=[(AFTER_RELEASE, deduction, 'Refund')])
                if after is None:
                    with self.assertRaises(ShopeeResponseFormatError):
                        self.sync('LATE-SHORT', detail=detail)
                    self.assertFalse(returned.invoice_ids)
                    self.assertEqual(escrow.read(sorted(FROZEN_FIELDS)), snapshot)
                    continue
                self.sync('LATE-SHORT', detail=detail)
                returned._shopee_credit_note_safely()
                if after == 0:
                    self.assertEqual(self.refunds(returned).amount_total, 100000)
                else:
                    self.assertFalse(returned.invoice_ids)
                self.assertEqual(escrow.read(sorted(FROZEN_FIELDS)), snapshot)

    # -- case 1: refund before completion, goods back
    def test_case1_status_accepted_goods_back_settles_from_escrow(self):
        origin = self.make_origin('SYN-CASE-1-ORDER', [(251000, 1), (305000, 1), (128000, 1)])
        return_so = self.make_net_return(origin, 'SYN-CASE-1-RET', [(1, 1, 305000)])
        escrow = self.sync('SYN-CASE-1-ORDER', detail=self.detail(
            'SYN-CASE-1-ORDER', 'SYN-CASE-1-RET',
            adjustments=[(BEFORE_RELEASE, 14500, 'Điều chỉnh do phát sinh Trả hàng/ Hoàn tiền - Shopee hoàn lại '
                                                 'phí vận chuyển trả hàng')],
            original_cost_of_goods_sold=684000, cost_of_goods_sold=379000, seller_return_refund=-305000,
            escrow_amount=233388, escrow_amount_after_adjustment=247888, commission_fee=75600, service_fee=23101,
            seller_transaction_fee=32411, reverse_shipping_fee=14500))
        self.assertEqual(self.refunds(return_so).amount_total, 305000)
        self.assert_posted(escrow, 247888)
        self.assertAlmostEqual(escrow.fee_total, 131112)
        self.assertFalse(escrow.post_release_adjustment)

    def test_case1_with_vat_settles_the_same_and_closes_the_receivable(self):
        prices = (251000, 305000, 128000)
        origin = self.make_origin('SYN-CASE-1V-ORDER', [(p, 1) for p in prices], tax=self.tax8)
        return_so = self.make_net_return(origin, 'SYN-CASE-1V-RET', [(1, 1, 305000)], tax=self.tax8)
        escrow = self.sync('SYN-CASE-1V-ORDER', detail=self.detail(
            'SYN-CASE-1V-ORDER', 'SYN-CASE-1V-RET',
            adjustments=[(BEFORE_RELEASE, 14500, 'Điều chỉnh do phát sinh Trả hàng/ Hoàn tiền - Shopee hoàn lại '
                                                 'phí vận chuyển trả hàng')],
            original_cost_of_goods_sold=684000, cost_of_goods_sold=379000, seller_return_refund=-305000,
            escrow_amount=233388, escrow_amount_after_adjustment=247888, commission_fee=75600, service_fee=23101,
            seller_transaction_fee=32411, reverse_shipping_fee=14500))
        currency = origin.currency_id
        invoice = origin.invoice_ids.filtered(lambda m: m.move_type == 'out_invoice')
        refund = self.refunds(return_so)
        self.assertEqual(invoice.amount_total, 684000)
        # per-line or global rounding (company setting) may differ by one unit per line
        self.assertAlmostEqual(invoice.amount_tax, 684000 * 8 / 108, delta=len(prices) * currency.rounding)
        self.assertEqual(refund.amount_total, 305000)
        self.assertAlmostEqual(refund.amount_tax, currency.round(305000 * 8 / 108))
        for move in invoice | refund:
            tax_lines = move.line_ids.filtered(lambda ln: ln.tax_line_id == self.tax8)
            self.assertTrue(tax_lines, move.name)
            self.assertEqual(tax_lines.account_id, self.vat_account)
        self.assert_posted(escrow, 247888)
        self.assertAlmostEqual(escrow.fee_total, 131112)
        receivable = (invoice | refund).line_ids.filtered(lambda ln: ln.account_id.account_type == 'asset_receivable')
        self.assertTrue(receivable)
        # line by line: a signed sum hides +100/-100 left open (shopee_escrow.py:396-415);
        # `reconciled` is True only when both residuals (company and foreign currency) are zero
        receivable.invalidate_recordset(['amount_residual', 'amount_residual_currency', 'reconciled'])
        self.assertEqual(receivable.filtered(lambda ln: not ln.reconciled), receivable.browse(),
                         receivable.mapped(lambda ln: (ln.move_id.name, ln.amount_residual,
                                                       ln.amount_residual_currency)))

    # -- case 2: refund only, no goods
    def test_case2_refund_only_without_goods_settles_outbound(self):
        origin = self.make_origin('SYN-CASE-2-ORDER', [(564000, 1)])
        return_so = self.make_net_return(origin, 'SYN-CASE-2-RET', [(0, 1, 564000)], solution='REFUND_ONLY',
                                         logistics='LOGISTICS_NOT_STARTED')
        escrow = self.sync('SYN-CASE-2-ORDER', detail=self.detail(
            'SYN-CASE-2-ORDER', 'SYN-CASE-2-RET', original_cost_of_goods_sold=564000,
            seller_return_refund=-564000, escrow_amount=-33843, seller_transaction_fee=33843))
        self.assertEqual(self.refunds(return_so).amount_total, 564000)
        self.assert_posted(escrow, 33843, payment_type='outbound')

    # -- case 3: refund after completion, synced after the claw-back
    def _case3(self, invoice=True):
        origin = self.make_order('SYN-CASE-3-ORDER', 313000)
        if invoice:
            self.invoice(origin)
        return_so = self.make_net_return(origin, 'SYN-CASE-3-RET', [(0, 1, 313000)], refund_type='RRAOC',
                                         logistics='LOGISTICS_REQUEST_CANCELED')
        detail = self.detail(
            'SYN-CASE-3-ORDER', 'SYN-CASE-3-RET', adjustments=[(AFTER_RELEASE, -213821, 'Trả hàng/ Hoàn tiền')],
            original_cost_of_goods_sold=313000, cost_of_goods_sold=313000, escrow_amount=213821,
            escrow_amount_after_adjustment=0, commission_fee=62750, service_fee=20250, seller_transaction_fee=16179)
        return origin, return_so, detail

    def test_case3_claw_back_after_release_settles_what_was_paid_then_flags_the_return(self):
        _origin, return_so, detail = self._case3()
        escrow = self.sync('SYN-CASE-3-ORDER', detail=detail)
        self.assert_posted(escrow, 213821)
        self.assertAlmostEqual(escrow.post_release_adjustment, -213821)
        self.assertEqual(sorted(escrow.line_ids.mapped('fee_type')), ['commission', 'service', 'transaction'])
        self.assertAlmostEqual(escrow.fee_total, 99179)
        refund = self.refunds(return_so)
        self.assertEqual(refund.amount_total, 313000)  # created once the escrow is posted
        self.assertTrue(escrow.post_release_return)

    def test_case3_refund_waits_for_the_settlement(self):
        _origin, return_so, detail = self._case3()
        with patch.object(type(self.env['omni.shopee.escrow']), '_try_post', autospec=True):
            escrow = self.sync('SYN-CASE-3-ORDER', detail=detail)
        self.assertEqual(escrow.state, 'ready')
        self.assertFalse(return_so._shopee_refund_settled())
        self.assertFalse(self.refunds(return_so))

    def test_paid_rraoc_waits_for_backlog_settlement_after_invoice_posts(self):
        origin, returned, detail = self._case3(invoice=False)
        returned._shopee_set_return_status('REFUND_PAID', 313000)
        escrow = self.sync('SYN-CASE-3-ORDER', detail=detail)
        self.assertEqual(escrow.state, 'ready')
        invoice = self.invoice(origin)
        self.assertEqual(escrow.state, 'ready', escrow.review_reason)
        self.assertFalse(returned.invoice_ids)
        # The daily credit-note backlog no longer scans this return.
        self.env.cr.execute("UPDATE sale_order SET create_date = '2000-01-01' WHERE id = %s", [returned.id])
        returned.invalidate_recordset(['create_date'])
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_escrow_backlog()
        self.assert_posted(escrow, 213821)
        self.assertEqual(escrow.settlement_id.move_ids, invoice)
        refund = self.refunds(returned)
        self.assertEqual(refund.mapped('amount_total'), [313000])
        self.assertTrue(escrow.post_release_return)
        self.sync('SYN-CASE-3-ORDER', detail=detail)
        self.assertEqual(returned.invoice_ids, refund)

    def _posted_before_late_return(self):
        origin = self.make_origin('LATE-EVIDENCE', [(100000, 1)])
        detail = self.detail('LATE-EVIDENCE', 'NOT-A-RETURN', original_cost_of_goods_sold=100000,
                             escrow_amount=90000, commission_fee=10000)
        detail['return_order_sn_list'] = []
        escrow = self.sync('LATE-EVIDENCE', detail=detail)
        self.assert_posted(escrow, 90000)
        snapshot = deepcopy(escrow.read(sorted(FROZEN_FIELDS)))
        return_so = self.make_net_return(origin, 'LATE-REFUND', [(0, 1, 100000)],
                                         refund_type='RRAOC', solution='REFUND_ONLY')
        detail['return_order_sn_list'] = ['LATE-REFUND']
        detail['order_income']['escrow_amount_after_adjustment'] = 0
        detail['order_income']['order_adjustment'] = [
            {'date': AFTER_RELEASE, 'amount': -90000, 'currency': self.company.currency_id.name,
             'adjustment_reason': 'Trả hàng/ Hoàn tiền'}]
        return escrow, return_so, detail, snapshot

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_late_penalty_does_not_complete_partial_refund(self):
        escrow, returned, detail, snapshot = self._posted_before_late_return()
        entries = detail['order_income']['order_adjustment']
        entries[0]['amount'] = -40000
        entries.append(dict(entries[0], amount=-50000, adjustment_reason='Penalty'))
        self.sync('LATE-EVIDENCE', detail=detail)
        self.assertFalse(returned.invoice_ids)
        self.assertEqual(escrow.read(sorted(FROZEN_FIELDS)), snapshot)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_late_partial_retried_by_backlog(self):
        escrow, returned, detail, snapshot = self._posted_before_late_return()
        partial = deepcopy(detail)
        partial['order_income']['order_adjustment'][0]['amount'] = -1
        partial['order_income']['escrow_amount_after_adjustment'] = 89999
        self.sync('LATE-EVIDENCE', detail=partial)
        self.assertFalse(returned.invoice_ids)
        with self.mock_shopee('LATE-EVIDENCE', detail=detail):
            self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertEqual(self.refunds(returned).amount_total, 100000)
        self.assertEqual(escrow.read(sorted(FROZEN_FIELDS)), snapshot)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_late_recovery_excludes_write_off(self):
        self.shopee_store.shopee_payment_tolerance = 60000
        for fee in (0, 10000):
            with self.subTest(fee=fee):
                sn = f'WRITEOFF-{fee}'
                origin = self.make_origin(sn, [(100000, 1)])
                escrow = self.sync(sn, detail=self.detail(sn, None, escrow_amount=40000, commission_fee=fee))
                self.assertEqual(escrow.state, 'posted', escrow.review_reason)
                self.assertEqual(escrow.difference, 60000 - fee)
                returned = self.make_net_return(origin, f'R-{sn}', [(0, 1, 100000)], solution='REFUND_ONLY')
                returned._shopee_set_return_status('REFUND_PAID', 40000)
                detail = self.detail(sn, f'R-{sn}', escrow_amount=40000, escrow_amount_after_adjustment=0,
                                     commission_fee=fee, adjustments=[(AFTER_RELEASE, -40000, 'Refund')])
                self.sync(sn, detail=detail)
                self.assertFalse(returned.invoice_ids)

    def test_late_full_payout_recovery_with_booked_rounding(self):
        origin = self.make_origin('ROUND', [(100000, 1)])
        unit = origin.currency_id.rounding
        payout = 90000 - unit
        escrow = self.sync('ROUND', detail=self.detail('ROUND', None, escrow_amount=payout, commission_fee=10000))
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertAlmostEqual(escrow.difference, unit)
        returned = self.make_net_return(origin, 'R-ROUND', [(0, 1, 100000)], solution='REFUND_ONLY')
        detail = self.detail('ROUND', 'R-ROUND', escrow_amount=payout, escrow_amount_after_adjustment=0,
                             commission_fee=10000, adjustments=[(AFTER_RELEASE, -payout, 'Refund')])
        self.sync('ROUND', detail=detail)
        self.assertEqual(self.refunds(returned).amount_total, 100000)

    def test_late_posted_escrow_refresh_creates_one_refund_without_rebooking(self):
        escrow, return_so, detail, snapshot = self._posted_before_late_return()
        payment_lines = escrow.payment_id.move_id.line_ids.read(['balance', 'amount_currency', 'account_id'])
        settlement = deepcopy(escrow.settlement_id.read())
        for _attempt in range(2):
            self.sync('LATE-EVIDENCE', detail=detail)
        self.assertTrue(return_so._shopee_refund_settled())
        self.assertEqual(len(self.refunds(return_so)), 1)
        self.assertEqual(self.refunds(return_so).amount_total, 100000)
        self.assertTrue(escrow.post_release_return)
        self.assertEqual(escrow.read(sorted(FROZEN_FIELDS)), snapshot)
        self.assertEqual(escrow.settlement_id.read(), settlement)
        self.assertEqual(escrow.payment_id.move_id.line_ids.read(
            ['balance', 'amount_currency', 'account_id']), payment_lines)
        self.assertEqual(len(escrow.settlement_log_ids), 1)

    def test_late_posted_escrow_backlog_fetches_evidence_outside_discovery(self):
        escrow, return_so, detail, snapshot = self._posted_before_late_return()
        with self.mock_shopee('LATE-EVIDENCE', detail=detail):
            self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertEqual(len(self.refunds(return_so)), 1)
        self.assertEqual(escrow.read(sorted(FROZEN_FIELDS)), snapshot)

    def test_late_posted_escrow_return_sync_fetches_evidence(self):
        escrow, return_so, detail, snapshot = self._posted_before_late_return()
        with self.mock_shopee('LATE-EVIDENCE', detail=detail):
            self.shopee_store.with_context(queue_job__no_delay=True)._shopee_after_return_sync(return_so)
        self.assertEqual(len(self.refunds(return_so)), 1)
        self.assertEqual(escrow.read(sorted(FROZEN_FIELDS)), snapshot)

    def test_late_posted_escrow_errors_leave_booking_and_refund_untouched(self):
        escrow, return_so, detail, snapshot = self._posted_before_late_return()
        for code in ('error_not_found', 'error_server'):
            error = ShopeeAPIError('get_escrow_detail', code, 'unavailable')
            with patch.object(ShopeeAPIClient, 'get_escrow_detail_full', side_effect=error):
                if code == 'error_server':
                    with self.assertRaises(RetryableJobError):
                        self.perform_job(self.shopee_store._shopee_sync_escrow, 'LATE-EVIDENCE')
                else:
                    self.shopee_store._shopee_sync_escrow('LATE-EVIDENCE')
            self.assertFalse(self.refunds(return_so))
            self.assertFalse(return_so._shopee_refund_settled())
            self.assertEqual(escrow.read(sorted(FROZEN_FIELDS)), snapshot)
        self.sync('LATE-EVIDENCE', detail=detail)
        self.assertEqual(len(self.refunds(return_so)), 1)

    def test_late_posted_escrow_evidence_cannot_be_forged_by_accountant(self):
        escrow, return_so, detail, _snapshot = self._posted_before_late_return()
        with self.assertRaises(AccessError):
            escrow.with_user(self.accountant).with_context(shopee_refund_evidence_update=True).write(
                {'refund_evidence': detail})
        self.assertFalse(return_so._shopee_refund_settled())

    def test_late_posted_escrow_evidence_does_not_settle_unlisted_return(self):
        escrow, return_so, detail, snapshot = self._posted_before_late_return()
        detail['return_order_sn_list'] = ['OTHER-RETURN']
        self.sync('LATE-EVIDENCE', detail=detail)
        self.assertFalse(return_so._shopee_refund_settled())
        self.assertFalse(self.refunds(return_so))
        self.assertEqual(escrow.read(sorted(FROZEN_FIELDS)), snapshot)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_price_difference_is_not_a_voucher(self):
        origin = self.make_origin('NO-V', [(110000, 1), (-10000, None, 'price_difference')])
        returned = self.make_net_return(origin, 'R-NO-V', [(0, 1, 100000)])
        self.sync('NO-V', detail=self.detail(
            'NO-V', 'R-NO-V', original_cost_of_goods_sold=110000, cost_of_goods_sold=0,
            seller_return_refund=-110000, voucher_from_seller=0, escrow_amount=0))
        self.assertFalse(returned.invoice_ids)

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_unbooked_shipping_cannot_explain_excess(self):
        origin = self.make_origin('NO-SHIP', [(110000, 2), (-20000, None, 'voucher')])
        returned = self.make_net_return(origin, 'R-NO-SHIP', [(0, 1, 100000)])
        self.sync('NO-SHIP', detail=self.detail(
            'NO-SHIP', 'R-NO-SHIP', original_cost_of_goods_sold=210000, cost_of_goods_sold=100000,
            seller_return_refund=-110000, voucher_from_seller=10000, buyer_paid_shipping_fee=10000,
            escrow_amount=100000))
        self.assertFalse(returned.invoice_ids)

    def test_full_return_uses_entire_booked_voucher(self):
        origin = self.make_origin('FULL-V', [(110000, 1), (-10000, None, 'voucher')])
        returned = self.make_net_return(origin, 'R-FULL-V', [(0, 1, 100000)])
        self.sync('FULL-V', detail=self.detail(
            'FULL-V', 'R-FULL-V', original_cost_of_goods_sold=110000, cost_of_goods_sold=0,
            seller_return_refund=-110000, voucher_from_seller=0, escrow_amount=0))
        self.assertEqual(self.refunds(returned).amount_total, 100000)

    def test_partial_voucher_return_preserves_paid_shipping(self):
        origin = self.make_origin('SHIP-V', [(110000, 2), (-20000, None, 'voucher'), (5000, 1, 'shipping')])
        returned = self.make_net_return(origin, 'R-SHIP-V', [(0, 1, 100000)])
        escrow = self.sync('SHIP-V', detail=self.detail(
            'SHIP-V', 'R-SHIP-V', original_cost_of_goods_sold=220000, cost_of_goods_sold=110000,
            seller_return_refund=-110000, voucher_from_seller=10000, buyer_paid_shipping_fee=5000,
            escrow_amount=105000))
        self.assertEqual(self.refunds(returned).amount_total, 100000)
        self.assert_posted(escrow, 105000)

    # -- case 4: 2 of 3 units back with a shop voucher
    def test_case4_partial_return_with_shop_voucher(self):
        origin = self.make_origin('SYN-CASE-4-ORDER', [(224000, 3), (-33000, None, 'voucher')])
        return_so = self.make_net_return(origin, 'SYN-CASE-4-RET', [(0, 2, 213000)])
        escrow = self.sync('SYN-CASE-4-ORDER', detail=self.detail(
            'SYN-CASE-4-ORDER', 'SYN-CASE-4-RET',
            adjustments=[(BEFORE_RELEASE, 27100, 'Điều chỉnh do phát sinh Trả hàng/ Hoàn tiền - Shopee hoàn lại '
                                                 'phí vận chuyển trả hàng')],
            original_cost_of_goods_sold=672000, cost_of_goods_sold=224000, voucher_from_seller=11000,
            seller_return_refund=-448000, escrow_amount=111151, escrow_amount_after_adjustment=138251,
            commission_fee=45100, service_fee=13200, seller_transaction_fee=12800, order_ams_commission_fee=3649,
            reverse_shipping_fee=27100))
        self.assertEqual(self.refunds(return_so).amount_total, 426000)
        self.assert_posted(escrow, 138251)

    # -- case 5: 2 of 3 lines back, item discounts and shop voucher
    def test_case5_item_discounts_and_voucher_share(self):
        origin = self.make_origin('SYN-CASE-5-ORDER', [
            (307000, 1), (-5700, None), (226000, 1), (-4200, None), (226000, 1), (-4200, None),
            (-31000, None, 'voucher')])
        # The first and third products return at their computed net prices.
        return_so = self.make_net_return(origin, 'SYN-CASE-5-RET', [(0, 1, 288761), (4, 1, 212570)])
        escrow = self.sync('SYN-CASE-5-ORDER', detail=self.detail(
            'SYN-CASE-5-ORDER', 'SYN-CASE-5-RET',
            adjustments=[(BEFORE_RELEASE, 27100, 'Điều chỉnh do phát sinh Trả hàng/ Hoàn tiền - Shopee hoàn lại '
                                                 'phí vận chuyển trả hàng')],
            original_cost_of_goods_sold=744900, cost_of_goods_sold=221800, voucher_from_seller=9230, coins=7200,
            seller_return_refund=-523100, escrow_amount=117110, escrow_amount_after_adjustment=144210,
            commission_fee=43050, service_fee=12480, seller_transaction_fee=12830, reverse_shipping_fee=27100))
        self.assertEqual(self.refunds(return_so).amount_total, 501331)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertAlmostEqual(escrow.payment_id.amount, 144210)
        self.assertAlmostEqual(escrow.difference, -1)  # voucher split 1 dong off Shopee's, within the tolerance

    # -- the signals, one by one ------------------------------------------------------------------------
    def test_no_released_escrow_no_refund_signal(self):
        origin = self.make_origin('SIG-1', [(100000, 1)])
        return_so = self.make_net_return(origin, 'SIG-R1', [(0, 1, 100000)])
        self.assertFalse(return_so._shopee_refund_settled())
        self.sync('SIG-1', released=False, detail=self.detail('SIG-1', 'SIG-R1', original_cost_of_goods_sold=100000,
                                                              seller_return_refund=-100000))
        self.assertFalse(return_so._shopee_refund_settled())
        self.assertFalse(self.refunds(return_so))
        with self.assertRaisesRegex(UserError, 'has not finalized the refund'):
            return_so.action_shopee_create_credit_note()

    def test_positive_return_adjustment_is_not_a_refund_signal(self):
        origin = self.make_origin('SIG-2', [(100000, 1)])
        return_so = self.make_net_return(origin, 'SIG-R2', [(0, 1, 100000)])
        escrow = self.sync('SIG-2', detail=self.detail(
            'SIG-2', 'SIG-R2', adjustments=[(AFTER_RELEASE, 27100, 'Trả hàng/ Hoàn tiền')],
            original_cost_of_goods_sold=100000, escrow_amount=90000, escrow_amount_after_adjustment=117100,
            commission_fee=10000, reverse_shipping_fee=27100))
        self.assertFalse(escrow.post_release_adjustment)
        self.assertFalse(return_so._shopee_refund_settled())
        self.assertFalse(self.refunds(return_so))

    def test_final_status_still_settles(self):
        origin = self.make_origin('SIG-3', [(100000, 1)])
        return_so = self.make_net_return(origin, 'SIG-R3', [(0, 1, 100000)], status='REFUND_PAID')
        self.assertTrue(return_so._shopee_refund_settled())

    def test_closed_without_evidence_does_not_settle(self):
        origin = self.make_origin('CLS-1', [(100000, 1)])
        return_so = self.make_net_return(origin, 'CLS-R1', [(0, 1, 100000)], status='CLOSED')
        detail = self.detail('CLS-1', 'CLS-R1', original_cost_of_goods_sold=100000, seller_return_refund=0,
                             escrow_amount=90000, commission_fee=10000)
        escrow = self.sync('CLS-1', detail=detail)
        self.assertFalse(return_so._shopee_refund_settled())
        self.assertIn('CLOSED', return_so._shopee_credit_note_blocker())
        return_so._shopee_credit_note_safely()  # what the goods receipt triggers
        self.assertFalse(self.refunds(return_so))
        with self.mock_shopee('CLS-1', detail=detail):
            self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertFalse(self.refunds(return_so))
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)

    def test_closed_after_refund_paid_settles(self):
        origin = self.make_origin('CLS-2', [(100000, 1)])
        return_so = self.make_net_return(origin, 'CLS-R2', [(0, 1, 100000)], status='REFUND_PAID')
        return_so._shopee_set_return_status('CLOSED')
        self.assertTrue(return_so._shopee_refund_settled())

    def test_closed_with_escrow_refund_settles(self):
        origin = self.make_origin('CLS-3', [(100000, 1)])
        return_so = self.make_net_return(origin, 'CLS-R3', [(0, 1, 100000)], status='CLOSED')
        self.sync('CLS-3', detail=self.detail(
            'CLS-3', 'CLS-R3', original_cost_of_goods_sold=100000, seller_return_refund=-100000))
        self.assertTrue(return_so._shopee_refund_settled())

    def test_backlog_creates_notes_from_the_escrow_signal(self):
        origin = self.make_origin('SIG-4', [(100000, 1)])
        return_so = self.make_net_return(origin, 'SIG-R4', [(0, 1, 100000)])
        Order = type(self.env['sale.order'])
        with patch.object(Order, '_shopee_credit_note_safely', autospec=True):
            escrow = self.sync('SIG-4', detail=self.detail(
                'SIG-4', 'SIG-R4', escrow_amount=0, original_cost_of_goods_sold=100000, seller_return_refund=-100000))
        self.assertEqual(escrow.state, 'ready')
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertEqual(len(self.refunds(return_so)), 1)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)

    def test_goods_expected_follows_the_reverse_logistics(self):
        origin = self.make_origin('SIG-5', [(100000, 4)])
        cases = [('RETURN_AND_REFUND', 'LOGISTICS_DELIVERY_DONE', True),
                 ('RETURN_AND_REFUND', False, True),  # returns imported before the field existed: as before
                 ('RETURN_AND_REFUND', 'LOGISTICS_REQUEST_CANCELED', False),
                 ('RETURN_AND_REFUND', 'LOGISTICS_NOT_STARTED', False),
                 ('REFUND_ONLY', 'LOGISTICS_NOT_STARTED', False)]
        for index, (solution, logistics, expected) in enumerate(cases):
            return_so = self.make_net_return(origin, f'SIG-R5-{index}', [(0, 1, 100000)], solution=solution,
                                             logistics=logistics, confirm=False)
            self.assertEqual(return_so._shopee_goods_expected(), expected, (solution, logistics))

    # -- chief accountant 2026-10-09: no goods back = price allowance, not a sales return -------------------
    def _settled_note(self, order_sn, return_sn, **return_kw):
        origin = self.make_origin(order_sn, [(100000, 1)])
        return_so = self.make_net_return(origin, return_sn, [(0, 1, 100000)], status='REFUND_PAID', **return_kw)
        self.shopee_store._shopee_after_return_sync(return_so)
        refund = self.refunds(return_so)
        self.assertEqual(len(refund), 1)
        income = origin.invoice_ids.invoice_line_ids.filtered(lambda line: line.display_type == 'product').account_id
        return refund, refund.invoice_line_ids.filtered(lambda line: line.display_type == 'product'), income

    def _deduction_account(self, code='SPALW1', name='Giảm giá hàng bán'):
        return self.env['account.account'].create({'name': name, 'code': code, 'account_type': 'income'})

    def test_no_goods_note_goes_to_the_allowance_account_with_its_reason(self):
        allowance = self._deduction_account()
        self.shopee_store.write({'shopee_return_allowance_account_id': allowance.id,
                                'shopee_return_goods_account_id': self._deduction_account('SPRET1', 'Trả lại').id})
        refund, lines, _income = self._settled_note(
            'ALW-1', 'ALW-R1', solution='REFUND_ONLY', logistics='LOGISTICS_NOT_STARTED')
        self.assertEqual(lines.account_id, allowance)
        self.assertEqual(refund.ref, 'Sales allowance - customer keeps goods, return order ALW-R1')
        self.assertIn('customer keeps goods', str(refund.narration))

    def test_no_goods_note_without_allowance_account_keeps_the_income_account(self):
        refund, lines, income = self._settled_note('ALW-2', 'ALW-R2', logistics='LOGISTICS_REQUEST_CANCELED')
        self.assertEqual(lines.account_id, income)
        self.assertEqual(refund.ref, 'Sales allowance - customer keeps goods, return order ALW-R2')

    def test_goods_back_note_goes_to_the_sales_return_account(self):
        goods = self._deduction_account('SPRET1', 'Hàng bán bị trả lại')
        self.shopee_store.write({'shopee_return_allowance_account_id': self._deduction_account().id,
                                'shopee_return_goods_account_id': goods.id})
        refund, lines, _income = self._settled_note('ALW-3', 'ALW-R3', logistics='LOGISTICS_DELIVERY_DONE')
        self.assertEqual(lines.account_id, goods)
        self.assertEqual(refund.ref, 'Sales returns - return order ALW-R3')

    def test_goods_back_note_without_account_keeps_the_income_account(self):
        refund, lines, income = self._settled_note('ALW-4', 'ALW-R4', logistics='LOGISTICS_DELIVERY_DONE')
        self.assertEqual(lines.account_id, income)
        self.assertEqual(refund.ref, 'Sales returns - return order ALW-R4')

    def test_the_two_deduction_accounts_cannot_be_the_same(self):
        account = self._deduction_account('SPDED1', 'Các khoản giảm trừ doanh thu')
        with self.assertRaisesRegex(ValidationError, 'must be different'):
            self.shopee_store.write({'shopee_return_allowance_account_id': account.id,
                                    'shopee_return_goods_account_id': account.id})

    def test_deduction_accounts_must_be_income_accounts(self):
        expense = self.env['account.account'].create({'name': 'Not income', 'code': 'SPALW2',
                                                      'account_type': 'expense'})
        for field in ('shopee_return_allowance_account_id', 'shopee_return_goods_account_id'):
            with self.assertRaisesRegex(ValidationError, 'must be an income account'):
                self.shopee_store[field] = expense

    # -- Task 3 (#3): multi-return escrow evidence (D1, D7) ---------------------------------------------
    def _two_returns_origin(self, order_sn):
        origin = self.make_origin(order_sn, [(100000, 1), (100000, 1)])
        return_a = self.make_net_return(origin, f'{order_sn}-RET-A', [(0, 1, 100000)])
        return_b = self.make_net_return(origin, f'{order_sn}-RET-B', [(1, 1, 100000)])
        return_a.omni_shopee_refund_amount = 100000
        return_b.omni_shopee_refund_amount = 100000
        return origin, return_a, return_b

    def test_one_refund_for_two_equal_returns_proves_neither(self):
        _origin, return_a, return_b = self._two_returns_origin('T3-1')
        return_sns = [return_a.omni_shopee_return_sn, return_b.omni_shopee_return_sn]
        detail = self.detail(
            'T3-1', return_sns,
            original_cost_of_goods_sold=200000, cost_of_goods_sold=100000,
            seller_return_refund=-100000, escrow_amount=90000,
            seller_transaction_fee=10000)
        escrow = self.sync('T3-1', detail=detail)
        self.assertFalse(self.refunds(return_a))
        self.assertFalse(self.refunds(return_b))
        self.assertEqual(escrow.state, 'ready')
        with patch.object(type(escrow), '_wait_or_timeout', autospec=True) as wait:
            escrow._try_post()
        self.assertIn('confirm the refund', wait.call_args.args[1])

    def test_refund_covering_both_returns_settles_both(self):
        _origin, return_a, return_b = self._two_returns_origin('T3-2')
        return_sns = [return_a.omni_shopee_return_sn, return_b.omni_shopee_return_sn]
        detail = self.detail(
            'T3-2', return_sns,
            original_cost_of_goods_sold=200000, cost_of_goods_sold=0,
            seller_return_refund=-200000, escrow_amount=-10000,
            seller_transaction_fee=10000)
        escrow = self.sync('T3-2', detail=detail)
        self.assertEqual(len(self.refunds(return_a)), 1)
        self.assertEqual(self.refunds(return_a).amount_total, 100000)
        self.assertEqual(len(self.refunds(return_b)), 1)
        self.assertEqual(self.refunds(return_b).amount_total, 100000)
        self.assert_posted(escrow, 10000, payment_type='outbound')

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_unbalanced_escrow_blocks_both_proven_returns(self):
        _origin, return_a, return_b = self._two_returns_origin('ESCROW-MULTI')
        returns = return_a | return_b
        returns.omni_shopee_refund_amount = 80000
        escrow = self.sync('ESCROW-MULTI', detail=self.detail(
            'ESCROW-MULTI', returns.mapped('omni_shopee_return_sn'),
            original_cost_of_goods_sold=200000, cost_of_goods_sold=40000,
            seller_return_refund=-160000, escrow_amount=30000, seller_transaction_fee=10000))
        for order in returns:
            self.assertTrue(order._shopee_refund_settled())
            self.assertFalse(order.invoice_ids)
            self.assertEqual(len(order.activity_ids.filtered(
                lambda activity: activity.omni_alert_key == 'shopee_credit_note_creation_error')), 1)
        self.assertEqual(escrow.state, 'ready')

    def test_a_missing_refund_amount_proves_no_return_of_a_two_return_escrow(self):
        _origin, return_a, return_b = self._two_returns_origin('T3-3')
        return_b.omni_shopee_refund_amount = 0
        return_sns = [return_a.omni_shopee_return_sn, return_b.omni_shopee_return_sn]
        detail = self.detail(
            'T3-3', return_sns,
            original_cost_of_goods_sold=200000, cost_of_goods_sold=0,
            seller_return_refund=-200000, escrow_amount=-10000,
            seller_transaction_fee=10000)
        escrow = self.sync('T3-3', detail=detail)
        self.assertFalse(self.refunds(return_a))
        self.assertFalse(self.refunds(return_b))
        self.assertEqual(escrow.state, 'ready')

    def test_unproven_return_settled_by_its_status_lets_its_credit_note_through(self):
        _origin, return_a, return_b = self._two_returns_origin('T3-4')
        return_sns = [return_a.omni_shopee_return_sn, return_b.omni_shopee_return_sn]
        detail = self.detail(
            'T3-4', return_sns,
            original_cost_of_goods_sold=200000, cost_of_goods_sold=100000,
            seller_return_refund=-100000, escrow_amount=90000,
            seller_transaction_fee=10000)
        escrow = self.sync('T3-4', detail=detail)
        self.assertFalse(self.refunds(return_a))
        self.assertFalse(self.refunds(return_b))
        self.assertEqual(escrow.state, 'ready')
        return_a._shopee_set_return_status('REFUND_PAID', return_a.omni_shopee_refund_amount)
        self.shopee_store.with_context(queue_job__no_delay=True)._shopee_return_credit_note_backlog()
        self.assertEqual(len(self.refunds(return_a)), 1)
        self.assertEqual(self.refunds(return_a).amount_total, 100000)
        self.assertFalse(self.refunds(return_b))
        self.assertEqual(escrow.state, 'ready')

    @mute_logger('odoo.addons.omni_shopee_payment.models.sale_order')
    def test_incomplete_escrow_does_not_clear_a_refund_mismatch(self):
        _origin, return_a, return_b = self._two_returns_origin('T3-223')
        return_a.omni_shopee_refund_amount = 60000
        return_a._shopee_set_return_status('REFUND_PAID', return_a.omni_shopee_refund_amount)
        detail = self.detail(
            'T3-223', [return_a.omni_shopee_return_sn, return_b.omni_shopee_return_sn],
            original_cost_of_goods_sold=200000, cost_of_goods_sold=100000,
            seller_return_refund=-100000, escrow_amount=90000, seller_transaction_fee=10000)
        self.sync('T3-223', detail=detail)
        return_a._shopee_credit_note_safely()
        self.assertFalse(self.refunds(return_a))
        self.assertFalse(self.refunds(return_b))

    def test_claw_back_on_a_two_return_escrow_proves_neither(self):
        origin = self.make_origin('T3-5', [(100000, 1), (100000, 1)])
        return_a = self.make_net_return(origin, 'T3-5-RET-A', [(0, 1, 100000)], refund_type='RRAOC',
                                        logistics='LOGISTICS_REQUEST_CANCELED')
        return_b = self.make_net_return(origin, 'T3-5-RET-B', [(1, 1, 100000)], refund_type='RRAOC',
                                        logistics='LOGISTICS_REQUEST_CANCELED')
        detail = self.detail(
            'T3-5', [return_a.omni_shopee_return_sn, return_b.omni_shopee_return_sn],
            adjustments=[(AFTER_RELEASE, -150000, 'Trả hàng/ Hoàn tiền')],
            original_cost_of_goods_sold=200000, cost_of_goods_sold=200000,
            escrow_amount=150000, escrow_amount_after_adjustment=0,
            seller_transaction_fee=50000)
        escrow = self.sync('T3-5', detail=detail)
        self.assert_posted(escrow, 150000)
        self.assertFalse(return_a._shopee_refund_settled())
        self.assertFalse(return_b._shopee_refund_settled())
        self.assertFalse(self.refunds(return_a))
        self.assertFalse(self.refunds(return_b))

    def test_fresh_evidence_with_two_late_returns_proves_neither(self):
        origin = self.make_origin('T3-6', [(100000, 1), (100000, 1)])
        detail = self.detail('T3-6', 'NOT-A-RETURN', original_cost_of_goods_sold=200000,
                             escrow_amount=180000, commission_fee=20000)
        detail['return_order_sn_list'] = []
        escrow = self.sync('T3-6', detail=detail)
        self.assert_posted(escrow, 180000)
        return_1 = self.make_net_return(origin, 'T3-6-LATE-1', [(0, 1, 100000)],
                                        refund_type='RRAOC', solution='REFUND_ONLY')
        return_2 = self.make_net_return(origin, 'T3-6-LATE-2', [(1, 1, 100000)],
                                        refund_type='RRAOC', solution='REFUND_ONLY')
        detail['return_order_sn_list'] = ['T3-6-LATE-1', 'T3-6-LATE-2']
        detail['order_income']['escrow_amount_after_adjustment'] = 0
        detail['order_income']['order_adjustment'] = [
            {'date': AFTER_RELEASE, 'amount': -90000, 'currency': self.company.currency_id.name,
             'adjustment_reason': 'Trả hàng/ Hoàn tiền'}]
        self.sync('T3-6', detail=detail)
        self.assertFalse(return_1._shopee_refund_settled())
        self.assertFalse(return_2._shopee_refund_settled())
        self.assertFalse(self.refunds(return_1))
        self.assertFalse(self.refunds(return_2))

    def test_return_webhook_and_escrow_jobs_use_return_cron_user(self):
        escrow, return_so, *_ = self._posted_before_late_return()
        operator = new_test_user(
            self.env, login='return_push_operator',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        self.env.ref('omni_shopee_return.ir_cron_shopee_sync_returns').user_id = operator
        (return_so | return_so.omni_return_origin_id).user_id = operator
        store = self.shopee_store.sudo()
        return_sn = return_so.omni_shopee_return_sn
        self.assertTrue(store._shopee_dispatch_webhook_event(29, {'return_sn': return_sn}))
        queue = self.env['queue.job']
        event = queue.search([('method_name', '=', '_shopee_process_return'),
                              ('identity_key', '=like', f'shopee:{store.id}:29:%')])
        self.assertEqual(len(event), 1)
        detail = {'return_sn': return_sn, 'order_sn': escrow.order_sn, 'status': 'ACCEPTED',
                  'return_solution': 'REFUND_ONLY', 'return_refund_type': 'RRAOC'}
        evidence_key = f'shopee_escrow:{store.id}:{escrow.order_sn}'
        self.assertFalse(queue.search([('identity_key', '=', evidence_key)]))
        with patch.object(ShopeeAPIClient, 'get_return_detail', return_value=detail) as fetch:
            Job.load(self.env, event.uuid).perform()
        fetch.assert_called_once_with(return_sn)
        evidence = queue.search([('identity_key', '=', evidence_key), ('method_name', '=', '_shopee_sync_escrow')])
        self.assertEqual(len(evidence), 1)
        for queued in (event, evidence):
            with self.subTest(method=queued.method_name):
                env = Job.load(self.env, queued.uuid).recordset.env
                self.assertEqual((queued.user_id.id, env.uid, env.su), (operator.id, operator.id, False))

    def test_to_return_webhook_code_3_uses_return_cron_user_and_defers_without_it(self):
        """F1: TO_RETURN push code 3 must queue _shopee_sync_returns under the return cron user, never uid=1."""
        operator = new_test_user(
            self.env, login='sp_code3_return_user',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        cron = self.env.ref('omni_shopee_return.ir_cron_shopee_sync_returns')
        cron.sudo().user_id = operator
        self.shopee_store.write({'is_active': True, 'shopee_webhook_order_status': True})

        ok = self.shopee_store.sudo()._shopee_dispatch_webhook_event(
            3, {'ordersn': 'TO-RET-USER-1', 'status': 'TO_RETURN'},
        )
        self.assertTrue(ok)
        queued = self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_return_sync:{self.shopee_store.id}'),
            ('method_name', '=', '_shopee_sync_returns'),
        ])
        self.assertEqual(len(queued), 1)
        env = Job.load(self.env, queued.uuid).recordset.env
        self.assertEqual((queued.user_id.id, env.uid, env.su), (operator.id, operator.id, False))

        # With an unsafe superuser on the return cron, dispatch must defer and never enqueue _shopee_sync_returns.
        cron.sudo().user_id = self.env.ref('base.user_root')
        with mute_logger('odoo.addons.omni_core.models.omni_store'):
            deferred = self.shopee_store.with_context(shopee_webhook_inbox=True).sudo()._shopee_dispatch_webhook_event(
                3, {'ordersn': 'TO-RET-USER-2', 'status': 'TO_RETURN'},
            )
        self.assertFalse(deferred)
        self.assertFalse(self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_return_recon:{self.shopee_store.id}:TO-RET-USER-2'),
        ]))

    def test_refund_evidence_job_keeps_enqueue_user_without_sudo(self):
        """F1: an elevated caller must not persist superuser privileges into the accounting job."""
        escrow, return_so, detail, snapshot = self._posted_before_late_return()
        operator = new_test_user(
            self.env, login='sp_evidence_operator',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        store = self.shopee_store.with_user(operator).sudo()
        store._shopee_after_return_sync(return_so.with_user(operator))
        queued = self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_escrow:{store.id}:LATE-EVIDENCE')])
        self.assertEqual(len(queued), 1)
        job = Job.load(self.env, queued.uuid)
        self.assertEqual((job.recordset.env.uid, job.recordset.env.su), (operator.id, False))
        self.assertEqual(job.recordset.env.company, self.company)
        self.assertEqual(job.channel, 'root.shopee')
        with self.mock_shopee('LATE-EVIDENCE', detail=detail):
            job.perform()
        self.assertEqual((self.refunds(return_so).state, self.refunds(return_so).amount_total),
                         ('posted', 100000))
        self.assertEqual(escrow.read(sorted(FROZEN_FIELDS)), snapshot)

    def test_refund_evidence_job_cannot_elevate_salesperson(self):
        """F1: a sales-only enqueue user cannot silently post accounting documents."""
        _escrow, return_so, detail, _snapshot = self._posted_before_late_return()
        seller = new_test_user(
            self.env, login='sp_evidence_seller',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)])
        (return_so | return_so.omni_return_origin_id).user_id = seller
        self.shopee_store.with_user(seller)._shopee_after_return_sync(return_so.with_user(seller))
        queued = self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_escrow:{self.shopee_store.id}:LATE-EVIDENCE')])
        self.assertEqual(len(queued), 1)
        job = Job.load(self.env, queued.uuid)
        self.assertEqual((job.recordset.env.uid, job.recordset.env.su), (seller.id, False))
        with self.mock_shopee('LATE-EVIDENCE', detail=detail), self.assertRaises(AccessError):
            with self.env.cr.savepoint():
                job.perform()
        self.assertFalse(self.refunds(return_so))
