"""Exercise the documentation gate without loading Odoo."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CHECKER = Path(__file__).with_name('check_guarantee_refs.py').resolve()


class TestGuaranteeReferences(unittest.TestCase):
    """A real method passes; stale files, classes and methods fail."""

    def test_reference_resolution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'docs').mkdir()
            (root / 'sample.py').write_text('class Proof:\n    def test_real(self):\n        pass\n')
            for reference, expected in [
                ('sample.py::Proof::test_real', 0),
                ('missing.py::Proof::test_real', 1),
                ('sample.py::Missing::test_real', 1),
                ('sample.py::Proof::test_stale', 1),
                ('no references', 1),
            ]:
                with self.subTest(reference=reference):
                    (root / 'docs' / 'GUARANTEES.md').write_text(f'`{reference}`\n')
                    result = subprocess.run(
                        [sys.executable, '-O', str(CHECKER)], cwd=root, capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(result.returncode, expected, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
