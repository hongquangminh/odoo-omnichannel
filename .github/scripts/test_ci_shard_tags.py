"""The shard tag strings name each imported test file once and only once."""
import json
import subprocess
import sys
import tempfile
import unittest
from itertools import product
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

    def test_file_tag_requires_a_literal_py_extension(self):
        from ci_shard_tags import TAG_RE
        self.assertIsNone(TAG_RE.fullmatch('/alpha/tests/test_badXpy'))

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

    def test_weighted_three_parts_cover_each_file_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_module(root, 'alpha', {
                'test_a': 1, 'test_b': 1, 'test_c': 1, 'test_d': 1, 'test_e': 1, 'test_f': 1,
            })
            weights = root / 'weights.json'
            weights.write_text(json.dumps({'seconds': {
                'alpha/tests/test_a.py': 50,
                'alpha/tests/test_b.py': 40,
                'alpha/tests/test_c.py': 30,
                'alpha/tests/test_d.py': 10,
                'alpha/tests/test_e.py': 5,
            }}))
            specs = []
            for part in (0, 1, 2):
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), 'tags', '--root', str(root), '--modules', 'alpha',
                     '--part', str(part), '--parts', '3', '--weights', str(weights)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                specs.append(result.stdout.strip())
            named = []
            for spec in specs[1:]:
                named.extend(term.rsplit('/', 1)[-1][:-3] for term in spec.split(','))
            excluded = [
                term[len('-/alpha/tests/'):-3]
                for term in specs[0].split(',') if term.startswith('-/')
            ]
            self.assertEqual(sorted(excluded), sorted(named))
            self.assertEqual(set(named), {'test_b', 'test_c', 'test_d', 'test_e', 'test_f'})
            self.assertNotIn('test_a', named)
            self.assertIn('/alpha/tests/test_b.py', specs[1])
            self.assertIn('/alpha/tests/test_e.py', specs[1])
            self.assertIn('/alpha/tests/test_c.py', specs[2])

    def test_expand_honours_part_count(self):
        matrix = {'include': [{'group': 'Core', 'key': 'core', 'modules': 'omni_core'}]}
        expanded = subprocess.run(
            [sys.executable, str(SCRIPT), 'expand', '--parts', '3'],
            input=json.dumps(matrix), capture_output=True, text=True, check=False,
        )
        self.assertEqual(expanded.returncode, 0, expanded.stderr)
        parts = [item['part'] for item in json.loads(expanded.stdout)['include']]
        self.assertEqual(parts, ['0', '1', '2'])

    def test_measured_cross_groups_stay_balanced(self):
        from ci_shard_tags import file_weight, imported_test_files, load_weights, pack_files
        weights = load_weights(REPO / '.github' / 'ci_test_weights.json')
        groups = (
            ['omni_core', 'omni_mrp', 'omni_shopee_payment', 'omni_shopee_return', 'omni_shopee_return_mrp'],
            ['omni_shopee_invoice', 'omni_shopee_report', 'omni_shopee_wallet'],
        )
        # Retain the three-part budget and exercise the four parts used by CI.
        for parts, modules in product((3, 4), groups):
            with self.subTest(parts=parts, modules=modules):
                files = []
                for module in modules:
                    files.extend(imported_test_files(REPO, module))
                bins = pack_files(files, parts=parts, weights=weights, root=REPO)
                seen = []
                totals = []
                for index in range(parts):
                    self.assertTrue(bins[index])
                    seen.extend(bins[index])
                    totals.append(sum(file_weight(REPO, path, weights) for path in bins[index]))
                self.assertEqual(len(seen), len(set(seen)))
                self.assertEqual(set(seen), set(files))
                self.assertLessEqual(max(totals), 145 * 3 / parts)
                self.assertGreaterEqual(min(totals), 90 * 3 / parts)
                self.assertLessEqual(max(totals) - min(totals), 25)


if __name__ == '__main__':
    sys.path.insert(0, str(SCRIPT.parent))
    unittest.main()
