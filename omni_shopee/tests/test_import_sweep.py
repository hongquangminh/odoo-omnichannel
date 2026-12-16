# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
import math
import os
import random
from unittest.mock import patch

from odoo.addons.queue_job.exception import RetryableJobError

from .. import const
from ..exceptions import ShopeeResponseFormatError
from ..shopee_api import ShopeeAPIClient
from .import_reliability_common import DAY, NOW, INTEGRATION_LOGGER, ImportCase


class TestImportSweep(ImportCase):

    def spread(self, count, start, end, prefix='O'):
        step = max(1, (end - start) // max(count, 1))
        for i in range(count):
            self.fake.add(f'{prefix}{i:05d}', start + i * step)

    # scenario 1, criterion 8
    def test_steady_state_is_one_list_call(self):
        def scenario(_b, _o):
            self.set_resume(NOW - 300)
            self.spread(53, NOW - 299, NOW)          # step 5 s: the newest order is at NOW - 39
            self.run_import()
            self.assertEqual(self.fake.count('get_order_list'), 1)
            self.assert_all_received()
            newest = max(o['update_time'] for o in self.fake.orders.values())
            self.assertEqual(newest, NOW - 39)
            self.assertEqual(self.resume_ts(), NOW - 300)  # run end NOW - margin is not later: kept
        self.for_each_variant(scenario)

    def test_resume_moves_to_the_run_end_minus_the_margin(self):
        self.set_resume(NOW - 3600)
        self.spread(53, NOW - 3599, NOW)
        self.run_import()
        self.assertEqual(self.resume_ts(), NOW - const.ORDER_LIST_RUN_END_MARGIN)

    def test_an_order_listed_late_is_read_by_the_next_run(self):
        self.set_resume(NOW - 3600)
        self.spread(53, NOW - 299, NOW)
        self.run_import()
        self.fake.add('LATE', NOW - 100)
        self.clock = NOW + 600
        self.run_import()
        self.assert_all_received()

    def test_an_empty_run_resumes_at_the_same_contract(self):
        self.set_resume(NOW - 3600)
        self.run_import()
        self.assertEqual(self.resume_ts(), NOW - const.ORDER_LIST_RUN_END_MARGIN)

    # scenario 2, criterion 3
    def test_350_orders_no_cursor(self):
        def scenario(_b, _o):
            self.set_resume(NOW - 10 * 3600)
            self.spread(350, NOW - 10 * 3600, NOW)
            self.run_import()
            self.assert_all_received()
            self.assertTrue(all(not p.get('cursor') for p in self.fake.list_params()))
        self.for_each_variant(scenario)

    # scenario 3 (path F): an order already read is updated during the run
    def test_read_order_updated_mid_run(self):
        def scenario(_b, _o):
            self.set_resume(NOW - 10 * 3600)
            self.spread(350, NOW - 10 * 3600, NOW)
            self.fake.before_call(6, lambda f: f.update('O00349', NOW + 5))
            self.fake.before_call(6, lambda f: setattr(self, 'clock', NOW + 6))  # noqa: B010
            self.run_import()
            self.assert_no_loss('after run 1')
            self.clock = NOW + 600
            self.run_import()
            self.assert_all_received('after run 2')
        self.for_each_variant(scenario)

    # scenario 4 (path B): an order not read yet is updated during the run
    def test_unread_order_updated_mid_run(self):
        def scenario(_b, _o):
            self.set_resume(NOW - 10 * 3600)
            self.spread(350, NOW - 10 * 3600, NOW)
            self.fake.before_call(3, lambda f: f.update('O00001', NOW + 5))
            self.run_import()
            self.assert_no_loss('after run 1')
            self.clock = NOW + 600
            self.run_import()
            self.assert_all_received('after run 2')
        self.for_each_variant(scenario)

    # scenario 5 (path C) and 12: details newer than t0 are dropped, the run goes on
    def test_whole_window_updated_before_details(self):
        def scenario(_b, _o):
            self.set_resume(NOW - 300)
            self.spread(20, NOW - 299, NOW)
            self.fake.before_call(2, lambda f: [f.update(sn, NOW + 3) for sn in list(f.orders)])
            self.run_import()
            self.assertFalse(any(self.input_file(sn) for sn in self.fake.orders))
            self.assertLessEqual(self.resume_ts(), NOW + 3)
            self.clock = NOW + 600
            self.run_import()
            self.assert_all_received()
        self.for_each_variant(scenario)

    # scenario 6
    def test_detail_missing_once_is_fetched_again(self):
        self.spread(10, NOW - 3000, NOW)
        self.fake.drop_details['O00003'] = 1
        self.run_import()
        self.assert_all_received()

    # scenario 7, criterion 5 (path D)
    def test_detail_missing_twice_stops_the_run(self):
        self.spread(10, NOW - 3000, NOW)
        resume = self.resume_ts()
        self.fake.drop_details['O00003'] = math.inf
        self.assertTrue(self.integration._omni_receive_orders_start())
        with self.assertRaises(RetryableJobError):
            self.perform(self.pending_pages()[:1])
        self.assertFalse(any(self.input_file(sn) for sn in self.fake.orders))
        self.assertEqual(self.resume_ts(), resume)
        asked = [p for op, p in self.fake.calls if op == 'get_order_detail'
                 and 'O00003' in p['order_sn_list'].split(',')]
        self.assertEqual(len(asked), 2)             # once, then once more, never a third time

    def test_malformed_order_detail_stops_the_import_before_cursor_advance(self):
        self.fake.add('TEST-ORDER', NOW - 60)
        resume = self.resume_ts()

        def request(client, operation, *args, **kwargs):
            if operation == 'get_order_detail':
                return {'order_list': [{'order_sn': 'OTHER-ORDER'}]}
            return self.fake.request(client, operation, *args, **kwargs)

        with patch.object(ShopeeAPIClient, '_shopee_request', new=request):
            self.assertTrue(self.integration._omni_receive_orders_start())
            with self.assertRaises(ShopeeResponseFormatError):
                self.perform(self.pending_pages()[:1])
        self.assertEqual(self.resume_ts(), resume)
        self.assertFalse(self.input_file('TEST-ORDER'))

    def test_malformed_order_list_stops_the_import_before_cursor_advance(self):
        """The valid empty page is test_an_empty_run_resumes_at_the_same_contract: there the date moves."""
        resume = self.resume_ts()
        for page in ({}, {'order_list': []}, {'order_list': [{}], 'more': False}):
            with self.subTest(page=page), patch.object(ShopeeAPIClient, '_shopee_request', return_value=page):
                with self.assertRaises(ShopeeResponseFormatError):
                    self.assertTrue(self.integration._omni_receive_orders_start())
                    self.perform(self.pending_pages()[:1])
                self.assertEqual(self.resume_ts(), resume)

    # scenario 8, criterion 4 (path E)
    def test_forty_day_backlog_is_swept_without_cut(self):
        self.set_resume(NOW - 40 * DAY)
        self.spread(400, NOW - 40 * DAY, NOW)
        with self.assertLogs(INTEGRATION_LOGGER, level='WARNING') as logs:
            self.run_import()
        self.assert_all_received()
        for p in self.fake.list_params():
            self.assertLessEqual(p['time_to'] - p['time_from'], const.ORDER_LIST_MAX_DAYS_RANGE * DAY)
        self.assertTrue(any('run.backlog' in line for line in logs.output))

    # scenario 10: many orders in one second at a window boundary, exclusive bounds
    def test_crowded_boundary_second(self):
        def scenario(_b, _o):
            self.set_resume(NOW - 4000)
            for i in range(90):
                self.fake.add(f'E{i:03d}', NOW - 2000)
            self.spread(300, NOW - 4000, NOW)
            self.run_import()
            self.assert_all_received()
        self.for_each_variant(scenario, bounds=('()', '[)', '(]'))

    # scenario 11: non-monotonic answer ([100, 98] then 99)
    def test_non_monotonic_answer_order(self):
        self.use_fake(type(self.fake)(order='shuffle', seed=7))
        self.set_resume(NOW - 200)
        for ts in (NOW - 100, NOW - 98, NOW - 99):
            self.fake.add(f'T{ts}', ts)
        self.run_import()
        self.assert_all_received()
        # the premise: some answer really was not in descending update_time order
        self.assertTrue(any([t for _sn, t in answer] != sorted((t for _sn, t in answer), reverse=True)
                            for answer in self.fake.answers))

    # scenario 13 is in test_import_run_guard (legacy token); scenario 14
    def test_three_runs_with_updates_in_between(self):
        def scenario(_b, _o):
            self.set_resume(NOW - 6 * 3600)
            self.spread(250, NOW - 6 * 3600, NOW)
            for run in range(3):
                victims = [f'O{(run * 37 + k) % 250:05d}' for k in range(5)]
                self.fake.before_call(len(self.fake.calls) + 2,
                                      lambda f, v=victims, t=self.clock: [f.update(sn, t + 2) for sn in v])
                self.run_import()
                self.assert_no_loss(f'run {run}')
                self.clock += 900
            self.run_import()
            self.assert_all_received()
        self.for_each_variant(scenario)

    # scenario 15: seeded random runs
    def test_random_runs_keep_the_invariant(self):
        rng = random.Random(9512)
        self.set_resume(NOW - 2 * DAY)
        self.spread(600, NOW - 2 * DAY, NOW)
        # Intentionally 25 rounds in PR CI; nightly keeps 200 with the same seed and assertions.
        for run in range(int(os.getenv('OMNI_FUZZ_RUNS', '200'))):
            for _k in range(rng.randint(0, 4)):
                sn = f'O{rng.randrange(600):05d}'
                when = len(self.fake.calls) + rng.randint(1, 4)
                self.fake.before_call(when, lambda f, s=sn: f.update(s, self.clock + 1))
            if run % 50 == 0:
                for _k in range(rng.randint(1, 30)):
                    self.fake.add(f'N{run:03d}{_k:02d}', self.clock - rng.randint(0, 200))
            self.run_import()
            self.assert_no_loss(f'run {run}')
            self.clock += rng.randint(60, 600)
        while self.fake.hooks:
            self.run_import()
            self.clock += 600
        self.run_import()
        self.assert_all_received()

    # Review Focus 1
    def test_future_resume_date_ends_the_run(self):
        self.set_resume(NOW + 3600)
        self.run_import()
        self.assertEqual(self.fake.count('get_order_list'), 0)
        self.assertFalse(self.integration.shopee_import_run_id)

    # Review Focus 2
    def test_detail_without_update_time_counts_as_t0(self):
        self.fake.add('NOUPD', NOW - 100)
        real = ShopeeAPIClient._fetch_order_details

        def strip(client, sns):
            return [{k: v for k, v in d.items() if k != 'update_time'} for d in real(client, sns)]
        # patch the client class: integration.adapter is the framework wrapper (integration/tools.py Adapter)
        with patch.object(ShopeeAPIClient, '_fetch_order_details', autospec=True, side_effect=strip):
            self.run_import()
        self.assertTrue(self.input_file('NOUPD'))
        self.assertEqual(self.resume_ts(), NOW - const.ORDER_LIST_RUN_END_MARGIN)
