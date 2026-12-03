"""Exercise the cross-module log gate without loading Odoo."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from check_cross_module_tests import CROSS_MODULE_TESTS

CHECKER = Path(__file__).with_name('check_cross_module_tests.py').resolve()
PREFIX = '2026-12-02 04:54:42,089 1433 INFO omni_wallet_test odoo.addons.omni_x.tests.test_x: '


def started(name):
    return f'{PREFIX}Starting {name} ...\n'


def skipped(name):
    return f'{PREFIX}skipped {name} : module not installed\n'


class TestCrossModuleLogGate(unittest.TestCase):
    """All three started and none skipped passes; a missing, skipped or look-alike name fails."""

    def run_checker(self, log_text):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'odoo.log'
            log.write_text(log_text)
            return subprocess.run([sys.executable, str(CHECKER), str(log)], capture_output=True, text=True, check=False)

    def full_log(self):
        return 'noise line\n' + ''.join(started(name) for name in CROSS_MODULE_TESTS)

    def test_all_started_and_none_skipped_passes(self):
        result = self.run_checker(self.full_log())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_missing_start_line_fails_and_names_the_test(self):
        for name in CROSS_MODULE_TESTS:
            with self.subTest(name=name):
                log = self.full_log().replace(started(name), '')
                result = self.run_checker(log)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f'MISSING: no "Starting {name} ..."', result.stderr)

    def test_a_skip_line_fails_even_when_the_test_also_started(self):
        for name in CROSS_MODULE_TESTS:
            with self.subTest(name=name):
                result = self.run_checker(self.full_log() + skipped(name))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f'SKIPPED: {name}', result.stderr)

    def test_the_match_is_by_method_name_not_class_name(self):
        name = CROSS_MODULE_TESTS[0]
        sibling = name.split('.')[0] + '.test_another_method_of_the_same_class'
        result = self.run_checker(self.full_log().replace(started(name), started(sibling)))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f'MISSING: no "Starting {name} ..."', result.stderr)

    def test_a_longer_method_name_does_not_satisfy_the_expected_one(self):
        name = CROSS_MODULE_TESTS[0]
        result = self.run_checker(self.full_log().replace(f'Starting {name} ...', f'Starting {name}_v2 ...'))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_summary_distinguishes_passed_missing_and_skipped(self):
        passed, missing, skip = CROSS_MODULE_TESTS
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'odoo.log'
            log.write_text(started(passed) + started(skip) + skipped(skip))
            summary = Path(directory) / 'summary'
            result = subprocess.run(
                [sys.executable, str(CHECKER), str(log)],
                env={**os.environ, 'GITHUB_STEP_SUMMARY': str(summary)},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 1)
            report = summary.read_text()
            self.assertIn(f'| {passed} | PASS |', report)
            self.assertIn(f'| {missing} | MISSING |', report)
            self.assertIn(f'| {skip} | SKIPPED |', report)

    def test_a_missing_log_file_is_an_error(self):
        result = subprocess.run(
            [sys.executable, str(CHECKER), '/nonexistent/odoo.log'], capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 2)


if __name__ == '__main__':
    unittest.main()
