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
        for order_sn in ('26092740UKCXW6', '2609250J1JEX06', '26092992KMK77T'):
            detail = ESCROW_FIXTURES[order_sn]
            _amounts, lines = normalize_escrow(detail)
            shipping = sum(line['amount'] for line in lines if line['fee_type'] == 'shipping')
            self.assertEqual(shipping, -detail['order_income']['final_shipping_fee'])

    def test_transaction_fee_counted_once(self):
        _amounts, lines = normalize_escrow(ESCROW_FIXTURES['26092879W52MN8'])
        self.assertEqual([line['amount'] for line in lines if line['fee_type'] == 'transaction'], [23940.0])
        self.assertFalse([line for line in lines if 'credit_card' in line['label']])

    def test_full_return_has_only_return_shipping(self):
        for order_sn in ('2609261SVU4UBW', '260920GW55VKGX', '260925V6J31AJB'):
            amounts, lines = normalize_escrow(ESCROW_FIXTURES[order_sn])
            self.assertLess(amounts['escrow_amount'], 0)
            self.assertEqual({line['fee_type'] for line in lines}, {'return_shipping'})

    def test_adjustment_line(self):
        detail = {'order_income': {'escrow_amount': 1000, 'escrow_amount_after_adjustment': 1200}}
        _amounts, lines = normalize_escrow(detail)
        self.assertEqual(lines, [{'fee_type': 'adjustment', 'label': 'adjustment: escrow_amount_after_adjustment',
                                  'amount': -200.0}])

    def test_other_fee_one_line_per_field(self):
        detail = {'order_income': {'campaign_fee': 10, 'withholding_vat_tax': 5}}
        _amounts, lines = normalize_escrow(detail)
        self.assertEqual(sorted((line['fee_type'], line['amount']) for line in lines),
                         [('other', 5.0), ('other', 10.0)])

    def test_malformed_return_list_is_not_treated_as_no_returns(self):
        detail = {'order_income': {'escrow_amount': 1000}}
        for value in ({}, False, 0, '', ['R1,R2']):
            with self.subTest(value=value), self.assertRaises(ShopeeResponseFormatError):
                normalize_escrow(dict(detail, return_order_sn_list=value))
        for value in (None, []):
            amounts, _lines = normalize_escrow(dict(detail, return_order_sn_list=value))
            self.assertEqual(amounts['return_order_sn_list'], '')

    def test_return_list_joined(self):
        amounts, _lines = normalize_escrow(ESCROW_FIXTURES['2609275JG9TVNB'])
        self.assertEqual(amounts['return_order_sn_list'], '260928085DX01S0')

    def test_return_claw_back_after_release_is_kept_out_of_the_settlement(self):
        """Refund after completion (RRAOC, 260830N51BUE7W): Shopee paid 199,423 at the release, then took it
        back. Only negative adjustments dated after the release count; the positive reverse-shipping refund
        before it stays a normal adjustment."""
        release = 1789000000
        detail = {'order_sn': 'X', 'return_order_sn_list': ['R'], 'order_income': {
            'escrow_amount': 199423, 'escrow_amount_after_adjustment': 0, 'commission_fee': 62192,
            'service_fee': 19445, 'seller_transaction_fee': 17940,
            'order_adjustment': [{'date': release + 86400, 'amount': -199423}, {'date': release - 60, 'amount': 5}]}}
        amounts, lines = normalize_escrow(detail, release_ts=release)
        self.assertEqual(amounts['post_release_adjustment'], -199423)
        self.assertEqual([line['fee_type'] for line in lines], ['commission', 'service', 'transaction'])
        amounts, lines = normalize_escrow(detail)  # release unknown: everything as before
        self.assertEqual(amounts['post_release_adjustment'], 0)
        self.assertEqual(lines[-1], {'fee_type': 'adjustment', 'label': 'adjustment: escrow_amount_after_adjustment',
                                     'amount': 199423.0})
