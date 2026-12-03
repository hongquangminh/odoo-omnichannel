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
    def run_checker(self, log=LOG, minimum=305, modules=('omni_core',)):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / 'scripts'
            scripts.mkdir()
            checker = scripts / CHECKER.name
            shutil.copyfile(CHECKER, checker)
            (root / 'min_tests.json').write_text(json.dumps({'omni_core': minimum}))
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


if __name__ == '__main__':
    unittest.main()
