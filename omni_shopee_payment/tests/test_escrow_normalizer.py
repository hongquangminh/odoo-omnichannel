# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long
from odoo.tests import tagged
from odoo.tests.common import BaseCase

from ..escrow_normalizer import ShopeeResponseFormatError, normalize_escrow
from .escrow_fixtures import ESCROW_FIXTURES


@tagged("post_install", "-at_install")
class TestEscrowNormalizer(BaseCase):

    def test_balance_identity_on_every_fixture(self):
        for order_sn, detail in ESCROW_FIXTURES.items():
            with self.subTest(order_sn=order_sn):
                amounts, lines = normalize_escrow(detail)
                fees = sum(line['amount'] for line in lines)
                expected = (amounts['original_cost_of_goods_sold'] + amounts['seller_return_refund']
                            - amounts['voucher_from_seller'] + amounts['buyer_paid_shipping_fee'])
                self.assertAlmostEqual(amounts['escrow_amount_after_adjustment'] + fees, expected)

    def test_shipping_line_excludes_buyer_paid_and_matches_final_shipping_fee(self):
        for order_sn in ('SYN-ORDER-12', 'SYN-ORDER-07', 'SYN-ORDER-17'):
            detail = ESCROW_FIXTURES[order_sn]
            _amounts, lines = normalize_escrow(detail)
            shipping = sum(line['amount'] for line in lines if line['fee_type'] == 'shipping')
            self.assertEqual(shipping, -detail['order_income']['final_shipping_fee'])

    def test_transaction_fee_counted_once(self):
        _amounts, lines = normalize_escrow(ESCROW_FIXTURES['SYN-ORDER-16'])
        self.assertEqual([line['amount'] for line in lines if line['fee_type'] == 'transaction'], [24720.0])
        self.assertFalse([line for line in lines if 'credit_card' in line['label']])

    def test_full_return_has_only_return_shipping(self):
        for order_sn in ('SYN-ORDER-09', 'SYN-ORDER-06', 'SYN-ORDER-08'):
            amounts, lines = normalize_escrow(ESCROW_FIXTURES[order_sn])
            self.assertLess(amounts['escrow_amount'], 0)
            self.assertEqual({line['fee_type'] for line in lines}, {'return_shipping'})

    def test_adjustment_line(self):
        detail = {'order_income': {'escrow_amount': 1000, 'escrow_amount_after_adjustment': 1200}}
        _amounts, lines = normalize_escrow(detail)
        self.assertEqual(lines, [{'fee_type': 'adjustment', 'label': 'adjustment: escrow_amount_after_adjustment',
                                  'amount': -200.0}])

    def test_missing_escrow_after_adjustment_is_rejected_without_fabricated_adjustment(self):
        for income in ({'escrow_amount': 1000}, {'escrow_amount': 1000, 'escrow_amount_after_adjustment': None}):
            with self.subTest(income=income), self.assertRaises(ShopeeResponseFormatError):
                normalize_escrow({'order_income': income})

    def test_explicit_zero_escrow_after_adjustment_still_computes_adjustment(self):
        for zero in (0, 0.0, '0'):
            with self.subTest(zero=zero):
                _amounts, lines = normalize_escrow({'order_income': {
                    'escrow_amount': 1000, 'escrow_amount_after_adjustment': zero}})
                self.assertEqual(lines, [{'fee_type': 'adjustment',
                                          'label': 'adjustment: escrow_amount_after_adjustment',
                                          'amount': 1000.0}])

    def test_other_fee_one_line_per_field(self):
        detail = {'order_income': {'campaign_fee': 10, 'withholding_vat_tax': 5}}
        _amounts, lines = normalize_escrow(detail)
        self.assertEqual(sorted((line['fee_type'], line['amount']) for line in lines),
                         [('other', 5.0), ('other', 10.0)])

    def test_malformed_return_list_is_not_treated_as_no_returns(self):
        detail = {'order_income': {'escrow_amount': 1000, 'escrow_amount_after_adjustment': 1000}}
        for value in ({}, False, 0, '', ['R1,R2']):
            with self.subTest(value=value), self.assertRaises(ShopeeResponseFormatError):
                normalize_escrow(dict(detail, return_order_sn_list=value))
        for value in (None, []):
            amounts, _lines = normalize_escrow(dict(detail, return_order_sn_list=value))
            self.assertEqual(amounts['return_order_sn_list'], '')

    def test_return_list_joined(self):
        amounts, _lines = normalize_escrow(ESCROW_FIXTURES['SYN-ORDER-14'])
        self.assertEqual(amounts['return_order_sn_list'], 'SYN-RETURN-09')

    def test_return_claw_back_after_release_is_kept_out_of_the_settlement(self):
        """For RRAOC only negative adjustments dated after release count; a positive reverse-shipping refund
        before it stays a normal adjustment."""
        release = 1789000000
        detail = {'order_sn': 'X', 'return_order_sn_list': ['R'], 'order_income': {
            'escrow_amount': 213821, 'escrow_amount_after_adjustment': 0, 'commission_fee': 62750,
            'service_fee': 20250, 'seller_transaction_fee': 16179,
            'order_adjustment': [{'date': release + 86400, 'amount': -213821}, {'date': release - 60, 'amount': 5}]}}
        amounts, lines = normalize_escrow(detail, release_ts=release)
        self.assertEqual(amounts['post_release_adjustment'], -213821)
        self.assertEqual([line['fee_type'] for line in lines], ['commission', 'service', 'transaction'])
        amounts, lines = normalize_escrow(detail)  # release unknown: everything as before
        self.assertEqual(amounts['post_release_adjustment'], 0)
        self.assertEqual(lines[-1], {'fee_type': 'adjustment', 'label': 'adjustment: escrow_amount_after_adjustment',
                                     'amount': 213821.0})

    def test_negative_return_adjustments_at_or_before_release_are_not_post_release(self):
        release = 60
        for date in (release - 1, release):
            with self.subTest(date=date):
                detail = {
                    'return_order_sn_list': ['SYN-RETURN-BOUNDARY'],
                    'order_income': {'order_adjustment': [{'date': date, 'amount': -7}]},
                }
                amounts, _lines = normalize_escrow(detail, release_ts=release)
                self.assertEqual(amounts['post_release_adjustment'], 0)

    def test_post_release_adjustment_with_escrow_after_adjustment_present(self):
        """Late refund: the claw-back after release is split out, and the adjustment line still computes."""
        release = 1789000000
        detail = {'order_sn': 'X', 'return_order_sn_list': ['R'], 'order_income': {
            'escrow_amount': 1000, 'escrow_amount_after_adjustment': 0, 'commission_fee': 100,
            'order_adjustment': [{'date': release + 60, 'amount': -900}]}}
        amounts, lines = normalize_escrow(detail, release_ts=release)
        self.assertEqual(amounts['post_release_adjustment'], -900)
        self.assertEqual(lines, [{'fee_type': 'commission', 'label': 'commission: commission_fee', 'amount': 100.0},
                                 {'fee_type': 'adjustment', 'label': 'adjustment: escrow_amount_after_adjustment',
                                  'amount': 100.0}])

    def test_post_release_adjustment_without_escrow_after_adjustment_is_rejected(self):
        release = 1789000000
        detail = {'order_sn': 'X', 'return_order_sn_list': ['R'], 'order_income': {
            'escrow_amount': 1000, 'commission_fee': 100,
            'order_adjustment': [{'date': release + 60, 'amount': -900}]}}
        with self.assertRaises(ShopeeResponseFormatError):
            normalize_escrow(detail, release_ts=release)
