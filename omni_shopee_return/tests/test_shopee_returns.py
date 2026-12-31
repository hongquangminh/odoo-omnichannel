# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods,invalid-name
# pylint: disable=missing-function-docstring,too-many-locals,unused-variable,duplicate-code
# pylint: disable=too-many-lines,import-error,no-name-in-module,too-many-statements
"""Processing tests ported from XEDAP R/tests/test_shopee_returns.py at 7c945c2."""
import ast
from contextlib import ExitStack
from unittest.mock import Mock, patch

import psycopg2.errors
from psycopg2 import IntegrityError
from werkzeug.wrappers import Request

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests import tagged
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger

from odoo.addons.queue_job.job import Job
from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module

from odoo.addons.omni_shopee.controllers.webhook import ShopeeWebhook
from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeAuthError
from odoo.addons.omni_shopee.tests.ship_cutoff_common import B5_CUTOFF_UTC

from ..models.omni_store_return import SHOPEE_RETURN_ORIGIN_MAX_WAITS
from .common import ShopeeReturnCase

RETURN_MODULE = 'odoo.addons.omni_shopee_return.models.omni_store_return'


@tagged("post_install", "-at_install")
class TestShopeeReturns(ShopeeReturnCase):
    """Keep the source assertions while using slice 1 mapping and real OCA jobs."""

    def _escrow_repair_origin(self):
        self.receive(1, 60)
        order, _invoice = self.make_origin([(100, 1)], invoice=False)
        fee_product = self.env['product.product'].create({'name': 'Test fee', 'type': 'service', 'taxes_id': []})
        carrier = self.env['delivery.carrier'].create({
            'name': 'Test carrier', 'delivery_type': 'fixed', 'product_id': fee_product.id,
        })
        order.write({
            'locked': False, 'omni_external_ref': 'ESCROW-RETURN-ORIGIN',
            'omni_tax_review_needed': True, 'omni_tax_review_reason': 'unknown',
            'order_line': [Command.create({
                'product_id': fee_product.id, 'price_unit': -30, 'omni_tax_alloc_type': 'price_difference',
            })],
        })
        order.set_delivery_line(carrier, 20)
        self._create_order_mapping(order, order.omni_external_ref)
        self.env['omni.input.record'].create({
            'name': order.omni_external_ref, 'store_id': self.shopee_store.id, 'order_id': order.id,
            'raw_data': {
                'order_sn': order.omni_external_ref, 'order_status': 'COMPLETED',
                'currency': order.currency_id.name, 'total_amount': 100,
                'order_income': {'buyer_paid_shipping_fee': 0, 'voucher_from_seller': 0},
                'buyer_payment_info': {'shipping_fee': 0},
            },
        })
        return order

    def test_escrow_repair_skips_origin_with_refund_paid_return(self):
        order = self._escrow_repair_origin()
        self._create_product_mapping(self.product, '123-0')
        returned = self.shopee_store._shopee_process_return('TEST-REFUND-PAID', detail={
            'return_sn': 'TEST-REFUND-PAID', 'order_sn': order.omni_external_ref,
            'status': 'REFUND_PAID', 'refund_amount': 100,
            'item': [{'item_id': 123, 'model_id': 0, 'amount': 1}],
        })
        self.assertEqual(returned.omni_return_origin_id, order)
        self.assertEqual(returned.omni_shopee_return_status, 'REFUND_PAID')
        self._assert_escrow_repair_returned(order)
        self._assert_escrow_repair_returned(returned)
        returned._action_cancel()
        self.assertEqual(returned.state, 'cancel')
        self._assert_escrow_repair_returned(order)

    def test_escrow_repair_skips_known_return_without_return_order(self):
        order = self._escrow_repair_origin()
        self.shopee_store._shopee_match_return_items('TEST-UNMATCHED', order, [])
        self._assert_escrow_repair_returned(order)
        order.activity_ids.filtered(lambda act: act.omni_alert_key == 'shopee_return_mismatch:TEST-UNMATCHED').unlink()
        self.env['omni.shopee.order.skipped.return']._shopee_remember(
            self.shopee_store, order.omni_external_ref, 'TEST-PENDING-RETURN',
        )
        self._assert_escrow_repair_returned(order)

    def test_escrow_repair_skips_completed_mismatch_activity(self):
        order = self._escrow_repair_origin()
        self.shopee_store._shopee_match_return_items('TEST-DONE-MISMATCH', order, [])
        activity = order.activity_ids.filtered_domain([
            ('omni_alert_key', '=', 'shopee_return_mismatch:TEST-DONE-MISMATCH'),
        ])
        self.assertTrue(activity)
        activity.action_done()
        self.assertFalse(activity.active)
        self._assert_escrow_repair_returned(order)

    def test_escrow_repair_ignores_pending_return_in_other_store(self):
        order = self._escrow_repair_origin()
        other = self.shopee_store.copy({'name': 'Test other Shopee shop', 'shopee_shop_id': '912345'})
        self.env['omni.shopee.order.skipped.return']._shopee_remember(
            other, order.omni_external_ref, 'TEST-OTHER-SHOP-RETURN',
        )
        self.assertEqual(order._shopee_repair_escrow()['counts'], {'preview': 1})

    def _assert_escrow_repair_returned(self, order):
        lines = order.order_line.read(['price_unit', 'product_uom_qty', 'tax_ids'])
        amounts = order._shopee_escrow_amounts()
        self.assertEqual(order._shopee_repair_escrow(apply=True)['counts'], {'returned': 1})
        self.assertCountEqual(order.order_line.read(['price_unit', 'product_uom_qty', 'tax_ids']), lines)
        self.assertEqual(order._shopee_escrow_amounts(), amounts)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cron_operator = new_test_user(
            cls.env, login='sr_cron_operator',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman,account.group_account_user',
            company_id=cls.company.id, company_ids=[(6, 0, cls.company.ids)])

    def test_returns_cron_blocks_superuser_before_any_work(self):
        """Hourly/daily passes stop for uid=1 and elevated operators before search or enqueue."""
        model = self.env['omni.store'].with_user(self.cron_operator)
        logger = 'odoo.addons.omni_core.models.omni_store'
        before = self.env['queue.job'].search([])
        for hours in (3, 168):
            for elevated in (model.with_user(1), model.with_env(model.env(su=True))):
                with self.subTest(hours=hours, uid=elevated.env.uid):
                    self.assertTrue(elevated.env.su)
                    with ExitStack() as stack:
                        blocked = [stack.enter_context(patch.object(type(model), method, autospec=True))
                                   for method in ('search', 'write', 'with_delay')]
                        api_call = stack.enter_context(patch(
                            'odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_list', autospec=True))
                        with self.assertLogs(logger, level='ERROR') as captured:
                            self.assertIs(elevated._cron_shopee_sync_returns(hours_back=hours), False)
                        for operation in blocked + [api_call]:
                            operation.assert_not_called()
                    self.assertEqual(len(captured.records), 1)
                    message = captured.records[0].getMessage()
                    for hint in ('omni_shopee_return.ir_cron_shopee_sync_returns',
                                 'omni_shopee_return.ir_cron_shopee_sync_returns_daily', 'user_id',
                                 'omni_core.group_omni_user', 'sales_team.group_sale_salesman',
                                 'account.group_account_user'):
                        self.assertIn(hint, message)
                    self.assertEqual(self.env['queue.job'].search([]), before)

    def test_returns_cron_operator_enqueues_unprivileged_jobs(self):
        """Both schedules still enqueue return processing as the ordinary three-group user."""
        model = self.env['omni.store'].with_user(self.cron_operator)
        self.assertFalse(model.env.su)
        for hours in (3, 168):
            with self.subTest(hours=hours), patch(
                    'odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_list',
                    return_value=([{'return_sn': f'ORDINARY-{hours}'}], False)), \
                 self.assertNoLogs('odoo.addons.omni_core.models.omni_store', level='ERROR'):
                model._cron_shopee_sync_returns(hours_back=hours)
            jobs = self.env['queue.job'].search([
                ('identity_key', '=', f'shopee_return:{self.shopee_store.id}:ORDINARY-{hours}')])
            self.assertEqual(len(jobs), 1)
            job = Job.load(self.env, jobs.uuid)
            self.assertEqual((job.recordset.env.uid, job.recordset.env.su), (self.cron_operator.id, False))

    def test_returns_cron_transient_isolates_shop_and_keeps_other_jobs(self):
        """Jobs from the successful shops survive; the failed shop's partial batch rolls back."""
        stores = self.shopee_store
        for suffix in ('failing', 'after'):
            stores |= self.shopee_store.copy({'name': suffix, 'shopee_shop_id': 'task12-' + suffix})

        def sync(store, hours_back):
            self.assertEqual(hours_back, 3)
            store.with_delay(identity_key=f'task12-return:{store.id}', channel='root.shopee'
                             )._shopee_process_return(return_sn='TASK12')
            if store.id == stores[1].id:
                raise RetryableJobError('private API details must not be logged')

        with patch.object(type(stores), 'search', return_value=stores.with_user(self.cron_operator)), \
             patch.object(type(stores), '_shopee_sync_returns', autospec=True, side_effect=sync), \
             self.assertLogs('odoo.addons.omni_shopee_return.models.omni_store_return', level='WARNING') as logged:
            self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_sync_returns(hours_back=3)
        self.assertEqual(len(logged.records), 1)
        self.assertNotIn('private API details', logged.output[0])
        jobs = self.env['queue.job'].search([('identity_key', '=like', 'task12-return:%')])
        self.assertEqual(set(jobs.mapped('identity_key')),
                         {f'task12-return:{stores[0].id}', f'task12-return:{stores[2].id}'})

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
                    'return_sn': 'RETURN-' + code,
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
            'return_sn': 'RETURN-PARTIAL',
            'order_sn': 'PARTIAL', 'status': 'ACCEPTED', 'return_solution': 'RETURN_AND_REFUND',
            'item': [{'item_id': 'partial', 'model_id': 0, 'amount': 2}],
        })
        self.assertEqual(returned.state, 'draft')
        self.assertEqual(returned.order_line.product_uom_qty, -2)
        self.assertFalse(returned.omni_store_id)
        self.assertFalse(returned.picking_ids)
        self.assertTrue(any('Return quantity validation failed' in (activity.note or '')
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
            'omni_shopee_refund_amount': 150.0,
            'omni_shopee_return_dest_location_id': location.id,
        })
        order._shopee_set_return_status('COMPLETED')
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

    def test_safe_cancel_return_with_posted_credit_note_warns_about_credit_note(self):
        """A cancelled return with a posted credit note (goods not received) only warns about the credit note."""
        origin, _invoice = self.make_origin([(100, 1)], deliver=True, invoice=False)
        return_so = self.make_return(origin, {origin.order_line[0]: 1}, confirm=True)
        return_line = return_so.order_line[0]
        credit_note = self.env['account.move'].create({
            'move_type': 'out_refund',
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'journal_id': self.sale_journal.id,
            'invoice_date': fields.Date.today(),
            'invoice_line_ids': [Command.create({
                'product_id': self.product.id,
                'quantity': 1,
                'price_unit': 100,
                'tax_ids': [Command.clear()],
                'sale_line_ids': [Command.link(return_line.id)],
            })],
        })
        credit_note.action_post()
        self.assertEqual(credit_note.state, 'posted')
        self.assertIn(credit_note, return_so.invoice_ids)

        self.assertEqual(self.shopee_store._shopee_safe_cancel(return_so, 'RET-POSTED-CN'), 'blocked_invoice')
        self.assertEqual(return_so.state, 'sale')
        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('omni_alert_key', '=', 'shopee_order_cancellation'),
        ])
        self.assertEqual(len(activities), 1)
        self.assertIn('credit note is already posted', activities.note)
        self.assertNotIn('already received the goods', activities.note)
        chatter = ' '.join(message.body or '' for message in return_so.message_ids)
        self.assertIn('credit note is already POSTED', chatter)
        self.assertNotIn('return receipt is already DONE', chatter)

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
    @mute_logger('odoo.addons.omni_shopee_return.models.sale_order_line_return')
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
            'Return quantity validation failed' in a.note or 'Quantity validation' in a.note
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
        self.assertTrue(return_so.omni_shopee_refund_paid)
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
            ('body', 'ilike', 'REFUND AMOUNT MISMATCH WARNING')
        ])
        self.assertTrue(messages, "Should have a mismatch warning message")

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    @mute_logger('odoo.addons.omni_shopee_return.models.sale_order_line_return')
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
            ('body', 'ilike', 'The return order and receipt have been automatically CANCELLED')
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
            ('body', 'ilike', '%WARNING FROM SHOPEE%')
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

    def test_unmatched_return_notices_survive_language_change_per_return(self):
        self.env['res.lang']._activate_lang('vi_VN')
        origin = self._create_order({'partner_id': self.env.user.partner_id.id,
                                     'omni_store_id': self.shopee_store.id})
        self._create_order_mapping(origin, 'STABLE-ORIGIN')
        detail = {'return_sn': 'RET-A', 'order_sn': 'STABLE-ORIGIN', 'status': 'ACCEPTED',
                  'item': [{'item_id': 'unknown', 'amount': 1}]}
        self.shopee_store.with_context(lang='vi_VN')._shopee_process_return('RET-A', detail=detail)
        activity = origin.activity_ids
        self.assertEqual(len(activity), 1)
        activity.summary = 'Changed translation of mismatch'
        self.env['res.lang'].with_context(lang='en_US').search([('code', '=', 'vi_VN')]).active = False
        self.shopee_store.with_context(lang='en_US')._shopee_process_return('RET-A', detail=detail)
        self.assertEqual(origin.activity_ids, activity)
        self.shopee_store.with_context(lang='en_US')._shopee_process_return(
            'RET-B', detail=dict(detail, return_sn='RET-B'))
        self.assertEqual(len(origin.activity_ids), 2)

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
        summary = "Shopee Cancellation/Return Mismatch: RET_UNMATCHED_DEDUPE"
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
            ('body', 'ilike', '%WARNING FROM SHOPEE%'),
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

        self.assertEqual(return_so.omni_shopee_paid_amount, 250.0)

        # Verify mismatch warning was posted because 100 != 250.0
        mismatch_msgs = self.env['mail.message'].search([
            ('model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('body', 'ilike', '%REFUND AMOUNT MISMATCH WARNING%'),
        ])
        self.assertEqual(len(mismatch_msgs), 1)

        # Re-run: ensure warning is not duplicated for the same amount
        self.shopee_store._shopee_process_return('RET_STR_REFUND')
        mismatch_msgs_after = self.env['mail.message'].search([
            ('model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('body', 'ilike', '%REFUND AMOUNT MISMATCH WARNING%'),
        ])
        self.assertEqual(len(mismatch_msgs_after), 1)

        # Test unparseable refund amount returns None and does not overwrite existing amount
        for amount in ('invalid_val', 'NaN', '-Infinity', True, False, 10 ** 400):
            with self.subTest(amount=amount):
                self.assertIsNone(self.shopee_store._shopee_normalize_refund_amount(amount))
        self.assertEqual(self.shopee_store._shopee_normalize_refund_amount(0), 0.0)
        mock_get_return_detail.return_value['refund_amount'] = 'invalid_val'
        self.shopee_store._shopee_process_return('RET_STR_REFUND')
        self.assertFalse(return_so.omni_shopee_paid_amount)
        self.assertEqual(
            return_so.omni_shopee_refund_amount, 250.0, "Existing refund amount should not be overwritten with 0",
        )
        self.assertFalse(return_so.omni_shopee_refund_amount_missing)

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_create_return_distinguishes_missing_refund_from_zero(self, mock_get_return_detail):
        """Missing refund_amount on create flags the return instead of pretending Shopee refunded 0."""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        product = self.env['product.product'].create({'name': 'P1', 'type': 'consu'})
        self._create_product_mapping(product, 'item-missing-1')

        origin_missing = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        origin_missing.action_confirm()
        origin_missing.order_line.qty_delivered = 1
        self._create_order_mapping(origin_missing, 'ORDER_MISSING_REFUND')

        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_MISSING_REFUND',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': None,
            'item': [{'item_id': 'item-missing', 'model_id': '1', 'amount': 1}],
        }
        return_missing = self.shopee_store._shopee_process_return('RET_MISSING_REFUND')
        self.assertTrue(return_missing.omni_shopee_refund_amount_missing)
        self.assertEqual(return_missing.omni_shopee_refund_amount, 0.0)
        chatter_missing = ' '.join(return_missing.message_ids.mapped('body'))
        self.assertNotIn('Expected refund:', chatter_missing)

        # Updating with still-missing refund preserves the missing flag, and REFUND_PAID omits bogus 0.0.
        mock_get_return_detail.return_value['status'] = 'REFUND_PAID'
        self.shopee_store._shopee_process_return('RET_MISSING_REFUND')
        self.assertTrue(return_missing.omni_shopee_refund_amount_missing)
        chatter_paid_missing = ' '.join(return_missing.message_ids.mapped('body'))
        self.assertIn('Shopee confirmed the refund (amount not provided).', chatter_paid_missing)
        self.assertNotIn('Shopee confirmed the refund: 0', chatter_paid_missing)

        # Updating later with a real refund amount clears the flag and stores the value.
        mock_get_return_detail.return_value['refund_amount'] = 100.0
        self.shopee_store._shopee_process_return('RET_MISSING_REFUND')
        self.assertFalse(return_missing.omni_shopee_refund_amount_missing)
        self.assertEqual(return_missing.omni_shopee_refund_amount, 100.0)

        # Explicit 0.0 on create is recorded as known (not missing) and shown in chatter.
        origin_zero = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        origin_zero.action_confirm()
        origin_zero.order_line.qty_delivered = 1
        self._create_order_mapping(origin_zero, 'ORDER_ZERO_REFUND')
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_ZERO_REFUND',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 0.0,
            'item': [{'item_id': 'item-missing', 'model_id': '1', 'amount': 1}],
        }
        return_zero = self.shopee_store._shopee_process_return('RET_ZERO_REFUND')
        self.assertFalse(return_zero.omni_shopee_refund_amount_missing)
        self.assertEqual(return_zero.omni_shopee_refund_amount, 0.0)
        chatter_zero = ' '.join(return_zero.message_ids.mapped('body'))
        self.assertIn('Expected refund:', chatter_zero)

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

        summary = "Process Shopee Return: RET_DRAFT_ACT"
        activity = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('summary', '=', summary),
        ])
        self.assertTrue(activity, "Activity should be scheduled on return SO when left in draft")
        self.assertIn('Automatic return order confirmation is disabled', activity.note)

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    @mute_logger('odoo.addons.omni_shopee_return.models.omni_store_return')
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
        summary = 'Shopee Return Confirmation Error: RET_CONFIRM_FAIL'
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
            'omni_store_id': self.shopee_store.id, 'user_id': self.cron_operator.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})],
        })
        origin_so.action_confirm()
        origin_so.order_line.qty_delivered = 1
        self._create_order_mapping(origin_so, 'ORDER_REFUND_ONCE')

        store = self.shopee_store.with_user(self.cron_operator)
        # 1. Initial creation with PROCESSING
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_REFUND_ONCE',
            'status': 'PROCESSING',
            'return_solution': 'REFUND_ONLY',
            'refund_amount': 100.0,
            'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}],
        }
        return_so = store._shopee_process_return('RET_REFUND_ONCE')
        self.assertEqual(return_so.omni_shopee_return_status, 'PROCESSING')

        # 2. Transition to REFUND_PAID -> Should post confirmation
        mock_get_return_detail.return_value['status'] = 'REFUND_PAID'
        store._shopee_process_return('RET_REFUND_ONCE')
        self.assertEqual(return_so.omni_shopee_return_status, 'REFUND_PAID')
        self.assertTrue(return_so.omni_shopee_refund_paid)

        confirm_msgs = self.env['mail.message'].search([
            ('model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('body', 'ilike', '%Shopee confirmed the refund%'),
        ])
        self.assertEqual(len(confirm_msgs), 1)

        # 3. Transition to CLOSED -> Should NOT post confirmation again
        mock_get_return_detail.return_value['status'] = 'CLOSED'
        store._shopee_process_return('RET_REFUND_ONCE')
        self.assertEqual(return_so.omni_shopee_return_status, 'CLOSED')

        confirm_msgs_after = self.env['mail.message'].search([
            ('model', '=', 'sale.order'),
            ('res_id', '=', return_so.id),
            ('body', 'ilike', '%Shopee confirmed the refund%'),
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
            ('body', 'ilike', '%REFUND AMOUNT MISMATCH WARNING%')]))
        mock_detail.return_value = dict(mock_detail.return_value, status='REFUND_PAID', refund_amount=25)
        self.shopee_store._shopee_process_return('RET_F10')
        self.assertEqual(self.env['mail.message'].search_count([
            ('model', '=', 'sale.order'), ('res_id', '=', return_so.id),
            ('body', 'ilike', '%REFUND AMOUNT MISMATCH WARNING%')]), 1)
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
            ('body', 'ilike', '%REFUND AMOUNT MISMATCH WARNING%')]), 2)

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
    @mute_logger('odoo.addons.omni_shopee_return.models.sale_order_line_return')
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
        order = self._create_order({'partner_id': partner.id, 'omni_store_id': self.shopee_store.id})
        order._shopee_set_return_status(status)
        return order

    def test_refund_paid_is_remembered_after_closed(self):
        return_so = self._return_so('REFUND_PAID')
        self.assertTrue(return_so.omni_shopee_refund_paid)
        return_so._shopee_set_return_status('CLOSED')
        self.assertTrue(return_so.omni_shopee_refund_paid)

    def test_closed_without_refund_paid_is_not_flagged(self):
        return_so = self._return_so('ACCEPTED')
        return_so._shopee_set_return_status('CLOSED', 100)
        self.assertFalse(return_so.omni_shopee_refund_paid)
        self.assertFalse(return_so.omni_shopee_paid_amount)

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
        self.assertEqual(count('%Shopee confirmed the refund%'), 0)
        self.assertEqual(count('%Shopee closed return request%'), 1)
        self.assertTrue(origin)

    def _origin_import_jobs(self, code):
        return self.env['queue.job'].search([
            ('identity_key', '=', f'omni-import-order-{self.shopee_store.id}-{code}')])

    def test_cutover_remembers_return_without_importing_legacy_origin(self):
        """The code 29 job and the return sweep use the same origin cutoff."""
        store = self.shopee_store
        store.write({'import_enabled': True, 'orders_cut_off_datetime': B5_CUTOFF_UTC})
        pending = self.env['omni.shopee.order.skipped.return'].sudo()
        adapter = type(store.adapter)
        webhook_sn, old_sn, boundary_sn = 'B5-RET-WEBHOOK', 'B5-RET-OLD', 'B5-RET-AT'
        self.env.ref('omni_shopee_return.ir_cron_shopee_sync_returns').user_id = self.cron_operator
        store._shopee_dispatch_webhook_event(29, {'return_sn': webhook_sn})
        with patch.object(adapter, 'get_return_list',
                          return_value=([{'return_sn': sn} for sn in (old_sn, boundary_sn)], False)):
            store._shopee_sync_returns()
        jobs = self.env['queue.job'].search([('method_name', '=', '_shopee_process_return')], order='id').filtered(
            lambda job: any(sn in str(job.kwargs) for sn in (webhook_sn, old_sn, boundary_sn)))
        self.assertEqual(len(jobs), 3)
        with patch.object(adapter, 'get_return_detail', side_effect=[
                {'order_sn': f'B5-ORIGIN-{label}', 'status': 'ACCEPTED'} for label in ('OLD', 'OLD', 'AT')]), \
             patch.object(adapter, 'get_order_detail', side_effect=[
                 {'order_status': 'READY_TO_SHIP', 'create_time': created} for created in (1798736399, 1798736400)]):
            for job in jobs:
                self.assertFalse(Job.load(self.env, job.uuid).perform())
        self.assertFalse(self._origin_import_jobs('B5-ORIGIN-OLD'))
        self.assertTrue(self._origin_import_jobs('B5-ORIGIN-AT'))
        self.assertEqual(len(pending.search([
            ('store_id', '=', store.id), ('order_sn', '=', 'B5-ORIGIN-OLD'),
        ])), 2)
        self.assertFalse(self.env['sale.order']._omni_from_external(store, 'B5-ORIGIN-OLD'))

    def test_origin_queued_schedules_return_wait(self):
        self.shopee_store.import_enabled = True
        self.shopee_store.orders_cut_off_datetime = False
        operator = new_test_user(
            self.env, login='return_wait_operator',
            groups='base.group_user,omni_core.group_omni_user,sales_team.group_sale_salesman')
        detail = {'return_sn': 'RET_QUEUED', 'order_sn': 'QUEUED', 'status': 'ACCEPTED'}
        with patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_order_detail',
                   return_value={'order_status': 'READY_TO_SHIP'}):
            self.shopee_store.with_user(operator)._shopee_process_return('RET_QUEUED', detail=detail)
        self.assertTrue(self._origin_import_jobs('QUEUED'))
        wait = self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_return_wait:{self.shopee_store.id}:RET_QUEUED')])
        self.assertEqual(len(wait), 1)
        self.assertEqual(wait.channel, 'root.shopee')
        self.assertEqual(wait.company_id, self.shopee_store.company_id)
        self.assertFalse(wait.records.env.su)

    def test_origin_rejected_has_no_wait_or_pending_return(self):
        self.shopee_store.import_enabled = True
        with patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_order_detail',
                   return_value={'order_status': 'UNPAID'}), \
                self.assertLogs('odoo.addons.omni_shopee_return.models.omni_store_return', 'INFO') as logs:
            self.shopee_store._shopee_process_return('RET_REJECTED', detail={
                'return_sn': 'RET_REJECTED', 'order_sn': 'REJECTED', 'status': 'ACCEPTED'})
        self.assertIn('status_not_importable', ' '.join(logs.output))
        self.assertFalse(self._origin_import_jobs('REJECTED'))
        self.assertFalse(self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_return_wait:{self.shopee_store.id}:RET_REJECTED')]))
        self.assertFalse(self.env['omni.shopee.order.skipped.return'].search([
            ('store_id', '=', self.shopee_store.id), ('return_sn', '=', 'RET_REJECTED')]))

    def test_pending_return_company_and_acl(self):
        pending = self.env['omni.shopee.order.skipped.return'].create({
            'store_id': self.shopee_store.id, 'order_sn': 'ACL', 'return_sn': 'RET_ACL'})
        accountant = new_test_user(self.env, login='pending_accountant',
                                   groups='base.group_user,account.group_account_user')
        self.assert_company_isolated(pending, user=self.accountant_b)
        self.assertEqual(pending.with_user(accountant).read(['return_sn'])[0]['return_sn'], 'RET_ACL')
        with self.assertRaises(AccessError):
            pending.with_user(self.user_a).read()
        with self.assertRaises(AccessError):
            pending.with_user(self.accountant_b).action_replay()
        with self.assertRaises(AccessError):
            pending.with_user(accountant).write({'replay_result': 'done'})

    def _return_webhook_response(self):
        controller = ShopeeWebhook()
        self.shopee_store.shopee_partner_key = 'task4_test_key'
        http_request = Request.from_values(
            path=f'/omni/shopee/webhook/{self.shopee_store.id}',
            method='POST',
            headers={'Authorization': 'test-signature'},
            environ_base={'REMOTE_ADDR': '192.0.2.1'},
        )
        request = Mock(httprequest=http_request, env=self.env, db=self.env.cr.dbname)
        payload = {'code': 29, 'shop_id': self.shopee_store.shopee_shop_id, 'data': {'return_sn': 'RET123'}}
        with patch('odoo.addons.omni_shopee.controllers.webhook.request', request), \
                patch('odoo.addons.omni_shopee.controllers.webhook._APP_RATE_WINDOWS', {}), \
                patch.object(controller, '_parse_post_json', return_value=(payload, True)), \
                patch.object(controller, '_omni_check_signature', return_value=True):
            return controller.receive_store_webhook(store_id=self.shopee_store.id)

    def test_return_webhook_route_listed(self):
        self.assertIn(('return_updates', 'Return Updates'),
                      [handler[:2] for handler in self.shopee_store._shopee_webhook_handlers().values()])

    def test_t02_webhook_handler_and_dispatch(self):
        handlers = self.shopee_store._shopee_webhook_handlers()
        self.assertIn(29, handlers)
        self.assertEqual(handlers[29], ('return_updates', 'Return Updates', '_shopee_process_return'))
        self.assertEqual(self.shopee_store._shopee_webhook_job_kwargs(29, {'return_sn': 'RET_123'}),
                         {'return_sn': 'RET_123'})
        self.env.ref('omni_shopee_return.ir_cron_shopee_sync_returns').user_id = self.cron_operator
        response = self._return_webhook_response()
        self.assertEqual(response.status_code, 200)
        job = self.env['queue.job'].search([('method_name', '=', '_shopee_process_return')], limit=1)
        self.assertTrue(job)
        kwargs = ast.literal_eval(job.kwargs) if isinstance(job.kwargs, str) else job.kwargs
        self.assertEqual(kwargs.get('return_sn'), 'RET123')

    def test_t02b_webhook_muted(self):
        self.shopee_store.shopee_webhook_return = False
        self.env['queue.job'].search([('method_name', '=', '_shopee_process_return')]).unlink()
        response = self._return_webhook_response()
        self.assertEqual(response.status_code, 200)
        jobs = self.env['queue.job'].search([('method_name', '=', '_shopee_process_return')])
        self.assertEqual(len(jobs), 0)

    def test_muted_return_topic_is_not_stored_in_the_inbox(self):
        """A muted code 29 push is acknowledged at the door and never joins the shared backlog."""
        self.env['ir.config_parameter'].sudo().set_bool('omni_shopee.inbox_enabled', True)
        inbox = self.env['omni.shopee.webhook.inbox'].sudo()
        self.shopee_store.shopee_webhook_return = False
        response = self._return_webhook_response()
        self.assertEqual(response.status_code, 200)
        self.assertIn('Muted topic ignored', response.get_data(as_text=True))
        self.assertFalse(inbox.search([('store_id', '=', self.shopee_store.id)]))

    def test_inbox_to_return_enqueues_two_jobs_across_replay(self):
        """One acknowledged TO_RETURN event creates exactly its two jobs."""
        self.env.ref('omni_shopee_return.ir_cron_shopee_sync_returns').sudo().user_id = self.cron_operator
        inbox = self.env['omni.shopee.webhook.inbox'].sudo()
        payload = {'ordersn': 'SYN-INBOX-RETURN', 'status': 'TO_RETURN', 'update_time': 1780000010}
        canonical = '{"ordersn":"SYN-INBOX-RETURN","status":"TO_RETURN","update_time":1780000010}'
        jobs = self.env['queue.job']
        before = jobs.search([])
        inbox._accept(self.shopee_store, 3, payload, canonical)
        self.assertEqual(inbox._dispatch_batch(), 1)
        inbox._accept(self.shopee_store, 3, payload, canonical)
        self.assertEqual(inbox._dispatch_batch(), 0)
        created = jobs.search([('id', 'not in', before.ids)])
        self.assertEqual(len(created), 2)
        by_method = {job.method_name: job.identity_key for job in created}
        self.assertIn('_shopee_process_order_status_webhook', by_method)
        self.assertEqual(by_method['_shopee_sync_returns'],
                         f'shopee_return_recon:{self.shopee_store.id}:SYN-INBOX-RETURN')

    def test_inbox_to_return_deferred_when_status_topic_is_off(self):
        """A deferred TO_RETURN event keeps its payload and queues neither job until the topic is back."""
        self.env.ref('omni_shopee_return.ir_cron_shopee_sync_returns').sudo().user_id = self.cron_operator
        inbox = self.env['omni.shopee.webhook.inbox'].sudo()
        payload = {'ordersn': 'SYN-INBOX-DEFER-RET', 'status': 'TO_RETURN', 'update_time': 1780000011}
        canonical = '{"ordersn":"SYN-INBOX-DEFER-RET","status":"TO_RETURN","update_time":1780000011}'
        jobs = self.env['queue.job']
        before = jobs.search([])
        inbox._accept(self.shopee_store, 3, payload, canonical)
        event = inbox.search([('store_id', '=', self.shopee_store.id)])
        self.shopee_store.shopee_webhook_order_status = False
        self.assertEqual(inbox._dispatch_batch(), 1)
        self.assertEqual(event.state, 'pending')
        self.assertEqual(event.payload, payload)
        self.assertFalse(jobs.search([('id', 'not in', before.ids)]))
        self.shopee_store.shopee_webhook_order_status = True
        event.next_attempt_at = event.received_at
        self.assertEqual(inbox._dispatch_batch(), 1)
        self.assertEqual(event.state, 'done')
        self.assertEqual(len(jobs.search([('id', 'not in', before.ids)])), 2)

    def test_inbox_code_29_deferred_when_return_topic_is_off(self):
        """A return push waits for both an enabled topic and a regular cron user."""
        cron = self.env.ref('omni_shopee_return.ir_cron_shopee_sync_returns')
        cron.user_id = self.env.ref('base.user_root')
        inbox = self.env['omni.shopee.webhook.inbox'].sudo()
        payload = {'return_sn': 'SYN-INBOX-RET-29'}
        inbox._accept(self.shopee_store, 29, payload, '{"return_sn":"SYN-INBOX-RET-29"}')
        event = inbox.search([('store_id', '=', self.shopee_store.id)])
        self.shopee_store.shopee_webhook_return = False
        self.assertEqual(inbox._dispatch_batch(), 1)
        self.assertEqual((event.state, event.payload), ('pending', payload))
        self.shopee_store.shopee_webhook_return = True
        event.next_attempt_at = event.received_at
        with mute_logger('odoo.addons.omni_core.models.omni_store'):
            self.assertEqual(inbox._dispatch_batch(), 1)
        self.assertEqual((event.state, event.payload), ('pending', payload))
        cron.user_id = self.cron_operator
        event.next_attempt_at = event.received_at
        self.assertEqual(inbox._dispatch_batch(), 1)
        self.assertEqual(event.state, 'done')

    def test_t21_to_return_reconcile(self):
        """T21: Code 3 TO_RETURN enqueues reconcile job and handles debounce."""
        self.env.ref('omni_shopee_return.ir_cron_shopee_sync_returns').sudo().user_id = self.cron_operator
        self.env['queue.job'].search([('method_name', '=', '_shopee_sync_returns')]).unlink()

        self.shopee_store._shopee_dispatch_webhook_event(3, {'status': 'TO_RETURN'})
        jobs = self.env['queue.job'].search([('method_name', '=', '_shopee_sync_returns')])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].identity_key, f'shopee_return_sync:{self.shopee_store.id}')

        # Dispatch again
        self.shopee_store._shopee_dispatch_webhook_event(3, {'status': 'TO_RETURN'})
        jobs = self.env['queue.job'].search([('method_name', '=', '_shopee_sync_returns')])
        self.assertEqual(len(jobs), 1)  # deduplication works!

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_order_detail')
    def test_t03_t08_t09_t18_t19_t22_process_return(self, mock_get_order_detail, mock_get_return_detail):
        """T03, T08, T08b, T09, T18, T19, T22"""
        partner = self.env['res.partner'].create({'name': 'Shopee Customer'})
        product1 = self.env['product.product'].create({'name': 'P1', 'default_code': 'SKU1'})
        product2 = self.env['product.product'].create({'name': 'P2', 'default_code': 'SKU2'})

        self._create_product_mapping(product1, 'item1-model1')
        self._create_product_mapping(product2, 'item2-0')

        origin_so = self._create_order({
            'partner_id': partner.id,
            'omni_store_id': self.shopee_store.id,
            'order_line': [
                (0, 0, {'product_id': product1.id, 'product_uom_qty': 2, 'price_unit': 100}),
                (0, 0, {'product_id': product2.id, 'product_uom_qty': 1, 'price_unit': 50}),
            ]
        })
        origin_so.action_confirm()
        for line in origin_so.order_line:
            line.qty_delivered = line.product_uom_qty
        self._create_order_mapping(origin_so, 'ORDER_123')

        # T03: Valid return
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_123',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 250,
            'item': [
                {'item_id': 'item1', 'model_id': 'model1', 'amount': 1},
            ]
        }

        return_so = self.shopee_store._shopee_process_return('RET_T03')
        self.assertTrue(return_so)
        self.assertEqual(return_so.omni_is_return, True)
        self.assertEqual(return_so.state, 'draft')
        self.assertEqual(return_so.omni_return_origin_id, origin_so)
        self.assertFalse(return_so.omni_store_id)
        self.assertEqual(len(return_so.order_line), 1)
        self.assertEqual(return_so.order_line[0].product_id, product1)
        self.assertEqual(return_so.order_line[0].product_uom_qty, -1)

        # A delayed or repeated return push must converge on the current API detail.
        lines = return_so.order_line
        self.assertEqual(self.shopee_store._shopee_process_return('RET_T03'), return_so)
        self.assertEqual(return_so.order_line, lines)
        self.assertEqual(return_so.state, 'draft')
        self.assertEqual(self.env['sale.order'].search_count([('omni_shopee_return_sn', '=', 'RET_T03')]), 1)

        # T08: Unknown item
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_123',
            'status': 'ACCEPTED',
            'return_solution': 'RETURN_AND_REFUND',
            'refund_amount': 250,
            'item': [
                {'item_id': 'unknown', 'model_id': 'unknown', 'amount': 1, 'item_sku': 'UNKNOWN'},
            ]
        }
        return_none = self.shopee_store._shopee_process_return('RET_T08')
        self.assertFalse(return_none)  # No matched items, so returns None

        # Check activity on origin
        activities = self.env['mail.activity'].search([('res_model', '=', 'sale.order'), ('res_id', '=', origin_so.id)])
        self.assertTrue(any('RET_T08' in a.note for a in activities if a.note))

        # T08b: Matched by external mapping when SKU is empty, item without model
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_123',
            'status': 'ACCEPTED',
            'item': [
                {'item_id': 'item2', 'model_id': 0, 'amount': 1, 'item_sku': ''},
            ]
        }
        return_so_2 = self.shopee_store._shopee_process_return('RET_T08b')
        self.assertTrue(return_so_2)
        self.assertEqual(return_so_2.order_line[0].product_id, product2)

        # T22: Cancelled origin
        origin_so.action_cancel()
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_123',
            'status': 'ACCEPTED',
        }
        return_cancelled = self.shopee_store._shopee_process_return('RET_T22')
        self.assertFalse(return_cancelled)

        # Restore origin
        origin_so.action_draft()
        origin_so.action_confirm()

        # T09: Missing order, retry without mocking _handle_missing_order
        self.shopee_store.import_enabled = True
        self.shopee_store.orders_cut_off_datetime = '2020-01-01 00:00:00'
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_MISSING_T09',
            'status': 'ACCEPTED',
        }
        mock_get_order_detail.return_value = {
            'order_status': 'READY_TO_SHIP',
            'create_time': 1700000000,
        }

        # T09 (F1): origin missing, import enabled -> import queued AND a delayed re-check, no exception
        res = self._perform_job('_shopee_process_return', 'RET_T09')
        self.assertFalse(res)
        self.assertTrue(self._origin_import_jobs('ORDER_MISSING_T09'))
        wait_jobs = self.env['queue.job'].search([
            ('method_name', '=', '_shopee_process_return'),
            ('identity_key', '=', f'shopee_return_wait:{self.shopee_store.id}:RET_T09'),
        ])
        self.assertEqual(len(wait_jobs), 1)
        kw = ast.literal_eval(wait_jobs.kwargs) if isinstance(wait_jobs.kwargs, str) else wait_jobs.kwargs
        self.assertEqual(kw.get('origin_wait'), 1)
        self.assertTrue(wait_jobs.eta)

        # T18: Missing order, import disabled
        self.shopee_store.import_enabled = False
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_MISSING_T18_OFF',
            'status': 'ACCEPTED',
        }
        mock_get_order_detail.return_value = {
            'order_status': 'READY_TO_SHIP',
            'create_time': 1700000000,
        }
        return_t18_off = self.shopee_store._shopee_process_return('RET_T18_OFF')
        self.assertFalse(return_t18_off)
        self.assertFalse(self._origin_import_jobs(mock_get_return_detail.return_value['order_sn']))

        # T18b: Missing order, cut-off date filtered
        self.shopee_store.import_enabled = True
        self.shopee_store.orders_cut_off_datetime = '2026-01-01 00:00:00'
        mock_get_return_detail.return_value = {
            'order_sn': 'ORDER_MISSING_T18_CUT',
            'status': 'ACCEPTED',
        }
        mock_get_order_detail.return_value = {
            'order_status': 'READY_TO_SHIP',
            'create_time': 1600000000,  # 2020 timestamp, before cut-off
        }
        return_t18_cut = self.shopee_store._shopee_process_return('RET_T18_CUT')
        self.assertFalse(return_t18_cut)
        self.assertFalse(self._origin_import_jobs(mock_get_return_detail.return_value['order_sn']))
        self.shopee_store.orders_cut_off_datetime = False

        # T19: Transient error
        mock_get_return_detail.side_effect = ShopeeAPIError('get_return_detail', 'error_server', 'Server busy')
        with self.assertRaises(RetryableJobError):
            self._perform_job('_shopee_process_return', 'RET_T19')

        # T19: Permanent error
        mock_get_return_detail.side_effect = ShopeeAPIError('get_return_detail', 'error_param', 'Invalid parameter')
        with self.assertRaises(ShopeeAPIError):
            self.shopee_store._shopee_process_return('RET_T19_PERM')

    @mute_logger('odoo.addons.omni_shopee_return.models.omni_store_return')
    def test_t12_sync_returns_cron(self):
        """T12: Sync returns cron enqueues jobs with savepoint isolation."""
        # Create second integration
        integration2 = self.env['omni.store'].create({
            'name': 'Test Shopee Integration 2',
            'channel': 'shopee',
            'state': 'active',
        })

        # Clear any existing jobs
        self.env['queue.job'].search([('method_name', '=', '_shopee_process_return')]).unlink()

        call_count = 0

        def mock_get_return_list(*_args, **_kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return [{'return_sn': 'RET_P1'}], True
            if call_count == 2:
                return [{'return_sn': 'RET_P2'}], False
            raise RuntimeError("API Error on integration 2")

        patch_target = 'odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_list'
        with patch(patch_target, side_effect=mock_get_return_list), \
             patch.object(type(self.env['omni.store']), 'search',
                          return_value=(self.shopee_store | integration2).with_user(self.cron_operator)):
            self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_sync_returns()

        jobs = self.env['queue.job'].search([('method_name', '=', '_shopee_process_return')])
        self.assertEqual(len(jobs), 2)

        job_keys = sorted(jobs.mapped('identity_key'))
        self.assertEqual(job_keys, [
            f'shopee_return:{self.shopee_store.id}:RET_P1',
            f'shopee_return:{self.shopee_store.id}:RET_P2'
        ])

        channels = jobs.mapped('channel')
        self.assertEqual(set(channels), {'root.shopee'})

    def _sync_return_pages(self, pages, now, job=None):
        """Run one sweep (or ``job``) at ``now`` with a two-page cap; ``pages[page_no]`` is Shopee's answer."""
        store = self.shopee_store.with_user(self.cron_operator)
        with patch('odoo.addons.omni_shopee.const.RETURN_LIST_MAX_PAGES', 2), \
             patch(f'{RETURN_MODULE}.time', Mock(time=Mock(return_value=now))), \
             patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_list',
                   side_effect=lambda page_no, **_kwargs: pages[page_no]) as get_list:
            if job:
                Job.load(self.env, job.uuid).perform()
            else:
                store._shopee_sync_returns(hours_back=3)
        return [call.kwargs for call in get_list.call_args_list]

    def _return_jobs(self, method):
        return self.env['queue.job'].search([('method_name', '=', method)])

    def test_sync_returns_continues_past_page_cap_in_same_window(self):
        """Issue #172: the page after the cap is read by a follow-up job over the very same window."""
        now = 1780000000
        window = {'update_time_from': now - 3 * 3600, 'update_time_to': now}
        pages = {
            0: ([{'return_sn': 'SYN-PAGE-0'}], True),
            1: ([{'return_sn': 'SYN-PAGE-1'}], True),
            2: ([{'return_sn': 'SYN-PAGE-2'}], False),
        }
        before = self._return_jobs('_shopee_sync_returns')
        calls = self._sync_return_pages(pages, now)
        self.assertEqual([call['page_no'] for call in calls], [0, 1])
        job = self._return_jobs('_shopee_sync_returns') - before
        self.assertEqual(len(job), 1)
        self.assertEqual(job.kwargs, {'start_page': 2, **window})
        self.assertEqual(job.channel, 'root.shopee')
        self.assertEqual(job.identity_key, f'shopee_return_sync:{self.shopee_store.id}:{now - 3 * 3600}:{now}:2')
        self.assertEqual(job.company_id, self.shopee_store.company_id)
        env = Job.load(self.env, job.uuid).recordset.env
        self.assertEqual((env.uid, env.su), (self.cron_operator.id, False))
        next_return = [('identity_key', '=', f'shopee_return:{self.shopee_store.id}:SYN-PAGE-2')]
        self.assertFalse(self.env['queue.job'].search(next_return))

        # An hour later the clock has moved, but the job must still read the original window.
        calls = self._sync_return_pages(pages, now + 3600, job=job)
        self.assertEqual([call['page_no'] for call in calls], [2])
        self.assertEqual({key: calls[0][key] for key in window}, window)
        self.assertEqual(len(self.env['queue.job'].search(next_return)), 1)
        self.assertEqual(self._return_jobs('_shopee_sync_returns') - before, job)

    def test_sync_returns_complete_at_page_cap_queues_no_continuation(self):
        """The last allowed page saying more=False ends the sweep."""
        before = self._return_jobs('_shopee_sync_returns')
        calls = self._sync_return_pages({
            0: ([{'return_sn': 'SYN-END-0'}], True),
            1: ([{'return_sn': 'SYN-END-1'}], False),
        }, 1780000000)
        self.assertEqual([call['page_no'] for call in calls], [0, 1])
        self.assertEqual(self._return_jobs('_shopee_sync_returns'), before)

    def test_sync_returns_stops_on_empty_page_with_more(self):
        """An empty page claiming more=True stops the sweep, before or at the page cap."""
        before = self._return_jobs('_shopee_sync_returns')
        full = ([{'return_sn': 'SYN-EMPTY'}], True)
        for pages in ({0: ([], True)}, {0: full, 1: ([], True)}):
            with self.subTest(empty_page=len(pages) - 1), \
                 self.assertLogs(RETURN_MODULE, level='WARNING') as logged:
                calls = self._sync_return_pages(pages, 1780000000)
                self.assertEqual([call['page_no'] for call in calls], list(pages))
                self.assertEqual(len(logged.records), 1)
                self.assertEqual(self._return_jobs('_shopee_sync_returns'), before)

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_order_detail')
    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_origin_import_job_survives_job_rollback_semantics(self, mock_detail, mock_order):
        """F1: no RetryableJobError -> the import job and the re-check commit together."""
        self.shopee_store.import_enabled = True
        self.shopee_store.orders_cut_off_datetime = False
        mock_detail.return_value = {'order_sn': 'ORDER_F1', 'status': 'ACCEPTED'}
        # READY_TO_SHIP on purpose: keeps this test independent of the TO_RETURN import rule
        mock_order.return_value = {'order_status': 'READY_TO_SHIP', 'create_time': 1700000000}
        try:
            self._perform_job('_shopee_process_return', 'RET_F1')
        except Exception as ex:  # pylint: disable=broad-exception-caught
            self.fail(f'_shopee_process_return must not raise while waiting for the origin: {ex!r}')
        fetch_jobs = self.env['queue.job'].search([
            ('method_name', '=', '_omni_import_order'), ('args', 'ilike', 'ORDER_F1')])
        self.assertTrue(fetch_jobs, 'origin import job must exist in the same transaction')

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_order_detail')
    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_origin_wait_chain_is_bounded(self, mock_detail, mock_order):
        """Review Focus 5: at the bound no further re-check is enqueued and nothing raises."""
        self.shopee_store.import_enabled = True
        self.shopee_store.orders_cut_off_datetime = False
        mock_detail.return_value = {'order_sn': 'ORDER_BOUND', 'status': 'ACCEPTED'}
        mock_order.return_value = {'order_status': 'READY_TO_SHIP', 'create_time': 1700000000}
        with self.assertLogs('odoo.addons.omni_shopee_return.models.omni_store_return', 'WARNING'):
            res = self.shopee_store._shopee_process_return(
                'RET_BOUND', origin_wait=SHOPEE_RETURN_ORIGIN_MAX_WAITS)
        self.assertFalse(res)
        self.assertFalse(self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_return_wait:{self.shopee_store.id}:RET_BOUND')]))

    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_order_detail')
    @patch('odoo.addons.omni_shopee.shopee_api.ShopeeAPIClient.get_return_detail')
    def test_origin_in_to_return_is_imported(self, mock_detail, mock_order):
        """F2: live returns had their origin in TO_RETURN; it must be queued for import."""
        self.shopee_store.import_enabled = True
        self.shopee_store.orders_cut_off_datetime = False
        mock_detail.return_value = {'order_sn': 'ORDER_TO_RETURN', 'status': 'PROCESSING'}
        mock_order.return_value = {'order_status': 'TO_RETURN', 'create_time': 1700000000}
        self.shopee_store._shopee_process_return('RET_TO_RETURN')
        self.assertTrue(self._origin_import_jobs('ORDER_TO_RETURN'))

    def test_cron_passes_its_window(self):
        with patch.object(type(self.shopee_store), '_shopee_sync_returns') as mock_sync, \
             patch.object(type(self.env['omni.store']), 'search',
                          return_value=self.shopee_store.with_user(self.cron_operator)):
            self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_sync_returns(hours_back=3)
            mock_sync.assert_called_once_with(hours_back=3)

            mock_sync.reset_mock()
            self.env['omni.store'].with_user(self.cron_operator)._cron_shopee_sync_returns()
            mock_sync.assert_called_once_with(hours_back=168)

        cron = self.env.ref('omni_shopee_return.ir_cron_shopee_sync_returns')
        self.assertIn('hours_back=3', cron.code)

        daily_cron = self.env.ref('omni_shopee_return.ir_cron_shopee_sync_returns_daily')
        self.assertIn('hours_back=168', daily_cron.code)
        self.assertEqual(daily_cron.interval_number, 1)
        self.assertEqual(daily_cron.interval_type, 'days')

    def test_cron_alerts_on_auth_error_and_repeated_failures_preserving_isolation(self):
        """GitHub #147 (item 3): cron isolates store errors and creates deduplicated alerts outside savepoint."""
        store = self.shopee_store
        store_type = type(store)
        cron_model = self.env['omni.store'].with_user(self.cron_operator)
        with patch.object(store_type, 'search', return_value=store.with_user(self.cron_operator)):
            # 1. Auth error immediately creates deduplicated shop-auth activity outside rolled-back savepoint.
            with patch.object(store_type, '_shopee_sync_returns',
                              side_effect=ShopeeAuthError('invalid_acceess_token')):
                cron_model._cron_shopee_sync_returns()
                cron_model._cron_shopee_sync_returns()
            auth_acts = self.env['mail.activity'].sudo().search([
                ('res_model', '=', 'omni.store'), ('res_id', '=', store.id),
                ('omni_alert_key', '=', 'shopee_shop_auth'),
            ])
            self.assertEqual(len(auth_acts), 1)

            # 2. Repeated generic failures alert starting on the 3rd consecutive failure, deduplicated.
            with patch.object(store_type, '_shopee_sync_returns', side_effect=RuntimeError('transient-secret')):
                cron_model._cron_shopee_sync_returns()
                cron_model._cron_shopee_sync_returns()
                sync_acts = self.env['mail.activity'].sudo().search([
                    ('res_model', '=', 'omni.store'), ('res_id', '=', store.id),
                    ('omni_alert_key', '=', 'shopee_return_sync_error'),
                ])
                self.assertEqual(len(sync_acts), 0)
                cron_model._cron_shopee_sync_returns()
                cron_model._cron_shopee_sync_returns()
                sync_acts = self.env['mail.activity'].sudo().search([
                    ('res_model', '=', 'omni.store'), ('res_id', '=', store.id),
                    ('omni_alert_key', '=', 'shopee_return_sync_error'),
                ])
                self.assertEqual(len(sync_acts), 1)
                self.assertNotIn('transient-secret', sync_acts.note or '')

            # 3. A clean run resets the failure counter.
            with patch.object(store_type, '_shopee_sync_returns', return_value=None):
                cron_model._cron_shopee_sync_returns()
            self.env.cr.execute(
                'SELECT value FROM ir_config_parameter WHERE key = %s',
                (f'omni_shopee_return.cron_fail_count.{store.id}',),
            )
            self.assertIsNone(self.env.cr.fetchone())
