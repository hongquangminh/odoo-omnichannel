"""The two shard tag strings name each imported test file once and only once."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name('ci_shard_tags.py')
REPO = Path(__file__).resolve().parents[2]


class TestShardTags(unittest.TestCase):
    def tags(self, root, modules, part):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), 'tags', '--root', str(root), '--modules', modules, '--part', str(part)],
            capture_output=True, text=True, check=False,
        )
        return result

    def write_module(self, root, module, files):
        tests = root / module / 'tests'
        tests.mkdir(parents=True)
        imports = '\n'.join(f'from . import {name}' for name in files)
        (tests / '__init__.py').write_text(imports + '\n')
        for name, size in files.items():
            (tests / f'{name}.py').write_text('x' * size)

    def test_parts_are_disjoint_and_cover_imported_test_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_module(root, 'alpha', {'test_big': 50, 'test_mid': 20, 'helper': 100, 'test_small': 5})
            (root / 'alpha' / 'tests' / 'not_imported.py').write_text('class TestHidden: pass\n')
            part0 = self.tags(root, 'alpha', 0)
            part1 = self.tags(root, 'alpha', 1)
            self.assertEqual(part0.returncode, 0, part0.stderr)
            self.assertEqual(part1.returncode, 0, part1.stderr)
            self.assertTrue(part0.stdout.startswith('/alpha,'), part0.stdout)
            excluded = {
                term[len('-/alpha/tests/'):-len('.py')]
                for term in part0.stdout.strip().split(',') if term.startswith('-/')
            }
            included = {
                term[len('/alpha/tests/'):-len('.py')]
                for term in part1.stdout.strip().split(',')
            }
            discovered = {'test_big', 'test_mid', 'test_small'}
            self.assertEqual(excluded, included)
            self.assertTrue(excluded)
            self.assertLess(excluded, discovered)
            self.assertIn('test_big', discovered - excluded)
            self.assertNotIn('helper', excluded)
            self.assertNotIn('not_imported', excluded)

    def test_real_modules_split_and_match_the_odoo_tag_grammar(self):
        from ci_shard_tags import TAG_RE, shard_tags
        for modules in (
            ['omni_shopee'],
            ['omni_core'],
            ['omni_shopee_invoice', 'omni_shopee_report', 'omni_shopee_wallet'],
        ):
            with self.subTest(modules=modules):
                for part in (0, 1):
                    spec = shard_tags(REPO, modules, part)
                    self.assertTrue(spec)
                    for term in spec.split(','):
                        self.assertIsNotNone(TAG_RE.match(term), term)

    def test_matrix_annotation_keeps_order_and_adds_two_parts(self):
        matrix = {'include': [
            {'group': 'Core', 'modules': 'omni_core', 'cross_module_gate': 'false'},
            {'group': 'Invoice', 'modules': 'omni_shopee_invoice', 'cross_module_gate': 'true'},
        ]}
        annotated = subprocess.run(
            [sys.executable, str(SCRIPT), 'annotate'],
            input=json.dumps(matrix), capture_output=True, text=True, check=False,
        )
        self.assertEqual(annotated.returncode, 0, annotated.stderr)
        body = json.loads(annotated.stdout)
        self.assertEqual([item['key'] for item in body['include']], ['core', 'finance'])
        expanded = subprocess.run(
            [sys.executable, str(SCRIPT), 'expand'],
            input=annotated.stdout, capture_output=True, text=True, check=False,
        )
        self.assertEqual(expanded.returncode, 0, expanded.stderr)
        parts = [(item['key'], item['part']) for item in json.loads(expanded.stdout)['include']]
        self.assertEqual(parts, [('core', '0'), ('core', '1'), ('finance', '0'), ('finance', '1')])

    def test_a_single_file_is_rejected_instead_of_duplicated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_module(root, 'alpha', {'test_only': 10})
            result = self.tags(root, 'alpha', 0)
            self.assertEqual(result.returncode, 1)
            self.assertIn('not enough test files', result.stderr)


if __name__ == '__main__':
    sys.path.insert(0, str(SCRIPT.parent))
    unittest.main()
