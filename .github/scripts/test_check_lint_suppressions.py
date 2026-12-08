"""Exercise the lint suppression gate without loading Pylint or Odoo."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PRAGMA = '# pylint: '
CHECKER = Path(__file__).with_name('check_lint_suppressions.py')


class TestLintSuppressions(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.git('init', '-q')
        scripts = self.root / '.github' / 'scripts'
        scripts.mkdir(parents=True)
        self.checker = scripts / CHECKER.name
        self.checker.write_bytes(CHECKER.read_bytes())
        self.baseline = scripts.parent / 'lint_suppressions.json'
        self.allow()

    def git(self, *args):
        subprocess.run(['git', *args], cwd=self.root, check=True)

    def allow(self, file_level=None, broad=None):
        self.baseline.write_text(json.dumps({
            'file_level': file_level or {},
            'broad_exception_caught': broad or {},
        }))

    def source(self, name, body):
        (self.root / name).write_text(body)
        self.git('add', '--', name)

    def run_checker(self):
        return subprocess.run(
            [sys.executable, str(self.checker)], cwd=self.root, capture_output=True, text=True, check=False,
        )

    def test_existing_counts_and_reductions_pass(self):
        self.allow({'one.py': {'no-member': 2, 'protected-access': 1}, 'removed.py': {'no-member': 1}}, {'one.py': 1})
        self.source('one.py', f'{PRAGMA}disable=no-member, protected-access\n{PRAGMA}disable=no-member\n'
                              f'run()  {PRAGMA}disable=broad-exception-caught\n')
        self.assertEqual(self.run_checker().returncode, 0)
        self.source('one.py', '# pylint: disable=no-member\n')
        self.assertEqual(self.run_checker().returncode, 0)

    def test_new_code_or_file_cannot_reuse_another_allowance(self):
        self.allow({'one.py': {'no-member': 2}})
        self.source('one.py', '# pylint: disable=protected-access\n')
        self.source('new file.py', '# pylint: disable=no-member\n')
        result = self.run_checker()
        self.assertEqual(result.returncode, 1)
        self.assertIn('one.py:1: file-level disable=protected-access', result.stderr)
        self.assertIn('new file.py:1: file-level disable=no-member', result.stderr)
        self.assertIn('Remove', result.stderr)

    def test_extra_occurrence_is_reported_with_its_line(self):
        self.allow({'one.py': {'no-member': 1}})
        self.source('one.py', '# pylint: disable=no-member\n\n# pylint: disable=no-member\n')
        result = self.run_checker()
        self.assertEqual(result.returncode, 1)
        self.assertIn('one.py:3: file-level disable=no-member', result.stderr)

    def test_indented_header_comment_is_checked(self):
        self.source('one.py', f'#!/usr/bin/env python3\n  {PRAGMA}disable=no-member\nrun()\n')
        result = self.run_checker()
        self.assertEqual(result.returncode, 1)
        self.assertIn('one.py:2: file-level disable=no-member', result.stderr)

    def test_module_comments_after_docstring_and_imports_are_checked(self):
        self.source('one.py', '#!/usr/bin/env python3\n"""Module."""\nimport os\n# pylint: disable = no-member\n')
        result = self.run_checker()
        self.assertEqual(result.returncode, 1)
        self.assertIn('one.py:4: file-level disable=no-member', result.stderr)

    def test_strings_scoped_directives_and_untracked_files_are_ignored(self):
        self.source('one.py', f'"""\n{PRAGMA}disable=broad-exception-caught\n"""\n'
                              '# pylint: disable-next=no-member\nrun()  # pylint: disable=no-member\n'
                              'run(\n# pylint: disable=no-member\n)\n'
                              'def run_again():\n    # pylint: disable=no-member\n    pass\n'
                              f'{PRAGMA}enable=broad-exception-caught\n')
        (self.root / 'scratch.py').write_text('# pylint: disable=no-member\n')
        self.assertEqual(self.run_checker().returncode, 0)

    def test_broad_exception_caught_is_checked_in_any_scope_and_under_its_aliases(self):
        self.allow(broad={'one.py': 1})
        self.source('one.py', 'run()  # pylint: disable=W0718\n'
                              f'def run_again():\n    {PRAGMA}disable-next=broad-except\n    pass\n')
        result = self.run_checker()
        self.assertEqual(result.returncode, 1)
        self.assertIn('one.py:3: disable=broad-exception-caught', result.stderr)

    def test_broad_exception_selectors_are_checked_even_in_a_function(self):
        for selector in ('W0703', 'all', 'W', 'exceptions'):
            with self.subTest(selector=selector):
                self.source('one.py', f'run()  # rationale {PRAGMA}disable={selector}  # temporary\n')
                result = self.run_checker()
                self.assertEqual(result.returncode, 1)
                self.assertIn('one.py:1: disable=broad-exception-caught', result.stderr)

    def test_broad_exception_header_cannot_reuse_an_inline_allowance(self):
        self.allow(broad={'one.py': 1})
        self.source('one.py', '# pylint: disable=W0718\n')
        result = self.run_checker()
        self.assertEqual(result.returncode, 1)
        self.assertIn('one.py:1: file-level disable=broad-exception-caught', result.stderr)

    def test_missing_baseline_fails(self):
        self.baseline.unlink()
        self.assertEqual(self.run_checker().returncode, 2)


if __name__ == '__main__':
    unittest.main()
