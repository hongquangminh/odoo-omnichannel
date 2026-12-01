# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError

from ..shopee_api import ShopeeAPIClient
from .ship_cutoff_common import ShipCutoffCase


class TestShipCutoffGoLive(ShipCutoffCase):

    def collector_patch(self, by_window):
        """Fake list_order_sns: ``by_window`` maps window number (1 = newest) to {status: [order_sn]}."""
        seen, calls = [], []

        def fake(time_from, time_to, time_range_field='update_time', order_status=None):
            if time_to not in seen:
                seen.append(time_to)
            calls.append((time_from, time_to, time_range_field, order_status))
            return list(by_window.get(len(seen), {}).get(order_status, [])), 1
        return patch.object(ShopeeAPIClient, 'list_order_sns', side_effect=fake), calls

    def details(self):
        return [
            self.order('D_SHIP', 'SHIPPED', pickup=self.before)['data'],     # already on dev, shipped before
            self.order('D_CONF', 'SHIPPED', pickup=self.after)['data'],      # dev row confirmed_legacy
            self.order('D_ASK', 'SHIPPED', pickup=self.before)['data'],      # dev row import_requested
            self.order('D_OPEN')['data'],
            self.order('D_MULTI', packages=[{'logistics_status': 'LOGISTICS_PICKUP_DONE'},
                                            {'logistics_status': 'LOGISTICS_X'}])['data'],
            dict(self.order('D_UNPAID')['data'], order_status='UNPAID'),
        ]

    def dry_run(self, **kwargs):
        sns = [d['order_sn'] for d in self.details()]
        with patch.object(ShopeeAPIClient, 'list_order_sns', return_value=(sns, 1)), \
                patch.object(ShopeeAPIClient, '_fetch_order_details', return_value=self.details()):
            return self.integration._shopee_ship_cutoff_dry_run(days=14, **kwargs)

    def test_dry_run_modes_on_the_same_orders(self):
        self.InputFile.with_context(omni_skip_create_order=True).create({
            'store_id': self.integration.id, 'name': 'D_SHIP', 'raw_data': {}})
        confirmed = self.make_row('D_CONF', 'confirmed_legacy')
        asked = self.make_row('D_ASK', 'import_requested')
        jobs_before = self.env['queue.job'].search_count([])
        resume = self.integration.last_receive_orders_datetime
        current = self.dry_run(mode='current')
        empty = self.dry_run(mode='empty_production')
        self.assertEqual(current['decisions'], {
            'keep:in_odoo_or_requested': 2, 'skip:confirmed_legacy': 1, 'keep:import': 1,
            'skip:multi_package': 1, 'not_synced_status': 1})
        self.assertEqual(empty['decisions'], {
            'skip:shipped_before_cutoff': 2, 'keep:import': 2, 'skip:multi_package': 1, 'not_synced_status': 1})
        self.assertEqual((current['mode'], empty['mode']), ('current', 'empty_production'))
        self.assertEqual(current['cutoff_utc'], empty['cutoff_utc'])
        self.assertEqual(empty['multi_package_orders'], 1)
        self.assertEqual(empty['unknown_logistics_statuses'], {'LOGISTICS_X': 1})
        self.assertEqual(empty['get_calls'], {'get_order_list': 1, 'get_order_detail': 1})
        self.assertEqual(empty['estimated_import_get_calls'], 1 + 1 + 5)
        # dev data untouched by either mode
        self.assertEqual(self.InputFile.search([('store_id', '=', self.integration.id)]).mapped('name'), ['D_SHIP'])
        self.assertEqual(self.Skipped.search([('store_id', '=', self.integration.id)]), confirmed | asked)
        self.assertEqual((confirmed.state, asked.state), ('confirmed_legacy', 'import_requested'))
        self.assertFalse(self.env['sale.order'].search([('omni_store_id', '=', self.integration.id)]))
        self.assertEqual(self.env['queue.job'].search_count([]), jobs_before)
        self.assertEqual(self.integration.last_receive_orders_datetime, resume)

    def test_dry_run_refuses_a_bad_mode_or_no_cutoff(self):
        with self.assertRaises(UserError):
            self.dry_run(mode='production')
        self.integration.shopee_ship_cutoff_datetime = False
        with self.assertRaises(UserError):
            self.dry_run()

    def test_dry_run_with_a_simulated_cutoff(self):
        self.integration.shopee_ship_cutoff_datetime = False
        result = self.dry_run(cutoff=self.cutoff, mode='empty_production')
        self.assertEqual(result['decisions']['skip:shipped_before_cutoff'], 2)

    def test_dry_run_with_string_cutoff(self):
        self.integration.shopee_ship_cutoff_datetime = False
        cutoff_str = fields.Datetime.to_string(self.cutoff)
        result = self.dry_run(cutoff=cutoff_str, mode='empty_production')
        self.assertEqual(result['decisions']['skip:shipped_before_cutoff'], 2)
        self.assertEqual(result['cutoff_utc'], cutoff_str)
        fixed_str = fields.Datetime.to_string(self.cutoff + timedelta(hours=1))
        res_fixed = self.dry_run(cutoff=fixed_str, mode='empty_production')
        self.assertEqual(res_fixed['decisions']['skip:shipped_before_cutoff'], 3)
        self.assertEqual(res_fixed['cutoff_utc'], fixed_str)
        expected_ts = int(datetime.strptime(fixed_str, '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc).timestamp())
        self.assertEqual(self.integration._shopee_cutoff_ts(fixed_str), expected_ts)
        with self.assertRaises(UserError):
            self.integration._shopee_cutoff_ts(False)

    def test_compute_is_review_overdue_null_first_seen(self):
        row = self.Skipped.new({'state': 'pending_review', 'first_seen': False})
        row._compute_is_review_overdue()
        self.assertFalse(row.is_review_overdue)

    def test_collector_walks_past_empty_windows_to_the_limit(self):
        patcher, calls = self.collector_patch({
            1: {'READY_TO_SHIP': ['W1']}, 3: {'PROCESSED': ['W3']}, 6: {'READY_TO_SHIP': ['W6']},
            7: {'READY_TO_SHIP': ['TOO_OLD']}})
        with patcher:
            result = self.integration._shopee_collect_unshipped(history_days=90)
        self.assertEqual(result['orders'], {'W1': 'READY_TO_SHIP', 'W3': 'PROCESSED', 'W6': 'READY_TO_SHIP'})
        self.assertEqual([(w['READY_TO_SHIP'], w['PROCESSED']) for w in result['windows']],
                         [(1, 0), (0, 0), (0, 1), (0, 0), (0, 0), (1, 0)])
        self.assertEqual({c[2] for c in calls}, {'create_time'})
        self.assertEqual({c[3] for c in calls}, {'READY_TO_SHIP', 'PROCESSED'})

    def test_collector_is_allowed_before_the_cutoff(self):
        self.integration.shopee_ship_cutoff_datetime = fields.Datetime.now() + timedelta(days=1)
        patcher, _calls = self.collector_patch({1: {'PROCESSED': ['EARLY']}})
        with patcher:
            self.assertEqual(self.integration._shopee_collect_unshipped(15)['orders'], {'EARLY': 'PROCESSED'})

    def test_backlog_scan_imports_and_reports(self):
        self.InputFile.with_context(omni_skip_create_order=True).create({
            'store_id': self.integration.id, 'name': 'U_OLD', 'raw_data': {}})
        orders = {'U_NEW': self.order('U_NEW'), 'S_SHIP': self.order('S_SHIP', 'SHIPPED', pickup=self.before)}
        patcher, _calls = self.collector_patch({1: {'READY_TO_SHIP': ['U_OLD', 'U_NEW']}})
        with patcher, patch.object(ShopeeAPIClient, 'receive_order', side_effect=lambda sn: orders.get(sn, {})):
            result = self.integration._shopee_ship_cutoff_backlog_scan(
                30, snapshot_sns=['U_OLD', 'S_SHIP'], legacy_unshipped_sns=['U_NEW', 'L_GONE'])
        self.assertTrue(self.input_file('U_NEW'))
        self.assertEqual(self.row('S_SHIP').reason, 'shipped_before_cutoff')
        self.assertEqual(len(result['windows']), 2)
        self.assertEqual((result['unshipped_on_shopee'], result['unshipped_in_odoo']), (2, 2))
        self.assertTrue(result['balance_ok'])
        self.assertEqual(result['missing_unshipped'], [])
        self.assertEqual(result['missing_from_snapshot'], [])
        self.assertEqual(result['missing_from_legacy_list'], ['L_GONE'])
        self.assertEqual(result['errors'], {})

    def test_backlog_scan_does_not_explain_a_requested_import_that_is_still_missing(self):
        # accountant asked to import it, the fetch came back empty: no order in Odoo, so it must show as missing
        self.make_row('U_ASK', 'import_requested')
        patcher, _calls = self.collector_patch({1: {'READY_TO_SHIP': ['U_ASK']}})
        with patcher, patch.object(ShopeeAPIClient, 'receive_order', return_value={}):
            result = self.integration._shopee_ship_cutoff_backlog_scan(30, snapshot_sns=['U_ASK'])
        self.assertFalse(result['balance_ok'])
        self.assertEqual(result['unshipped_skipped'], {})
        self.assertEqual(result['missing_unshipped'], ['U_ASK'])
        self.assertEqual(result['missing_from_snapshot'], ['U_ASK'])

    def test_backlog_scan_refused_before_the_cutoff(self):
        self.integration.shopee_ship_cutoff_datetime = fields.Datetime.now() + timedelta(days=1)
        with self.assertRaises(UserError):
            self.integration._shopee_ship_cutoff_backlog_scan(15)

    def test_backlog_scan_can_commit_each_order(self):
        orders = {'U_1': self.order('U_1'), 'U_2': self.order('U_2')}
        patcher, _calls = self.collector_patch({1: {'READY_TO_SHIP': ['U_1', 'U_2']}})
        with patcher, patch.object(ShopeeAPIClient, 'receive_order', side_effect=lambda sn: orders.get(sn, {})), \
                patch.object(self.env.cr, 'commit') as mock_commit:
            self.integration._shopee_ship_cutoff_backlog_scan(30)
            self.assertEqual(mock_commit.call_count, 0)
        orders2 = {'U_3': self.order('U_3'), 'U_4': self.order('U_4')}
        patcher2, _calls2 = self.collector_patch({1: {'READY_TO_SHIP': ['U_3', 'U_4']}})
        with patcher2, patch.object(ShopeeAPIClient, 'receive_order', side_effect=lambda sn: orders2.get(sn, {})), \
                patch.object(self.env.cr, 'commit') as mock_commit:
            self.integration._shopee_ship_cutoff_backlog_scan(30, commit_each=True)
            self.assertEqual(mock_commit.call_count, 2)

    def test_preflight(self):
        self.assertTrue(self.integration._shopee_ship_cutoff_preflight())
        self.InputFile.with_context(omni_skip_create_order=True).create({
            'store_id': self.integration.id, 'name': 'ALREADY', 'raw_data': {}})
        with self.assertRaises(UserError):
            self.integration._shopee_ship_cutoff_preflight()

    def test_preflight_needs_the_cutoff_and_import_off(self):
        self.integration.receive_orders_cron_id_active = True
        with self.assertRaises(UserError):
            self.integration._shopee_ship_cutoff_preflight()
        self.integration.receive_orders_cron_id_active = False
        self.integration.shopee_ship_cutoff_datetime = False
        with self.assertRaises(UserError):
            self.integration._shopee_ship_cutoff_preflight()

    def test_go_live_enable(self):
        self.integration._shopee_go_live_enable_import()
        self.assertTrue(self.integration.receive_orders_cron_id_active)
        early = self.env['omni.store'].create({
            'name': 'Early', 'channel': 'shopee', 'state': 'active', 'orders_cut_off_datetime': False})
        early.shopee_ship_cutoff_datetime = fields.Datetime.now() + timedelta(days=1)
        with self.assertRaises(UserError):
            early._shopee_go_live_enable_import()
        self.assertFalse(early.receive_orders_cron_id_active)

    def test_preflight_checks_the_resume_date(self):
        cutoff = self.integration.shopee_ship_cutoff_datetime
        self.integration.last_receive_orders_datetime = cutoff - timedelta(days=14)
        self.assertTrue(self.integration._shopee_ship_cutoff_preflight())
        for edge in (cutoff, cutoff - timedelta(days=30)):          # both limits are inclusive
            self.integration.last_receive_orders_datetime = edge
            self.assertTrue(self.integration._shopee_ship_cutoff_preflight(), edge)
        self.integration.last_receive_orders_datetime = cutoff + timedelta(seconds=1)
        with self.assertRaises(UserError):
            self.integration._shopee_ship_cutoff_preflight()
        self.integration.last_receive_orders_datetime = cutoff - timedelta(days=30, seconds=1)
        with self.assertRaises(UserError):
            self.integration._shopee_ship_cutoff_preflight()
