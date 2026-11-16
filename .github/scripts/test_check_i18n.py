"""Exercise failures that the catalog CI gate must catch."""
import tempfile
import unittest
from pathlib import Path

import polib

from check_i18n import validate_module


class CatalogGateTests(unittest.TestCase):
    """Use actual PO files rather than mocking their parser."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.module = Path(self.folder.name) / 'module'
        (self.module / 'i18n').mkdir(parents=True)
        self.source = polib.POEntry(msgid='Order %(order)s')
        self.translation = polib.POEntry(msgid=self.source.msgid, msgstr='Đơn %(order)s')

    def validate(self, entries):
        template = polib.POFile()
        template.append(self.source)
        template.save(str(self.module / 'i18n/module.pot'))
        catalog = polib.POFile()
        catalog.metadata['Language'] = 'vi_VN'
        catalog.extend(entries)
        catalog.save(str(self.module / 'i18n/vi.po'))
        return validate_module(self.module)

    def test_complete_catalog(self):
        self.assertEqual(self.validate([self.translation]), [])

    def test_missing_entry(self):
        self.assertIn('missing translation', '\n'.join(self.validate([])))

    def test_empty_translation(self):
        self.translation.msgstr = ''
        self.assertIn('missing translation', '\n'.join(self.validate([self.translation])))

    def test_fuzzy_translation(self):
        self.translation.flags = ['fuzzy']
        self.assertIn('missing translation', '\n'.join(self.validate([self.translation])))

    def test_changed_placeholder(self):
        self.translation.msgstr = 'Đơn %(name)s'
        self.assertIn('placeholder mismatch', '\n'.join(self.validate([self.translation])))

    def test_stale_source(self):
        self.translation.msgid = 'Old order %(order)s'
        defects = '\n'.join(self.validate([self.translation]))
        self.assertIn('obsolete source', defects)
        self.assertIn('missing translation', defects)


if __name__ == '__main__':
    unittest.main()
