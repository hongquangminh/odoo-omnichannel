"""Exercise the real-data scan with synthetic repositories only."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCANNER = Path(__file__).with_name('scan_real_data.py').resolve()


def git(repo, *args):
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@example.com', *args],
                   check=True, capture_output=True)


def commit(repo, files, message):
    for name, text in files.items():
        (repo / name).write_text(text)
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', message)


class TestScanRealData(unittest.TestCase):
    """Synthetic 'real' values: SYNTH_ORDER_CODE_77 and 424242.75."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.ref, self.repo = root / 'ref', root / 'repo'
        for path in (self.ref, self.repo):
            path.mkdir()
            git(path, 'init', '-q', '-b', 'main')
        commit(self.ref, {'wallet.py': "ORDER = 'SYNTH_ORDER_CODE_77'\nBALANCE = 424242.75\n"}, 'ref')
        commit(self.repo, {'base.py': 'x = 1\n'}, 'base')
        git(self.repo, 'branch', 'base')

    def tearDown(self):
        self._tmp.cleanup()

    def run_scan(self, *extra):
        return subprocess.run(
            [sys.executable, str(SCANNER), '--repo', str(self.repo), '--base', 'base', '--ref-repo', str(self.ref),
             '--ref-rev', 'HEAD', *extra], capture_output=True, text=True, check=False)

    def test_clean_diff_passes(self):
        commit(self.repo, {'new.py': "CODE = 'fixture-order-0001'\nAMOUNT = 100.5\nID = 990101000000000001\n"}, 'c')
        result = self.run_scan()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_set_a_identifier_fails_and_is_masked(self):
        commit(self.repo, {'new.py': "CODE = 'SYNTH_ORDER_CODE_77'\n"}, 'c')
        result = self.run_scan()
        self.assertEqual(result.returncode, 1)
        self.assertIn('set A (identifiers): 1 hit', result.stdout)
        self.assertNotIn('SYNTH_ORDER_CODE_77', result.stdout)
        self.assertIn('SYNTH_ORDER_CODE_77', self.run_scan('--show-values').stdout)

    def test_identifier_without_digit_needs_all_identifiers(self):
        commit(self.ref, {'wallet.py': "NAME = 'synth_field_name_long'\n"}, 'ref2')
        commit(self.repo, {'new.py': "NAME = 'synth_field_name_long'\n"}, 'c')
        self.assertEqual(self.run_scan().returncode, 0)
        self.assertEqual(self.run_scan('--all-identifiers').returncode, 1)

    def test_set_a_long_digit_literal_fails_unless_synthetic(self):
        commit(self.repo, {'new.py': 'ID = 123456789012345678\n'}, 'c')
        self.assertEqual(self.run_scan().returncode, 1)

    def test_set_b_figure_fails(self):
        commit(self.repo, {'new.py': 'BALANCE = 424242.75\n'}, 'c')
        result = self.run_scan()
        self.assertEqual(result.returncode, 1)
        self.assertIn('set B (wallet figures): 1 hit', result.stdout)

    def test_deny_file_and_allow_file(self):
        commit(self.repo, {'new.py': 'LIMIT = 77001\n'}, 'c')
        deny = Path(self._tmp.name) / 'deny.txt'
        deny.write_text('77001\n')
        self.assertEqual(self.run_scan('--deny-file', str(deny)).returncode, 1)
        self.assertEqual(self.run_scan('--deny-file', str(deny), '--allow-file', str(deny)).returncode, 0)

    def test_only_added_lines_of_scanned_types_count(self):
        commit(self.repo, {'new.bin': 'SYNTH_ORDER_CODE_77\n'}, 'c')
        self.assertEqual(self.run_scan().returncode, 0)

    def test_missing_reference_is_exit_2_not_clean(self):
        result = subprocess.run([sys.executable, str(SCANNER), '--repo', str(self.repo), '--base', 'base'],
                                capture_output=True, text=True, check=False, env={'PATH': '/usr/bin:/bin'})
        self.assertEqual(result.returncode, 2)
        self.assertIn('SCAN NOT RUN', result.stderr)


if __name__ == '__main__':
    unittest.main()
