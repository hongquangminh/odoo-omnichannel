# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=invalid-name,protected-access,too-many-instance-attributes,missing-function-docstring
"""Shared synthetic fixtures for Shopee wallet tests."""

import copy
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from odoo.fields import Command
from odoo.tests.common import new_test_user

from odoo.addons.omni_shopee.exceptions import ShopeeAPIError  # pylint: disable=import-error,no-name-in-module
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient  # pylint: disable=import-error,no-name-in-module
from odoo.addons.omni_shopee_payment.tests.common import (  # pylint: disable=import-error,no-name-in-module
    RELEASE_TS,
    ShopeePaymentCase,
)
from odoo.addons.omni_shopee_payment.tests.escrow_fixtures import (  # pylint: disable=import-error,no-name-in-module
    ESCROW_FIXTURES,
)

from ..const import T_FSF
from ..wallet_normalizer import normalize_wallet_tx

CLOCK = 'odoo.addons.omni_shopee_wallet.models.omni_store_wallet_sync.time'

__all__ = ['RELEASE_TS', 'ShopeeWalletCase', 'WalletSyncCase', 'purge_committed']


MAIL_MODELS = ('account.move', 'account.payment', 'sale.order', 'omni.shopee.escrow', 'omni.shopee.wallet.transaction',
               'omni.store')


def purge_committed(env, ids):
    """Remove every row a committed wallet fixture left behind. ``ids`` names what the fixture created outside its
    company: ``company`` (the fixture's own company, which owns all the business rows), and optionally ``users``,
    ``partners``, ``journals``, ``accounts``, ``products`` and ``jobs`` (queue job uuids). The caller commits.

    The wallet guards refuse deleting booked transactions and posted documents on purpose, so the business rows
    are removed with SQL in foreign-key order (one sequence for every committed case); only generic records
    (store, journal, account, user, partner) go through the ORM."""
    cr = env.cr
    company = ids['company']

    def column(sql, *params):
        cr.execute(sql, params)
        return [row[0] for row in cr.fetchall()]

    stores = column('SELECT id FROM omni_store WHERE company_id = %s', company)
    txs = column('SELECT id FROM omni_shopee_wallet_transaction WHERE store_id = ANY(%s)', stores)
    escrows = column('SELECT id FROM omni_shopee_escrow WHERE store_id = ANY(%s)', stores)
    found = {
        'account.move': column('SELECT id FROM account_move WHERE company_id = %s', company),
        'account.payment': column('SELECT id FROM account_payment WHERE company_id = %s', company),
        'sale.order': column('SELECT id FROM sale_order WHERE company_id = %s', company),
        'omni.shopee.escrow': escrows, 'omni.shopee.wallet.transaction': txs, 'omni.store': stores,
    }
    for model in MAIL_MODELS:
        cr.execute('DELETE FROM mail_message WHERE model = %s AND res_id = ANY(%s)', [model, found[model]])
        cr.execute('DELETE FROM mail_followers WHERE res_model = %s AND res_id = ANY(%s)', [model, found[model]])
        cr.execute('DELETE FROM mail_activity WHERE res_model = %s AND res_id = ANY(%s)', [model, found[model]])
    cr.execute('UPDATE omni_shopee_wallet_transaction SET booking_id = NULL, payment_id = NULL, escrow_id = NULL, '
               'manual_move_id = NULL, related_tx_id = NULL WHERE id = ANY(%s)', [txs])
    cr.execute('DELETE FROM omni_shopee_wallet_booking WHERE wallet_tx_id = ANY(%s)', [txs])
    cr.execute('UPDATE omni_shopee_wallet_order_lock SET suspense_tx_id = NULL WHERE store_id = ANY(%s)', [stores])
    cr.execute('DELETE FROM omni_shopee_wallet_transaction WHERE id = ANY(%s)', [txs])
    for table in ('order_lock', 'dirty_date', 'balance_check', 'account_map', 'sync_state'):
        cr.execute(f'DELETE FROM omni_shopee_wallet_{table} WHERE store_id = ANY(%s)', [stores])  # noqa: S608
    cr.execute('UPDATE omni_shopee_escrow SET settlement_id = NULL, payment_id = NULL WHERE id = ANY(%s)', [escrows])
    cr.execute('DELETE FROM omni_shopee_escrow_settlement WHERE escrow_id = ANY(%s)', [escrows])
    cr.execute('DELETE FROM omni_shopee_escrow WHERE id = ANY(%s)', [escrows])
    cr.execute('DELETE FROM account_partial_reconcile WHERE company_id = %s', [company])
    cr.execute('DELETE FROM account_move_line WHERE company_id = %s', [company])
    cr.execute('UPDATE account_move SET origin_payment_id = NULL WHERE company_id = %s', [company])
    cr.execute('DELETE FROM account_payment WHERE company_id = %s', [company])
    cr.execute('DELETE FROM account_move WHERE company_id = %s', [company])
    cr.execute('DELETE FROM sale_order WHERE company_id = %s', [company])
    cr.execute('DELETE FROM omni_external_mapping WHERE store_id = ANY(%s)', [stores])
    env['product.product'].browse(ids.get('products', [])).exists().unlink()
    cr.execute('DELETE FROM queue_job WHERE company_id = %s OR uuid = ANY(%s)', [company, list(ids.get('jobs', ()))])
    stores = env['omni.store'].browse(stores)
    actions = (stores.inventory_cron_id | stores.receive_orders_cron_id).ir_actions_server_id
    stores.unlink()
    actions.unlink()
    env['account.journal'].browse(ids.get('journals', [])).exists().unlink()
    env['res.users'].browse(ids.get('users', [])).exists().unlink()
    cr.execute('UPDATE res_company SET transfer_account_id = NULL WHERE id = %s', [company])
    cr.execute('UPDATE res_partner SET property_account_receivable_id = NULL, property_account_payable_id = NULL '
               'WHERE id = ANY(%s)', [ids.get('partners', [])])
    env['account.account'].browse(ids.get('accounts', [])).exists().unlink()
    cr.execute('DELETE FROM res_company WHERE id = %s', [company])
    env['res.partner'].browse(ids.get('partners', [])).exists().unlink()


class ShopeeWalletCase(ShopeePaymentCase):
    """Payment foundation plus the wallet configuration required by this slice."""

    company_currency_xmlid = 'base.VND'
    _next_id = 990101000000000000

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company.tax_calculation_rounding_method = 'round_per_line'
        cls.company.partner_id.vat = '0300000002'
        default = cls.wallet.default_account_id
        (cls.wallet.inbound_payment_method_line_ids | cls.wallet.outbound_payment_method_line_ids).write({
            'payment_account_id': default.id,
        })
        cls.suspense = cls._make_account('SPSUS1', 'Shopee wallet suspense', 'asset_current', reconcile=True)
        cls.fee_account = cls._make_account('SPWFE1', 'Shopee withdrawal fee', 'expense')
        cls.bank = cls.env['account.journal'].create({
            'name': 'Shopee wallet bank', 'type': 'bank', 'code': 'SPBK1', 'company_id': cls.company.id,
        })
        if not cls.company.transfer_account_id:
            cls.company.transfer_account_id = cls._make_account(
                'SPLT1', 'Liquidity Transfer', 'asset_current', reconcile=True)
        cls.transfer = cls.company.transfer_account_id
        cls.shopee_store.write({
            'shopee_wallet_start_date': '2026-09-01',
            'shopee_wallet_suspense_account_id': cls.suspense.id,
            'shopee_wallet_bank_journal_id': cls.bank.id,
        })
        cls.manager_plain = cls.manager
        cls.billing = new_test_user(
            cls.env, login='wallet_billing', groups='account.group_account_invoice',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)],
        )
        cls.accountant_b = new_test_user(
            cls.env, login='wallet_accountant_b', groups='account.group_account_user',
            company_id=cls.company_b.id, company_ids=[Command.set(cls.company_b.ids)],
        )
        cls.acc_manager_b = new_test_user(
            cls.env, login='wallet_acc_manager_b', groups='account.group_account_manager',
            company_id=cls.company_b.id, company_ids=[Command.set(cls.company_b.ids)],
        )
        cls.cron_operator = new_test_user(
            cls.env, login='wallet_cron_operator',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=cls.company.id, company_ids=[Command.set(cls.company.ids)],
        )
        matches = {}
        for original, detail in ESCROW_FIXTURES.items():
            amount = detail['order_income'].get('escrow_amount_after_adjustment')
            if amount in (267123, 84333):
                matches.setdefault(amount, []).append(original)
        assert all(len(matches[amount]) == 1 for amount in (267123, 84333))
        cls._escrow_original_by_alias = {
            f'990101ESCR000{index}': matches[amount][0]
            for index, amount in enumerate((267123, 84333), start=1)
        }
        cls._escrow_alias_by_amount = dict(zip((267123, 84333), cls._escrow_original_by_alias))

    @property
    def Tx(self):
        """Resolve the transaction model only after Task 4 installs it."""
        return self.env['omni.shopee.wallet.transaction']

    @property
    def wallet_state(self):
        return self.shopee_store._shopee_wallet_state()

    def cron_env(self):
        return self.env['omni.store'].with_user(self.cron_operator)

    def escrow_alias(self, amount):
        return self._escrow_alias_by_amount[amount]

    def fixture(self, order_sn):
        original = self._escrow_original_by_alias.get(order_sn, order_sn)
        detail = copy.deepcopy(super().fixture(original))
        if original != order_sn:
            detail['order_sn'] = order_sn
        return detail

    def invoice_amount(self, order_sn):
        return super().invoice_amount(self._escrow_original_by_alias.get(order_sn, order_sn))

    def enable_sync(self):
        self.shopee_store.shopee_wallet_sync_enabled = True

    @classmethod
    def raw_tx(cls, ttype, amount, ts=RELEASE_TS, order_sn='', balance=0.0, **extra):
        """A raw wallet row shaped like the adapter's output; IDs keep their original integer type."""
        cls._next_id += 1
        return {
            'transaction_id': cls._next_id, 'status': 'COMPLETED', 'wallet_type': 'shopee_pay',
            'transaction_type': ttype, 'amount': amount, 'current_balance': balance, 'create_time': ts,
            'order_sn': order_sn, 'reason': extra.pop('reason', ''), 'description': extra.pop('description', ''),
            'transaction_fee': extra.pop('transaction_fee', 0), 'withdrawal_id': extra.pop('withdrawal_id', 0),
            **extra,
        }

    def make_tx(self, ttype, amount, ts=RELEASE_TS, order_sn='', pre_start=False, **extra):
        """Store one transaction without the API; the opening balance is set first when needed."""
        if not self.wallet_state.opening_set and not pre_start:
            self.init_opening()
        item = normalize_wallet_tx(self.raw_tx(ttype, amount, ts, order_sn, **extra))
        return self.Tx.sudo().create(self.shopee_store._shopee_wallet_tx_vals(item, pre_start=pre_start))

    def settle_escrow(self, order_sn, release_time=None):
        """Order, invoice and a posted escrow with its payment, through the real slice 2 flow. ``release_time``
        (naive UTC) replaces the default release instant, which decides the payment date."""
        order = self.make_order(order_sn, self.invoice_amount(order_sn))
        self.invoice(order)
        if release_time is None:
            escrow = self.sync(order_sn)
        else:
            with self.mock_shopee(order_sn):
                self.perform_job(self.shopee_store._shopee_sync_escrow, order_sn, release_time=release_time)
            escrow = self.escrow(order_sn)
        self.assertEqual(escrow.state, 'posted', escrow.review_reason)
        return order, escrow

    def late_refund(self, order_sn):
        """Escrow posted, then a return credit note posted after it (flagged, still open)."""
        order, escrow = self.settle_escrow(order_sn)
        return_so = self.make_return(order, 'RW1', status='REFUND_PAID')
        self.shopee_store._shopee_after_return_sync(return_so)
        refund = return_so.invoice_ids.filtered(lambda move: move.move_type == 'out_refund')
        self.assertTrue(escrow.post_release_return)
        return escrow, refund

    def init_opening(self, balance=0.0):
        self.wallet_state.sudo().write({
            'opening_balance': balance,
            'opening_set': True,
            'last_create_time': datetime(2026, 9, 1),
        })

    def assertBlocked(self, needle):
        with self.assertRaisesRegex(Exception, needle):
            self.enable_sync()

    @staticmethod
    def utc(timestamp):
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).replace(tzinfo=None)


class WalletSyncCase(ShopeeWalletCase):
    """A fake Shopee wallet reached through the real client: only the network call is replaced."""

    def setUp(self):
        super().setUp()
        self.start_ts = 1788195600  # 2026-09-01 00:00 Asia/Ho_Chi_Minh
        self.failing = set()  # (window start, page) that raise
        self.requests = []

    def chain(self, opening, specs):
        """Raw items with consistent balances: specs = [(offset_seconds, type, amount), ...]."""
        items, balance = [], opening
        for offset, ttype, amount in specs:
            balance += amount
            items.append(self.raw_tx(ttype, amount, ts=self.start_ts + offset, balance=balance))
        return items

    @contextmanager
    def mock_wallet(self, pages):
        """Replace ``ShopeeAPIClient._shopee_request`` so the client's own response checks still run."""
        def request(_client, operation, method='GET', params=None, **kwargs):
            self.assertEqual((operation, method), ('get_wallet_transaction_list', 'GET'))
            self.assertTrue(kwargs.get('strict_envelope'))
            self.requests.append((params['create_time_from'], params['page_no']))
            return pages(params['create_time_from'], params['create_time_to'], params['page_no'])
        with patch.object(ShopeeAPIClient, '_shopee_request', autospec=True, side_effect=request):
            yield

    def serve(self, items, page_size=2):
        """Fake Shopee: items with create_time in [from, to], ``page_size`` per page (paging exercised)."""
        def pages(time_from, time_to, page_no):
            if (time_from, page_no) in self.failing:
                raise ShopeeAPIError('get_wallet_transaction_list', 'error_server', 'boom', request_id='REQID990101')
            window = [dict(i) for i in items if time_from <= i['create_time'] <= time_to]
            return {'transaction_list': window[(page_no - 1) * page_size:page_no * page_size],
                    'more': len(window) > page_no * page_size}
        return self.mock_wallet(pages)

    def sync_at(self, items, now):
        """One wallet sync run served ``items``, with the clock at ``now``; returns whether it read up to now."""
        with self.serve(items), patch(CLOCK, SimpleNamespace(time=lambda: now)):
            return self.shopee_store._shopee_wallet_sync()

    def store_then_break_on_changed_values(self, runs=1, amount=-10.0, balance=990.0):
        """Store one transaction (balance 970), then re-read it ``runs`` times with other values: every run
        ends in a stored-mismatch break. Returns the raw transaction as first stored."""
        stored = self.chain(1000, [(10, T_FSF, -30)])
        self.assertTrue(self.sync_at(stored, self.start_ts + 3600))
        changed = dict(stored[0], amount=amount, current_balance=balance)
        for run in range(runs):
            self.assertFalse(self.sync_at([changed], self.start_ts + 7200 + run))
        self.assertTrue(self.wallet_state.break_stored_mismatch)
        return stored[0]

    def late_line_between_stored_transactions(self):
        """Store T1 and T2; Shopee then also returns a line X dated between them, which breaks the chain at T2 whose
        own values did not change. Returns (T1, X, T2, the raw items of the second read)."""
        items = self.chain(1000, [(10, T_FSF, -30), (30, T_FSF, -5)])
        t1, t2 = items[0], items[1]
        self.assertTrue(self.sync_at([t1, t2], self.start_ts + 3600))
        late = self.raw_tx(T_FSF, -2, ts=self.start_ts + 20, balance=968)
        return t1, late, t2, [t1, late, t2]

    def ledger(self):
        return self.Tx.search([('store_id', '=', self.shopee_store.id), ('pre_start', '=', False)],
                              order='create_time, sequence_key')

    def alerts(self, key, record=None):
        record = record or self.wallet_state
        return self.env['mail.activity'].sudo().search([
            ('res_model', '=', record._name), ('res_id', '=', record.id), ('omni_alert_key', '=', key)])

    def set_alert_user(self, user=None):
        self.shopee_store.alert_user_ids = [(6, 0, (user or self.accountant).ids)]
