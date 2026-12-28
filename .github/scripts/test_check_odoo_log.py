"""Exercise the test count and log gates without Odoo."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

CHECKER = Path(__file__).with_name('check_odoo_log.py')
STATS = '2026-12-03 09:33:20,698 79 INFO omni_test odoo.tests.stats:'
LOG = f'{STATS} omni_core: 305 tests 100.36s 112320 queries\n'


class TestOdooLogGate(unittest.TestCase):
    def run_checker(self, log=LOG, minimum=305, modules=('omni_core',), extra_minimums=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / 'scripts'
            scripts.mkdir()
            checker = scripts / CHECKER.name
            shutil.copyfile(CHECKER, checker)
            minimums = {'omni_core': minimum, **(extra_minimums or {})}
            (root / 'min_tests.json').write_text(json.dumps(minimums))
            summary = root / 'summary'
            summary.touch()
            logfile = root / 'odoo.log'
            if log is not None:
                logfile.write_text(log)
            result = subprocess.run(
                [sys.executable, str(checker), str(logfile), *modules],
                env={**os.environ, 'GITHUB_STEP_SUMMARY': str(summary)},
                capture_output=True, text=True, check=False,
            )
            return result, summary.read_text()

    def test_reads_minimum_and_reports_count_and_duration(self):
        result, summary = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('| omni_core | 305 | 305 | 100.36s | PASS |', summary)

        result, summary = self.run_checker(minimum=306)
        self.assertEqual(result.returncode, 1)
        self.assertIn('| omni_core | 305 | 306 | 100.36s | FAIL |', summary)

    def test_missing_log_stats_or_threshold_and_odoo_errors_fail_closed(self):
        error = '2026-12-03 09:33:20,698 79 ERROR omni_test odoo: test failure\n'
        examples = (
            (None, 305, ('omni_core',), 'log file'),
            ('', 305, ('omni_core',), 'no test stats'),
            (LOG, 0, ('omni_core',), 'positive integer'),
            (LOG, 305, ('omni_shopee',), 'positive integer'),
            (LOG + error, 305, ('omni_core',), 'ERROR or CRITICAL'),
        )
        for log, minimum, modules, message in examples:
            with self.subTest(message=message):
                result, summary = self.run_checker(log, minimum, modules)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(message, result.stderr)

    def test_a_zero_result_cannot_hide_behind_stats_or_another_shard(self):
        prefix = '2026-12-23 15:03:27,014 210 '
        post = prefix + 'INFO audit odoo.service.server: 3 post-tests in 23.55s, 10315 queries\n'
        result = 'audit odoo.tests.result: 0 failed, 0 error(s) of {} tests when loading database'
        good = post + prefix + 'INFO ' + result.format(3) + '\n'
        bad = post + prefix + 'WARNING ' + result.format(0) + '\n'
        passed, _ = self.run_checker(LOG + good)
        self.assertEqual(passed.returncode, 0)
        failed, summary = self.run_checker(LOG + bad + good)
        self.assertEqual(failed.returncode, 1)
        self.assertIn('0 tests', failed.stderr)
        self.assertIn('FAIL', summary)

    def test_failure_prints_the_failing_test_and_its_traceback_only(self):
        failure = (
            '2026-12-03 09:33:19,000 79 INFO omni_test odoo.tests: Starting TestX.test_y ...\n'
            '2026-12-03 09:33:20,698 79 ERROR omni_test odoo.tests: FAIL: TestX.test_y\n'
            'Traceback (most recent call last):\n'
            'AssertionError: 1 != 2\n'
            '2026-12-03 09:33:21,000 79 INFO omni_test odoo.tests: Starting TestX.test_z ...\n'
        )
        result, _summary = self.run_checker(failure + LOG)
        self.assertEqual(result.returncode, 1)
        self.assertIn('FAIL: TestX.test_y\nTraceback (most recent call last):\nAssertionError: 1 != 2', result.stderr)
        self.assertNotIn('Starting TestX', result.stderr)

    def test_long_failure_output_is_cut_and_still_fails(self):
        error = '2026-12-03 09:33:20,698 79 ERROR omni_test odoo: test failure\n'
        result, _summary = self.run_checker(error * 401 + LOG)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.count('test failure'), 400)
        self.assertIn('... 1 more lines', result.stderr)

    def test_matrix_includes_every_module_outside_the_dedicated_shopee_job(self):
        current = dict(omni_core=305, omni_shopee=10, omni_shopee_report=1, omni_new=2)
        result = self.run_matrix(current)
        self.assertEqual(result.returncode, 0, result.stderr)
        modules = [
            module
            for group in json.loads(result.stdout)['include']
            for module in group['modules'].split(',')
        ]
        self.assertCountEqual(modules, current.keys() - {'omni_shopee'})

        result, _summary = self.run_checker(modules=modules, extra_minimums=current)
        self.assertEqual(result.returncode, 1)
        self.assertIn('no test stats line found for omni_new', result.stderr)

    def test_ratchet_rejects_removed_or_lower_minimum(self):
        baseline = dict(omni_core=305, omni_shopee=10, omni_shopee_report=2)
        for report_minimum, message in (({}, 'removed'), ({'omni_shopee_report': 1}, 'lowered')):
            with self.subTest(report_minimum=report_minimum):
                result = self.run_matrix(dict(omni_core=305, omni_shopee=10, **report_minimum), baseline)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f'omni_shopee_report {message}', result.stderr)
        result = self.run_matrix(dict(baseline, omni_shopee_report=3), baseline)
        self.assertEqual(result.returncode, 0, result.stderr)

    def run_matrix(self, minimums, baseline=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / 'scripts'
            scripts.mkdir()
            checker = scripts / CHECKER.name
            shutil.copyfile(CHECKER, checker)
            (root / 'min_tests.json').write_text(json.dumps(minimums))
            args = [sys.executable, str(checker), '--matrix']
            if baseline is not None:
                path = root / 'baseline.json'
                path.write_text(json.dumps(baseline))
                args.append(str(path))
            return subprocess.run(args, capture_output=True, text=True, check=False)


if __name__ == '__main__':
    unittest.main()
