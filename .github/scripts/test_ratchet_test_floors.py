import json
from pathlib import Path
import tempfile
import unittest

from ratchet_test_floors import ratchet


class RatchetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.floors = {'omni_core': 90, 'omni_shopee': 90, 'omni_wallet': 90}
        self.path = self.write('min_tests', self.floors)
        self.write('standalone', {'omni_core': 100})
        self.write('shopee', {'omni_shopee': 95})
        self.write('cross-0', {'omni_core': 105})
        self.write('cross-1', {'omni_wallet': 89})

    def write(self, name, data):
        path = self.root / f'{name}.json'
        path.write_text(json.dumps(data))
        return path

    def test_increases_and_uses_lower_core_context_without_decreasing(self):
        ratchet(self.path, self.root)
        self.assertEqual(json.loads(self.path.read_text()), {
            'omni_core': 100, 'omni_shopee': 95, 'omni_wallet': 90,
        })

    def test_no_increase_does_not_rewrite(self):
        self.write('min_tests', {'omni_core': 100, 'omni_shopee': 95, 'omni_wallet': 90})
        before = self.path.read_bytes()
        ratchet(self.path, self.root)
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_artifact_does_not_write(self):
        (self.root / 'standalone.json').unlink()
        with self.assertRaises(FileNotFoundError):
            ratchet(self.path, self.root)
        self.assertEqual(json.loads(self.path.read_text()), self.floors)

    def test_incomplete_or_overlapping_coverage_does_not_write(self):
        for value in ({'omni_wrong': 100}, {'omni_core': 100, 'omni_wallet': 100}):
            with self.subTest(value=value):
                self.write('cross-1', value)
                with self.assertRaises(ValueError):
                    ratchet(self.path, self.root)
                self.assertEqual(json.loads(self.path.read_text()), self.floors)

    def test_invalid_count_does_not_write(self):
        self.write('shopee', {'omni_shopee': True})
        with self.assertRaises(ValueError):
            ratchet(self.path, self.root)
        self.assertEqual(json.loads(self.path.read_text()), self.floors)


if __name__ == '__main__':
    unittest.main()
