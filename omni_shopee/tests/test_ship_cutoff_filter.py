# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import timedelta
from unittest.mock import PropertyMock, patch

from odoo import fields
from odoo.exceptions import UserError

from ..shopee_api import ShopeeAPIClient
from .ship_cutoff_common import ShipCutoffCase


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
