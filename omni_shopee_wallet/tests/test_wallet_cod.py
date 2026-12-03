# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,invalid-name,line-too-long
"""COD-01: a failed-delivery fee (FSF) on a COD order marks its COD lost and alerts the accountants."""
import ast
import importlib.util
from pathlib import Path
from unittest.mock import patch

from odoo.addons.omni_shopee_payment.models.sale_order import (  # pylint: disable=import-error,no-name-in-module
    SaleOrder,
)
from odoo.fields import Command
from odoo.tests.common import new_test_user

from ..const import ALERT_COD_FAILED_DELIVERY, T_ADJ_CENTER, T_FSF
from .common import ShopeeWalletCase
from .test_wallet_entries import TestWalletEntries
from .wallet_fixtures import WALLET_SAMPLES

RAW = WALLET_SAMPLES[T_FSF][0]
WALLET = Path(__file__).resolve().parents[1]
PAYMENT = WALLET.parent / 'omni_shopee_payment'
MIGRATION = WALLET / 'migrations' / '20.0.1.0.2' / 'post-failed-delivery-cod-status.py'


class CodWalletCase(ShopeeWalletCase):
    """What the COD tests share: a wallet transaction from a sample, and the alerts raised on it."""

    from_sample = TestWalletEntries.from_sample
    tx_ids = 990101900000000000

    @classmethod
    def next_tx_id(cls):
        CodWalletCase.tx_ids += 1
        return CodWalletCase.tx_ids

    def alerts(self, tx):
        return self.env['mail.activity'].sudo().search([
            ('res_model', '=', tx._name), ('res_id', '=', tx.id), ('omni_alert_key', '=', ALERT_COD_FAILED_DELIVERY)])


class TestWalletCod(CodWalletCase):

    def fsf(self, payment_type='cod', order_sn=RAW['reason']):
        order = self.make_order(order_sn, 1000)
        order.omni_payment_type = payment_type
        tx = self.from_sample(RAW, reason=order_sn, description='', transaction_id=self.next_tx_id())
        return order, tx

    def test_fsf_on_a_cod_order_is_a_failed_delivery(self):  # AC-06
        order, tx = self.fsf()
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        tx._process_one()
        self.assertEqual(tx.state, 'booked')
        self.assertEqual(order.omni_cod_status, 'failed_loss')
        alert = self.alerts(tx)
        self.assertEqual(len(alert), 1)
        self.assertTrue(any('Failed delivery' in (body or '') for body in order.message_ids.mapped('body')))

    def test_reprocessing_does_not_alert_twice(self):  # AC-06
        order, tx = self.fsf()
        tx._process_one()
        tx._process_one()
        self.assertEqual(len(self.alerts(tx)), 1)
        # the handler reporting twice (a retry after a crash) still leaves one open activity
        tx._report_cod_failed_delivery(order, RAW['reason'])
        self.assertEqual(len(self.alerts(tx)), 1)
        self.assertEqual(order.omni_cod_status, 'failed_loss')

    def test_online_and_unclassified_orders_are_left_alone(self):  # AC-06
        for index, payment_type in enumerate(('online', 'unknown', False), start=1):
            with self.subTest(payment_type=payment_type):
                order, tx = self.fsf(payment_type=payment_type, order_sn=f'990101NOCOD{index:03d}')
                tx._process_one()
                self.assertEqual((tx.state, tx.order_id), ('booked', order))
                self.assertFalse(order.omni_cod_status)
                self.assertFalse(self.alerts(tx))

    def test_fsf_without_a_known_order_books_as_before(self):  # AC-06
        tx = self.from_sample(RAW, description='')
        tx._process_one()
        self.assertEqual((tx.state, bool(tx.order_id)), ('booked', False))
        self.assertFalse(self.alerts(tx))

    def test_other_transaction_types_do_not_touch_the_status(self):  # AC-06
        order = self.make_order(RAW['reason'], 1000)
        order.omni_payment_type = 'cod'
        tx = self.from_sample(RAW, description='')
        tx.transaction_type = 'ADJUSTMENT_CENTER_ADD'
        tx._process_one()
        self.assertEqual(order.omni_cod_status, 'waiting_release')

    def test_accountant_without_store_access_receives_the_alert(self):  # AC-07
        accountant = new_test_user(
            self.env, login='cod_alert_accountant', groups='account.group_account_user',
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)])
        self.shopee_store.write({'alert_user_ids': [Command.set(accountant.ids)]})
        order, tx = self.fsf()
        self.assertFalse(self.env['omni.store'].with_user(accountant).has_access('read'))
        # the accountant runs the processing: no AccessError on the order or on the store
        tx.with_user(accountant)._process_one()
        self.assertEqual(order.omni_cod_status, 'failed_loss')
        alert = self.alerts(tx)
        self.assertEqual(alert.user_id, accountant)
        self.assertTrue(tx.with_user(accountant).has_access('read'))
        # and no read access to the store was granted by the change
        self.assertFalse(self.env['omni.store'].with_user(accountant).has_access('read'))

    def test_user_of_another_company_is_not_alerted(self):  # AC-07
        self.shopee_store.write({'alert_user_ids': [Command.set(self.accountant_b.ids)]})
        _order, tx = self.fsf()
        tx._process_one()
        self.assertEqual(tx.state, 'booked')
        self.assertNotIn(self.accountant_b, self.alerts(tx).user_id)

    def test_wallet_calls_a_public_method_of_payment(self):  # AC-SA2
        _order, tx = self.fsf()
        original = SaleOrder._omni_set_cod_status
        with patch.object(SaleOrder, '_omni_set_cod_status', autospec=True, side_effect=original) as spy:
            tx._process_one()
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(spy.call_args.args[1], 'failed_loss')

    def test_no_reverse_dependency(self):  # AC-SA2
        manifest = ast.literal_eval((PAYMENT / '__manifest__.py').read_text())
        self.assertNotIn('omni_shopee_wallet', manifest['depends'])
        field = self.env['sale.order']._fields['omni_cod_status']
        self.assertFalse(field.compute)
        self.assertFalse(field.related)
        for path in PAYMENT.rglob('*.py'):
            if 'tests' not in path.parts:
                self.assertNotIn('omni_shopee_wallet', path.read_text(), path.name)

    def test_migration_marks_existing_failed_deliveries(self):  # AC-06
        spec = importlib.util.spec_from_file_location('wallet_post_failed_delivery_cod_status', MIGRATION)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        order, tx = self.fsf()
        tx._process_one()
        order._omni_cod_status_internal().write({'omni_cod_status': 'waiting_release'})  # as before COD-01
        before = len(self.alerts(tx))
        self.assertEqual(module.mark_failed_deliveries(self.env, batch=1), 1)
        self.assertEqual(order.omni_cod_status, 'failed_loss')
        self.assertEqual(len(self.alerts(tx)), before, 'history raises no alert')
        self.assertEqual(module.mark_failed_deliveries(self.env), 0)
        module.migrate(self.env.cr, False)


class TestWalletCodLateFsf(CodWalletCase):
    """A failed-delivery fee booked before its order is synchronized (the order import applies it later)."""

    def late_order(self, payment_type='cod'):
        """An order synchronized after the wallet booked its FSF: typed at creation, mapped last (as the import)."""
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'company_id': self.company.id, 'omni_store_id': self.shopee_store.id,
            'warehouse_id': self.warehouse.id, 'omni_payment_type': payment_type,
            'order_line': [Command.create({
                'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 1000,
                'tax_ids': [Command.clear()]})],
        })
        order.action_confirm()
        return order

    def fsf_before_the_order(self, order_sn, text_field='reason'):
        """``text_field``: where Shopee wrote the order SN (the transaction has no ``order_sn`` of its own)."""
        texts = {'reason': '', 'description': ''}
        texts[text_field] = order_sn
        tx = self.from_sample(RAW, transaction_id=self.next_tx_id(), **texts)
        self.assertFalse(tx.order_sn)
        tx._process_one()
        self.assertEqual((tx.state, tx.order_id, tx.ref_order_sn), ('booked', self.env['sale.order'], order_sn))
        self.assertFalse(self.alerts(tx))
        return tx

    def test_fsf_booked_before_the_order_is_applied_when_the_order_arrives(self):  # AC-06
        sn = '990101LATE0001'
        tx = self.fsf_before_the_order(sn)
        order = self.late_order()
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        order._omni_create_mapping(self.shopee_store, sn)
        self.assertEqual(order.omni_cod_status, 'failed_loss')
        self.assertEqual(tx.order_id, order)
        self.assertEqual(len(self.alerts(tx)), 1)
        self.assertEqual(self.alerts(tx).summary, f'COD failed delivery: {sn}')
        # a new synchronization of the same order changes nothing, even after the accountant did the to-do
        order._omni_create_mapping(self.shopee_store, sn)
        self.alerts(tx).sudo().action_feedback()
        order._omni_create_mapping(self.shopee_store, sn)
        self.assertEqual(self.env['mail.activity'].sudo().search_count([
            ('res_model', '=', tx._name), ('res_id', '=', tx.id),
            ('omni_alert_key', '=', ALERT_COD_FAILED_DELIVERY)]), 0, 'the finished to-do is not raised again')
        self.assertEqual(order.omni_cod_status, 'failed_loss')

    def test_fsf_before_the_order_is_left_alone_for_other_orders(self):  # AC-06
        for index, payment_type in enumerate(('online', 'unknown', False), start=2):
            with self.subTest(payment_type=payment_type):
                sn = f'990101LATE{index:04d}'
                tx = self.fsf_before_the_order(sn)
                order = self.late_order(payment_type=payment_type)
                order._omni_create_mapping(self.shopee_store, sn)
                self.assertFalse(order.omni_cod_status)
                self.assertFalse(tx.order_id)
                self.assertFalse(self.alerts(tx))

    def test_fsf_before_the_order_only_matches_its_own_order(self):  # AC-06
        tx = self.fsf_before_the_order('990101LATE0010')
        order = self.late_order()
        order._omni_create_mapping(self.shopee_store, '990101LATE0011')
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        self.assertFalse(tx.order_id)

    def test_the_order_sync_user_needs_no_wallet_access(self):  # AC-07
        accountant = new_test_user(
            self.env, login='cod_late_accountant', groups='account.group_account_user',
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)])
        syncer = new_test_user(
            self.env, login='cod_late_sync', groups='omni_core.group_omni_user',
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)])
        self.shopee_store.write({'alert_user_ids': [Command.set(accountant.ids)]})
        sn = '990101LATE0012'
        tx = self.fsf_before_the_order(sn)
        order = self.late_order()
        self.assertFalse(tx.with_user(syncer).has_access('read'))
        order.with_user(syncer)._omni_create_mapping(self.shopee_store, sn)
        self.assertEqual(order.omni_cod_status, 'failed_loss')
        self.assertEqual(self.alerts(tx).user_id, accountant)

    def test_late_fsf_is_serialized_with_the_wallet_handler(self):  # AC-06
        sn = '990101LATE0013'
        order = self.late_order()
        locks = type(self.env['omni.shopee.wallet.order.lock'])
        with patch.object(locks, '_acquire', autospec=True, side_effect=locks._acquire) as lock:
            order._omni_create_mapping(self.shopee_store, sn)
        self.assertEqual([call.args[2] for call in lock.call_args_list], [sn])

    def test_wallet_locks_the_order_read_from_the_free_text(self):  # AC-06
        """No ``order_sn`` on the transaction: the lock is taken on the code resolved from reason/description,
        before the order lookup, so the order import (same lock) and the wallet never run side by side."""
        locks = type(self.env['omni.shopee.wallet.order.lock'])
        for index, text_field in enumerate(('reason', 'description'), start=20):
            with self.subTest(text_field=text_field):
                sn = f'990101LATE{index:04d}'
                with patch.object(locks, '_acquire', autospec=True, side_effect=locks._acquire) as lock:
                    tx = self.fsf_before_the_order(sn, text_field)
                self.assertEqual([call.args[2] for call in lock.call_args_list], [sn])
                self.assertEqual(tx.ref_order_sn, sn)

    def test_fsf_with_the_code_in_the_free_text_is_applied_when_the_order_arrives(self):  # AC-06
        for index, text_field in enumerate(('reason', 'description'), start=22):
            with self.subTest(text_field=text_field):
                sn = f'990101LATE{index:04d}'
                tx = self.fsf_before_the_order(sn, text_field)
                order = self.late_order()
                order._omni_create_mapping(self.shopee_store, sn)
                self.assertEqual((order.omni_cod_status, tx.order_id), ('failed_loss', order))
                self.assertEqual(len(self.alerts(tx)), 1)
                order._omni_create_mapping(self.shopee_store, sn)
                self.assertEqual(len(self.alerts(tx)), 1, 'a new synchronization raises nothing more')

    def test_migration_links_a_fee_booked_before_its_order(self):  # AC-06
        spec = importlib.util.spec_from_file_location('wallet_post_failed_delivery_cod_status_late', MIGRATION)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sn = '990101LATE0014'
        tx = self.fsf_before_the_order(sn)
        order = self.late_order(payment_type='online')
        order._omni_create_mapping(self.shopee_store, sn)  # an order imported before COD-01: no hook ran for it
        order.omni_payment_type = 'cod'  # what the backfill did
        self.assertEqual(order.omni_cod_status, 'waiting_release')
        self.assertEqual(module.link_late_failed_deliveries(self.env, batch=1), 1)
        self.assertEqual((tx.order_id, order.omni_cod_status), (order, 'failed_loss'))
        self.assertEqual(module.link_late_failed_deliveries(self.env), 0)
        self.assertFalse(self.alerts(tx), 'history raises no alert')


class TestWalletCodReclassified(CodWalletCase):
    """A failed-delivery fee booked while the order was not COD (``unknown``): applied once it becomes COD."""

    def booked_fsf(self, order_sn, payment_type='unknown'):
        """An order of the given type that already has its FSF booked and linked (the wallet found the order)."""
        order = self.make_order(order_sn, 1000)
        order.omni_payment_type = payment_type
        tx = self.from_sample(RAW, reason=order_sn, description='', transaction_id=self.next_tx_id())
        tx._process_one()
        self.assertEqual((tx.state, tx.order_id), ('booked', order))
        self.assertFalse(order.omni_cod_status)
        self.assertFalse(self.alerts(tx), 'the order was not COD: nothing to report yet')
        return order, tx

    def test_order_reclassified_as_cod_after_its_fsf_is_failed_loss(self):  # AC-05, AC-06
        order, tx = self.booked_fsf('990101RECL0001')
        order.omni_payment_type = 'cod'
        self.assertEqual(order.omni_cod_status, 'failed_loss', 'not waiting for a release that will not come')
        self.assertEqual(len(self.alerts(tx)), 1)
        self.assertEqual(self.alerts(tx).summary, 'COD failed delivery: 990101RECL0001')

    def test_reclassifying_or_synchronizing_again_raises_nothing_more(self):  # AC-06
        order, tx = self.booked_fsf('990101RECL0002')
        order.omni_payment_type = 'cod'
        order.omni_payment_type = 'cod'
        order._omni_create_mapping(self.shopee_store, '990101RECL0002')
        order.write({'omni_payment_type': 'cod', 'note': 'synchronized again'})
        self.assertEqual(len(self.alerts(tx)), 1)
        self.assertEqual(order.omni_cod_status, 'failed_loss')
        self.alerts(tx).sudo().action_feedback()
        order.omni_payment_type = 'cod'
        self.assertFalse(self.alerts(tx), 'the finished to-do is not raised again')

    def test_other_orders_keep_their_status(self):  # AC-06
        order, tx = self.booked_fsf('990101RECL0003')
        order.omni_payment_type = 'online'
        self.assertFalse(order.omni_cod_status)
        self.assertFalse(self.alerts(tx))
        no_fee = self.make_order('990101RECL0004', 1000)
        no_fee.omni_payment_type = 'unknown'
        no_fee.omni_payment_type = 'cod'
        self.assertEqual(no_fee.omni_cod_status, 'waiting_release')
        self.assertFalse(self.env['mail.activity'].sudo().search([
            ('res_model', '=', tx._name), ('omni_alert_key', '=', ALERT_COD_FAILED_DELIVERY),
            ('res_id', '!=', tx.id)]))

    def test_other_transaction_types_do_not_count(self):  # AC-06
        order = self.make_order('990101RECL0005', 1000)
        order.omni_payment_type = 'unknown'
        tx = self.from_sample(WALLET_SAMPLES[T_ADJ_CENTER][0], reason='990101RECL0005', description='',
                              transaction_id=self.next_tx_id())
        tx._process_one()
        self.assertEqual((tx.state, tx.order_id), ('booked', order))
        order.omni_payment_type = 'cod'
        self.assertEqual(order.omni_cod_status, 'waiting_release')

    def test_reclassifying_takes_the_order_lock_of_the_wallet(self):  # AC-06
        order, _tx = self.booked_fsf('990101RECL0006')
        locks = type(self.env['omni.shopee.wallet.order.lock'])
        with patch.object(locks, '_acquire', autospec=True, side_effect=locks._acquire) as lock:
            order.omni_payment_type = 'cod'
        self.assertEqual([call.args[2] for call in lock.call_args_list], ['990101RECL0006'])

    def test_the_user_classifying_the_order_needs_no_store_access(self):  # AC-07
        accountant = new_test_user(
            self.env, login='cod_recl_accountant', groups='account.group_account_user',
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)])
        salesman = new_test_user(
            self.env, login='cod_recl_salesman', groups='sales_team.group_sale_salesman_all_leads',
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)])
        self.shopee_store.write({'alert_user_ids': [Command.set(accountant.ids)]})
        order, tx = self.booked_fsf('990101RECL0007')
        self.assertFalse(self.shopee_store.with_user(salesman).has_access('read'))
        order.with_user(salesman).write({'omni_payment_type': 'cod'})
        self.assertEqual(order.omni_cod_status, 'failed_loss')
        self.assertEqual(self.alerts(tx).user_id, accountant)
