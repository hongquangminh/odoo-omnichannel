"""Merged logs keep errors and replace per-module stats with the sum."""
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
