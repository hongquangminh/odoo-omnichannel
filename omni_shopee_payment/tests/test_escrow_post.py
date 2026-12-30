# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long

from datetime import date, datetime, timezone
from unittest.mock import patch

from odoo.tests.common import new_test_user

from odoo.addons.omni_core.tests.common import FakeOmniAdapter  # pylint: disable=import-error,no-name-in-module

from .common import RELEASE_TS, ShopeePaymentCase
from .escrow_fixtures import ESCROW_FIXTURES

PLAIN = [sn for sn, d in ESCROW_FIXTURES.items() if d['order_income'].get('cost_of_goods_sold')]


class TestEscrowAdjustmentEvidence(ShopeePaymentCase):

    def test_unlinked_refunds_are_not_service_fees(self):
        usd = self.env.ref('base.USD')
        prices = self.env['product.pricelist'].create({'name': 'USD adjustments', 'currency_id': usd.id})
        for tag, reason in [('en', 'Refund'), ('vi', 'Trả hàng/ Hoàn tiền'), ('late', ' REFUND '),
                            ('fee', 'Service fee')]:
            with self.subTest(tag=tag):
                sn = 'SYN-UNLINKED-' + tag
                invoice = self.invoice(self.make_order(sn, 100000, pricelist=prices))
                item = {'amount': -30000, 'currency': 'USD', 'adjustment_reason': reason}
                if tag == 'late':
                    item['date'] = RELEASE_TS + 60
                income = {'escrow_amount': 100000, 'escrow_amount_after_adjustment': 70000,
                          'total_adjustment_amount': -30000, 'order_adjustment': [item]}
                for _attempt in range(2):
                    escrow = self.sync(sn, detail={'order_sn': sn, 'order_income': income}, shopee_currency='USD')
                    if tag == 'fee':
                        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
                        self.assertEqual(escrow.payment_id.amount, 70000)
                        self.assertEqual(escrow.line_ids.move_line_id.amount_currency, 30000)
                        self.assertEqual(len(escrow.settlement_log_ids), 1)
                        self.assertFalse(invoice.amount_residual)
                    else:
                        self.assertEqual(escrow.state, 'to_review')
                        escrow.with_user(self.accountant).action_retry()
                        self.assertEqual(escrow.state, 'to_review')
                        self.assertFalse(escrow.payment_id or escrow.settlement_id or escrow.line_ids.move_line_id)
                        self.assertEqual(invoice.amount_residual, 100000)

    def test_return_adjustments_require_currency_and_timing(self):
        usd = self.env.ref('base.USD')
        prices = self.env['product.pricelist'].create({'name': 'USD release', 'currency_id': usd.id})
        early = {'amount': -30000, 'currency': 'USD', 'date': RELEASE_TS - 60}
        late = dict(early, date=RELEASE_TS + 60)
        for tag, items, payment in (
            ('foreign', [dict(early, currency='VND')], None),
            ('mixed', [dict(early, amount=-20000), dict(late, amount=-10000, currency='VND')], None),
            ('unknown', [dict(late, currency=None)], None),
            ('undated', [{'amount': -30000, 'currency': 'USD'}], None),
            ('zero-date', [dict(early, date=0)], None),
            ('total-only', None, None),
            ('early', [early], 70000),
            ('late', [late], 100000),
        ):
            with self.subTest(tag=tag):
                sn = 'SYN-TIMING-' + tag
                invoice = self.invoice(self.make_order(sn, 100000, pricelist=prices))
                income = {'escrow_amount': 100000, 'escrow_amount_after_adjustment': 70000,
                          'total_adjustment_amount': -30000, 'order_adjustment': items}
                detail = {'order_sn': sn, 'return_order_sn_list': ['RET-' + sn], 'order_income': income}
                escrow = self.sync(sn, detail=detail, shopee_currency='USD')
                if payment is None:
                    self.assertEqual(escrow.state, 'to_review')
                    escrow.with_user(self.accountant).action_retry()
                    self.assertEqual(escrow.state, 'to_review')
                    self.assertFalse(escrow.payment_id or escrow.settlement_id or escrow.line_ids.move_line_id)
                    self.assertEqual(invoice.amount_residual, 100000)
                else:
                    self.assertEqual(escrow.state, 'posted', escrow.review_reason)
                    self.assertEqual(escrow.payment_id.amount, payment)
                    self.assertEqual(escrow.fee_total, 100000 - payment)
                    self.assertFalse(invoice.amount_residual)

    def test_retry_requires_explicit_after_amount_even_for_balanced_zero(self):
        for late in (False, True):
            with self.subTest(late=late):
                sn = f'SYN-RETRY-{late}'
                order = self.make_order(sn, 100000)
                invoice = self.invoice(order)
                income = {'escrow_amount': 100000 if late else 0, 'escrow_amount_after_adjustment': 0}
                if late:
                    income['order_adjustment'] = [{'date': RELEASE_TS + 3600, 'amount': -100000,
                                                   'currency': self.company.currency_id.name}]
                else:
                    returned = self.make_return(order, 'RET-' + sn)
                    refund = returned._create_invoices(final=True)
                    refund.action_post()
                    income['seller_return_refund'] = -100000
                detail = {'order_sn': sn, 'return_order_sn_list': ['RET-' + sn], 'order_income': income}
                # Simulate an existing review record normalized before missing amounts were rejected at import.
                escrow = self.sync(sn, released=False, detail=detail)
                release = datetime.fromtimestamp(RELEASE_TS, tz=timezone.utc).replace(tzinfo=None)
                escrow._apply_escrow_detail(detail, release_time=release)
                escrow.state = 'to_review'
                missing = income.copy()
                del missing['escrow_amount_after_adjustment']
                for stored in (missing, dict(missing, escrow_amount_after_adjustment=None)):
                    escrow.raw_data = dict(detail, order_income=stored)
                    escrow.with_user(self.accountant).action_retry()
                    self.assertEqual(escrow.state, 'to_review')
                    self.assertFalse(escrow.payment_id or escrow.settlement_id)
                    self.assertEqual(invoice.amount_residual, 100000)
                escrow.raw_data = detail
                escrow.with_user(self.accountant).action_retry()
                self.assertEqual(escrow.state, 'posted', escrow.review_reason)
                self.assertEqual(escrow.settlement_type, 'payment' if late else 'reconcile')
                self.assertFalse(invoice.amount_residual)

    def test_unsubstantiated_change_requires_review_without_items(self):
        usd = self.env.ref('base.USD')
        prices = self.env['product.pricelist'].create({'name': 'USD escrow', 'currency_id': usd.id})
        for sn, evidence in [('SYN-ABSENT', {}), ('SYN-NULL', {'order_adjustment': None}),
                             ('SYN-EMPTY', {'order_adjustment': []})]:
            with self.subTest(sn=sn):
                invoice = self.invoice(self.make_order(sn, 100000, pricelist=prices))
                income = {'escrow_amount': 100000, 'escrow_amount_after_adjustment': 70000, **evidence}
                detail = {'order_sn': sn, 'order_income': income}
                escrow = self.sync(sn, detail=detail, shopee_currency='USD')
                self.assertEqual(escrow.state, 'to_review')
                self.assertIn('30000', escrow.review_reason)
                escrow.with_user(self.accountant).action_retry()
                self.assertEqual(escrow.state, 'to_review')
                self.assertFalse(escrow.payment_id or escrow.settlement_id)
                self.assertFalse(escrow.line_ids.move_line_id)
                self.assertEqual(invoice.amount_residual, 100000)

    def test_reported_total_supports_change_without_items(self):
        sn = 'SYN-TOTAL-ONLY'
        invoice = self.invoice(self.make_order(sn, 100000))
        income = {'escrow_amount': 100000, 'escrow_amount_after_adjustment': 70000,
                  'total_adjustment_amount': -30000}
        escrow = self.sync(sn, detail={'order_sn': sn, 'order_income': income})
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(escrow.payment_id.amount, 70000)
        self.assertEqual(escrow.fee_total, 30000)
        self.assertFalse(invoice.amount_residual)

    def _sync_adjustments(self, sn, after, late, **extra):
        pricelist = self.env['product.pricelist'].create({'name': sn, 'currency_id': self.vnd.id})
        invoice = self.invoice(self.make_order(sn, 100000, pricelist=pricelist))
        income = {
            'escrow_amount': 100000, 'escrow_amount_after_adjustment': after,
            'order_adjustment': [{'date': RELEASE_TS + 3600, 'amount': late, 'currency': 'VND'}],
            **extra,
        }
        detail = {'order_sn': sn, 'return_order_sn_list': ['RET-' + sn], 'order_income': income}
        return invoice, self.sync(sn, detail=detail, shopee_currency='VND')

    def test_contradictory_adjustments_keep_receivable_open(self):
        for after in (0, 10000):
            with self.subTest(after=after):
                sn = f'SYN-CONFLICT-{after}'
                invoice, escrow = self._sync_adjustments(sn, after, -30000)
                self.assertEqual(escrow.state, 'to_review')
                self.assertIn(str(70000 - after), escrow.review_reason)
                escrow.action_retry()
                self.assertEqual(escrow.state, 'to_review')
                self.assertFalse(escrow.payment_id or escrow.settlement_id)
                self.assertEqual(invoice.amount_residual, 100000)
                self.assertFalse(escrow.line_ids.move_line_id)

    def test_conflicting_reported_total_blocks_balanced_items(self):
        invoice, escrow = self._sync_adjustments('SYN-TOTAL', 70000, -30000, total_adjustment_amount=0)
        self.assertEqual(escrow.state, 'to_review')
        self.assertEqual(invoice.amount_residual, 100000)
        self.assertFalse(escrow.payment_id)

    def test_accountant_retries_after_itemized_adjustment_arrives(self):
        sn = 'SYN-CORRECTED'
        invoice, escrow = self._sync_adjustments(sn, 0, -30000, total_adjustment_amount=-100000)
        self.assertEqual(escrow.state, 'to_review')
        detail = escrow.raw_data.copy()
        income = detail['order_income']
        early = {'date': RELEASE_TS - 60, 'amount': -70000, 'currency': 'VND'}
        detail['order_income'] = dict(income, order_adjustment=[early, *income['order_adjustment']])
        self.sync(sn, detail=detail, shopee_currency='VND')
        self.assertEqual(escrow.state, 'to_review')
        escrow.with_user(self.accountant).action_retry()
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(escrow.payment_id.amount, 30000)
        self.assertEqual(escrow.line_ids.move_line_id.amount_currency, 70000)
        self.assertFalse(invoice.amount_residual)

    def test_invalid_adjustment_total_goes_to_review(self):
        invoice, escrow = self._sync_adjustments('SYN-BAD-TOTAL', 70000, -30000, total_adjustment_amount=True)
        self.assertEqual(escrow.state, 'to_review')
        self.assertEqual(invoice.amount_residual, 100000)

    def test_supported_adjustments_settle_original_release(self):
        for after in (0, 70000):
            with self.subTest(after=after):
                late = after - 100000
                invoice, escrow = self._sync_adjustments(
                    f'SYN-PROVEN-{after}', after, late, total_adjustment_amount=late)
                self.assertEqual(escrow.state, 'posted', escrow.review_reason)
                self.assertEqual(escrow.payment_id.amount, 100000)
                self.assertFalse(escrow.fee_total)
                self.assertFalse(invoice.amount_residual)

    def test_reported_total_at_tolerance_is_accepted(self):
        self.shopee_store.shopee_payment_tolerance = 1
        invoice, escrow = self._sync_adjustments('SYN-ROUND', 70000, -30000, total_adjustment_amount=-30001)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(escrow.payment_id.amount, 100000)
        self.assertFalse(invoice.amount_residual)


class TestEscrowPost(ShopeePaymentCase):

    def _settle(self, order_sn):
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        invoice = self.invoice(order)
        return order, invoice, self.sync(order_sn)

    def test_manual_shopee_import_can_settle_escrow(self):
        store = self.shopee_store
        store.import_enabled = True
        store.fallback_product_id = self.product
        state = self.env["omni.order.state"].search([
            ("store_id", "=", store.id), ("code", "=", "READY_TO_SHIP"),
        ])
        state.write({
            "confirm_order": True, "create_invoice": True, "validate_invoice": True,
            "invoice_journal_id": self.sale_journal.id,
        })
        self.partner._omni_create_mapping(store, "test-buyer")
        self.product._omni_create_mapping(store, "test-product")
        order_sn = "TEST-MANUAL-ESCROW"
        amount = 50.0
        FakeOmniAdapter.shared_orders.append({
            "id": order_sn, "status": "READY_TO_SHIP", "currency": self.company.currency_id.name,
            "customer": {"id": "test-buyer"},
            "lines": [{
                "id": "line", "product_code": "test-product", "qty": 1.0, "price_unit": amount,
            }],
        })
        self.assertFalse(self.manager_a.has_group("account.group_account_invoice"))
        with patch.object(type(store), "_omni_get_adapter", autospec=True, side_effect=FakeOmniAdapter):
            store.with_user(self.manager_a).action_omni_import_orders_now()
            self.perform_jobs()

        order = self.env["sale.order"]._omni_from_external(store, order_sn)
        self.assertFalse(order.omni_state_error)
        invoice = order.invoice_ids
        self.assertEqual(invoice.mapped("state"), ["posted"])
        receivable = invoice.line_ids.filtered(lambda line: line.account_id == self.receivable)
        self.assertEqual(receivable.balance, amount)
        detail = {
            "order_sn": order_sn,
            "order_income": {
                "cost_of_goods_sold": amount, "escrow_amount": amount, "escrow_amount_after_adjustment": amount,
            },
        }
        escrow = self.sync(order_sn, detail=detail)
        self.assertEqual(escrow.state, "posted", escrow.review_reason)
        self.assertTrue(receivable.reconciled)
        self.assertEqual(invoice.amount_residual, 0)

    def test_full_balance_every_plain_fixture(self):
        for order_sn in PLAIN:
            with self.subTest(order_sn=order_sn):
                _order, invoice, escrow = self._settle(order_sn)
                self.assertEqual(escrow.state, 'posted', escrow.review_reason)
                self.assertTrue(invoice.currency_id.is_zero(invoice.amount_residual))
                payment = escrow.payment_id
                self.assertEqual(payment.journal_id, self.wallet)
                self.assertEqual(payment.amount, escrow.escrow_amount_after_adjustment)
                move_lines = payment.move_id.line_ids
                fee_lines = move_lines.filtered(lambda line: line.account_id == self.clearing)
                # one move line per fee line: the withholding drop / write-off collapse would break this
                self.assertEqual(len(fee_lines), len(escrow.line_ids))
                self.assertEqual(sorted(fee_lines.mapped('debit')), sorted(escrow.line_ids.mapped('amount')))
                self.assertEqual(fee_lines.partner_id, self.shopee_partner)
                self.assertEqual(escrow.settlement_type, 'payment')
                self.assertEqual(escrow.settlement_id.payment_id, payment)
                self.assertTrue(escrow.settlement_id.partial_ids)
                self.assertEqual(len(escrow.settlement_id.partial_snapshot), len(escrow.settlement_id.partial_ids))

    def test_second_try_post_is_noop(self):
        _order, _invoice, escrow = self._settle('SYN-ORDER-16')
        escrow._try_post()
        self.sync('SYN-ORDER-16')
        self.assertEqual(self.env['account.payment'].search_count(
            [('memo', '=', 'SYN-ORDER-16'), ('journal_id', '=', self.wallet.id)]), 1)

    def test_in_tolerance_difference_on_adjustment(self):
        # the smallest amount the company currency holds (1 VND, which has no decimals), within the default tolerance
        unit = self.env.company.currency_id.rounding
        order_sn = 'SYN-ORDER-16'
        order = self.make_order(order_sn, self.invoice_amount(order_sn) + unit)
        invoice = self.invoice(order)
        escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'posted')
        adj = escrow.payment_id.move_id.line_ids.filtered(lambda line: line.account_id == self.adjust)
        self.assertAlmostEqual(sum(adj.mapped('balance')), unit)
        self.assertTrue(invoice.currency_id.is_zero(invoice.amount_residual))

    def test_consolidated_invoice_within_tolerance_goes_to_review(self):
        order_sn = 'TEST-CONSOLIDATED-A'
        order = self.make_order(order_sn, 50)
        other = self.make_order('TEST-CONSOLIDATED-B', 1)
        self.shopee_store.shopee_payment_tolerance = 1
        invoice = self.invoice(order | other)
        self.assertEqual(invoice.amount_residual, 51)
        self.assertEqual(invoice.invoice_line_ids.sale_line_ids.order_id, order | other)

        escrow = self.sync(order_sn, detail={
            'order_sn': order_sn,
            'order_income': {'cost_of_goods_sold': 50, 'escrow_amount': 50, 'escrow_amount_after_adjustment': 50},
        })

        self.assertEqual(escrow.state, 'to_review', escrow.review_reason)
        self.assertIn('unrelated sales order', escrow.review_reason)
        self.assertFalse(self.env['account.payment'].search([('memo', '=', order_sn)]))
        self.assertFalse(escrow.settlement_log_ids)
        self.assertEqual(invoice.payment_state, 'not_paid')
        self.assertEqual(invoice.amount_residual, 51)

    def test_negative_escrow_outbound(self):
        order_sn = 'SYN-ORDER-09'
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(order)
        return_so = self.make_return(order, self.fixture_return_sn(order_sn))
        refund = return_so._create_invoices(final=True)
        refund.action_post()
        escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(escrow.payment_id.payment_type, 'outbound')
        self.assertEqual(escrow.payment_id.amount, 38200)

    def test_zero_escrow_no_fees_reconcile_only(self):
        order_sn = 'ZERO1'
        order = self.make_order(order_sn, 100000)
        invoice = self.invoice(order)
        return_so = self.make_return(order, 'RZERO1')
        refund = return_so._create_invoices(final=True)
        refund.action_post()
        detail = {'order_sn': order_sn, 'return_order_sn_list': ['RZERO1'],
                  'order_income': {'original_cost_of_goods_sold': 100000, 'seller_return_refund': -100000,
                                   'escrow_amount': 0, 'escrow_amount_after_adjustment': 0}}
        escrow = self.sync(order_sn, detail=detail)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(escrow.settlement_type, 'reconcile')
        self.assertFalse(escrow.payment_id)
        self.assertTrue(invoice.currency_id.is_zero(invoice.amount_residual))
        self.assertTrue(escrow.settlement_id.partial_ids)

    def test_zero_escrow_in_tolerance_leaves_one_line_open(self):
        order_sn = 'ZERO2'
        order = self.make_order(order_sn, 100000)
        invoice = self.invoice(order)
        return_so = self.make_return(order, 'RZERO2')
        unit = self.env.company.currency_id.rounding  # 1 VND, which has no decimals
        return_so.order_line.price_unit = 100000 - unit
        refund = return_so._create_invoices(final=True)
        refund.action_post()
        detail = {'order_sn': order_sn, 'return_order_sn_list': ['RZERO2'],
                  'order_income': {'original_cost_of_goods_sold': 100000, 'seller_return_refund': -100000,
                                   'escrow_amount': 0, 'escrow_amount_after_adjustment': 0}}
        escrow = self.sync(order_sn, detail=detail)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertEqual(escrow.settlement_type, 'reconcile')
        self.assertAlmostEqual(escrow.difference, unit)
        self.assertAlmostEqual(invoice.amount_residual, unit)
        self.assertTrue(refund.currency_id.is_zero(refund.amount_residual))

    def test_partial_reconcile_with_zero_sum_goes_to_review(self):
        """Open +X and -X sum to zero and some partial exists: the per-line check must still refuse."""
        order_sn = 'SYN-ORDER-16'
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        invoice = self.invoice(order)
        other = self.invoice(self.make_order('OTHER-1', 1000))
        other_payment = self.env['account.payment'].create({
            'payment_type': 'inbound', 'partner_type': 'customer', 'partner_id': other.partner_id.id,
            'amount': 1000, 'journal_id': self.wallet.id})
        other_payment.action_post()
        unrelated = (other | other_payment.move_id).line_ids.filtered(
            lambda line: line.account_id.account_type == 'asset_receivable')
        Escrow = type(self.env['omni.shopee.escrow'])
        original = Escrow._reconcile_capturing
        # reconciles an unrelated pair: `created` is non-empty, the settled lines stay open (+X / -X)
        with patch.object(Escrow, '_reconcile_capturing', autospec=True,
                          side_effect=lambda escrow, lines: original(escrow, unrelated)):
            escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'to_review')
        self.assertIn('Receivable remains open', escrow.review_reason)
        self.assertFalse(self.env['account.payment'].search(
            [('memo', '=', order_sn), ('journal_id', '=', self.wallet.id)]))
        self.assertFalse(escrow.settlement_log_ids)
        self.assertEqual(invoice.payment_state, 'not_paid')

    def test_method_line_without_outstanding_goes_to_review(self):
        order_sn = 'SYN-ORDER-16'
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(order)
        # edited after configuration: the constraint does not run, the preflight must catch it
        self.wallet.inbound_payment_method_line_ids.write({'payment_account_id': False})
        escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'to_review')
        self.assertIn('outstanding', escrow.review_reason)
        self.assertFalse(self.env['account.payment'].search(
            [('memo', '=', order_sn), ('journal_id', '=', self.wallet.id)]))

    def test_failed_reconcile_check_rolls_back(self):
        order_sn = 'SYN-ORDER-16'
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(order)
        Escrow = type(self.env['omni.shopee.escrow'])
        with patch.object(Escrow, '_reconcile_capturing', autospec=True,
                          return_value=self.env['account.partial.reconcile']):
            escrow = self.sync(order_sn)
        self.assertEqual(escrow.state, 'to_review')
        self.assertFalse(self.env['account.payment'].search(
            [('memo', '=', order_sn), ('journal_id', '=', self.wallet.id)]))
        self.assertFalse(escrow.settlement_log_ids)

    def test_company_currency_rounding(self):
        if self.env.company.currency_id == self.vnd:
            self.skipTest('company currency is VND')
        pricelist = self.env['product.pricelist'].create({'name': 'VND R', 'currency_id': self.vnd.id})
        for order_sn in ('SYN-ORDER-13', 'SYN-ORDER-07'):  # 4-5 fee lines each: rounding accumulates
            with self.subTest(order_sn=order_sn):
                order = self.make_order(order_sn, self.invoice_amount(order_sn), pricelist=pricelist)
                invoice = self.invoice(order)
                escrow = self.sync(order_sn, shopee_currency='VND')
                self.assertEqual(escrow.state, 'posted', escrow.review_reason)
                move = escrow.payment_id.move_id
                company_cur = self.env.company.currency_id
                self.assertTrue(company_cur.is_zero(sum(move.line_ids.mapped('balance'))))
                for line in escrow.line_ids:
                    expected_name = f'{order_sn} {line.label}'
                    aml = move.line_ids.filtered(lambda m, exp=expected_name: m.name == exp)
                    converted = self.vnd._convert(
                        line.amount, company_cur, self.env.company, escrow._release_date())
                    self.assertEqual(aml.balance, converted)
                # per receivable line, both currencies (account.move has no amount_residual_currency,
                # and its amount_residual is in the invoice currency): invoice + payment counterpart
                receivables = (invoice | move).line_ids.filtered(
                    lambda aml: aml.account_id.account_type == 'asset_receivable')
                self.assertEqual(len(receivables), 2)
                for aml in receivables:
                    self.assertEqual(aml.currency_id, self.vnd)
                    self.assertTrue(self.vnd.is_zero(aml.amount_residual_currency), aml.name)
                    self.assertTrue(company_cur.is_zero(aml.amount_residual), aml.name)
                    self.assertTrue(aml.reconciled, aml.name)

    def test_multi_currency_company_usd_escrow_vnd(self):
        if self.env.company.currency_id == self.vnd:
            self.skipTest('company currency is already VND')
        pricelist = self.env['product.pricelist'].create({'name': 'VND', 'currency_id': self.vnd.id})
        order_sn = 'SYN-ORDER-16'
        order = self.make_order(order_sn, self.invoice_amount(order_sn), pricelist=pricelist)
        invoice = self.invoice(order)
        self.assertEqual(invoice.currency_id, self.vnd)
        escrow = self.sync(order_sn, shopee_currency='VND')
        self.assertEqual(escrow.currency_id, self.vnd)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        self.assertTrue(self.vnd.is_zero(invoice.amount_residual))
        fee_lines = escrow.payment_id.move_id.line_ids.filtered(lambda line: line.account_id == self.clearing)
        self.assertEqual(sorted(fee_lines.mapped('amount_currency')), sorted(escrow.line_ids.mapped('amount')))

    def test_release_date_uses_shop_timezone(self):
        """C1 (spec P8): the payment date is the shop's calendar day, whatever the cron user's timezone.

        18:00 UTC is 01:00 the next day in Ho Chi Minh but 20:00 the same day in Brussels (K6).
        """
        brussels = new_test_user(self.env, login='sp_brussels', tz='Europe/Brussels',
                                 groups='account.group_account_user')
        escrow = self.env['omni.shopee.escrow'].create({'store_id': self.shopee_store.id, 'order_sn': 'TZ1'})
        escrow.release_time = datetime(2026, 10, 1, 18, 0, 0)
        self.assertEqual(escrow.with_user(brussels)._release_date(), date(2026, 10, 2))
        self.shopee_store.shop_tz = 'Europe/Brussels'
        self.assertEqual(escrow.with_user(brussels)._release_date(), date(2026, 10, 1))

    def test_day_start_utc(self):
        self.assertEqual(self.shopee_store._shopee_day_start_utc(date(2026, 10, 2)), datetime(2026, 10, 1, 17, 0, 0))

    def test_payment_date_uses_shop_timezone(self):
        order_sn = 'SYN-ORDER-16'
        invoice = self.invoice(self.make_order(order_sn, self.invoice_amount(order_sn)))
        with self.mock_shopee(order_sn):
            escrow = self.perform_job(self.shopee_store._shopee_sync_escrow, order_sn,
                                      release_time=datetime(2026, 11, 10, 17, 30))
        self.assertEqual((escrow.state, escrow.payment_id.date), ('posted', date(2026, 11, 11)))
        self.assertTrue(invoice.currency_id.is_zero(invoice.amount_residual))

    def test_accountant_settles_and_handles_failure_without_store_access(self):
        for sn, broken in [('SYN-ORDER-16', False), ('SYN-ORDER-13', True)]:
            with self.subTest(sn=sn):
                invoice = self.invoice(self.make_order(sn, self.invoice_amount(sn)))
                escrow = self.sync(sn, released=False)
                escrow.write({'state': 'ready', 'release_time': datetime(2026, 11, 10, 17, 30)})
                escrow = escrow.with_user(self.accountant)
                if broken:
                    with patch.object(type(escrow), '_reconcile_capturing',
                                      return_value=self.env['account.partial.reconcile']):
                        escrow._try_post()
                    self.assertEqual((escrow.state, bool(escrow.payment_id)), ('to_review', False))
                    self.assertFalse(invoice.currency_id.is_zero(invoice.amount_residual))
                else:
                    escrow._try_post()
                    self.assertEqual((escrow.state, bool(escrow.payment_id)), ('posted', True))
                    self.assertTrue(invoice.currency_id.is_zero(invoice.amount_residual))
