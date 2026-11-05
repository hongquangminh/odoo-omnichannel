# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught,invalid-name
"""Shared fixture of the 9.5b import tests: one Shopee store on a fake Shopee, a fixed clock, a job drain."""
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from odoo.exceptions import UserError

from odoo.addons.omni_core.tests.common import OmniCase
from odoo.addons.queue_job.job import Job

from .. import const, order_sweep
from .fake_shopee import FakeShopee

DAY = 86400
NOW = 1_800_000_000          # 2027-01-15 08:00 UTC
BOUNDS = ('[]', '[)', '(]', '()')
ORDERS = ('desc', 'shuffle')
PAGE_METHOD = '_omni_receive_orders_page'
INTEGRATION_LOGGER = 'odoo.addons.omni_shopee.models.omni_store_import_run'


def as_dt(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)


class ImportCase(OmniCase):

    AUTO_RECOVERY = False       # the tests of 9.5b start (and stop) the recovery of a hold themselves

    def setUp(self):
        super().setUp()
        if hasattr(self, 'fake_adapter_patcher'):
            self.fake_adapter_patcher.stop()
        if not self.AUTO_RECOVERY:
            if 'omni.shopee.import.hold' in self.env:
                hold_cls = type(self.env['omni.shopee.import.hold'])
                auto_recovery = patch.object(hold_cls, '_shopee_auto_recovery', lambda rec: False)
                auto_recovery.start()
                self.addCleanup(auto_recovery.stop)
        self.integration = self.env['omni.store'].create({
            'name': 'Import Reliability Store',
            'channel': 'shopee',
            'state': 'active',
        })
        self.integration.import_enabled = True
        self.clock = NOW
        self.fake = FakeShopee()
        input_record_cls = type(self.env['omni.input.record'])
        for p in (
            patch.object(order_sweep, 'now_ts', side_effect=lambda: self.clock),
            patch.object(input_record_cls, 'process', lambda rec: None),   # no order creation job
        ):
            p.start()
            self.addCleanup(p.stop)
        self._fake_patch = None
        self.use_fake(self.fake)
        self.set_resume(NOW - 3600)

    def use_fake(self, fake):
        if self._fake_patch:
            self._fake_patch.stop()
        self.fake = fake
        self._fake_patch = fake.patch()
        self._fake_patch.start()
        self.addCleanup(lambda: self._fake_patch and self._fake_patch.stop())
        self.addCleanup(self._assert_hooks_ran, fake)

    def _assert_hooks_ran(self, fake):
        """A before_call(N) hook the test never reached means the scenario it describes never happened."""
        self.assertEqual(fake.pending_hooks(), [], 'before_call hooks that never ran (call numbers)')

    # -- resume date --------------------------------------------------------------------------------------
    def set_resume(self, ts):
        self.integration.last_receive_orders_datetime = as_dt(ts)

    def resume_ts(self):
        self.integration.invalidate_recordset(['last_receive_orders_datetime'])
        return order_sweep.utc_ts(self.integration.last_receive_orders_datetime)

    # -- running imports ----------------------------------------------------------------------------------
    def pending_pages(self):
        return self.env['queue.job'].search([
            ('method_name', '=', PAGE_METHOD),
            ('state', '=', 'pending'),
        ], order='id')

    def assertRaises(self, exception, *args, **kwargs):
        if isinstance(exception, type) and issubclass(exception, UserError):
            return unittest.TestCase.assertRaises(self, exception, *args, **kwargs)
        return super().assertRaises(exception, *args, **kwargs)

    def perform(self, job_record):
        job_record.state = 'done'   # before perform: the page enqueues the next one
        return Job.load(self.env, job_record.uuid).perform()

    def drain(self, limit=2000):
        pages = 0
        while True:
            job = self.pending_pages()[:1]
            if not job:
                return pages
            self.perform(job)
            pages += 1
            self.assertLess(pages, limit, 'import run does not end')

    def run_import(self):
        """One scheduled run, all pages, like the cron + job runner."""
        self.assertTrue(self.integration._omni_receive_orders_start())
        return self.drain()

    def run_import_held(self):
        """A run that holds the resume date logs ``Import held`` at ERROR level. It is expected here:
        ``assertLogs`` takes it, so the final gate (which refuses new ERROR lines against the baseline) still
        catches every other error. Any other ERROR on this logger fails the test, ``Import stalled`` too: the
        framework must not blame the connector for a hold the connector asked for."""
        with self.assertLogs(INTEGRATION_LOGGER, level='ERROR') as logs:
            pages = self.run_import()
        self.assertTrue(any('Import held' in line for line in logs.output), logs.output)
        unexpected = [line for line in logs.output if 'Import held' not in line]
        self.assertFalse(unexpected, unexpected)
        return pages

    # -- results ------------------------------------------------------------------------------------------
    def input_file(self, sn):
        return self.env['omni.input.record'].search([
            ('store_id', '=', self.integration.id),
            ('name', '=', sn),
        ])

    def received_status(self, sn):
        file = self.input_file(sn)
        if not file:
            return None
        return file._to_dict().get('order_status')

    def assert_no_loss(self, msg=''):
        """Spec criterion 1: an order whose current status is not in Odoo is still ahead of the resume date."""
        resume = self.resume_ts()
        for order in self.fake.orders.values():
            if order['order_status'] not in const.ORDER_STATUSES_TO_SYNC:
                continue
            if self.received_status(order['order_sn']) != order['order_status']:
                self.assertLessEqual(resume, order['update_time'],
                                     f"{msg} order {order['order_sn']} lost: resume {resume} > "
                                     f"update_time {order['update_time']}")

    def assert_all_received(self, msg=''):
        for order in self.fake.orders.values():
            if order['order_status'] in const.ORDER_STATUSES_TO_SYNC:
                self.assertEqual(self.received_status(order['order_sn']), order['order_status'],
                                 f"{msg} {order['order_sn']}")

    def for_each_variant(self, scenario, bounds=BOUNDS, orders=ORDERS):
        """Run ``scenario(bounds, order)`` once per bound reading x answer order, each in a rolled-back
        savepoint with a fresh fake store."""
        for b in bounds:
            for o in orders:
                with self.subTest(bounds=b, order=o):
                    savepoint = self.env.cr.savepoint()
                    # a fixed seed per variant: hash() of a str changes between processes (PYTHONHASHSEED)
                    self.use_fake(FakeShopee(bounds=b, order=o, seed=BOUNDS.index(b) * 10 + ORDERS.index(o)))
                    self.clock = NOW
                    try:
                        scenario(b, o)
                    finally:
                        savepoint.close(rollback=True)
                        self.env.invalidate_all()
