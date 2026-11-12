# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods,invalid-name
# pylint: disable=missing-function-docstring,too-many-locals,unused-variable,duplicate-code
"""Processing tests ported from XEDAP R/tests/test_shopee_returns.py at 7c945c2."""
from unittest.mock import patch

import psycopg2.errors
from psycopg2 import IntegrityError

from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module

from .common import ShopeeReturnCase


@tagged("post_install", "-at_install")
class TestShopeeReturns(ShopeeReturnCase):
    """Keep the source assertions while using slice 1 mapping and real OCA jobs."""

    def test_regular_procurement_location_does_not_override_rule_source(self):
        """A generic location key must not redirect an ordinary sale's delivery."""
        self.warehouse.delivery_steps = 'ship_only'
        other_location = self.env['stock.location'].create({
            'name': 'Other procurement location', 'usage': 'internal',
            'location_id': self.warehouse.view_location_id.id, 'company_id': self.company.id,
        })
        self.receive(1, 60000)
        order = self._create_order({
            'partner_id': self.partner.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 100,
            })],
        })
        self.assertFalse(order.omni_is_return)
        self.assertFalse(order.omni_store_id)
        prepare = type(order.order_line)._prepare_procurement_values

        def procurement_values(line):
            return dict(prepare(line), location_id=other_location.id)

        with patch.object(type(order.order_line), '_prepare_procurement_values', procurement_values):
            order.action_confirm()

        moves = order.picking_ids.move_ids
        self.assertTrue(moves)
        self.assertEqual(moves.rule_id.location_src_id, self.warehouse.lot_stock_id)
        self.assertNotEqual(other_location, self.warehouse.lot_stock_id)
        self.assertEqual(moves.location_id, self.warehouse.lot_stock_id)

    def test_return_destination_respects_delivery_steps(self):
        """Custom receipt location applies only to one-step delivery in its warehouse."""
        self.shopee_store.shopee_auto_confirm_returns = True
        location = self.env['stock.location'].create({
            'name': 'Shopee returns', 'usage': 'internal',
            'location_id': self.warehouse.view_location_id.id, 'company_id': self.company.id,
        })
        self.shopee_store.shopee_return_dest_location_id = location
        self._create_product_mapping(self.product, 'location-0')
        for steps, code in [('ship_only', 'ONE'), ('pick_ship', 'TWO')]:
            with self.subTest(steps=steps):
                self.warehouse.delivery_steps = steps
                self.receive(1, 60000)
                origin, _invoice = self.make_origin([(100, 1)], deliver=False, invoice=False)
                while origin.picking_ids.filtered(lambda picking: picking.state not in ('done', 'cancel')):
                    picking = origin.picking_ids.filtered(lambda picking: picking.state == 'assigned')[:1]
                    self.assertTrue(picking, 'The standard delivery route must be ready to validate.')
                    self.validate_picking(picking)
                self._create_order_mapping(origin, code)
                returned = self.shopee_store._shopee_process_return('RETURN-' + code, detail={
                    'order_sn': code, 'status': 'ACCEPTED', 'return_solution': 'RETURN_AND_REFUND',
                    'item': [{'item_id': 'location', 'model_id': 0, 'amount': 1}],
                })
                self.assertEqual(returned.state, 'sale')
                moves = returned.picking_ids.move_ids
                self.assertTrue(moves)
                if steps == 'ship_only':
                    self.assertEqual(moves.location_dest_id, location)
                else:
                    self.assertNotIn(location, moves.location_dest_id)
                    self.assertIn(self.warehouse.wh_output_stock_loc_id, moves.location_dest_id)

    def test_partial_delivery_prevents_auto_confirmation(self):
        """Review Focus 5: receiving a return request must not bypass delivered quantities."""
        self.shopee_store.shopee_auto_confirm_returns = True
        origin, _invoice = self.make_origin([(100, 2)], deliver=False, invoice=False)
        picking = origin.picking_ids
        picking.move_ids.write({'quantity': 1, 'picked': True})
        picking.with_context(skip_backorder=True, cancel_backorder=True).button_validate()
        self.assertEqual(origin.order_line.qty_delivered, 1)
        self._create_product_mapping(self.product, 'partial-0')
        self._create_order_mapping(origin, 'PARTIAL')
        returned = self.shopee_store._shopee_process_return('RETURN-PARTIAL', detail={
            'order_sn': 'PARTIAL', 'status': 'ACCEPTED', 'return_solution': 'RETURN_AND_REFUND',
            'item': [{'item_id': 'partial', 'model_id': 0, 'amount': 2}],
        })
        self.assertEqual(returned.state, 'draft')
        self.assertEqual(returned.order_line.product_uom_qty, -2)
        self.assertFalse(returned.omni_store_id)
        self.assertFalse(returned.picking_ids)
        self.assertTrue(any('Kiểm tra số lượng trả thất bại' in (activity.note or '')
                            for activity in returned.activity_ids))

    def _make_delivered_origin(self, ordersn, price=100):
        partner = self.env['res.partner'].create({'name': f'Buyer {ordersn}'})
        product = self.env['product.product'].search([('default_code', '=', 'SKU-F10')], limit=1) \
            or self.env['product.product'].create({'name': 'P F10', 'type': 'consu', 'default_code': 'SKU-F10'})
        if not product._omni_to_external(self.shopee_store):
            self._create_product_mapping(product, 'item1-model1')
        origin = self._create_order({
            'partner_id': partner.id, 'omni_store_id': self.shopee_store.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': price})]})
        origin.action_confirm()
        origin.order_line.qty_delivered = 1
        self._create_order_mapping(origin, ordersn)
        return origin

    def test_shopee_return_fields(self):
        """Test the new shopee return tracking fields exist and can be assigned."""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        location = self.env['stock.location'].create({'name': 'Test Shopee Return Loc', 'usage': 'internal'})
        order = self._create_order({
            'partner_id': partner.id,
            'omni_shopee_return_sn': 'RET123456',
            'omni_shopee_return_solution': 'RETURN_AND_REFUND',
            'omni_shopee_return_status': 'COMPLETED',
            'omni_shopee_refund_amount': 150.0,
            'omni_shopee_return_dest_location_id': location.id,
        })
        self.assertEqual(order.omni_shopee_return_sn, 'RET123456')
        self.assertEqual(order.omni_shopee_return_solution, 'RETURN_AND_REFUND')
        self.assertEqual(order.omni_shopee_return_status, 'COMPLETED')
        self.assertEqual(order.omni_shopee_refund_amount, 150.0)
        self.assertEqual(order.omni_shopee_return_dest_location_id, location)

    def test_shopee_return_sn_unique(self):
        """Test the unique constraint on (omni_shopee_return_sn, company_id)."""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        order1 = self._create_order({
            'partner_id': partner.id,
            'omni_shopee_return_sn': 'RET_DUP',
        })
        self.assertTrue(order1.id)

        with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError):
            with self.env.cr.savepoint():
                self._create_order({
                    'partner_id': partner.id,
                    'omni_shopee_return_sn': 'RET_DUP',
                })

    def test_shopee_return_sn_null_allowed(self):
        """Test that multiple orders can exist with no omni_shopee_return_sn (NULL)."""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        order1 = self._create_order({
            'partner_id': partner.id,
            'omni_shopee_return_sn': False,
        })
        order2 = self._create_order({
            'partner_id': partner.id,
            'omni_shopee_return_sn': False,
        })
        self.assertTrue(order1.id)
        self.assertTrue(order2.id)

    def test_shopee_return_reason_mapping(self):
        """Test SaleIntegration dynamic return reason mapping."""
        location = self.env['stock.location'].create({'name': 'Integration Return Loc', 'usage': 'internal'})

        # Test fields exist and can be set
        self.shopee_store.write({
            'shopee_auto_confirm_returns': True,
            'shopee_return_dest_location_id': location.id,
        })
        self.assertTrue(self.shopee_store.shopee_auto_confirm_returns)
        self.assertEqual(self.shopee_store.shopee_return_dest_location_id, location)

        # Test mapping creates record
        reason_rec = self.shopee_store._shopee_get_return_reason({'reason': 'ITEM_DAMAGED'})
        self.assertTrue(reason_rec)
        self.assertEqual(reason_rec.code, 'SHOPEE_ITEM_DAMAGED')
        self.assertEqual(reason_rec.name, 'ITEM_DAMAGED')

        # Test mapping returns existing record (no duplicates)
        reason_rec_2 = self.shopee_store._shopee_get_return_reason({'reason': 'ITEM_DAMAGED'})
        self.assertEqual(reason_rec.id, reason_rec_2.id)

        # Test empty cases
        self.assertFalse(self.shopee_store._shopee_get_return_reason({}))
        self.assertFalse(self.shopee_store._shopee_get_return_reason({'reason': ''}))
        self.assertFalse(self.shopee_store._shopee_get_return_reason(None))

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_t07_idempotency_race(self, mock_get_return_detail):
        """T07: Duplicate webhooks / race recovery via savepoint."""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        product1 = self.env['product.product'].create({'name': 'P1', 'default_code': 'SKU1'})

        self._create_product_mapping(product1, 'item1-model1')

        origin_so = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [
                (0, 0, {'product_id': product1.id, 'product_uom_qty': 2, 'price_unit': 100}),
            ]
        })
        origin_so.action_confirm()
        origin_so.order_line.qty_delivered = 2
        self._create_order_mapping(origin_so, 'ORDER_RACE')

        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_RACE',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 250,
            'item': [
                {'item_id': 'item1', 'model_id': 'model1', 'amount': 1},
            ]
        }

        return_so_1 = self.shopee_store._shopee_process_return('RET_DUP_RACE')
        self.assertTrue(return_so_1)
        self.assertEqual(return_so_1.omni_shopee_return_sn, 'RET_DUP_RACE')

        # Now simulate the exact race:
        # sale.order.create throws IntegrityError during the second process.
        # We simulate the race where the first search misses, but create hits the unique constraint.
        with patch.object(self.env['sale.order'].__class__, 'search', side_effect=[
            self.env['sale.order'].browse(),  # 1st search: pretend it doesn't exist to enter creation block
            return_so_1,  # 2nd search: inside the except block to recover
        ]), mute_logger('odoo.sql_db'):
            return_so_2 = self.shopee_store._shopee_process_return('RET_DUP_RACE')

        self.assertEqual(return_so_1.id, return_so_2.id)

        # Verify exactly one exists
        so_count = self.env['sale.order'].search_count([('omni_shopee_return_sn', '=', 'RET_DUP_RACE')])
        self.assertEqual(so_count, 1)

        # P1.3: Concurrency race under REPEATABLE READ isolation
        # When create raises IntegrityError and in-transaction search returns empty (invisible in current snapshot),
        # it must call raise_transient_error which raises RetryableJobError in job context.
        with patch.object(self.env['sale.order'].__class__, 'create', side_effect=IntegrityError("duplicate key")):
            with patch.object(self.env['sale.order'].__class__, 'search', return_value=self.env['sale.order'].browse()):
                with self.assertRaises(RetryableJobError):
                    self._perform_job('_shopee_process_return', 'RET_RR_RACE')

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_t04_t05_t06_auto_confirm(self, mock_get_return_detail):
        """T04, T05, T06: Auto-confirm gate & REFUND_ONLY handling."""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        product = self.env['product.product'].create({'name': 'P1', 'type': 'consu'})

        warehouse = self.env['stock.warehouse'].search([('company_id', '=', self.env.company.id)], limit=1)
        if not warehouse:
            warehouse = self.env['stock.warehouse'].create({
                'name': 'Test WH', 'code': 'TWH', 'company_id': self.env.company.id,
            })
        warehouse.delivery_steps = 'ship_only'

        location = self.env['stock.location'].create({
            'name': 'Return Loc',
            'usage': 'internal',
            'location_id': warehouse.view_location_id.id
        })

        self.shopee_store.write({
            'shopee_auto_confirm_returns': True,
            'shopee_return_dest_location_id': location.id,
        })

        self._create_product_mapping(product, 'item1-model1')

        origin_so = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'warehouse_id': warehouse.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 2, 'price_unit': 100})]
        })
        origin_so.action_confirm()
        origin_so.order_line.qty_delivered = 2

        self._create_order_mapping(origin_so, 'ORDER_AC')

        # T04: Valid RETURN_AND_REFUND, delivered origin
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_AC',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]
        }

        return_so_t04 = self.shopee_store._shopee_process_return('RET_T04')
        self.assertEqual(return_so_t04.state, 'sale')
        self.assertTrue(return_so_t04.picking_ids)
        self.assertEqual(return_so_t04.picking_ids[0].location_dest_id, location)
        self.assertEqual(len(return_so_t04.picking_ids[0].move_ids), 1)
        self.assertEqual(return_so_t04.picking_ids[0].move_ids.product_uom_qty, 1)

        # Review Focus 2: Return destination location from ANOTHER warehouse is ignored
        other_warehouse = self.env['stock.warehouse'].create({
            'name': 'Other Warehouse',
            'code': 'OWH',
            'company_id': self.env.company.id,
        })
        other_location = self.env['stock.location'].create({
            'name': 'Other Return Loc',
            'usage': 'internal',
            'location_id': other_warehouse.view_location_id.id,
        })
        self.shopee_store.shopee_return_dest_location_id = other_location.id

        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_AC',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]
        }
        return_so_diff_wh = self.shopee_store._shopee_process_return('RET_DIFF_WH')
        self.assertEqual(return_so_diff_wh.state, 'sale')
        self.assertTrue(return_so_diff_wh.picking_ids)
        self.assertNotEqual(return_so_diff_wh.picking_ids[0].location_dest_id, other_location)
        self.assertEqual(return_so_diff_wh.picking_ids[0].location_dest_id, warehouse.lot_stock_id)

        # Restore destination location for subsequent tests
        self.shopee_store.shopee_return_dest_location_id = location.id

        # T05: REFUND_ONLY, auto-confirm ON
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_AC',
            'status': 'ACCEPTED',
            'return_solution': 'REFUND_ONLY',
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]
        }
        return_so_t05 = self.shopee_store._shopee_process_return('RET_T05')
        self.assertEqual(return_so_t05.state, 'draft')
        self.assertFalse(return_so_t05.picking_ids)
        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'), ('res_id', '=', return_so_t05.id),
        ])
        self.assertTrue(any('REFUND_ONLY' in a.note for a in activities if a.note))

        # T06: Valid RETURN_AND_REFUND, but origin NOT delivered
        origin_so.order_line.qty_delivered = 0
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_AC',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]
        }
        return_so_t06 = self.shopee_store._shopee_process_return('RET_T06')
        self.assertEqual(return_so_t06.state, 'draft')
        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', return_so_t06.id),
        ])
        self.assertTrue(any(
            'Kiểm tra số lượng trả thất bại' in a.note or 'Quantity validation' in a.note
            for a in activities if a.note
        ))

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_t13_t14_t16(self, mock_get_return_detail):
        """T13, T14, T16: Backfill draft, amount mismatch warning, solution normalizer."""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        product = self.env['product.product'].create({'name': 'P1', 'type': 'consu', 'list_price': 100})

        self.shopee_store.write({'shopee_auto_confirm_returns': True})

        self._create_product_mapping(product, 'item1-model1')

        origin_so = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})]
        })
        origin_so.action_confirm()
        origin_so.order_line.qty_delivered = 1

        self._create_order_mapping(origin_so, 'ORDER_123')

        # T13 & T16: status REFUND_PAID prevents auto-confirm, unknown solution normalized to REFUND_ONLY
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_123',
            'status': 'REFUND_PAID',
            'return_solution': 'SOMETHING_ELSE',
            'refund_amount': 100.0,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]
        }

        return_so = self.shopee_store._shopee_process_return('RET_T13')
        self.assertTrue(return_so)
        self.assertEqual(return_so.state, 'draft')
        self.assertEqual(return_so.omni_shopee_return_status, 'REFUND_PAID')
        self.assertEqual(return_so.omni_shopee_return_solution, 'REFUND_ONLY')

        # T14: update existing with mismatch amount
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_123',
            'status': 'CLOSED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 50.0,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]
        }

        existing = self.shopee_store._shopee_process_return('RET_T13')
        self.assertEqual(existing, return_so)
        self.assertEqual(existing.omni_shopee_return_status, 'CLOSED')
        self.assertEqual(existing.omni_shopee_refund_amount, 50.0)

        messages = self.env['mail.message'].search([
            ('model', '=', 'sale.order'),
            ('res_id', '=', existing.id),
            ('body', 'ilike', 'CẢNH BÁO LỆCH TIỀN HOÀN')
        ])
        self.assertTrue(messages, "Should have a mismatch warning message")

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_t10_t11_cancel(self, mock_get_return_detail):
        """T10, T11: Cancel returns depending on picking state."""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        product = self.env['product.product'].create({'name': 'P1', 'type': 'consu'})

        self.shopee_store.write({'shopee_auto_confirm_returns': True})

        self._create_product_mapping(product, 'item1-model1')

        # Origin SO
        origin_so = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})]
        })
        origin_so.action_confirm()
        origin_so.order_line.qty_delivered = 1

        self._create_order_mapping(origin_so, 'ORDER_123')

        # Process an ACCEPTED return to create Return SO
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_123',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 100.0,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]
        }
        return_so = self.shopee_store._shopee_process_return('RET_T10')
        self.assertEqual(return_so.state, 'sale')
        self.assertTrue(return_so.picking_ids)

        # T10: Open picking, receiving CANCELLED
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_123',
            'status': 'CANCELLED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 100.0,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]
        }
        self.shopee_store._shopee_process_return('RET_T10')
        self.assertEqual(return_so.state, 'cancel')
        self.assertEqual(return_so.omni_shopee_return_status, 'CANCELLED')

        messages = self.env['mail.message'].search([
            ('model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('body', 'ilike', 'Đơn trả hàng và Phiếu nhập kho đã được tự động HỦY')
        ])
        self.assertTrue(messages, "Should have logged cancel message")

        # Process another return for T11
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_123',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 100.0,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]
        }
        return_so_t11 = self.shopee_store._shopee_process_return('RET_T11')
        self.assertEqual(return_so_t11.state, 'sale')
        self.assertTrue(return_so_t11.picking_ids)

        # T11: Picking is done
        for move in return_so_t11.picking_ids.move_ids:
            move.quantity = 1
            move.picked = True
        return_so_t11.picking_ids.button_validate()
        self.assertEqual(return_so_t11.picking_ids[0].state, 'done')

        # Receive CANCELLED
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_123',
            'status': 'CANCELLED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 100.0,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]
        }
        self.shopee_store._shopee_process_return('RET_T11')
        self.assertEqual(return_so_t11.state, 'sale', "Should not be cancelled since picking is done")
        self.assertEqual(return_so_t11.omni_shopee_return_status, 'CANCELLED')

        messages_t11 = self.env['mail.message'].search([
            ('model', '=', 'sale.order'),
            ('res_id', '=', return_so_t11.id),
            ('body', 'ilike', '%CẢNH BÁO TỪ SHOPEE%')
        ])
        self.assertTrue(messages_t11, "Should have logged blocked message")

        # Second dispatch of CANCELLED shouldn't duplicate activity
        activities_before = self.env['mail.activity'].search_count([
            ('res_model', '=', 'sale.order'), ('res_id', '=', return_so_t11.id)
        ])
        self.shopee_store._shopee_process_return('RET_T11')
        activities_after = self.env['mail.activity'].search_count([
            ('res_model', '=', 'sale.order'), ('res_id', '=', return_so_t11.id)
        ])
        self.assertEqual(activities_before, activities_after, "Repeated push shouldn't create duplicate activity")

    def test_t13_views_loading(self):
        """T13: Views load cleanly and contain expected fields."""
        # Check sale.integration view
        integration_view = self.env.ref('omni_shopee_return.view_omni_store_form_shopee_return')
        self.assertTrue(integration_view)
        res_integration = self.env['omni.store'].get_views([(integration_view.id, 'form')])
        form_arch = res_integration['views']['form']['arch']
        self.assertIn('shopee_auto_confirm_returns', form_arch)
        self.assertIn('shopee_return_dest_location_id', form_arch)

        # Check sale.order form and search views
        order_form_view = self.env.ref('omni_shopee_return.view_order_form_inherit_shopee_return')
        order_search_view = self.env.ref('omni_shopee_return.view_sales_order_filter_inherit_shopee_return')
        self.assertTrue(order_form_view)
        self.assertTrue(order_search_view)
        res_order = self.env['sale.order'].get_views([
            (order_form_view.id, 'form'),
            (order_search_view.id, 'search'),
        ])
        order_form_arch = res_order['views']['form']['arch']
        order_search_arch = res_order['views']['search']['arch']
        self.assertIn('omni_shopee_return_sn', order_form_arch)
        self.assertIn('omni_shopee_return_solution', order_form_arch)
        self.assertIn('omni_shopee_return_status', order_form_arch)
        self.assertIn('omni_shopee_refund_amount', order_form_arch)
        self.assertIn('omni_shopee_return_dest_location_id', order_form_arch)
        self.assertIn('omni_shopee_return_sn', order_search_arch)

        # Check default view combined architectures
        default_order_views = self.env['sale.order'].get_views([(False, 'form'), (False, 'search')])
        self.assertIn('omni_shopee_return_sn', default_order_views['views']['form']['arch'])
        self.assertIn('omni_shopee_return_sn', default_order_views['views']['search']['arch'])

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_unmatched_items_deduplication(self, mock_get_return_detail):
        """P1.2: Unmatched return deduplicates chatter message and activity on origin order."""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        product = self.env['product.product'].create({'name': 'P1', 'default_code': 'SKU1'})
        origin_so = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        origin_so.action_confirm()
        self._create_order_mapping(origin_so, 'ORDER_UNMATCHED')

        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_UNMATCHED',
            'status': 'ACCEPTED',
            'item': [{'item_id': 'unknown_item', 'model_id': 0, 'amount': 1}],
        }

        # 1st run
        res1 = self.shopee_store._shopee_process_return('RET_UNMATCHED_DEDUPE')
        self.assertFalse(res1)
        summary = "Shopee Hủy/Trả Chưa Khớp: RET_UNMATCHED_DEDUPE"
        act_count_1 = self.env['mail.activity'].search_count([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', origin_so.id),
            ('summary', '=', summary),
        ])
        msg_count_1 = self.env['mail.message'].search_count([
            ('model', '=', 'sale.order'),
            ('res_id', '=', origin_so.id),
            ('body', 'ilike', '%RET_UNMATCHED_DEDUPE%'),
        ])
        self.assertEqual(act_count_1, 1)
        self.assertEqual(msg_count_1, 1)

        # 2nd run (hourly cron sync)
        res2 = self.shopee_store._shopee_process_return('RET_UNMATCHED_DEDUPE')
        self.assertFalse(res2)
        act_count_2 = self.env['mail.activity'].search_count([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', origin_so.id),
            ('summary', '=', summary),
        ])
        msg_count_2 = self.env['mail.message'].search_count([
            ('model', '=', 'sale.order'),
            ('res_id', '=', origin_so.id),
            ('body', 'ilike', '%RET_UNMATCHED_DEDUPE%'),
        ])
        self.assertEqual(act_count_2, 1, "Activity should not be duplicated")
        self.assertEqual(msg_count_2, 1, "Chatter warning should not be duplicated")

        # 3rd run: user marks the activity as Done (which archives it in Odoo 19: active=False)
        act = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', origin_so.id),
            ('summary', '=', summary),
        ], limit=1)
        act.action_done()
        self.assertFalse(act.active, "Activity should be archived after action_done()")

        # Next hourly cron run: must NOT create new activity or chatter message
        res3 = self.shopee_store._shopee_process_return('RET_UNMATCHED_DEDUPE')
        self.assertFalse(res3)
        act_count_3 = self.env['mail.activity'].with_context(active_test=False).search_count([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', origin_so.id),
            ('summary', '=', summary),
        ])
        warning_msg_count = self.env['mail.message'].search_count([
            ('model', '=', 'sale.order'),
            ('res_id', '=', origin_so.id),
            ('body', 'ilike', '%CẢNH BÁO TỪ SHOPEE%'),
        ])
        self.assertEqual(act_count_3, 1, "Activity should still be exactly 1 (archived) and not re-created")
        self.assertEqual(warning_msg_count, 1, "Chatter warning should not be re-posted after activity is done")

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_refund_amount_string_and_mismatch(self, mock_get_return_detail):
        """P1.4 & P2: String refund_amount normalization and mismatch check deduplication."""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        product = self.env['product.product'].create({'name': 'P1', 'type': 'consu'})
        self._create_product_mapping(product, 'item1-model1')

        origin_so = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        origin_so.action_confirm()
        origin_so.order_line.qty_delivered = 1
        self._create_order_mapping(origin_so, 'ORDER_STR_REFUND')

        # Test string refund_amount: '250.00'
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_STR_REFUND',
            'status': 'REFUND_PAID',
            'return_solution': 'REFUND_ONLY',
            'refund_amount': '250.00',
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}],
        }
        return_so = self.shopee_store._shopee_process_return('RET_STR_REFUND')
        self.assertTrue(return_so)
        self.assertEqual(return_so.omni_shopee_refund_amount, 250.0)

        # Verify mismatch warning was posted because 100 != 250.0
        mismatch_msgs = self.env['mail.message'].search([
            ('model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('body', 'ilike', '%CẢNH BÁO LỆCH TIỀN HOÀN%'),
        ])
        self.assertEqual(len(mismatch_msgs), 1)

        # Re-run: ensure warning is not duplicated for the same amount
        self.shopee_store._shopee_process_return('RET_STR_REFUND')
        mismatch_msgs_after = self.env['mail.message'].search([
            ('model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('body', 'ilike', '%CẢNH BÁO LỆCH TIỀN HOÀN%'),
        ])
        self.assertEqual(len(mismatch_msgs_after), 1)

        # Test unparseable refund amount returns None and does not overwrite existing amount
        self.assertIsNone(self.shopee_store._shopee_normalize_refund_amount('invalid_val'))
        mock_get_return_detail.return_value['refund_amount'] = 'invalid_val'
        self.shopee_store._shopee_process_return('RET_STR_REFUND')
        self.assertEqual(
            return_so.omni_shopee_refund_amount, 250.0, "Existing refund amount should not be overwritten with 0",
        )

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_draft_activity_when_auto_confirm_disabled(self, mock_get_return_detail):
        """P1.5: Draft return has activity scheduled when auto-confirm is OFF and items match."""
        self.shopee_store.shopee_auto_confirm_returns = False
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        product = self.env['product.product'].create({'name': 'P1', 'type': 'consu'})
        self._create_product_mapping(product, 'item1-model1')

        origin_so = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        origin_so.action_confirm()
        origin_so.order_line.qty_delivered = 1
        self._create_order_mapping(origin_so, 'ORDER_DRAFT_ACT')

        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_DRAFT_ACT',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 100.0,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}],
        }
        return_so = self.shopee_store._shopee_process_return('RET_DRAFT_ACT')
        self.assertTrue(return_so)
        self.assertEqual(return_so.state, 'draft')

        summary = "Xử Lý Đơn Trả Hàng Shopee: RET_DRAFT_ACT"
        activity = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('summary', '=', summary),
        ])
        self.assertTrue(activity, "Activity should be scheduled on return SO when left in draft")
        self.assertIn("Tự động xác nhận đơn trả hàng đang tắt", activity.note)

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_auto_confirm_savepoint_exception(self, mock_get_return_detail):
        """P1.6: action_confirm error caught in savepoint, SO kept in draft, activity scheduled."""
        self.shopee_store.shopee_auto_confirm_returns = True
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        product = self.env['product.product'].create({'name': 'P1', 'type': 'consu'})
        self._create_product_mapping(product, 'item1-model1')

        origin_so = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        origin_so.action_confirm()
        origin_so.order_line.qty_delivered = 1
        self._create_order_mapping(origin_so, 'ORDER_CONFIRM_FAIL')

        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_CONFIRM_FAIL',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 100.0,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}],
        }

        with patch.object(
            self.env['sale.order'].__class__,
            'action_confirm',
            side_effect=UserError("Inventory reservation error")
        ):
            return_so = self.shopee_store._shopee_process_return('RET_CONFIRM_FAIL')

        self.assertTrue(return_so)
        self.assertEqual(return_so.state, 'draft')
        summary = "Lỗi Xác Nhận Đơn Trả Hàng Shopee: RET_CONFIRM_FAIL"
        activity = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('summary', '=', summary),
        ])
        self.assertTrue(activity, "Activity should be scheduled for failed confirmation")
        self.assertIn("Inventory reservation error", activity.note)

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_refund_paid_confirmation_once(self, mock_get_return_detail):
        """P2 / Review Focus 4: Refund confirmation message posted only once across REFUND_PAID and CLOSED."""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        product = self.env['product.product'].create({'name': 'P1', 'type': 'consu'})
        self._create_product_mapping(product, 'item1-model1')

        origin_so = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        origin_so.action_confirm()
        origin_so.order_line.qty_delivered = 1
        self._create_order_mapping(origin_so, 'ORDER_REFUND_ONCE')

        # 1. Initial creation with PROCESSING
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_REFUND_ONCE',
            'status': 'PROCESSING',
            'return_solution': 'REFUND_ONLY',
            'refund_amount': 100.0,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}],
        }
        return_so = self.shopee_store._shopee_process_return('RET_REFUND_ONCE')
        self.assertEqual(return_so.omni_shopee_return_status, 'PROCESSING')

        # 2. Transition to REFUND_PAID -> Should post confirmation
        mock_get_return_detail.return_value['status'] = 'REFUND_PAID'
        self.shopee_store._shopee_process_return('RET_REFUND_ONCE')
        self.assertEqual(return_so.omni_shopee_return_status, 'REFUND_PAID')

        confirm_msgs = self.env['mail.message'].search([
            ('model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('body', 'ilike', '%Shopee đã xác nhận hoàn tiền%'),
        ])
        self.assertEqual(len(confirm_msgs), 1)

        # 3. Transition to CLOSED -> Should NOT post confirmation again
        mock_get_return_detail.return_value['status'] = 'CLOSED'
        self.shopee_store._shopee_process_return('RET_REFUND_ONCE')
        self.assertEqual(return_so.omni_shopee_return_status, 'CLOSED')

        confirm_msgs_after = self.env['mail.message'].search([
            ('model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('body', 'ilike', '%Shopee đã xác nhận hoàn tiền%'),
        ])
        self.assertEqual(len(confirm_msgs_after), 1, "Confirmation should not be posted twice")

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_no_mismatch_warning_before_refund_is_final(self, mock_detail):
        """F10: ACCEPTED returns often carry refund_amount=0 until Shopee settles."""
        origin = self._make_delivered_origin('ORDER_F10')
        mock_detail.return_value = {
            'order_sn': 'ORDER_F10', 'status': 'ACCEPTED', 'return_solution': 1,
            'refund_amount': 0, 'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]}
        return_so = self.shopee_store._shopee_process_return('RET_F10')
        self.assertFalse(self.env['mail.message'].search_count([
            ('model', '=', 'sale.order'), ('res_id', '=', return_so.id),
            ('body', 'ilike', '%LỆCH TIỀN HOÀN%')]))
        mock_detail.return_value = dict(mock_detail.return_value, status='REFUND_PAID', refund_amount=25)
        self.shopee_store._shopee_process_return('RET_F10')
        self.assertEqual(self.env['mail.message'].search_count([
            ('model', '=', 'sale.order'), ('res_id', '=', return_so.id),
            ('body', 'ilike', '%LỆCH TIỀN HOÀN%')]), 1)
        self.assertTrue(origin)

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_mismatch_dedupe_is_exact_per_amount(self, mock_detail):
        """F10: a 125 warning must not hide a later 25 warning."""
        self._make_delivered_origin('ORDER_DEDUPE')
        base = {'order_sn': 'ORDER_DEDUPE', 'status': 'REFUND_PAID', 'return_solution': 1,
                'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]}
        mock_detail.return_value = dict(base, refund_amount=125)
        return_so = self.shopee_store._shopee_process_return('RET_DEDUPE')
        mock_detail.return_value = dict(base, refund_amount=25)
        self.shopee_store._shopee_process_return('RET_DEDUPE')
        self.assertEqual(self.env['mail.message'].search_count([
            ('model', '=', 'sale.order'), ('res_id', '=', return_so.id),
            ('body', 'ilike', '%LỆCH TIỀN HOÀN%')]), 2)

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_return_chatter_html_is_not_escaped(self, mock_detail):
        """F9 (bridge)."""
        self._make_delivered_origin('ORDER_HTML')
        mock_detail.return_value = {
            'order_sn': 'ORDER_HTML', 'status': 'ACCEPTED', 'return_solution': 0, 'refund_amount': 100,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]}
        return_so = self.shopee_store._shopee_process_return('RET_HTML')
        bodies = ' '.join(return_so.message_ids.mapped('body')) + ' '.join(
            return_so.omni_return_origin_id.message_ids.mapped('body'))
        self.assertNotIn('&lt;code&gt;', bodies)
        self.assertNotIn('&lt;br', bodies)
        self.assertNotIn('&lt;a ', bodies)

    def _make_two_lines_delivered_origin(self, ordersn):
        partner = self.env['res.partner'].create({'name': f'Buyer {ordersn}'})
        product = self.env['product.product'].search([('default_code', '=', 'SKU-F10')], limit=1) \
            or self.env['product.product'].create({'name': 'P F10', 'type': 'consu', 'default_code': 'SKU-F10'})
        if not product._omni_to_external(self.shopee_store):
            self._create_product_mapping(product, 'item1-model1')
        origin = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [
                (0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 90000, 'sequence': 10}),
                (0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100000, 'sequence': 20}),
            ],
        })
        origin.action_confirm()
        for line in origin.order_line:
            line.qty_delivered = 1
        self._create_order_mapping(origin, ordersn)
        lines = origin.order_line.sorted(key=lambda line: (line.sequence, line.id))
        return origin, lines[0], lines[1]

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_same_product_on_two_lines_is_spread_over_both(self, mock_detail):
        origin, line1, line2 = self._make_two_lines_delivered_origin('ORDER_SPREAD_2L')
        mock_detail.return_value = {
            'order_sn': 'ORDER_SPREAD_2L',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 190000,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 2}],
        }
        return_so = self.shopee_store._shopee_process_return('RET_SPREAD_2L')
        self.assertTrue(return_so)
        product_lines = return_so.order_line.filtered(lambda line: not line.display_type)
        self.assertEqual(
            sorted((line.omni_origin_line_id.id, line.product_uom_qty) for line in product_lines),
            sorted([(line1.id, -1), (line2.id, -1)]),
        )

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_a_second_return_request_takes_the_line_the_first_left(self, mock_detail):
        origin, line1, line2 = self._make_two_lines_delivered_origin('ORDER_SPREAD_R1_R2')
        self.shopee_store.shopee_auto_confirm_returns = True
        mock_detail.return_value = {
            'order_sn': 'ORDER_SPREAD_R1_R2',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 90000,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}],
        }
        r1 = self.shopee_store._shopee_process_return('RET_SPREAD_R1')
        self.assertTrue(r1)
        self.assertEqual(r1.state, 'sale')
        r1_lines = r1.order_line.filtered(lambda line: not line.display_type)
        self.assertEqual(r1_lines.omni_origin_line_id, line1)
        self.assertEqual(r1_lines.product_uom_qty, -1)

        mock_detail.return_value = {
            'order_sn': 'ORDER_SPREAD_R1_R2',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 100000,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}],
        }
        r2 = self.shopee_store._shopee_process_return('RET_SPREAD_R2')
        self.assertTrue(r2)
        r2_lines = r2.order_line.filtered(lambda line: not line.display_type)
        self.assertEqual(r2_lines.omni_origin_line_id, line2)
        self.assertEqual(r2_lines.product_uom_qty, -1)
        self.assertEqual(r2.state, 'sale')

    def test_a_parallel_new_reason_retries_the_job(self):
        with patch.object(
            type(self.env['omni.return.reason']),
            'create',
            side_effect=psycopg2.errors.UniqueViolation('unique key violation'),
        ):
            with self.assertRaises(RetryableJobError):
                self._perform_job('_shopee_get_return_reason', {'reason': 'PARALLEL_REASON'})

    def _return_so(self, status):
        partner = self.env['res.partner'].create({'name': 'Return buyer'})
        return self._create_order({
            'partner_id': partner.id, 'omni_store_id': self.shopee_store.id,
            'omni_shopee_return_status': status})

    def test_refund_paid_is_remembered_after_closed(self):
        return_so = self._return_so('REFUND_PAID')
        self.assertTrue(return_so.omni_shopee_refund_paid)
        return_so.omni_shopee_return_status = 'CLOSED'
        self.assertTrue(return_so.omni_shopee_refund_paid)

    def test_closed_without_refund_paid_is_not_flagged(self):
        return_so = self._return_so('ACCEPTED')
        return_so.omni_shopee_return_status = 'CLOSED'
        self.assertFalse(return_so.omni_shopee_refund_paid)

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_closed_chatter_does_not_claim_a_refund(self, mock_get_return_detail):
        origin = self._make_delivered_origin('ORDER_CLOSED_NOREFUND')
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_CLOSED_NOREFUND', 'status': 'ACCEPTED', 'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 100.0, 'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]}
        return_so = self.shopee_store._shopee_process_return('RET_CLOSED_NOREFUND')
        mock_get_return_detail.return_value['status'] = 'CLOSED'
        self.shopee_store._shopee_process_return('RET_CLOSED_NOREFUND')
        self.assertEqual(return_so.omni_shopee_return_status, 'CLOSED')
        messages = self.env['mail.message']

        def count(text):
            return messages.search_count([
                ('model', '=', 'sale.order'), ('res_id', '=', return_so.id), ('body', 'ilike', text)])
        self.assertEqual(count('%Shopee đã xác nhận hoàn tiền%'), 0)
        self.assertEqual(count('%Shopee đã đóng yêu cầu hoàn%'), 1)
        self.assertTrue(origin)
