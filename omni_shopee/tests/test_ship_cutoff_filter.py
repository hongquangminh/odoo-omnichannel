# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import timedelta
from unittest.mock import PropertyMock, patch

from odoo import fields
from odoo.exceptions import UserError, ValidationError

from ..shopee_api import ShopeeAPIClient
from .import_reliability_common import ImportCase
from .ship_cutoff_common import B5_CUTOFF_UTC, B5_LOCAL_DAY, B5_PREVIOUS_DAY, ShipCutoffCase


class TestShipCutoffFilter(ShipCutoffCase):

    def filter(self, *orders, **ctx):
        return self.integration.with_context(**ctx)._omni_filter_received_orders(list(orders))

    def kept_ids(self, *orders, **ctx):
        return [o['id'] for o in self.filter(*orders, **ctx)]

    def test_mixed_batch(self):
        kept = self.kept_ids(
            self.order('SHIP_BEFORE', 'SHIPPED', pickup=self.before),
            self.order('UNSHIPPED'),
            self.order('SHIP_AFTER', 'SHIPPED', pickup=self.after),
            self.order('DONE_NO_PICKUP', 'COMPLETED', pickup=0),
        )
        self.assertEqual(kept, ['UNSHIPPED', 'SHIP_AFTER'])
        self.assertRecordValues(
            self.row('SHIP_BEFORE'), [{'reason': 'shipped_before_cutoff', 'state': 'auto_legacy'}]
        )
        self.assertRecordValues(
            self.row('DONE_NO_PICKUP'), [{'reason': 'unknown_ship_time', 'state': 'pending_review'}]
        )
        self.assertFalse(self.row('UNSHIPPED') | self.row('SHIP_AFTER'))

    def test_no_cutoff_keeps_everything(self):
        self.integration.shopee_ship_cutoff_datetime = False
        self.assertEqual(self.kept_ids(self.order('A', 'SHIPPED', pickup=self.before)), ['A'])
        self.assertFalse(self.row('A'))

    def test_order_already_in_odoo_is_kept(self):
        self.InputFile.with_context(omni_skip_create_order=True).create({
            'store_id': self.integration.id, 'name': 'HAS_FILE', 'raw_data': {}})
        partner = self.env['res.partner'].create({'name': 'Buyer'})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'omni_store_id': self.integration.id,
        })
        order._omni_create_mapping(self.integration, 'HAS_ORDER')
        kept = self.kept_ids(self.order('HAS_FILE', 'SHIPPED', pickup=self.before),
                             self.order('HAS_ORDER', 'SHIPPED', pickup=self.before))
        self.assertEqual(kept, ['HAS_FILE', 'HAS_ORDER'])
        self.assertFalse(self.row('HAS_FILE') | self.row('HAS_ORDER'))

    def test_second_pass_updates_the_same_row(self):
        self.filter(self.order('TWICE', 'SHIPPED', pickup=self.before))
        first_seen = self.row('TWICE').first_seen
        self.filter(self.order('TWICE', 'COMPLETED', pickup=self.before))
        self.assertEqual(len(self.row('TWICE')), 1)
        self.assertEqual(self.row('TWICE').order_status, 'COMPLETED')
        self.assertEqual(self.row('TWICE').first_seen, first_seen)

    def test_confirmed_legacy_stays_skipped(self):
        row = self.make_row('LOCKED', 'confirmed_legacy')
        late = self.order('LOCKED', 'SHIPPED', pickup=self.after)  # Shopee changed the pickup time
        self.assertEqual(self.kept_ids(late), [])
        self.assertEqual(row.state, 'confirmed_legacy')
        self.assertEqual(row.order_status, 'SHIPPED')

    def test_import_requested_row_is_kept(self):
        self.make_row('ASKED', 'import_requested')
        self.assertEqual(self.kept_ids(self.order('ASKED', 'SHIPPED', pickup=self.before)), ['ASKED'])

    def test_auto_row_kept_when_shopee_data_changes(self):
        row = self.make_row('FIXED', 'auto_legacy')
        self.assertEqual(self.kept_ids(self.order('FIXED', 'SHIPPED', pickup=self.after)), ['FIXED'])
        self.assertRecordValues(row, [{'state': 'import_requested', 'import_requested_by': False}])
        self.assertTrue(row.import_requested_at)

    def test_created_after_cutoff_and_late_shipped_is_kept(self):
        self.assertEqual(self.kept_ids(self.order('NEW', 'SHIPPED', pickup=0, created=self.cut_ts + 10)), ['NEW'])

    def test_ordered_2350_shipped_2355_seen_after_cutoff_is_skipped(self):
        late = self.order('LATE', 'SHIPPED', pickup=self.cut_ts - 300, created=self.cut_ts - 600)
        self.assertEqual(self.kept_ids(late), [])
        self.assertFalse(self.input_file('LATE'))
        self.assertEqual(self.row('LATE').reason, 'shipped_before_cutoff')

    def test_bulk_import_path(self):
        orders = [self.order('B_SKIP', 'SHIPPED', pickup=self.before), self.order('B_KEEP')]
        with patch.object(ShopeeAPIClient, 'receive_orders', return_value=(orders, None)):
            run = self.integration._omni_import_open_run()
            run._omni_import_run_page(1)
        self.assertTrue(self.input_file('B_KEEP'))
        self.assertFalse(self.input_file('B_SKIP'))
        self.assertEqual(self.row('B_SKIP').state, 'auto_legacy')

    def test_gate_blocks_bulk_import_and_holds_the_resume_date(self):
        self.integration.shopee_ship_cutoff_datetime = fields.Datetime.now() + timedelta(days=1)
        resume = self.integration.last_receive_orders_datetime
        orders = [self.order('G1'), self.order('G2', 'SHIPPED', pickup=self.before)]
        with patch.object(ShopeeAPIClient, 'receive_orders', return_value=(orders, None)):
            run = self.integration._omni_import_open_run()
            with self.assertRaises(UserError):
                run._omni_import_run_page(1)
        self.assertFalse(self.input_file('G1') | self.input_file('G2'))
        self.assertFalse(self.row('G1') | self.row('G2'))
        self.assertEqual(self.integration.last_receive_orders_datetime, resume)

    def test_fetch_by_id_path(self):
        with patch.object(ShopeeAPIClient, 'receive_order',
                          return_value=self.order('BY_ID', 'SHIPPED', pickup=self.before)):
            self.assertFalse(self.integration._omni_import_order('BY_ID'))
        self.assertEqual(self.row('BY_ID').state, 'auto_legacy')
        self.integration.shopee_ship_cutoff_datetime = fields.Datetime.now() + timedelta(days=1)
        with patch.object(ShopeeAPIClient, 'receive_order', return_value=self.order('BY_ID_EARLY')):
            with self.assertRaises(UserError):
                self.integration._omni_import_order('BY_ID_EARLY')
        self.assertFalse(self.input_file('BY_ID_EARLY'))

    def test_webhook_path_runs_the_filter_in_the_job(self):
        with patch.object(type(self.integration), 'is_order_import_enabled', new_callable=PropertyMock,
                          return_value=True):
            self.integration._shopee_process_order_status_webhook('HOOK', 'SHIPPED')
        job = self.jobs('_omni_import_order', 'HOOK')
        self.assertEqual(len(job), 1)
        with patch.object(ShopeeAPIClient, 'receive_order',
                          return_value=self.order('HOOK', 'SHIPPED', pickup=self.before)):
            self.perform(job)
        self.assertFalse(self.input_file('HOOK'))
        self.assertEqual(self.row('HOOK').state, 'auto_legacy')

    def test_creation_date_cutoff_is_not_used(self):
        with patch.object(type(self.integration), 'is_order_import_enabled', new_callable=PropertyMock,
                          return_value=True), \
                patch.object(type(self.integration), '_omni_import_order_if_eligible',
                             return_value=('queued', self.env['omni.input.record'], '')) as fetch:
            self.integration._shopee_process_order_status_webhook('OLD_ORDER', 'READY_TO_SHIP')
        fetch.assert_called_once_with('OLD_ORDER', 'READY_TO_SHIP', None)

    def test_legacy_order_sources(self):
        self.make_row('L_AUTO', 'auto_legacy')
        self.make_row('L_CONF', 'confirmed_legacy')
        self.make_row('L_REVIEW', 'pending_review')
        self.make_row('L_ASKED', 'import_requested')
        self.assertEqual(self.integration._shopee_legacy_order_sources(),
                         {'L_AUTO': 'auto', 'L_CONF': 'confirmed'})

    def test_dense_window_recovery_with_shipped_before_cutoff_order(self):
        """Spec 9.1 / 9.5: an order shipped before cutoff resolves line with skipped_9_1 and releases hold."""
        t0 = int(fields.Datetime.to_datetime(self.cutoff).timestamp())
        today = fields.Date.today()
        self.integration.sudo().write({'shopee_orders_since': today, 'shopee_order_history_floor': today})
        hold = self.env['omni.shopee.import.hold'].sudo().create({
            'store_id': self.integration.id,
            'run_id': 'run_dense_cutoff',
            't0': t0,
            'state': 'held',
        })
        line = self.env['omni.shopee.import.hold.line'].sudo().create({
            'hold_id': hold.id,
            'lo': self.before,
            'hi': self.before,
            'order_status': 'SHIPPED',
            'state': 'open',
            'recovery_phase': 'done',
            'recovery_pass_id': 'pass_1',
            'pin_orders_since': today,
            'pin_history_floor': today,
        })
        order_sn = 'DENSE_CUTOFF_1'
        order_data = self.order(order_sn, 'SHIPPED', pickup=self.before)
        detail = order_data['data']
        fake_adapter = type('FakeAdapter', (), {
            'order_data_from_detail': lambda self_adapt, d, t: order_data,
        })()
        outcome, error = line._shopee_import(self.integration, fake_adapter, detail, t0)
        self.assertEqual(outcome, 'skipped_9_1')
        self.assertFalse(error)
        row = self.row(order_sn)
        self.assertTrue(row)
        self.assertEqual(row.reason, 'shipped_before_cutoff')

        self.env['omni.shopee.import.hold.candidate'].sudo().create({
            'line_id': line.id,
            'pass_id': 'pass_1',
            'order_sn': order_sn,
            'from_history': True,
            'outcome': outcome,
            'update_time': self.before,
        })
        line._shopee_recovery_evaluate()
        self.assertEqual(line.state, 'resolved')
        self.assertEqual(hold.state, 'resolved')


class TestCreationCutover(ShipCutoffCase):
    """Exercise the same cutoff at each order import entry point."""

    def setUp(self):
        super().setUp()
        self.integration.write({
            'shopee_ship_cutoff_datetime': False,
            'orders_cut_off_datetime': B5_CUTOFF_UTC,
        })
        self.old = self.order('B5-BEFORE', created=1798736399)
        self.new = self.order('B5-AT', created=1798736400)

    def test_polling_filters_creation_time_even_with_later_update(self):
        """A late cancellation of an old order does not create input."""
        self.old['data']['order_status'] = 'CANCELLED'
        self.assertEqual(self.integration._omni_filter_received_orders([self.old, self.new]), [self.new])
        self.assertEqual(self.row('B5-BEFORE').reason, 'before_cutover')

    def test_webhook_queue_then_create_exact_boundary(self):
        """Process both the webhook import and the downstream sale creation job."""
        store = self.integration
        store.import_enabled = True
        self.new['data'].update(
            order_status='READY_TO_SHIP', currency=store.company_id.currency_id.name,
            recipient_address={'name': 'Synthetic Buyer'}, item_list=[],
        )
        with patch.object(ShopeeAPIClient, 'get_order_detail', return_value=self.old['data']):
            store._shopee_process_order_status_webhook('B5-BEFORE', 'READY_TO_SHIP')
        self.assertFalse(self.jobs('_omni_import_order', 'B5-BEFORE'))
        self.assertEqual(self.row('B5-BEFORE').state, 'cutover_legacy')
        with patch.object(ShopeeAPIClient, 'get_order_detail', return_value=self.new['data']), \
             patch.object(ShopeeAPIClient, 'receive_order', return_value=self.new):
            store._shopee_process_order_status_webhook('B5-AT', 'READY_TO_SHIP')
            import_job = self.jobs('_omni_import_order', 'B5-AT')
            self.assertEqual(len(import_job), 1)
            self.perform(import_job)
            record = self.input_file('B5-AT')
            create_job = self.env['queue.job'].search([
                ('identity_key', '=', f'omni-create-order-{record.id}'),
            ])
            self.assertEqual(len(create_job), 1)
            self.perform(create_job)
        self.assertFalse(self.input_file('B5-BEFORE'))
        self.assertEqual(self.input_file('B5-AT').order_id.date_order, store.orders_cut_off_datetime)
        self.assertFalse(self.env['sale.order'].search([
            ('omni_store_id', '=', store.id), ('date_order', '<', store.orders_cut_off_datetime),
        ]))

    def test_recovery_reports_skipped_and_manual_import_cannot_reopen(self):
        """Keep legacy rows locked even when a recovery or operator retries."""
        store = self.integration
        recovery = self.env['omni.shopee.import.hold.line']
        with patch.object(ShopeeAPIClient, '_attach_order_escrow') as escrow:
            outcome = recovery._shopee_import(store, store.adapter, self.old['data'], 1798736400)
            escrow.assert_not_called()
        self.assertEqual(outcome, ('skipped_9_1', False))
        at_boundary = dict(self.new['data'], order_sn='B5-RECOVERY-AT')
        with patch.object(ShopeeAPIClient, '_attach_order_escrow'):
            self.assertEqual(recovery._shopee_import(store, store.adapter, at_boundary, 1798736400),
                             ('imported', False))
        self.assertTrue(self.input_file('B5-RECOVERY-AT'))
        skipped = self.row('B5-BEFORE')
        with patch.object(ShopeeAPIClient, 'receive_order') as receive:
            skipped.action_import_order()
            receive.assert_not_called()
        with patch.object(ShopeeAPIClient, 'receive_order', side_effect=[self.old, self.new]):
            self.assertFalse(store._omni_import_order('B5-BEFORE'))
            self.assertTrue(store._omni_import_order('B5-AT'))
        self.assertEqual(skipped.state, 'cutover_legacy')

    def test_invalid_create_time_fails_closed_on_import_and_webhook(self):
        """Reject invalid raw creation values before enrichment or queueing."""
        store = self.integration
        store.import_enabled = True
        for index, value in enumerate((None, 0, '1798736400', -1, True, 1798736400.5)):
            with self.subTest(value=value):
                sn = f'B5-UNKNOWN-{index}'
                detail = dict(self.new['data'], order_sn=sn, create_time=value)
                if value is None:
                    del detail['create_time']
                with patch.object(ShopeeAPIClient, '_fetch_order_details', return_value=[detail]), \
                     patch.object(ShopeeAPIClient, '_attach_order_escrow') as escrow:
                    self.assertFalse(store._omni_import_order(sn))
                    store._shopee_process_order_status_webhook(sn, 'READY_TO_SHIP')
                    escrow.assert_not_called()
                self.assertFalse(store._omni_filter_received_orders([{'id': sn, 'data': detail}]))
                self.assertFalse(self.jobs('_omni_import_order', sn))
                self.assertEqual(self.row(sn).reason, 'unknown_create_time')
                self.assertEqual(self.row(sn).state, 'pending_review')

    def test_explicit_review_can_reopen_unknown_time_only(self):
        """Allow a confirmed review of missing data without bypassing a proven legacy timestamp."""
        store = self.integration
        sn = 'B5-REVIEWED'
        detail = {'order_sn': sn, 'order_status': 'READY_TO_SHIP'}
        self.assertEqual(store._shopee_cutover_gate(detail, sn), 'unknown_create_time')
        skipped = self.row(sn)
        with patch.object(fields.Datetime, 'now', return_value=B5_CUTOFF_UTC + timedelta(days=1)), \
             patch.object(ShopeeAPIClient, '_fetch_order_details', return_value=[detail]), \
             patch.object(ShopeeAPIClient, '_attach_order_escrow'):
            skipped.action_import_order()
        self.assertTrue(self.input_file(sn))
        detail['create_time'] = 1798736399
        self.assertEqual(store._shopee_cutover_gate(detail, sn), 'before_cutover')
        self.assertEqual(skipped.state, 'cutover_legacy')

    def test_direct_input_and_job_are_gated_even_with_existing_raw_input(self):
        """Reject legacy records that bypassed the batch filter."""
        store = self.integration
        self.assertFalse(store._omni_create_input_record(self.old))
        record = self.InputFile.with_context(omni_skip_create_order=True).create({
            'store_id': store.id, 'name': 'B5-BEFORE', 'raw_data': self.old['data'],
        })
        self.assertFalse(store._omni_create_order_from_input(record))
        self.assertFalse(record.order_id)
        store.orders_cut_off_datetime = False
        self.assertTrue(store._omni_filter_received_orders([self.old]))

    def test_refresh_revalidates_raw_input_before_creating_sale(self):
        """Protect the job if the refreshed raw detail changes after enqueue."""
        store = self.integration
        record = store._omni_create_input_record(self.new)
        refresh = dict(self.new, data=dict(self.new['data'], create_time=1798736399))
        with patch.object(ShopeeAPIClient, 'receive_order', return_value=refresh):
            self.assertFalse(store._omni_create_order_from_input(record))
        self.assertEqual(self.row('B5-AT').reason, 'before_cutover')

    def test_repeated_cutoff_skips_share_one_row(self):
        """Keep one audit row when cron and webhook repeatedly see the same order."""
        store = self.integration
        store.import_enabled = True
        with patch.object(ShopeeAPIClient, 'get_order_detail', return_value=self.old['data']):
            for _ in range(25):
                store._shopee_process_order_status_webhook('B5-BEFORE', 'READY_TO_SHIP')
                self.assertFalse(store._omni_filter_received_orders([self.old]))
        self.assertEqual(len(self.row('B5-BEFORE')), 1)
        self.assertFalse(self.input_file('B5-BEFORE'))

    def test_start_date_and_shipping_cutoff_constraints(self):
        """Use the shop-local day and enforce mutually exclusive cutoffs."""
        self.integration.write({'shop_tz': 'Asia/Ho_Chi_Minh', 'shopee_orders_since': B5_LOCAL_DAY})
        with self.assertRaises(ValidationError):
            self.integration.shopee_orders_since = B5_PREVIOUS_DAY
        with self.assertRaises(ValidationError):
            self.integration.shopee_ship_cutoff_datetime = B5_CUTOFF_UTC


class TestCutoverImportRun(ImportCase):
    """The real update-time cron includes the boundary with its overlap."""

    def test_update_time_cron_at_cutoff(self):
        """Include the exact boundary in the update-time window."""
        self.integration.orders_cut_off_datetime = B5_CUTOFF_UTC
        self.set_resume(1798736400)
        self.clock = 1798736460
        self.fake.add('B5-CRON-OLD', 1798736401, status='CANCELLED', create_time=1798736399)
        self.fake.add('B5-CRON-AT', 1798736400, status='READY_TO_SHIP', create_time=1798736400)
        self.run_import()
        self.assertFalse(self.input_file('B5-CRON-OLD'))
        self.assertTrue(self.input_file('B5-CRON-AT'))
        row = self.env['omni.shopee.order.skipped'].search([
            ('store_id', '=', self.integration.id), ('order_sn', '=', 'B5-CRON-OLD'),
        ])
        self.assertEqual(row.reason, 'before_cutover')
