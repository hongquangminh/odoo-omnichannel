# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name
"""Wallet entries booked against clearing accounts, and the two withdrawal rows."""
import copy

from ..const import T_ADJ_CENTER, T_FSF, T_WD_COMPLETED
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
