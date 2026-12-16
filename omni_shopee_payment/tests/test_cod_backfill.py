# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,invalid-name,line-too-long
"""COD-01: orders imported before the payment type existed are classified by the upgrade (AC-08, AC-SA3)."""
import ast
import importlib.util
from pathlib import Path

from .common import ShopeePaymentCase

SN = '26092879W52MN8'
MODULE = Path(__file__).resolve().parents[1]
MIGRATION = MODULE / 'migrations' / '20.0.1.1.0' / 'post-backfill-payment-type.py'


def load_migration():
    spec = importlib.util.spec_from_file_location('payment_post_backfill_payment_type', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestCodBackfill(ShopeePaymentCase):

    def old_order(self, order_sn, label):
        """An order as imported before the upgrade: label known, no classification."""
        order = self.make_order(order_sn, 1000)
        order.write({'omni_payment_method': label, 'omni_payment_type': False})
        return order

    def setUp(self):
        super().setUp()
        self.migration = load_migration()

    def test_labels_are_classified(self):  # AC-08
        cod = self.old_order('BF-COD', 'Cash on Delivery')
        online = self.old_order('BF-ON', 'ShopeePay')
        unknown = self.old_order('BF-UNK', 'Shopee')
        empty = self.old_order('BF-EMPTY', False)
        done = self.migration.backfill_payment_type(self.env)
        self.assertEqual(done, 4)
        self.assertEqual(
            [o.omni_payment_type for o in (cod, online, unknown, empty)], ['cod', 'online', 'unknown', 'unknown'])
        self.assertEqual(cod.omni_cod_status, 'waiting_release')
        self.assertFalse(online.omni_cod_status)
        self.assertEqual(cod.omni_payment_method, 'Cash on Delivery', 'the raw label is kept')

    def test_batched_and_idempotent(self):  # AC-08
        orders = [self.old_order(f'BF-B{i}', 'Cash on Delivery') for i in range(5)]
        self.assertEqual(self.migration.backfill_payment_type(self.env, batch=2), 5)
        self.assertTrue(all(o.omni_payment_type == 'cod' for o in orders))
        self.assertEqual(self.migration.backfill_payment_type(self.env, batch=2), 0)
        # a classification set by hand afterwards is never overwritten by a rerun
        orders[0].omni_payment_type = 'online'
        self.assertEqual(self.migration.backfill_payment_type(self.env), 0)
        self.assertEqual(orders[0].omni_payment_type, 'online')

    def test_only_unclassified_shopee_orders(self):  # AC-08
        classified = self.old_order('BF-DONE', 'Cash on Delivery')
        classified.omni_payment_type = 'online'
        foreign = self.old_order('BF-OTHER', 'Cash on Delivery')
        foreign.omni_store_id = False  # not an order of a Shopee store
        plain = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'omni_payment_method': 'Cash on Delivery'})
        self.assertEqual(self.migration.backfill_payment_type(self.env), 0)
        self.assertEqual(classified.omni_payment_type, 'online')
        self.assertFalse(foreign.omni_payment_type)
        self.assertFalse(plain.omni_payment_type)

    def test_escrows_follow_and_no_chatter_noise(self):  # AC-08
        order = self.old_order(SN, 'Cash on Delivery')
        escrow = self.sync(SN, released=False)
        self.assertFalse(escrow.omni_payment_type)
        messages = len(order.message_ids)
        self.migration.backfill_payment_type(self.env)
        self.assertEqual((escrow.omni_payment_type, escrow.omni_cod_status), ('cod', 'waiting_release'))
        self.assertEqual(len(order.message_ids), messages)

    def test_migration_wiring(self):  # AC-SA3
        manifest = ast.literal_eval((MODULE / '__manifest__.py').read_text())
        self.assertNotIn('post_init_hook', manifest)
        version = tuple(int(part) for part in manifest['version'].split('.'))
        migration_version = tuple(int(part) for part in MIGRATION.parent.name.split('.'))
        self.assertGreaterEqual(version, migration_version)
        self.assertTrue(MIGRATION.is_file())
        self.assertFalse([path for path in MODULE.rglob('*.xml') if 'ir.cron' in path.read_text()
                          and 'payment_type' in path.read_text()], 'the backfill is not a cron')

    def test_fresh_install_is_a_noop(self):  # AC-SA3
        order = self.old_order('BF-FRESH', 'Cash on Delivery')
        self.migration.migrate(self.env.cr, False)
        self.assertFalse(order.omni_payment_type)
        self.migration.migrate(self.env.cr, '20.0.1.0.2')
        self.env.invalidate_all()
        self.assertEqual(order.omni_payment_type, 'cod')
