# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name
"""Wallet entries booked against clearing accounts, and the two withdrawal rows."""
import copy
from unittest.mock import patch

from odoo.exceptions import ValidationError

# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.omni_shopee.tests.ship_cutoff_common import (
    B5_CUTOFF_TS, B5_CUTOFF_UTC, B5_LOCAL_DAY, B5_PREVIOUS_DAY,
)

from ..const import ENTRY_TYPES, ESCROW_TYPES, T_ADJ_CENTER, T_ESCROW_ADD, T_FSF, T_RR, T_WD_COMPLETED, T_WD_CREATED
from ..wallet_normalizer import normalize_wallet_tx
from .common import RELEASE_TS, ShopeeWalletCase
from .wallet_fixtures import WALLET_SAMPLES, WITHDRAWAL_PAIR


class TestWalletEntries(ShopeeWalletCase):

    def from_sample(self, raw, ts=RELEASE_TS, **changes):
        """An invented sample moved to a date inside the test period."""
        if not self.wallet_state.opening_set:
            self.init_opening()
        raw = dict(copy.deepcopy(raw), create_time=ts, **changes)
        item = normalize_wallet_tx(raw)
        return self.Tx.sudo().create(self.shopee_store._shopee_wallet_tx_vals(item))

    def lines(self, tx):
        move = tx.booking_id.move_id
        wallet = move.line_ids.filtered(lambda line: line.account_id == self.wallet.default_account_id)
        return move, wallet, move.line_ids - wallet

    def test_fsf_books_clearing_with_order_reference(self):
        raw = WALLET_SAMPLES[T_FSF][0]
        tx = self.from_sample(raw)
        tx._process_one()
        move, wallet, other = self.lines(tx)
        self.assertEqual((tx.state, tx.booking_id.kind, move.state), ('booked', 'entry', 'posted'))
        self.assertEqual(wallet.balance, raw['amount'])
        self.assertEqual((other.account_id, other.balance, other.partner_id),
                         (self.clearing, -raw['amount'], self.shopee_partner))
        self.assertEqual(tx.ref_order_sn, raw['reason'])
        self.assertFalse(tx.order_id)  # no such order in Odoo: still booked
        tx._process_one()
        self.assertEqual(len(tx.booking_ids), 1)

    def test_order_reference_links_existing_order(self):
        raw = WALLET_SAMPLES[T_FSF][0]
        order = self.make_order(raw['reason'], 1000)
        tx = self.from_sample(raw)
        tx._process_one()
        self.assertEqual(tx.order_id, order)

    def test_adjustment_center_credit_and_account_map(self):
        self.env['omni.shopee.wallet.account.map'].create({
            'store_id': self.shopee_store.id, 'transaction_type': T_ADJ_CENTER, 'account_id': self.adjust.id})
        raw = WALLET_SAMPLES[T_ADJ_CENTER][0]
        tx = self.from_sample(raw)
        tx._process_one()
        _move, wallet, other = self.lines(tx)
        self.assertEqual(wallet.balance, raw['amount'])
        self.assertEqual((other.account_id, other.balance), (self.adjust, -raw['amount']))
        self.assertEqual(tx.ref_order_sn, '990101T0000002')

    def test_two_codes_no_reference_still_booked(self):
        tx = self.from_sample(WALLET_SAMPLES[T_FSF][0], reason='990101T0000006 và 990101T0000007', description='')
        tx._process_one()
        self.assertEqual((tx.state, tx.ref_order_sn), ('booked', False))

    def test_withdrawal_created_then_completed(self):
        created_raw, completed_raw = WITHDRAWAL_PAIR
        created = self.from_sample(created_raw)
        created._process_one()
        _move, wallet, other = self.lines(created)
        self.assertEqual(wallet.balance, created_raw['amount'])
        self.assertEqual((other.account_id, other.balance), (self.transfer, -created_raw['amount']))
        completed = self.from_sample(completed_raw, ts=RELEASE_TS + 60)
        completed._process_one()
        self.assertEqual((completed.state, completed.related_tx_id), ('matched', created))
        self.assertTrue(created.withdrawal_completed)
        self.assertFalse(completed.booking_ids)

    def test_nonzero_withdrawal_completion_remains_open(self):
        created = self.from_sample(WITHDRAWAL_PAIR[0])
        created._process_one()
        completed = self.from_sample(WITHDRAWAL_PAIR[1], ts=RELEASE_TS + 60, amount=-500)
        completed._process_one()
        self.assertEqual((completed.state, completed.review_kind), ('to_review', 'amount_mismatch'))
        self.assertFalse(completed.related_tx_id)
        self.assertFalse(created.withdrawal_completed)

    def test_withdrawal_fee_when_enabled(self):
        self.shopee_store.write({'shopee_wallet_withdrawal_fee_enabled': True,
                                 'shopee_wallet_withdrawal_fee_account_id': self.fee_account.id})
        created_raw = WITHDRAWAL_PAIR[0]
        created = self.from_sample(created_raw)
        created._process_one()
        move, wallet, _other = self.lines(created)
        self.assertEqual(wallet.balance, created_raw['amount'])
        fee = move.line_ids.filtered(lambda line: line.account_id == self.fee_account)
        self.assertEqual(fee.balance, created_raw['transaction_fee'])
        transfer = move.line_ids.filtered(lambda line: line.account_id == self.transfer)
        self.assertEqual(sum(transfer.mapped('balance')), -created_raw['amount'] - created_raw['transaction_fee'])

    def test_completed_without_created_reviews(self):
        tx = self.from_sample(WITHDRAWAL_PAIR[1], withdrawal_id='123')
        tx._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'other'))

    def test_config_problem_goes_to_review(self):
        self.wallet.outbound_payment_method_line_ids[:1].payment_account_id = self.outstanding
        tx = self.from_sample(WALLET_SAMPLES[T_FSF][0])
        tx._process_one()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'config'))
        self.assertFalse(tx.booking_ids)

    def test_completed_type_with_zero_amount_is_not_skipped(self):
        tx = self.from_sample(WITHDRAWAL_PAIR[1], withdrawal_id='999')
        self.assertEqual((tx.transaction_type, tx.amount), (T_WD_COMPLETED, 0))
        tx._process_one()
        self.assertEqual((tx.state, tx.skip_reason), ('to_review', False))


class TestWalletCutover(ShopeeWalletCase):
    """The initial ledger keeps old balances visible without booking them."""

    def setUp(self):
        """Start both ledgers at the Vietnam midnight boundary."""
        super().setUp()
        self.shopee_store.write({
            'orders_cut_off_datetime': B5_CUTOFF_UTC,
            'shopee_escrow_start_date': B5_LOCAL_DAY,
            'shopee_wallet_start_date': B5_LOCAL_DAY,
        })

    def test_start_date_before_local_cutoff_is_rejected(self):
        """Prevent a wallet start date before the shop-local cutoff."""
        with self.assertRaises(ValidationError):
            self.shopee_store.shopee_wallet_start_date = B5_PREVIOUS_DAY

    def test_wallet_boundary_and_continuous_chain(self):
        """Preserve the opening anchor and later balances across a reviewed row."""
        raw = [
            self.raw_tx(T_ESCROW_ADD, 30, ts=B5_CUTOFF_TS - 1, balance=100),
            self.raw_tx(T_ESCROW_ADD, 10, ts=B5_CUTOFF_TS, balance=110, order_sn='B5-WALLET-LEGACY'),
            self.raw_tx(T_FSF, -5, ts=B5_CUTOFF_TS + 1, balance=105),
        ]
        items = [normalize_wallet_tx(row) for row in raw]
        store = self.shopee_store
        self.assertTrue(store._shopee_wallet_store_slice(self.wallet_state, items, B5_CUTOFF_TS, B5_CUTOFF_TS + 60))
        pre, boundary, later = self.Tx.search(
            [('store_id', '=', store.id)], order='create_time, sequence_key')
        self.assertEqual((pre.state, pre.skip_reason, pre.local_date), ('skipped', 'pre_start', B5_PREVIOUS_DAY))
        self.assertEqual((boundary.state, boundary.local_date, later.state), ('new', B5_LOCAL_DAY, 'new'))
        with patch.object(type(boundary), '_wait_expired', return_value=True):
            boundary.with_user(self.accountant)._shopee_wallet_process()
        self.assertEqual((boundary.state, boundary.review_kind, boundary.current_balance),
                         ('to_review', 'scope_unknown', 110))
        self.assertEqual((later.current_balance, self.wallet_state.opening_balance), (105, 100))
        self.assertTrue(store._shopee_wallet_store_slice(self.wallet_state, items, B5_CUTOFF_TS, B5_CUTOFF_TS + 120))
        self.assertEqual(self.Tx.search_count([('store_id', '=', store.id)]), 3)

    def test_missing_order_cannot_create_postings_after_wait(self):
        """Check all order-linked types with legacy, missing and blank references."""
        store = self.shopee_store
        model_names = ('account.move', 'account.payment', 'omni.shopee.wallet.booking')
        counts = {name: self.env[name].search_count([]) for name in model_names}
        old_sn = 'B5-WALLET-OLD'
        store._shopee_cutover_gate({'create_time': B5_CUTOFF_TS - 1}, old_sn)
        self.env['omni.shopee.escrow'].create({
            'store_id': store.id, 'order_sn': old_sn, 'state': 'skipped', 'skip_reason': 'no_order',
        })
        for ttype in sorted(set(ESCROW_TYPES) | set(ENTRY_TYPES) | {T_RR}):
            for sn in (old_sn, 'B5-NO-MAPPING', ''):
                with self.subTest(ttype=ttype, order_sn=sn):
                    tx = self.make_tx(ttype, 11, ts=B5_CUTOFF_TS, order_sn=sn)
                    with patch.object(type(tx), '_wait_expired', return_value=False):
                        tx.with_user(self.accountant)._shopee_wallet_process()
                    self.assertEqual(tx.state, 'new')
                    with patch.object(type(tx), '_wait_expired', return_value=True):
                        tx.with_user(self.accountant)._shopee_wallet_process()
                    self.assertEqual((tx.state, tx.review_kind), ('to_review', 'scope_unknown'))
                    self.assertFalse(tx.suspense or tx.booking_ids)
        self.assertEqual({name: self.env[name].search_count([]) for name in model_names}, counts)

    def test_entry_for_a_mapped_order_posts(self):
        """A mapped sale still permits automatic booking."""
        sn = 'B5-WALLET-MAPPED'
        order = self.make_order(sn, 100)
        tx = self.make_tx(T_FSF, -11, ts=B5_CUTOFF_TS, order_sn=sn)
        tx.with_user(self.accountant)._shopee_wallet_process()
        self.assertEqual((tx.state, tx.order_id, tx.booking_id.move_id.state), ('booked', order, 'posted'))

    def test_opening_legacy_funds_require_withdrawal_review(self):
        """A positive opening balance can contribute to any withdrawal."""
        for balance in (-1, 0, 49, 50, 51):
            with self.subTest(balance=balance):
                self.init_opening(balance)
                tx = self.make_tx(T_WD_CREATED, -50, ts=B5_CUTOFF_TS)
                tx.with_user(self.accountant)._shopee_wallet_process()
                if balance <= 0:
                    self.assertEqual(tx.booking_id.move_id.state, 'posted')
                else:
                    self.assertEqual((tx.state, tx.review_kind), ('to_review', 'withdrawal_mixed'))
                    self.assertFalse(tx.booking_ids)

    def test_unknown_positive_funds_require_review_even_with_zero_opening(self):
        """An unclassified credit can contribute legacy funds."""
        self.init_opening()
        self.make_tx(T_ESCROW_ADD, 11, ts=B5_CUTOFF_TS, order_sn='B5-UNKNOWN-CREDIT')
        tx = self.make_tx(T_WD_CREATED, -10, ts=B5_CUTOFF_TS)
        tx.with_user(self.accountant)._shopee_wallet_process()
        self.assertEqual((tx.state, tx.review_kind), ('to_review', 'withdrawal_mixed'))
        self.assertFalse(tx.booking_ids)

    def test_unmatched_withdrawal_completion_before_and_after_grace_period(self):
        """Retain the no-entry completion within the opening grace period."""
        day = 24 * 60 * 60
        for offset, state in ((0, 'skipped'), (14 * day, 'to_review')):
            tx = self.make_tx(T_WD_COMPLETED, 0, ts=B5_CUTOFF_TS + offset, withdrawal_id=7)
            tx.with_user(self.accountant)._shopee_wallet_process()
            self.assertEqual(tx.state, state)
            self.assertFalse(tx.booking_ids)
