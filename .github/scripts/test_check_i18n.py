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

    def test_math_symbols_are_not_vietnamese_letters(self):
        self.translation.msgid = self.source.msgid = 'ℹ️ Quantity × unit price'
        self.translation.msgstr = 'Số lượng × đơn giá'
        self.assertEqual(self.validate([self.translation]), [])

    def test_vietnamese_source_rejected(self):
        self.translation.msgid = self.source.msgid = 'Đơn %(order)s'
        self.assertIn('non-English source', '\n'.join(self.validate([self.translation])))

    def test_missing_entry(self):
        self.assertIn('missing translation', '\n'.join(self.validate([])))

    def test_empty_translation(self):
        self.translation.msgstr = ''
        self.assertIn('missing translation', '\n'.join(self.validate([self.translation])))

    def test_fuzzy_translation(self):
        self.translation.flags = ['fuzzy']
        self.assertIn('missing translation', '\n'.join(self.validate([self.translation])))

    def test_stale_template_and_catalog_cannot_hide_new_python_messages(self):
        (self.module / 'models.py').write_text(
            "env._('New ' 'message')\n_lt('New label')\nself.env._(term)\n"
        )
        tests = self.module / 'tests'
        tests.mkdir()
        (tests / 'test_demo.py').write_text("env._('Fixture')\n")
        errors = self.validate([self.translation])
        self.assertEqual(len(errors), 2)
        self.assertIn("missing from template: 'New message'", errors)
        self.assertIn("missing from template: 'New label'", errors)

    def test_readme_is_the_default_module_description(self):
        manifest = self.module / '__manifest__.py'
        manifest.write_text("{'name': 'Example'}")
        readme = self.module / 'README.rst'
        readme.write_text(self.source.msgid)
        self.assertEqual(self.validate([self.translation]), [])
        readme.write_text('Updated documentation')
        self.assertIn('README.rst', '\n'.join(self.validate([self.translation])))
        manifest.write_text("{'name': 'Example', 'description': 'Order %(order)s'}")
        self.assertEqual(self.validate([self.translation]), [])

    def test_translation_needs_the_exported_view_reference(self):
        self.source.occurrences = [('model_terms:ir.ui.view,arch_db:module.view_order', '')]
        self.assertIn('reference mismatch', '\n'.join(self.validate([self.translation])))
        self.translation.occurrences = self.source.occurrences
        self.assertEqual(self.validate([self.translation]), [])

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
