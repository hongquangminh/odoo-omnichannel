# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-function-docstring,too-many-public-methods
"""Tests for strict wallet transaction normalization."""

from copy import deepcopy
from itertools import permutations

from odoo.tests.common import BaseCase

from ..const import T_ADJ_CENTER
from ..wallet_normalizer import (
    WalletFormatError,
    dedupe_sorted,
    extract_order_sn,
    normalize_wallet_tx,
    sequence_key,
    stored_mismatch,
    walk_chain,
)
from .wallet_fixtures import CONSECUTIVE, WALLET_SAMPLES, WITHDRAWAL_PAIR


class TestWalletNormalizer(BaseCase):
    """Verify untrusted wallet rows before they reach the ORM."""

    @staticmethod
    def _raw(**updates):
        raw = deepcopy(WALLET_SAMPLES['ESCROW_VERIFIED_ADD'][0])
        raw.update(updates)
        return raw

    def _assert_format_error(self, raw, field, kind):
        with self.assertRaises(WalletFormatError) as caught:
            normalize_wallet_tx(raw)
        self.assertEqual((caught.exception.field, caught.exception.kind), (field, kind))

    def test_normalize_samples(self):
        for transaction_type, samples in WALLET_SAMPLES.items():
            for raw in samples:
                with self.subTest(transaction_type=transaction_type, tx=raw['transaction_id']):
                    item = normalize_wallet_tx(raw)
                    self.assertEqual(item['transaction_id'], str(raw['transaction_id']))
                    self.assertEqual(item['transaction_type'], transaction_type)
                    self.assertIsInstance(item['create_time'], int)
                    self.assertEqual(item['amount'], float(raw['amount']))
                    self.assertNotIn('buyer_name', item['raw_data'])
        created = normalize_wallet_tx(WITHDRAWAL_PAIR[0])
        self.assertEqual(created['withdrawal_id'], str(WITHDRAWAL_PAIR[0]['withdrawal_id']))
        self.assertEqual(created['transaction_fee'], float(WITHDRAWAL_PAIR[0]['transaction_fee']))
        add = normalize_wallet_tx(WALLET_SAMPLES['ESCROW_VERIFIED_ADD'][0])
        self.assertEqual(add['withdrawal_id'], '')
        private = normalize_wallet_tx(self._raw(buyer_name='Synthetic Buyer'))
        self.assertNotIn('buyer_name', private['raw_data'])

    def test_dedupe_and_order(self):
        items = [normalize_wallet_tx(raw) for raw in CONSECUTIVE]
        shuffled = list(reversed(items)) + items[:2]
        expected = [
            item['transaction_id']
            for item in sorted(items, key=lambda item: (item['create_time'], sequence_key(item['transaction_id'])))
        ]
        self.assertEqual([item['transaction_id'] for item in dedupe_sorted(shuffled)], expected)

    def test_duplicate_results_are_independent_of_input_order(self):
        first, second = (normalize_wallet_tx(raw) for raw in CONSECUTIVE[:2])
        for items in permutations((first, second, deepcopy(first))):
            self.assertEqual(dedupe_sorted(items), [first, second])

        for field in ('amount', 'current_balance', 'transaction_fee'):
            conflict = dict(first, **{field: first[field] + 1})
            for items in permutations((first, second, conflict)):
                with self.subTest(field=field):
                    with self.assertRaises(WalletFormatError) as caught:
                        dedupe_sorted(items)
                    self.assertEqual((caught.exception.field, caught.exception.kind), (field, 'duplicate_conflict'))

    def test_duplicate_metadata_conflicts_are_rejected_in_both_orders(self):
        raw = self._raw(order_sn='990101T0000001')
        original = normalize_wallet_tx(raw)
        for field, value in (
            ('transaction_type', T_ADJ_CENTER),
            ('order_sn', '990101T0000002'),
            ('create_time', raw['create_time'] + 1),
        ):
            duplicate = normalize_wallet_tx(dict(raw, **{field: value}))
            for order, items in enumerate(permutations((original, duplicate)), start=1):
                with self.subTest(field=field, order=order):
                    with self.assertRaises(WalletFormatError) as caught:
                        dedupe_sorted(items)
                    self.assertEqual((caught.exception.field, caught.exception.kind), (field, 'duplicate_conflict'))

    def test_same_second_ordered_by_numeric_id(self):
        before = {'transaction_id': '99', 'create_time': 5}
        after = {'transaction_id': '100', 'create_time': 5}
        self.assertEqual(
            [item['transaction_id'] for item in dedupe_sorted([after, before])],
            ['99', '100'],
        )

    def test_walk_chain_real_sequence(self):
        items = dedupe_sorted([normalize_wallet_tx(raw) for raw in CONSECUTIVE])
        opening = items[0]['current_balance'] - items[0]['amount']
        good, broken, accepted = walk_chain(opening, items)
        self.assertEqual((len(good), broken, accepted), (len(items), None, {}))
        good, broken, accepted = walk_chain(None, items)
        self.assertEqual((len(good), broken, accepted), (len(items), None, {}))

    def test_walk_chain_break_and_accept(self):
        items = [
            {'transaction_id': str(index), 'create_time': index, 'amount': 10.0, 'current_balance': 10.0 * (index + 1)}
            for index in range(4)
        ]
        items[2]['current_balance'] += 5
        items[3]['current_balance'] += 5
        good, broken, accepted = walk_chain(0.0, items)
        self.assertEqual([item['transaction_id'] for item in good], ['0', '1'])
        self.assertEqual(broken['transaction_id'], '2')
        self.assertEqual(accepted, {})
        approval = dict(items[2], gap=5.0)
        good, broken, accepted = walk_chain(0.0, items, accepted_refs={'2': approval})
        self.assertEqual((len(good), broken, accepted), (4, None, {'2': 5.0}))
        items[3]['current_balance'] += 1
        good, broken, accepted = walk_chain(0.0, items, accepted_refs={'2': approval, '3': dict(items[3], gap=1.0)})
        self.assertEqual((len(good), broken, accepted), (4, None, {'2': 5.0, '3': 1.0}))

    def test_stored_mismatch_bounds(self):
        saved = {'amount': 100.0, 'current_balance': 1100.0}
        self.assertTrue(stored_mismatch(saved, {'amount': 120.0, 'current_balance': 1120.0}))
        self.assertTrue(stored_mismatch(saved, {'amount': 20.0, 'current_balance': 1100.0}))
        self.assertTrue(stored_mismatch(saved, {'amount': 100.0, 'current_balance': 1101.0}))
        self.assertFalse(stored_mismatch(saved, {'amount': 100.001, 'current_balance': 1100.001}))

    def test_stored_mismatch_transaction_fee(self):
        saved = {'amount': -50.0, 'current_balance': 50.0, 'transaction_fee': 2.0}
        self.assertTrue(stored_mismatch(saved, dict(saved, transaction_fee=1.0)))
        self.assertFalse(stored_mismatch(saved, dict(saved, transaction_fee=2.001)))

    def test_walk_chain_stored_mismatch_breaks_at_the_changed_item(self):
        items = [
            {'transaction_id': str(index), 'create_time': index, 'amount': 10.0, 'current_balance': 10.0 * (index + 1)}
            for index in range(4)
        ]
        items[2].update(amount=12.0, current_balance=32.0)  # re-read values differ from what is stored
        good, broken, accepted = walk_chain(0.0, items, stored={'2': {'amount': 10.0, 'current_balance': 30.0}})
        self.assertEqual([item['transaction_id'] for item in good], ['0', '1'])
        self.assertEqual(broken['transaction_id'], '2')
        self.assertEqual(accepted, {})

    def test_walk_chain_stored_values_unchanged_chain_on(self):
        items = [
            {'transaction_id': str(index), 'create_time': index, 'amount': 10.0, 'current_balance': 10.0 * (index + 1)}
            for index in range(4)
        ]
        good, broken, accepted = walk_chain(0.0, items, stored={'2': {'amount': 10.0, 'current_balance': 30.0}})
        self.assertEqual((len(good), broken, accepted), (4, None, {}))

    def test_walk_chain_stored_business_field_conflict_breaks(self):
        base = {
            'transaction_id': '2', 'create_time': 2, 'amount': 10.0, 'current_balance': 30.0,
            'transaction_fee': 0.0, 'transaction_type': 'ESCROW_VERIFIED_ADD', 'order_sn': '990101ORD1',
            'status': 'COMPLETED', 'withdrawal_id': '',
        }
        for field, changed_value in (
            ('order_sn', '990101ORD2'),
            ('transaction_type', 'ADJUSTMENT_CENTER_ADD'),
            ('create_time', 99),
            ('status', 'FAILED'),
            ('withdrawal_id', 'WD999'),
        ):
            with self.subTest(field=field):
                incoming = dict(base, **{field: changed_value})
                good, broken, accepted = walk_chain(20.0, [incoming], stored={'2': dict(base)})
                self.assertEqual((good, broken['transaction_id'], accepted), ([], '2', {}))

    def test_extract_order_sn(self):
        first = '990101T0000001'
        second = '990101T0000002'
        self.assertEqual(extract_order_sn(first), first)
        self.assertEqual(extract_order_sn('', f'Shopee refund for order {second}'), second)
        self.assertEqual(extract_order_sn(first, f'order {first}'), first)
        self.assertEqual(extract_order_sn(f'{first} and {second}'), '')
        self.assertEqual(extract_order_sn('Withdrawal', ''), '')

    def test_missing_amount_and_current_balance_are_refused(self):
        for field in ('amount', 'current_balance'):
            with self.subTest(field=field):
                raw = self._raw()
                raw.pop(field)
                self._assert_format_error(raw, field, 'missing')

    def test_booleans_are_refused(self):
        for field in ('amount', 'current_balance', 'transaction_id', 'create_time'):
            with self.subTest(field=field):
                kind = (
                    'not_id' if field == 'transaction_id'
                    else 'not_time' if field == 'create_time'
                    else 'not_number'
                )
                self._assert_format_error(self._raw(**{field: True}), field, kind)

    def test_nan_and_infinity_are_refused(self):
        for field in ('amount', 'current_balance', 'transaction_fee'):
            for value in (float('nan'), float('inf'), float('-inf')):
                with self.subTest(field=field, value=value):
                    self._assert_format_error(self._raw(**{field: value}), field, 'not_number')

    def test_numeric_strings_are_refused(self):
        for field, value, kind in (
            ('amount', '10', 'not_number'),
            ('current_balance', '10', 'not_number'),
            ('transaction_fee', '10', 'not_number'),
            ('create_time', '1800000000', 'not_time'),
        ):
            with self.subTest(field=field):
                self._assert_format_error(self._raw(**{field: value}), field, kind)

    def test_empty_or_wrong_type_transaction_id_is_refused(self):
        for value in (None, '', 0, -1, 1.5, 'abc', '1' * 21):
            with self.subTest(value=value):
                self._assert_format_error(self._raw(transaction_id=value), 'transaction_id', 'not_id')

    def test_exact_long_id_survives(self):
        exact = 990101000000000007
        self.assertEqual(normalize_wallet_tx(self._raw(transaction_id=exact))['transaction_id'], str(exact))
        self.assertEqual(normalize_wallet_tx(self._raw(transaction_id=str(exact)))['transaction_id'], str(exact))
        ids = [str(2**53 + 1), str(2**53), str(2**53 - 1)]
        self.assertEqual(sorted(ids, key=sequence_key), [str(2**53 - 1), str(2**53), str(2**53 + 1)])

    def test_fractional_or_out_of_range_time_is_refused(self):
        for value in (1.5, '1790916131', 10**20, -1):
            with self.subTest(value=value):
                self._assert_format_error(self._raw(create_time=value), 'create_time', 'not_time')

    def test_invalid_fee_is_refused_missing_fee_defaults_to_zero(self):
        for value in (False, '9', float('nan')):
            with self.subTest(value=value):
                self._assert_format_error(self._raw(transaction_fee=value), 'transaction_fee', 'not_number')
        for missing in (None, ''):
            self.assertEqual(normalize_wallet_tx(self._raw(transaction_fee=missing))['transaction_fee'], 0.0)
        raw = self._raw()
        raw.pop('transaction_fee')
        self.assertEqual(normalize_wallet_tx(raw)['transaction_fee'], 0.0)

    def test_withdrawal_completed_with_zero_amount_is_valid(self):
        item = normalize_wallet_tx(WALLET_SAMPLES['WITHDRAWAL_COMPLETED'][0])
        self.assertEqual(item['amount'], 0.0)

    def test_error_carries_field_and_kind_never_the_value(self):
        secret_value = 'private-wallet-value'
        with self.assertRaises(WalletFormatError) as caught:
            normalize_wallet_tx(self._raw(amount=secret_value))
        self.assertEqual((caught.exception.field, caught.exception.kind), ('amount', 'not_number'))
        self.assertNotIn(secret_value, str(caught.exception))

    def test_huge_integer_is_a_format_error_not_an_overflow(self):
        for field in ('amount', 'current_balance', 'transaction_fee'):
            with self.subTest(field=field):
                self._assert_format_error(self._raw(**{field: 10**309}), field, 'not_number')

    def test_id_bounds_are_the_same_for_int_and_str(self):
        for field in ('transaction_id', 'withdrawal_id', 'root_withdrawal_id'):
            for value in (10**20 - 1, '9' * 20):
                with self.subTest(field=field, valid=value):
                    item = normalize_wallet_tx(self._raw(**{field: value}))
                    if field != 'root_withdrawal_id':
                        self.assertEqual(item[field], str(10**20 - 1))
            for value in (10**20, '1' + '0' * 20, False, 0.0, True):
                with self.subTest(field=field, invalid=value):
                    self._assert_format_error(self._raw(**{field: value}), field, 'not_id')

    def test_one_id_rule_has_one_dedupe_key(self):
        integer = normalize_wallet_tx(self._raw(transaction_id=1234))
        string = normalize_wallet_tx(self._raw(transaction_id='1234'))
        self.assertEqual(sequence_key(integer['transaction_id']), sequence_key(string['transaction_id']))
        for value in ('0', '0123', '１２'):
            with self.subTest(transaction_id=value):
                self._assert_format_error(self._raw(transaction_id=value), 'transaction_id', 'not_id')
        for value in (0, '0', '', None):
            with self.subTest(withdrawal_id=value):
                self.assertEqual(normalize_wallet_tx(self._raw(withdrawal_id=value))['withdrawal_id'], '')
        raw = self._raw()
        raw.pop('withdrawal_id')
        self.assertEqual(normalize_wallet_tx(raw)['withdrawal_id'], '')
        for value in ('0123', -5):
            with self.subTest(withdrawal_id=value):
                self._assert_format_error(self._raw(withdrawal_id=value), 'withdrawal_id', 'not_id')
