# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Upgrade tests for historical Shopee voucher backfill migration (20.0.1.0.12)."""
import importlib.util
from pathlib import Path

from odoo.fields import Command
from odoo.tests.common import TransactionCase, tagged


def _load_migration():
    path = (
        Path(__file__).resolve().parent.parent
        / 'migrations' / '20.0.1.0.12' / 'post-mark-historical-vouchers.py'
    )
    spec = importlib.util.spec_from_file_location('post_mark_historical_vouchers', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged('post_install', '-at_install')
class TestHistoricalVoucherMigration(TransactionCase):
    """Verify 20.0.1.0.12 marks only proven historical Shopee voucher lines."""

    def test_backfills_historical_voucher_lines_without_touching_unproven_negatives(self):
        """Backfill marks legacy Shopee voucher lines and leaves unproven negative lines untouched."""
        partner = self.env['res.partner'].create({'name': 'Migration Buyer'})
        goods = self.env['product.product'].create({'name': 'Mig Goods', 'type': 'consu'})
        discount = self.env['product.product'].create({'name': 'Mig Voucher', 'type': 'service'})
        other_neg = self.env['product.product'].create({'name': 'Mig Other Neg', 'type': 'service'})
        store = self.env['omni.store'].create({
            'name': 'Mig Shopee Store',
            'channel': 'shopee',
            'state': 'active',
            'discount_product_id': discount.id,
        })
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'omni_store_id': store.id,
            'order_line': [
                Command.create({
                    'product_id': goods.id, 'product_uom_qty': 1, 'price_unit': 100,
                    'omni_external_id': 'MIG-ITEM',
                }),
                Command.create({
                    'product_id': discount.id, 'product_uom_qty': 1, 'price_unit': -20,
                    'omni_tax_alloc_type': False,
                }),
                Command.create({
                    'product_id': discount.id, 'product_uom_qty': 1, 'price_unit': -10,
                    'omni_external_id': 'MIG-ITEM-discount', 'omni_tax_alloc_type': False,
                }),
                Command.create({
                    'product_id': other_neg.id, 'product_uom_qty': 1, 'price_unit': -15,
                    'omni_tax_alloc_type': False,
                }),
                Command.create({
                    'product_id': discount.id, 'product_uom_qty': 1, 'price_unit': -1,
                    'omni_tax_alloc_type': 'price_difference',
                }),
            ],
        })
        voucher_line = order.order_line.filtered(
            lambda ln: ln.product_id == discount and not ln.omni_external_id and ln.price_unit == -20
        )
        item_disc_line = order.order_line.filtered(lambda ln: ln.omni_external_id == 'MIG-ITEM-discount')
        unknown_neg_line = order.order_line.filtered(lambda ln: ln.product_id == other_neg)
        diff_line = order.order_line.filtered(lambda ln: ln.omni_tax_alloc_type == 'price_difference')

        self.env.flush_all()
        migration = _load_migration()
        migration.migrate(self.env.cr, '20.0.1.0.11')
        order.order_line.invalidate_recordset(['omni_tax_alloc_type'])

        self.assertEqual(voucher_line.omni_tax_alloc_type, 'voucher')
        self.assertFalse(item_disc_line.omni_tax_alloc_type)
        self.assertFalse(unknown_neg_line.omni_tax_alloc_type)
        self.assertEqual(diff_line.omni_tax_alloc_type, 'price_difference')

        # Idempotent on re-run and survives changing store.discount_product_id afterward.
        migration.migrate(self.env.cr, '20.0.1.0.11')
        store.discount_product_id = False
        order.order_line.invalidate_recordset(['omni_tax_alloc_type'])
        self.assertEqual(voucher_line.omni_tax_alloc_type, 'voucher')
