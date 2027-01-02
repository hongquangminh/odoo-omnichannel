"""Merged logs keep errors and replace per-module stats with the sum."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from merge_odoo_logs import merge

SCRIPT = Path(__file__).with_name('merge_odoo_logs.py')


class TestMergeOdooLogs(unittest.TestCase):
    def test_truncated_shard_does_not_hide_next_error(self):
        error = '2026-12-17 16:30:01,000 1 ERROR db odoo.tests: failure'
        self.assertEqual(merge(['partial line', error]), f'partial line\n{error}\n')

    def test_one_summary_cannot_cover_a_truncated_shard(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / name / 'odoo.log' for name in ('left', 'right')]
            prefix = '2026-12-17 16:34:00,000 1 INFO db '
            stats = prefix + 'odoo.tests.stats: omni_shopee: 10000 tests 1.50s 5 queries\n'
            summary = prefix + 'odoo.tests.result: 0 failed, 0 error(s) of 10000 tests\n'
            for path in paths:
                path.parent.mkdir()
                path.write_text(stats + summary)
            command = ['bash', '.github/scripts/verify_sharded_logs.sh', directory, str(root / 'merged'), 'omni_shopee']
            env = dict(os.environ, GITHUB_EVENT_NAME='pull_request', GITHUB_STEP_SUMMARY='', ODOO_TEST_COUNTS_OUTPUT='')
            self.assertEqual(subprocess.run(command, env=env, capture_output=True, check=False).returncode, 0)
            paths[1].write_text(stats)
            result = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn(str(paths[1]), result.stderr)

    def test_sums_stats_and_keeps_error_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            left = root / 'a.log'
            right = root / 'b.log'
            merged = root / 'merged.log'
            left.write_text(
                '2026-12-17 16:30:00,000 1 INFO db odoo.addons.omni_shopee.tests.test_a: '
                'Starting TestA.test_one ...\n'
                '2026-12-17 16:30:01,000 1 ERROR db odoo.tests: failure\n'
                '2026-12-17 16:34:00,000 1 INFO db odoo.tests.stats: omni_shopee: 10 tests 4.00s 20 queries\n'
                '2026-12-17 16:34:00,000 1 INFO db odoo.tests.stats: web: 6 tests 0.01s 1 queries\n'
            )
            right.write_text(
                '2026-12-17 16:30:00,000 1 INFO db odoo.addons.omni_shopee.tests.test_b: '
                'Starting TestB.test_two ...\n'
                '2026-12-17 16:34:00,000 1 INFO db odoo.tests.stats: omni_shopee: 3 tests 1.50s 5 queries\n'
                '2026-12-17 16:34:00,000 1 INFO db odoo.tests.stats: web: 6 tests 0.01s 1 queries\n'
            )
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(merged), str(left), str(right)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            text = merged.read_text()
            self.assertEqual(text.count('odoo.tests.stats:'), 2)
            self.assertIn('omni_shopee: 13 tests 5.50s', text)
            self.assertIn('web: 12 tests 0.02s', text)
            self.assertIn('ERROR db odoo.tests: failure', text)
            self.assertIn('Starting TestA.test_one', text)
            self.assertIn('Starting TestB.test_two', text)
            self.assertNotIn('omni_shopee: 10 tests', text)


if __name__ == '__main__':
    unittest.main()
