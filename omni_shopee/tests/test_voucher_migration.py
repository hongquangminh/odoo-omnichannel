# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Upgrade tests for historical Shopee voucher backfill migration (20.0.1.0.12)."""
import importlib.util
from pathlib import Path
from unittest.mock import patch

from odoo.api import Environment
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

    def test_excludes_legacy_item_discounts_without_external_id(self):
        """Backfill leaves legacy item discounts (no external ID) unmarked while marking shop vouchers."""
        partner = self.env['res.partner'].create({'name': 'Legacy Discount Buyer'})
        product_a, product_b = self.env['product.product'].create([
            {'name': 'Legacy Prod A', 'default_code': 'SKU-A', 'type': 'consu'},
            {'name': 'Legacy Prod B', 'default_code': 'SKU-B', 'type': 'consu'},
        ])
        discount = self.env['product.product'].create({'name': 'Legacy Discount', 'type': 'service'})
        store = self.env['omni.store'].create({
            'name': 'Legacy Shopee Store',
            'channel': 'shopee',
            'state': 'active',
            'discount_product_id': discount.id,
        })
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'omni_store_id': store.id,
            'order_line': [
                Command.create({
                    'product_id': product_a.id, 'product_uom_qty': 1, 'price_unit': 100,
                    'sequence': 1,
                }),
                Command.create({
                    'product_id': discount.id, 'product_uom_qty': 1, 'price_unit': -20,
                    'name': f'Shopee Discount Product\nDiscount for {product_a.display_name}',
                    'omni_tax_alloc_type': False, 'sequence': 2,
                }),
                Command.create({
                    'product_id': product_b.id, 'product_uom_qty': 1, 'price_unit': 100,
                    'omni_external_id': 'ORIG-B', 'sequence': 3,
                }),
                Command.create({
                    'product_id': discount.id, 'product_uom_qty': 1, 'price_unit': -5,
                    'name': f'Discount [{product_b.default_code}]',
                    'omni_tax_alloc_type': False, 'sequence': 4,
                }),
                Command.create({
                    'product_id': discount.id, 'product_uom_qty': 1, 'price_unit': -10,
                    'name': 'Shop voucher', 'omni_tax_alloc_type': False, 'sequence': 5,
                }),
            ],
        })
        line_a = order.order_line.filtered(lambda ln: ln.product_id == product_a)
        disc_a = order.order_line.filtered(lambda ln: ln.price_unit == -20)
        disc_b = order.order_line.filtered(lambda ln: ln.price_unit == -5)
        shop_voucher = order.order_line.filtered(lambda ln: ln.price_unit == -10)

        self.env.flush_all()
        migration = _load_migration()
        migration.migrate(self.env.cr, '20.0.1.0.11')
        order.order_line.invalidate_recordset(['omni_tax_alloc_type', 'omni_external_id'])

        self.assertFalse(disc_a.omni_tax_alloc_type)
        self.assertEqual(disc_a.omni_external_id, f'legacy-line-{line_a.id}-discount')
        self.assertFalse(disc_b.omni_tax_alloc_type)
        self.assertEqual(disc_b.omni_external_id, 'ORIG-B-discount')
        self.assertEqual(shop_voucher.omni_tax_alloc_type, 'voucher')
        self.assertFalse(shop_voucher.omni_external_id)

        # Idempotent on re-run.
        migration.migrate(self.env.cr, '20.0.1.0.11')
        order.order_line.invalidate_recordset(['omni_tax_alloc_type', 'omni_external_id'])
        self.assertEqual(disc_a.omni_external_id, f'legacy-line-{line_a.id}-discount')
        self.assertEqual(disc_b.omni_external_id, 'ORIG-B-discount')
        self.assertEqual(shop_voucher.omni_tax_alloc_type, 'voucher')

    def test_migration_invalidates_orm_cache_after_each_batch(self):
        """GitHub #239: each batch clears the ORM cache to prevent OOM on large databases."""
        partner = self.env['res.partner'].create({'name': 'Batch Buyer'})
        goods = self.env['product.product'].create({'name': 'Batch Goods', 'type': 'consu'})
        discount = self.env['product.product'].create({'name': 'Batch Voucher', 'type': 'service'})
        store = self.env['omni.store'].create({
            'name': 'Batch Shopee Store',
            'channel': 'shopee',
            'state': 'active',
            'discount_product_id': discount.id,
        })
        for idx in range(2):
            self.env['sale.order'].create({
                'partner_id': partner.id,
                'omni_store_id': store.id,
                'order_line': [
                    Command.create({
                        'product_id': goods.id, 'product_uom_qty': 1, 'price_unit': 100, 'sequence': 1,
                    }),
                    Command.create({
                        'product_id': discount.id, 'product_uom_qty': 1, 'price_unit': -10,
                        'name': f'Shop voucher {idx}', 'omni_tax_alloc_type': False, 'sequence': 2,
                    }),
                ],
            })
        self.env.flush_all()
        migration = _load_migration()
        with patch.object(migration, '_BATCH_SIZE', 1), \
                patch.object(Environment, 'invalidate_all', autospec=True, wraps=Environment.invalidate_all) as inv:
            migration.migrate(self.env.cr, '20.0.1.0.11')
        self.assertGreaterEqual(inv.call_count, 2)
