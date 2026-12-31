"""Exercise the audit gate with synthetic Odoo 20 log lines."""
import unittest

from audit_proofs import check, select


class TestAudit(unittest.TestCase):
    docs = ('omni_core/tests/test_a.py::A::test_a\n## Audit regressions\n'
            'omni_shopee/tests/test_b.py::B::test_b')
    log = ('2026-12-02 04:54:42,089 123 INFO db odoo.addons.omni_shopee.tests.test_b: Starting B.test_b ...\n'
           '2026-12-02 04:54:43,089 123 INFO db odoo.tests.result: 0 failed, 0 error(s) of 1 tests\n')

    def test_selection(self):
        self.assertEqual(select(self.docs, 'quick'), {'/omni_shopee:B.test_b'})
        self.assertEqual(select(self.docs, 'standard', ['omni_core']), {'/omni_core:A.test_a'})
        with self.assertRaises(ValueError):
            select('', 'quick')

    def test_log(self):
        expected = select(self.docs, 'quick')
        self.assertFalse(check(self.log, expected))
        for bad in (self.log.replace('omni_shopee', 'omni_core'), self.log.replace('0 failed', '1 failed'),
                    self.log.splitlines()[0], self.log + self.log.replace('Starting', 'skipped'),
                    self.log.replace('1 tests', '0 tests')):
            self.assertTrue(check(bad, expected), bad)


if __name__ == '__main__':
    unittest.main()
