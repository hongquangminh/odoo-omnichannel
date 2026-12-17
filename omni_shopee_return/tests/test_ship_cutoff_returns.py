# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods,invalid-name
# pylint: disable=missing-function-docstring,missing-class-docstring,too-many-locals,unused-variable,duplicate-code
# pylint: disable=import-error,no-name-in-module
"""Pending-return tests ported from XEDAP R/ at 7c945c2 using slice 1 fixtures."""
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged
from odoo.tests.common import new_test_user
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient
from odoo.addons.omni_shopee.tests.ship_cutoff_common import ShipCutoffCase
from odoo.addons.queue_job.exception import RetryableJobError

from odoo.tools import mute_logger

from ..models.omni_store_return import SHOPEE_RETURN_ORIGIN_MAX_WAITS

RETURN = {'status': 'ACCEPTED', 'return_solution': 'RETURN_AND_REFUND', 'refund_amount': 0,
          'item': [{'item_id': 'item1', 'model_id': 'model1', 'amount': 1}]}


@tagged("post_install", "-at_install")
class TestShipCutoffReturns(ShipCutoffCase):

    def setUp(self):
        super().setUp()
        self.integration.import_enabled = True  # the cut-off is in the past: allowed
        self.Pending = self.env['omni.shopee.order.skipped.return']
        # same auto-confirm setup as TestShopeeReturns (T04): one-step delivery, a return location
        self.warehouse = self.env['stock.warehouse'].search([('company_id', '=', self.env.company.id)], limit=1) \
            or self.env['stock.warehouse'].create({
                'name': 'Cutoff WH', 'code': 'CWH', 'company_id': self.env.company.id})
        self.warehouse.delivery_steps = 'ship_only'
        location = self.env['stock.location'].create({
            'name': 'Return Loc (cutoff)', 'usage': 'internal', 'location_id': self.warehouse.view_location_id.id})
        self.integration.write({'shopee_auto_confirm_returns': True, 'shopee_return_dest_location_id': location.id})
        self.product = self.env['product.product'].create({
            'name': 'P cutoff', 'type': 'consu', 'default_code': 'SKU-CUTOFF'})
        self.map_product('item1-model1')
        self.omni_operator = new_test_user(
            self.env, login='return_import_operator',
            groups='base.group_user,omni_core.group_omni_user,sales_team.group_sale_salesman')
        self.accountant = new_test_user(self.env, login='kt_return',
                                        groups='base.group_user,account.group_account_user')

    def map_product(self, code):
        mapping = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id), ('res_model', '=', 'product.product'),
            ('res_id', '=', self.product.id)])
        if mapping:
            mapping.code = code
        else:
            self.product._omni_create_mapping(self.integration, code)

    def fake_create(self):
        product, warehouse = self.product, self.warehouse
        fixture_env = self.env

        def fake(store, record):
            partner = fixture_env['res.partner'].create({'name': f'Buyer {record.name}'})
            order = fixture_env['sale.order'].create({
                'partner_id': partner.id, 'omni_store_id': store.id, 'warehouse_id': warehouse.id,
                'user_id': store.env.uid,
                'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 100})]})
            order.action_confirm()
            order.order_line.qty_delivered = 1
            order._omni_create_mapping(store, record.name)
            record.with_env(fixture_env).write({'order_id': order.id})
            store._omni_post_create_order(order, {'id': record.name})
            return order

        fake.__name__ = '_omni_create_order_from_input'
        return patch.object(type(self.integration), '_omni_create_order_from_input', fake)

    def return_detail(self, return_sn, order_sn, **changes):
        return patch.object(ShopeeAPIClient, 'get_return_detail',
                            return_value=dict(RETURN, return_sn=return_sn, order_sn=order_sn, **changes))

    def process_return(self, return_sn, order_sn, origin_status='COMPLETED', origin_wait=0):
        with self.return_detail(return_sn, order_sn), patch.object(
                ShopeeAPIClient, 'get_order_detail',
                return_value={'order_status': origin_status, 'create_time': self.cut_ts - 86400}):
            return self.integration._shopee_process_return(return_sn, origin_wait=origin_wait)

    def import_origin(self, order_sn):
        """The origin order arrives through the normal import (its row, if any, is import_requested)."""
        with patch.object(ShopeeAPIClient, 'receive_order', return_value=self.order(order_sn)):
            self.integration._omni_import_order(order_sn)
        with self.fake_create():
            self.perform(self.create_job(order_sn))

    def remembered_and_imported(self, return_sn, order_sn):
        self.make_row(order_sn, 'import_requested')
        self.process_return(return_sn, order_sn, origin_status='READY_TO_SHIP')
        self.import_origin(order_sn)
        return self.replay_jobs(return_sn)

    def pending(self, return_sn):
        return self.Pending.search([('store_id', '=', self.integration.id), ('return_sn', '=', return_sn)])

    def return_orders(self, return_sn):
        return self.env['sale.order'].search([('omni_shopee_return_sn', '=', return_sn)])

    def replay_jobs(self, return_sn):
        return self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_return_replay:{self.integration.id}:{return_sn}')])

    def wait_jobs(self, return_sn):
        return self.env['queue.job'].search([
            ('identity_key', '=', f'shopee_return_wait:{self.integration.id}:{return_sn}')])

    def import_jobs(self, order_sn):
        return self.env['queue.job'].search([
            ('identity_key', '=', f'omni-import-order-{self.integration.id}-{order_sn}')])

    def create_job(self, order_sn):
        return self.jobs('_omni_create_order_from_input').filtered(
            lambda job: job.args and job.args[0] == self.input_file(order_sn))

    def assertDone(self, return_sn):
        pending = self.pending(return_sn)
        self.assertEqual(len(self.return_orders(return_sn)), 1)
        self.assertRecordValues(pending, [
            {'replay_result': 'done', 'return_order_id': self.return_orders(return_sn).id}])
        self.assertEqual(self.return_orders(return_sn).state, 'sale')
        self.assertTrue(pending.processed_at)

    def assertPending(self, return_sn, needle):
        pending = self.pending(return_sn)
        self.assertEqual(pending.replay_result, 'pending')
        self.assertFalse(pending.processed_at)
        self.assertIn(needle, pending.replay_reason or '')

    def test_return_of_a_skipped_origin_is_held_and_remembered(self):
        for state in ('auto_legacy', 'confirmed_legacy', 'pending_review'):
            with self.subTest(state=state):
                order_sn, return_sn = f'ORIG_{state}', f'RET_{state}'
                self.make_row(order_sn, state)
                self.assertFalse(self.process_return(return_sn, order_sn))
                self.assertFalse(self.process_return(return_sn, order_sn))  # the 7-day cron meets it again
                self.assertFalse(self.import_jobs(order_sn))
                self.assertFalse(self.wait_jobs(return_sn))
                self.assertEqual(len(self.pending(return_sn)), 1)
                self.assertEqual(self.pending(return_sn).replay_result, 'pending')
                self.assertEqual(self.row(order_sn).return_ids, self.pending(return_sn))

    def test_return_of_a_requested_origin_keeps_the_old_flow(self):
        self.make_row('ORIG_ASKED', 'import_requested')
        self.process_return('RET_ASKED', 'ORIG_ASKED', origin_status='READY_TO_SHIP')
        self.assertTrue(self.import_jobs('ORIG_ASKED'))
        self.assertTrue(self.wait_jobs('RET_ASKED'))
        self.assertEqual(len(self.pending('RET_ASKED')), 1)

    def test_return_without_a_row_keeps_the_old_flow(self):
        self.process_return('RET_NEW', 'ORIG_NEW', origin_status='READY_TO_SHIP')
        self.assertTrue(self.import_jobs('ORIG_NEW'))
        self.assertFalse(self.pending('RET_NEW'))

    def test_requested_origin_rejected_is_not_remembered(self):
        self.make_row('ORIG_REJECTED', 'import_requested')
        self.process_return('RET_REJECTED', 'ORIG_REJECTED', origin_status='UNPAID')
        self.assertFalse(self.import_jobs('ORIG_REJECTED'))
        self.assertFalse(self.wait_jobs('RET_REJECTED'))
        self.assertFalse(self.pending('RET_REJECTED'))

    def test_accountant_replay_missing_origin_does_not_enqueue_import(self):
        self.Pending._shopee_remember(self.integration, 'ORIG_NO_IMPORT', 'RET_NO_IMPORT')
        with self.return_detail('RET_NO_IMPORT', 'ORIG_NO_IMPORT'), patch.object(
                ShopeeAPIClient, 'get_order_detail', return_value={'order_status': 'READY_TO_SHIP'}):
            self.pending('RET_NO_IMPORT').with_user(self.accountant).action_replay()
        self.assertPending('RET_NO_IMPORT', 'Original order')
        self.assertFalse(self.import_jobs('ORIG_NO_IMPORT'))
        self.assertFalse(self.wait_jobs('RET_NO_IMPORT'))

    @mute_logger('odoo.addons.omni_shopee_return.models.omni_store_return')
    def test_wait_exhausted_remembers_the_return_without_a_row(self):
        self.process_return('RET_LOST', 'ORIG_LOST', origin_status='READY_TO_SHIP',
                            origin_wait=SHOPEE_RETURN_ORIGIN_MAX_WAITS)
        self.assertEqual(self.pending('RET_LOST').order_sn, 'ORIG_LOST')
        self.assertFalse(self.row('ORIG_LOST'))
        self.assertFalse(self.wait_jobs('RET_LOST'))

    @mute_logger('odoo.addons.omni_shopee_return.models.sale_order_line_return')
    def test_late_import_by_accounting_replays_the_return_once(self):
        """Return seen on day 0; accounting imports the origin on day 10, outside the cron's 7 days."""
        self.make_row('ORIG_LATE', 'pending_review', 'unknown_ship_time')
        self.process_return('RET_LATE', 'ORIG_LATE')
        with patch.object(ShopeeAPIClient, 'receive_order', return_value=self.order('ORIG_LATE', 'COMPLETED')):
            self.row('ORIG_LATE').with_user(self.omni_operator).action_import_order()
        with self.fake_create():
            self.perform(self.create_job('ORIG_LATE'))
        replay = self.replay_jobs('RET_LATE')
        self.assertEqual(len(replay), 1)
        with self.return_detail('RET_LATE', 'ORIG_LATE'):
            self.perform(replay)
            self.integration._shopee_process_return('RET_LATE')  # the cron meets it again: no second return
        self.assertDone('RET_LATE')

    @mute_logger('odoo.addons.omni_shopee_return.models.omni_store_return',
                 'odoo.addons.omni_shopee_return.models.sale_order_line_return')
    def test_origin_import_failed_wait_exhausted_then_origin_arrives(self):
        """Recovery case from the rev.9 review: no skipped row, the origin import failed, the wait chain ran out."""
        self.process_return('RET_REC', 'ORIG_REC', origin_status='READY_TO_SHIP',
                            origin_wait=SHOPEE_RETURN_ORIGIN_MAX_WAITS)
        self.import_origin('ORIG_REC')
        with self.return_detail('RET_REC', 'ORIG_REC'):
            self.perform(self.replay_jobs('RET_REC'))
        self.assertDone('RET_REC')

    @mute_logger('odoo.addons.omni_shopee_return.models.sale_order_line_return')
    def test_queued_cron_job_does_not_swallow_the_replay(self):
        """A cron job queued before the origin arrived must not swallow the replay's outcome."""
        self.make_row('ORIG_CRON', 'import_requested')
        self.process_return('RET_CRON', 'ORIG_CRON', origin_status='READY_TO_SHIP')
        self.integration.with_delay(
            identity_key=f'shopee_return:{self.integration.id}:RET_CRON', channel='root.shopee',
        )._shopee_process_return(return_sn='RET_CRON')
        self.import_origin('ORIG_CRON')
        replay = self.jobs('_shopee_replay_pending_return')
        self.assertEqual(len(replay), 1)
        with self.return_detail('RET_CRON', 'ORIG_CRON'):
            self.perform(replay)
        self.assertDone('RET_CRON')

    @mute_logger('odoo.addons.omni_shopee_return.models.sale_order_line_return')
    def test_replay_keeps_the_return_while_shopee_answers_nothing(self):
        replay = self.remembered_and_imported('RET_EMPTY', 'ORIG_EMPTY')
        with patch.object(ShopeeAPIClient, 'get_return_detail', return_value={}):
            with self.assertRaises(RetryableJobError):
                self.perform(replay)
        self.assertEqual(self.pending('RET_EMPTY').replay_result, 'pending')
        self.assertFalse(self.pending('RET_EMPTY').processed_at)
        self.assertFalse(self.return_orders('RET_EMPTY'))
        with self.return_detail('RET_EMPTY', 'ORIG_EMPTY'):
            self.perform(replay)  # the retry, once Shopee answers
        self.assertDone('RET_EMPTY')

    @mute_logger('odoo.addons.omni_shopee_return.models.sale_order_line_return')
    def test_unmatched_product_stays_pending_until_fixed(self):
        replay = self.remembered_and_imported('RET_NOMATCH', 'ORIG_NOMATCH')
        unknown_item = [{'item_id': 'item9', 'model_id': 'model9', 'amount': 1}]
        with self.return_detail('RET_NOMATCH', 'ORIG_NOMATCH', item=unknown_item):
            self.perform(replay)
        self.assertPending('RET_NOMATCH', 'match')
        self.assertFalse(self.return_orders('RET_NOMATCH'))
        self.map_product('item9-model9')  # accounting fixes the product mapping
        with self.return_detail('RET_NOMATCH', 'ORIG_NOMATCH', item=unknown_item):
            action = self.pending('RET_NOMATCH').with_user(self.accountant).action_replay()
        self.assertEqual(action['tag'], 'display_notification')
        self.assertEqual(action['params']['type'], 'success')
        self.assertIn('1 return(s) reprocessed; 0 still pending; 0 failed; 0 skipped.', action['params']['message'])
        self.assertDone('RET_NOMATCH')
        again = self.pending('RET_NOMATCH').with_user(self.accountant).action_replay()
        self.assertEqual(again['params']['type'], 'warning')
        self.assertIn('0 return(s) reprocessed; 0 still pending; 0 failed; 1 skipped.', again['params']['message'])

    @mute_logger('odoo.addons.omni_shopee_return.models.sale_order_line_return')
    def test_unknown_or_missing_status_stays_pending_until_fixed(self):
        replay = self.remembered_and_imported('RET_ODD', 'ORIG_ODD')
        with self.return_detail('RET_ODD', 'ORIG_ODD', status='JUDGING'):
            self.perform(replay)
        self.assertPending('RET_ODD', 'JUDGING')
        with self.return_detail('RET_ODD', 'ORIG_ODD', status=None):
            pending_action = self.pending('RET_ODD').with_user(self.accountant).action_replay()
        self.assertEqual(pending_action['params']['type'], 'warning')
        self.assertIn(
            '0 return(s) reprocessed; 1 still pending; 0 failed; 0 skipped.',
            pending_action['params']['message'],
        )
        self.assertPending('RET_ODD', 'empty')
        with self.return_detail('RET_ODD', 'ORIG_ODD'):  # Shopee moved it on to ACCEPTED
            self.pending('RET_ODD').with_user(self.accountant).action_replay()
        self.assertDone('RET_ODD')

    def test_cancelled_request_without_return_order_is_closed(self):
        replay = self.remembered_and_imported('RET_CANCEL', 'ORIG_CANCEL')
        with self.return_detail('RET_CANCEL', 'ORIG_CANCEL', status='CANCELLED'):
            self.perform(replay)
        pending = self.pending('RET_CANCEL')
        self.assertEqual(pending.replay_result, 'closed')
        self.assertTrue(pending.processed_at)
        self.assertIn('cancelled', pending.replay_reason)
        self.assertFalse(self.return_orders('RET_CANCEL'))

    @mute_logger('odoo.addons.omni_shopee_return.models.omni_store_return',
                 'odoo.addons.omni_shopee_return.models.sale_order_line_return')
    def test_draft_return_after_a_confirmation_error_is_not_done(self):
        replay = self.remembered_and_imported('RET_DRAFT', 'ORIG_DRAFT')
        sale_order_cls = type(self.env['sale.order'])
        with self.return_detail('RET_DRAFT', 'ORIG_DRAFT'), patch.object(
                sale_order_cls, 'action_confirm', side_effect=UserError('Không đủ tồn kho')):
            self.perform(replay)
        return_order = self.return_orders('RET_DRAFT')
        self.assertEqual(return_order.state, 'draft')
        self.assertPending('RET_DRAFT', 'Shopee Return Confirmation Error')
        return_order.action_confirm()  # accounting confirms it by hand
        with self.return_detail('RET_DRAFT', 'ORIG_DRAFT'):
            self.pending('RET_DRAFT').with_user(self.accountant).action_replay()
        self.assertDone('RET_DRAFT')

    def test_replay_fetches_the_return_once(self):
        replay = self.remembered_and_imported('RET_ONCE', 'ORIG_ONCE')
        detail = dict(RETURN, return_sn='RET_ONCE', order_sn='ORIG_ONCE')
        answers = [dict(detail, status='CANCELLED'), detail]
        with patch.object(ShopeeAPIClient, 'get_return_detail', side_effect=answers) as fetch:
            self.perform(replay)
        self.assertEqual(fetch.call_count, 1)
        # processed and judged on the same answer (CANCELLED): no return order created, request closed
        self.assertFalse(self.return_orders('RET_ONCE'))
        self.assertEqual(self.pending('RET_ONCE').replay_result, 'closed')

    @mute_logger('odoo.addons.omni_shopee_return.models.sale_order_line_return')
    def test_cancelled_after_a_received_return_is_not_done(self):
        replay = self.remembered_and_imported('RET_LATE_CANCEL', 'ORIG_LATE_CANCEL')
        with self.return_detail('RET_LATE_CANCEL', 'ORIG_LATE_CANCEL'):
            return_order = self.integration._shopee_process_return('RET_LATE_CANCEL')  # the cron got it first
        self.assertEqual(return_order.state, 'sale')
        picking = return_order.picking_ids[:1]
        picking.move_ids.quantity = 1
        picking.button_validate()  # the goods are back in the warehouse
        with self.return_detail('RET_LATE_CANCEL', 'ORIG_LATE_CANCEL', status='CANCELLED') as fetch:
            self.perform(replay)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(return_order.state, 'sale')  # cannot be cancelled: its receipt is done
        self.assertPending('RET_LATE_CANCEL', return_order.name)

    def test_confirmed_origin_return_is_never_replayed(self):
        self.make_row('ORIG_CONF', 'confirmed_legacy')
        self.process_return('RET_CONF', 'ORIG_CONF')
        self.assertFalse(self.replay_jobs('RET_CONF'))
        self.assertFalse(self.pending('RET_CONF').processed_at)
        self.assertFalse(self.return_orders('RET_CONF'))

    def test_replay_button_needs_an_accountant_of_the_company(self):
        self.make_row('ORIG_BTN', 'pending_review')
        self.process_return('RET_BTN', 'ORIG_BTN')
        sales = new_test_user(self.env, login='sales_return', groups='base.group_user,sales_team.group_sale_salesman')
        with self.assertRaises(AccessError):
            self.pending('RET_BTN').with_user(sales).action_replay()
        other = self.env['res.company'].create({'name': 'Other Co (returns)'})
        outsider = new_test_user(self.env, login='kt_other_return', groups='base.group_user,account.group_account_user',
                                 company_id=other.id, company_ids=[(6, 0, other.ids)])
        with self.assertRaises(AccessError):
            self.pending('RET_BTN').with_user(outsider).action_replay()
        with self.assertRaises(AccessError):
            self.pending('RET_BTN').with_user(self.accountant).write({'replay_result': 'done'})
