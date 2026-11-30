# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access
"""Synthetic benchmark of a September-sized fee invoice (18,880 itemised rows, invented data only).

Excluded from every normal run (``-standard``): start it by hand, on a separate database, with
``--test-tags /omni_shopee_invoice:omni_invoice_bench``. The test reports wall time, SQL query count and the
process peak resident memory after each step; it fails (stopping the run) when a step needs more than 300 s or the
process more than 2 GB, so a regression is not optimised blindly.
"""

import logging
import resource
import time

from odoo.tests import tagged

from .common import USERNAME, ShopeeInvoiceCase
from .itemised_fixtures import build_itemised_xlsx

_logger = logging.getLogger(__name__)

ROWS_PER_TYPE = (6293, 6293, 6294)  # 18,880 rows in total
FEE_TYPES = ('commission', 'service', 'transaction')
ROW_AMOUNT = 108000  # incl. 8 % VAT: net 100,000 + tax 8,000, so every type total splits exactly
NUMBER = '1999999'
STEP_SECONDS_LIMIT = 300
PEAK_RSS_LIMIT_MB = 2048


def _rss_mb(peak=True):
    """Process resident memory in MB: the high-water mark (``peak``) or the current value."""
    if peak:
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024  # Linux reports kilobytes
    with open('/proc/self/statm', encoding='ascii') as statm:
        return int(statm.read().split()[1]) * resource.getpagesize() / (1024 * 1024)


@tagged('-standard', 'post_install', '-at_install', 'omni_invoice_bench')
class TestInvoiceLargeBenchmark(ShopeeInvoiceCase):

    def _measure(self, results, label, func):
        cr = self.env.cr
        queries, started = cr.sql_log_count, time.perf_counter()
        value = func()
        seconds = time.perf_counter() - started
        results.append((label, seconds, cr.sql_log_count - queries, _rss_mb(), _rss_mb(peak=False)))
        _logger.info('BENCH %-34s %8.1f s %9d queries  peak %7.0f MB  now %7.0f MB', *results[-1])
        self.assertLess(seconds, STEP_SECONDS_LIMIT, f'{label} took {seconds:.0f} s: stop and report')
        self.assertLess(results[-1][3], PEAK_RSS_LIMIT_MB, f'{label}: peak memory above 2 GB: stop and report')
        return value

    def test_large_monthly_invoice(self):
        base_rss = _rss_mb(peak=False)
        started = time.perf_counter()
        fees = []
        for fee_type, count in zip(FEE_TYPES, ROWS_PER_TYPE):
            fees += self.make_fees_bulk(fee_type, [ROW_AMOUNT] * count)
        rows = self.rows_of(*fees)
        self.assertEqual(len(rows), sum(ROWS_PER_TYPE))
        lines = self.lines_for(rows)
        xlsx = build_itemised_xlsx(rows, number=NUMBER, username=USERNAME)
        _logger.info('BENCH setup (not measured): %d fee lines, itemised file %.1f MB, %.1f s, memory %.0f MB',
                     len(fees), len(xlsx) / 1048576, time.perf_counter() - started, _rss_mb(peak=False))
        results = []
        invoice = self._measure(results, 'import XML', lambda: self.make_invoice(
            lines=lines, itemised=False, number=NUMBER))
        self._measure(results, 'import itemised (18,880 rows)', lambda: invoice.with_user(
            self.accountant)._import_itemised(xlsx, 'bang_ke.xlsx'))
        self.assertEqual(invoice.item_count, len(rows))
        self._measure(results, 'recompute expected / diagnostics', lambda: invoice.with_user(
            self.accountant).action_recompute())
        self._measure(results, 'create bill', lambda: invoice.with_user(self.accountant).action_create_bill())
        self._measure(results, 'confirm + settlement job', lambda: self.settle(invoice))
        self.assertEqual(invoice.state, 'settled')
        _logger.info('BENCH baseline memory before the test: %.0f MB; peak at the end: %.0f MB',
                     base_rss, _rss_mb())
